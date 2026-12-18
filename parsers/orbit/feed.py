import asyncio
import time

from parsers.orbit.adapter import OrbitAdapter
from parsers.orbit.client import OrbitWebSocketClient, is_orbit_heartbeat
from parsers.orbit.parser import OrbitParser
from parsers.orbit.rest import (
    fetch_live_page,
    fetch_soccer_inplay_markets,
    get_all_live_markets,
)
from parsers.orbit_prematch.catalogue import normalize_prematch_market


# How often to re-fetch the REST market catalogue while a WebSocket
# session is already open, so newly-started live events are picked up
# without requiring a full reconnect. Runs as a background task so it
# cannot stall websocket reads (the previous in-band refresh used
# blocking requests.post on the asyncio loop, which both delayed
# frames and was itself a common TimeoutError trigger).
CATALOGUE_REFRESH_SECONDS = 60

# How long the socket may go with ZERO frames -- including SockJS
# heartbeats -- before the connection is treated as dead. SockJS
# typically heartbeats well under this; a 30s wait that ignored
# heartbeats was the production reconnect storm.
SOCKET_SILENCE_SECONDS = 60
SUBSCRIBE_YIELD_EVERY = 25

_TERMINAL_MARKET_STATUSES = {
    "CLOSED",
    "SETTLED",
    "COMPLETED",
    "COMPLETE",
    "CANCELLED",
    "CANCELED",
    "ABANDONED",
    "VOID",
    "VOIDED",
    "ENDED",
    "SUSPENDED",
}


def _market_status(raw) -> str:
    definition = raw.get("marketDefinition") if isinstance(raw, dict) else None
    if not isinstance(definition, dict):
        return ""
    return str(definition.get("status") or "").strip().upper()


class OrbitFeed:
    """
    One Orbit Exchange acquisition session: REST catalogue + one
    persistent SockJS/WebSocket connection subscribed to every live
    market, kept open across many incoming price-update frames.

    Mirrors the role parsers/betkanyon/feed.py plays for
    BetkanyonWorker: this class does the work of ONE session and
    raises on failure; parsers/orbit/worker.py owns retrying/backoff,
    exactly like BetkanyonWorker does for BetkanyonFeed.
    """

    def __init__(self):
        self.client = OrbitWebSocketClient()
        self._catalogue = {}
        # market_id -> list[MatchOdds] (BACK and/or LAY), most recent
        # parsed snapshot for that single market only.
        self._matches_by_market = {}
        self._subscribed_ids = set()
        self._last_catalogue_refresh = 0.0
        self._catalogue_task = None
        self._bootstrap_task = None
        self._inplay_from_sport_page = False
        # selection_id -> last known {"back", "lay", "traded_volume"},
        # shared across every receive_next() call for the lifetime of
        # this session. Orbit only repeats a runner's ladder in a frame
        # when that runner's own price just changed (see
        # parsers/orbit/parser.py), so this cache is what lets an
        # unrelated runner's frame resolve THIS runner to its real
        # last-known price instead of "unquoted".
        # market_id -> selection_id -> last known ladder. Draw
        # selection 58805 is reused across soccer markets (see
        # tests/sample_market.json), so this MUST be scoped per market
        # or one match's draw overwrites every other match.
        self._runner_ladders = {}
        # "odds" | "heartbeat" | "ignored" -- set by the most recent
        # receive_next() so the worker can bump odds-freshness only
        # when real prices arrived, not on SockJS heartbeats.
        self.last_frame_kind = "ignored"
        self._last_activity_at = None
        self._closed = False
        self._full_snapshots = 0
        self._deltas = 0
        self._skipped_frames = 0
        self._last_full_snapshot_at = None
        self._last_delta_at = None

    def diagnostics(self) -> dict:
        ws = getattr(self.client, "ws", None)
        return {
            "socket_connected": ws is not None and getattr(ws, "close_code", None) is None,
            "socket_age": self.seconds_since_activity(),
            "catalogue_markets": len(self._catalogue),
            "subscribed_markets": len(self._subscribed_ids),
            "markets_with_odds": len(self._matches_by_market),
            "full_snapshots": self._full_snapshots,
            "deltas": self._deltas,
            "skipped_frames": self._skipped_frames,
            "last_full_snapshot_at": self._last_full_snapshot_at,
            "last_delta_at": self._last_delta_at,
        }

    # ------------------------------------------------------------------
    # One-shot legacy flow (unchanged, used by existing reconnaissance
    # scripts such as parsers/orbit/test_feed.py).
    # ------------------------------------------------------------------

    async def collect_once(self):
        client = OrbitWebSocketClient()

        markets = get_all_live_markets()

        catalogue = {}

        for market in markets:
            catalogue[market["marketId"]] = market

        await client.connect()

        for market in markets:
            await client.subscribe(
                market["marketId"],
                market["event"]["id"],
            )

        collected = {}

        expected = len(markets)

        received = 0

        while received < expected:

            raw = await client.receive()

            if raw is None:
                continue

            if is_orbit_heartbeat(raw):
                continue

            if (
                "marketDefinition" not in raw
                or "id" not in raw
            ):
                continue

            market_id = raw["id"]

            if market_id not in catalogue:
                continue

            parsed = OrbitParser.parse(
                raw,
                catalogue[market_id],
            )

            matches = OrbitAdapter.to_match_odds_both_sides(parsed)

            if matches:
                collected[market_id] = matches

            received += 1

        await client.close()

        flat = [m for matches in collected.values() for m in matches]

        return flat

    def get_match_odds(self):
        return [
            match
            for matches in self._matches_by_market.values()
            for match in matches
        ]

    def seconds_since_activity(self):
        if self._last_activity_at is None:
            return None
        return time.monotonic() - self._last_activity_at

    # ------------------------------------------------------------------
    # Persistent mode: connect + subscribe ONCE, then keep receiving
    # frames on the same socket for as long as the session lives.
    # ------------------------------------------------------------------

    def _prepare_market(self, market):
        """Fill the fields the live parser requires, or skip the row."""
        if not isinstance(market, dict):
            return None
        market = normalize_prematch_market(market)
        market_id = market.get("marketId")
        event = market.get("event") or {}
        if not market_id or not event.get("id"):
            return None
        if not event.get("homeTeam") or not event.get("awayTeam"):
            return None
        if not market.get("runners"):
            return None
        return market

    async def _subscribe_markets(self, markets):
        added = 0
        for market in markets:
            prepared = self._prepare_market(market)
            if prepared is None:
                continue
            market_id = prepared["marketId"]
            self._catalogue[market_id] = prepared
            if market_id in self._subscribed_ids:
                continue
            await self.client.subscribe(market_id, prepared["event"]["id"])
            self._subscribed_ids.add(market_id)
            added += 1
            if added % SUBSCRIBE_YIELD_EVERY == 0:
                await asyncio.sleep(0)
        return added

    async def connect_and_subscribe(self):
        """Open the price socket from the first catalogue page.

        Waiting for every later page before the first subscribe left
        the worker in "connecting". The dashboard reports that as
        STARTING for as long as the rest of the book is still downloading.
        """
        print("[ORBIT] Fetching first live catalogue page...")
        ws_task = asyncio.create_task(self.client.connect())
        try:
            markets, last_page = await asyncio.wait_for(
                asyncio.to_thread(fetch_live_page, 0),
                timeout=25,
            )
            await asyncio.wait_for(ws_task, timeout=20)
        except Exception:
            if not ws_task.done():
                ws_task.cancel()
            try:
                await ws_task
            except (asyncio.CancelledError, Exception):
                pass
            try:
                await self.client.close()
            except Exception:
                pass
            raise
        print("[ORBIT] Page ready")
        added = await self._subscribe_markets(markets)
        if added == 0:
            # Highlights produced nothing the parser can price. Three of
            # those failures in a row is what the dashboard calls
            # DEGRADED, even while prematch is reading the same site.
            # The sport page already includes today's in-play soccer.
            try:
                fallback = await asyncio.to_thread(fetch_soccer_inplay_markets)
            except Exception as exc:
                fallback = []
                print(
                    "[ORBIT] In-play sport page failed "
                    f"({type(exc).__name__}: {exc})"
                )
            added = await self._subscribe_markets(fallback)
            self._inplay_from_sport_page = added > 0
            if added:
                print(
                    f"[ORBIT] Highlights page was empty; subscribed to "
                    f"{added} in-play soccer markets from the sport page"
                )
                last_page = True
        if added == 0:
            sample = markets[0] if markets else None
            keys = sorted(sample.keys()) if isinstance(sample, dict) else []
            raise RuntimeError(
                "Orbit live catalogue page returned no subscribable markets"
                + (f" (row keys={keys})" if keys else "")
            )
        print(f"[ORBIT] Subscribed to {added} live markets")
        self._last_catalogue_refresh = time.monotonic()
        self._closed = False
        if last_page:
            self._start_catalogue_refresh()
        elif self._bootstrap_task is None or self._bootstrap_task.done():
            self._bootstrap_task = asyncio.create_task(
                self._bootstrap_remaining_pages(),
                name="orbit-catalogue-bootstrap",
            )
        return len(self._subscribed_ids)

    async def _bootstrap_remaining_pages(self):
        try:
            page = 1
            while page <= 40 and not self._closed:
                markets, last_page = await asyncio.to_thread(fetch_live_page, page)
                if not markets:
                    break
                added = await self._subscribe_markets(markets)
                if added:
                    print(
                        f"[ORBIT] Catalogue page {page}: subscribed to "
                        f"{added} new market(s) "
                        f"(total {len(self._subscribed_ids)})"
                    )
                else:
                    break
                page += 1
                if last_page:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(
                f"[ORBIT] WARNING: Remaining catalogue pages failed "
                f"({type(exc).__name__}: {exc}); live session continues"
            )
        self._start_catalogue_refresh()

    def _start_catalogue_refresh(self):
        if self._closed:
            return
        if self._catalogue_task is None or self._catalogue_task.done():
            self._catalogue_task = asyncio.create_task(
                self._catalogue_refresh_loop(),
                name="orbit-catalogue-refresh",
            )

    async def _catalogue_refresh_loop(self):
        """
        Periodically discover new live markets on the EXISTING
        websocket. Failures here must not tear down the price feed.

        The first refresh is delayed by a full interval so it cannot
        overlap the initial subscribe burst (live soak: a REST refresh
        at t+60s reset the remote connection and the websocket died
        immediately afterward).
        """
        try:
            await asyncio.sleep(CATALOGUE_REFRESH_SECONDS)
        except asyncio.CancelledError:
            raise

        while not self._closed:
            try:
                added = await self._refresh_catalogue()
                if added:
                    print(
                        f"[ORBIT] Catalogue refresh: subscribed to "
                        f"{added} new market(s) "
                        f"(total {len(self._subscribed_ids)})"
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(
                    f"[ORBIT] WARNING: Catalogue refresh failed "
                    f"({type(exc).__name__}: {exc}); live session continues"
                )

            try:
                await asyncio.sleep(CATALOGUE_REFRESH_SECONDS)
            except asyncio.CancelledError:
                raise

    async def _refresh_catalogue(self):
        markets = list(await asyncio.to_thread(get_all_live_markets))
        if self._inplay_from_sport_page:
            try:
                markets.extend(await asyncio.to_thread(fetch_soccer_inplay_markets))
            except Exception as exc:
                print(
                    "[ORBIT] WARNING: In-play sport page refresh failed "
                    f"({type(exc).__name__}: {exc})"
                )
        self._last_catalogue_refresh = time.monotonic()
        # Prepare before storing. Writing the raw row here used to wipe
        # home/away names the parser needs, so every later frame was
        # skipped and the book went stale.
        return await self._subscribe_markets(markets)

    async def _maybe_refresh_catalogue(self):
        """
        Kept for tests that call receive_next() without
        connect_and_subscribe(). The live worker uses the background
        loop instead so REST cannot stall websocket reads.
        """
        if (
            time.monotonic() - self._last_catalogue_refresh
            < CATALOGUE_REFRESH_SECONDS
        ):
            return 0

        return await self._refresh_catalogue()

    async def receive_next(self):
        """
        Wait for and process exactly one incoming websocket frame.

        Returns the list of MatchOdds (BACK and/or LAY, whichever are
        fully quoted) produced from that single frame, or an empty
        list if the frame wasn't a usable market-price update (SockJS
        heartbeat, or a market outside our catalogue).

        Sets last_frame_kind so the worker can tell heartbeats apart
        from odds. Raises only when the socket is actually gone or
        silent of ALL frames (including heartbeats).
        """

        raw = await asyncio.wait_for(
            self.client.receive(),
            timeout=SOCKET_SILENCE_SECONDS,
        )

        self._last_activity_at = time.monotonic()

        if raw is None:
            self.last_frame_kind = "ignored"
            raise ConnectionError("Orbit websocket closed by server.")

        if is_orbit_heartbeat(raw):
            self.last_frame_kind = "heartbeat"
            return []

        if not isinstance(raw, dict) or "id" not in raw:
            self.last_frame_kind = "ignored"
            return []

        market_id = str(raw["id"])

        if market_id not in self._catalogue:
            self.last_frame_kind = "ignored"
            self._skipped_frames += 1
            return []

        cache = self._runner_ladders.setdefault(market_id, {})
        rc_rows = raw.get("rc") if isinstance(raw.get("rc"), list) else []
        if _market_status(raw) in _TERMINAL_MARKET_STATUSES:
            # The book closed or suspended this market. Drop it now so
            # the last quoted card cannot stay up.
            self._runner_ladders.pop(market_id, None)
            self._matches_by_market.pop(market_id, None)
            self.last_frame_kind = "odds"
            return []
        if raw.get("img") is True and not rc_rows:
            # An image flag with no runners is not a price update and
            # must not refresh odds freshness or wipe the ladders.
            self.last_frame_kind = "ignored"
            return list(self._matches_by_market.get(market_id, []))
        if raw.get("img") is True and rc_rows:
            # Full image with runners: rc is the complete runner set.
            # An img frame with no runners is not a snapshot, so the
            # cached ladders stay. A runner omitted from a non-empty
            # image is a genuine removal.
            cache.clear()
            self._full_snapshots += 1
            self._last_full_snapshot_at = time.time()
        elif "rc" in raw:
            self._deltas += 1
            self._last_delta_at = time.time()

        try:
            parsed = OrbitParser.parse(
                raw,
                self._catalogue[market_id],
                runner_cache=cache,
            )

            matches = OrbitAdapter.to_match_odds_both_sides(parsed)

        except (KeyError, ValueError, TypeError) as exc:
            # A single market's catalogue entry can be malformed or
            # incomplete without the persistent websocket session
            # itself being unhealthy. Skipping just this frame is a
            # parser failure, not a connection failure.
            print(
                f"[ORBIT] Skipping market {market_id}: "
                f"{type(exc).__name__}: {exc}"
            )
            self.last_frame_kind = "ignored"
            self._skipped_frames += 1
            return []

        if matches:
            self._matches_by_market[market_id] = matches
            self.last_frame_kind = "odds"
        else:
            # A full image is the complete runner set. If it is not
            # fully quoted, drop this market's last snapshot instead of
            # keeping a stale 1X2. Deltas with empty matches leave the
            # previous snapshot (partial rc must not wipe the market).
            if raw.get("img") is True:
                self._matches_by_market.pop(market_id, None)
            self.last_frame_kind = "ignored"

        return matches

    async def resubscribe_all(self):
        """
        Lightweight recovery: re-send subscribe messages on the SAME
        websocket. Used when heartbeats are still flowing but odds have
        gone quiet -- does not open a new socket or re-fetch REST.
        """
        sent = 0
        for market_id in list(self._subscribed_ids):
            market = self._catalogue.get(market_id)
            if not market:
                continue
            event = market.get("event") or {}
            event_id = event.get("id")
            if not event_id:
                continue
            await self.client.subscribe(market_id, event_id)
            sent += 1
        return sent

    async def close(self):
        self._closed = True

        for attr in ("_bootstrap_task", "_catalogue_task"):
            task = getattr(self, attr, None)
            setattr(self, attr, None)
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        try:
            await self.client.close()
        except Exception:
            pass

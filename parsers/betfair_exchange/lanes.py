"""Live and prematch collection used by the local collector.

Live uses the reconstructed bymarket poll. Prematch discovers market ids
from competition pages in batches of five, then polls those ids every
180 seconds in groups of 12. The old ExchangeWorker remains available.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from parsers.betfair_exchange.book import ExchangeBook
from parsers.betfair_exchange.catalogue import CatalogueError, MarketInfo, RunnerInfo, parse_catalogue
from parsers.betfair_exchange.chrome_session import ChromeBridge
from parsers.betfair_exchange.constants import INPLAY_PAGE_URL
from parsers.betfair_exchange.fetch import ExchangeTransport, FetchError
from parsers.betfair_exchange.local_collector import _log
from parsers.betfair_exchange.market_library import LIBRARY_PATH, load_markets, save_markets
from parsers.betfair_exchange.prices import PriceError, named_markets, parse_prices
from parsers.betfair_exchange.chrome_session import request_headers
from parsers.betfair_exchange.urls import competition_search_body, facet_url, search_body

LIVE_POLL_SECONDS = 1.5
LIVE_DISCOVERY_SECONDS = 15.0
PREMATCH_POLL_SECONDS = 180.0
PREMATCH_DISCOVERY_SECONDS = 30 * 60
PREMATCH_BATCH = 5
PREMATCH_POLL_CHUNK = 12
LINKS_FILE = Path(__file__).with_name("competition_links.txt")
FOOTBALL_PAGE = "https://www.betfair.ro/exchange/plus/en/football-betting-1"


class LaneBook:
    def __init__(self, book: ExchangeBook):
        self._book = book
        self.cycling = False


def load_competition_links() -> list[str]:
    if not LINKS_FILE.exists():
        return []
    links = []
    seen = set()
    for line in LINKS_FILE.read_text(encoding="utf-8").splitlines():
        url = line.strip()
        if not url or url.startswith("#") or url in seen:
            continue
        seen.add(url)
        links.append(url)
    return links


def _names_from_body(body: dict) -> list[MarketInfo]:
    """Turn a rich prematch response into a catalogue the book can publish."""
    from datetime import datetime, timezone

    markets = []
    for row in named_markets(body):
        runners = {}
        home = away = draw = None
        for runner in row["runners"]:
            name = runner["name"]
            role = "DRAW" if name.lower() == "the draw" or runner["selection_id"] == 58805 else ""
            if not role and runner["sort_priority"] == 1:
                role = "HOME"
                home = name
            elif not role and runner["sort_priority"] == 2:
                role = "AWAY"
                away = name
            if role == "DRAW":
                draw = name
            runners[runner["selection_id"]] = RunnerInfo(
                selection_id=runner["selection_id"],
                name=name,
                role=role,
                status=runner["status"],
                handicap=0.0,
                sort_priority=runner["sort_priority"],
            )
        if home is None or away is None or draw is None:
            continue
        kickoff = row["kickoff"]
        try:
            stamp = datetime.fromisoformat(str(kickoff).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        markets.append(
            MarketInfo(
                market_id=row["market_id"],
                event_id=row["event_id"] or 0,
                event_name=row["event_name"],
                competition_id=None,
                competition="",
                home=home,
                away=away,
                kickoff=stamp,
                inplay=row["inplay"],
                status=row["status"],
                market_type="MATCH_ODDS",
                runners=runners,
            )
        )
    return markets



_FLAG_STATE = (
    "status",
    "inplay",
    "betDelay",
    "bspReconciled",
    "complete",
    "crossMatching",
    "runnersVoidable",
    "numberOfActiveRunners",
    "numberOfRunners",
    "numberOfWinners",
)


def market_flags(body: dict) -> dict:
    """Flags only. Prices, sizes and matched totals are left out on purpose."""
    found = {}
    if not isinstance(body, dict):
        return found
    for event_type in body.get("eventTypes") or []:
        if not isinstance(event_type, dict):
            continue
        for event in event_type.get("eventNodes") or []:
            if not isinstance(event, dict):
                continue
            for node in event.get("marketNodes") or []:
                if not isinstance(node, dict):
                    continue
                market_id = str(node.get("marketId") or "")
                if not market_id:
                    continue
                state = node.get("state") if isinstance(node.get("state"), dict) else {}
                flags = {
                    "delayed": node.get("isMarketDataDelayed") is True,
                    "virtual": node.get("isMarketDataVirtual") is True,
                    "indicative": body.get("indicative") if isinstance(body.get("indicative"), bool) else None,
                }
                for key in _FLAG_STATE:
                    flags[key] = state.get(key)
                runners = {}
                for runner in node.get("runners") or []:
                    if not isinstance(runner, dict) or runner.get("selectionId") is None:
                        continue
                    runner_state = runner.get("state") if isinstance(runner.get("state"), dict) else {}
                    runners[str(runner.get("selectionId"))] = runner_state.get("status")
                flags["runnerStatus"] = runners
                found[market_id] = flags
    return found


def flag_report(previous: dict | None, current: dict, *, responses: int = 0) -> list[str]:
    virtual = sum(1 for row in current.values() if row.get("virtual"))
    non_virtual = len(current) - virtual
    delayed = sum(1 for row in current.values() if row.get("delayed"))
    lines = [
        f"LIVE responses: {responses} bymarket response(s)",
        f"LIVE markets: {len(current)} total, {virtual} virtual, {non_virtual} non-virtual, {delayed} delayed",
    ]
    if previous is None:
        lines.append("LIVE flag changes: first response, no previous flags")
        return lines
    changes = []
    for market_id in sorted(set(previous) | set(current)):
        old = previous.get(market_id)
        new = current.get(market_id)
        if old is None:
            changes.append(
                f"  {market_id} appeared virtual={new.get('virtual')} "
                f"delayed={new.get('delayed')} status={new.get('status')} inplay={new.get('inplay')}"
            )
            continue
        if new is None:
            changes.append(f"  {market_id} dropped")
            continue
        for key in ("delayed", "virtual", "indicative", *_FLAG_STATE):
            if old.get(key) != new.get(key):
                changes.append(f"  {market_id} {key} {old.get(key)} -> {new.get(key)}")
        old_runners = old.get("runnerStatus") or {}
        new_runners = new.get("runnerStatus") or {}
        for selection_id in sorted(set(old_runners) | set(new_runners), key=str):
            if old_runners.get(selection_id) != new_runners.get(selection_id):
                changes.append(
                    f"  {market_id} runner {selection_id} status "
                    f"{old_runners.get(selection_id)} -> {new_runners.get(selection_id)}"
                )
    if changes:
        lines.append("LIVE flag changes:")
        lines.extend(changes)
    else:
        lines.append("LIVE flag changes: none")
    return lines


def _apply(book: ExchangeBook, http: ExchangeTransport, ids: list[str], chunk: int, *, prematch: bool = False, capture: list | None = None) -> None:
    if not ids:
        return
    parsed = []
    failed: set[str] = set()
    currency = None
    key = http.resolve_key()
    for offset in range(0, len(ids), chunk):
        batch = http._one_batch(key, ids[offset : offset + chunk], prematch=prematch)
        if prematch and batch is not None and isinstance(batch.body, dict):
            named = _names_from_body(batch.body)
            if named:
                book.apply_names(named)
        if batch is None or batch.error or not isinstance(batch.body, dict):
            failed.update(batch.market_ids if batch else ids[offset : offset + chunk])
            continue
        try:
            payload = parse_prices(batch.body)
        except PriceError:
            failed.update(batch.market_ids)
            continue
        returned = {market.market_id for market in payload.markets}
        omitted = [market_id for market_id in batch.market_ids if market_id not in returned]
        if omitted:
            book.unpublish(omitted)
        currency = payload.currency or currency
        parsed.extend(payload.markets)
        if capture is not None:
            capture.append(batch.body)
    book.apply_prices(parsed, currency, datetime.now(timezone.utc), failed)
    if failed:
        book.mark_failed(list(failed))


def _discover_live(bridge: ChromeBridge, key: str) -> list:
    url = facet_url(key)
    body = search_body(in_play_only=True)
    payload = bridge.call(lambda session: session.fetch_json("POST", url, body))
    markets = parse_catalogue(payload)
    flagged = [market for market in markets if market.inplay]
    return flagged or markets


def _catalogue_shape(payload) -> str:
    if not isinstance(payload, dict):
        return type(payload).__name__
    attachments = payload.get("attachments")
    if not isinstance(attachments, dict):
        return "no attachments"
    markets = attachments.get("markets")
    events = attachments.get("events")
    return (
        f"markets={len(markets) if isinstance(markets, dict) else 0} "
        f"events={len(events) if isinstance(events, dict) else 0}"
    )


def _competition_id(url: str) -> int | None:
    tail = url.rstrip("/").rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else None


def _open_batch(session, urls: list[str]):
    pages = []
    for url in urls:
        page = session._opener()
        try:
            page.bring_to_front()
        except Exception:
            pass
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        pages.append(page)
        _log(f"PREMATCH tab open {url}")
    return pages


def _capture_open_page(session, page, url: str) -> list:
    """Read market ids from an already open competition tab, then close it."""
    found: list = []
    try:
        competition_id = _competition_id(url)
        if competition_id is None:
            _log(f"PREMATCH {url} has no competition id")
            return found
        key = session.app_key()
        body = competition_search_body(competition_id)
        headers = request_headers({"X-Application": key}, method="POST")
        result = page.evaluate(
            """async ({url, body, headers}) => {
              const response = await fetch(url, {
                method: "POST",
                credentials: "include",
                headers,
                body: JSON.stringify(body)
              });
              return {status: response.status, text: await response.text()};
            }""",
            {"url": facet_url(key), "body": body, "headers": headers},
        )
        payload = None
        if isinstance(result, dict) and result.get("text"):
            payload = json.loads(result["text"])
        parsed = []
        if isinstance(payload, dict):
            parsed = [market for market in parse_catalogue(payload) if not market.inplay]
        _log(
            f"PREMATCH {url} competition={competition_id} "
            f"status={result.get('status') if isinstance(result, dict) else None} "
            f"{_catalogue_shape(payload)} parsed={len(parsed)}"
        )
        if parsed:
            found = parsed
            _log(f"PREMATCH {url} intercepted marketids={len(found)}; closing tab")
        else:
            _log(f"PREMATCH {url} no market-id response; closing tab")
    except Exception as exc:
        _log(f"PREMATCH {url} did not yield a catalogue ({exc})")
    finally:
        try:
            page.close()
            _log(f"PREMATCH tab closed {url}")
        except Exception:
            pass
    return found


def _competition_links_from_page(session) -> list[str]:
    page = session._opener()
    try:
        page.goto(FOOTBALL_PAGE, wait_until="domcontentloaded", timeout=45000)
        hrefs = page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href]'))
                .map((node) => node.href)
                .filter((href) => href.includes('/football/') || href.includes('competition'))"""
        )
    except Exception as exc:
        _log(f"PREMATCH competition page was not readable ({exc})")
        try:
            page.close()
        except Exception:
            pass
        return []
    try:
        page.close()
    except Exception:
        pass
    links = []
    seen = set()
    for href in hrefs or []:
        if not isinstance(href, str) or "betfair" not in href or href in seen:
            continue
        if "/inplay" in href or href.rstrip("/").endswith("football-betting-1"):
            continue
        seen.add(href)
        links.append(href)
    return links


def discover_prematch(bridge: ChromeBridge) -> list:
    links = load_competition_links()
    if not links:
        _log("PREMATCH competition file is empty; reading links from the football page")
        links = bridge.call(_competition_links_from_page)
    if not links:
        _log("PREMATCH no competition links")
        return []
    found = {}
    for offset in range(0, len(links), PREMATCH_BATCH):
        batch = links[offset : offset + PREMATCH_BATCH]
        _log(f"PREMATCH opening batch {offset // PREMATCH_BATCH + 1} tabs={len(batch)}")
        pages = bridge.call(lambda session, links=batch: _open_batch(session, links), timeout=180)
        for page, url in zip(pages or [], batch):
            for market in bridge.call(
                lambda session, open_page=page, link=url: _capture_open_page(session, open_page, link),
                timeout=90,
            ):
                found[market.market_id] = market
        _log(f"PREMATCH batch closed, library={len(found)}")
    markets = list(found.values())
    save_markets(markets)
    _log(f"PREMATCH library written markets={len(markets)} path={LIBRARY_PATH}")
    return markets


class CollectorLanes:
    """New live and prematch lanes. The old worker is not started."""

    def __init__(self, bridge: ChromeBridge):
        self.bridge = bridge
        self.live_book = ExchangeBook()
        self.prematch_book = ExchangeBook()
        self.live_view = LaneBook(self.live_book)
        self.prematch_view = LaneBook(self.prematch_book)
        self.http = ExchangeTransport(route="reconstructed-http")
        self._stop = threading.Event()
        self._live_discovery = 0.0
        self._prematch_discovery = 0.0
        self._prematch_poll = 0.0
        self._lock = threading.Lock()
        self._live_flags = None

    def start(self) -> None:
        try:
            self.bridge.call(
                lambda session: session._open_catalog_tab(INPLAY_PAGE_URL, capture_for_prematch=False)
            )
            _log("LIVE in-play tab opened")
        except Exception as exc:
            _log(f"LIVE in-play tab did not open ({exc})")
        try:
            key = self.bridge.call(lambda session: session.app_key())
            self.http._key = key
            self.http._key_source = "chrome"
        except Exception as exc:
            _log(f"application key was not available ({exc})")
        stored = load_markets()
        if stored:
            self.prematch_book.replace_catalogue(stored)
            _log(f"PREMATCH loaded library markets={len(stored)}")
        self._thread = threading.Thread(target=self._loop, name="betfair-lanes", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def live_matches(self):
        from parsers.betfair_exchange.constants import LIVE_QUOTE_MAX_AGE_SECONDS

        matches = self.live_book.publishable(
            want_inplay=True,
            max_age_seconds=LIVE_QUOTE_MAX_AGE_SECONDS,
            lane_is_live=True,
        )
        if not matches:
            reasons = getattr(self.live_book, "last_reject_reasons", {}) or {}
            samples = getattr(self.live_book, "last_reject_samples", {}) or {}
            detail = ", ".join(f"{key}={count}" for key, count in reasons.items()) or "none"
            sample = " ".join(f"{key}={value}" for key, value in samples.items())
            _log(f"LIVE publish blocked: {detail}" + (f" [{sample}]" if sample else ""))
        return matches

    def prematch_matches(self):
        from parsers.betfair_exchange.constants import PREMATCH_QUOTE_MAX_AGE_SECONDS

        return self.prematch_book.publishable(
            want_inplay=False, max_age_seconds=PREMATCH_QUOTE_MAX_AGE_SECONDS
        )

    def live_status(self) -> dict:
        return {"route": "reconstructed-http", "delayed": True, "virtual": True}

    def prematch_status(self) -> dict:
        return {"route": "reconstructed-http", "delayed": True, "virtual": True}

    def _loop(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            now = time.time()
            if now >= self._live_discovery or not self.live_book.market_ids():
                self._refresh_live()
                self._live_discovery = now + LIVE_DISCOVERY_SECONDS
            self._poll_live()
            if now >= self._prematch_discovery:
                self._refresh_prematch()
                self._prematch_discovery = now + PREMATCH_DISCOVERY_SECONDS
            if now >= self._prematch_poll:
                self._poll_prematch()
                self._prematch_poll = now + PREMATCH_POLL_SECONDS
            remaining = LIVE_POLL_SECONDS - (time.monotonic() - started)
            if remaining > 0:
                self._stop.wait(remaining)

    def _refresh_live(self) -> None:
        try:
            key = self.http.resolve_key()
            markets = _discover_live(self.bridge, key)
        except (FetchError, CatalogueError, TypeError, ValueError) as exc:
            _log(f"LIVE discovery failed ({exc})")
            return
        if markets:
            self.live_book.replace_catalogue(markets)
            _log(f"LIVE discovery markets={len(markets)}")
        elif self.live_book.market_ids():
            _log("LIVE empty discovery ignored; previous market ids kept")

    def _poll_live(self) -> None:
        bodies = []
        try:
            _apply(self.live_book, self.http, self.live_book.market_ids(), 8, capture=bodies)
        except FetchError as exc:
            _log(f"LIVE poll failed ({exc})")
            return
        current = {}
        for body in bodies:
            current.update(market_flags(body))
        lines = flag_report(self._live_flags, current, responses=len(bodies))
        self._live_flags = current
        self.live_view.last_flag_report = lines
        for line in lines:
            _log(line)

    def _refresh_prematch(self) -> None:
        try:
            markets = discover_prematch(self.bridge)
        except Exception as exc:
            _log(f"PREMATCH discovery failed ({exc})")
            return
        if markets:
            self.prematch_book.replace_catalogue(markets)

    def _poll_prematch(self) -> None:
        ids = self.prematch_book.market_ids()
        if not ids:
            return
        try:
            _apply(self.prematch_book, self.http, ids, PREMATCH_POLL_CHUNK, prematch=True)
            _log(f"PREMATCH polled markets={len(ids)} chunk={PREMATCH_POLL_CHUNK}")
        except FetchError as exc:
            _log(f"PREMATCH poll failed ({exc})")

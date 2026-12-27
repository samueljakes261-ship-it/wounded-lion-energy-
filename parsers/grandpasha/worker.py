"""Independent GrandPasha live and prematch workers.

Production lanes share one browser and two tabs. Odds arrive from
intercepted responses, not from a poll that replaces the book.
Tests inject a transport and keep the HTTP cycle.
"""

from __future__ import annotations

import threading
import time

from parsers.grandpasha.constants import (
    SITE,
    browser_collection,
    browser_sync_interval,
    enabled,
    group_ids,
    live_interval,
    prematch_interval,
)
from parsers.grandpasha.cycle import run_live_cycle, run_prematch_cycle
from parsers.grandpasha.decryptor import GrandpashaDecryptor
from parsers.grandpasha.fetch import GrandpashaTransport
from parsers.grandpasha.schedule import Lane, log


class _Book:
    def __init__(self, lane: str):
        self.lane = lane
        self._lock = threading.Lock()
        self._parts: dict[int, list] = {}
        self._state = {
            "matches": [],
            "status": "starting",
            "error": None,
            "last_update_at": None,
            "last_attempt_at": None,
            "consecutive_failures": 0,
            "consecutive_successes": 0,
            "reconnect_count": 0,
            "event_count": 0,
            "last_event_count": 0,
            "market_count": 0,
            "last_odds_count": 0,
        }

    def get_matches(self):
        with self._lock:
            return list(self._state["matches"])

    def get_status(self):
        with self._lock:
            return dict(self._state)

    def publish(self, polls, keep_ids: set[int] | None, started: float) -> None:
        ok = [poll for poll in polls if poll.ok]
        failed = [poll for poll in polls if not poll.ok]
        for poll in ok:
            self._parts[poll.key] = list(poll.matches)
            if poll.key and poll.key[0] == "sport":
                covered = {
                    match.tournament_id
                    for match in poll.matches
                    if match.tournament_id
                }
                for key in list(self._parts):
                    if (
                        key
                        and key[0] == "champ"
                        and str(key[1]) in covered
                    ):
                        self._parts.pop(key, None)
        if keep_ids is not None:
            keep = {("sport", sport_id) for sport_id in keep_ids}
            failed_keys = {poll.key for poll in failed}
            for key in list(self._parts):
                # A sport that left the live catalogue is dropped. A sport
                # whose request failed keeps the previous rows until
                # their collected_at goes stale in the engine.
                if key not in keep and key not in failed_keys:
                    self._parts.pop(key, None)
        matches = [match for rows in self._parts.values() for match in rows]
        now = time.time()
        with self._lock:
            self._state["last_attempt_at"] = now
            self._state["matches"] = matches
            self._state["event_count"] = len({m.event_id for m in matches})
            self._state["last_event_count"] = self._state["event_count"]
            self._state["market_count"] = len(matches)
            self._state["last_odds_count"] = len(matches)
            if ok:
                self._state["status"] = "running"
                self._state["error"] = (
                    None if not failed else f"{len(failed)} request(s) failed"
                )
                self._state["last_update_at"] = now
                self._state["consecutive_failures"] = 0
                self._state["consecutive_successes"] += 1
            else:
                self._state["status"] = "running" if matches else "error"
                self._state["error"] = failed[0].error if failed else "no events"
                self._state["consecutive_failures"] += 1
                self._state["consecutive_successes"] = 0
        duration_ms = int((time.monotonic() - started) * 1000)
        log(
            self.lane,
            f"submit events={self._state['event_count']} markets={len(matches)} "
            f"failed_requests={len(failed)} duration_ms={duration_ms}",
        )


class GrandpashaLiveWorker:
    def __init__(self, transport=None, decryptor=None, interval: float | None = None):
        self._transport = transport
        self._decryptor = decryptor or GrandpashaDecryptor()
        self._owned = None
        self._book = _Book("LIVE")
        self._sport_ids = [1]
        self._lane = Lane(
            "LIVE",
            _lane_interval(transport, interval, live_interval()),
            self._cycle,
            on_stop=self._close_transport,
        )

    def start(self) -> None:
        if not enabled() and self._transport is None:
            log("LIVE", "disabled (GRANDPASHA_ENABLED=0)")
            return
        log("LIVE", f"worker starting entry={SITE}")
        self._lane.start()

    def stop(self) -> None:
        self._lane.stop()
        with self._book._lock:
            self._book._state["status"] = "stopped"

    def get_matches(self):
        return self._book.get_matches()

    def get_status(self):
        return self._book.get_status()

    @property
    def _thread(self):
        return self._lane.thread

    def _cycle(self) -> None:
        if self._transport is None and browser_collection():
            self._browser_cycle("live")
            return
        started = time.monotonic()
        transport = self._transport or self._own_transport()
        cycle = run_live_cycle(transport, self._decryptor, self._sport_ids)
        if cycle.sports_ok:
            self._sport_ids = cycle.sport_ids
        keep = set(cycle.sport_ids) if cycle.sports_ok else None
        self._book.publish(cycle.polls, keep, started)

    def _own_transport(self):
        if self._owned is None:
            self._owned = GrandpashaTransport()
        return self._owned

    def _close_transport(self) -> None:
        if self._owned is not None:
            self._owned.close()
            self._owned = None
        _close_browser("live")

    def _browser_cycle(self, feed: str) -> None:
        _publish_browser(self, feed)


class GrandpashaPrematchWorker:
    def __init__(self, transport=None, decryptor=None, interval: float | None = None, groups=None):
        self._transport = transport
        self._decryptor = decryptor or GrandpashaDecryptor()
        self._groups = list(groups) if groups is not None else group_ids()
        self._owned = None
        self._book = _Book("PREMATCH")
        self._catalogue: dict[int, list] = {}
        self._lane = Lane(
            "PREMATCH",
            _lane_interval(transport, interval, prematch_interval()),
            self._cycle,
            on_stop=self._close_transport,
        )

    def start(self) -> None:
        if not enabled() and self._transport is None:
            log("PREMATCH", "worker starting skipped; GRANDPASHA_ENABLED=0")
            return
        log("PREMATCH", f"worker starting entry={SITE} groups={self._groups}")
        self._lane.start()

    def stop(self) -> None:
        self._lane.stop()
        with self._book._lock:
            self._book._state["status"] = "stopped"

    def get_matches(self):
        return self._book.get_matches()

    def get_status(self):
        return self._book.get_status()

    @property
    def _thread(self):
        return self._lane.thread

    def catalogue(self) -> list[dict]:
        rows = []
        for group_rows in self._catalogue.values():
            rows.extend(group_rows)
        return rows

    def _cycle(self) -> None:
        if self._transport is None and browser_collection():
            self._browser_cycle("prematch")
            return
        started = time.monotonic()
        transport = self._transport or self._own_transport()
        cycle = run_prematch_cycle(transport, self._decryptor, self._groups)
        failed = []
        for group in cycle.groups:
            if group.ok:
                self._catalogue[group.group_id] = list(group.tournaments)
            else:
                failed.append(group)
        names = ", ".join(
            f"{row['tournament_id']}:{row['tournament_en'] or row['tournament']}"
            for row in self.catalogue()
        )
        log(
            "PREMATCH",
            f"submit tournaments={len(self.catalogue())} "
            f"failed_groups={len(failed)} names={names}",
        )
        self._book.publish([], None, started)
        if any(group.ok for group in cycle.groups):
            with self._book._lock:
                self._book._state["status"] = "running"
                self._book._state["error"] = (
                    None if not failed else f"{len(failed)} group(s) failed"
                )
                self._book._state["last_update_at"] = time.time()
                self._book._state["event_count"] = 0
                self._book._state["consecutive_failures"] = 0

    def _own_transport(self):
        if self._owned is None:
            self._owned = GrandpashaTransport()
        return self._owned

    def _close_transport(self) -> None:
        if self._owned is not None:
            self._owned.close()
            self._owned = None
        _close_browser("prematch")

    def _browser_cycle(self, feed: str) -> None:
        _publish_browser(self, feed)


def _lane_interval(transport, explicit, http_default: float) -> float:
    if explicit is not None:
        return explicit
    if transport is None and browser_collection():
        return browser_sync_interval()
    return http_default


_STATUS_KEYS = (
    "intercepted",
    "responses",
    "decrypted",
    "parsed",
    "applied",
    "ignored_stale",
    "ignored_unrelated",
    "failed",
    "match_odds",
    "selections",
    "consecutive_failures",
    "consecutive_successes",
    "reconnect_count",
)


def _publish_browser(worker, feed: str) -> None:
    """Copy this tab's book into the worker. Does not reload a healthy tab."""
    from parsers.grandpasha.browser import shared_session

    session = shared_session()
    try:
        session.ensure()
        if session.tab_status.get(feed) not in {"open", "challenge", "booting"}:
            session.request_recover(feed)
    except Exception as exc:
        log(feed.upper(), f"browser cycle failed ({type(exc).__name__})")
        with worker._book._lock:
            worker._book._state["status"] = "error"
            worker._book._state["error"] = type(exc).__name__
            worker._book._state["last_attempt_at"] = time.time()
            worker._book._state["consecutive_failures"] = (
                worker._book._state.get("consecutive_failures", 0) + 1
            )
        return
    card = session.status(feed)
    matches = list(card.get("matches") or [])
    with worker._book._lock:
        state = worker._book._state
        state["matches"] = matches
        state["event_count"] = card.get("event_count") or 0
        state["last_event_count"] = state["event_count"]
        state["market_count"] = card.get("market_count") or 0
        state["last_odds_count"] = state["market_count"]
        state["last_attempt_at"] = time.time()
        state["last_update_at"] = card.get("last_update_at")
        state["error"] = card.get("error")
        state["tab"] = card.get("tab")
        state["page"] = card.get("page")
        state["last_navigation"] = card.get("last_navigation")
        for key in _STATUS_KEYS:
            if key in card:
                state[key] = card[key]
        tab = card.get("tab")
        if tab == "error":
            state["status"] = "error"
        elif tab == "open":
            state["status"] = "running"
        else:
            state["status"] = "starting"
    log(
        feed.upper(),
        f"tab={card.get('tab')} cdp={getattr(session, 'cdp', '') or '-'} "
        f"frames={card.get('frames') or '-'} url={card.get('page') or '-'} "
        f"intercepted={card.get('intercepted')} decrypted={card.get('decrypted')} "
        f"parsed={card.get('parsed')} events={card.get('event_count')} "
        f"match_odds={card.get('match_odds')} selections={card.get('selections')} "
        f"applied={card.get('applied')} stale={card.get('ignored_stale')} "
        f"failed={card.get('failed')}",
    )


def _close_browser(feed: str) -> None:
    from parsers.grandpasha.browser import active_session

    session = active_session()
    if session is None:
        return
    try:
        session.close_tab(feed)
    except Exception as exc:
        log(feed.upper(), f"tab close failed ({type(exc).__name__})")


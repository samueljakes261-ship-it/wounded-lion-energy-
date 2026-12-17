"""Independent GrandPasha live (4s) and prematch (90s) workers.

Each worker owns one lane thread, one browser tab, and one publish
lock. The live thread never waits on the prematch thread.
"""

from __future__ import annotations

import threading
import time

from parsers.grandpasha.browser import GrandpashaBrowser
from parsers.grandpasha.catalogue import championship_ids, load_navigation
from parsers.grandpasha.constants import (
    LIVE_PAGE,
    PREMATCH_PAGE,
    SITE,
    enabled,
    live_interval,
    prematch_interval,
)
from parsers.grandpasha.cycle import run_live_cycle, run_prematch_cycle
from parsers.grandpasha.decryptor import GrandpashaDecryptor
from parsers.grandpasha.schedule import Lane, log
from parsers.grandpasha.urls import championship_param


def _page(kind: str, navigation: list[dict]) -> str:
    if kind == "live" or not navigation:
        return LIVE_PAGE if kind == "live" else PREMATCH_PAGE
    row = navigation[0]
    return (
        "https://grandpashabet9100.com/tr/sport/pre-match/"
        f"?sport={row['sport']}&country={row['country']}&champ={row['champ']}"
    )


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
        self._browser = None
        self._book = _Book("LIVE")
        self._sport_ids = [1]
        self._lane = Lane(
            "LIVE",
            live_interval() if interval is None else interval,
            self._cycle,
            on_stop=self._close_browser,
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
        started = time.monotonic()
        transport = self._transport or self._own_browser()
        if transport is None:
            self._book.publish([], None, started)
            return
        cycle = run_live_cycle(transport, self._decryptor, self._sport_ids)
        if cycle.sports_ok:
            self._sport_ids = cycle.sport_ids
        keep = set(cycle.sport_ids) if cycle.sports_ok else None
        self._book.publish(cycle.polls, keep, started)

    def _own_browser(self):
        if self._browser is None:
            self._browser = GrandpashaBrowser("LIVE", LIVE_PAGE)
        return self._browser

    def _close_browser(self) -> None:
        if self._browser is not None:
            self._browser.close()
            self._browser = None


class GrandpashaPrematchWorker:
    def __init__(self, transport=None, decryptor=None, interval: float | None = None, navigation=None):
        self._transport = transport
        self._decryptor = decryptor or GrandpashaDecryptor()
        self._navigation = navigation if navigation is not None else load_navigation()
        self._browser = None
        self._book = _Book("PREMATCH")
        self._cursor = 0
        self._template: tuple[str, str] | None = None
        self._lane = Lane(
            "PREMATCH",
            prematch_interval() if interval is None else interval,
            self._cycle,
            on_stop=self._close_browser,
        )

    def start(self) -> None:
        if not enabled() and self._transport is None:
            log("PREMATCH", "worker starting skipped; GRANDPASHA_ENABLED=0")
            return
        log(
            "PREMATCH",
            f"worker starting championships={len(self._navigation)} "
            f"sports={sorted({row['sport'] for row in self._navigation})}",
        )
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

    def note_observed(self, urls: list[str]) -> None:
        ids = championship_ids(self._navigation)
        for url in urls:
            param = championship_param(url, ids)
            if param and "/prematch/" in url:
                self._template = (url, param)
                log("PREMATCH", f"observed championship parameter={param}")
                return

    def _cycle(self) -> None:
        started = time.monotonic()
        transport = self._transport or self._own_browser()
        if transport is None:
            self._book.publish([], None, started)
            return
        if self._browser is not None:
            self.note_observed(list(self._browser.observed))
        cycle = run_prematch_cycle(
            transport,
            self._decryptor,
            self._navigation,
            self._template,
            self._cursor,
        )
        self._cursor = cycle.cursor
        # Championship polls are keyed by championship id and must not
        # be wiped by the sport-id set from the sports list.
        self._book.publish(cycle.polls, None, started)
        log(
            "PREMATCH",
            f"discovery={cycle.discovery} requested={cycle.championships_requested} "
            f"deferred={cycle.championships_deferred}",
        )

    def _own_browser(self):
        if self._browser is None:
            self._browser = GrandpashaBrowser("PREMATCH", _page("prematch", self._navigation))
        return self._browser

    def _close_browser(self) -> None:
        if self._browser is not None:
            self._browser.close()
            self._browser = None


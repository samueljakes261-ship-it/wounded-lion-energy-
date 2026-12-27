"""GrandPasha live and prematch workers over direct HTTP.

Each lane has its own sport list, event book and diagnostics. A failed
request keeps the last known good rows for that sport. There is no
Chrome or CDP path.
"""

from __future__ import annotations

import threading
import time

from parsers.grandpasha.constants import (
    SITE,
    enabled,
    live_interval,
    prematch_interval,
)
from parsers.grandpasha.cycle import run_odds_cycle, run_prematch_championship_cycle, prematch_championship_ids
from parsers.grandpasha.decryptor import GrandpashaDecryptor
from parsers.grandpasha.fetch import GrandpashaTransport
from parsers.grandpasha.schedule import Lane, log


class _Book:
    def __init__(self, lane: str):
        self.lane = lane
        self._lock = threading.Lock()
        self._parts: dict[tuple, list] = {}
        self._state = self._empty_state()

    @staticmethod
    def _empty_state() -> dict:
        return {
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
            "transport": "http",
            "last_request_at": None,
            "last_catalogue_at": None,
            "last_odds_at": None,
            "last_http_status": None,
            "last_body_bytes": 0,
            "sport_count": 0,
            "sport_ids": [],
            "requests_attempted": 0,
            "requests_successful": 0,
            "requests_failed": 0,
            "payloads_found": 0,
            "decrypt_calls": 0,
            "decrypt_successes": 0,
            "parse_successes": 0,
            "events_parsed": 0,
            "tournaments": 0,
            "match_odds_markets": 0,
            "complete_1x2": 0,
            "home_selections": 0,
            "draw_selections": 0,
            "away_selections": 0,
            "catalogue_ok": False,
        }

    def get_matches(self):
        with self._lock:
            return list(self._state["matches"])

    def get_status(self):
        with self._lock:
            return dict(self._state)

    def publish(self, cycle, started: float) -> None:
        ok = [poll for poll in cycle.polls if poll.ok]
        failed = [poll for poll in cycle.polls if not poll.ok]
        for poll in ok:
            self._parts[poll.key] = list(poll.matches)
        keep = {("sport", sport_id) for sport_id in cycle.sport_ids} if cycle.sports_ok else None
        failed_keys = {poll.key for poll in failed}
        if keep is not None:
            for key in list(self._parts):
                if key not in keep and key not in failed_keys:
                    self._parts.pop(key, None)
        matches = [match for rows in self._parts.values() for match in rows]
        now = time.time()
        complete = sum(poll.complete_1x2 for poll in ok)
        home = sum(poll.home for poll in ok)
        draw = sum(poll.draw for poll in ok)
        away = sum(poll.away for poll in ok)
        tournaments = set()
        for poll in ok:
            tournaments.update(poll.championships)
        with self._lock:
            self._state["last_attempt_at"] = now
            self._state["last_request_at"] = now
            self._state["matches"] = matches
            self._state["event_count"] = len({m.event_id for m in matches})
            self._state["last_event_count"] = self._state["event_count"]
            self._state["market_count"] = len(matches)
            self._state["last_odds_count"] = len(matches)
            self._state["sport_count"] = cycle.sport_count
            self._state["sport_ids"] = list(cycle.sport_ids)
            self._state["catalogue_ok"] = cycle.sports_ok
            self._state["last_catalogue_at"] = now if cycle.sports_ok else self._state["last_catalogue_at"]
            self._state["last_http_status"] = cycle.catalogue_status
            self._state["last_body_bytes"] = cycle.catalogue_bytes
            self._state["requests_attempted"] = 1 + len(cycle.polls)
            self._state["requests_successful"] = int(cycle.sports_ok) + len(ok)
            self._state["requests_failed"] = (0 if cycle.sports_ok else 1) + len(failed)
            self._state["payloads_found"] = sum(1 for poll in cycle.polls if poll.payload_found)
            self._state["decrypt_calls"] = sum(1 for poll in cycle.polls if poll.payload_found)
            self._state["decrypt_successes"] = sum(1 for poll in cycle.polls if poll.decrypted)
            self._state["parse_successes"] = sum(1 for poll in cycle.polls if poll.parsed)
            self._state["events_parsed"] = sum(poll.events for poll in ok)
            self._state["tournaments"] = len(tournaments)
            self._state["match_odds_markets"] = complete
            self._state["complete_1x2"] = complete
            self._state["home_selections"] = home
            self._state["draw_selections"] = draw
            self._state["away_selections"] = away
            odds_ok = any(poll.ok and poll.matches for poll in cycle.polls)
            if odds_ok:
                self._state["status"] = "running"
                self._state["error"] = None if not failed else f"{len(failed)} request(s) failed"
                self._state["last_update_at"] = now
                self._state["last_odds_at"] = now
                self._state["consecutive_failures"] = 0
                self._state["consecutive_successes"] += 1
            elif cycle.sports_ok:
                self._state["status"] = "running" if matches else "degraded"
                self._state["error"] = "catalogue ok, no odds"
                self._state["consecutive_failures"] += 1
                self._state["consecutive_successes"] = 0
            else:
                self._state["status"] = "error" if not matches else "running"
                self._state["error"] = failed[0].error if failed else "catalogue failed"
                self._state["consecutive_failures"] += 1
                self._state["consecutive_successes"] = 0
        duration_ms = int((time.monotonic() - started) * 1000)
        log(
            self.lane,
            f"submit events={self._state['event_count']} markets={len(matches)} "
            f"1x2={complete} failed_requests={len(failed)} duration_ms={duration_ms}",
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
            live_interval() if interval is None else interval,
            self._cycle,
            on_stop=self._close_transport,
        )

    def start(self) -> None:
        if not enabled() and self._transport is None:
            log("LIVE", "disabled (GRANDPASHA_ENABLED=0)")
            return
        log("LIVE", f"worker starting entry={SITE} transport=http")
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
        transport = self._transport or self._own_transport()
        cycle = run_odds_cycle("live", transport, self._decryptor, self._sport_ids)
        if cycle.sports_ok:
            self._sport_ids = cycle.sport_ids
        self._book.publish(cycle, started)

    def _own_transport(self):
        if self._owned is None:
            self._owned = GrandpashaTransport()
        return self._owned

    def _close_transport(self) -> None:
        if self._owned is not None:
            self._owned.close()
            self._owned = None


class GrandpashaPrematchWorker:
    def __init__(self, transport=None, decryptor=None, interval: float | None = None, groups=None):
        self._transport = transport
        self._decryptor = decryptor or GrandpashaDecryptor()
        self._groups = list(groups) if groups is not None else []
        self._owned = None
        self._book = _Book("PREMATCH")
        self._sport_ids = [1]
        self._championship_ids = prematch_championship_ids()
        self._catalogue: dict[int, list] = {}
        self._lane = Lane(
            "PREMATCH",
            prematch_interval() if interval is None else interval,
            self._cycle,
            on_stop=self._close_transport,
        )

    def start(self) -> None:
        if not enabled() and self._transport is None:
            log("PREMATCH", "worker starting skipped; GRANDPASHA_ENABLED=0")
            return
        log("PREMATCH", f"worker starting entry={SITE} transport=http")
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
        started = time.monotonic()
        transport = self._transport or self._own_transport()
        cycle = run_prematch_championship_cycle(
            transport, self._decryptor, self._championship_ids
        )
        self._book.publish(cycle, started)

    def _own_transport(self):
        if self._owned is None:
            self._owned = GrandpashaTransport()
        return self._owned

    def _close_transport(self) -> None:
        if self._owned is not None:
            self._owned.close()
            self._owned = None

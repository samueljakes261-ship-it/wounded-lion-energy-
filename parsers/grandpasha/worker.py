"""Independent GrandPasha live (4s) and prematch (90s) workers.

Each worker owns one lane thread and one HTTP session. Neither opens a
Chrome tab. A Cloudflare block uses a GrandPasha page that is already
open. The live thread never waits on the prematch thread.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from parsers.grandpasha.constants import (
    SITE,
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
        self._parts: dict[tuple, list] = {}
        self._part_cycle: dict[tuple, int] = {}
        self._latest_cycle: int | None = None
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

    def publish(
        self,
        polls,
        keep_ids: set[int] | None,
        started: float,
        cycle_id: int | None = None,
        retain_keys: set | None = None,
    ) -> None:
        if (
            cycle_id is not None
            and self._latest_cycle is not None
            and cycle_id < self._latest_cycle
        ):
            log(
                self.lane,
                f"ignore stale cycle={cycle_id} current={self._latest_cycle}",
            )
            return
        if cycle_id is not None:
            self._latest_cycle = cycle_id
        ok = [poll for poll in polls if poll.ok]
        failed = [poll for poll in polls if not poll.ok]
        for poll in ok:
            # A slower, earlier poll must not replace a sport board
            # that a later poll has already published.
            if (
                cycle_id is not None
                and poll.key in self._part_cycle
                and cycle_id < self._part_cycle[poll.key]
            ):
                log(
                    self.lane,
                    f"ignore stale cycle={cycle_id} "
                    f"key={poll.key} current={self._part_cycle[poll.key]}",
                )
                continue
            self._parts[poll.key] = list(poll.matches)
            if cycle_id is not None:
                self._part_cycle[poll.key] = cycle_id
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
                    self._part_cycle.pop(key, None)
        if retain_keys is not None:
            failed_keys = {poll.key for poll in failed}
            for key in list(self._parts):
                if key not in retain_keys and key not in failed_keys:
                    self._parts.pop(key, None)
                    self._part_cycle.pop(key, None)
        matches = _newest_rows(
            [match for rows in self._parts.values() for match in rows]
        )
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


def _newest_rows(matches: list) -> list:
    """One row per event, market and line. The newer collection wins."""
    chosen = {}
    order = []
    for match in matches:
        key = (getattr(match, "event_id", None), match.market, match.line)
        current = chosen.get(key)
        if current is None:
            chosen[key] = match
            order.append(key)
            continue
        if _collected(match) >= _collected(current):
            chosen[key] = match
    return [chosen[key] for key in order]


def _collected(match) -> datetime:
    stamp = getattr(match, "collected_at", None)
    if isinstance(stamp, datetime):
        if stamp.tzinfo is None:
            return stamp.replace(tzinfo=timezone.utc)
        return stamp
    return datetime.min.replace(tzinfo=timezone.utc)


class GrandpashaLiveWorker:
    def __init__(self, transport=None, decryptor=None, interval: float | None = None):
        self._transport = transport
        self._decryptor = decryptor or GrandpashaDecryptor()
        self._owned = None
        self._book = _Book("LIVE")
        self._sport_ids = [1]
        self._cycle_id = 0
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
        self._cycle_id += 1
        cycle_id = self._cycle_id
        transport = self._transport or self._own_transport()
        cycle = run_live_cycle(transport, self._decryptor, self._sport_ids)
        if cycle.sports_ok:
            self._sport_ids = cycle.sport_ids
        keep = set(cycle.sport_ids) if cycle.sports_ok else None
        self._book.publish(cycle.polls, keep, started, cycle_id=cycle_id)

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
        self._groups = list(groups) if groups is not None else group_ids()
        self._owned = None
        self._book = _Book("PREMATCH")
        self._catalogue: dict[int, list] = {}
        self._cycle_id = 0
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
        self._cycle_id += 1
        retain = None
        if any(group.ok for group in cycle.groups):
            # Successful tournaments replace their rows. A failed price
            # request is kept by publish() until the next good response.
            # A tournament that left the catalogue is dropped.
            retain = {poll.key for poll in cycle.polls if poll.ok}
        self._book.publish(
            cycle.polls,
            None,
            started,
            cycle_id=self._cycle_id,
            retain_keys=retain,
        )
        if any(group.ok for group in cycle.groups):
            event_failed = [poll for poll in cycle.polls if not poll.ok]
            with self._book._lock:
                self._book._state["status"] = "running"
                problems = []
                if failed:
                    problems.append(f"{len(failed)} group(s) failed")
                if event_failed:
                    problems.append(f"{len(event_failed)} tournament price request(s) failed")
                self._book._state["error"] = "; ".join(problems) or None
                self._book._state["last_update_at"] = time.time()
                self._book._state["consecutive_failures"] = 0

    def _own_transport(self):
        if self._owned is None:
            self._owned = GrandpashaTransport()
        return self._owned

    def _close_transport(self) -> None:
        if self._owned is not None:
            self._owned.close()
            self._owned = None


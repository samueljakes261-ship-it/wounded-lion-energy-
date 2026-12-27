"""Latest GrandPasha odds for one feed.

A later response replaces only the event/market rows it actually
contains. An older source timestamp cannot overwrite a newer price.
Rows that the response does not mention are left in place.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass


def row_key(match) -> tuple:
    return (str(match.event_id), match.market, match.line)


@dataclass
class _Stored:
    match: object
    source_ts: float | None
    receipt: int


class OddsBook:
    def __init__(self, feed: str):
        self.feed = feed
        self._lock = threading.Lock()
        self._rows: dict[tuple, _Stored] = {}
        self._receipt = 0
        self.intercepted = 0
        self.responses = 0
        self.decrypted = 0
        self.parsed = 0
        self.applied = 0
        self.ignored_stale = 0
        self.failed = 0
        self.ignored_unrelated = 0
        self.events_seen = 0
        self.match_odds = 0
        self.selections = 0
        self.last_update_at: float | None = None
        self.last_attempt_at: float | None = None
        self.last_error: str | None = None
        self._consecutive_failures = 0

    def note(self, kind: str, detail: str | None = None) -> None:
        with self._lock:
            self.last_attempt_at = time.time()
            if kind == "intercepted":
                self.intercepted += 1
            elif kind == "response":
                self.responses += 1
            elif kind == "decrypted":
                self.decrypted += 1
                self._consecutive_failures = 0
            elif kind == "parsed":
                self.parsed += 1
            elif kind == "unrelated":
                self.ignored_unrelated += 1
            elif kind == "failed":
                self.failed += 1
                self._consecutive_failures += 1
                if detail:
                    self.last_error = detail[:160]
            elif kind == "empty":
                self.responses += 1

    def apply(
        self,
        matches,
        *,
        source_ts: float | None,
        remove_event_ids=(),
        remove_keys=(),
        events_seen: int = 0,
        match_odds: int = 0,
        selections: int = 0,
    ) -> dict:
        applied = 0
        ignored = 0
        removed = 0
        with self._lock:
            self._receipt += 1
            receipt = self._receipt
            self.last_attempt_at = time.time()
            self.parsed += 1
            for match in matches:
                key = row_key(match)
                current = self._rows.get(key)
                if current is not None and not _is_newer(source_ts, current.source_ts):
                    ignored += 1
                    continue
                self._rows[key] = _Stored(match, source_ts, receipt)
                applied += 1
            if _is_newer(source_ts, self._newest_ts_unlocked(remove_event_ids, remove_keys)):
                for event_id in remove_event_ids:
                    for key in [key for key in self._rows if key[0] == str(event_id)]:
                        self._rows.pop(key, None)
                        removed += 1
                for key in remove_keys:
                    if key in self._rows:
                        self._rows.pop(key, None)
                        removed += 1
            else:
                ignored += len(tuple(remove_event_ids)) + len(tuple(remove_keys))
            self.applied += applied
            self.ignored_stale += ignored
            self.events_seen = events_seen
            self.match_odds = match_odds
            self.selections = selections
            if applied or removed:
                self._consecutive_failures = 0
                self.last_update_at = time.time()
                self.last_error = None
        return {"applied": applied, "ignored": ignored, "removed": removed}

    def matches(self):
        with self._lock:
            return [row.match for row in self._rows.values()]

    def _newest_ts_unlocked(self, event_ids, keys) -> float | None:
        wanted = {str(event_id) for event_id in event_ids}
        wanted_keys = set(keys)
        stamps = []
        for key, row in self._rows.items():
            if key[0] in wanted or key in wanted_keys:
                if row.source_ts is not None:
                    stamps.append(row.source_ts)
        return max(stamps) if stamps else None

    def status(self) -> dict:
        with self._lock:
            matches = [row.match for row in self._rows.values()]
            events = {match.event_id for match in matches}
            selections = 0
            for match in matches:
                if match.market == "1X2":
                    selections += 3
                elif match.market == "over_under":
                    selections += 2
            return {
                "status": "running" if matches or self.responses else "starting",
                "error": self.last_error,
                "last_update_at": self.last_update_at,
                "last_attempt_at": self.last_attempt_at,
                "consecutive_failures": self._consecutive_failures,
                "consecutive_successes": 0 if self._consecutive_failures else (1 if self.decrypted else 0),
                "reconnect_count": 0,
                "event_count": len(events),
                "last_event_count": len(events),
                "market_count": len(matches),
                "last_odds_count": len(matches),
                "matches": matches,
                "intercepted": self.intercepted,
                "responses": self.responses,
                "decrypted": self.decrypted,
                "parsed": self.parsed,
                "applied": self.applied,
                "ignored_stale": self.ignored_stale,
                "ignored_unrelated": self.ignored_unrelated,
                "failed": self.failed,
                "match_odds": sum(1 for match in matches if match.market == "1X2"),
                "selections": selections,
            }


def _is_newer(incoming: float | None, stored: float | None) -> bool:
    """True when this response may replace stored data.

    A missing timestamp on the new response is not proof it is newer
    than a stamped row, so it is ignored. Two unstamped responses are
    ordered by arrival, which the caller treats as newer.
    """
    if stored is None:
        return True
    if incoming is None:
        return False
    return incoming >= stored

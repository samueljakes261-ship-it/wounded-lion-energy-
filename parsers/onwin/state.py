"""
Persistent in-memory representation of OnWin's football odds.

Built ONCE from a get_main_line.erisgaming snapshot (load_initial), then
patched incrementally from find_event_snapshots.erisgaming responses
(apply_update) without ever re-walking the ~17 MB initial payload again.

Design rules, derived from the forensic analysis of captured OnWin
traffic (see output/onwin_event_snapshots.json):

- Every response only carries a SUBSET of events. Absence of an event,
  market, or outcome from a response means "no information this cycle",
  never "removed". apply_update() therefore only ever touches entities
  that are actually present in the payload it is given.
- Entities that ARE present carry complete state (never sparse partial
  fields), so a present entity can simply replace the stored one.
- `diff.changeType` has only ever been observed as "CREATE", including
  for byte-identical repeats of previously-seen data. It is therefore
  NOT used as a signal for "this is new" -- presence + a value-level
  comparison against the existing stored state is used instead.
- `updatedAt` is tracked per outcome and used as a safeguard so an
  out-of-order/older update can't clobber a newer known coefficient.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timezone

from debug import odds_trace
from models.match import MatchOdds
from parsers.onwin.parser import (
    FOOTBALL_SPORT_ID,
    extract_1x2_present,
    extract_event_diff,
    extract_ou_present,
)

# Same cut as the prematch parser: a live or finished event is not a
# prematch price. An unknown or not-yet-started status stays in the book.
# updatedAt at or above this is a unix millisecond clock. A smaller
# number is Onwin's own counter. The two cannot be ordered.
_CLOCK_STAMP = 1_000_000_000_000

_PREMATCH_EXCLUDED_STATUSES = {
    "in_progress",
    "finished",
    "ended",
    "closed",
    "cancelled",
    "canceled",
    "abandoned",
}

# The source named these. A past kickoff is not enough to call them
# finished, and it is not a reason to delete them. They are not offered
# as a normal upcoming price.
_POSTPONED_STATUSES = {
    "postponed",
    "suspended",
    "delayed",
    "interrupted",
}


@dataclass(frozen=True)
class OnwinEventState:
    """One tracked OnWin event -- enough to rebuild MatchOdds without
    ever needing to re-fetch get_main_line."""

    event_id: str
    competition: str

    status: str | None
    start_time_ms: int | None

    home_team: str
    home_team_id: str | None
    away_team: str
    away_team_id: str | None

    home_odds: float | None = None
    draw_odds: float | None = None
    away_odds: float | None = None

    home_updated_at: int | None = None
    draw_updated_at: int | None = None
    away_updated_at: int | None = None
    home_received_at: datetime | None = None
    draw_received_at: datetime | None = None
    away_received_at: datetime | None = None
    home_locked: bool = False
    draw_locked: bool = False
    away_locked: bool = False

    ou_line: float | None = None
    ou_over: float | None = None
    ou_under: float | None = None
    ou_updated_at: int | None = None
    ou_under_updated_at: int | None = None
    ou_over_locked: bool = False
    ou_under_locked: bool = False


class OnwinState:
    """
    event_id -> OnwinEventState store for OnWin football events.

    Only football events are retained (matching the existing parser's
    scope) and only the normal_time--0 / score_1x2--nil market is
    tracked (matching the current arbitrage MVP's scope). Non-football
    sports and secondary in-play markets are ignored entirely rather
    than stored and discarded, to keep the state small and cheap to
    patch.
    """

    def __init__(self):
        self._events: dict[str, OnwinEventState] = {}
        self.last_version: int | None = None
        self.initialized = False

        # Diagnostics only (not used for any merge/patch decision):
        # how many events the most recent apply_update() payload
        # actually contained, for terminal status logging.
        self.last_update_event_count: int = 0
        # A later coefficient that was kept off the book because its
        # updatedAt was an older value on the same scale.
        self.prices_refused: int = 0
        # A coefficient applied even though its updatedAt could not be
        # ordered against the stored one (a clock versus a small counter).
        self.prices_applied_unordered: int = 0
        # Patches that arrive before the first catalogue. They are merged
        # after that catalogue so a fast gap is not thrown away.
        self._early_updates: list = []
        # A complete catalogue advances this. A gap does not. Zero means
        # this process has not installed a catalogue yet.
        self.catalogue_generation: int = 0
        self.catalogue_captured_at: datetime | None = None
        self.updates_applied: int = 0
        self.updates_unchanged: int = 0
        self.updates_unresolved: int = 0

    @property
    def event_count(self) -> int:
        return len(self._events)

    def load_initial(self, raw_json: dict) -> set[str]:
        """
        Build local state from a full get_main_line.erisgaming payload.

        This is the ONLY place a full walk of the (large) initial feed
        should happen. Replaces any previously held state entirely.
        """

        events = {}
        version = None
        payloads = self._coerce_update_payloads(raw_json)
        if not payloads and isinstance(raw_json, dict):
            payloads = [raw_json]
        for payload in payloads:
            if not isinstance(payload, dict):
                continue
            incoming: dict[str, OnwinEventState] = {}
            self._walk_football(payload, incoming)
            for event_id, candidate in incoming.items():
                existing = events.get(event_id)
                events[event_id] = (
                    candidate if existing is None else self._merge(existing, candidate)
                )
            found = self._extract_version(payload)
            if found is not None:
                version = found if version is None else max(version, found)

        self._events = events
        self.last_version = version
        self.initialized = True
        self.note_catalogue()

        return set(events.keys())

    def adopt_catalogue(self, raw_json) -> bool:
        """Install a later live catalogue without rolling a live price back.

        The first catalogue replaces the book. A later one is merged by
        each outcome's updatedAt. An equal stamp keeps the price already
        applied from a gap or the sportsbook socket. A clock stamp and a
        small counter are not an order, so the later catalogue does not
        put the opening number back. An older catalogue does not delete
        events a newer patch already added. An empty body leaves the
        current book in place.
        """
        trial = OnwinState()
        try:
            trial.load_initial(raw_json)
        except Exception:
            return False
        current = self.get_match_odds()
        incoming = trial.get_match_odds()
        if current and not incoming:
            if trial.event_count:
                self.apply_update(raw_json, allow_equal=False)
            return False
        if not self.initialized or not self._events:
            self._events = trial._events
            self.last_version = trial.last_version
            self.initialized = trial.initialized
            self.note_catalogue()
            return bool(incoming) or self.event_count > 0
        previous_version = self.last_version
        self.apply_update(raw_json, allow_equal=False)
        incoming_version = trial.last_version
        if (
            incoming_version is None
            or previous_version is None
            or incoming_version >= previous_version
        ):
            present = set(trial._events)
            for event_id in list(self._events):
                if event_id not in present:
                    del self._events[event_id]
            self.note_catalogue()
        self.initialized = True
        return bool(self.get_match_odds()) or self.event_count > 0

    def note_catalogue(self, when: datetime | None = None) -> None:
        """Record that a complete catalogue now defines this book.

        A gap, a heartbeat, and a repeated file write do not call this.
        The capture time is when this process applied that body. It is
        not Onwin's updatedAt.
        """
        self.catalogue_generation += 1
        self.catalogue_captured_at = when or datetime.now(timezone.utc)

    def apply_update(self, raw_json, *, allow_equal: bool = True) -> set[str]:
        """
        Merge a live-update payload into local state.

        Accepts the documented find_event_snapshots object shape
        (`{"sports": ...}`) and the live get_main_line_gap form, which
        arrives as a JSON array of the same objects (or of wrapper
        dicts with a sports/result/data field). A list payload used to
        raise AttributeError and freeze OnWin odds after the snapshot.
        """

        changed: set[str] = set()
        for payload in self._coerce_update_payloads(raw_json):
            changed |= self._apply_one_update(payload, allow_equal=allow_equal)
        return changed

    @staticmethod
    def _coerce_update_payloads(raw_json) -> list[dict]:
        """Unwrap list/result wrappers into dicts that have `sports`."""
        if raw_json is None:
            return []

        if isinstance(raw_json, list):
            payloads: list[dict] = []
            for item in raw_json:
                payloads.extend(OnwinState._coerce_update_payloads(item))
            return payloads

        if not isinstance(raw_json, dict):
            return []

        if "sports" in raw_json:
            return [raw_json]

        for key in ("result", "data", "payload", "diff"):
            inner = raw_json.get(key)
            if isinstance(inner, (dict, list)):
                return OnwinState._coerce_update_payloads(inner)

        return [raw_json]

    def _apply_one_update(self, raw_json: dict, *, allow_equal: bool = True) -> set[str]:
        changed: set[str] = set()

        incoming: dict[str, OnwinEventState] = {}
        self._walk_football(raw_json, incoming)

        self.last_update_event_count = len(incoming)

        version = self._extract_version(raw_json)

        if version is not None:
            self.last_version = (
                version
                if self.last_version is None
                else max(self.last_version, version)
            )

        for event_id, candidate in incoming.items():

            existing = self._events.get(event_id)
            if existing is None and not candidate.home_team and not candidate.away_team:
                self.updates_unresolved += 1

            merged = self._merge(existing, candidate, allow_equal=allow_equal)

            if merged != existing:
                self._events[event_id] = merged
                changed.add(event_id)
                self.updates_applied += 1
            else:
                self.updates_unchanged += 1

        return changed

    # ------------------------------------------------------------------
    # Merge helpers
    # ------------------------------------------------------------------

    def _merge(
        self,
        existing: OnwinEventState | None,
        candidate: OnwinEventState,
        *,
        allow_equal: bool = True,
    ) -> OnwinEventState:

        if existing is None:
            return candidate

        received = datetime.now(timezone.utc)
        home_odds, home_updated_at, took_home, home_note = self._pick_newer(
            existing.home_odds, existing.home_updated_at,
            candidate.home_odds, candidate.home_updated_at,
            allow_equal=allow_equal,
        )
        draw_odds, draw_updated_at, took_draw, draw_note = self._pick_newer(
            existing.draw_odds, existing.draw_updated_at,
            candidate.draw_odds, candidate.draw_updated_at,
            allow_equal=allow_equal,
        )
        away_odds, away_updated_at, took_away, away_note = self._pick_newer(
            existing.away_odds, existing.away_updated_at,
            candidate.away_odds, candidate.away_updated_at,
            allow_equal=allow_equal,
        )
        self._note_pick(home_note, existing.home_odds, candidate.home_odds)
        self._note_pick(draw_note, existing.draw_odds, candidate.draw_odds)
        self._note_pick(away_note, existing.away_odds, candidate.away_odds)
        ou_over, ou_updated_at, took_over, over_note = self._pick_newer(
            existing.ou_over, existing.ou_updated_at,
            candidate.ou_over, candidate.ou_updated_at,
            allow_equal=allow_equal,
        )
        ou_under, ou_under_updated_at, took_under, under_note = self._pick_newer(
            existing.ou_under, existing.ou_under_updated_at,
            candidate.ou_under, candidate.ou_under_updated_at,
            allow_equal=allow_equal,
        )
        self._note_pick(over_note, existing.ou_over, candidate.ou_over)
        self._note_pick(under_note, existing.ou_under, candidate.ou_under)
        if (took_over or took_under) and candidate.ou_line is not None:
            ou_line = candidate.ou_line
        else:
            ou_line = existing.ou_line

        return replace(
            existing,
            # Update-feed responses don't include tournament/category
            # names (per the forensic analysis), so an empty competition
            # from the update payload must not overwrite a known one.
            competition=candidate.competition or existing.competition,
            status=candidate.status or existing.status,
            start_time_ms=candidate.start_time_ms or existing.start_time_ms,
            home_team=candidate.home_team or existing.home_team,
            home_team_id=candidate.home_team_id or existing.home_team_id,
            away_team=candidate.away_team or existing.away_team,
            away_team_id=candidate.away_team_id or existing.away_team_id,
            home_odds=home_odds,
            draw_odds=draw_odds,
            away_odds=away_odds,
            home_updated_at=home_updated_at,
            draw_updated_at=draw_updated_at,
            away_updated_at=away_updated_at,
            home_received_at=(
                received if took_home and home_odds != existing.home_odds
                else existing.home_received_at
            ),
            draw_received_at=(
                received if took_draw and draw_odds != existing.draw_odds
                else existing.draw_received_at
            ),
            away_received_at=(
                received if took_away and away_odds != existing.away_odds
                else existing.away_received_at
            ),
            home_locked=candidate.home_locked if took_home else existing.home_locked,
            draw_locked=candidate.draw_locked if took_draw else existing.draw_locked,
            away_locked=candidate.away_locked if took_away else existing.away_locked,
            ou_line=ou_line,
            ou_over=ou_over,
            ou_under=ou_under,
            ou_updated_at=ou_updated_at,
            ou_under_updated_at=ou_under_updated_at,
            ou_over_locked=candidate.ou_over_locked if took_over else existing.ou_over_locked,
            ou_under_locked=candidate.ou_under_locked if took_under else existing.ou_under_locked,
        )

    @staticmethod
    def _as_timestamp(value):
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                return int(float(text))
            except ValueError:
                return None
        return None

    def _note_pick(self, note: str, old_val, new_val) -> None:
        if note == "unordered" and new_val is not None and new_val != old_val:
            self.prices_applied_unordered += 1
        elif note == "older" and new_val is not None and new_val != old_val:
            self.prices_refused += 1

    @staticmethod
    def _pick_newer(old_val, old_ts, new_val, new_ts, *, allow_equal: bool = True):
        """
        Decide whether an incoming outcome value should replace the
        stored one.

        - No incoming value (market/outcome absent from this payload)
          -> keep the old value. This is the ABSENCE RULE.
        - No usable timestamps to compare -> trust the new value, since
          it was still present in a response.
        - A unix-millisecond stamp and a small counter are not ordered.
          A live patch takes the new coefficient. A later catalogue does
          not, or the opening number replaces the patch.
        - On one scale, a live patch may replace an equal timestamp. A
          later catalogue may not.
        - An older timestamp on that same scale never wins.
        """

        if new_val is None:
            return old_val, OnwinState._as_timestamp(old_ts), False, ""

        old_ts = OnwinState._as_timestamp(old_ts)
        new_ts = OnwinState._as_timestamp(new_ts)

        if old_val is None or old_ts is None or new_ts is None:
            return new_val, new_ts, True, ""

        old_clock = old_ts >= _CLOCK_STAMP
        new_clock = new_ts >= _CLOCK_STAMP
        if old_clock != new_clock:
            if allow_equal:
                return new_val, new_ts, True, "unordered"
            return old_val, old_ts, False, ""

        if new_ts > old_ts or (allow_equal and new_ts == old_ts):
            return new_val, new_ts, True, ""

        return old_val, old_ts, False, "older"

    # ------------------------------------------------------------------
    # Payload walking (shared by load_initial and apply_update)
    # ------------------------------------------------------------------

    def _walk_football(self, raw_json: dict, out: dict[str, OnwinEventState]):

        football = raw_json.get("sports", {}).get(FOOTBALL_SPORT_ID)

        if not football:
            return

        for category in football.get("categories", {}).values():

            category_name = category.get("diff", {}).get("name", "")

            for tournament in category.get("tournaments", {}).values():

                competition = tournament.get("diff", {}).get(
                    "name",
                    category_name,
                )

                for event_id, event in tournament.get("events", {}).items():

                    state = self._extract_event_state(
                        event_id,
                        event,
                        competition,
                    )

                    if state is None:
                        continue
                    existing = out.get(event_id)
                    out[event_id] = (
                        state if existing is None else self._merge(existing, state)
                    )

    def _extract_event_state(
        self,
        event_id: str,
        event: dict,
        competition: str,
    ) -> OnwinEventState | None:

        event_fields = extract_event_diff(event)
        if event_fields is None:
            # A gap often contains only the coefficient that just moved.
            # The team names stay on the event already in the book.
            # Dropping the message here left that event on the catalogue price.
            raw_diff = event.get("diff") if isinstance(event.get("diff"), dict) else {}
            event_fields = {
                "status": raw_diff.get("status"),
                "start_time_ms": raw_diff.get("startTime"),
                "home_team": "",
                "home_team_id": None,
                "away_team": "",
                "away_team_id": None,
            }

        home_odds = draw_odds = away_odds = None
        home_updated_at = draw_updated_at = away_updated_at = None

        home_locked = draw_locked = away_locked = False
        market = extract_1x2_present(event)

        ou_line = ou_over = ou_under = ou_updated_at = ou_under_updated_at = None
        ou_over_locked = ou_under_locked = False
        totals = extract_ou_present(event)
        if totals is not None:
            ou_line = totals.get("line")
            if "over" in totals:
                ou_over, ou_updated_at, ou_over_locked = totals["over"]
            if "under" in totals:
                ou_under, ou_under_updated_at, ou_under_locked = totals["under"]

        if market is not None:
            if "p1" in market:
                home_odds, home_updated_at, home_locked = market["p1"]
            if "draw" in market:
                draw_odds, draw_updated_at, draw_locked = market["draw"]
            if "p2" in market:
                away_odds, away_updated_at, away_locked = market["p2"]

            # OnWin's "coefficient" field is already a JSON number, not
            # a string -- float() below is a no-op for precision, so
            # RAW and PARSED are traced as the same value (unlike
            # BetKanyon, there's no separate raw-string stage here).
            if None not in (home_odds, draw_odds, away_odds) and event_fields["home_team"]:
                odds_trace.record(
                    "PARSED",
                    "OnWin",
                    event_fields["home_team"],
                    event_fields["away_team"],
                    "1X2",
                    None,
                    home_odds,
                    draw_odds,
                    away_odds,
                )

        if (
            not event_fields["home_team"]
            and home_odds is None
            and draw_odds is None
            and away_odds is None
            and ou_over is None
            and ou_under is None
        ):
            return None

        received = datetime.now(timezone.utc)
        return OnwinEventState(
            event_id=event_id,
            competition=competition,
            status=event_fields["status"],
            start_time_ms=event_fields["start_time_ms"],
            home_team=event_fields["home_team"],
            home_team_id=event_fields["home_team_id"],
            away_team=event_fields["away_team"],
            away_team_id=event_fields["away_team_id"],
            home_odds=home_odds,
            draw_odds=draw_odds,
            away_odds=away_odds,
            home_updated_at=home_updated_at,
            draw_updated_at=draw_updated_at,
            away_updated_at=away_updated_at,
            home_received_at=received if home_odds is not None else None,
            draw_received_at=received if draw_odds is not None else None,
            away_received_at=received if away_odds is not None else None,
            home_locked=home_locked,
            draw_locked=draw_locked,
            away_locked=away_locked,
            ou_line=ou_line,
            ou_over=ou_over,
            ou_under=ou_under,
            ou_updated_at=ou_updated_at,
            ou_under_updated_at=ou_under_updated_at,
            ou_over_locked=ou_over_locked,
            ou_under_locked=ou_under_locked,
        )

    @staticmethod
    def _extract_version(raw_json: dict) -> int | None:

        versions = raw_json.get("versions")

        if isinstance(versions, list) and versions:
            return versions[0]

        return None

    # ------------------------------------------------------------------
    # MatchOdds generation
    # ------------------------------------------------------------------

    def get_match_odds(self, event_ids=None) -> list[MatchOdds]:
        """
        Rebuild MatchOdds from local state.

        This never touches the network or re-walks any raw JSON feed --
        it only reads already-extracted fields held in memory. Pass
        `event_ids` to regenerate a subset (e.g. only the events an
        update just changed); omit it to get the full current list.
        """

        if event_ids is None:
            targets = list(self._events.values())
        else:
            targets = [
                self._events[event_id]
                for event_id in event_ids
                if event_id in self._events
            ]

        results = []

        for state in targets:
            match_odds = self._state_to_match_odds(state)
            if match_odds is not None:
                results.append(match_odds)
            totals = self._ou_to_match_odds(state)
            if totals is not None:
                results.append(totals)

        return results

    def get_prematch_match_odds(self) -> list[MatchOdds]:
        """Prematch 1X2 and Over/Under 2.5 currently held in this book."""
        results = []
        for state in self._events.values():
            if (state.status or "") in _PREMATCH_EXCLUDED_STATUSES:
                continue
            if (state.status or "").lower() in _POSTPONED_STATUSES:
                continue
            match_odds = self._state_to_match_odds(state, feed_type="prematch", live_only=False)
            if match_odds is not None:
                results.append(match_odds)
            totals = self._ou_to_match_odds(state, feed_type="prematch", live_only=False)
            if totals is not None:
                results.append(totals)
        return results

    def _state_to_match_odds(
        self,
        state: OnwinEventState,
        feed_type: str = "live",
        live_only: bool = True,
    ) -> MatchOdds | None:

        # Live reads stay limited to in-play events. Prematch uses the
        # same stored coefficients for events that have not started.
        if live_only and state.status != "in_progress":
            return None
        if not state.home_team or not state.away_team:
            return None
        if state.home_locked or state.draw_locked or state.away_locked:
            return None

        if None in (state.home_odds, state.draw_odds, state.away_odds):
            return None

        if state.start_time_ms is None:
            return None

        start_time = datetime.fromtimestamp(
            state.start_time_ms / 1000,
            tz=timezone.utc,
        )

        return MatchOdds(
            bookmaker="OnWin",
            competition=state.competition,
            sport="football",
            market="1X2",
            home_team=state.home_team,
            away_team=state.away_team,
            home_odds=state.home_odds,
            draw_odds=state.draw_odds,
            away_odds=state.away_odds,
            start_time=start_time,
            collected_at=datetime.now(timezone.utc),
            feed_type=feed_type,
            event_status=state.status,
            in_play=(state.status == "in_progress"),
            event_id=state.event_id,
            source_home_updated_at=state.home_updated_at,
            source_draw_updated_at=state.draw_updated_at,
            source_away_updated_at=state.away_updated_at,
            home_price_accepted_at=state.home_received_at,
            draw_price_accepted_at=state.draw_received_at,
            away_price_accepted_at=state.away_received_at,
            catalogue_generation=self.catalogue_generation or None,
        )

    @staticmethod
    def _ou_to_match_odds(
        state: OnwinEventState,
        feed_type: str = "live",
        live_only: bool = True,
    ) -> MatchOdds | None:
        if live_only and state.status != "in_progress":
            return None
        if not state.home_team or not state.away_team:
            return None
        if state.ou_over_locked or state.ou_under_locked:
            return None
        if state.start_time_ms is None:
            return None
        if None in (state.ou_line, state.ou_over, state.ou_under):
            return None
        start_time = datetime.fromtimestamp(
            state.start_time_ms / 1000,
            tz=timezone.utc,
        )
        return MatchOdds(
            bookmaker="OnWin",
            competition=state.competition,
            sport="football",
            market="over_under",
            home_team=state.home_team,
            away_team=state.away_team,
            home_odds=state.ou_over,
            draw_odds=0.0,
            away_odds=state.ou_under,
            start_time=start_time,
            collected_at=datetime.now(timezone.utc),
            feed_type=feed_type,
            line=state.ou_line,
            event_status=state.status,
            event_id=state.event_id,
            source_home_updated_at=state.ou_updated_at,
            source_away_updated_at=state.ou_under_updated_at,
        )

    def install_catalogue(self, raw_json) -> list[MatchOdds]:
        """Take a full prematch catalogue without rolling a newer price back.

        The first catalogue replaces the book. A later one is merged by
        each outcome's updatedAt, then events the catalogue no longer
        lists are dropped only when this body is not older than the book.
        Returns the current prematch quotes, or an empty list when the
        body has no usable prematch prices (the stored book is left as it was).
        """
        trial = OnwinState()
        trial.load_initial(raw_json)
        if not trial._events:
            return []
        odds = trial.get_prematch_match_odds()
        if not self.initialized:
            self._events = trial._events
            self.last_version = trial.last_version
            self.initialized = True
            for earlier in self._early_updates:
                self.apply_update(earlier)
            self._early_updates.clear()
            self.note_catalogue()
            return self.get_prematch_match_odds() or odds
        previous_version = self.last_version
        self.apply_update(raw_json, allow_equal=False)
        incoming_version = trial.last_version
        if (
            incoming_version is None
            or previous_version is None
            or incoming_version >= previous_version
        ):
            present = set(trial._events)
            for event_id in list(self._events):
                if event_id not in present:
                    del self._events[event_id]
            self.note_catalogue()
        return self.get_prematch_match_odds()

    def accept_prematch(self, raw_json, kind: str) -> list[MatchOdds] | None:
        """Apply one prematch body and return the book to publish.

        A patch that arrives before the first catalogue is ignored so a
        handful of changed events cannot replace the stored book. None
        means "leave the stored book alone".
        """
        if kind == "snapshot":
            return self.install_catalogue(raw_json) or None
        if kind == "update":
            if not self.initialized:
                self._early_updates.append(raw_json)
                if len(self._early_updates) > 50:
                    del self._early_updates[:-50]
                return None
            self.apply_update(raw_json)
            return self.get_prematch_match_odds() or None
        return None

    def all_event_ids(self) -> set[str]:
        return set(self._events.keys())

    def get_event(self, event_id: str) -> OnwinEventState | None:
        return self._events.get(event_id)

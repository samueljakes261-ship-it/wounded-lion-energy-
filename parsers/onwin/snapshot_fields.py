"""Source fields carried beside a MatchOdds row.

The collector clock is collected_at. Onwin's updatedAt is copied here
unchanged. A missing field stays missing. It is not filled with the
time the snapshot file was written.
"""

from __future__ import annotations

from datetime import datetime, timezone

_INT_FIELDS = (
    "source_home_updated_at",
    "source_draw_updated_at",
    "source_away_updated_at",
    "catalogue_generation",
)
_TIME_FIELDS = (
    "home_price_accepted_at",
    "draw_price_accepted_at",
    "away_price_accepted_at",
)


def _iso(value: datetime) -> str:
    current = value
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc).isoformat()


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def payload_extras(match) -> dict:
    extra = {}
    event_id = getattr(match, "event_id", None)
    if event_id:
        extra["event_id"] = str(event_id)
    status = getattr(match, "event_status", None)
    if status:
        extra["event_status"] = str(status)
    for name in _INT_FIELDS:
        value = getattr(match, name, None)
        if isinstance(value, bool) or value is None:
            continue
        try:
            extra[name] = int(value)
        except (TypeError, ValueError):
            continue
    for name in _TIME_FIELDS:
        value = getattr(match, name, None)
        if isinstance(value, datetime):
            extra[name] = _iso(value)
    return extra


def read_extras(row: dict) -> dict:
    if not isinstance(row, dict):
        return {}
    found = {}
    if row.get("event_id"):
        found["event_id"] = str(row["event_id"])
    if row.get("event_status"):
        found["event_status"] = str(row["event_status"])
    for name in _INT_FIELDS:
        value = row.get(name)
        if isinstance(value, bool) or value is None:
            continue
        try:
            found[name] = int(value)
        except (TypeError, ValueError):
            continue
    for name in _TIME_FIELDS:
        parsed = _parse_time(row.get(name))
        if parsed is not None:
            found[name] = parsed
    return found


def optional_line(value):
    """A totals line. A comma decimal is the same number. Anything else is absent."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace(" ", "").replace(",", ".")
        if not value:
            return None
    try:
        line = float(value)
    except (TypeError, ValueError):
        return None
    if line != line or line in (float("inf"), float("-inf")):
        return None
    return line


def catalogue_meta(body: dict) -> dict:
    """File-level catalogue identity. Unknown keys are left out."""
    if not isinstance(body, dict):
        return {}
    kept = {}
    for name in (
        "catalogue_generation",
        "catalogue_version",
        "updates_applied",
        "updates_unchanged",
        "updates_unresolved",
        "prices_refused_as_older",
        "prices_applied_unordered",
    ):
        value = body.get(name)
        if isinstance(value, bool) or value is None:
            continue
        try:
            kept[name] = int(value)
        except (TypeError, ValueError):
            continue
    captured = body.get("catalogue_captured_at")
    if isinstance(captured, str) and captured.strip():
        kept["catalogue_captured_at"] = captured.strip()
    return kept

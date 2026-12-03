"""Decide which quotes may still support an active opportunity card.

The engine recalculates from the quotes that pass these checks and
replaces the previous card list. An older card is not merged back in.
"""

from datetime import datetime, timezone

from engine.matcher import EventMatcher


# Authoritative feed states. A delayed or postponed event is absent on
# purpose: kickoff time alone is not proof that the match is over.
TERMINAL_EVENT_STATUSES = frozenset({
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
})


def event_status_of(match) -> str:
    raw = getattr(match, "event_status", None)
    if raw is None:
        return ""
    return str(raw).strip().upper()


def quote_is_actionable(match) -> bool:
    """False when the bookmaker says the market can no longer be bet."""
    status = event_status_of(match)
    if not status:
        return True
    return status not in TERMINAL_EVENT_STATUSES


def quote_age_seconds(match, now: datetime) -> float | None:
    collected = getattr(match, "collected_at", None)
    if collected is None:
        return None
    if collected.tzinfo is None:
        collected = collected.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return (now - collected).total_seconds()


def quote_is_fresh(match, now: datetime, *, live_limit: float, prematch_limit: float) -> bool:
    """A stored quote is not fresh just because it is still in memory."""
    age = quote_age_seconds(match, now)
    if age is None:
        return True
    feed = getattr(match, "feed_type", "live") or "live"
    limit = prematch_limit if feed == "prematch" else live_limit
    return age <= limit


def drop_unusable_quotes(matches, now: datetime, *, live_limit: float, prematch_limit: float):
    kept = []
    for match in matches:
        if not quote_is_actionable(match):
            continue
        if not quote_is_fresh(match, now, live_limit=live_limit, prematch_limit=prematch_limit):
            continue
        kept.append(match)
    return kept


def _sport(match) -> str:
    value = (getattr(match, "sport", "") or "").lower()
    if value == "soccer":
        return "football"
    return value


def _same_fixture(matcher: EventMatcher, left, right) -> bool:
    """3-character home/away prefix, ignoring feed type.

    EventMatcher.is_same_event refuses to pair live with prematch. The
    transition check has to see across that boundary.
    """
    if _sport(left) != _sport(right):
        return False
    home_left = matcher._prefix(left.home_team)
    home_right = matcher._prefix(right.home_team)
    away_left = matcher._prefix(left.away_team)
    away_right = matcher._prefix(right.away_team)
    if not home_left or not away_left:
        return False
    return home_left == home_right and away_left == away_right


def drop_prematch_superseded_by_live(prematch_matches, live_matches, matcher=None):
    """A prematch card must not survive once the same event is live."""
    matcher = matcher or EventMatcher()
    live = [
        match for match in live_matches or []
        if (getattr(match, "feed_type", "live") or "live") == "live"
    ]
    if not live:
        return list(prematch_matches)
    kept = []
    for match in prematch_matches:
        feed = getattr(match, "feed_type", "prematch") or "prematch"
        if feed == "prematch" and any(_same_fixture(matcher, match, other) for other in live):
            continue
        kept.append(match)
    return kept


def publish_recalculated(recalculated):
    """Active cards are only the latest calculation.

    A previous card is not retained while a new cycle is in flight, and
    a cycle that no longer finds the arb publishes nothing for it.
    """
    return list(recalculated)


def accept_snapshot(generation: int, latest: int) -> bool:
    """An older in-flight calculation must not overwrite a newer one."""
    return generation == latest

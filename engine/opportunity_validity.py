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


def _fixture_key(matcher: EventMatcher, match):
    """3-character home/away prefix, ignoring feed type.

    An empty prefix is not a fixture. EventMatcher.is_same_event refuses
    to pair live with prematch, so this key is only for the transition
    check that has to see across that boundary.
    """
    home = matcher._prefix(match.home_team)
    away = matcher._prefix(match.away_team)
    if not home or not away:
        return None
    return (_sport(match), home, away)


def _same_fixture(matcher: EventMatcher, left, right) -> bool:
    left_key = _fixture_key(matcher, left)
    right_key = _fixture_key(matcher, right)
    return left_key is not None and left_key == right_key


def drop_prematch_superseded_by_live(prematch_matches, live_matches, matcher=None):
    """A prematch card must not survive once the same event is live."""
    matcher = matcher or EventMatcher()
    live_keys = set()
    for match in live_matches or []:
        if (getattr(match, "feed_type", "live") or "live") != "live":
            continue
        key = _fixture_key(matcher, match)
        if key is not None:
            live_keys.add(key)
    if not live_keys:
        return list(prematch_matches)
    kept = []
    for match in prematch_matches:
        feed = getattr(match, "feed_type", "prematch") or "prematch"
        if feed == "prematch" and _fixture_key(matcher, match) in live_keys:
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


def revalidate_prematch_opportunities(opportunities, matches):
    """Drop prematch cards whose current quotes no longer form an arb.

    Recalculates implied probability from the latest quote of each
    leg's bookmaker for the same teams. The formula is unchanged
    (1/home + 1/draw + 1/away). A card is removed when that sum is
    no longer below 1, or when a required leg is missing or no longer
    actionable. Live cards are not processed here.
    """
    from engine.matcher import EventMatcher

    matcher = EventMatcher()
    by_book = {}
    for match in matches or []:
        if (getattr(match, "feed_type", "prematch") or "prematch") != "prematch":
            continue
        by_book.setdefault(match.bookmaker.lower(), []).append(match)

    kept = []
    for opportunity in opportunities:
        best = opportunity.result.best_odds
        legs = (
            ("home", best.home_match),
            ("draw", best.draw_match),
            ("away", best.away_match),
        )
        prices = []
        valid = True
        for outcome, original in legs:
            latest = _latest_quote(matcher, by_book.get(original.bookmaker.lower(), []), original)
            if latest is None or not quote_is_actionable(latest):
                valid = False
                break
            price = getattr(latest, f"{outcome}_odds")
            if price is None or price <= 1.0:
                valid = False
                break
            prices.append(price)
        if not valid or len(prices) != 3:
            continue
        implied = sum(1.0 / p for p in prices)
        if implied >= 1.0:
            continue
        kept.append(opportunity)
    return kept


def _latest_quote(matcher, candidates, original):
    """Most recent actionable quote from the same bookmaker and teams."""
    best = None
    best_time = None
    for match in candidates:
        if not matcher.is_same_event(original, match):
            continue
        collected = getattr(match, "collected_at", None)
        if best is None or (collected is not None and (best_time is None or collected > best_time)):
            best = match
            best_time = collected
    return best

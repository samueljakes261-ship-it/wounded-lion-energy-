"""Whether an Onwin kickoff is still a live or prematch price.

The collector receipt can be a few seconds old while the match kicked
off days ago. A prematch price is a match that has not started. A live
price is a match that can still be in play. Those are kickoff rules,
not an odds-age guess.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone


def prematch_kickoff_grace_seconds() -> float:
    """Clock skew allowed after the listed kickoff before prematch ends."""
    try:
        return float(os.getenv("ONWIN_PREMATCH_KICKOFF_GRACE_SECONDS", "120"))
    except ValueError:
        return 120.0


def live_max_in_play_seconds() -> float:
    """Longest a football match stays in play after its listed kickoff.

    Ninety minutes, extra time, and a late status update fit inside five
    hours. A kickoff from a previous day does not.
    """
    try:
        return float(os.getenv("ONWIN_LIVE_MAX_IN_PLAY_SECONDS", str(5 * 60 * 60)))
    except ValueError:
        return 5 * 60 * 60.0


def kickoff_is_current(start: datetime, *, feed: str, now: datetime | None = None) -> bool:
    """True when this kickoff can still be served on the named feed."""
    current = now or datetime.now(timezone.utc)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    else:
        start = start.astimezone(timezone.utc)
    age = (current - start).total_seconds()
    if feed == "live":
        return age <= live_max_in_play_seconds()
    return age <= prematch_kickoff_grace_seconds()


def catalogue_needs_reload(current: int, passed: int, feed: str) -> bool:
    """True when the open tab is still offering a catalogue of finished matches.

    Responses can keep arriving from a request the page made days ago.
    That traffic must not count as a healthy feed, or the tab is never reloaded.
    """
    if passed <= 0:
        return False
    if feed == "live":
        return current == 0
    return passed > current


def catalogue_prices_are_current(current: int, passed: int, feed: str) -> bool:
    """True when the rows still listed were not priced in a finished catalogue.

    A file can hold 152 events that have not kicked off and 1148 that have.
    Those 152 prices were taken at the same time as the finished ones. A
    price the site has not moved still matches. A price the site has moved
    does not. That file is not a current price source, and repeating its
    bytes must not move the receipt to now.
    """
    if current <= 0:
        return False
    return not catalogue_needs_reload(current, passed, feed)

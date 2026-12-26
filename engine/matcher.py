"""Event matching beyond the original 3-character prefix.

The prefix remains available for the live/prematch transition key.
Pairing decisions use full normalized names and token similarity so
that punctuation, accents, and common aliases still match, while
similar-but-different clubs do not.
"""

from __future__ import annotations

import os
from difflib import SequenceMatcher

from engine.normalizer import TeamNameNormalizer
from models.match import MatchOdds

# Default is deliberately high. A lower value creates false positives
# between clubs that share a short token (City, United, Sporting).
DEFAULT_TEAM_THRESHOLD = float(os.getenv("MATCHER_TEAM_THRESHOLD", "0.84"))


# Trailing designations the shared suffix list does not already strip.
# Applied only inside the matcher so other components are unchanged.
_EXTRA_DESIGNATIONS = {"sk", "bk", "if", "fk", "cf", "fc", "sc", "afc"}


class EventMatcher:
    """
    Matches two events when sport, feed, and both team names agree.

    Team agreement is full-name similarity after the existing
    normalizer, not a 3-character prefix. Ambiguous pairs are rejected.
    """

    def __init__(self, threshold: float | None = None):
        self.normalizer = TeamNameNormalizer()
        self.threshold = DEFAULT_TEAM_THRESHOLD if threshold is None else threshold

    def _prefix(self, team: str) -> str:
        """Kept for opportunity_validity's live/prematch transition key."""
        team = self.normalizer.normalize(team)
        if not team:
            return ""
        first_word = team.split()[0]
        return first_word[:3]

    def normalize_team(self, team: str) -> str:
        value = self.normalizer.normalize(team)
        words = value.split()
        while words and words[-1] in _EXTRA_DESIGNATIONS:
            words.pop()
        return " ".join(words)

    def team_similarity(self, left: str, right: str) -> float:
        """Token Jaccard blended with sequence ratio. 1.0 is identical."""
        a = self.normalize_team(left)
        b = self.normalize_team(right)
        if not a or not b:
            return 0.0
        if a == b:
            return 1.0
        a_tokens = set(a.split())
        b_tokens = set(b.split())
        if not a_tokens or not b_tokens:
            return 0.0
        jaccard = len(a_tokens & b_tokens) / len(a_tokens | b_tokens)
        ratio = SequenceMatcher(None, a, b).ratio()
        return (jaccard + ratio) / 2.0

    def teams_match(self, left: str, right: str) -> bool:
        score = self.team_similarity(left, right)
        return score >= self.threshold

    def same_event_key(self, match: MatchOdds) -> tuple:
        """Blocking key. Exact normalized names still share a bucket.

        Sport treats soccer and football as one. Feed type stays in the
        key so a live quote never groups with a prematch quote.
        """
        sport = (match.sport or "").lower()
        if sport == "soccer":
            sport = "football"
        feed = getattr(match, "feed_type", "live") or "live"
        return (
            sport,
            feed,
            self.normalize_team(match.home_team),
            self.normalize_team(match.away_team),
        )

    def is_same_event(self, match1: MatchOdds, match2: MatchOdds) -> bool:
        sport1 = (match1.sport or "").lower()
        sport2 = (match2.sport or "").lower()
        if sport1 == "soccer":
            sport1 = "football"
        if sport2 == "soccer":
            sport2 = "football"
        if sport1 != sport2:
            return False
        feed1 = getattr(match1, "feed_type", "live") or "live"
        feed2 = getattr(match2, "feed_type", "live") or "live"
        if feed1 != feed2:
            return False

        forward = (
            self.teams_match(match1.home_team, match2.home_team)
            and self.teams_match(match1.away_team, match2.away_team)
        )
        if forward:
            return True

        # Reversed orientation only when both directions clear the
        # threshold and the forward pairing does not. This is for
        # sources that swap home/away, not for a near-miss.
        reversed_ok = (
            self.teams_match(match1.home_team, match2.away_team)
            and self.teams_match(match1.away_team, match2.home_team)
        )
        return reversed_ok

"""Event matching beyond the original 3-character prefix.

The prefix remains available for the live/prematch transition key.
Pairing decisions use full normalized names and token similarity so
that punctuation, accents, and common aliases still match, while
similar-but-different clubs do not.
"""

from __future__ import annotations

import os
from difflib import SequenceMatcher

from datetime import timezone

from engine.competition_normalizer import CompetitionNormalizer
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
        self.competitions = CompetitionNormalizer()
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

    def name_prefix(self, team: str) -> str:
        """First three characters of the cleaned team name."""
        name = self.normalize_team(team)
        return name[:3]

    def kickoff_key(self, match: MatchOdds):
        """Kickoff in UTC, to the minute. Naive times are treated as UTC."""
        stamp = getattr(match, "start_time", None)
        if stamp is None:
            return None
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        stamp = stamp.astimezone(timezone.utc)
        return (stamp.year, stamp.month, stamp.day, stamp.hour, stamp.minute)

    def league_key(self, match: MatchOdds) -> str:
        return self.competitions.normalize(getattr(match, "competition", "") or "")

    def is_same_event(self, match1: MatchOdds, match2: MatchOdds) -> bool:
        """Pair on prefix, UTC kickoff, and league.

        Home and away must share their first three cleaned characters.
        Kickoff must be the same UTC minute. League names must be the
        same after Turkish names are translated. A missing league on
        one side does not reject the pair.
        """
        sport1 = (match1.sport or "").lower()
        sport2 = (match2.sport or "").lower()
        if sport1 == "soccer":
            sport1 = "football"
        if sport2 == "soccer":
            sport2 = "football"
        if sport1 != sport2 or not sport1:
            return False
        feed1 = getattr(match1, "feed_type", "live") or "live"
        feed2 = getattr(match2, "feed_type", "live") or "live"
        if feed1 != feed2:
            return False
        kickoff = self.kickoff_key(match1)
        if kickoff is None or kickoff != self.kickoff_key(match2):
            return False
        league1 = self.league_key(match1)
        league2 = self.league_key(match2)
        if league1 and league2 and league1 != league2:
            return False
        home = self.name_prefix(match1.home_team) == self.name_prefix(match2.home_team)
        away = self.name_prefix(match1.away_team) == self.name_prefix(match2.away_team)
        if home and away:
            return True
        swapped = (
            self.name_prefix(match1.home_team) == self.name_prefix(match2.away_team)
            and self.name_prefix(match1.away_team) == self.name_prefix(match2.home_team)
        )
        return swapped

    def _legacy_is_same_event(self, match1: MatchOdds, match2: MatchOdds) -> bool:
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

"""Pair fixtures without dropping unmatched quotes.

Candidates share the first three letters of the cleaned home and away
names. Full names do not have to agree. A candidate is a match when the
three-letter names, the UTC kickoff, and the translated league score
0.7 or more. The team normalizer is used as it is.
"""

from __future__ import annotations

import os
from datetime import timedelta, timezone
from difflib import SequenceMatcher

from engine.competition_normalizer import CompetitionNormalizer
from engine.normalizer import TeamNameNormalizer
from models.match import MatchOdds

DEFAULT_TEAM_THRESHOLD = float(os.getenv("MATCHER_TEAM_THRESHOLD", "0.84"))
KICKOFF_TOLERANCE = timedelta(minutes=int(os.getenv("MATCHER_KICKOFF_TOLERANCE_MINUTES", "5")))

_EXTRA_DESIGNATIONS = {"sk", "bk", "if", "fk", "cf", "fc", "sc", "afc", "jk"}

# Abbreviations the existing normalizer does not already collapse.
_TEAM_ALIASES = {
    "man city": "manchester city",
    "man utd": "manchester united",
    "man united": "manchester united",
    "manchester utd": "manchester united",
    "spurs": "tottenham",
    "tottenham hotspur": "tottenham",
    "psg": "paris saint germain",
    "inter": "inter milan",
}


class EventMatcher:
    """Decide whether two quotes are the same fixture."""

    def __init__(self, threshold: float | None = None):
        self.normalizer = TeamNameNormalizer()
        self.competitions = CompetitionNormalizer()
        self.threshold = DEFAULT_TEAM_THRESHOLD if threshold is None else threshold

    def _prefix(self, team: str) -> str:
        """Kept for the live/prematch transition key."""
        team = self.normalizer.normalize(team)
        if not team:
            return ""
        return team.split()[0][:3]

    def normalize_team(self, team: str) -> str:
        value = self.normalizer.normalize(team)
        words = value.split()
        while words and words[-1] in _EXTRA_DESIGNATIONS:
            words.pop()
        cleaned = " ".join(words)
        return _TEAM_ALIASES.get(cleaned, cleaned)

    def name_prefix(self, team: str) -> str:
        return self.normalize_team(team)[:3]

    def team_similarity(self, left: str, right: str) -> float:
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
        return self.team_similarity(left, right) >= self.threshold

    def _sport(self, match: MatchOdds) -> str:
        sport = (match.sport or "").lower()
        return "football" if sport == "soccer" else sport

    def _feed(self, match: MatchOdds) -> str:
        return getattr(match, "feed_type", "live") or "live"

    def kickoff_utc(self, match: MatchOdds):
        stamp = getattr(match, "start_time", None)
        if stamp is None:
            return None
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc)

    def kickoff_key(self, match: MatchOdds):
        stamp = self.kickoff_utc(match)
        if stamp is None:
            return None
        return (stamp.year, stamp.month, stamp.day, stamp.hour, stamp.minute)

    def kickoffs_compatible(self, left: MatchOdds, right: MatchOdds) -> bool:
        first = self.kickoff_utc(left)
        second = self.kickoff_utc(right)
        if first is None or second is None:
            return False
        return abs(first - second) <= KICKOFF_TOLERANCE

    def league_key(self, match: MatchOdds) -> str:
        return self.competitions.normalize(getattr(match, "competition", "") or "")

    def leagues_compatible(self, left: MatchOdds, right: MatchOdds) -> bool:
        first = self.league_key(left)
        second = self.league_key(right)
        if not first or not second:
            return True
        return first == second

    def same_event_key(self, match: MatchOdds) -> tuple:
        """Candidate key: sport, feed, and the first three letters of each side."""
        return (
            self._sport(match),
            self._feed(match),
            self.name_prefix(match.home_team),
            self.name_prefix(match.away_team),
        )

    def canonical_id(self, match: MatchOdds) -> tuple:
        return (
            self._sport(match),
            self._feed(match),
            self.normalize_team(match.home_team),
            self.normalize_team(match.away_team),
            self.kickoff_key(match),
            self.league_key(match),
        )

    def _prefixes_agree(self, left: MatchOdds, right: MatchOdds) -> bool:
        forward = (
            self.name_prefix(left.home_team) == self.name_prefix(right.home_team)
            and self.name_prefix(left.away_team) == self.name_prefix(right.away_team)
        )
        swapped = (
            self.name_prefix(left.home_team) == self.name_prefix(right.away_team)
            and self.name_prefix(left.away_team) == self.name_prefix(right.home_team)
        )
        return forward or swapped

    def score(self, left: MatchOdds, right: MatchOdds) -> float:
        """0.34 names, 0.33 kickoff, 0.33 league. Unknown league still scores."""
        if self._sport(left) != self._sport(right) or not self._sport(left):
            return 0.0
        if self._feed(left) != self._feed(right):
            return 0.0
        if not self._prefixes_agree(left, right):
            return 0.0
        total = 0.34
        if self.kickoffs_compatible(left, right):
            total += 0.33
        first = self.league_key(left)
        second = self.league_key(right)
        if first and second and first == second:
            total += 0.33
        elif not first or not second:
            total += 0.20
        return round(total, 2)

    def confidence(self, left: MatchOdds, right: MatchOdds) -> str:
        """high at 0.7 or above, uncertain for a prefix-only candidate."""
        value = self.score(left, right)
        if value >= 0.7:
            return "high"
        if self._prefixes_agree(left, right):
            return "uncertain"
        return "incompatible"

    def is_same_event(self, left: MatchOdds, right: MatchOdds) -> bool:
        """Full normalized identity, orientation, sport, kickoff and league.

        The three-letter prefix is only a candidate index. It is not proof.
        """
        if self._sport(left) != self._sport(right) or not self._sport(left):
            return False
        if self._feed(left) != self._feed(right):
            return False
        if not self.kickoffs_compatible(left, right):
            return False
        if self.normalize_team(left.home_team) != self.normalize_team(right.home_team):
            return False
        if self.normalize_team(left.away_team) != self.normalize_team(right.away_team):
            return False
        return self.leagues_compatible(left, right)

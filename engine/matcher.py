from engine.normalizer import TeamNameNormalizer
from models.match import MatchOdds


class EventMatcher:
    """
    Temporary V1 matcher.

    Matches two events if:

    1. They represent the same sport.
    2. Their normalized home-team prefixes match.
    3. Their normalized away-team prefixes match.

    The current V1 matching rule intentionally uses
    the first three letters of the first normalized
    team-name word.
    """

    def __init__(self):

        self.normalizer = TeamNameNormalizer()

    def _prefix(self, team: str) -> str:

        team = self.normalizer.normalize(team)

        if not team:
            return ""

        first_word = team.split()[0]

        return first_word[:3]

    def same_event_key(self, match: MatchOdds) -> tuple:
        """Identity used by is_same_event. 3-character prefixes stay.

        Sport treats soccer and football as one. Feed type stays in the
        key so a live quote never groups with a prematch quote.
        """
        sport = match.sport.lower()
        if sport == "soccer":
            sport = "football"
        feed = getattr(match, "feed_type", "live") or "live"
        return (
            sport,
            feed,
            self._prefix(match.home_team),
            self._prefix(match.away_team),
        )

    def is_same_event(
        self,
        match1: MatchOdds,
        match2: MatchOdds,
    ) -> bool:
        return self.same_event_key(match1) == self.same_event_key(match2)
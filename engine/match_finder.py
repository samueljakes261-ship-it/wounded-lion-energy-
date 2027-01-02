from collections import defaultdict

from engine.matcher import EventMatcher

from models.match import MatchOdds
from models.markets import arb_group_key
from models.matched_event import MatchedEvent


def quotes_for_cross_book_groups(matches):
    """Drop LAY quotes before MatchFinder groups a fixture.

    Orbit publishes a BACK quote and a LAY quote for the same event.
    The 3-way grouping only needs the BACK quote. The LAY quote stays
    available to the BACK-vs-LAY detector, which compares it one pair
    at a time.
    """
    grouped = []
    for match in matches:
        side = getattr(match, "side", None)
        if side is not None and str(side).strip().upper() == "LAY":
            continue
        grouped.append(match)
    return grouped


class MatchFinder:
    """
    Groups MatchOdds that represent the same sporting event
    across different bookmakers.
    """

    def __init__(self):

        self.matcher = EventMatcher()

    def find(
        self,
        matches: list[MatchOdds],
    ) -> list[MatchedEvent]:
        """Group cross-book quotes that share the 3-character event key.

        The pairing rule is unchanged: same sport, same feed, same
        3-character home and away prefixes, same market family, and
        never two quotes from the same bookmaker. Quotes are bucketed
        by that key so a full prematch book is not a pairwise scan.
        The first quote in a bucket still absorbs later other-book
        quotes, and a second quote from the same bookmaker stays its
        own event once the cross-book quote has been used.
        """
        buckets: dict[tuple, list[int]] = defaultdict(list)
        keys = []
        for index, match in enumerate(matches):
            # Block on sport, feed, market family, and the first token
            # of each team. Similarity then decides the pairing inside
            # those blocks. A 3-character prefix is no longer the key,
            # but a full-sport scan is avoided.
            sport = (match.sport or "").lower()
            if sport == "soccer":
                sport = "football"
            feed = getattr(match, "feed_type", "live") or "live"
            home_prefix = self.matcher.name_prefix(match.home_team)
            away_prefix = self.matcher.name_prefix(match.away_team)
            family = arb_group_key(match)
            key = (sport, feed, family, home_prefix, away_prefix)
            swap = (sport, feed, family, away_prefix, home_prefix)
            keys.append(key)
            buckets[key].append(index)
            if swap != key:
                buckets[swap].append(index)

        matched_events = []
        used = set()

        for i, match in enumerate(matches):
            if i in used:
                continue

            event = MatchedEvent(
                sport=match.sport,
                competition=match.competition,
                home_team=match.home_team,
                away_team=match.away_team,
                market=match.market,
            )
            event.add_match(match)
            event.canonical_id = self.matcher.canonical_id(match)
            used.add(i)

            family = arb_group_key(match)
            sport, feed, home_prefix, away_prefix = self.matcher.same_event_key(match)
            candidate_indexes = set(buckets[(sport, feed, family, home_prefix, away_prefix)])
            candidate_indexes.update(buckets.get((sport, feed, family, away_prefix, home_prefix), ()))
            for j in sorted(candidate_indexes):
                if j <= i or j in used:
                    continue
                other = matches[j]
                if match.bookmaker == other.bookmaker:
                    continue
                if not self.matcher.is_same_event(match, other):
                    continue
                event.add_match(other)
                used.add(j)

            matched_events.append(event)

        return matched_events
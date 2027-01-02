"""The 3-character matcher stays. The scan no longer visits every pair."""

import time
from datetime import datetime, timezone

from engine.back_lay_detector import BackLayDetector
from engine.match_finder import MatchFinder
from engine.matcher import EventMatcher
from engine.opportunity_validity import drop_prematch_superseded_by_live
from models.match import MatchOdds


def _odds(bookmaker, home, away, *, feed="live", side=None, market="1X2"):
    now = datetime.now(timezone.utc)
    return MatchOdds(
        bookmaker=bookmaker,
        competition="League",
        sport="Football",
        market=market,
        home_team=home,
        away_team=away,
        home_odds=2.1,
        draw_odds=3.2,
        away_odds=3.4,
        start_time=now,
        collected_at=now,
        side=side,
        feed_type=feed,
    )


def _brute_groups(matches):
    """The previous pairwise grouping, kept here as the reference."""
    matcher = EventMatcher()
    from models.markets import arb_group_key
    from models.matched_event import MatchedEvent

    used = set()
    events = []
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
        used.add(i)
        for j in range(i + 1, len(matches)):
            if j in used:
                continue
            other = matches[j]
            if match.bookmaker == other.bookmaker:
                continue
            if arb_group_key(match) != arb_group_key(other):
                continue
            if matcher.is_same_event(match, other):
                event.add_match(other)
                used.add(j)
        events.append(event)
    return events


def _signature(events):
    return [
        (
            event.home_team,
            event.away_team,
            tuple((item.bookmaker, item.home_team, item.away_team, item.market) for item in event.matches),
        )
        for event in events
    ]


def test_indexed_groups_match_the_pairwise_3_character_rule():
    matches = [
        _odds("Orbit", "Persija Jakarta", "Persib Bandung", side="BACK"),
        _odds("Orbit", "Persita Tangerang", "Persik Kediri", side="BACK"),
        _odds("Betkanyon", "Persija Jakarta", "Persib Bandung"),
        _odds("Betkanyon", "Liverpool", "Chelsea"),
        _odds("Onwin", "Liverpool FC", "Chelsea FC"),
        _odds("Kolay90", "Persija Jakarta", "Persib Bandung", feed="prematch"),
        _odds("Betkanyon", "Arsenal", "Tottenham", market="Over/Under 2.5"),
        _odds("Onwin", "Arsenal FC", "Tottenham", market="Over/Under 2.5"),
    ]
    assert _signature(MatchFinder().find(matches)) == _signature(_brute_groups(matches))


def test_same_prefix_second_book_quote_is_not_stolen():
    """The first cross-book pair consumes the other book. The twin stays alone."""
    matches = [
        _odds("Orbit", "Persija Jakarta", "Persib Bandung", side="BACK"),
        _odds("Orbit", "Persita Tangerang", "Persik Kediri", side="BACK"),
        _odds("Betkanyon", "Persija Jakarta", "Persib Bandung"),
    ]
    events = MatchFinder().find(matches)
    assert len(events) == 2
    assert [item.bookmaker for item in events[0].matches] == ["Orbit", "Betkanyon"]
    assert [item.bookmaker for item in events[1].matches] == ["Orbit"]


def test_live_prematch_prefix_does_not_group_but_live_supersedes():
    live = _odds("Betkanyon", "Galatasaray", "Fenerbahce", feed="live")
    prematch = _odds("Orbit", "Galatasaray SK", "Fenerbahce", feed="prematch", side="BACK")
    other = _odds("Orbit", "Besiktas", "Trabzonspor", feed="prematch", side="BACK")
    assert EventMatcher().is_same_event(live, prematch) is False
    kept = drop_prematch_superseded_by_live([prematch, other], [live])
    assert kept == [other]


def test_back_lay_uses_the_same_prefix_without_scanning_unrelated_quotes():
    matches = [
        _odds("Betkanyon", "Liverpool", "Chelsea"),
        _odds("Orbit", "Liverpool FC", "Chelsea FC", side="LAY"),
        _odds("Onwin", "Arsenal", "Tottenham"),
        _odds("Orbit", "Real Madrid", "Barcelona", side="LAY"),
    ]
    # Lay 3.4 is not above the back 2.1/3.2/3.4, so no opportunity on those prices.
    matches[1].home_odds = 1.5
    found = BackLayDetector().find(matches)
    assert len(found) == 1
    assert found[0].home_team == "Liverpool"
    assert found[0].lay_bookmaker == "Orbit"


def _token(index: int) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyz"
    chars = []
    value = index
    for _ in range(3):
        chars.append(alphabet[value % 26])
        value //= 26
    return "".join(chars) + "united"


def test_full_book_grouping_stays_within_a_tick():
    matches = []
    for index in range(1500):
        home = _token(index)
        away = _token(index + 8000)
        matches.append(_odds("Betkanyon", home, away))
        matches.append(_odds("Orbit", f"{home} FC", away, side="BACK"))
        matches.append(_odds("Onwin", home, f"{away} SK"))
    started = time.perf_counter()
    events = MatchFinder().find(matches)
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0
    paired = [event for event in events if len(event.matches) == 3]
    assert len(paired) == 1500

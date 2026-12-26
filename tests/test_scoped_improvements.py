"""Scoped regression tests for the four authorized changes.

Covers GrandPasha domain, prematch revalidation, and the improved
matcher. Does not touch BetKanyon or the arbitrage formulas.
"""

from datetime import datetime, timedelta, timezone

from engine.matcher import EventMatcher
from engine.match_finder import MatchFinder
from engine.opportunity_validity import revalidate_prematch_opportunities
from models.match import MatchOdds
from parsers.grandpasha.constants import LIVE_PAGE, PREMATCH_PAGE, SITE


NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _odds(book, home, away, h, d, a, *, feed="prematch", status=None, collected=None):
    return MatchOdds(
        bookmaker=book,
        competition="League",
        sport="football",
        market="Match Odds",
        home_team=home,
        away_team=away,
        home_odds=h,
        draw_odds=d,
        away_odds=a,
        start_time=NOW,
        collected_at=collected or NOW,
        feed_type=feed,
        event_status=status,
    )


def test_grandpasha_domain_is_9101():
    assert "grandpashabet9101.com" in SITE
    assert "grandpashabet9101.com" in LIVE_PAGE
    assert "grandpashabet9101.com" in PREMATCH_PAGE
    assert "btag=38644247_484946" in SITE
    assert "grandpashabet9100.com" not in SITE


def test_exact_and_punctuated_names_match():
    matcher = EventMatcher()
    left = _odds("Betkanyon", "Liverpool", "Chelsea", 2.1, 3.3, 3.6)
    right = _odds("GrandPasha", "Liverpool FC", "Chelsea FC", 2.2, 3.4, 3.5)
    assert matcher.is_same_event(left, right) is True


def test_accents_and_spacing_match():
    matcher = EventMatcher()
    left = _odds("Betkanyon", "Atlético Madrid", "Real Sociedad", 2.1, 3.3, 3.6)
    right = _odds("GrandPasha", "Atletico  Madrid", "Real Sociedad", 2.2, 3.4, 3.5)
    assert matcher.is_same_event(left, right) is True


def test_similar_but_different_clubs_do_not_match():
    matcher = EventMatcher()
    left = _odds("Betkanyon", "Sporting Lisbon", "Benfica", 2.1, 3.3, 3.6)
    right = _odds("GrandPasha", "Sporting Braga", "Benfica", 2.2, 3.4, 3.5)
    assert matcher.is_same_event(left, right) is False


def test_reversed_orientation_matches_when_both_sides_agree():
    matcher = EventMatcher()
    left = _odds("Betkanyon", "Liverpool", "Chelsea", 2.1, 3.3, 3.6)
    right = _odds("GrandPasha", "Chelsea", "Liverpool", 2.2, 3.4, 3.5)
    assert matcher.is_same_event(left, right) is True


def test_sport_mismatch_is_rejected():
    matcher = EventMatcher()
    left = _odds("Betkanyon", "Liverpool", "Chelsea", 2.1, 3.3, 3.6)
    right = _odds("GrandPasha", "Liverpool", "Chelsea", 2.2, 3.4, 3.5)
    right.sport = "tennis"
    assert matcher.is_same_event(left, right) is False


def test_finder_groups_normalized_names_and_rejects_near_misses():
    finder = MatchFinder()
    matches = [
        _odds("Betkanyon", "Liverpool", "Chelsea", 2.1, 3.3, 3.6),
        _odds("GrandPasha", "Liverpool FC", "Chelsea FC", 2.2, 3.4, 3.5),
        _odds("Betkanyon", "Sporting Lisbon", "Benfica", 2.0, 3.4, 3.8),
        _odds("GrandPasha", "Sporting Braga", "Benfica", 2.1, 3.5, 3.7),
    ]
    events = finder.find(matches)
    liverpool = [e for e in events if "Liverpool" in e.home_team or "Liverpool" in e.away_team]
    assert any(len(e.matches) == 2 for e in liverpool)
    sporting = [e for e in events if "Sporting" in e.home_team]
    assert all(len(e.matches) == 1 for e in sporting)


class _FakeResult:
    def __init__(self, best):
        self.best_odds = best


class _FakeBest:
    def __init__(self, home, draw, away):
        self.home_match = home
        self.draw_match = draw
        self.away_match = away


class _FakeOpportunity:
    def __init__(self, home, draw, away):
        self.result = _FakeResult(_FakeBest(home, draw, away))


def test_opportunity_stays_while_prices_still_form_an_arb():
    home = _odds("GrandPasha", "Benfica", "Sporting Lisbon", 2.35, 3.4, 3.2)
    draw = _odds("Betkanyon", "Benfica", "Sporting Lisbon", 2.1, 4.4, 4.55)
    away = _odds("Betkanyon", "Benfica", "Sporting Lisbon", 2.1, 4.4, 4.55)
    opportunity = _FakeOpportunity(home, draw, away)
    kept = revalidate_prematch_opportunities([opportunity], [home, draw, away])
    assert kept == [opportunity]


def test_opportunity_is_removed_when_updated_odds_kill_the_arb():
    home = _odds("GrandPasha", "Benfica", "Sporting Lisbon", 2.35, 3.4, 3.2)
    draw = _odds("Betkanyon", "Benfica", "Sporting Lisbon", 2.1, 4.4, 4.55)
    away = _odds("Betkanyon", "Benfica", "Sporting Lisbon", 2.1, 4.4, 4.55)
    opportunity = _FakeOpportunity(home, draw, away)
    # Later Betkanyon prices no longer form an arb with GrandPasha.
    updated = _odds(
        "Betkanyon",
        "Benfica",
        "Sporting Lisbon",
        1.40,
        2.10,
        2.20,
        collected=NOW + timedelta(seconds=30),
    )
    kept = revalidate_prematch_opportunities([opportunity], [home, updated])
    assert kept == []


def test_opportunity_is_removed_when_market_is_no_longer_actionable():
    home = _odds("GrandPasha", "Benfica", "Sporting Lisbon", 2.35, 3.4, 3.2)
    draw = _odds("Betkanyon", "Benfica", "Sporting Lisbon", 2.1, 4.4, 4.55, status="CLOSED")
    away = _odds("Betkanyon", "Benfica", "Sporting Lisbon", 2.1, 4.4, 4.55, status="CLOSED")
    opportunity = _FakeOpportunity(home, draw, away)
    kept = revalidate_prematch_opportunities([opportunity], [home, draw, away])
    assert kept == []

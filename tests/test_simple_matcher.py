from datetime import datetime, timezone

from engine.matcher import EventMatcher
from models.match import MatchOdds


def _row(book, home, away, competition, start, feed="prematch"):
    return MatchOdds(
        bookmaker=book,
        competition=competition,
        sport="Football",
        market="1X2",
        home_team=home,
        away_team=away,
        home_odds=2.0,
        draw_odds=3.0,
        away_odds=4.0,
        start_time=start,
        collected_at=start,
        feed_type=feed,
    )


def test_prefix_kickoff_and_translated_league_pair():
    matcher = EventMatcher()
    kickoff = datetime(2026, 12, 28, 17, 0, tzinfo=timezone.utc)
    turkish = _row("GrandPasha", "Galatasaray", "Fenerbahce", "Süper Lig", kickoff)
    english = _row("Betfair", "Galatasaray SK", "Fenerbahçe", "Turkish Super Lig", kickoff)
    assert matcher.is_same_event(turkish, english)


def test_same_prefix_different_kickoff_does_not_pair():
    matcher = EventMatcher()
    first = datetime(2026, 12, 28, 17, 0, tzinfo=timezone.utc)
    second = datetime(2026, 12, 28, 19, 0, tzinfo=timezone.utc)
    left = _row("GrandPasha", "Arsenal", "Chelsea", "Premier League", first)
    right = _row("Betfair", "Arsenal", "Chelsea", "Premier League", second)
    assert matcher.is_same_event(left, right) is False


def test_same_prefix_and_kickoff_different_league_does_not_pair():
    matcher = EventMatcher()
    kickoff = datetime(2026, 12, 28, 17, 0, tzinfo=timezone.utc)
    left = _row("GrandPasha", "Arsenal", "Chelsea", "Premier League", kickoff)
    right = _row("Betfair", "Arsenal", "Chelsea", "FA Cup", kickoff)
    assert matcher.is_same_event(left, right) is False


def test_turkish_champions_league_name_translates():
    matcher = EventMatcher()
    kickoff = datetime(2026, 12, 28, 20, 0, tzinfo=timezone.utc)
    left = _row("GrandPasha", "Real Madrid", "Manchester City", "Şampiyonlar Ligi", kickoff)
    right = _row("Betfair", "Real Madrid", "Man City", "Champions League", kickoff)
    assert matcher.is_same_event(left, right)

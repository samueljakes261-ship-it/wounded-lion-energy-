"""Leading Al normalization and BACK/LAY same-event pairing."""

from datetime import datetime, timedelta, timezone

from engine.back_lay_detector import BackLayDetector
from engine.normalizer import TeamNameNormalizer
from models.match import MatchOdds


NOW = datetime(2026, 12, 29, 14, 0, tzinfo=timezone.utc)


def test_leading_al_is_removed_and_internal_al_is_kept():
    normalizer = TeamNameNormalizer()
    expected = {
        "Al Arabi": "arabi",
        "Al Hussein": "hussein",
        "Al Bukayriyah": "bukayriyah",
        "Al Najma": "najma",
        "Al Nasr": "nasr",
        "Al Sharjah": "sharjah",
        "Al Orubah": "orubah",
        "  al   arabI ": "arabi",
        "AL-AKHDOUD": "akhdoud",
        "Arsenal": "arsenal",
        "Real Madrid": "real madrid",
        "Crystal Palace": "crystal palace",
        "Al": "al",
    }
    for raw, cleaned in expected.items():
        assert normalizer.normalize(raw) == cleaned


def _quote(book, home, away, home_odds, draw_odds, away_odds, *, side="BACK",
           competition="Saudi League", kickoff=NOW, sport="football", feed="live"):
    return MatchOdds(
        bookmaker=book,
        competition=competition,
        sport=sport,
        market="1X2",
        home_team=home,
        away_team=away,
        home_odds=home_odds,
        draw_odds=draw_odds,
        away_odds=away_odds,
        start_time=kickoff,
        collected_at=NOW,
        side=side,
        feed_type=feed,
    )


def test_same_fixture_with_al_variation_can_pair():
    back = _quote("GrandPasha", "Al Bukayriyah FC", "Al Najma", 2.10, 3.40, 3.80)
    lay = _quote("Betfair", "Bukayriyah", "Al Najma Club", 1.90, 3.50, 4.00, side="LAY")
    found = BackLayDetector().find([back, lay])
    assert any(item.outcome == "HOME" and item.lay_odds == 1.90 for item in found)


def test_unrelated_al_fixtures_cannot_share_a_card():
    quotes = [
        _quote("Betfair", "Al Bukayriyah", "Al Najma Club", 7.60, 3.50, 1.75, side="BACK"),
        _quote("Betfair", "Al Nasr U19", "Al Hamriyah U19", 1.32, 2.52, 4.70, side="LAY"),
        _quote("Betfair", "Al Fath U19", "Al Sharjah U19", 28.00, 32.00, 1.02, side="LAY"),
        _quote("Betfair", "Al-Akhdoud", "Al Orubah", 16.00, 5.10, 1.33, side="LAY"),
    ]
    found = BackLayDetector().find(quotes)
    assert found == []


def test_same_prefix_and_different_opponent_are_rejected():
    back = _quote("GrandPasha", "Al Nasr", "Al Hamriyah", 2.40, 3.10, 3.20)
    lay = _quote("Betfair", "Al Nasr", "Al Orubah", 1.80, 3.40, 4.50, side="LAY")
    assert BackLayDetector().find([back, lay]) == []


def test_swapped_orientation_is_rejected():
    back = _quote("GrandPasha", "Al Arabi", "Al Hussein", 2.20, 3.10, 3.40)
    lay = _quote("Betfair", "Al Hussein", "Al Arabi", 1.90, 3.20, 3.60, side="LAY")
    assert BackLayDetector().find([back, lay]) == []


def test_different_kickoff_and_known_competition_are_rejected():
    back = _quote("GrandPasha", "Al Sharjah", "Al Nasr", 2.30, 3.20, 3.10)
    later = _quote(
        "Betfair", "Al Sharjah", "Al Nasr", 1.90, 3.30, 3.40,
        side="LAY", kickoff=NOW + timedelta(hours=3),
    )
    other_league = _quote(
        "Betfair", "Al Sharjah", "Al Nasr", 1.90, 3.30, 3.40,
        side="LAY", competition="UAE League",
    )
    missing_league = _quote(
        "Betfair", "Al Sharjah", "Al Nasr", 1.90, 3.30, 3.40,
        side="LAY", competition="",
    )
    assert BackLayDetector().find([back, later]) == []
    assert BackLayDetector().find([back, other_league]) == []
    assert BackLayDetector().find([back, missing_league])


def test_different_sport_is_rejected():
    back = _quote("GrandPasha", "Al Orubah", "Al Najma", 2.10, 3.20, 3.50)
    lay = _quote("Betfair", "Al Orubah", "Al Najma", 1.80, 3.30, 3.70, side="LAY", sport="basketball")
    assert BackLayDetector().find([back, lay]) == []


def test_shared_prefix_and_kickoff_do_not_pair_without_full_names():
    back = _quote("GrandPasha", "Sporting Lisbon", "Benfica", 2.40, 3.20, 3.10)
    lay = _quote("Betfair", "Sporting Gijon", "Benfica B", 1.70, 3.60, 5.20, side="LAY")
    assert BackLayDetector().find([back, lay]) == []

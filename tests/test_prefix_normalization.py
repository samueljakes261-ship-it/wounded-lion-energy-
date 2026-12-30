"""Prefix and club-abbreviation normalization, without weakening identity."""

from datetime import datetime, timezone

from engine.back_lay_detector import BackLayDetector
from engine.matcher import EventMatcher
from engine.normalizer import TeamNameNormalizer
from models.match import MatchOdds


NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
normalizer = TeamNameNormalizer()


def test_linguistic_prefixes_are_removed_once():
    expected = {
        "Al Ahly": "ahly",
        "AL-AHLY": "ahly",
        "El Daklyeh": "daklyeh",
        "el-mansurah": "mansurah",
        "Ar Rayyan": "rayyan",
        "Ad Duhail": "duhail",
        "As Roma": "roma",
        "Es Tunis": "tunis",
        "En Avant": "avant",
        "An Nasr": "nasr",
        "De Graafschap": "graafschap",
        "La Coruna": "coruna",
        "Le Havre": "havre",
        "Los Angeles": "angeles",
        "Las Palmas": "palmas",
        "San Lorenzo": "lorenzo",
        "Santa Clara": "clara",
        "São Paulo": "paulo",
        "Saint Etienne": "etienne",
        "St. Etienne": "etienne",
        "Ste. Genevieve": "genevieve",
    }
    for raw, cleaned in expected.items():
        assert normalizer.normalize(raw) == cleaned, raw


def test_club_abbreviations_are_optional_markers():
    expected = {
        "FC Barcelona": "barcelona",
        "AFC Bournemouth": "bournemouth",
        "AC Milan": "milan",
        "AS Monaco": "monaco",
        "SC Braga": "braga",
        "RC Lens": "lens",
        "CF Montreal": "montreal",
        "CD Leganes": "leganes",
        "UD Las Palmas": "palmas",
        "CA Penarol": "penarol",
        "SV Darmstadt": "darmstadt",
        "VfB Stuttgart": "stuttgart",
        "VfL Wolfsburg": "wolfsburg",
        "TSV Hartberg": "hartberg",
        "SpVgg Greuther": "greuther",
        "FK Crvena": "crvena",
        "SK Slavia": "slavia",
        "NK Osijek": "osijek",
        "OGC Nice": "nice",
        "SSC Napoli": "napoli",
        "SS Lazio": "lazio",
        "Barcelona FC": "barcelona",
        "A.C. Milan": "milan",
    }
    for raw, cleaned in expected.items():
        assert normalizer.normalize(raw) == cleaned, raw


def test_meaningful_club_words_are_kept():
    expected = {
        "Real Madrid": "real madrid",
        "Deportivo": "deportivo",
        "Atlético Madrid": "atletico madrid",
        "Sporting Lisbon": "sporting lisbon",
        "Olympique": "olympique",
        "Borussia Dortmund": "borussia dortmund",
        "Eintracht Frankfurt": "eintracht frankfurt",
        "Dynamo Kyiv": "dynamo kyiv",
        "Rangers": "rangers",
        "Manchester United": "manchester united",
        "Athletic Bilbao": "athletic bilbao",
        "Manchester City": "manchester city",
        "Wolves Wanderers": "wolves wanderers",
        "Nacional": "nacional",
        "Universitario": "universitario",
        "Vitória": "vitoria",
        "Académica": "academica",
    }
    for raw, cleaned in expected.items():
        assert normalizer.normalize(raw) == cleaned, raw


def test_egyptian_teams_stay_distinct():
    names = {
        "El Daklyeh": "daklyeh",
        "El Mansurah": "mansurah",
        "El Alameen": "alameen",
        "El Obuor": "obuor",
    }
    cleaned = {raw: normalizer.normalize(raw) for raw in names}
    assert cleaned == names
    assert len(set(cleaned.values())) == 4


def test_normalization_is_idempotent_and_does_not_recurse():
    for raw in ("Al Ahly", "El Daklyeh", "FC Barcelona", "Real Madrid", "Al"):
        once = normalizer.normalize(raw)
        assert normalizer.normalize(once) == once
    assert normalizer.normalize("Al") == "al"


def _match(book, home, away, *, side="BACK", competition="Egypt Premier",
           kickoff=NOW, sport="football", feed="prematch"):
    return MatchOdds(
        bookmaker=book,
        competition=competition,
        sport=sport,
        market="1X2",
        home_team=home,
        away_team=away,
        home_odds=2.0,
        draw_odds=3.2,
        away_odds=3.8,
        start_time=kickoff,
        collected_at=NOW,
        side=side,
        feed_type=feed,
    )


def test_same_fixture_across_books_matches_live_and_prematch():
    matcher = EventMatcher()
    for feed in ("live", "prematch"):
        left = _match("GrandPasha", "El Daklyeh SC", "El Mansurah", feed=feed)
        right = _match("Betfair", "Daklyeh", "Al Mansurah FC", feed=feed)
        assert matcher.is_same_event(left, right)


def test_different_egyptian_fixtures_never_pair():
    back = _match("Betfair", "El Daklyeh", "El Mansurah")
    lay = _match("Betfair", "El Alameen", "El Obuor", side="LAY")
    assert EventMatcher().is_same_event(back, lay) is False
    assert BackLayDetector().find([back, lay]) == []


def test_shared_prefix_is_not_enough():
    back = _match("GrandPasha", "Al Ahly", "Al Masry")
    lay = _match("Betfair", "Al Hilal", "Al Nassr", side="LAY")
    assert EventMatcher().is_same_event(back, lay) is False
    assert BackLayDetector().find([back, lay]) == []

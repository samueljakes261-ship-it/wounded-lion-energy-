"""Opportunity cards follow the latest quotes. No network."""

from datetime import datetime, timedelta, timezone

from engine.back_lay_detector import BackLayDetector
from engine.opportunity_validity import (
    accept_snapshot,
    drop_prematch_superseded_by_live,
    publish_recalculated,
    quote_is_actionable,
    quote_is_fresh,
)
from models.match import MatchOdds


NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def _odds(book, home, away, h, d, a, *, feed="live", status=None, collected=None, market="Match Odds", line=None):
    return MatchOdds(
        bookmaker=book,
        competition="League",
        sport="football",
        market=market,
        home_team=home,
        away_team=away,
        home_odds=h,
        draw_odds=d,
        away_odds=a,
        start_time=NOW,
        collected_at=collected or NOW,
        side="LAY" if book == "Orbit" and feed == "live" else None,
        feed_type=feed,
        event_status=status,
        line=line,
    )


def test_closed_cancelled_and_suspended_quotes_are_not_actionable():
    assert quote_is_actionable(_odds("Betkanyon", "A", "B", 2, 3, 4, status="CLOSED")) is False
    assert quote_is_actionable(_odds("Betkanyon", "A", "B", 2, 3, 4, status="CANCELLED")) is False
    assert quote_is_actionable(_odds("Betkanyon", "A", "B", 2, 3, 4, status="SUSPENDED")) is False


def test_delayed_event_is_not_treated_as_completed():
    assert quote_is_actionable(_odds("Betkanyon", "A", "B", 2, 3, 4, status="DELAYED")) is True
    assert quote_is_actionable(_odds("Betkanyon", "A", "B", 2, 3, 4, status="POSTPONED")) is True
    assert quote_is_actionable(_odds("Betkanyon", "A", "B", 2, 3, 4, status=None)) is True


def test_prematch_quote_drops_when_the_same_event_is_live():
    prematch = _odds("Betkanyon", "Alpha FC", "Beta FC", 2.2, 3.2, 3.4, feed="prematch")
    live = _odds("Orbit", "Alpha FC", "Beta FC", 2.1, 3.3, 3.5, feed="live")
    other = _odds("Betkanyon", "Gamma FC", "Delta FC", 2.2, 3.2, 3.4, feed="prematch")
    kept = drop_prematch_superseded_by_live([prematch, other], [live])
    assert kept == [other]


def test_stale_quote_is_not_fresh_and_a_duplicate_timestamp_is():
    stale = _odds("Betkanyon", "A", "B", 2, 3, 4, collected=NOW - timedelta(seconds=61))
    fresh = _odds("Betkanyon", "A", "B", 2, 3, 4, collected=NOW - timedelta(seconds=5))
    assert quote_is_fresh(stale, NOW, live_limit=30, prematch_limit=900) is False
    assert quote_is_fresh(fresh, NOW, live_limit=30, prematch_limit=900) is True
    prematch = _odds(
        "Betkanyon", "A", "B", 2, 3, 4, feed="prematch", collected=NOW - timedelta(seconds=120),
    )
    assert quote_is_fresh(prematch, NOW, live_limit=30, prematch_limit=900) is True


def test_odds_decrease_removes_the_back_lay_card():
    back = _odds("Betkanyon", "Home FC", "Away FC", 2.20, 3.4, 3.2)
    back.side = None
    lay = _odds("Orbit", "Home FC", "Away FC", 2.10, 3.5, 3.3)
    lay.side = "LAY"
    first = BackLayDetector().find([back, lay])
    assert any(item.outcome == "HOME" for item in first)
    back.home_odds = 1.95
    second = publish_recalculated(BackLayDetector().find([back, lay]))
    assert [item for item in second if item.outcome == "HOME"] == []


def test_odds_increase_can_publish_a_new_card():
    back = _odds("Betkanyon", "Home FC", "Away FC", 2.00, 3.4, 3.2)
    lay = _odds("Orbit", "Home FC", "Away FC", 2.10, 3.5, 3.3)
    lay.side = "LAY"
    assert BackLayDetector().find([back, lay]) == []
    back.home_odds = 2.40
    cards = publish_recalculated(BackLayDetector().find([back, lay]))
    assert len([item for item in cards if item.outcome == "HOME"]) == 1
    assert cards[0].back_odds == 2.40


def test_unrelated_event_change_keeps_the_other_card():
    back = _odds("Betkanyon", "Home FC", "Away FC", 2.20, 3.4, 3.2)
    lay = _odds("Orbit", "Home FC", "Away FC", 2.10, 3.5, 3.3)
    lay.side = "LAY"
    other_back = _odds("Betkanyon", "Gamma FC", "Delta FC", 1.80, 3.4, 4.2)
    other_lay = _odds("Orbit", "Gamma FC", "Delta FC", 1.90, 3.5, 4.4)
    other_lay.side = "LAY"
    other_lay.away_odds = 4.0
    cards = BackLayDetector().find([back, lay, other_back, other_lay])
    homes = {item.home_team for item in cards if item.outcome == "HOME"}
    assert "Home FC" in homes


def test_unrelated_line_change_keeps_the_other_card():
    back = _odds("Betkanyon", "Home FC", "Away FC", 2.20, 3.4, 3.2, market="Over/Under 2.5", line=2.5)
    back.side = None
    lay = _odds("Orbit", "Home FC", "Away FC", 2.10, 3.5, 3.3, market="Over/Under 2.5", line=2.5)
    lay.side = "LAY"
    other_back = _odds("Betkanyon", "Home FC", "Away FC", 1.80, 3.4, 1.90, market="Over/Under 3.5", line=3.5)
    other_back.side = None
    other_lay = _odds("Orbit", "Home FC", "Away FC", 1.90, 3.5, 2.00, market="Over/Under 3.5", line=3.5)
    other_lay.side = "LAY"
    cards = publish_recalculated(BackLayDetector().find([back, lay, other_back, other_lay]))
    lines = {item.line for item in cards}
    assert 2.5 in lines
    assert 3.5 not in lines


def test_duplicate_odds_do_not_drop_a_still_valid_card():
    back = _odds("Betkanyon", "Home FC", "Away FC", 2.20, 3.4, 3.2)
    lay = _odds("Orbit", "Home FC", "Away FC", 2.10, 3.5, 3.3)
    lay.side = "LAY"
    first = BackLayDetector().find([back, lay])
    second = publish_recalculated(BackLayDetector().find([back, lay]))
    assert len(second) == len(first)
    assert second[0].back_odds == first[0].back_odds


def test_stale_generation_cannot_restore_a_card():
    assert accept_snapshot(2, 2) is True
    assert accept_snapshot(1, 2) is False


def test_empty_recalculation_replaces_the_cache(tmp_path, monkeypatch):
    import collector

    cache = tmp_path / "cached_opportunities.json"
    monkeypatch.setattr(collector, "CACHE_FILE", cache)
    collector._cache_writes.pop(str(cache), None)
    back = _odds("Betkanyon", "Home FC", "Away FC", 2.20, 3.4, 3.2)
    lay = _odds("Orbit", "Home FC", "Away FC", 2.10, 3.5, 3.3)
    lay.side = "LAY"
    cards = BackLayDetector().find([back, lay])
    collector._write_cache([], back_lay_opportunities=cards)
    assert cache.exists()
    assert "Home FC" in cache.read_text(encoding="utf-8")
    collector._write_cache([])
    assert cache.read_text(encoding="utf-8").strip() == "[]"

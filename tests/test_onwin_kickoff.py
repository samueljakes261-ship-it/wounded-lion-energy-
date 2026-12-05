"""Finished Onwin matches are not current live or prematch prices."""

from datetime import datetime, timedelta, timezone

from experiments.onwin_vps.cdp_frames import CdpFrameFeed
from parsers.onwin.kickoff import (
    catalogue_needs_reload,
    catalogue_prices_are_current,
    kickoff_is_current,
)
from parsers.onwin.remote_snapshot import peek_stored, store_local_snapshot


def test_a_prematch_kickoff_in_the_past_is_not_current():
    now = datetime(2026, 12, 5, 20, 32, tzinfo=timezone.utc)
    assert kickoff_is_current(now - timedelta(days=6), feed="prematch", now=now) is False
    assert kickoff_is_current(now + timedelta(hours=18), feed="prematch", now=now) is True


def test_a_live_kickoff_from_a_previous_day_is_not_in_play():
    now = datetime(2026, 12, 5, 20, 32, tzinfo=timezone.utc)
    assert kickoff_is_current(now - timedelta(days=6), feed="live", now=now) is False
    assert kickoff_is_current(now - timedelta(minutes=40), feed="live", now=now) is True


def test_a_catalogue_of_finished_matches_needs_a_reload():
    assert catalogue_needs_reload(0, 9, "live") is True
    assert catalogue_needs_reload(4, 0, "live") is False
    assert catalogue_needs_reload(200, 1100, "prematch") is True
    assert catalogue_needs_reload(500, 10, "prematch") is False


def test_prices_from_a_finished_catalogue_are_not_current():
    # The collector file held 152 events still to kick off and 1148
    # whose kickoff had passed. The 152 prices came from that same file.
    assert catalogue_prices_are_current(152, 1148, "prematch") is False
    assert catalogue_prices_are_current(500, 10, "prematch") is True
    assert catalogue_prices_are_current(0, 9, "live") is False
    assert catalogue_prices_are_current(4, 1, "live") is True
    assert catalogue_prices_are_current(0, 0, "prematch") is False


def test_an_empty_snapshot_can_replace_a_finished_book(tmp_path, monkeypatch):
    monkeypatch.setenv("ONWIN_REMOTE_SNAPSHOT", str(tmp_path / "live.json"))
    now = datetime(2026, 12, 5, 20, 32, tzinfo=timezone.utc)
    from models.match import MatchOdds

    match = MatchOdds(
        bookmaker="OnWin",
        competition="Premiership",
        sport="football",
        market="1X2",
        home_team="Birkenhead United",
        away_team="Miramar Rangers",
        home_odds=1.62,
        draw_odds=3.80,
        away_odds=4.10,
        start_time=now - timedelta(days=6),
        collected_at=now,
        feed_type="live",
    )
    assert store_local_snapshot([match], now)["accepted"] is True
    cleared = store_local_snapshot([], now, allow_empty=True)
    assert cleared["accepted"] is True
    assert peek_stored(now) is None


def test_reloading_a_tab_forgets_its_saved_odds_request():
    feed = CdpFrameFeed()
    feed._session_lane["session"] = "live"
    feed._feed_calls[("session", "snapshot")] = {
        "url": "https://example.test/get_main_line",
        "session_id": "session",
        "kind": "snapshot",
    }
    feed._replay_at[("session", "snapshot")] = 1.0
    feed.forget_lane_feeds("live")
    assert feed._feed_calls == {}
    assert feed._replay_at == {}

"""Orbit live and prematch health stay independent. No network."""

from parsers.orbit.adapter import OrbitAdapter
from parsers.orbit.health import badge_override, reconnect_delay
from parsers.orbit.models import MarketOdds, RunnerOdds


def test_reconnect_delay_is_jittered_around_the_backoff():
    assert reconnect_delay(10, 0) == 5
    assert reconnect_delay(10, 1) == 15
    assert 5 < reconnect_delay(10, 0.25) < 15


def test_quiet_live_socket_is_recovering_not_degraded():
    now = 1_000.0
    status = {
        "status": "running",
        "last_update_at": now - 45,
        "last_heartbeat_at": now - 2,
    }
    assert badge_override(status, now, odds_limit=30, quiet_window=90) == "RECOVERING"


def test_dead_socket_is_left_to_the_shared_classifier():
    now = 1_000.0
    status = {
        "status": "running",
        "last_update_at": now - 45,
        "last_heartbeat_at": now - 40,
    }
    assert badge_override(status, now, odds_limit=30, quiet_window=90) is None


def test_fresh_odds_are_not_overridden():
    now = 1_000.0
    status = {
        "status": "running",
        "last_update_at": now - 2,
        "last_heartbeat_at": now - 1,
    }
    assert badge_override(status, now, odds_limit=30, quiet_window=90) is None


def test_prematch_quiet_window_does_not_use_the_live_limit():
    now = 1_000.0
    status = {
        "status": "running",
        "last_update_at": now - 45,
        "last_heartbeat_at": now - 1,
    }
    assert badge_override(status, now, odds_limit=900, quiet_window=1800) is None


def test_quiet_connected_orbit_badge_is_recovering():
    import time
    from datetime import datetime, timezone

    import collector

    now = time.time()
    status = {
        "status": "running",
        "last_update_at": now - 45,
        "last_heartbeat_at": now - 2,
        "consecutive_failures": 0,
    }
    snap = collector._orbit_snapshot(
        "Orbit", "running", 45, True, status, datetime.now(timezone.utc),
    )
    assert snap["collectorStatus"] == "RECOVERING"


def test_failure_streak_is_not_relabelled_recovering():
    import time
    from datetime import datetime, timezone

    import collector

    now = time.time()
    status = {
        "status": "running",
        "last_update_at": now - 45,
        "last_heartbeat_at": now - 2,
        "consecutive_failures": 3,
    }
    snap = collector._orbit_snapshot(
        "Orbit", "running", 45, True, status, datetime.now(timezone.utc),
    )
    assert snap["collectorStatus"] == "DEGRADED"


def test_closed_orbit_market_produces_no_quote():
    market = MarketOdds(
        market_id="1.1",
        event_id="e",
        market_status="CLOSED",
        in_play=False,
        runners=[
            RunnerOdds(1, name="Home FC", back=[{"index": 0, "odds": 2.0, "amount": 1}], lay=[], traded_volume=0),
            RunnerOdds(2, name="Away FC", back=[{"index": 0, "odds": 3.0, "amount": 1}], lay=[], traded_volume=0),
            RunnerOdds(3, name="The Draw", back=[{"index": 0, "odds": 3.4, "amount": 1}], lay=[], traded_volume=0),
        ],
        home_team="Home FC",
        away_team="Away FC",
        competition="League",
        sport="Soccer",
        market_name="Match Odds",
        start_time=1_700_000_000_000,
        total_matched=1,
    )
    assert OrbitAdapter.to_match_odds(market, side="BACK") is None

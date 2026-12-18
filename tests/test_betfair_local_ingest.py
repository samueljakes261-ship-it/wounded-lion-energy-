"""PC Betfair posts land in the same snapshot the engine reads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from parsers.betfair_exchange.local_collector import live_ingest_url, prematch_ingest_url
from parsers.betfair_exchange.remote_snapshot import (
    IngestRejected,
    accept_remote_snapshot,
    live_feed,
    prematch_feed,
)


def _row(feed: str, collected: datetime, side: str = "BACK") -> dict:
    return {
        "bookmaker": "Betfair",
        "competition": "România Liga I",
        "sport": "football",
        "market": "1x2",
        "home_team": "Farul Constanța",
        "away_team": "Argeș Pitești",
        "home_odds": 2.1,
        "draw_odds": 3.4,
        "away_odds": 3.6,
        "start_time": "2026-12-18T15:00:00.000Z",
        "collected_at": collected.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "side": side,
        "feed_type": feed,
        "event_status": "OPEN",
        "in_play": feed == "live",
        "event_id": "36438098",
    }


@pytest.fixture
def snapshots(tmp_path, monkeypatch):
    monkeypatch.setenv("BETFAIR_EXCHANGE_LIVE_SNAPSHOT", str(tmp_path / "live.json"))
    monkeypatch.setenv("BETFAIR_EXCHANGE_PREMATCH_SNAPSHOT", str(tmp_path / "pre.json"))
    monkeypatch.setenv("BETFAIR_EXCHANGE_INGEST_TOKEN", "local-test-token")
    return datetime.now(timezone.utc)


def test_live_post_keeps_raw_back_odds_and_rejects_lay(snapshots):
    now = snapshots
    stored = accept_remote_snapshot(
        "live",
        {
            "matches": [_row("live", now)],
            "delayed": True,
            "virtual": True,
            "notice": "observational",
            "route": "proxy",
            "last_match_time": "2026-12-18T00:15:49.252Z",
        },
        "Bearer local-test-token",
        now,
    )
    assert stored["accepted"] is True
    assert stored["count"] == 1
    feed = live_feed(now)
    assert feed["matches"][0].home_odds == 2.1
    assert feed["matches"][0].side == "BACK"
    assert feed["matches"][0].feed_type == "live"
    assert feed["receipt"]["delayed"] is True
    assert feed["receipt"]["virtual"] is True
    assert feed["receipt"]["route"] == "proxy"
    with pytest.raises(IngestRejected) as rejected:
        accept_remote_snapshot(
            "live",
            {"matches": [_row("live", now, side="LAY")]},
            "Bearer local-test-token",
            now,
        )
    assert rejected.value.status_code == 400


def test_missing_and_wrong_tokens_are_refused(snapshots, monkeypatch):
    now = snapshots
    with pytest.raises(IngestRejected) as rejected:
        accept_remote_snapshot("live", {"matches": [_row("live", now)]}, "", now)
    assert rejected.value.status_code == 401
    monkeypatch.delenv("BETFAIR_EXCHANGE_INGEST_TOKEN")
    with pytest.raises(IngestRejected) as missing:
        accept_remote_snapshot(
            "live",
            {"matches": [_row("live", now)]},
            "Bearer local-test-token",
            now,
        )
    assert missing.value.status_code == 503


def test_stale_live_is_rejected_and_prematch_still_accepts_that_age(snapshots):
    now = snapshots
    old = now - timedelta(seconds=120)
    with pytest.raises(IngestRejected) as rejected:
        accept_remote_snapshot(
            "live",
            {"matches": [_row("live", old)]},
            "Bearer local-test-token",
            now,
        )
    assert rejected.value.reason == "stale"
    stored = accept_remote_snapshot(
        "prematch",
        {"matches": [_row("prematch", old)]},
        "Bearer local-test-token",
        now,
    )
    assert stored["accepted"] is True
    assert prematch_feed(now)["matches"][0].home_odds == 2.1
    assert live_feed(now) is None


def test_an_empty_post_leaves_the_previous_book(snapshots):
    now = snapshots
    accept_remote_snapshot(
        "live",
        {"matches": [_row("live", now)]},
        "Bearer local-test-token",
        now,
    )
    result = accept_remote_snapshot("live", {"matches": []}, "Bearer local-test-token", now)
    assert result == {"accepted": False, "reason": "no matches"}
    assert live_feed(now)["event_count"] == 1


def test_api_routes_accept_the_same_body(snapshots):
    import api

    now = snapshots
    result = api.ingest_betfair_live(
        {"matches": [_row("live", now)], "route": "direct"},
        "Bearer local-test-token",
    )
    assert result["accepted"] is True
    prematch = api.ingest_betfair_prematch(
        {"matches": [_row("prematch", now)]},
        "Bearer local-test-token",
    )
    assert prematch["count"] == 1


def test_ip_ingest_url_uses_the_certificate_name(monkeypatch):
    monkeypatch.setenv(
        "BETFAIR_EXCHANGE_INGEST_URL",
        "https://135.125.151.59/betfair/live",
    )
    monkeypatch.delenv("BETFAIR_EXCHANGE_PREMATCH_INGEST_URL", raising=False)
    assert live_ingest_url() == "https://api.lintonbeautynrb.org/betfair/live"
    assert prematch_ingest_url() == "https://api.lintonbeautynrb.org/betfair/prematch"

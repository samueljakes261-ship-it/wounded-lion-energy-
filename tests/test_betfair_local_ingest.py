"""PC Betfair posts land in the same snapshot the engine reads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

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


def test_live_post_keeps_back_and_lay_and_rejects_an_unknown_side(snapshots):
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
    lay = _row("live", now, side="LAY")
    lay["home_odds"] = 2.16
    lay["draw_odds"] = 3.55
    lay["away_odds"] = 3.8
    both = accept_remote_snapshot(
        "live",
        {"matches": [_row("live", now), lay]},
        "Bearer local-test-token",
        now,
    )
    assert both["accepted"] is True
    assert both["count"] == 2
    sides = {match.side: match.home_odds for match in live_feed(now)["matches"]}
    assert sides == {"BACK": 2.1, "LAY": 2.16}
    prematch_lay = _row("prematch", now, side="LAY")
    prematch_lay["home_odds"] = 4.5
    posted = accept_remote_snapshot(
        "prematch",
        {"matches": [_row("prematch", now), prematch_lay]},
        "Bearer local-test-token",
        now,
    )
    assert posted["count"] == 2
    prematch_sides = {match.side: match.home_odds for match in prematch_feed(now)["matches"]}
    assert prematch_sides == {"BACK": 2.1, "LAY": 4.5}
    with pytest.raises(IngestRejected) as rejected:
        accept_remote_snapshot(
            "live",
            {"matches": [_row("live", now, side="MIDDLE")]},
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


def test_pc_clock_does_not_reject_the_post(snapshots):
    now = snapshots
    ahead = now + timedelta(seconds=120)
    behind = now - timedelta(seconds=120)
    live = accept_remote_snapshot(
        "live",
        {"matches": [_row("live", ahead)]},
        "Bearer local-test-token",
        now,
    )
    prematch = accept_remote_snapshot(
        "prematch",
        {"matches": [_row("prematch", behind)]},
        "Bearer local-test-token",
        now,
    )
    assert live["accepted"] is True
    assert prematch["accepted"] is True
    assert live["collected_at"] == live_feed(now)["matches"][0].collected_at.strftime(
        "%Y-%m-%dT%H:%M:%S.%f"
    )[:-3] + "Z"
    assert live_feed(now)["matches"][0].home_odds == 2.1
    assert prematch_feed(now)["matches"][0].home_odds == 2.1
    assert live_feed(now + timedelta(seconds=31)) is None
    assert prematch_feed(now + timedelta(seconds=31))["matches"][0].home_odds == 2.1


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


def test_betfair_route_reads_the_token_from_the_checkout_env(snapshots, monkeypatch, tmp_path):
    import api

    now = snapshots
    monkeypatch.delenv("BETFAIR_EXCHANGE_INGEST_TOKEN")
    (tmp_path / ".env").write_text(
        "BETFAIR_EXCHANGE_INGEST_TOKEN=from-file\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(api, "_ROOT", tmp_path)
    result = api.ingest_betfair_live(
        {"matches": [_row("live", now)]},
        "Bearer from-file",
    )
    assert result["accepted"] is True


def test_betfair_paths_are_registered():
    import api

    paths = {getattr(route, "path", None) for route in api.app.routes}
    assert "/betfair/live" in paths
    assert "/betfair/prematch" in paths


def test_a_missing_route_logs_the_url_and_body(monkeypatch, capsys):
    class Response:
        status_code = 404
        text = '{"detail":"Not Found"}'

        def json(self):
            return {"detail": "Not Found"}

    monkeypatch.setenv("BETFAIR_EXCHANGE_INGEST_TOKEN", "token")
    monkeypatch.setattr(
        "parsers.betfair_exchange.local_collector.match_to_payload",
        lambda _match: {"bookmaker": "Betfair"},
    )
    monkeypatch.setattr(
        "parsers.betfair_exchange.local_collector.time.sleep",
        lambda _seconds: None,
    )
    monkeypatch.setattr(
        "parsers.betfair_exchange.local_collector.requests.post",
        lambda *args, **kwargs: Response(),
    )
    from parsers.betfair_exchange.local_collector import transmit

    assert transmit([object()], "https://api.lintonbeautynrb.org/betfair/live") is False
    output = capsys.readouterr().out
    assert "HTTP 404" in output
    assert "https://api.lintonbeautynrb.org/betfair/live" in output
    assert "Not Found" in output


def test_reload_script_restarts_the_listening_api_only():
    script = (Path(__file__).resolve().parents[1] / "scripts" / "reload-api.sh").read_text(
        encoding="utf-8"
    )
    assert "def ingest_betfair_live" in script
    assert "def ingest_betfair_prematch" in script
    assert "/betfair/live" in script
    assert "/betfair/prematch" in script
    assert "arbscanner-api" in script
    assert "systemctl restart arbscanner-frontend" not in script
    assert "systemctl start arbscanner-frontend" not in script
    assert "sport = :8000" in script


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

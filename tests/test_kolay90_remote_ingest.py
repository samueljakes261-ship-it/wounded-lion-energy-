"""Local Kolay90 snapshots enter the existing prematch pipeline."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from models.match import MatchOdds
from parsers.kolay90_prematch.snapshot import (
    IngestRejected,
    accept_remote_snapshot,
    load_fresh_matches,
    match_to_payload,
    prefer_remote_kolay90,
)
from parsers.kolay90_prematch.vnc_session import chrome_argv


NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)


def _match(collected_at=None, bookmaker="kolay90"):
    stamp = collected_at or NOW
    return MatchOdds(
        bookmaker=bookmaker,
        competition="Super Lig",
        sport="Football",
        market="1X2",
        home_team="Home",
        away_team="Away",
        home_odds=2.1,
        draw_odds=3.2,
        away_odds=3.4,
        start_time=NOW + timedelta(hours=2),
        collected_at=stamp,
        feed_type="prematch",
    )


@pytest.fixture
def snapshot_file(tmp_path, monkeypatch):
    path = tmp_path / "kolay90_remote_snapshot.json"
    monkeypatch.setenv("KOLAY90_REMOTE_SNAPSHOT", str(path))
    monkeypatch.setenv(
        "KOLAY90_LIVE_REMOTE_SNAPSHOT",
        str(tmp_path / "kolay90_live_remote_snapshot.json"),
    )
    monkeypatch.setenv("KOLAY90_INGEST_TOKEN", "local-test-token")
    return path


def test_accepts_fresh_kolay90_rows_and_drops_secrets(snapshot_file):
    row = match_to_payload(_match())
    row["cookie"] = "session-secret"
    body = {
        "auth_phase": "AUTHENTICATED",
        "password": "do-not-store",
        "matches": [row],
    }
    result = accept_remote_snapshot(body, "Bearer local-test-token", NOW)
    assert result["accepted"] is True
    stored = json.loads(snapshot_file.read_text(encoding="utf-8"))
    assert "password" not in stored
    assert "cookie" not in json.dumps(stored)
    assert stored["matches"][0]["bookmaker"] == "kolay90"
    assert stored["matches"][0]["feed_type"] == "prematch"
    assert oct(snapshot_file.stat().st_mode & 0o777) == "0o644"


def test_rejects_a_wrong_token(snapshot_file):
    body = {"auth_phase": "AUTHENTICATED", "matches": [match_to_payload(_match())]}
    with pytest.raises(IngestRejected) as caught:
        accept_remote_snapshot(body, "Bearer wrong", NOW)
    assert caught.value.status_code == 401
    assert not snapshot_file.exists()


def test_refuses_ingest_when_the_token_is_unset(snapshot_file, monkeypatch):
    monkeypatch.delenv("KOLAY90_INGEST_TOKEN", raising=False)
    with pytest.raises(IngestRejected) as caught:
        accept_remote_snapshot({"matches": []}, "", NOW)
    assert caught.value.status_code == 503


def test_does_not_replace_a_snapshot_with_stale_or_expired_data(snapshot_file):
    first = accept_remote_snapshot(
        {"auth_phase": "AUTHENTICATED", "matches": [match_to_payload(_match())]},
        "local-test-token",
        NOW,
    )
    assert first["accepted"] is True
    older = _match(NOW - timedelta(seconds=30))
    second = accept_remote_snapshot(
        {"auth_phase": "AUTHENTICATED", "matches": [match_to_payload(older)]},
        "local-test-token",
        NOW,
    )
    assert second["accepted"] is True
    assert second["unchanged"] is True
    assert second["count"] == 1
    expired = accept_remote_snapshot(
        {"auth_phase": "SESSION_EXPIRED", "matches": []},
        "local-test-token",
        NOW,
    )
    assert expired["accepted"] is False
    stored = json.loads(snapshot_file.read_text(encoding="utf-8"))
    assert stored["count"] == 1
    stale = _match(NOW - timedelta(seconds=901))
    kept = accept_remote_snapshot(
        {"auth_phase": "AUTHENTICATED", "matches": [match_to_payload(stale)]},
        "local-test-token",
        NOW,
    )
    assert kept["accepted"] is True
    assert kept["unchanged"] is True
    assert kept["count"] == 1


def test_rejects_other_bookmakers_and_live_rows(snapshot_file):
    live = match_to_payload(_match())
    live["feed_type"] = "live"
    with pytest.raises(IngestRejected) as caught:
        accept_remote_snapshot(
            {"auth_phase": "AUTHENTICATED", "matches": [live]},
            "local-test-token",
            NOW,
        )
    assert caught.value.status_code == 400
    other = match_to_payload(_match(bookmaker="betkanyon"))
    other["bookmaker"] = "betkanyon"
    with pytest.raises(IngestRejected):
        accept_remote_snapshot(
            {"auth_phase": "AUTHENTICATED", "matches": [other]},
            "local-test-token",
            NOW,
        )


def test_fresh_snapshot_replaces_only_kolay90_worker_rows(snapshot_file):
    accept_remote_snapshot(
        {"auth_phase": "AUTHENTICATED", "matches": [match_to_payload(_match())]},
        "local-test-token",
        NOW,
    )
    worker_row = _match()
    worker_row.home_team = "Worker Home"
    chosen = prefer_remote_kolay90([worker_row], NOW)
    assert [match.home_team for match in chosen] == ["Home"]
    assert load_fresh_matches(NOW + timedelta(seconds=901)) is None
    assert prefer_remote_kolay90([worker_row], NOW + timedelta(seconds=901)) == [worker_row]


def test_prematch_tick_reads_the_remote_snapshot_without_a_local_worker(
    snapshot_file, monkeypatch, tmp_path
):
    import collector

    accept_remote_snapshot(
        {"auth_phase": "AUTHENTICATED", "matches": [match_to_payload(_match())]},
        "local-test-token",
        NOW,
    )
    seen = {}

    def capture(matches, bankroll):
        seen["teams"] = [match.home_team for match in matches]
        seen["bankroll"] = bankroll
        return [], [], []

    monkeypatch.setattr(collector, "build_prematch_opportunities", capture)
    monkeypatch.setattr(collector, "find_prematch_back_lay", lambda matches, log=False: [])
    monkeypatch.setattr(
        collector,
        "_betfair_collector_snapshot",
        lambda now_dt, now: {"name": "Betfair", "status": "running"},
    )
    for name in (
        "_betkanyon_prematch_worker",
        "_orbit_prematch_worker",
        "_onwin_prematch_worker",
        "_kolay90_prematch_worker",
        "_prematch_last_matched",
        "_prematch_last_opportunities",
        "_prematch_last_back_lay",
        "_prematch_back_lay_sig",
        "_prematch_last_cache_n",
    ):
        monkeypatch.setattr(collector, name, getattr(collector, name))
    monkeypatch.setattr(collector, "_betkanyon_prematch_worker", None)
    monkeypatch.setattr(collector, "_orbit_prematch_worker", None)
    monkeypatch.setattr(collector, "_onwin_prematch_worker", None)
    monkeypatch.setattr(collector, "_kolay90_prematch_worker", None)
    cache = tmp_path / "prematch.json"
    monkeypatch.setattr(collector, "PREMATCH_CACHE_FILE", cache)
    collector._run_prematch_tick(100, NOW)
    assert seen["teams"] == ["Home"]
    assert seen["bankroll"] == 100

    status_file = tmp_path / "status.json"
    monkeypatch.setattr(collector, "STATUS_FILE", status_file)
    stopped = {"status": "stopped", "error": None}
    collector._write_status(stopped, stopped, stopped, None, None, None, 0, 0, NOW)
    status = json.loads(status_file.read_text(encoding="utf-8"))
    kolay = status["collectors"]["kolay90_prematch"]
    assert kolay["rawStatus"] == "running"
    assert kolay["collectorStatus"] == "RUNNING"
    assert status["collectors"]["betkanyon_prematch"]["rawStatus"] == "stopped"
    assert status["collectors"]["orbit"]["rawStatus"] == "stopped"
    assert status["collectors"]["betkanyon"]["rawStatus"] == "stopped"


def test_fresh_pc_snapshot_overrides_a_degraded_vps_worker(
    snapshot_file, monkeypatch, tmp_path
):
    import collector

    accept_remote_snapshot(
        {"auth_phase": "AUTHENTICATED", "matches": [match_to_payload(_match())]},
        "local-test-token",
        NOW,
    )

    class _Worker:
        def __init__(self):
            self._thread = object()

        def get_status(self):
            return {
                "status": "degraded",
                "error": "cdp_attach_failed",
                "last_update_at": None,
                "consecutive_failures": 6,
                "consecutive_successes": 0,
                "reconnect_count": 3,
            }

    monkeypatch.setattr(collector, "_kolay90_prematch_worker", _Worker())
    monkeypatch.setattr(collector, "_betkanyon_prematch_worker", None)
    monkeypatch.setattr(collector, "_orbit_prematch_worker", None)
    monkeypatch.setattr(collector, "_onwin_prematch_worker", None)
    monkeypatch.setattr(collector, "_kolay90_live_worker", None)
    status_file = tmp_path / "status.json"
    monkeypatch.setattr(collector, "STATUS_FILE", status_file)
    stopped = {"status": "stopped", "error": None}
    collector._write_status(stopped, stopped, stopped, None, None, None, 0, 0, NOW)
    status = json.loads(status_file.read_text(encoding="utf-8"))
    kolay = status["collectors"]["kolay90_prematch"]
    assert kolay["collectorStatus"] == "RUNNING"
    assert kolay["rawStatus"] == "running"
    live = status["collectors"]["kolay90"]
    assert live["collectorStatus"] == "RUNNING"
    assert live["recordsCollected"] == 0
    stored = json.loads(snapshot_file.read_text(encoding="utf-8"))
    assert stored["count"] == 1


def test_live_post_marks_the_degraded_live_card_running(snapshot_file, monkeypatch, tmp_path):
    import collector
    from parsers.kolay90_prematch.live_snapshot import (
        accept_remote_snapshot as accept_live,
        live_feed,
        match_to_payload as live_payload,
    )

    row = live_payload(_match())
    row["cookie"] = "session-secret"
    row["collected_at"] = "2020-01-01T00:00:00+00:00"
    accepted = accept_live(
        {"auth_phase": "AUTHENTICATED", "password": "do-not-store", "matches": [row]},
        "Bearer local-test-token",
        NOW,
    )
    assert accepted["accepted"] is True
    assert accepted["count"] == 1
    stored = json.loads(
        (tmp_path / "kolay90_live_remote_snapshot.json").read_text(encoding="utf-8")
    )
    assert "cookie" not in json.dumps(stored)
    assert "password" not in stored
    assert stored["matches"][0]["feed_type"] == "live"
    feed = live_feed(NOW)
    assert feed is not None
    assert feed["matches"][0].home_team == "Home"
    assert feed["matches"][0].feed_type == "live"

    empty = accept_live(
        {"auth_phase": "AUTHENTICATED", "matches": []},
        "local-test-token",
        NOW + timedelta(seconds=1),
    )
    assert empty["accepted"] is True
    assert empty["count"] == 0
    assert live_feed(NOW + timedelta(seconds=1))["matches"] == []
    assert live_feed(NOW + timedelta(seconds=40))["matches"] == []
    assert live_feed(NOW + timedelta(seconds=120)) is None
    from parsers.kolay90_prematch.live_snapshot import dashboard_receipt

    assert dashboard_receipt(NOW + timedelta(seconds=120)) is not None

    class _Worker:
        def __init__(self):
            self._thread = object()

        def get_status(self):
            return {
                "status": "degraded",
                "error": "cdp_attach_failed",
                "last_update_at": None,
                "consecutive_failures": 6,
                "consecutive_successes": 0,
                "reconnect_count": 3,
            }

        def get_matches(self):
            return []

    monkeypatch.setattr(collector, "_kolay90_live_worker", _Worker())
    monkeypatch.setattr(collector, "_kolay90_prematch_worker", None)
    monkeypatch.setattr(collector, "_betkanyon_prematch_worker", None)
    monkeypatch.setattr(collector, "_orbit_prematch_worker", None)
    monkeypatch.setattr(collector, "_onwin_prematch_worker", None)
    status_file = tmp_path / "status.json"
    monkeypatch.setattr(collector, "STATUS_FILE", status_file)
    stopped = {"status": "stopped", "error": None}
    collector._write_status(stopped, stopped, stopped, None, None, None, 0, 0, NOW + timedelta(seconds=1))
    status = json.loads(status_file.read_text(encoding="utf-8"))
    live = status["collectors"]["kolay90"]
    assert live["collectorStatus"] == "RUNNING"
    assert live["rawStatus"] == "running"
    assert live["recordsCollected"] == 0


def test_dashboard_uses_accepted_posts_when_the_engine_file_says_degraded(
    snapshot_file, monkeypatch, tmp_path
):
    import collector

    from parsers.kolay90_prematch.live_snapshot import (
        accept_remote_snapshot as accept_live,
        match_to_payload as live_payload,
    )

    current = datetime.now(timezone.utc)
    accept_remote_snapshot(
        {
            "auth_phase": "AUTHENTICATED",
            "matches": [match_to_payload(_match(collected_at=current))],
        },
        "local-test-token",
        current,
    )
    accept_live(
        {
            "auth_phase": "AUTHENTICATED",
            "matches": [live_payload(_match(collected_at=current))],
        },
        "local-test-token",
        current,
    )
    degraded = {
        "name": "Kolay90",
        "collectorStatus": "DEGRADED",
        "rawStatus": "degraded",
        "error": "cdp_attach_failed",
        "lastSuccessfulCollection": None,
        "lastCollectionAttempt": None,
        "ageSeconds": None,
        "eventsCollected": 0,
    }
    status_file = tmp_path / "cached_status.json"
    status_file.write_text(
        json.dumps(
            {
                "generatedAt": current.isoformat(),
                "matchedEvents": 0,
                "opportunityCount": 0,
                "collectors": {
                    "kolay90": dict(degraded),
                    "kolay90_prematch": dict(degraded, name="Kolay90 Prematch"),
                    "orbit": dict(degraded, name="Orbit", collectorStatus="RUNNING"),
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(collector, "STATUS_FILE", status_file)
    status = collector.get_collector_status()
    assert status["collectors"]["kolay90"]["collectorStatus"] == "RUNNING"
    assert status["collectors"]["kolay90_prematch"]["collectorStatus"] == "RUNNING"
    assert status["collectors"]["orbit"]["collectorStatus"] == "RUNNING"


def test_prematch_post_carries_live_rows_and_a_repeat_keeps_both_running(
    snapshot_file, monkeypatch, tmp_path
):
    import collector
    from parsers.kolay90_prematch.live_snapshot import match_to_payload as live_payload

    current = datetime.now(timezone.utc)
    prematch = match_to_payload(_match(collected_at=current))
    live = live_payload(_match(collected_at=current))
    first = accept_remote_snapshot(
        {"auth_phase": "AUTHENTICATED", "matches": [prematch], "live_matches": [live]},
        "local-test-token",
        current,
    )
    assert first["accepted"] is True
    assert first["count"] == 1
    assert first["live_count"] == 1
    repeat = accept_remote_snapshot(
        {
            "auth_phase": "AUTHENTICATED",
            "matches": [prematch],
            "live_matches": [],
        },
        "local-test-token",
        current,
    )
    assert repeat["accepted"] is True
    assert repeat["live_count"] == 0
    status_file = tmp_path / "cached_status.json"
    status_file.write_text(
        json.dumps(
            {
                "collectors": {
                    "kolay90": {"name": "Kolay90", "collectorStatus": "DEGRADED"},
                    "kolay90_prematch": {
                        "name": "Kolay90 Prematch",
                        "collectorStatus": "DEGRADED",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(collector, "STATUS_FILE", status_file)
    status = collector.get_collector_status()
    assert status["collectors"]["kolay90"]["collectorStatus"] == "RUNNING"
    assert status["collectors"]["kolay90_prematch"]["collectorStatus"] == "RUNNING"
    assert status["collectors"]["kolay90"]["recordsCollected"] == 0
    assert status["collectors"]["kolay90_prematch"]["recordsCollected"] == 1


def test_live_ingest_rejects_a_prematch_row(snapshot_file):
    from parsers.kolay90_prematch.live_snapshot import (
        IngestRejected as LiveRejected,
        accept_remote_snapshot as accept_live,
    )

    row = match_to_payload(_match())
    with pytest.raises(LiveRejected) as caught:
        accept_live(
            {"auth_phase": "AUTHENTICATED", "matches": [row]},
            "local-test-token",
            NOW,
        )
    assert caught.value.status_code == 400


def test_chrome_debug_address_stays_on_localhost():
    argv = chrome_argv(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    assert "--remote-debugging-address=127.0.0.1" in argv
    assert "https://kolay91.com/" in argv
    assert "--headless" not in argv
    assert not any("0.0.0.0" in part for part in argv)


def test_transmit_retries_and_does_not_treat_a_failure_as_success(monkeypatch):
    from parsers.kolay90_prematch import local_collector

    calls = []

    class Response:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    def post(url, json, headers, timeout):
        calls.append((url, json, headers, timeout))
        if len(calls) < 2:
            raise local_collector.requests.ConnectionError("down")
        return Response(200, {"accepted": True, "count": 1, "collected_at": "stamp"})

    monkeypatch.setenv("KOLAY90_INGEST_URL", "https://vps.example/kolay90/prematch")
    monkeypatch.setenv("KOLAY90_INGEST_TOKEN", "local-test-token")
    monkeypatch.setattr(local_collector.requests, "post", post)
    monkeypatch.setattr(local_collector.time, "sleep", lambda _seconds: None)
    assert local_collector.transmit([_match()]) is True
    assert len(calls) == 2
    body = calls[0][1]
    assert body["auth_phase"] == "AUTHENTICATED"
    assert "cookie" not in json.dumps(body)
    assert calls[0][2]["Authorization"] == "Bearer local-test-token"

    def reject(url, json, headers, timeout):
        return Response(503, {})

    monkeypatch.setattr(local_collector.requests, "post", reject)
    assert local_collector.transmit([_match()]) is False


def test_ip_ingest_url_posts_to_the_named_certificate(monkeypatch):
    from parsers.kolay90_prematch import local_collector

    seen = []

    class Response:
        status_code = 200

        def json(self):
            return {"accepted": True, "count": 1, "collected_at": "stamp"}

    def post(url, json, headers, timeout):
        seen.append(url)
        return Response()

    monkeypatch.setenv(
        "KOLAY90_INGEST_URL",
        "https://135.125.151.59/kolay90/prematch",
    )
    monkeypatch.setenv("KOLAY90_INGEST_TOKEN", "local-test-token")
    monkeypatch.setattr(local_collector.requests, "post", post)
    monkeypatch.setattr(local_collector.time, "sleep", lambda _seconds: None)
    assert local_collector.transmit([_match()]) is True
    assert seen == ["https://api.lintonbeautynrb.org/kolay90/prematch"]
    assert local_collector.live_ingest_url() == (
        "https://api.lintonbeautynrb.org/kolay90/live"
    )

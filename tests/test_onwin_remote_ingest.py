"""OnWin live odds from the local Chrome enter the engine without ZenRows."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from models.match import MatchOdds
from parsers.onwin.local_collector import (
    feed_kind,
    resolve_lane,
    snapshot_lane,
    sports_bodies,
    unwrap_sports,
)
from parsers.onwin.parser import FOOTBALL_SPORT_ID
from parsers.onwin.prematch_snapshot import (
    accept_remote_snapshot as accept_prematch,
    load_fresh_matches as load_prematch,
    match_to_payload as prematch_payload,
    prefer_remote_onwin,
)
from parsers.onwin.remote_snapshot import (
    accept_remote_snapshot,
    live_feed,
    match_to_payload,
    snapshot_path,
)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)


def _match():
    return MatchOdds(
        bookmaker="OnWin",
        competition="League",
        sport="football",
        market="1X2",
        home_team="Home",
        away_team="Away",
        home_odds=2.1,
        draw_odds=3.2,
        away_odds=3.4,
        start_time=NOW,
        collected_at=NOW,
        feed_type="live",
    )


@pytest.fixture
def snapshot_file(tmp_path, monkeypatch):
    path = tmp_path / "onwin_remote_snapshot.json"
    monkeypatch.setenv("ONWIN_REMOTE_SNAPSHOT", str(path))
    monkeypatch.setenv("ONWIN_INGEST_TOKEN", "local-test-token")
    monkeypatch.setenv("MAX_ODDS_AGE_SECONDS", "30")
    return path


def test_feed_kind_matches_the_live_sportsbook_paths():
    snapshot = (
        "https://api-onwin-tr--prd--sb.4297.lol/frontserver-erisgaming__api/rpc/"
        "sumstats.frontserver.command.get_main_line.erisgaming"
    )
    update = (
        "https://api-onwin-tr--prd--sb.4297.lol/frontserver-erisgaming__api/rpc/"
        "sumstats.frontserver.command.find_event_snapshots.erisgaming"
    )
    assert feed_kind(snapshot) == "snapshot"
    assert feed_kind(update) == "update"
    assert feed_kind(snapshot.replace("get_main_line.erisgaming", "get_main_line_schema")) is None
    compact = snapshot.replace("get_main_line.erisgaming", "get_main_line_compact.erisgaming")
    gap = snapshot.replace("get_main_line.erisgaming", "get_main_line_gap.erisgaming")
    assert feed_kind(compact) == "snapshot"
    assert feed_kind(gap) == "update"
    wrapped = unwrap_sports({"result": {"sports": {"football": {}}}})
    assert wrapped["sports"]["football"] == {}
    first = {"sports": {"one": {}}}
    second = {"sports": {"two": {}}}
    assert sports_bodies([first, {"result": second}]) == [first, second]
    assert resolve_lane("", "update", None) == "live"


def test_ingest_stores_live_rows_and_rejects_a_bad_token(snapshot_file):
    result = accept_remote_snapshot(
        {"matches": [match_to_payload(_match())]},
        "Bearer local-test-token",
        NOW,
    )
    assert result["accepted"] is True
    assert result["count"] == 1
    stored = json.loads(snapshot_path().read_text(encoding="utf-8"))
    assert stored["matches"][0]["bookmaker"] == "OnWin"
    assert stored["matches"][0]["feed_type"] == "live"
    assert "cookie" not in json.dumps(stored)
    stale = accept_remote_snapshot(
        {"matches": [match_to_payload(_match())]},
        "Bearer local-test-token",
        NOW,
    )
    assert stale == {"accepted": False, "reason": "not_newer"}
    with pytest.raises(Exception) as rejected:
        accept_remote_snapshot(
            {"matches": [match_to_payload(_match())]},
            "Bearer wrong",
            NOW,
        )
    assert rejected.value.status_code == 401


def test_pc_clock_skew_is_stored_at_vps_receipt_time(snapshot_file):
    row = match_to_payload(_match())
    row["feed_type"] = "prematch"
    with pytest.raises(Exception) as rejected:
        accept_remote_snapshot({"matches": [row]}, "Bearer local-test-token", NOW)
    assert rejected.value.status_code == 400
    skewed = match_to_payload(_match())
    skewed["collected_at"] = (NOW - timedelta(minutes=5)).isoformat()
    result = accept_remote_snapshot(
        {"matches": [skewed]},
        "Bearer local-test-token",
        NOW,
    )
    assert result["accepted"] is True
    assert result["collected_at"] == NOW.isoformat()
    assert live_feed(NOW)["matches"][0].home_team == "Home"
    assert live_feed(NOW + timedelta(seconds=31)) is None


def test_live_feed_is_fresh_only_inside_the_engine_window(snapshot_file):
    accept_remote_snapshot(
        {"matches": [match_to_payload(_match())]},
        "Bearer local-test-token",
        NOW,
    )
    feed = live_feed(NOW)
    assert feed["event_count"] == 1
    assert feed["age"] == 0
    assert feed["matches"][0].bookmaker == "OnWin"
    assert feed["matches"][0].feed_type == "live"
    assert live_feed(NOW + timedelta(seconds=31)) is None


def test_live_over_under_line_reaches_the_engine(snapshot_file):
    from models.markets import TARGET_OU_LINE, arb_group_key

    totals = MatchOdds(
        bookmaker="OnWin",
        competition="League",
        sport="football",
        market="over_under",
        home_team="Home",
        away_team="Away",
        home_odds=1.85,
        draw_odds=0.0,
        away_odds=1.95,
        start_time=NOW,
        collected_at=NOW,
        feed_type="live",
        line=TARGET_OU_LINE,
    )
    stored = accept_remote_snapshot(
        {"matches": [match_to_payload(totals)]},
        "Bearer local-test-token",
        NOW,
    )
    assert stored["accepted"] is True
    row = json.loads(snapshot_path().read_text(encoding="utf-8"))["matches"][0]
    assert row["line"] == TARGET_OU_LINE
    loaded = live_feed(NOW)["matches"][0]
    other = MatchOdds(
        bookmaker="Orbit",
        competition="League",
        sport="football",
        market="Over/Under 2.5",
        home_team="Home",
        away_team="Away",
        home_odds=1.9,
        draw_odds=0.0,
        away_odds=1.9,
        start_time=NOW,
        collected_at=NOW,
        feed_type="live",
        line=TARGET_OU_LINE,
    )
    assert arb_group_key(loaded) == arb_group_key(other)
    # A snapshot written before the line was stored still groups at 2.5.
    bare = match_to_payload(totals)
    del bare["line"]
    later = NOW + timedelta(seconds=1)
    replaced = accept_remote_snapshot(
        {"matches": [bare]},
        "Bearer local-test-token",
        later,
    )
    assert replaced["accepted"] is True
    recovered = live_feed(later)["matches"][0]
    assert recovered.line == TARGET_OU_LINE
    assert arb_group_key(recovered) == arb_group_key(other)


def _tree(status: str) -> dict:
    return {
        "sports": {
            FOOTBALL_SPORT_ID: {
                "categories": {
                    "c": {
                        "tournaments": {
                            "t": {"events": {"e": {"diff": {"status": status}}}}
                        }
                    }
                }
            }
        }
    }


def test_snapshot_lane_separates_live_and_prematch():
    assert snapshot_lane(_tree("in_progress")) == "live"
    assert snapshot_lane(_tree("not_started")) == "prematch"
    mixed = _tree("in_progress")
    mixed["sports"][FOOTBALL_SPORT_ID]["categories"]["c"]["tournaments"]["t2"] = {
        "events": {"e2": {"diff": {"status": "not_started"}}}
    }
    assert snapshot_lane(mixed) is None
    assert resolve_lane("", "update", _tree("not_started")) == "prematch"
    assert resolve_lane("", "update", _tree("in_progress")) == "live"
    assert resolve_lane("", "update", mixed) == "both"
    assert resolve_lane("prematch", "update", _tree("in_progress")) == "prematch"
    priceless = _tree("not_started")
    del priceless["sports"][FOOTBALL_SPORT_ID]["categories"]["c"]["tournaments"]["t"]["events"]["e"]["diff"]
    assert resolve_lane("", "update", priceless) == "both"
    assert resolve_lane("", "update", None) == "live"


def test_prematch_ingest_uses_the_same_token_and_stays_out_of_live(snapshot_file, tmp_path, monkeypatch):
    monkeypatch.setenv(
        "ONWIN_PREMATCH_REMOTE_SNAPSHOT",
        str(tmp_path / "onwin_prematch.json"),
    )
    row = prematch_payload(_match())
    row["feed_type"] = "prematch"
    row["collected_at"] = (NOW - timedelta(minutes=5)).isoformat()
    result = accept_prematch({"matches": [row]}, "Bearer local-test-token", NOW)
    assert result["accepted"] is True
    assert result["collected_at"] == NOW.isoformat()
    stored = load_prematch(NOW)
    assert stored[0].feed_type == "prematch"
    assert stored[0].home_team == "Home"
    assert prefer_remote_onwin([_match()], NOW)[0].feed_type == "prematch"
    assert load_prematch(NOW + timedelta(seconds=901)) is None
    with pytest.raises(Exception) as rejected:
        accept_prematch({"matches": [match_to_payload(_match())]}, "Bearer local-test-token", NOW)
    assert rejected.value.status_code == 400


def test_dashboard_reads_the_vps_collector_instead_of_a_dead_worker(tmp_path, monkeypatch):
    import collector

    now = datetime(2026, 11, 28, 14, 51, 40, tzinfo=timezone.utc)
    report = {
        "attached": True,
        "phase": "watching",
        "live_odds": 285,
        "live_events": 160,
        "prematch_odds": 3197,
        "prematch_events": 1604,
        "last_live_success": "2026-11-28T14:51:31.339703+00:00",
        "last_prematch_success": "2026-11-28T14:35:44.625630+00:00",
    }
    path = tmp_path / "status.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(collector, "_onwin_vps_status_path", lambda: path)
    monkeypatch.setattr(collector, "STATUS_FILE", tmp_path / "dashboard.json")
    monkeypatch.setattr(collector, "_onwin_handle", None)
    monkeypatch.setattr(collector, "_betkanyon_worker", None)
    monkeypatch.setattr(collector, "_orbit_worker", None)
    monkeypatch.setattr(collector, "_kolay90_live_worker", None)
    monkeypatch.setattr(collector, "_betkanyon_prematch_worker", None)
    monkeypatch.setattr(collector, "_orbit_prematch_worker", None)
    monkeypatch.setattr(collector, "_kolay90_prematch_worker", None)
    monkeypatch.setattr(collector, "_onwin_prematch_worker", None)
    stopped = {"status": "stopped", "error": None, "last_update_at": None}
    error = {"status": "error", "error": "Worker is not running.", "last_update_at": None}
    collector._write_status(error, stopped, stopped, None, None, None, 0, 0, now)
    status = json.loads((tmp_path / "dashboard.json").read_text(encoding="utf-8"))
    assert status["collectors"]["onwin"]["collectorStatus"] == "RUNNING"
    assert status["collectors"]["onwin"]["workerAlive"] is True
    assert status["collectors"]["onwin_prematch"]["collectorStatus"] == "DEGRADED"
    assert status["collectors"]["onwin_prematch"]["rawStatus"] == "running"
    fresh_prematch = dict(report)
    fresh_prematch["last_prematch_success"] = "2026-11-28T14:50:00+00:00"
    path.write_text(json.dumps(fresh_prematch), encoding="utf-8")
    collector._write_status(error, stopped, stopped, None, None, None, 0, 0, now)
    status = json.loads((tmp_path / "dashboard.json").read_text(encoding="utf-8"))
    assert status["collectors"]["onwin_prematch"]["collectorStatus"] == "RUNNING"

    stale = dict(report)
    stale["last_live_success"] = "2026-11-28T12:00:00+00:00"
    path.write_text(json.dumps(stale), encoding="utf-8")
    collector._write_status(error, stopped, stopped, None, None, None, 0, 0, now)
    status = json.loads((tmp_path / "dashboard.json").read_text(encoding="utf-8"))
    assert status["collectors"]["onwin"]["collectorStatus"] == "DEGRADED"
    assert status["collectors"]["onwin_prematch"]["collectorStatus"] == "DEGRADED"
    assert status["collectors"]["onwin_prematch"]["workerAlive"] is True


def test_a_bad_line_does_not_reject_the_batch(snapshot_file):
    good = match_to_payload(_match())
    totals = match_to_payload(_match())
    totals["market"] = "over_under"
    totals["line"] = "2,5"
    totals["home_odds"] = 1.85
    totals["away_odds"] = 1.95
    broken = match_to_payload(_match())
    broken["home_odds"] = "not-a-price"
    result = accept_remote_snapshot(
        {"matches": [broken, totals, good]},
        "Bearer local-test-token",
        NOW,
    )
    assert result["accepted"] is True
    assert result["count"] == 2
    stored = json.loads(snapshot_path().read_text(encoding="utf-8"))["matches"]
    assert stored[0]["line"] == 2.5
    assert stored[1]["market"] == "1X2"


def test_gzip_catalogue_over_one_megabyte_decodes():
    import gzip

    from parsers.onwin.ingest_body import decode_ingest_body

    row = match_to_payload(_match())
    body = {"matches": [dict(row, home_team=f"Home {index}", competition="L" * 200) for index in range(2500)]}
    raw = json.dumps(body).encode("utf-8")
    assert len(raw) > 1_000_000
    packed = gzip.compress(raw)
    assert len(packed) < 100_000
    decoded = decode_ingest_body(packed, "gzip")
    assert len(decoded["matches"]) == 2500
    assert decoded["matches"][0]["home_team"] == "Home 0"


def test_live_endpoint_stores_a_gzip_body(snapshot_file):
    import gzip

    from fastapi.testclient import TestClient

    from api import app

    raw = json.dumps({"matches": [match_to_payload(_match())]}).encode("utf-8")
    response = TestClient(app).post(
        "/onwin/live",
        content=gzip.compress(raw),
        headers={
            "Authorization": "Bearer local-test-token",
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
        },
    )
    assert response.status_code == 200
    assert response.json()["accepted"] is True
    assert response.json()["count"] == 1


def test_plain_post_is_used_when_the_server_cannot_read_gzip(monkeypatch):
    import sys

    calls = []

    class Response:
        def __init__(self, status, text):
            self.status_code = status
            self.text = text

        def json(self):
            return json.loads(self.text)

    class FakeRequests:
        def post(self, url, data=None, headers=None, timeout=None, json=None):
            del url, timeout, json
            calls.append(headers.get("Content-Encoding"))
            if headers.get("Content-Encoding") == "gzip":
                return Response(400, '{"detail":"There was an error parsing the body"}')
            return Response(200, '{"accepted": true, "count": 1, "collected_at": "now"}')

    monkeypatch.setitem(sys.modules, "requests", FakeRequests())
    from parsers.onwin.local_collector import _post_ingest

    response = _post_ingest("https://example.test/onwin/live", {"matches": []}, {})
    assert response.status_code == 200
    assert calls == ["gzip", None]

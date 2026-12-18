"""The Onwin feed diagnostic reads the collector, not the dashboard."""

import json
from datetime import datetime, timedelta, timezone

from parsers.onwin.state import OnwinState
from tests.test_onwin_state import make_event, make_payload
from tools.onwin_feed_diagnostic import describe_source_time, main, record_observation


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("ONWIN_FEED_OBSERVATION", str(tmp_path / "obs.json"))
    monkeypatch.setenv("ONWIN_REMOTE_SNAPSHOT", str(tmp_path / "live.json"))
    monkeypatch.setenv("ONWIN_PREMATCH_REMOTE_SNAPSHOT", str(tmp_path / "pre.json"))
    monkeypatch.setenv("ONWIN_COLLECTOR_STATUS", str(tmp_path / "status.json"))


def _snapshot(path, collected, matches):
    stamp = collected.astimezone(timezone.utc).isoformat()
    path.write_text(
        json.dumps(
            {
                "collected_at": stamp,
                "received_at": stamp,
                "count": len(matches),
                "matches": matches,
            }
        ),
        encoding="utf-8",
    )


def _row(feed, collected, **overrides):
    stamp = collected.astimezone(timezone.utc).isoformat()
    row = {
        "bookmaker": "OnWin",
        "competition": "Premier League",
        "sport": "football",
        "market": "1X2",
        "home_team": "Alpha",
        "away_team": "Beta",
        "home_odds": 2.10,
        "draw_odds": 3.20,
        "away_odds": 3.40,
        "start_time": stamp,
        "collected_at": stamp,
        "feed_type": feed,
    }
    row.update(overrides)
    return row


def _books():
    kickoff = int((datetime.now(timezone.utc) + timedelta(days=1)).timestamp() * 1000)
    live = OnwinState()
    live.load_initial(make_payload({"e1": make_event(odds=(1.80, 3.40, 4.50, 1000), start_time_ms=kickoff)}))
    prematch = OnwinState()
    prematch.accept_prematch(
        make_payload(
            {
                "e2": make_event(
                    status="not_started",
                    odds=(2.10, 3.20, 3.40, 2000),
                    home="Alpha",
                    away="Beta",
                    start_time_ms=kickoff,
                )
            }
        ),
        "snapshot",
    )
    return live, prematch


def test_a_fresh_stream_sample_prints_source_and_collector_times(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path)
    live, prematch = _books()
    record_observation(
        live,
        prematch,
        kind="update",
        lane="prematch",
        path="/get_main_line_gap.erisgaming",
        now=datetime.now(timezone.utc),
    )
    assert main(["--prematch", "10", "--live", "5", "--seed", "1"]) == 0
    output = capsys.readouterr().out
    assert "Alpha vs Beta" in output
    assert "Home: 2.10" in output
    assert "Draw: 3.20" in output
    assert "Away: 3.40" in output
    assert "Collection mode: STREAM" in output
    assert "Cached data used: NO" in output
    assert "Fresh source data confirmed: YES" in output
    assert "raw 2000 (Onwin field, not a clock time)" in output
    assert "Collector received:" in output
    assert "cached_opportunities" not in output


def test_an_old_observation_is_refused(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path)
    live, prematch = _books()
    record_observation(
        live,
        prematch,
        kind="snapshot",
        lane="prematch",
        path="/get_main_line.erisgaming",
        now=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    assert main(["--max-age", "30", "--prematch", "10", "--live", "5"]) == 2
    output = capsys.readouterr().out
    assert "Fresh source data confirmed: NO" in output
    assert "Alpha vs Beta" not in output
    assert "2.10" not in output


def test_a_missing_observation_is_refused(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("ONWIN_FEED_OBSERVATION", str(tmp_path / "missing.json"))
    assert main([]) == 2
    output = capsys.readouterr().out
    assert "does not read the dashboard cache" in output
    assert "Fresh source data confirmed: NO" in output


def test_a_current_snapshot_is_printed_when_the_stream_file_is_missing(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    _snapshot(
        tmp_path / "pre.json",
        now,
        [
            _row("prematch", now, home_team="Alpha", away_team="Beta"),
            _row(
                "prematch",
                now,
                market="over_under",
                line=2.5,
                home_odds=1.85,
                draw_odds=0.0,
                away_odds=1.95,
            ),
        ],
    )
    _snapshot(
        tmp_path / "live.json",
        now,
        [_row("live", now, home_team="City", away_team="United", home_odds=1.70, draw_odds=3.60, away_odds=4.80)],
    )
    (tmp_path / "status.json").write_text(
        json.dumps(
            {
                "phase": "watching",
                "attached": True,
                "responses_received": 12,
                "get_main_line_seen": 2,
                "updates_seen": 9,
                "live_events": 1,
                "prematch_events": 1,
                "last_live_success": now.isoformat(),
                "last_prematch_success": now.isoformat(),
                "last_error": None,
            }
        ),
        encoding="utf-8",
    )
    assert main(["--prematch", "10", "--live", "5", "--seed", "1"]) == 0
    output = capsys.readouterr().out
    assert "Alpha vs Beta" in output
    assert "City vs United" in output
    assert "Home: 2.10" in output
    assert "Over/Under 2.5: Over 1.85, Under 1.95" in output
    assert "Draw: 0.00" not in output
    assert "Collection mode: COLLECTOR SNAPSHOT" in output
    assert "Cached data used: NO" in output
    assert "Fresh source data confirmed: NO" in output
    assert "Collector receipt confirmed: YES" in output
    assert "Source update time: UNAVAILABLE" in output
    assert "Event ID: UNAVAILABLE" in output
    assert "running process started before a finished catalogue is replaced" in output
    assert "Match clock: UNAVAILABLE" in output
    assert "Collector phase: watching" in output
    assert "cached_opportunities" not in output


def test_a_fresh_stream_is_preferred_over_a_different_snapshot_price(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path)
    live, prematch = _books()
    record_observation(
        live,
        prematch,
        kind="update",
        lane="prematch",
        path="/get_main_line_gap.erisgaming",
        now=datetime.now(timezone.utc),
    )
    now = datetime.now(timezone.utc)
    _snapshot(
        tmp_path / "pre.json",
        now,
        [_row("prematch", now, home_odds=9.99, draw_odds=9.99, away_odds=9.99)],
    )
    assert main(["--prematch", "10", "--live", "5", "--seed", "1"]) == 0
    output = capsys.readouterr().out
    assert "Home: 2.10" in output
    assert "9.99" not in output
    assert "Collection mode: STREAM" in output


def test_a_stale_snapshot_is_not_printed(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path)
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    _snapshot(tmp_path / "pre.json", old, [_row("prematch", old, home_odds=8.00)])
    _snapshot(tmp_path / "live.json", old, [_row("live", old, home_team="City", away_team="United", home_odds=8.00)])
    assert main(["--prematch", "10", "--live", "5"]) == 2
    output = capsys.readouterr().out
    assert "Fresh source data confirmed: NO" in output
    assert "outside the" in output
    assert "8.00" not in output
    assert "Alpha vs Beta" not in output


def test_a_match_that_has_already_kicked_off_is_not_sampled(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=6)
    future = now + timedelta(days=1)
    _snapshot(
        tmp_path / "pre.json",
        now,
        [
            _row("prematch", now, home_team="OldHome", away_team="OldAway", home_odds=8.0, start_time=old.isoformat()),
            _row(
                "prematch",
                now,
                home_team="Gamma",
                away_team="Delta",
                home_odds=1.70,
                draw_odds=3.60,
                away_odds=4.80,
                start_time=future.isoformat(),
            ),
        ],
    )
    _snapshot(
        tmp_path / "live.json",
        now,
        [_row("live", now, home_team="Gone", away_team="Home", home_odds=9.0, start_time=old.isoformat())],
    )
    assert main(["--prematch", "10", "--live", "5", "--seed", "1"]) == 0
    output = capsys.readouterr().out
    assert "Gamma vs Delta" in output
    assert "Home: 1.70" in output
    assert "Home: 8.00" not in output
    assert "Home: 9.00" not in output
    assert "already kicked off" in output
    assert "Prematch events whose kickoff has passed: 1" in output
    assert "Live events whose kickoff has passed: 1" in output
    assert "price the site has moved does not" in output


def test_a_collector_that_replaces_a_finished_catalogue_is_not_told_to_restart(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    future = now + timedelta(days=1)
    _snapshot(
        tmp_path / "pre.json",
        now,
        [_row("prematch", now, start_time=future.isoformat())],
    )
    _snapshot(
        tmp_path / "live.json",
        now,
        [_row("live", now, home_team="City", away_team="United", start_time=now.isoformat())],
    )
    (tmp_path / "status.json").write_text(
        json.dumps({"phase": "watching", "attached": True, "feed_logic": "replace-finished-catalogue"}),
        encoding="utf-8",
    )
    assert main(["--prematch", "1", "--live", "1", "--seed", "1"]) == 0
    output = capsys.readouterr().out
    assert "finished catalogue is replaced" not in output
    assert "price the site has moved does not" not in output


def test_a_snapshot_source_stamp_is_not_replaced_by_the_receipt(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    future = (now + timedelta(days=1)).isoformat()
    captured = (now - timedelta(minutes=40)).isoformat()
    row = _row("prematch", now, start_time=future)
    row["event_id"] = "evt-1"
    row["event_status"] = "not_started"
    row["source_home_updated_at"] = 1000
    row["source_draw_updated_at"] = 1000
    row["source_away_updated_at"] = 1000
    row["catalogue_generation"] = 4
    _snapshot(tmp_path / "pre.json", now, [row])
    payload = json.loads((tmp_path / "pre.json").read_text(encoding="utf-8"))
    payload["catalogue_generation"] = 4
    payload["catalogue_captured_at"] = captured
    payload["published_at"] = now.isoformat()
    (tmp_path / "pre.json").write_text(json.dumps(payload), encoding="utf-8")
    _snapshot(
        tmp_path / "live.json",
        now,
        [_row("live", now, home_team="City", away_team="United", start_time=now.isoformat())],
    )
    (tmp_path / "status.json").write_text(
        json.dumps({"phase": "watching", "attached": True, "feed_logic": "catalogue-generation", "code_revision": "catalogue-generation"}),
        encoding="utf-8",
    )
    assert main(["--prematch", "1", "--live", "1", "--seed", "1"]) == 0
    output = capsys.readouterr().out
    assert "Event ID: evt-1" in output
    assert "Status: not_started" in output
    assert "Catalogue generation: 4" in output
    assert "raw 1000 (Onwin field, not a clock time)" in output
    assert "source stamp is not a clock; age unknown" in output
    assert "Finished:" not in output


def test_source_time_is_not_invented():
    assert describe_source_time(None) == "UNAVAILABLE"
    assert "not a clock time" in describe_source_time(117229)
    text = describe_source_time(1_785_848_872_339)
    assert text.startswith("raw 1785848872339")
    assert "assumed unix ms" in text

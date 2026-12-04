"""The Onwin feed diagnostic reads the collector stream, not the dashboard."""

from datetime import datetime, timedelta, timezone

from parsers.onwin.state import OnwinState
from tests.test_onwin_state import make_event, make_payload
from tools.onwin_feed_diagnostic import describe_source_time, main, record_observation


def _books():
    live = OnwinState()
    live.load_initial(make_payload({"e1": make_event(odds=(1.80, 3.40, 4.50, 1000))}))
    prematch = OnwinState()
    prematch.accept_prematch(
        make_payload(
            {
                "e2": make_event(
                    status="not_started",
                    odds=(2.10, 3.20, 3.40, 2000),
                    home="Alpha",
                    away="Beta",
                )
            }
        ),
        "snapshot",
    )
    return live, prematch


def test_a_fresh_stream_sample_prints_source_and_collector_times(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ONWIN_FEED_OBSERVATION", str(tmp_path / "obs.json"))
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
    monkeypatch.setenv("ONWIN_FEED_OBSERVATION", str(tmp_path / "obs.json"))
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
    monkeypatch.setenv("ONWIN_FEED_OBSERVATION", str(tmp_path / "missing.json"))
    assert main([]) == 2
    output = capsys.readouterr().out
    assert "does not read the dashboard cache" in output
    assert "Fresh source data confirmed: NO" in output


def test_source_time_is_not_invented():
    assert describe_source_time(None) == "UNAVAILABLE"
    assert "not a clock time" in describe_source_time(117229)
    text = describe_source_time(1_785_848_872_339)
    assert text.startswith("raw 1785848872339")
    assert "assumed unix ms" in text

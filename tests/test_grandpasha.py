"""GrandPasha decrypt, parser, catalogue, and independent poll loops."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from engine.match_finder import MatchFinder
from models.match import MatchOdds
from parsers.grandpasha.catalogue import championship_ids, load_navigation, parse_sports
from parsers.grandpasha.cycle import (
    DecodeError,
    FetchResult,
    decode_body,
    run_live_cycle,
    run_prematch_cycle,
)
from parsers.grandpasha.decryptor import DecryptError, GrandpashaDecryptor
from parsers.grandpasha.parser import is_in_play, parse_events
from parsers.grandpasha.schedule import Lane
from parsers.grandpasha.urls import championship_param, live_events_url, with_championship
from parsers.grandpasha.worker import GrandpashaPrematchWorker, _Book

FIXTURES = Path("parsers/grandpasha/fixtures")


class MapTransport:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def get_many(self, urls):
        self.calls.extend(urls)
        rows = []
        for url in urls:
            matches = [key for key in self.mapping if key in url]
            hit = self.mapping[max(matches, key=len)] if matches else None
            if isinstance(hit, FetchResult):
                rows.append(FetchResult(url=url, status=hit.status, body=hit.body, error=hit.error))
            elif hit is None:
                rows.append(FetchResult(url=url, status=404, body="", error="not in this test"))
            else:
                rows.append(FetchResult(url=url, status=200, body=hit))
        return rows


@pytest.fixture(scope="module")
def decryptor():
    return GrandpashaDecryptor()


@pytest.fixture(scope="module")
def sports_body():
    return (FIXTURES / "live_sports.json").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def events_body():
    return (FIXTURES / "live_events.json").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def earlier_body():
    return (FIXTURES / "live_events_earlier.json").read_text(encoding="utf-8")


def test_saved_sports_and_event_payloads_decrypt(decryptor, sports_body, events_body, earlier_body):
    sports = json.loads(decryptor.decrypt(json.loads(sports_body)["payload"]))
    events = json.loads(decryptor.decrypt(json.loads(events_body)["payload"]))
    earlier = json.loads(decryptor.decrypt(json.loads(earlier_body)["payload"]))
    assert isinstance(sports, list) and len(sports) == 20
    assert sports[0]["CNT"] == []
    assert isinstance(events, list) and len(events) == 28
    assert isinstance(earlier, list) and len(earlier) == 22


def test_malformed_payload_is_rejected(decryptor):
    with pytest.raises(DecryptError):
        decryptor.decrypt("not-base64")
    with pytest.raises(DecodeError):
        decode_body("<html>Just a moment</html>", decryptor)
    with pytest.raises(DecodeError):
        decode_body(json.dumps({"payload": "%%%%"}), decryptor)


def test_live_parser_copies_decrypted_prices(decryptor, events_body):
    events = json.loads(decryptor.decrypt(json.loads(events_body)["payload"]))
    parsed = parse_events(events, "live", now=datetime(2026, 12, 17, tzinfo=timezone.utc))
    source = next(event for event in events if event["HT"] == "Panathinaikos")
    result = next(market for market in source["StakeTypes"] if market["Id"] == 1)
    prices = {stake["SC"]: stake["F"] for stake in result["Stakes"]}
    match = next(
        row
        for row in parsed["matches"]
        if row.event_id == str(source["Id"]) and row.market == "1X2"
    )
    assert match.bookmaker == "GrandPasha"
    assert match.home_team == "Panathinaikos"
    assert match.away_team == "Brighton"
    assert match.home_odds == prices[1]
    assert match.draw_odds == prices[2]
    assert match.away_odds == prices[3]
    assert match.sport == "football"
    assert match.feed_type == "live"
    assert match.in_play is True
    assert match.competition == source["CN"]
    assert match.tournament_id == str(source["CId"])
    total = next(market for market in source["StakeTypes"] if market["Id"] == 3)
    over = next(stake["F"] for stake in total["Stakes"] if stake.get("A") == 2.5 and stake["N"].startswith("Üst"))
    under = next(stake["F"] for stake in total["Stakes"] if stake.get("A") == 2.5 and stake["N"].startswith("Alt"))
    totals = next(
        row
        for row in parsed["matches"]
        if row.event_id == str(source["Id"]) and row.market == "over_under"
    )
    assert totals.home_odds == over
    assert totals.away_odds == under
    assert totals.line == 2.5
    assert all(row.market in {"1X2", "over_under"} for row in parsed["matches"])


def test_not_started_events_stay_off_the_live_book(decryptor, earlier_body):
    events = json.loads(decryptor.decrypt(json.loads(earlier_body)["payload"]))
    not_started = [event for event in events if event.get("ES") == "Başlamadı"]
    assert not_started
    live = parse_events(events, "live")
    prematch = parse_events(events, "prematch")
    live_ids = {row.event_id for row in live["matches"]}
    prematch_ids = {row.event_id for row in prematch["matches"]}
    for event in not_started:
        assert str(event["Id"]) not in live_ids
        if any(market.get("Id") == 1 and market.get("Stakes") for market in event.get("StakeTypes") or []):
            assert str(event["Id"]) in prematch_ids
    assert all(row.feed_type == "prematch" and row.in_play is False for row in prematch["matches"])
    assert is_in_play("1. Yarı")
    assert is_in_play("Ekstra Süre 1. Yarı")
    assert not is_in_play("Başlamadı")


def test_a_suspended_selection_is_omitted_instead_of_zeroed(decryptor, events_body):
    events = json.loads(decryptor.decrypt(json.loads(events_body)["payload"]))
    event = next(item for item in events if item["HT"] == "Panathinaikos")
    market = next(item for item in event["StakeTypes"] if item["Id"] == 1)
    draw = next(stake for stake in market["Stakes"] if stake["SC"] == 2)
    draw["IsA"] = False
    parsed = parse_events([event], "live")
    assert not any(row.market == "1X2" for row in parsed["matches"])
    assert all(row.home_odds != 0 and row.away_odds != 0 for row in parsed["matches"])


def test_navigation_matches_page_urls_and_live_championships(decryptor, events_body):
    rows = load_navigation()
    assert len(rows) == 227
    assert {row["sport"] for row in rows} == {1}
    assert len(championship_ids(rows)) == 227
    events = json.loads(decryptor.decrypt(json.loads(events_body)["payload"]))
    live_champs = {int(event["CId"]) for event in events}
    assert len(live_champs & championship_ids(rows)) >= 7
    sample = (
        "https://sport.grndspr2.com/x/prematch/geteventslistwithstaketypes"
        f"?sportId=1&champId={rows[0]['champ']}&langId=4"
    )
    assert championship_param(sample, championship_ids(rows)) == "champId"
    rebuilt = with_championship(sample, "champId", rows[1]["champ"])
    assert f"champId={rows[1]['champ']}" in rebuilt
    assert f"champId={rows[0]['champ']}" not in rebuilt


def test_live_cycle_keeps_a_failed_sport_from_wiping_football(decryptor, sports_body, events_body):
    transport = MapTransport(
        {
            "/live/sports?": sports_body,
            "/live/geteventslistwithstaketypes?": events_body,
        }
    )
    # The events fixture is returned for every sport. Parsing still has to
    # accept only in-play football rows, and a later failed sport must not
    # be required for the football rows to publish.
    cycle = run_live_cycle(transport, decryptor, [1])
    assert cycle.sports_ok is True
    assert 1 in cycle.sport_ids
    football = next(poll for poll in cycle.polls if poll.sport_id == 1)
    assert football.ok is True
    assert football.matches
    assert all(match.feed_type == "live" for match in football.matches)
    sports = parse_sports(json.loads(decryptor.decrypt(json.loads(sports_body)["payload"])))
    assert all(sport["championships"] == [] for sport in sports)


def test_failed_championship_does_not_drop_the_other(decryptor, earlier_body):
    rows = [
        {"sport": 1, "country": 10, "champ": 111},
        {"sport": 1, "country": 10, "champ": 222},
    ]
    template = (
        "https://sport.grndspr2.com/x/prematch/geteventslistwithstaketypes"
        "?sportId=1&champId=111&langId=4"
    )
    transport = MapTransport(
        {
            "/prematch/sports?": FetchResult(url="", status=403, body="<html>"),
            "stakesId=": FetchResult(url="", status=404, body=""),
            "champId=111": earlier_body,
            "champId=222": FetchResult(url="", status=500, body="", error="HTTP 500"),
        }
    )
    cycle = run_prematch_cycle(
        transport,
        decryptor,
        rows,
        (template, "champId"),
        cursor=0,
        deadline_s=0,
        batch_size=6,
    )
    by_key = {poll.key: poll for poll in cycle.polls}
    assert by_key[("champ", 111)].ok is True
    assert by_key[("champ", 111)].matches
    assert by_key[("champ", 222)].ok is False
    book = _Book("PREMATCH")
    book.publish(cycle.polls, None, time.monotonic())
    kept = {match.event_id for match in book.get_matches()}
    assert kept
    assert all(match.feed_type == "prematch" for match in book.get_matches())
    book.publish(
        [poll for poll in cycle.polls if poll.key == ("champ", 222)],
        None,
        time.monotonic(),
    )
    assert {match.event_id for match in book.get_matches()} == kept


def test_sport_level_prematch_response_skips_championships_it_already_returned(decryptor, earlier_body):
    events = json.loads(decryptor.decrypt(json.loads(earlier_body)["payload"]))
    prematch_event = next(event for event in events if event.get("ES") == "Başlamadı")
    champ = int(prematch_event["CId"])
    rows = [
        {"sport": 1, "country": int(prematch_event["RId"]), "champ": champ},
        {"sport": 1, "country": 1, "champ": champ + 1},
    ]
    transport = MapTransport(
        {
            "/prematch/sports?": FetchResult(url="", status=404, body=""),
            "stakesId=": earlier_body,
        }
    )
    cycle = run_prematch_cycle(
        transport,
        decryptor,
        rows,
        (
            "https://sport.grndspr2.com/x/prematch/geteventslistwithstaketypes?sportId=1&champId=1",
            "champId",
        ),
        cursor=0,
        deadline_s=0,
        batch_size=6,
    )
    assert champ in cycle.covered
    assert not any(f"champId={champ}" in url for url in transport.calls)
    assert any(f"champId={champ + 1}" in url for url in transport.calls)


def test_live_ticks_while_prematch_is_still_running():
    marks = []

    def prematch():
        marks.append(("PREMATCH", "start", time.monotonic()))
        time.sleep(0.4)
        marks.append(("PREMATCH", "end", time.monotonic()))

    def live():
        marks.append(("LIVE", "start", time.monotonic()))

    prematch_lane = Lane("PREMATCH", 10, prematch)
    live_lane = Lane("LIVE", 0.05, live)
    prematch_lane.start()
    live_lane.start()
    time.sleep(0.55)
    live_lane.stop()
    prematch_lane.stop()
    prematch_start = next(item[2] for item in marks if item[0] == "PREMATCH" and item[1] == "start")
    prematch_end = next(item[2] for item in marks if item[0] == "PREMATCH" and item[1] == "end")
    live_during = [
        item[2]
        for item in marks
        if item[0] == "LIVE" and prematch_start < item[2] < prematch_end
    ]
    assert len(live_during) >= 2


def test_a_busy_lane_skips_instead_of_queueing():
    started = threading.Event()

    def slow():
        started.set()
        time.sleep(0.25)

    lane = Lane("LIVE", 10, slow)
    runner = threading.Thread(target=lane.try_cycle)
    runner.start()
    assert started.wait(1)
    assert lane.try_cycle() == "skipped"
    runner.join(1)
    assert lane.try_cycle() == "ok"


def test_grandpasha_quote_matches_another_book_without_changing_its_rows():
    grand = MatchOdds(
        bookmaker="GrandPasha",
        competition="UEFA Konferans Ligi",
        sport="football",
        market="1X2",
        home_team="Panathinaikos",
        away_team="Brighton",
        home_odds=4.7,
        draw_odds=3.9,
        away_odds=1.73,
        start_time=datetime(2026, 12, 17, 20, tzinfo=timezone.utc),
        collected_at=datetime(2026, 12, 17, 20, tzinfo=timezone.utc),
        feed_type="live",
        event_id="43093983",
    )
    other = MatchOdds(
        bookmaker="Betkanyon",
        competition="UEFA Conference League",
        sport="football",
        market="Match Odds",
        home_team="Panathinaikos",
        away_team="Brighton",
        home_odds=4.5,
        draw_odds=3.7,
        away_odds=1.8,
        start_time=grand.start_time,
        collected_at=grand.collected_at,
        feed_type="live",
    )
    found = MatchFinder().find([grand, other])
    assert len(found) == 1
    assert {match.bookmaker for match in found[0].matches} == {"GrandPasha", "Betkanyon"}


def test_prematch_worker_observes_championship_parameter_only_from_prematch_urls():
    worker = GrandpashaPrematchWorker(
        transport=MapTransport({}),
        navigation=[{"sport": 1, "country": 2, "champ": 55}],
        interval=999,
    )
    worker.note_observed(
        [
            "https://sport.grndspr2.com/x/live/geteventslistwithstaketypes?sportId=1&champId=55",
            "https://sport.grndspr2.com/x/prematch/geteventslistwithstaketypes?sportId=1&champId=55",
        ]
    )
    assert worker._template is not None
    assert "/prematch/" in worker._template[0]
    assert worker._template[1] == "champId"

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
from parsers.grandpasha.catalogue import (
    championship_ids,
    load_navigation,
    parse_sports,
    parse_tournaments,
)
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
from parsers.grandpasha.worker import GrandpashaLiveWorker, GrandpashaPrematchWorker, _Book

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


def test_group_2348_decrypts_to_eight_tournaments(decryptor):
    body = (FIXTURES / "tournaments_group_2348.json").read_text(encoding="utf-8")
    rows = json.loads(decryptor.decrypt(json.loads(body)["payload"]))
    assert len(rows) == 8
    bundesliga = next(row for row in rows if row["TournamentId"] == 4261)
    assert bundesliga["EnglishTournamentName"] == "Germany. Bundesliga"
    assert bundesliga["ChampionshipId"] == 1230
    assert bundesliga["EnglishChampionshipName"] == "Germany"
    assert bundesliga["SportId"] == 1
    assert bundesliga["EventsCount"] == 19
    assert "F" not in bundesliga
    parsed = parse_tournaments(rows)
    assert len(parsed) == 8
    assert parsed[0]["events"] >= 0


def _stake(code, name, short, price, stake_id):
    return {
        "Id": stake_id,
        "N": name,
        "SN": short,
        "SC": code,
        "F": price,
        "IsA": True,
        "A": None,
    }


def test_prematch_championship_board_keeps_source_prices_in_any_order(decryptor):
    """Captured Digitain prematch stake shape: SN 1/X/2, SC 1/2/3, price in F.

    The live capture uses the long names instead of SN. Both must publish
    the source prices, and a reversed array must not swap home and away.
    """
    home, draw, away = 2.7, 2.6, 3.45
    ordered = {
        "Id": 39483362,
        "N": "Lanzhou Longyuan Athletic - Taian Tiankuang",
        "HT": "Lanzhou Longyuan Athletic",
        "AT": "Taian Tiankuang",
        "ESN": "Football",
        "SN": "Futbol",
        "ES": "Başlamadı",
        "D": "2026-07-29T11:30:00Z",
        "CId": 18620,
        "CN": "China. 2nd League",
        "StakeTypes": [
            {
                "Id": 1,
                "N": "Maç Sonucu",
                "Stakes": [
                    _stake(1, "1", "1", home, 6916837092),
                    _stake(2, "X", "X", draw, 6916837090),
                    _stake(3, "2", "2", away, 6916837091),
                ],
            }
        ],
    }
    reversed_stakes = {
        **ordered,
        "Id": 39483363,
        "StakeTypes": [
            {
                "Id": 1,
                "N": "Maç Sonucu",
                "Stakes": [
                    _stake(3, "2", "2", away, 3),
                    _stake(1, "1", "1", home, 1),
                    _stake(2, "X", "X", draw, 2),
                ],
            }
        ],
    }
    long_names = {
        **ordered,
        "Id": 43093983,
        "HT": "Panathinaikos",
        "AT": "Brighton",
        "StakeTypes": [
            {
                "Id": 1,
                "N": "Maç Sonucu",
                "Stakes": [
                    _stake(1, "Ev sahibi kazanır", None, 4.7, 11),
                    _stake(2, "X", None, 3.9, 12),
                    _stake(3, "Deplasman kazanır", None, 1.73, 13),
                ],
            }
        ],
    }
    conflict = {
        **ordered,
        "Id": 9,
        "StakeTypes": [
            {
                "Id": 1,
                "N": "Maç Sonucu",
                "Stakes": [
                    _stake(3, "1", "1", 4.4, 21),
                    _stake(2, "X", "X", draw, 22),
                    _stake(1, "2", "2", 1.5, 23),
                ],
            }
        ],
    }
    for event, expected in (
        (ordered, (home, draw, away)),
        (reversed_stakes, (home, draw, away)),
        (long_names, (4.7, 3.9, 1.73)),
        (
            {
                **ordered,
                "StakeTypes": [
                    {
                        "Id": 1,
                        "N": "Maç Sonucu",
                        "Stakes": [
                            _stake(1, "Kazanan1", "Kazanan1", home, 31),
                            _stake(2, "X", "X", draw, 32),
                            _stake(3, "Kazanan2", "Kazanan2", away, 33),
                        ],
                    }
                ],
            },
            (home, draw, away),
        ),
    ):
        parsed = parse_events([event], "prematch")
        row = next(match for match in parsed["matches"] if match.market == "1X2")
        assert (row.home_odds, row.draw_odds, row.away_odds) == expected
        assert row.feed_type == "prematch"
    assert parse_events([conflict], "prematch")["matches"] == []


def test_prematch_poll_uses_the_championship_board(decryptor):
    coming = {
        "Id": 501,
        "N": "Alpha United - Beta FC",
        "PN": "",
        "HT": "Alpha United",
        "AT": "Beta FC",
        "ESN": "Football",
        "SN": "Futbol",
        "ES": "Başlamadı",
        "D": "2026-12-19T16:00:00Z",
        "CId": 4261,
        "CN": "Germany. Bundesliga",
        "StakeTypes": [
            {
                "Id": 1,
                "N": "Maç Sonucu",
                "Stakes": [
                    {"Id": 1, "N": "Ev sahibi kazanır", "SC": 1, "F": 2.1, "IsA": True, "A": None},
                    {"Id": 2, "N": "X", "SC": 2, "F": 3.4, "IsA": True, "A": None},
                    {"Id": 3, "N": "Deplasman kazanır", "SC": 3, "F": 3.2, "IsA": True, "A": None},
                ],
            }
        ],
    }
    started = dict(coming)
    started["Id"] = 502
    started["ES"] = "1. Yarı"
    started["HT"] = "Gamma United"
    started["AT"] = "Delta FC"
    body = json.dumps([coming, started])
    championships = [{"sport": 1, "country": 1230, "champ": 4261}]
    transport = MapTransport({"tournamentId=4261": body})
    cycle = run_prematch_cycle(
        transport, decryptor, group_ids=[], championships=championships
    )
    assert any(
        "tournamentId=4261" in url and "getmixedsportsandeventswithoutright" in url
        for url in transport.calls
    )
    assert not any("champId=" in url or "/prematch/sports?" in url for url in transport.calls)
    football = next(poll for poll in cycle.polls if poll.key == ("champ", 4261))
    assert football.ok is True
    priced = [match for match in football.matches if match.market == "1X2"]
    assert [(row.home_team, row.home_odds, row.draw_odds, row.away_odds, row.feed_type) for row in priced] == [
        ("Alpha United", 2.1, 3.4, 3.2, "prematch")
    ]
    worker = GrandpashaPrematchWorker(
        transport=transport,
        decryptor=decryptor,
        interval=999,
        groups=[],
        championships=championships,
    )
    worker._cycle()
    assert any(match.event_id == "501" for match in worker.get_matches())
    transport.mapping["tournamentId=4261"] = FetchResult(url="", status=500, error="HTTP 500")
    worker._cycle()
    assert any(match.event_id == "501" for match in worker.get_matches())


def test_discovery_tournament_ids_overlap_navigation_champs():
    rows = load_navigation()
    champs = championship_ids(rows)
    countries = {row["country"] for row in rows}
    assert 4261 in champs
    assert 4484 in champs
    assert 1230 in countries
    assert 1287 in countries
    assert 2348 not in champs
    assert 2348 not in countries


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


def test_delayed_prematch_requests_do_not_stall_live_polls(capsys):
    live_calls = []
    window = {}

    class LiveTransport:
        def get_many(self, urls):
            live_calls.append(time.monotonic())
            return [FetchResult(url=url, status=503, error="HTTP 503") for url in urls]

    class SlowPrematch:
        def get_many(self, urls):
            window["start"] = time.monotonic()
            time.sleep(0.45)
            window["end"] = time.monotonic()
            return [FetchResult(url=url, status=503, error="HTTP 503") for url in urls]

    prematch = GrandpashaPrematchWorker(
        transport=SlowPrematch(), interval=30, groups=[2348], championships=[]
    )
    live = GrandpashaLiveWorker(transport=LiveTransport(), interval=0.05)
    prematch.start()
    live.start()
    time.sleep(0.7)
    live.stop()
    prematch.stop()
    during = [stamp for stamp in live_calls if window["start"] < stamp < window["end"]]
    assert len(during) >= 2
    output = capsys.readouterr().out
    live_lines = [line for line in output.splitlines() if "[GRANDPASHA LIVE]" in line]
    assert len(live_lines) >= 2
    assert any("poll start" in line for line in live_lines)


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


def test_http_batches_run_concurrently_and_do_not_open_tabs():
    from parsers.grandpasha.fetch import GrandpashaHttpTransport

    assert not Path("parsers/grandpasha/browser.py").exists()
    source = Path("parsers/grandpasha/fetch.py").read_text(encoding="utf-8")
    assert "new_page" not in source
    starts = []

    def getter(url):
        starts.append(time.monotonic())
        time.sleep(0.2)
        return FetchResult(url=url, status=200, body="{}")

    transport = GrandpashaHttpTransport(batch_size=4, getter=getter)
    began = time.monotonic()
    rows = transport.get_many(["a", "b", "a", "c", "d"])
    elapsed = time.monotonic() - began
    assert len(rows) == 5
    assert len(starts) == 4
    assert elapsed < 0.45
    assert max(starts) - min(starts) < 0.15

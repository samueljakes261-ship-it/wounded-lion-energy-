"""GrandPasha live odds stay on the event, market and outcome they came from."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from engine.best_odds_selector import BestOddsSelector
from engine.match_finder import MatchFinder
from models.match import MatchOdds
from parsers.grandpasha.parser import explain_1x2, parse_events
from parsers.grandpasha.worker import _Book

NOW = datetime(2026, 12, 18, 13, 5, tzinfo=timezone.utc)
# Public 1X2 for Al Khaleej Saihat vs Al Draih at the time the live
# book published 19/13/27. The 19/13/27 row is the failure this file
# reproduces: another id-1 market on the same fixture.
SOURCE_1X2 = (2.80, 3.60, 2.30)
WRONG_1X2 = (19.0, 13.0, 27.0)


def _stake(code, name, price, *, stake_id=None, active=True, line=None):
    return {
        "Id": stake_id if stake_id is not None else 7000000000 + code,
        "N": name,
        "SC": code,
        "F": price,
        "IsA": active,
        "A": line,
    }


def _result_market(prices, name="Maç Sonucu", order=None, active=None):
    labels = {
        1: "Ev sahibi kazanır",
        2: "X",
        3: "Deplasman kazanır",
    }
    codes = order or (1, 2, 3)
    stakes = []
    for code in codes:
        price = {1: prices[0], 2: prices[1], 3: prices[2]}[code]
        is_active = True if active is None else active.get(code, True)
        stakes.append(
            _stake(code, labels[code], price, stake_id=8000000000 + code, active=is_active)
        )
    return {"Id": 1, "N": name, "Stakes": stakes}


def _event(
    event_id,
    home,
    away,
    prices,
    *,
    status="1. Yarı",
    period="",
    name=None,
    market_name="Maç Sonucu",
    order=None,
    markets=None,
    active=None,
):
    return {
        "Id": event_id,
        "N": name or f"{home} - {away}",
        "PN": period,
        "HT": home,
        "AT": away,
        "ESN": "Football",
        "SN": "Futbol",
        "ES": status,
        "D": "2026-12-18T13:00:00Z",
        "CId": 900,
        "CN": "Saudi Arabia. Professional League",
        "IsOUTRGT": False,
        "StakeTypes": markets
        if markets is not None
        else [_result_market(prices, market_name, order, active)],
    }


def _rows(events, feed="live"):
    return parse_events(events, feed, now=NOW)["matches"]


def _one(events, market="1X2"):
    rows = [row for row in _rows(events) if row.market == market]
    assert len(rows) == 1
    return rows[0]


def test_home_draw_away_follow_selection_codes_and_names():
    row = _one([_event(1, "Al Khaleej Saihat", "Al Draih", SOURCE_1X2)])
    assert (row.home_odds, row.draw_odds, row.away_odds) == SOURCE_1X2
    assert row.home_team == "Al Khaleej Saihat"
    assert row.away_team == "Al Draih"


def test_reversed_runner_order_does_not_swap_prices():
    row = _one(
        [_event(1, "Al Khaleej Saihat", "Al Draih", SOURCE_1X2, order=(3, 2, 1))]
    )
    assert (row.home_odds, row.draw_odds, row.away_odds) == SOURCE_1X2


def test_a_later_response_keeps_its_own_runner_order():
    first = _one(
        [_event(1, "Al Khaleej Saihat", "Al Draih", SOURCE_1X2, order=(1, 2, 3))]
    )
    moved = (2.62, 3.40, 2.48)
    second = _one(
        [_event(1, "Al Khaleej Saihat", "Al Draih", moved, order=(2, 3, 1))]
    )
    assert (first.home_odds, first.draw_odds, first.away_odds) == SOURCE_1X2
    assert (second.home_odds, second.draw_odds, second.away_odds) == moved


def test_a_partial_live_update_does_not_keep_the_missing_price():
    book = _Book("LIVE")
    full = _rows([_event(1, "Al Khaleej Saihat", "Al Draih", SOURCE_1X2)])
    book.publish([SimpleNamespace(ok=True, key=("sport", 1), matches=full)], {1}, 0.0, cycle_id=1)
    partial = _rows(
        [
            _event(
                1,
                "Al Khaleej Saihat",
                "Al Draih",
                (2.70, 3.55, 2.40),
                active={2: False},
            )
        ]
    )
    assert not any(row.market == "1X2" for row in partial)
    book.publish(
        [SimpleNamespace(ok=True, key=("sport", 1), matches=partial)],
        {1},
        0.0,
        cycle_id=2,
    )
    assert book.get_matches() == []


def test_an_older_cycle_cannot_replace_a_newer_board():
    book = _Book("LIVE")
    fresh = _rows([_event(1, "Al Khaleej Saihat", "Al Draih", SOURCE_1X2)])
    stale = _rows([_event(1, "Al Khaleej Saihat", "Al Draih", (4.0, 3.4, 1.9))])
    book.publish([SimpleNamespace(ok=True, key=("sport", 1), matches=fresh)], {1}, 0.0, cycle_id=2)
    book.publish([SimpleNamespace(ok=True, key=("sport", 1), matches=stale)], {1}, 0.0, cycle_id=1)
    left = book.get_matches()
    assert len(left) == 1
    assert (left[0].home_odds, left[0].draw_odds, left[0].away_odds) == SOURCE_1X2


def test_similar_fixtures_are_not_published_against_each_other():
    rows = _rows(
        [
            _event(1, "Alpha United", "Beta FC", SOURCE_1X2),
            _event(2, "Alpha City", "Beta Town", (1.4, 4.2, 7.5)),
        ]
    )
    assert rows == []


def test_live_and_prematch_boards_stay_separate():
    live_only = _rows([_event(1, "Hapoel Afula", "Maccabi Ahi-Nazareth", (2.07, 3.8, 4.2))], "live")
    prematch_only = _rows(
        [_event(1, "Hapoel Afula", "Maccabi Ahi-Nazareth", (2.07, 3.8, 4.2), status="Başlamadı")],
        "prematch",
    )
    assert live_only and all(row.feed_type == "live" and row.in_play for row in live_only)
    assert prematch_only and all(row.feed_type == "prematch" and not row.in_play for row in prematch_only)
    assert _rows(
        [_event(1, "Hapoel Afula", "Maccabi Ahi-Nazareth", (2.07, 3.8, 4.2), status="Başlamadı")],
        "live",
    ) == []
    assert _rows(
        [_event(1, "Hapoel Afula", "Maccabi Ahi-Nazareth", (2.07, 3.8, 4.2))],
        "prematch",
    ) == []


def test_a_newer_collection_replaces_a_stale_cached_price():
    book = _Book("LIVE")
    older = _rows([_event(1, "Al Khaleej Saihat", "Al Draih", (2.90, 3.50, 2.25))])
    newer = _rows([_event(1, "Al Khaleej Saihat", "Al Draih", SOURCE_1X2)])
    # Two sport parts can both still hold the event. The later stamp wins.
    for row in newer:
        row.collected_at = datetime(2026, 12, 18, 13, 6, tzinfo=timezone.utc)
    book.publish(
        [
            SimpleNamespace(ok=True, key=("sport", 1), matches=older),
            SimpleNamespace(ok=True, key=("sport", 4), matches=newer),
        ],
        {1, 4},
        0.0,
        cycle_id=1,
    )
    left = [row for row in book.get_matches() if row.market == "1X2"]
    assert len(left) == 1
    assert (left[0].home_odds, left[0].draw_odds, left[0].away_odds) == SOURCE_1X2


def test_missing_or_malformed_runner_odds_are_not_published():
    missing = _event(1, "Al Khaleej Saihat", "Al Draih", SOURCE_1X2)
    missing["StakeTypes"][0]["Stakes"][1]["F"] = None
    text = _event(2, "Al Khaleej Saihat", "Al Draih", SOURCE_1X2)
    text["StakeTypes"][0]["Stakes"][0]["F"] = "n/a"
    low = _event(3, "Al Khaleej Saihat", "Al Draih", (0.4, 3.6, 2.3))
    disagree = _event(4, "Al Khaleej Saihat", "Al Draih", SOURCE_1X2)
    disagree["StakeTypes"][0]["Stakes"][0]["N"] = "Deplasman kazanır"
    assert _rows([missing, text, low, disagree]) == []


def test_period_market_prices_are_not_published_as_the_full_time_result():
    """The failure: the first id-1 market was 19/13/27 and contained 'sonucu'."""
    event = _event(
        43000001,
        "Al Khaleej Saihat",
        "Al Draih",
        SOURCE_1X2,
        markets=[
            _result_market(WRONG_1X2, name="1. Yarı Sonucu"),
            _result_market(SOURCE_1X2, name="Maç Sonucu"),
        ],
    )
    # Stake ids on the two markets would otherwise collide in this helper.
    for stake in event["StakeTypes"][0]["Stakes"]:
        stake["Id"] += 100
    report = explain_1x2(event, now=NOW)
    row = _one([event])
    assert report["source_event_name"] == "Al Khaleej Saihat - Al Draih"
    assert report["source_event_id"] == "43000001"
    assert report["source_market_id"] == 1
    assert report["source_market_name"] == "Maç Sonucu"
    assert [runner["odds"] for runner in report["runners"]] == list(SOURCE_1X2)
    assert report["parsed"]["home"] == SOURCE_1X2[0]
    assert (row.home_odds, row.draw_odds, row.away_odds) == SOURCE_1X2
    assert (row.home_odds, row.draw_odds, row.away_odds) != WRONG_1X2


def test_a_sibling_event_does_not_replace_the_main_event():
    half = _event(
        43000002,
        "Al Khaleej Saihat",
        "Al Draih",
        (3.40, 2.20, 3.10),
        period="1. Yarı",
        name="Al Khaleej Saihat - Al Draih 1. Yarı",
        market_name="Maç Sonucu",
    )
    corners = _event(
        43000003,
        "Al Khaleej Saihat",
        "Al Draih",
        (1.70, 7.40, 2.90),
        period="Kornerler",
        name="Al Khaleej Saihat - Al Draih Kornerler",
        market_name="Maç Sonucu",
    )
    main = _event(43000001, "Al Khaleej Saihat", "Al Draih", SOURCE_1X2)
    rows = [row for row in _rows([half, corners, main]) if row.market == "1X2"]
    assert [row.event_id for row in rows] == ["43000001"]
    assert (rows[0].home_odds, rows[0].draw_odds, rows[0].away_odds) == SOURCE_1X2


def test_an_impossible_match_result_book_is_rejected():
    rows = _rows([_event(1, "Al Khaleej Saihat", "Al Draih", WRONG_1X2)])
    assert rows == []


def test_published_odds_match_the_source_after_matching():
    source = _event(43000001, "Al Khaleej Saihat", "Al Draih", SOURCE_1X2)
    grand = _one([source])
    other = MatchOdds(
        bookmaker="Betkanyon",
        competition=grand.competition,
        sport="football",
        market="Match Odds",
        home_team=grand.home_team,
        away_team=grand.away_team,
        home_odds=2.75,
        draw_odds=3.55,
        away_odds=2.25,
        start_time=grand.start_time,
        collected_at=grand.collected_at,
        feed_type="live",
    )
    found = MatchFinder().find([grand, other])
    assert len(found) == 1
    grand_row = next(match for match in found[0].matches if match.bookmaker == "GrandPasha")
    assert (grand_row.home_odds, grand_row.draw_odds, grand_row.away_odds) == SOURCE_1X2
    assert grand_row.event_id == "43000001"
    best = BestOddsSelector().select(found[0])
    assert best.home_match.bookmaker == "GrandPasha"
    assert best.home_odds == SOURCE_1X2[0]
    report = explain_1x2(source, now=NOW)
    assert report["parsed"]["home"] == report["runners"][0]["odds"]
    assert report["parsed"]["draw"] == report["runners"][1]["odds"]
    assert report["parsed"]["away"] == report["runners"][2]["odds"]

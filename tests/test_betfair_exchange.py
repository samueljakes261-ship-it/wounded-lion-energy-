"""Betfair Exchange catalogue and bymarket fixtures. No live HTTP."""

from __future__ import annotations

import inspect
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import collector
from parsers.betfair_exchange.book import ExchangeBook, net_back_odds
from parsers.betfair_exchange.catalogue import parse_catalogue
from parsers.betfair_exchange.fetch import PriceBatch, discover_app_key
from parsers.betfair_exchange.prices import best_back, best_lay, parse_prices
from parsers.betfair_exchange.worker import ExchangeWorker

FIXTURES = Path("parsers/betfair_exchange/fixtures")


def _load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _catalogue():
    return parse_catalogue(_load("facet_search.json"))


def _prices():
    return parse_prices(_load("bymarket.json"))


def test_facet_search_maps_events_competitions_and_match_odds():
    markets = _catalogue()
    assert len(markets) == 8
    assert len({market.market_id for market in markets}) == 8
    farul = next(market for market in markets if market.event_id == 36438098)
    assert farul.market_id == "1.266893719"
    assert farul.event_name == "Farul Constanța v Arges Pitesti"
    assert farul.competition == "România Liga I"
    assert farul.competition_id == 4905
    assert farul.home == "Farul Constanța"
    assert farul.away == "Argeș Pitești"
    assert farul.market_type == "MATCH_ODDS"
    assert farul.inplay is False
    assert farul.status == "OPEN"
    assert farul.kickoff == datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
    home = next(runner for runner in farul.runners.values() if runner.role == "HOME")
    draw = next(runner for runner in farul.runners.values() if runner.role == "DRAW")
    away = next(runner for runner in farul.runners.values() if runner.role == "AWAY")
    assert home.selection_id == 1556985
    assert draw.selection_id == 58805
    assert draw.name == "Egal"
    assert away.selection_id == 1557297
    assert {runner.sort_priority for runner in farul.runners.values()} == {1, 2, 3}


def test_bymarket_ladders_keep_back_and_lay_separate():
    payload = _prices()
    assert payload.currency == "RON"
    assert payload.indicative is False
    assert len(payload.markets) == 8
    market = next(item for item in payload.markets if item.market_id == "1.266893719")
    assert market.event_id == 36438098
    assert market.delayed is True
    assert market.virtual is True
    assert market.status == "OPEN"
    assert market.inplay is False
    home = market.runners[1556985]
    assert [level.price for level in home.back] == [2.1, 2.08, 2.06]
    assert [level.size for level in home.back] == [494.29, 70.06, 795.9]
    assert [level.level for level in home.back] == [1, 2, 3]
    assert best_back(home).price == 2.1
    assert best_back(home).size == 494.29
    assert best_lay(home).price == 2.16
    assert best_lay(home).size == 927.82
    short_lay = next(
        item for item in payload.markets if item.market_id == "1.266996610"
    ).runners[6394]
    assert len(short_lay.lay) == 2
    assert len(short_lay.back) == 3


def test_delayed_prices_are_not_published_and_lay_is_not_used_as_back(monkeypatch):
    book = ExchangeBook()
    book.replace_catalogue(_catalogue())
    payload = _prices()
    book.apply_prices(payload.markets, payload.currency, datetime.now(timezone.utc), set())
    monkeypatch.setenv("BETFAIR_EXCHANGE_COMMISSION", "0.05")
    assert book.publishable(0.05, want_inplay=False) == []
    fresh = _prices()
    for market in fresh.markets:
        market.delayed = False
        market.virtual = False
    book.apply_prices(fresh.markets, "RON", datetime.now(timezone.utc), set())
    published = book.publishable(0.05, want_inplay=False)
    assert len(published) == 8
    farul = next(match for match in published if match.event_id == "36438098")
    assert farul.side == "BACK"
    assert farul.bookmaker == "Betfair"
    assert farul.feed_type == "prematch"
    assert farul.home_odds == round(net_back_odds(2.1, 0.05), 4)
    assert farul.home_odds != 2.16
    assert book.publishable(None, want_inplay=False) == []


def test_suspended_closed_and_inactive_runners_are_not_published():
    book = ExchangeBook()
    catalogue = _catalogue()
    book.replace_catalogue(catalogue)
    payload = _prices()
    for market in payload.markets:
        market.delayed = False
        market.virtual = False
    payload.markets[0].status = "SUSPENDED"
    payload.markets[1].status = "CLOSED"
    payload.markets[2].runners[8916863].status = "REMOVED"
    book.apply_prices(payload.markets, "RON", datetime.now(timezone.utc), set())
    published = {match.event_id for match in book.publishable(0.02, want_inplay=False)}
    assert "36438098" not in published
    assert "36438807" not in published
    assert "36440445" not in published
    assert "36441048" in published


def test_a_failed_batch_keeps_the_other_market():
    book = ExchangeBook()
    markets = _catalogue()[:2]
    book.replace_catalogue(markets)
    payload = _prices()
    for market in payload.markets:
        market.delayed = False
        market.virtual = False
    first = next(market for market in payload.markets if market.market_id == markets[0].market_id)
    book.apply_prices([first], "RON", datetime.now(timezone.utc), {markets[1].market_id})
    published = book.publishable(0.0, want_inplay=False)
    assert [match.event_id for match in published] == [str(markets[0].event_id)]
    book.replace_catalogue(markets[:1])
    assert book.market_ids() == [markets[0].market_id]
    book.apply_prices(
        [first],
        "EUR",
        datetime.now(timezone.utc),
        set(),
    )
    assert book.publishable(0.0, want_inplay=False) == []
    book.apply_prices(
        [first],
        "RON",
        datetime.now(timezone.utc) - timedelta(seconds=120),
        set(),
    )
    assert book.publishable(0.0, want_inplay=False, max_age_seconds=30) == []
    assert len(book.publishable(0.0, want_inplay=False, max_age_seconds=300)) == 1


def test_duplicate_market_ids_collapse_and_malformed_payloads_fail():
    raw = _load("bymarket.json")
    node = raw["eventTypes"][0]["eventNodes"][0]
    raw["eventTypes"][0]["eventNodes"].append(json.loads(json.dumps(node)))
    assert len(parse_prices(raw).markets) == 8
    try:
        parse_prices([])
    except ValueError as exc:
        assert "not an object" in str(exc)
    else:
        raise AssertionError("malformed payload was accepted")
    try:
        parse_catalogue({"attachments": {}})
    except ValueError:
        pass
    else:
        raise AssertionError("catalogue without markets was accepted")


def test_app_key_is_read_from_the_page_and_not_a_stored_token():
    assert discover_app_key("https://example.test/search?_ak=abc123&alt=json") == "abc123"
    assert discover_app_key("<html>Restricted</html>") is None
    source = Path("parsers/betfair_exchange").read_text() if False else ""
    for path in Path("parsers/betfair_exchange").rglob("*.py"):
        source += path.read_text(encoding="utf-8")
    assert "nzIFcwyWhrlwYMrh" not in source


def test_live_cycle_runs_while_prematch_discovery_is_slow():
    marks = []

    class Slow:
        def discover(self, *, in_play_only):
            if in_play_only:
                marks.append(("LIVE", time.monotonic()))
                return {"attachments": {"markets": {}, "events": {}}}
            marks.append(("PREMATCH", "start", time.monotonic()))
            time.sleep(0.4)
            marks.append(("PREMATCH", "end", time.monotonic()))
            return {"attachments": {"markets": {}, "events": {}}}

        def prices(self, market_ids):
            return []

    prematch = ExchangeWorker("PREMATCH", transport=Slow(), interval=30, discovery_interval=0)
    live = ExchangeWorker("LIVE", transport=Slow(), interval=0.05, discovery_interval=0)
    prematch.start()
    live.start()
    time.sleep(0.7)
    live.stop()
    prematch.stop()
    start = next(item[2] for item in marks if item[0] == "PREMATCH" and item[1] == "start")
    end = next(item[2] for item in marks if item[0] == "PREMATCH" and item[1] == "end")
    during = [item[1] for item in marks if item[0] == "LIVE" and start < item[1] < end]
    assert len(during) >= 2


def test_worker_shutdown_and_partial_price_failure():
    body = _load("bymarket.json")
    calls = {"prices": 0}

    class Transport:
        def discover(self, *, in_play_only):
            return _load("facet_search.json")

        def prices(self, market_ids):
            calls["prices"] += 1
            first, second = market_ids[:1], market_ids[1:]
            return [
                PriceBatch(market_ids=first, body=body),
                PriceBatch(market_ids=second, error="HTTP 500"),
            ]

    worker = ExchangeWorker("PREMATCH", transport=Transport(), interval=30, discovery_interval=0)
    worker._cycle()
    status = worker.get_status()
    assert status["markets_discovered"] == 8
    assert status["markets_parsed"] == 1
    assert "failed" in (status["error"] or "")
    assert worker.get_matches() == []
    assert calls["prices"] == 1


def test_exchange_registration_does_not_start_the_valuebets_poller():
    assert "betfair" not in inspect.getsource(collector.start_workers).lower()
    assert "betfair" not in inspect.getsource(collector.start_prematch_workers).lower()
    assert "start_betfair_worker()" not in inspect.getsource(__import__("run_engine"))

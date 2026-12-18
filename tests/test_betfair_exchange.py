"""Betfair Exchange catalogue and bymarket fixtures. No live HTTP."""

from __future__ import annotations

import inspect
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import collector
from parsers.betfair_exchange.book import ExchangeBook
from parsers.betfair_exchange.catalogue import parse_catalogue
from parsers.betfair_exchange.fetch import ExchangeTransport, FetchError, PriceBatch, discover_app_key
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
    assert market.last_match_time == datetime(2026, 12, 18, 0, 15, 49, 252000, tzinfo=timezone.utc)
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


def test_raw_back_prices_publish_when_delayed_and_virtual(monkeypatch):
    monkeypatch.delenv("BETFAIR_EXCHANGE_COMMISSION", raising=False)
    book = ExchangeBook()
    book.replace_catalogue(_catalogue())
    payload = _prices()
    assert all(market.delayed and market.virtual for market in payload.markets)
    book.apply_prices(payload.markets, payload.currency, datetime.now(timezone.utc), set())
    published = book.publishable(want_inplay=False)
    backs = [match for match in published if match.side == "BACK"]
    lays = [match for match in published if match.side == "LAY"]
    assert len(backs) == 8
    # One captured market has no complete lay ladder. That side is omitted.
    assert len(lays) == 7
    assert len({match.event_id for match in backs} - {match.event_id for match in lays}) == 1
    farul = next(match for match in backs if match.event_id == "36438098")
    farul_lay = next(match for match in lays if match.event_id == "36438098")
    assert farul.bookmaker == "Betfair"
    assert farul.feed_type == "prematch"
    assert farul_lay.feed_type == "prematch"
    assert farul.home_odds == 2.1
    assert farul.home_odds != 2.045
    assert farul.home_odds != 2.16
    assert farul_lay.home_odds == 2.16
    live = book.publishable(want_inplay=True)
    assert live == []
    snap = book.snapshot()
    assert snap.delayed is True
    assert snap.virtual is True
    stamps = [market.last_match_time for market in payload.markets if market.last_match_time]
    assert snap.last_match_time == max(stamps)
    monkeypatch.setenv("BETFAIR_EXCHANGE_COMMISSION", "0.05")
    again = book.publishable(want_inplay=False)
    home = next(
        match.home_odds
        for match in again
        if match.event_id == "36438098" and match.side == "BACK"
    )
    assert home == 2.1


def test_suspended_closed_and_inactive_runners_are_not_published():
    book = ExchangeBook()
    catalogue = _catalogue()
    book.replace_catalogue(catalogue)
    payload = _prices()
    payload.markets[0].status = "SUSPENDED"
    payload.markets[1].status = "CLOSED"
    payload.markets[2].runners[8916863].status = "REMOVED"
    book.apply_prices(payload.markets, "RON", datetime.now(timezone.utc), set())
    published = {match.event_id for match in book.publishable(want_inplay=False)}
    assert "36438098" not in published
    assert "36438807" not in published
    assert "36440445" not in published
    assert "36441048" in published


def test_a_failed_batch_keeps_the_other_market():
    book = ExchangeBook()
    markets = _catalogue()[:2]
    book.replace_catalogue(markets)
    payload = _prices()
    first = next(market for market in payload.markets if market.market_id == markets[0].market_id)
    book.apply_prices([first], "RON", datetime.now(timezone.utc), {markets[1].market_id})
    published = book.publishable(want_inplay=False)
    backs = [match for match in published if match.side == "BACK"]
    lays = [match for match in published if match.side == "LAY"]
    assert [match.event_id for match in backs] == [str(markets[0].event_id)]
    assert [match.event_id for match in lays] == [str(markets[0].event_id)]
    book.replace_catalogue(markets[:1])
    assert book.market_ids() == [markets[0].market_id]
    book.apply_prices(
        [first],
        "EUR",
        datetime.now(timezone.utc),
        set(),
    )
    assert book.publishable(want_inplay=False) == []
    book.apply_prices(
        [first],
        "RON",
        datetime.now(timezone.utc) - timedelta(seconds=120),
        set(),
    )
    assert book.publishable(want_inplay=False, max_age_seconds=30) == []
    aged = book.publishable(want_inplay=False, max_age_seconds=300)
    assert {match.side for match in aged} == {"BACK", "LAY"}
    assert {match.event_id for match in aged} == {str(markets[0].event_id)}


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
    matches = worker.get_matches()
    assert {match.side for match in matches} == {"BACK", "LAY"}
    assert len({match.event_id for match in matches}) == 1
    assert all(match.home_odds > 1 for match in matches)
    assert next(match.home_odds for match in matches if match.side == "LAY") != next(
        match.home_odds for match in matches if match.side == "BACK"
    )
    assert status["delayed"] is True
    assert status["virtual"] is True
    assert status["observational"] is True
    assert "not confirmed executable" in status["notice"]
    assert status["last_match_time"]
    assert status["collected_at"]
    assert status["data_age_seconds"] is not None
    assert status["route"] == "direct"
    assert calls["prices"] == 1


def test_page_html_supplies_the_app_key_without_an_env_var(monkeypatch):
    monkeypatch.delenv("BETFAIR_EXCHANGE_APP_KEY", raising=False)
    seen = []

    def page(_url):
        seen.append("page")
        return "https://ero.betfair.ro/www/sports/navigation/facet/v1/search?_ak=frompage123&alt=json"

    def poster(url, _body):
        seen.append(url)
        return {"ok": True}

    transport = ExchangeTransport(page_getter=page, poster=poster)
    assert transport.route == "direct"
    assert transport.discover(in_play_only=False) == {"ok": True}
    assert transport.discover(in_play_only=True) == {"ok": True}
    assert seen[:3] == [
        "page",
        "https://scan-inbf.betfair.ro/www/sports/navigation/facet/v1/search?_ak=frompage123&alt=json",
        "page",
    ]


def test_configured_app_key_skips_a_restricted_page(monkeypatch):
    monkeypatch.setenv("BETFAIR_EXCHANGE_APP_KEY", "configuredkey")

    def page(_url):
        raise AssertionError("restricted page was fetched")

    def poster(url, _body):
        return {"url": url}

    transport = ExchangeTransport(page_getter=page, poster=poster)
    discovered = transport.discover(in_play_only=False)
    assert "_ak=configuredkey" in discovered["url"]
    assert transport._key_source == "env"


def test_restricted_direct_lane_collects_through_chrome(monkeypatch):
    class Direct:
        route = "direct"

        def discover(self, *, in_play_only):
            raise FetchError("exchange page HTTP 403", restricted=True, status=403)

        def prices(self, _market_ids):
            return []

    class Chrome:
        route = "kolay90-chrome"

        def discover(self, *, in_play_only):
            return {
                "attachments": {
                    "markets": {},
                    "events": {},
                    "competitions": {},
                    "eventTypes": {},
                }
            }

        def prices(self, _market_ids):
            return []

    monkeypatch.setattr(
        "parsers.betfair_exchange.chrome_session.shared_chrome_transport",
        lambda: Chrome(),
    )
    worker = ExchangeWorker("PREMATCH", transport=Direct(), interval=30, discovery_interval=0)
    worker._cycle()
    assert worker._transport.route == "kolay90-chrome"
    worker._cycle()
    status = worker.get_status()
    assert status["error"] is None
    assert status["status"] == "running"


def test_prematch_reuses_the_chrome_session_live_recovered(monkeypatch):
    from parsers.betfair_exchange.fetch import reset_engine_transport

    class Chrome:
        route = "kolay90-chrome"

        def discover(self, *, in_play_only):
            return {"ok": in_play_only}

        def prices(self, _market_ids):
            return []

    monkeypatch.setattr(
        "parsers.betfair_exchange.chrome_session.shared_chrome_transport",
        lambda: Chrome(),
    )
    reset_engine_transport()
    live = ExchangeWorker("LIVE", interval=5)
    prematch = ExchangeWorker("PREMATCH", interval=90)
    try:
        assert live._discovery_interval == 15
        assert prematch._discovery_interval == 270
        assert live._adopt_chrome() is True
        assert prematch._transport.route == "kolay90-chrome"
        assert prematch._transport.discover(in_play_only=False) == {"ok": False}
    finally:
        reset_engine_transport()


def test_restricted_page_reports_http_403():
    class Response:
        status_code = 403
        text = "<h1>Restricted</h1><p>Region: US</p>"

    class Session:
        def get(self, url, headers=None, timeout=None):
            return Response()

    transport = ExchangeTransport()
    transport.http = lambda: Session()
    try:
        transport.resolve_key(refresh=True)
    except FetchError as exc:
        assert exc.status == 403
        assert exc.restricted is True
        assert "403" in str(exc)
    else:
        raise AssertionError("HTTP 403 was treated as a page")


def test_explicit_proxy_does_not_fall_back_to_direct_or_ambient_proxy(monkeypatch):
    monkeypatch.setenv("BETFAIR_EXCHANGE_PROXY", "http://betfair-proxy.example:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://ambient.example:9")
    transport = ExchangeTransport()
    session = transport.http()
    assert transport.route == "proxy"
    assert session.trust_env is False
    assert session.proxies["https"] == "http://betfair-proxy.example:8080"
    assert "ambient.example" not in str(session.proxies)
    monkeypatch.delenv("BETFAIR_EXCHANGE_PROXY")
    direct = ExchangeTransport()
    direct_session = direct.http()
    assert direct.route == "direct"
    assert direct_session.trust_env is False
    assert direct_session.proxies == {}


def test_other_bookmaker_calculation_files_are_unchanged():
    engine = Path("engine/arbitrage_detector.py").read_text(encoding="utf-8")
    selector = Path("engine/best_odds_selector.py").read_text(encoding="utf-8")
    back_lay = Path("prematch/back_lay.py").read_text(encoding="utf-8")
    assert "betfair_exchange" not in engine
    assert "betfair_exchange" not in selector
    assert "betfair_exchange" not in back_lay
    assert 'match.side != "LAY"' in selector


def test_exchange_registration_does_not_start_the_valuebets_poller():
    assert "betfair" not in inspect.getsource(collector.start_workers).lower()
    assert "betfair" not in inspect.getsource(collector.start_prematch_workers).lower()
    assert "start_betfair_worker()" not in inspect.getsource(__import__("run_engine"))

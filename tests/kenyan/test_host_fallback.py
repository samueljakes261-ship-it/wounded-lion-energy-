"""1xBet and 22Bet use the hosts that still resolve, with the same paths."""

from urllib.parse import urlsplit

from kenyan.hosts import BET22_ORIGINS, ONEXBET_ORIGINS, urls_on_origin
from kenyan.workers.base import Diagnostics
from kenyan.workers.bet22 import LIVE_URL as BET22_LIVE
from kenyan.workers.bet22 import PREMATCH_URL as BET22_PREMATCH
from kenyan.workers.bet22 import _poll as bet22_poll
from kenyan.workers.onexbet import LIVE_EXTRA_URLS, LIVE_URL, PREMATCH_URL
from kenyan.workers.onexbet import _poll as onexbet_poll


def test_worker_urls_use_the_hosts_that_resolve():
    assert urlsplit(LIVE_URL).hostname == "1xbet.mobi"
    assert "Get1x2_VZip" in LIVE_URL
    assert "games1x2" not in LIVE_URL
    assert urlsplit(PREMATCH_URL).hostname == "1xbet.mobi"
    assert urlsplit(BET22_LIVE).hostname == "22bet.com"
    assert urlsplit(BET22_PREMATCH).hostname == "22bet.com"
    assert "partner=151" in BET22_LIVE
    assert "country=87" in BET22_LIVE
    assert ONEXBET_ORIGINS[0] == "https://1xbet.mobi"
    assert "https://1xbet.com" in ONEXBET_ORIGINS
    assert BET22_ORIGINS == ("https://22bet.com",)


def test_a_moved_host_drops_the_rejected_games1x2_query():
    kenya = (
        "https://1xbet.co.ke/service-api/main-live-feed/v3/games1x2?selectedMs=2.1",
        "https://1xbet.co.ke/service-api/LiveFeed/Get1x2_VZip?sports=1&count=400",
    )
    moved = urls_on_origin(kenya, "https://1xbet.mobi", drop_when_moved=("games1x2",))
    assert moved == (
        "https://1xbet.mobi/service-api/LiveFeed/Get1x2_VZip?sports=1&count=400",
    )


def test_poll_uses_1xbet_com_when_1xbet_mobi_has_no_odds(monkeypatch):
    calls = []

    def fake_map(poll_one, urls, status):
        del poll_one, status
        calls.append(tuple(urls))
        if urlsplit(urls[0]).hostname == "1xbet.mobi":
            return [], Diagnostics(
                endpoint_status="http_error",
                http_status_code=403,
                parser_error="HTTP 403",
            )
        return [object()], Diagnostics(endpoint_status="ok")

    monkeypatch.setattr("kenyan.workers.onexbet.map_polls", fake_map)
    matches, diagnostics = onexbet_poll((LIVE_URL,) + LIVE_EXTRA_URLS, "LIVE")
    assert urlsplit(calls[0][0]).hostname == "1xbet.mobi"
    assert urlsplit(calls[1][0]).hostname == "1xbet.com"
    assert all("Get1x2_VZip" in url for url in calls[1])
    assert diagnostics.request_host == "1xbet.com"
    assert matches


def test_22bet_poll_uses_22bet_com(monkeypatch):
    seen = {}

    def fake_map(poll_one, urls, status):
        del poll_one, status
        seen["urls"] = tuple(urls)
        return [], Diagnostics(endpoint_status="ok")

    monkeypatch.setattr("kenyan.workers.bet22.map_polls", fake_map)
    _matches, diagnostics = bet22_poll((BET22_LIVE,), "LIVE")
    assert urlsplit(seen["urls"][0]).hostname == "22bet.com"
    assert "/service-api/LiveFeed/Get1x2_VZip" in seen["urls"][0]
    assert diagnostics.request_host == "22bet.com"

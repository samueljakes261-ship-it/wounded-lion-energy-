"""1xBet and 22Bet use the replacement domains, with the same paths."""

from urllib.parse import urlsplit

from kenyan.hosts import BET22_ORIGINS, ONEXBET_ORIGINS, urls_on_origin
from kenyan.workers.base import Diagnostics
from kenyan.workers.bet22 import LIVE_URL as BET22_LIVE
from kenyan.workers.bet22 import PREMATCH_URL as BET22_PREMATCH
from kenyan.workers.bet22 import _poll as bet22_poll
from kenyan.workers.onexbet import LIVE_EXTRA_URLS, LIVE_URL, PREMATCH_URL
from kenyan.workers.onexbet import _poll as onexbet_poll


def test_worker_urls_use_the_new_domains():
    assert urlsplit(LIVE_URL).hostname == "1xbet.com"
    assert urlsplit(PREMATCH_URL).hostname == "1xbet.com"
    assert "/service-api/main-live-feed/v3/games1x2" in LIVE_URL
    assert "fcountry=87" in LIVE_URL
    assert urlsplit(BET22_LIVE).hostname == "22bet.com"
    assert urlsplit(BET22_PREMATCH).hostname == "22bet.com"
    assert "partner=151" in BET22_LIVE
    assert "country=87" in BET22_LIVE
    assert ONEXBET_ORIGINS[0] == "https://1xbet.com"
    assert BET22_ORIGINS == ("https://22bet.com",)


def test_same_paths_stay_on_1xbet_com():
    live = urls_on_origin((LIVE_URL,) + LIVE_EXTRA_URLS, "https://1xbet.com", drop_when_moved=("games1x2",))
    assert all(urlsplit(url).hostname == "1xbet.com" for url in live)
    assert any("games1x2" in url for url in live)
    assert any("Get1x2_VZip" in url for url in live)
    assert "selectedMs=2.1" in live[0]


def test_poll_requests_1xbet_com_before_any_other_host(monkeypatch):
    calls = []

    def fake_map(poll_one, urls, status):
        del poll_one, status
        calls.append(tuple(urls))
        if urlsplit(urls[0]).hostname == "1xbet.com":
            return [], Diagnostics(endpoint_status="http_error", http_status_code=403, parser_error="HTTP 403")
        return [object()], Diagnostics(endpoint_status="ok")

    monkeypatch.setattr("kenyan.workers.onexbet.map_polls", fake_map)
    matches, diagnostics = onexbet_poll((LIVE_URL,) + LIVE_EXTRA_URLS, "LIVE")
    assert urlsplit(calls[0][0]).hostname == "1xbet.com"
    assert any("games1x2" in url for url in calls[0])
    assert urlsplit(calls[1][0]).hostname == "1xbet.mobi"
    assert all("games1x2" not in url for url in calls[1])
    assert all("Get1x2_VZip" in url or "games1x2" not in url for url in calls[1])
    assert diagnostics.request_host == "1xbet.mobi"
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

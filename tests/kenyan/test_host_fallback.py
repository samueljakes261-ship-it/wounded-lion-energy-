"""1xBet and 22Bet follow a host that still resolves."""

import socket
from urllib.parse import urlsplit

from kenyan.hosts import BET22_ORIGINS, ONEXBET_ORIGINS, choose_origin, urls_on_origin
from kenyan.workers.base import Diagnostics
from kenyan.workers.bet22 import LIVE_URL as BET22_LIVE
from kenyan.workers.bet22 import _poll as bet22_poll
from kenyan.workers.onexbet import LIVE_EXTRA_URLS, LIVE_URL, _poll as onexbet_poll


def _resolver(dead_hosts):
    def getaddrinfo(host, port, *args, **kwargs):
        if host in dead_hosts:
            raise socket.gaierror("nxdomain")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.10", port))]

    return getaddrinfo


def test_kenya_domains_are_skipped_when_they_do_not_resolve(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _resolver({"1xbet.co.ke", "22bet.co.ke"}))
    assert urlsplit(choose_origin(ONEXBET_ORIGINS)).hostname == "1xbet.mobi"
    assert urlsplit(choose_origin(BET22_ORIGINS)).hostname == "22bet.com"

    live = urls_on_origin(
        (LIVE_URL,) + LIVE_EXTRA_URLS,
        choose_origin(ONEXBET_ORIGINS),
        drop_when_moved=("games1x2",),
    )
    assert live
    assert all(urlsplit(url).hostname == "1xbet.mobi" for url in live)
    assert all("games1x2" not in url for url in live)
    assert any("Get1x2_VZip" in url for url in live)

    bet22 = urls_on_origin((BET22_LIVE,), choose_origin(BET22_ORIGINS))
    assert urlsplit(bet22[0]).hostname == "22bet.com"
    assert "/service-api/LiveFeed/Get1x2_VZip" in bet22[0]


def test_original_host_is_kept_when_it_resolves(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _resolver(set()))
    assert urlsplit(choose_origin(ONEXBET_ORIGINS)).hostname == "1xbet.co.ke"
    live = urls_on_origin(
        (LIVE_URL,) + LIVE_EXTRA_URLS,
        choose_origin(ONEXBET_ORIGINS),
        drop_when_moved=("games1x2",),
    )
    assert any("games1x2" in url for url in live)
    assert all(urlsplit(url).hostname == "1xbet.co.ke" for url in live)


def test_workers_poll_the_fallback_host(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _resolver({"1xbet.co.ke", "22bet.co.ke"}))
    seen = {}

    def capture(book):
        def fake_map(poll_one, urls, status):
            del poll_one, status
            seen[book] = tuple(urls)
            return [], Diagnostics()

        return fake_map

    monkeypatch.setattr("kenyan.workers.onexbet.map_polls", capture("1xbet"))
    monkeypatch.setattr("kenyan.workers.bet22.map_polls", capture("22bet"))
    onexbet_poll((LIVE_URL,) + LIVE_EXTRA_URLS, "LIVE")
    bet22_poll((BET22_LIVE,), "LIVE")
    assert seen["1xbet"]
    assert all(urlsplit(url).hostname == "1xbet.mobi" for url in seen["1xbet"])
    assert all("games1x2" not in url for url in seen["1xbet"])
    assert urlsplit(seen["22bet"][0]).hostname == "22bet.com"

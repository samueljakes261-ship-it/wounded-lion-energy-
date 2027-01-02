"""Orbit SOCKS5 proxy adapter tests. No live network."""

import asyncio
from unittest.mock import Mock

import pytest
import requests

from parsers.orbit import rest as orbit_rest
from parsers.orbit.client import open_orbit_websocket
from parsers.orbit.proxy import (
    OrbitProxyConfigError,
    configured_proxy_url,
    log_acquisition_mode,
    redact_proxy_url,
    requests_proxies,
    reraise_proxy_connect_failure,
)


AUTH_PROXY = "socks5://proxy-user:s3cret-pass@203.0.113.10:1080"


@pytest.fixture(autouse=True)
def _reset_proxy_log(monkeypatch):
    monkeypatch.setattr("parsers.orbit.proxy._logged_mode", False)


def test_absent_proxy_is_direct(monkeypatch):
    monkeypatch.delenv("ORBIT_SOCKS5_PROXY", raising=False)
    assert configured_proxy_url() is None
    assert requests_proxies() is None


def test_configured_proxy_is_passed_to_http(monkeypatch):
    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", AUTH_PROXY)
    captured = {}

    def fake_post(url, **kwargs):
        captured.update(kwargs)
        captured["url"] = url
        response = Mock()
        response.json.return_value = {"ok": True}
        response.raise_for_status.return_value = None
        response.status_code = 200
        return response

    monkeypatch.setattr("parsers.orbit.proxy._post_once", fake_post)
    assert orbit_rest._download_page(0, [1]) == {"ok": True}
    assert captured["proxies"] == {"http": AUTH_PROXY, "https": AUTH_PROXY}
    assert captured["timeout"] == 20
    assert captured["headers"] is orbit_rest.HEADERS


def test_prematch_http_receives_proxy(monkeypatch):
    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", AUTH_PROXY)
    from parsers.orbit_prematch import rest as prematch_rest

    captured = {}

    def fake_post(url, **kwargs):
        captured.update(kwargs)
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"marketCatalogueList": {"content": [], "last": True}}
        response.text = "{}"
        return response

    monkeypatch.setattr("parsers.orbit.proxy._post_once", fake_post)
    prematch_rest._post_page("TODAY", 0)
    assert captured["proxies"] == {"http": AUTH_PROXY, "https": AUTH_PROXY}


def test_direct_http_does_not_pass_proxies(monkeypatch):
    monkeypatch.delenv("ORBIT_SOCKS5_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    captured = {}

    def fake_post(url, **kwargs):
        captured.update(kwargs)
        response = Mock()
        response.json.return_value = {"ok": True}
        response.raise_for_status.return_value = None
        response.status_code = 200
        return response

    monkeypatch.setattr("parsers.orbit.proxy._post_once", fake_post)
    orbit_rest._download_page(0, [1])
    assert captured["proxies"] is None


def test_process_proxy_is_used_when_socks_is_unset(monkeypatch):
    monkeypatch.delenv("ORBIT_SOCKS5_PROXY", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://203.0.113.10:8888")
    captured = {}

    def fake_post(url, **kwargs):
        captured.update(kwargs)
        response = Mock()
        response.json.return_value = {"ok": True}
        response.raise_for_status.return_value = None
        response.status_code = 200
        response.text = "{}"
        return response

    monkeypatch.setattr("parsers.orbit.proxy._post_once", fake_post)
    assert orbit_rest._download_page(0, [1]) == {"ok": True}
    assert captured["proxies"] == {
        "http": "http://203.0.113.10:8888",
        "https": "http://203.0.113.10:8888",
    }


def test_configured_proxy_opens_socks_socket_for_websocket(monkeypatch):
    import sys
    import types

    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", AUTH_PROXY)
    captured = {}
    socks_calls = {}
    fake_sock = object()

    class FakeSyncProxy:
        @classmethod
        def from_url(cls, url):
            socks_calls["url"] = url
            return cls()

        def connect(self, host, port, timeout=15):
            socks_calls["dest"] = (host, port)
            return fake_sock

    monkeypatch.setitem(
        sys.modules,
        "python_socks.sync",
        types.SimpleNamespace(Proxy=FakeSyncProxy),
    )

    async def fake_connect(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return object()

    monkeypatch.setattr("parsers.orbit.client.websockets.connect", fake_connect)
    asyncio.run(
        open_orbit_websocket(
            "wss://www.orbitxch.com/customer/ws/multiple-market-prices/001/abcd1234/websocket",
            ping_interval=20,
            ping_timeout=20,
        )
    )
    assert captured["proxy"] is None
    assert captured["sock"] is fake_sock
    assert socks_calls["url"] == AUTH_PROXY
    assert socks_calls["dest"] == ("www.orbitxch.com", 443)
    assert captured["server_hostname"] == "www.orbitxch.com"


def test_quoted_proxy_env_is_accepted(monkeypatch):
    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", f'"{AUTH_PROXY}"')
    assert configured_proxy_url() == AUTH_PROXY


def test_direct_websocket_does_not_pass_proxy(monkeypatch):
    monkeypatch.delenv("ORBIT_SOCKS5_PROXY", raising=False)
    captured = {}

    async def fake_connect(url, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr("parsers.orbit.client.websockets.connect", fake_connect)
    asyncio.run(
        open_orbit_websocket(
            "wss://www.orbitxch.com/customer/ws/multiple-market-prices/001/abcd1234/websocket",
            ping_interval=None,
            ping_timeout=None,
        )
    )
    assert captured["proxy"] is None
    assert captured["ping_interval"] is None


def test_orbit_proxy_does_not_set_process_wide_proxy_env(monkeypatch):
    import os

    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", AUTH_PROXY)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    requests_proxies()
    assert "HTTP_PROXY" not in os.environ
    assert "HTTPS_PROXY" not in os.environ
    assert "ALL_PROXY" not in os.environ


def test_authenticated_url_keeps_userinfo_for_libraries(monkeypatch):
    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", AUTH_PROXY)
    url = configured_proxy_url()
    assert url == AUTH_PROXY
    assert "proxy-user" in url
    assert "s3cret-pass" in url
    proxies = requests_proxies()
    assert proxies["https"] == AUTH_PROXY


def test_malformed_proxy_url_raises(monkeypatch):
    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", "http://203.0.113.10:1080")
    with pytest.raises(OrbitProxyConfigError, match="socks5"):
        configured_proxy_url()
    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", "socks5://203.0.113.10")
    with pytest.raises(OrbitProxyConfigError, match="port"):
        configured_proxy_url()
    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", "socks5://")
    with pytest.raises(OrbitProxyConfigError, match="host"):
        configured_proxy_url()


def test_proxy_credentials_never_appear_in_logs(monkeypatch, capsys):
    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", AUTH_PROXY)
    log_acquisition_mode()
    out = capsys.readouterr().out
    assert "Orbit acquisition using proxy scheme socks5" in out
    assert "proxy-user" not in out
    assert "s3cret-pass" not in out
    assert AUTH_PROXY not in out
    redacted = redact_proxy_url(AUTH_PROXY)
    assert "s3cret-pass" not in redacted
    assert "proxy-user" not in redacted
    assert "203.0.113.10:1080" in redacted


def test_proxy_connect_failure_message_has_no_credentials(monkeypatch, capsys):
    class FakeProxyError(Exception):
        pass

    monkeypatch.setattr(
        "parsers.orbit.proxy.reraise_proxy_connect_failure",
        reraise_proxy_connect_failure,
    )
    try:
        from websockets.exceptions import ProxyError as WsProxyError
    except ImportError:
        WsProxyError = FakeProxyError
    with pytest.raises(ConnectionError, match="Orbit SOCKS5 proxy connection failed") as exc:
        reraise_proxy_connect_failure(
            WsProxyError("socks5://proxy-user:s3cret-pass@203.0.113.10:1080")
        )
    assert "s3cret-pass" not in str(exc.value)
    assert "proxy-user" not in str(exc.value)
    out = capsys.readouterr().out
    assert "Orbit SOCKS5 proxy connection failed" in out
    assert "s3cret-pass" not in out
    assert "proxy-user" not in out


def test_socks_failure_tries_the_process_proxy_before_giving_up(monkeypatch):
    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", AUTH_PROXY)
    monkeypatch.setenv("HTTPS_PROXY", "http://203.0.113.10:8888")
    calls = []

    def fake_post(url, **kwargs):
        calls.append(kwargs.get("proxies"))
        if len(calls) == 1:
            raise requests.ConnectionError("proxy down")
        response = Mock()
        response.json.return_value = {"ok": True}
        response.raise_for_status.return_value = None
        response.status_code = 200
        response.text = "{}"
        return response

    monkeypatch.setattr("parsers.orbit.proxy._post_once", fake_post)
    assert orbit_rest._download_page(0, [1]) == {"ok": True}
    assert calls[0] == {"http": AUTH_PROXY, "https": AUTH_PROXY}
    assert calls[1]["https"] == "http://203.0.113.10:8888"


def test_country_block_is_not_called_an_expired_session(monkeypatch):
    monkeypatch.delenv("ORBIT_SOCKS5_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    response = Mock()
    response.status_code = 403
    response.text = (
        "<HTML><H1>403 ERROR</H1>"
        "<H2>The request could not be satisfied.</H2>"
        "The Amazon CloudFront distribution is configured to block access from your country."
    )
    response.raise_for_status.side_effect = requests.HTTPError(response=response)
    monkeypatch.setattr("parsers.orbit.proxy._post_once", lambda *a, **k: response)
    from parsers.orbit.access import OrbitAccessError

    with pytest.raises(OrbitAccessError) as exc:
        orbit_rest._download_page(0, [1])
    assert exc.value.category == "geo_blocked"
    assert exc.value.http_status == 403


def test_socks_websocket_failure_does_not_fall_back_to_the_blocked_direct_path(monkeypatch):
    import sys
    import types

    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", AUTH_PROXY)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    calls = []

    class FakeSyncProxy:
        @classmethod
        def from_url(cls, url):
            return cls()

        def connect(self, host, port, timeout=15):
            raise OSError("proxy refused")

    monkeypatch.setitem(
        sys.modules,
        "python_socks.sync",
        types.SimpleNamespace(Proxy=FakeSyncProxy),
    )

    async def fake_connect(url, **kwargs):
        calls.append(kwargs)
        return object()

    monkeypatch.setattr("parsers.orbit.client.websockets.connect", fake_connect)
    with pytest.raises(OSError, match="proxy refused"):
        asyncio.run(
            open_orbit_websocket(
                "wss://www.orbitxch.com/customer/ws/multiple-market-prices/001/abcd1234/websocket",
                ping_interval=20,
                ping_timeout=20,
            )
        )
    assert calls == []


def test_http_rejection_does_not_hide_behind_a_direct_retry(monkeypatch):
    import sys
    import types

    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", AUTH_PROXY)

    class Rejected(Exception):
        def __init__(self):
            super().__init__("rejected")
            self.status_code = 403

    class FakeSyncProxy:
        @classmethod
        def from_url(cls, url):
            return cls()

        def connect(self, host, port, timeout=15):
            return object()

    monkeypatch.setitem(
        sys.modules,
        "python_socks.sync",
        types.SimpleNamespace(Proxy=FakeSyncProxy),
    )
    calls = []

    async def fake_connect(url, **kwargs):
        calls.append(kwargs)
        raise Rejected()

    monkeypatch.setattr("parsers.orbit.client.websockets.connect", fake_connect)
    with pytest.raises(Rejected):
        asyncio.run(
            open_orbit_websocket(
                "wss://www.orbitxch.com/customer/ws/multiple-market-prices/001/abcd1234/websocket",
                ping_interval=20,
                ping_timeout=20,
            )
        )
    assert len(calls) == 1
    assert "sock" in calls[0]


def test_blank_process_env_uses_the_dotenv_proxy(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        'ORBIT_SOCKS5_PROXY="socks5://proxy-user:s3cret-pass@203.0.113.10:1080"\n'
    )
    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", "   ")
    monkeypatch.delenv("ORBIT_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.setattr(
        "parsers.orbit.proxy._env_file_paths",
        lambda: [env_file],
    )
    captured = {}

    def fake_post(url, **kwargs):
        captured.update(kwargs)
        response = Mock()
        response.json.return_value = {"ok": True}
        response.raise_for_status.return_value = None
        response.status_code = 200
        response.text = "{}"
        return response

    monkeypatch.setattr("parsers.orbit.proxy._post_once", fake_post)
    assert orbit_rest._download_page(0, [1]) == {"ok": True}
    assert captured["proxies"] == {"http": AUTH_PROXY, "https": AUTH_PROXY}


def test_other_proxy_name_in_dotenv_is_used(monkeypatch, tmp_path):
    env_file = tmp_path / ".env.local"
    env_file.write_text("ORBIT_EGRESS_PROXY=socks5://203.0.113.10:1080\n")
    monkeypatch.delenv("ORBIT_SOCKS5_PROXY", raising=False)
    monkeypatch.delenv("ORBIT_PROXY", raising=False)
    monkeypatch.delenv("ORBIT_EGRESS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.setattr(
        "parsers.orbit.proxy._env_file_paths",
        lambda: [env_file],
    )
    captured = {}

    def fake_post(url, **kwargs):
        captured.update(kwargs)
        response = Mock()
        response.status_code = 200
        response.text = "{}"
        return response

    monkeypatch.setattr("parsers.orbit.proxy._post_once", fake_post)
    orbit_rest._download_page(0, [1])
    assert captured["proxies"] == {
        "http": "socks5://203.0.113.10:1080",
        "https": "socks5://203.0.113.10:1080",
    }


def test_socks_post_asks_the_proxy_to_resolve_orbit(monkeypatch):
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import python_socks.sync as socks_sync

    from parsers.orbit.proxy import _post_once

    payload = b'{"ok": true}'
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            seen["body"] = self.rfile.read(length)
            seen["path"] = self.path
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class FakeProxy:
        @classmethod
        def from_url(cls, url):
            seen["proxy_url"] = url
            return cls()

        def connect(self, host, dest_port, timeout=None):
            seen["dest"] = (host, dest_port)
            return socket.create_connection(("127.0.0.1", port), timeout=5)

    monkeypatch.setattr(socks_sync, "Proxy", FakeProxy)
    proxy = "socks5h://proxy-user:s3cret-pass@203.0.113.10:1080"
    try:
        response = _post_once(
            f"http://www.orbitxch.com:{port}/customer/api/inplay/highlights?page=0",
            json={"eventTypeIds": [1]},
            headers={"Content-Type": "application/json"},
            timeout=5,
            proxies={"http": proxy, "https": proxy},
        )
    finally:
        server.shutdown()

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert seen["dest"] == ("www.orbitxch.com", port)
    assert seen["proxy_url"].startswith("socks5://")
    assert not seen["proxy_url"].startswith("socks5h://")
    assert seen["path"] == "/customer/api/inplay/highlights?page=0"
    assert b"eventTypeIds" in seen["body"]


def test_proxy_failure_status_does_not_include_the_proxy_url(monkeypatch):
    from parsers.orbit.proxy import post_json

    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", AUTH_PROXY)
    monkeypatch.delenv("ORBIT_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)

    def fake_post(url, **kwargs):
        raise requests.ConnectionError(
            "socks5://proxy-user:s3cret-pass@203.0.113.10:1080 timed out"
        )

    monkeypatch.setattr("parsers.orbit.proxy._post_once", fake_post)
    with pytest.raises(requests.ConnectionError) as exc:
        post_json("https://www.orbitxch.com/customer/api", json={}, headers={}, timeout=5)
    text = str(exc.value)
    assert text.startswith("Orbit proxy connection failed")
    assert "s3cret-pass" not in text
    assert "proxy-user" not in text
    assert "203.0.113.10" not in text


def test_live_status_reports_the_proxy_failure(monkeypatch):
    from parsers.orbit.access import OrbitAccessError

    monkeypatch.setenv("ORBIT_SOCKS5_PROXY", AUTH_PROXY)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.setattr(
        "parsers.orbit.proxy._post_once",
        Mock(side_effect=requests.ConnectionError("ProxyTimeoutError")),
    )
    with pytest.raises(OrbitAccessError) as exc:
        orbit_rest._download_page(0, [1])
    assert "Orbit proxy connection failed" in str(exc.value)
    assert "s3cret-pass" not in str(exc.value)


def test_existing_rest_403_still_classified(monkeypatch):
    monkeypatch.delenv("ORBIT_SOCKS5_PROXY", raising=False)
    response = Mock()
    response.status_code = 403
    response.raise_for_status.side_effect = requests.HTTPError(response=response)
    monkeypatch.setattr("parsers.orbit.proxy._post_once", lambda *a, **k: response)
    from parsers.orbit.access import OrbitAccessError

    with pytest.raises(OrbitAccessError) as exc:
        orbit_rest._download_page(0, [1])
    assert exc.value.http_status == 403
    assert exc.value.category == "auth_or_access_denied"

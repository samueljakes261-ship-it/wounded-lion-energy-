"""Orbit-only SOCKS5 proxy adapter.

Reads ORBIT_SOCKS5_PROXY for parsers.orbit REST/WebSocket clients.
Does not set HTTP_PROXY / HTTPS_PROXY / ALL_PROXY. Never logs
credentials or the authenticated proxy URL.
"""

from __future__ import annotations

import os
from urllib.parse import urlparse

import requests

_VALID_SCHEMES = {"socks5", "socks5h"}
_logged_mode = False


class OrbitProxyConfigError(ValueError):
    """ORBIT_SOCKS5_PROXY is set but not a usable socks5 URL."""


def configured_proxy_url() -> str | None:
    raw = (os.environ.get("ORBIT_SOCKS5_PROXY") or "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1].strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme not in _VALID_SCHEMES:
        raise OrbitProxyConfigError(
            "ORBIT_SOCKS5_PROXY must be socks5://HOST:PORT "
            "or socks5://USER:PASS@HOST:PORT"
        )
    if not parsed.hostname:
        raise OrbitProxyConfigError("ORBIT_SOCKS5_PROXY is missing a host")
    if parsed.port is None:
        raise OrbitProxyConfigError("ORBIT_SOCKS5_PROXY is missing a port")
    return raw


def redact_proxy_url(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.hostname or "invalid"
    port = parsed.port if parsed.port is not None else ""
    if parsed.username or parsed.password:
        return f"{parsed.scheme}://***@{host}:{port}"
    return f"{parsed.scheme}://{host}:{port}"


def _clean_env(name: str) -> str:
    raw = (os.environ.get(name) or "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1].strip()
    return raw


def proxy_urls() -> list[str]:
    """Proxies that can exit in a country CloudFront allows.

    ORBIT_SOCKS5_PROXY wins. The process proxy is the fallback the VPS
    already uses for other egress. Direct is not in this list: Orbit's
    CloudFront distribution rejects this server's country.
    """
    urls: list[str] = []
    socks = configured_proxy_url()
    if socks:
        urls.append(socks)
    for name in (
        "ALL_PROXY",
        "all_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
    ):
        raw = _clean_env(name)
        if raw and raw not in urls:
            urls.append(raw)
            break
    return urls


def log_acquisition_mode() -> None:
    global _logged_mode
    if _logged_mode:
        return
    _logged_mode = True
    urls = proxy_urls()
    if not urls:
        print("[ORBIT] Orbit acquisition using direct connection")
        return
    if configured_proxy_url():
        print("[ORBIT] Orbit acquisition using SOCKS5 proxy")
        return
    print("[ORBIT] Orbit acquisition using the process proxy")


def is_country_block(status_code: int, body: str) -> bool:
    """CloudFront's country block. It is not an expired Orbit session."""
    if status_code != 403 or not isinstance(body, str):
        return False
    sample = body[:1200].lower()
    return "block access from your country" in sample


def requests_proxies() -> dict[str, str] | None:
    url = configured_proxy_url()
    log_acquisition_mode()
    if url is None:
        return None
    return {"http": url, "https": url}


def _post_once(url, *, json, headers, timeout, proxies):
    """One POST that cannot inherit HTTP_PROXY from the process."""
    session = requests.Session()
    session.trust_env = False
    kwargs = {"json": json, "headers": headers, "timeout": timeout}
    if proxies is not None:
        kwargs["proxies"] = proxies
    try:
        return session.post(url, **kwargs)
    finally:
        session.close()


def post_json(url, *, json, headers, timeout):
    """POST an Orbit catalogue request.

    A direct connection from this server is rejected by CloudFront's
    country rule. Try each configured proxy first. A dead proxy, or a
    proxy whose exit is itself country-blocked, does not hide the next
    proxy. Direct is only used when no proxy is configured.
    """
    log_acquisition_mode()
    last_response = None
    for proxy in proxy_urls():
        try:
            response = _post_once(
                url,
                json=json,
                headers=headers,
                timeout=timeout,
                proxies={"http": proxy, "https": proxy},
            )
        except requests.RequestException as exc:
            print(f"[ORBIT] proxy request failed ({type(exc).__name__})")
            continue
        if is_country_block(response.status_code, getattr(response, "text", "") or ""):
            print("[ORBIT] proxy exit is blocked by CloudFront country rules")
            last_response = response
            continue
        return response
    if proxy_urls():
        if last_response is not None:
            return last_response
        raise requests.ConnectionError("Orbit proxy connection failed")
    return _post_once(
        url,
        json=json,
        headers=headers,
        timeout=timeout,
        proxies=None,
    )


def reached_http_response(exc: BaseException) -> bool:
    """True when the failure is an HTTP answer, not a dead connection."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return True
    response = getattr(exc, "response", None)
    return isinstance(getattr(response, "status_code", None), int)


def reraise_proxy_connect_failure(exc: BaseException) -> None:
    """If *exc* is a SOCKS/proxy transport failure, log and re-raise clearly."""
    proxy_types: tuple[type[BaseException], ...] = ()
    try:
        from websockets.exceptions import ProxyError as WsProxyError
        proxy_types += (WsProxyError,)
    except ImportError:
        pass
    try:
        from python_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError
        proxy_types += (ProxyError, ProxyConnectionError, ProxyTimeoutError)
    except ImportError:
        pass
    missing_socks = isinstance(exc, ImportError) and "python-socks" in str(exc)
    if missing_socks or (proxy_types and isinstance(exc, proxy_types)):
        print(
            "[ORBIT] Orbit SOCKS5 proxy connection failed "
            f"({type(exc).__name__})"
        )
        raise ConnectionError("Orbit SOCKS5 proxy connection failed") from exc

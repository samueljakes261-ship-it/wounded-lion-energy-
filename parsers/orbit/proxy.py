"""Orbit-only SOCKS5 proxy adapter.

Reads ORBIT_SOCKS5_PROXY for parsers.orbit REST/WebSocket clients.
Does not set HTTP_PROXY / HTTPS_PROXY / ALL_PROXY. Never logs
credentials or the authenticated proxy URL.
"""

from __future__ import annotations

import os
from pathlib import Path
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


def _env_file_paths() -> list[Path]:
    root = Path(__file__).resolve().parents[2]
    return [root / ".env", root / ".env.local"]


def _load_proxy_env() -> None:
    """Read proxy lines from the repo .env.

    systemd often starts the engine without exporting `.env`. A blank
    process variable must not hide the value in that file. Existing
    non-empty process values win, so an EnvironmentFile is left alone.
    Only proxy keys are copied. Values are never logged.
    """
    try:
        from dotenv import dotenv_values
    except ImportError:
        return
    for path in _env_file_paths():
        if not path.is_file():
            continue
        values = dotenv_values(path)
        if not isinstance(values, dict):
            continue
        for key, value in values.items():
            if not key or not value:
                continue
            if "PROXY" not in key.upper():
                continue
            if (os.environ.get(key) or "").strip():
                continue
            os.environ[key] = value


_PREFERRED_PROXY_KEYS = (
    "ORBIT_SOCKS5_PROXY",
    "ORBIT_PROXY",
)
_PROCESS_PROXY_KEYS = (
    "ALL_PROXY",
    "all_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
)
_IGNORED_PROXY_KEYS = {"NO_PROXY", "GRPC_PROXY"}


def _append_proxy(urls: list[str], raw: str) -> None:
    if raw and "://" in raw and raw not in urls:
        urls.append(raw)


def proxy_urls() -> list[str]:
    """Proxies that can exit in a country CloudFront allows.

    The repo .env is loaded first. ORBIT_SOCKS5_PROXY and ORBIT_PROXY
    come before the process HTTP proxy. Any other URL-shaped *_PROXY
    value is tried after those. Direct is not in this list.
    """
    _load_proxy_env()
    urls: list[str] = []
    for key in _PREFERRED_PROXY_KEYS:
        _append_proxy(urls, _clean_env(key))
    for name in _PROCESS_PROXY_KEYS:
        raw = _clean_env(name)
        if raw and raw not in urls:
            _append_proxy(urls, raw)
            break
    known = {key.upper() for key in _PREFERRED_PROXY_KEYS + _PROCESS_PROXY_KEYS}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in known or upper in _IGNORED_PROXY_KEYS:
            continue
        if "PROXY" not in upper or not isinstance(value, str):
            continue
        _append_proxy(urls, _clean_env(key))
    return urls


def python_socks_url(url: str) -> str:
    """Scheme python-socks can dial.

    socks5h is remote DNS. python-socks rejects that scheme and already
    resolves SOCKS5 names on the proxy, which is what reaches Orbit.
    """
    if url.startswith("socks5h://"):
        return "socks5://" + url[len("socks5h://"):]
    if url.startswith("socks4a://"):
        return "socks4://" + url[len("socks4a://"):]
    return url


def _safe_failure(exc: BaseException) -> str:
    """Exception type only, unless the text cannot contain a proxy URL."""
    name = type(exc).__name__
    text = str(exc).strip()
    if not text or text == name:
        return name
    if "://" in text or "@" in text or len(text) > 80:
        return name
    return text


def log_acquisition_mode() -> None:
    global _logged_mode
    if _logged_mode:
        return
    _logged_mode = True
    urls = proxy_urls()
    if not urls:
        print("[ORBIT] Orbit acquisition using direct connection; no proxy is set")
        return
    scheme = urls[0].split(":", 1)[0] or "unknown"
    print(f"[ORBIT] Orbit acquisition using proxy scheme {scheme}")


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


def _post_through_requests(url, *, json, headers, timeout, proxies):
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


def _post_through_python_socks(url, *, json, headers, timeout, proxy_url):
    """POST through python-socks so the proxy resolves Orbit's name.

    requests plus PySocks resolves a socks5 destination on this machine.
    That lookup never reaches the proxy that can open Orbit.
    """
    import http.client
    import json as jsonlib
    import ssl
    from urllib.parse import urlsplit

    from python_socks.sync import Proxy

    parts = urlsplit(url)
    host = parts.hostname
    if not host:
        raise requests.ConnectionError("InvalidURL")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path += f"?{parts.query}"
    body = jsonlib.dumps(json).encode("utf-8")
    request_headers = {str(key): str(value) for key, value in headers.items()}
    request_headers["Content-Length"] = str(len(body))
    request_headers.setdefault("Connection", "close")
    sock = None
    try:
        sock = Proxy.from_url(python_socks_url(proxy_url)).connect(
            host,
            port,
            timeout=timeout,
        )
        sock.settimeout(timeout)
        if parts.scheme == "https":
            sock = ssl.create_default_context().wrap_socket(
                sock,
                server_hostname=host,
            )
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.sock = sock
        conn.request("POST", path, body=body, headers=request_headers)
        remote = conn.getresponse()
        payload = remote.read()
        response = requests.Response()
        response.status_code = remote.status
        response.reason = remote.reason
        response.url = url
        response._content = payload
        response.headers = requests.structures.CaseInsensitiveDict(remote.getheaders())
        response.encoding = remote.headers.get_content_charset() or "utf-8"
        conn.close()
        sock = None
        return response
    except ImportError:
        raise
    except requests.RequestException:
        raise
    except Exception as exc:
        raise requests.ConnectionError(_safe_failure(exc)) from exc
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def _post_once(url, *, json, headers, timeout, proxies):
    proxy_url = None
    if isinstance(proxies, dict):
        proxy_url = proxies.get("https") or proxies.get("http")
    scheme = proxy_url.split(":", 1)[0].lower() if proxy_url else ""
    if scheme in {"socks5", "socks5h", "socks4", "socks4a", "http"}:
        try:
            return _post_through_python_socks(
                url,
                json=json,
                headers=headers,
                timeout=timeout,
                proxy_url=proxy_url,
            )
        except ImportError:
            pass
    return _post_through_requests(
        url,
        json=json,
        headers=headers,
        timeout=timeout,
        proxies=proxies,
    )


def post_json(url, *, json, headers, timeout):
    """POST an Orbit catalogue request.

    A direct connection from this server is rejected by CloudFront's
    country rule. Try each configured proxy first. A dead proxy, or a
    proxy whose exit is itself country-blocked, does not hide the next
    proxy. Direct is only used when no proxy is configured.
    """
    log_acquisition_mode()
    last_response = None
    last_failure = "RequestException"
    configured = proxy_urls()
    for proxy in configured:
        try:
            response = _post_once(
                url,
                json=json,
                headers=headers,
                timeout=timeout,
                proxies={"http": proxy, "https": proxy},
            )
        except requests.RequestException as exc:
            last_failure = _safe_failure(exc)
            print(f"[ORBIT] proxy request failed ({last_failure})")
            continue
        if is_country_block(response.status_code, getattr(response, "text", "") or ""):
            print("[ORBIT] proxy exit is blocked by CloudFront country rules")
            last_response = response
            continue
        return response
    if configured:
        if last_response is not None:
            return last_response
        raise requests.ConnectionError(
            f"Orbit proxy connection failed ({last_failure})"
        )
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

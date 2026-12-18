"""HTTP for the public readonly exchange endpoints.

`_ak` is the site's application key, not a session cookie. It is read
from BETFAIR_EXCHANGE_APP_KEY or from `_ak=` in a page the site itself
returns. The value captured in one browser URL is not stored here.
"""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import requests

from parsers.betfair_exchange.constants import (
    BATCH_CONCURRENCY,
    BATCH_SIZE,
    HTTP_TIMEOUT_SECONDS,
    PAGE_URL,
    PRICE_HOST,
    app_key,
    exchange_proxy,
    route_name,
)
from parsers.betfair_exchange.urls import bymarket_url, facet_url, search_body

_AK = re.compile(r"_ak=([A-Za-z0-9]+)")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ro-RO,ro;q=0.9,en;q=0.8",
    "Origin": PRICE_HOST,
    "Referer": PAGE_URL,
}
PAGE_HEADERS = {**HEADERS, "Accept": "text/html,application/xhtml+xml"}


class FetchError(RuntimeError):
    def __init__(self, message: str, *, restricted: bool = False, status: int | None = None):
        super().__init__(message)
        self.restricted = restricted
        self.status = status


@dataclass
class PriceBatch:
    market_ids: list[str]
    body: dict | None = None
    error: str | None = None


def discover_app_key(page: str) -> str | None:
    match = _AK.search(page or "")
    return match.group(1) if match else None


def _chunks(ids: list[str], size: int):
    step = max(1, size)
    for offset in range(0, len(ids), step):
        yield ids[offset : offset + step]


class SharedTransport:
    """One session for the live and prematch engine lanes.

    When the direct page is restricted, the lane that recovers through
    Chrome replaces this session. The other lane's next poll uses it.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._inner = ExchangeTransport()

    def discover(self, *, in_play_only: bool) -> dict:
        return self._current().discover(in_play_only=in_play_only)

    def prices(self, market_ids: list[str]) -> list[PriceBatch]:
        return self._current().prices(market_ids)

    @property
    def route(self) -> str:
        return getattr(self._current(), "route", "direct")

    def replace(self, transport) -> None:
        with self._lock:
            self._inner = transport

    def _current(self):
        with self._lock:
            return self._inner


_engine_slot: SharedTransport | None = None
_engine_slot_lock = threading.Lock()


def engine_transport() -> SharedTransport:
    global _engine_slot
    with _engine_slot_lock:
        if _engine_slot is None:
            _engine_slot = SharedTransport()
        return _engine_slot


def reset_engine_transport() -> None:
    global _engine_slot
    with _engine_slot_lock:
        _engine_slot = None


class ExchangeTransport:
    def __init__(self, getter=None, poster=None, page_getter=None, route: str | None = None):
        self._getter = getter
        self._poster = poster
        self._page_getter = page_getter
        self._route_override = route
        self._key: str | None = None
        self._key_source = "unset"
        self.restricted = False
        self._http: requests.Session | None = None
        self._http_route: str | None = None
        self._http_proxy: str | None = None

    @property
    def route(self) -> str:
        return self._route_override or route_name()

    def http(self) -> requests.Session:
        """Direct session, unless BETFAIR_EXCHANGE_PROXY is set.

        trust_env is off, so HTTP_PROXY and other bookmakers' proxies
        are not borrowed and a configured proxy is not replaced by a
        direct retry.
        """
        proxy = exchange_proxy()
        route = "proxy" if proxy else "direct"
        if self._http is not None and self._http_route == route and self._http_proxy == proxy:
            return self._http
        session = requests.Session()
        session.trust_env = False
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        self._http = session
        self._http_route = route
        self._http_proxy = proxy
        return session

    def resolve_key(self, *, refresh: bool = False) -> str:
        # The HTML page is geo-restricted from the VPS (HTTP 403) before
        # any catalogue call. A configured key is the public `_ak` and
        # does not need that page. A key already read from a page is
        # kept when a later refresh is blocked.
        configured = app_key()
        if configured:
            self._key = configured
            self._key_source = "env"
            return configured
        if self._key and not refresh:
            return self._key
        try:
            text = self._read_page()
        except FetchError:
            if self._key:
                return self._key
            raise
        found = discover_app_key(text)
        if found:
            self._key = found
            self._key_source = "page"
            return found
        if self._key:
            return self._key
        self._key = None
        self._key_source = "missing"
        raise FetchError(
            "application key was not on the exchange page",
            restricted=self.restricted,
        )

    def discover(self, *, in_play_only: bool) -> dict:
        key = self.resolve_key(refresh=True)
        url = facet_url(key)
        body = search_body(in_play_only=in_play_only)
        if self._poster is not None:
            return self._poster(url, body)
        response = self.http().post(url, json=body, headers=HEADERS, timeout=HTTP_TIMEOUT_SECONDS)
        return _json_response(response)

    def prices(self, market_ids: list[str]) -> list[PriceBatch]:
        ordered = []
        seen = set()
        for market_id in market_ids:
            if market_id in seen:
                continue
            seen.add(market_id)
            ordered.append(market_id)
        if not ordered:
            return []
        key = self.resolve_key()
        batches = list(_chunks(ordered, BATCH_SIZE))
        workers = min(BATCH_CONCURRENCY, len(batches))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(lambda ids: self._one_batch(key, ids), batches))

    def _one_batch(self, key: str, market_ids: list[str]) -> PriceBatch:
        url = bymarket_url(key, market_ids)
        try:
            if self._getter is not None:
                body = self._getter(url)
            else:
                response = self.http().get(url, headers=HEADERS, timeout=HTTP_TIMEOUT_SECONDS)
                body = _json_response(response)
        except FetchError as exc:
            return PriceBatch(market_ids=market_ids, error=str(exc))
        except Exception as exc:
            return PriceBatch(market_ids=market_ids, error=type(exc).__name__)
        if not isinstance(body, dict):
            return PriceBatch(market_ids=market_ids, error="malformed JSON")
        return PriceBatch(market_ids=market_ids, body=body)

    def _read_page(self) -> str:
        if self._page_getter is not None:
            return self._page_getter(PAGE_URL)
        try:
            response = self.http().get(PAGE_URL, headers=PAGE_HEADERS, timeout=HTTP_TIMEOUT_SECONDS)
        except Exception as exc:
            raise FetchError(type(exc).__name__) from exc
        text = response.text or ""
        if response.status_code == 403 or "Restricted" in text[:4000]:
            self.restricted = True
            raise FetchError(
                f"exchange page HTTP {response.status_code}",
                restricted=True,
                status=response.status_code,
            )
        return text


def _json_response(response: requests.Response) -> dict:
    text = response.text or ""
    if response.status_code == 429:
        raise FetchError("rate limited", status=429)
    if response.status_code >= 400 or "Restricted" in text[:800]:
        raise FetchError(
            f"HTTP {response.status_code}",
            restricted=response.status_code == 403 or "Restricted" in text[:800],
            status=response.status_code,
        )
    try:
        body = response.json()
    except Exception as exc:
        raise FetchError("malformed JSON") from exc
    if not isinstance(body, dict):
        raise FetchError("malformed JSON")
    return body

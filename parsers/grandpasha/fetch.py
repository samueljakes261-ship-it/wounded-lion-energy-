"""GrandPasha payload acquisition over direct HTTP.

One persistent requests session. Requests are sent in bounded concurrent
batches. There is no Chrome, CDP, or browser fallback.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import requests

from parsers.grandpasha.constants import API_HOST, fetch_batch_size
from parsers.grandpasha.cycle import FetchResult
from parsers.grandpasha.schedule import log

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": API_HOST,
    "Referer": API_HOST + "/",
}


def _chunks(urls: list[str], size: int):
    step = max(1, size)
    for offset in range(0, len(urls), step):
        yield urls[offset : offset + step]


def _deduped(urls: list[str]) -> list[str]:
    seen = set()
    ordered = []
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        ordered.append(url)
    return ordered


class GrandpashaHttpTransport:
    """One requests session. Concurrent GETs stay inside the session."""

    def __init__(self, batch_size: int | None = None, getter=None):
        self.batch_size = batch_size or fetch_batch_size()
        self._getter = getter
        self._session = requests.Session()
        self._session.headers.update(HEADERS)

    def get_many(self, urls: list[str]) -> list[FetchResult]:
        ordered = _deduped(urls)
        if not ordered:
            return []
        results: dict[str, FetchResult] = {}
        with ThreadPoolExecutor(max_workers=self.batch_size) as pool:
            for chunk in _chunks(ordered, self.batch_size):
                futures = {pool.submit(self._get, url): url for url in chunk}
                for future in futures:
                    url = futures[future]
                    try:
                        results[url] = future.result()
                    except Exception as exc:
                        results[url] = FetchResult(
                            url=url, status=0, body="", error=type(exc).__name__
                        )
        return [results[url] for url in urls]

    def _get(self, url: str) -> FetchResult:
        if self._getter is not None:
            return self._getter(url)
        try:
            response = self._session.get(url, timeout=20)
        except requests.RequestException as exc:
            log("FETCH", f"http error {type(exc).__name__}")
            return FetchResult(url=url, status=0, body="", error=type(exc).__name__)
        body = response.text or ""
        return FetchResult(
            url=url,
            status=response.status_code,
            body=body,
            error=None if response.ok else f"HTTP {response.status_code}",
        )

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass


class GrandpashaTransport:
    """Direct HTTP only. No CDP fallback."""

    def __init__(self, http=None, batch_size: int | None = None):
        self._http = http or GrandpashaHttpTransport(batch_size=batch_size)

    def get_many(self, urls: list[str]) -> list[FetchResult]:
        return self._http.get_many(urls)

    def close(self) -> None:
        self._http.close()

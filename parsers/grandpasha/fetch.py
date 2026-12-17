"""GrandPasha payload acquisition, matching BetKanyon's shape.

Direct HTTP with a persistent session comes first. If Cloudflare
returns a challenge, the lane attaches to a GrandPasha page that is
already open in Chrome and relays fetches from that page. It does not
open a tab. Requests are sent in bounded concurrent batches.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import requests

from parsers.grandpasha.constants import API_HOST, cdp_url, fetch_batch_size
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

_BATCH_JS = """
async (urls) => {
  const timeoutMs = 8000;
  return Promise.all(urls.map(async (url) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(url, {
        method: "GET",
        credentials: "include",
        signal: controller.signal,
        headers: { "Accept": "application/json, text/plain, */*" }
      });
      const body = await response.text();
      return { url, status: response.status, body, error: null };
    } catch (err) {
      return { url, status: 0, body: "", error: String((err && err.message) || err) };
    } finally {
      clearTimeout(timer);
    }
  }));
}
"""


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


def _cloudflare(status: int, body: str) -> bool:
    head = (body or "").lstrip()[:800].lower()
    challenge = (
        "just a moment" in head
        or "cf-browser-verification" in head
        or "challenge-platform" in head
        or ("cloudflare" in head and "<html" in head)
    )
    return challenge and status in {0, 200, 403, 429, 503}


class GrandpashaHttpTransport:
    """One requests session. Concurrent GETs stay inside this lane."""

    def __init__(self, batch_size: int | None = None, getter=None):
        self.batch_size = fetch_batch_size() if batch_size is None else batch_size
        self.cloudflare_blocked = False
        self._getter = getter

    def get_many(self, urls: list[str]) -> list[FetchResult]:
        ordered = _deduped(list(urls))
        by_url: dict[str, FetchResult] = {}
        for chunk in _chunks(ordered, self.batch_size):
            if self.cloudflare_blocked:
                for url in chunk:
                    by_url[url] = FetchResult(url=url, error="cloudflare challenge")
                continue
            workers = min(self.batch_size, len(chunk))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                rows = list(pool.map(self._get, chunk))
            for row in rows:
                by_url[row.url] = row
        return [by_url[url] for url in urls]

    def _get(self, url: str) -> FetchResult:
        if self._getter is not None:
            return self._getter(url)
        try:
            response = requests.get(url, headers=HEADERS, timeout=20)
        except Exception as exc:
            return FetchResult(url=url, error=type(exc).__name__)
        body = response.text or ""
        if _cloudflare(response.status_code, body):
            self.cloudflare_blocked = True
            return FetchResult(
                url=url,
                status=response.status_code,
                body=body[:200],
                error="cloudflare challenge",
            )
        if response.status_code >= 400:
            return FetchResult(
                url=url,
                status=response.status_code,
                error=f"HTTP {response.status_code}",
            )
        return FetchResult(url=url, status=response.status_code, body=body)

    def close(self) -> None:
        return None


class GrandpashaCdpTransport:
    """In-page fetch on a GrandPasha page the operator already opened."""

    def __init__(self, batch_size: int | None = None, endpoint: str | None = None):
        self.batch_size = fetch_batch_size() if batch_size is None else batch_size
        self.endpoint = endpoint or cdp_url()
        self._playwright = None
        self._target = None

    def get_many(self, urls: list[str]) -> list[FetchResult]:
        ordered = _deduped(list(urls))
        by_url: dict[str, FetchResult] = {}
        target = self._ensure()
        if target is None:
            return [
                FetchResult(
                    url=url,
                    error="no existing GrandPasha page; a tab was not opened",
                )
                for url in urls
            ]
        for chunk in _chunks(ordered, self.batch_size):
            try:
                rows = target.evaluate(_BATCH_JS, chunk) or []
            except Exception as exc:
                self._drop()
                for url in chunk:
                    by_url[url] = FetchResult(url=url, error=type(exc).__name__)
                continue
            for row in rows:
                by_url[row.get("url")] = FetchResult(
                    url=row.get("url") or "",
                    status=int(row.get("status") or 0),
                    body=row.get("body") or "",
                    error=row.get("error"),
                )
        return [
            by_url.get(url) or FetchResult(url=url, error="missing response")
            for url in urls
        ]

    def _ensure(self):
        if self._target is not None:
            return self._target
        try:
            from engine.sync_playwright_thread import start_sync_playwright

            playwright = start_sync_playwright()
            browser = playwright.chromium.connect_over_cdp(self.endpoint)
        except Exception as exc:
            log("FETCH", f"browser not connected ({type(exc).__name__})")
            return None
        self._playwright = playwright
        target = _existing_grandpasha_target(browser)
        if target is None:
            log("FETCH", "no existing GrandPasha page; not opening a tab")
            self.close()
            return None
        self._target = target
        log("FETCH", "using existing GrandPasha page")
        return target

    def _drop(self) -> None:
        self._target = None
        self.close()

    def close(self) -> None:
        self._target = None
        playwright = self._playwright
        self._playwright = None
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass


def _existing_grandpasha_target(browser):
    for context in browser.contexts:
        for page in context.pages:
            if "grndspr2.com" in (page.url or ""):
                return page
            for frame in page.frames:
                if "grndspr2.com" in (frame.url or ""):
                    return frame
    return None


class GrandpashaTransport:
    """HTTP, then the existing Chrome page when Cloudflare blocks HTTP."""

    def __init__(self, http=None, batch_size: int | None = None):
        self._mode = os.getenv("GRANDPASHA_FETCH", "auto").strip().lower()
        self._http = http or GrandpashaHttpTransport(batch_size=batch_size)
        self._cdp = None

    def get_many(self, urls: list[str]) -> list[FetchResult]:
        if self._cdp is not None or self._mode in {"cdp", "chrome", "local"}:
            return self._ensure_cdp().get_many(urls)
        rows = self._http.get_many(urls)
        if self._http.cloudflare_blocked and self._mode in {"auto", ""}:
            log("FETCH", "Cloudflare blocked direct HTTP; using the existing Chrome page")
            return self._ensure_cdp().get_many(urls)
        return rows

    def _ensure_cdp(self) -> GrandpashaCdpTransport:
        if self._cdp is None:
            self._cdp = GrandpashaCdpTransport(batch_size=self._http.batch_size)
        return self._cdp

    def close(self) -> None:
        self._http.close()
        if self._cdp is not None:
            self._cdp.close()
            self._cdp = None

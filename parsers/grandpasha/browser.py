"""In-page GrandPasha fetches on a dedicated Chrome tab.

Each lane connects on its own Playwright client and opens its own tab.
The tab is closed on shutdown. The operator's Chrome is not closed,
and another lane's tab is not used, so a slow prematch navigation
cannot sit on the live request.
"""

from __future__ import annotations

from parsers.grandpasha.constants import cdp_url
from parsers.grandpasha.cycle import FetchResult
from parsers.grandpasha.schedule import log

_FETCH_JS = """
async (urls) => {
  const timeoutMs = 8000;
  const rows = await Promise.all(urls.map(async (url) => {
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
      return {
        url,
        status: 0,
        body: "",
        error: String((err && err.message) || err)
      };
    } finally {
      clearTimeout(timer);
    }
  }));
  return rows;
}
"""


class GrandpashaBrowser:
    def __init__(self, lane: str, page_url: str):
        self.lane = lane
        self.page_url = page_url
        self._playwright = None
        self._page = None
        self._opened = False
        self.observed: list[str] = []

    def get_many(self, urls: list[str]) -> list[FetchResult]:
        frame = self._ensure()
        if frame is None:
            return [
                FetchResult(url=url, error="browser session is not ready")
                for url in urls
            ]
        try:
            rows = frame.evaluate(_FETCH_JS, list(urls))
        except Exception as exc:
            self._drop()
            reason = f"{type(exc).__name__}"
            log(self.lane, f"browser fetch failed ({reason})")
            return [FetchResult(url=url, error=reason) for url in urls]
        by_url = {row.get("url"): row for row in rows or []}
        results = []
        for url in urls:
            row = by_url.get(url) or {}
            results.append(
                FetchResult(
                    url=url,
                    status=int(row.get("status") or 0),
                    body=row.get("body") or "",
                    error=row.get("error"),
                )
            )
        return results

    def close(self) -> None:
        page = self._page
        playwright = self._playwright
        self._page = None
        self._playwright = None
        if page is not None and self._opened:
            try:
                page.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass
        log(self.lane, "browser disconnected; Chrome left open")

    def _ensure(self):
        if self._page is not None:
            return self._target()
        try:
            from engine.sync_playwright_thread import start_sync_playwright

            playwright = start_sync_playwright()
            browser = playwright.chromium.connect_over_cdp(cdp_url())
        except Exception as exc:
            log(self.lane, f"browser not connected ({type(exc).__name__})")
            return None
        self._playwright = playwright
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
        self._page = page
        self._opened = True
        page.on("request", self._remember)
        try:
            page.goto(self.page_url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            log(self.lane, f"page open failed ({type(exc).__name__})")
            self._drop()
            return None
        target = self._target()
        log(
            self.lane,
            f"browser ready page_opened=yes observed_requests={len(self.observed)}",
        )
        return target

    def _target(self):
        page = self._page
        if page is None:
            return None
        for frame in page.frames:
            if "grndspr2.com" in (frame.url or ""):
                return frame
        return page

    def _remember(self, request) -> None:
        url = request.url or ""
        if "grndspr2.com" in url and url not in self.observed:
            self.observed.append(url)

    def _drop(self) -> None:
        self.close()
        self.observed = []

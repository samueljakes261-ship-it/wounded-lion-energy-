"""Read Betfair through the Kolay90 Chrome already on this PC.

The collector attaches to 127.0.0.1:9222. It reuses a Betfair tab when
one is open and otherwise opens one tab in that same Chrome. Kolay90
tabs stay open, and Chrome is not closed.
"""

from __future__ import annotations

import queue
import threading
from urllib.parse import urlsplit

from parsers.betfair_exchange.constants import PAGE_URL
from parsers.betfair_exchange.fetch import ExchangeTransport, FetchError, discover_app_key

_FETCH = """
async ({url, method, body}) => {
  const response = await fetch(url, {
    method,
    credentials: "include",
    headers: {
      "Accept": "application/json, text/plain, */*",
      "Content-Type": "application/json"
    },
    body: body == null ? undefined : JSON.stringify(body)
  });
  return {status: response.status, text: await response.text()};
}
"""


_API_HOSTS = {"ero.betfair.ro", "scan-inbf.betfair.ro"}


def betfair_host(url: str) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    return host == "betfair.ro" or host.endswith(".betfair.ro")


def on_exchange_site(url: str) -> bool:
    parsed = urlsplit(url or "")
    host = (parsed.hostname or "").lower()
    if host in _API_HOSTS:
        return False
    return betfair_host(url) and "/exchange/" in (parsed.path or "")


def service_missing(html: str) -> bool:
    text = html or ""
    return "Service not Found" in text or "did not correspond to a service" in text


def pick_betfair_page(pages):
    for page in pages:
        if betfair_host(getattr(page, "url", "") or ""):
            return page
    return None


def interpret_fetch(result) -> dict:
    if not isinstance(result, dict):
        raise FetchError("Kolay90 Chrome returned no Betfair body")
    status = result.get("status")
    text = result.get("text") or ""
    if service_missing(text):
        target = result.get("url") or "the Betfair request"
        raise FetchError(f"Betfair returned Service not Found for {target}")
    restricted = status == 403 or "Restricted" in text[:4000]
    if status == 429:
        raise FetchError("rate limited", status=429)
    if isinstance(status, int) and status >= 400 or restricted:
        raise FetchError(
            f"HTTP {status}",
            restricted=restricted,
            status=status if isinstance(status, int) else None,
        )
    import json

    try:
        body = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FetchError("malformed JSON") from exc
    if not isinstance(body, dict):
        raise FetchError("malformed JSON")
    return body


class ChromeSession:
    """One Betfair tab inside the already-running Kolay90 Chrome."""

    def __init__(self, pages=None, opener=None):
        self._pages = pages
        self._opener = opener
        self._page = None
        self._seen: str | None = None
        self._connected = False

    def connect(self) -> None:
        if self._pages is None:
            from parsers.kolay90_prematch.cdp import connect_existing_chrome, list_pages

            _playwright, browser = connect_existing_chrome()
            self._pages = [row["page"] for row in list_pages(browser)]
            self._opener = browser.contexts[0].new_page if browser.contexts else None
        self._page = pick_betfair_page(self._pages or [])
        if self._page is None:
            if self._opener is None:
                raise FetchError("Kolay90 Chrome has no tab to open Betfair in")
            self._page = self._opener()
        self._page.on("request", self._capture)
        self._connected = True

    def _capture(self, request) -> None:
        found = discover_app_key(getattr(request, "url", "") or "")
        if found:
            self._seen = found

    def _scan(self) -> str | None:
        if self._seen:
            return self._seen
        page = self._page
        found = discover_app_key(getattr(page, "url", "") or "")
        if found:
            self._seen = found
            return found
        try:
            entries = page.evaluate(
                "() => performance.getEntries().map((entry) => entry.name).join('\\n')"
            )
        except Exception:
            entries = ""
        found = discover_app_key(entries or "")
        if not found:
            found = discover_app_key(self._html()[:200000])
        if found:
            self._seen = found
        return found

    def _html(self) -> str:
        try:
            return self._page.content() or ""
        except Exception:
            return ""

    def _open_exchange(self) -> None:
        print(f"[BETFAIR LOCAL] Opening {PAGE_URL} in Kolay90 Chrome", flush=True)
        self._page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=45000)

    def app_key(self) -> str:
        if not self._connected:
            self.connect()
        current = getattr(self._page, "url", "") or ""
        # A tab already showing Service not Found is not a usable exchange
        # page, even when its path contains /exchange/.
        if on_exchange_site(current) and not service_missing(self._html()):
            found = self._scan()
            if found:
                return found
        self._open_exchange()
        for _ in range(40):
            found = self._scan()
            if found:
                return found
            html = self._html()
            if service_missing(html):
                current = getattr(self._page, "url", "") or PAGE_URL
                raise FetchError(f"Betfair returned Service not Found for {current}")
            if "Restricted" in html:
                raise FetchError("exchange page restricted", restricted=True, status=403)
            self._page.wait_for_timeout(500)
        raise FetchError("application key was not on the exchange page")

    def fetch_json(self, method: str, url: str, body) -> dict:
        if not self._connected:
            self.connect()
        self.app_key()
        result = self._page.evaluate(_FETCH, {"url": url, "method": method, "body": body})
        if isinstance(result, dict):
            result = {**result, "url": url}
        return interpret_fetch(result)


class ChromeBridge:
    """Playwright stays on one thread. Live and prematch wait their turn."""

    def __init__(self):
        self._jobs: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._error: str | None = None
        self.route = "kolay90-chrome"
        self._thread = threading.Thread(target=self._loop, name="betfair-chrome", daemon=True)

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(40)
        if self._error:
            raise FetchError(self._error)

    def stop(self) -> None:
        self._jobs.put(None)
        self._thread.join(timeout=5)

    def call(self, func):
        done = {"event": threading.Event()}
        self._jobs.put((func, done))
        if not done["event"].wait(40):
            raise FetchError("Kolay90 Chrome did not answer")
        if "error" in done:
            raise done["error"]
        return done.get("value")

    def transport(self) -> ExchangeTransport:
        return ExchangeTransport(
            getter=lambda url: self.call(lambda session: session.fetch_json("GET", url, None)),
            poster=lambda url, body: self.call(lambda session: session.fetch_json("POST", url, body)),
            page_getter=lambda _url: f"?_ak={self.call(lambda session: session.app_key())}",
            route=self.route,
        )

    def _loop(self) -> None:
        try:
            session = ChromeSession()
            session.connect()
        except Exception as exc:
            self._error = str(exc)
            self._ready.set()
            return
        self._ready.set()
        while True:
            job = self._jobs.get()
            if job is None:
                return
            func, done = job
            try:
                done["value"] = func(session)
            except Exception as exc:
                done["error"] = exc
            finally:
                done["event"].set()

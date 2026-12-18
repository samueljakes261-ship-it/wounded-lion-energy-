"""Read Betfair through the Kolay90 Chrome already on this PC.

The collector attaches to 127.0.0.1:9222. It reuses a Betfair tab when
one is open and otherwise opens one tab in that same Chrome. Kolay90
tabs stay open, and Chrome is not closed.
"""

from __future__ import annotations

import gzip
import json
import queue
import threading
from urllib.parse import urlsplit

from parsers.betfair_exchange.constants import PAGE_URL
from parsers.betfair_exchange.fetch import ExchangeTransport, FetchError, discover_app_key

_FETCH = """
async ({url, method, body, headers}) => {
  const response = await fetch(url, {
    method,
    credentials: "include",
    headers: headers || {},
    body: body == null ? undefined : JSON.stringify(body)
  });
  return {status: response.status, text: await response.text()};
}
"""

# Content-Type is set once below. Copying the page's content-type as well
# makes Chrome send two, and Betfair answers 415 DSC-0011.
_HEADER_KEEP = {"x-application", "accept-language"}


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


def request_headers(extra, *, method: str) -> dict:
    """One header name, one value. GET does not send a content type."""
    merged: dict[str, str] = {}
    for key, value in (extra or {}).items():
        name = str(key).lower()
        if name in {"content-type", "accept", "cookie", "host"} or not value:
            continue
        merged[name] = str(value)
    merged["accept"] = "application/json, text/plain, */*"
    if method != "GET":
        merged["content-type"] = "application/json"
    return merged


def request_post_text(request) -> str | None:
    """JSON text from a search body. Betfair gzips it, and Playwright's
    text view then raises UnicodeDecodeError inside the event listener.
    """
    raw = None
    try:
        raw = request.post_data_buffer
    except Exception:
        raw = None
    if isinstance(raw, (bytes, bytearray)) and raw:
        if bytes(raw[:2]) == b"\x1f\x8b":
            try:
                raw = gzip.decompress(bytes(raw))
            except Exception:
                return None
        try:
            text = bytes(raw).decode("utf-8")
        except Exception:
            return None
        return text or None
    try:
        text = request.post_data
    except Exception:
        return None
    return text or None


def kept_headers(headers) -> dict:
    if not isinstance(headers, dict):
        return {}
    kept = {}
    for key, value in headers.items():
        if str(key).lower() in _HEADER_KEEP and value:
            kept[str(key)] = str(value)
    return kept


def facet_request(template_url, template_body, fallback_url, fallback_body, *, in_play_only: bool):
    """Reuse the football page's own search, and only switch in-play."""
    if not template_body:
        return fallback_url, fallback_body
    try:
        body = json.loads(template_body) if isinstance(template_body, str) else json.loads(
            json.dumps(template_body)
        )
    except (TypeError, json.JSONDecodeError):
        return fallback_url, fallback_body
    if not isinstance(body, dict):
        return fallback_url, fallback_body
    filt = body.get("filter")
    if not isinstance(filt, dict):
        filt = {}
        body["filter"] = filt
    filt["inPlayOnly"] = bool(in_play_only)
    return template_url or fallback_url, body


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
        detail = " ".join(text.split())[:160]
        message = f"HTTP {status}"
        if detail and not detail.startswith("<"):
            message = f"{message} {detail}"
        raise FetchError(
            message,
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
        self._facet_url: str | None = None
        self._facet_post: str | None = None
        self._facet_headers: dict = {}
        self._ignore_capture = False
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
        try:
            self._remember(request)
        except Exception:
            return

    def _remember(self, request) -> None:
        url = getattr(request, "url", "") or ""
        method = (getattr(request, "method", "") or "").upper()
        found = discover_app_key(url)
        if found:
            self._seen = found
        if self._ignore_capture:
            return
        post = request_post_text(request)
        if method == "POST" and "facet/v1/search" in url and post:
            self._facet_url = url.split("#", 1)[0]
            self._facet_post = post
            self._facet_headers = kept_headers(getattr(request, "headers", None))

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

    def _wait_for_page_search(self) -> None:
        if self._facet_post:
            return
        for _ in range(10):
            if self._facet_post:
                return
            self._page.wait_for_timeout(500)

    def fetch_json(self, method: str, url: str, body) -> dict:
        if not self._connected:
            self.connect()
        key = self.app_key()
        extra = {"X-Application": key}
        send_body = body
        if method == "POST" and "facet/v1/search" in url:
            self._wait_for_page_search()
            url, send_body = facet_request(
                self._facet_url,
                self._facet_post,
                url,
                body,
                in_play_only=bool((body or {}).get("filter", {}).get("inPlayOnly")),
            )
            extra.update(self._facet_headers)
            extra["X-Application"] = key
        headers = request_headers(extra, method=method)
        self._ignore_capture = True
        try:
            result = self._page.evaluate(
                _FETCH,
                {"url": url, "method": method, "body": send_body, "headers": headers},
            )
        finally:
            self._ignore_capture = False
        if isinstance(result, dict):
            result = {**result, "url": url}
        return interpret_fetch(result)


_shared_bridge = None
_shared_lock = threading.Lock()
_shared_failed = False


def shared_chrome_transport():
    """One Chrome session for both exchange lanes. None when Chrome is down."""
    global _shared_bridge, _shared_failed
    with _shared_lock:
        if _shared_failed:
            return None
        if _shared_bridge is None:
            bridge = ChromeBridge()
            try:
                bridge.start()
            except Exception:
                _shared_failed = True
                raise
            _shared_bridge = bridge
        return _shared_bridge.transport()


def stop_shared_chrome() -> None:
    global _shared_bridge, _shared_failed
    with _shared_lock:
        bridge = _shared_bridge
        _shared_bridge = None
        _shared_failed = False
    if bridge is not None:
        bridge.stop()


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

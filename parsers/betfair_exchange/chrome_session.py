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

from parsers.betfair_exchange.constants import INPLAY_PAGE_URL, PAGE_URL, PREMATCH_PAGE_URLS
from parsers.betfair_exchange.fetch import ExchangeTransport, FetchError, discover_app_key
from parsers.betfair_exchange.urls import facet_url, search_body

_FETCH = """
async ({url, method, body, headers}) => {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 12000);
  try {
    const response = await fetch(url, {
      method,
      credentials: "include",
      headers: headers || {},
      body: body == null ? undefined : JSON.stringify(body),
      signal: controller.signal
    });
    return {status: response.status, text: await response.text()};
  } finally {
    clearTimeout(timer);
  }
}
"""

# Content-Type is set once below. Copying the page's content-type as well
# makes Chrome send two, and Betfair answers 415 DSC-0011.
_HEADER_KEEP = {"x-application", "accept-language"}


_API_HOSTS = {"ero.betfair.ro", "scan-inbf.betfair.ro"}


def betfair_host(url: str) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    return host == "betfair.ro" or host.endswith(".betfair.ro")


def _is_inplay_page(url: str) -> bool:
    text = (url or "").rstrip("/")
    return text == INPLAY_PAGE_URL.rstrip("/")


def _is_prematch_page(url: str) -> bool:
    if _is_inplay_page(url):
        return False
    text = (url or "").rstrip("/")
    return any(text == item.rstrip("/") or text.startswith(item.rstrip("/") + "/") for item in PREMATCH_PAGE_URLS)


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


def merge_facet_payloads(payloads: list[dict]) -> dict:
    """Combine catalogue responses. Later rows do not replace an earlier market."""
    markets: dict = {}
    events: dict = {}
    competitions: dict = {}
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        attachments = payload.get("attachments")
        if not isinstance(attachments, dict):
            continue
        for bucket, target in (
            ("markets", markets),
            ("events", events),
            ("competitions", competitions),
        ):
            rows = attachments.get(bucket)
            if isinstance(rows, dict):
                for key, value in rows.items():
                    target.setdefault(str(key), value)
    return {
        "attachments": {
            "markets": markets,
            "events": events,
            "competitions": competitions,
        }
    }


class ChromeSession:
    """Betfair tabs inside the already-running Kolay90 Chrome.

    Live uses the football page. Prematch also opens today, tomorrow and
    future so each page's own catalogue request is captured.
    """

    def __init__(self, pages=None, opener=None):
        self._pages = pages
        self._opener = opener
        self._page = None
        self._prematch_pages: list = []
        self._seen: str | None = None
        self._facet_url: str | None = None
        self._facet_post: str | None = None
        self._facet_headers: dict = {}
        self._live_template: dict | None = None
        self._facet_templates: list[dict] = []
        self._captured: list[dict] = []
        self._ignore_capture = False
        self._connected = False
        self._prematch_opened = False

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
            headers = kept_headers(getattr(request, "headers", None))
            page_url = ""
            try:
                page_url = request.frame.page.url or ""
            except Exception:
                page_url = ""
            entry = {
                "url": url.split("#", 1)[0],
                "post": post,
                "headers": headers,
                "page": page_url,
            }
            if _is_inplay_page(page_url):
                self._live_template = entry
                self._facet_url = entry["url"]
                self._facet_post = post
                self._facet_headers = headers
                return
            if _is_prematch_page(page_url):
                self._store_prematch_template(entry)
                return
            # Live only. A today/tomorrow/future search must not become the
            # in-play template: flipping inPlayOnly on those bodies returns nothing.
            self._facet_url = entry["url"]
            self._facet_post = post
            self._facet_headers = headers
            self._live_template = entry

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

    def _store_prematch_template(self, entry: dict) -> None:
        page = (entry.get("page") or "").rstrip("/")
        for index, existing in enumerate(self._facet_templates):
            if (existing.get("page") or "").rstrip("/") == page and page:
                self._facet_templates[index] = entry
                return
        if not any(item["post"] == entry["post"] for item in self._facet_templates):
            self._facet_templates.append(entry)

    def open_live_page(self) -> bool:
        """Open the football page that previously supplied the in-play search."""
        if not self._connected:
            self.connect()
        print(f"[BETFAIR LOCAL] Opening live page {PAGE_URL}", flush=True)
        try:
            with self._page.expect_response(
                lambda response: "facet/v1/search" in (getattr(response, "url", "") or ""),
                timeout=20000,
            ):
                self._page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            print(f"[BETFAIR LOCAL] Live page search was not captured ({exc})", flush=True)
            try:
                self._page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=45000)
            except Exception:
                return False
        return self._live_template is not None or self._facet_post is not None

    def _open_catalog_tab(self, url: str, *, capture_for_prematch: bool) -> None:
        page = self._opener()
        page.on("request", self._capture)
        print(f"[BETFAIR LOCAL] Opening {url} in Kolay90 Chrome", flush=True)
        try:
            with page.expect_response(
                lambda response: "facet/v1/search" in (getattr(response, "url", "") or ""),
                timeout=20000,
            ) as caught:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
            response = caught.value
            text_body = response.text() if hasattr(response, "text") else ""
            payload = json.loads(text_body) if text_body else None
            if isinstance(payload, dict) and capture_for_prematch:
                self._captured.append(payload)
            print(f"[BETFAIR LOCAL] Captured catalogue from {url}", flush=True)
        except Exception as exc:
            print(f"[BETFAIR LOCAL] {url} did not yield a catalogue ({exc})", flush=True)
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
            except Exception:
                pass
        if capture_for_prematch:
            self._prematch_pages.append(page)
        else:
            self._live_page = page
            self._page = page

    def open_prematch_tabs(self) -> int:
        """Open the four prematch pages in this Chrome and keep their searches."""
        if not self._connected:
            self.connect()
        if self._prematch_opened:
            return len(self._prematch_pages)
        if self._opener is None:
            raise FetchError("Kolay90 Chrome has no tab to open Betfair prematch in")
        opened = 0
        for url in PREMATCH_PAGE_URLS:
            page = self._opener()
            page.on("request", self._capture)
            print(f"[BETFAIR LOCAL] Opening {url} in Kolay90 Chrome", flush=True)
            try:
                with page.expect_response(
                    lambda response: "facet/v1/search" in (getattr(response, "url", "") or ""),
                    timeout=20000,
                ) as caught:
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                response = caught.value
                text_body = response.text() if hasattr(response, "text") else ""
                payload = json.loads(text_body) if text_body else None
                if isinstance(payload, dict):
                    self._captured.append(payload)
                    print(
                        f"[BETFAIR LOCAL] Captured catalogue from {url}",
                        flush=True,
                    )
            except Exception as exc:
                print(f"[BETFAIR LOCAL] {url} did not yield a catalogue ({exc})", flush=True)
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                except Exception:
                    pass
            self._prematch_pages.append(page)
            opened += 1
        self._open_catalog_tab(INPLAY_PAGE_URL, capture_for_prematch=False)
        self._prematch_opened = True
        return opened

    def _post_facet(self, page, url: str, body, headers: dict) -> dict:
        result = page.evaluate(
            _FETCH,
            {"url": url, "method": "POST", "body": body, "headers": headers},
        )
        return interpret_fetch(result)

    def _discover_prematch(self, key: str) -> dict:
        """Re-issue every captured page search and merge the catalogues."""
        self.open_prematch_tabs()
        payloads = list(self._captured)
        page = self._prematch_pages[0] if self._prematch_pages else self._page
        templates = list(self._facet_templates)
        if not templates and self._facet_post:
            templates = [
                {
                    "url": self._facet_url,
                    "post": self._facet_post,
                    "headers": self._facet_headers,
                }
            ]
        for template in templates:
            try:
                send = json.loads(template["post"])
            except (TypeError, json.JSONDecodeError):
                continue
            filt = send.get("filter")
            if isinstance(filt, dict):
                filt["inPlayOnly"] = False
            extra = dict(template.get("headers") or {})
            extra["X-Application"] = key
            headers = request_headers(extra, method="POST")
            try:
                payloads.append(self._post_facet(page, template["url"], send, headers))
            except Exception as exc:
                print(
                    f"[BETFAIR LOCAL] Prematch search failed ({exc})",
                    flush=True,
                )
        merged = merge_facet_payloads(payloads)
        markets = merged["attachments"]["markets"]
        print(
            f"[BETFAIR LOCAL] Prematch catalogue pages={len(self._prematch_pages)} "
            f"searches={len(templates)} markets={len(markets)}",
            flush=True,
        )
        return merged

    def fetch_json(self, method: str, url: str, body) -> dict:
        if not self._connected:
            self.connect()
        key = self.app_key()
        extra = {"X-Application": key}
        send_body = body
        prematch_search = (
            method == "POST"
            and "facet/v1/search" in url
            and not bool((body or {}).get("filter", {}).get("inPlayOnly"))
        )
        if prematch_search:
            return self._discover_prematch(key)
        if method == "POST" and "facet/v1/search" in url:
            if self._live_template is None:
                self._open_catalog_tab(INPLAY_PAGE_URL, capture_for_prematch=False)
            template = self._live_template or {}
            if template.get("post"):
                url = template["url"]
                try:
                    send_body = json.loads(template["post"])
                except (TypeError, json.JSONDecodeError):
                    send_body = search_body(in_play_only=True)
            else:
                url = template.get("url") or facet_url(key)
                send_body = search_body(in_play_only=True)
            extra.update(template.get("headers") or {})
            extra["X-Application"] = key
            print("[BETFAIR LOCAL] Live search from in-play tab", flush=True)
        headers = request_headers(extra, method=method)
        page = self._page
        if method == "POST" and "facet/v1/search" in url:
            page = getattr(self, "_live_page", None) or self._page
        self._ignore_capture = True
        try:
            result = page.evaluate(
                _FETCH,
                {"url": url, "method": method, "body": send_body, "headers": headers},
            )
        finally:
            self._ignore_capture = False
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

    def call(self, func, timeout: float = 25):
        done = {"event": threading.Event()}
        self._jobs.put((func, done))
        if not done["event"].wait(timeout):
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

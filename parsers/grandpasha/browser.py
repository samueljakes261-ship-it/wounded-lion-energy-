"""Two GrandPasha tabs in one browser, driven from one Playwright thread.

Live and prematch each have a page. Odds responses are queued and
decrypted off the Playwright thread so reading a body does not stall
the other tab. A dead tab is reopened on its own.
"""

from __future__ import annotations

import os
import queue
import threading
import time
import urllib.request
from urllib.parse import urlsplit

from parsers.grandpasha.constants import LIVE_PAGE, PREMATCH_PAGE, cdp_candidates, challenge_quiet
from parsers.grandpasha.decryptor import GrandpashaDecryptor
from parsers.grandpasha.intercept import consume_body, is_odds_request
from parsers.grandpasha.odds_book import OddsBook
from parsers.grandpasha.schedule import log

_PAGES = {"live": LIVE_PAGE, "prematch": PREMATCH_PAGE}
_RECOVER_GAP = 15.0

_SESSION = None
_SESSION_LOCK = threading.Lock()


def shared_session():
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            _SESSION = GrandpashaSession()
        return _SESSION


def active_session():
    """The running session, or None. Does not create one."""
    return _SESSION


def reset_shared_session() -> None:
    global _SESSION
    with _SESSION_LOCK:
        session = _SESSION
        _SESSION = None
    if session is not None:
        session.close()


class GrandpashaSession:
    def __init__(self, decryptor=None):
        self.decryptor = decryptor or GrandpashaDecryptor()
        self.books = {"live": OddsBook("live"), "prematch": OddsBook("prematch")}
        self.pages: dict = {}
        self.page_urls = {"live": "", "prematch": ""}
        self.last_navigation = {"live": None, "prematch": None}
        self.tab_status = {"live": "stopped", "prematch": "stopped"}
        self.tab_error = {"live": None, "prematch": None}
        self.challenge_since = {"live": None, "prematch": None}
        self.frame_hosts = {"live": [], "prematch": []}
        self._last_challenge_hit = {"live": 0.0, "prematch": 0.0}
        self._last_challenge_log = {"live": 0.0, "prematch": 0.0}
        self._seen_responses: set[int] = set()
        self._context_bound = False
        self.reconnects = {"live": 0, "prematch": 0}
        self._last_recover = {"live": 0.0, "prematch": 0.0}
        self._playwright = None
        self._browser = None
        self._context = None
        self._lock = threading.Lock()
        self._listeners: set[str] = set()
        self.cdp = ""
        self.seen_paths = {"live": [], "prematch": []}
        self._commands: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop_flag = False
        self._inbox: queue.Queue = queue.Queue(maxsize=64)
        self._processor_stop = threading.Event()
        self._processor = threading.Thread(
            target=self._process_inbox,
            name="grandpasha-decode",
            daemon=True,
        )
        self._processor.start()

    def book(self, feed: str) -> OddsBook:
        return self.books[feed]

    def ensure(self, timeout: float = 120) -> None:
        """Start the browser thread once. Callers never touch Playwright."""
        self._start_thread()
        if not self._ready.wait(timeout):
            log("BROWSER", "timed out waiting for the first navigation")

    def accept(self, feed: str, url: str, body: str) -> str:
        """Mode is the tab that saw the response, not a guess from the URL."""
        if feed not in self.books:
            return "ignored"
        if not is_odds_request(url):
            self.books[feed].note("unrelated")
            return "ignored"
        return consume_body(self.books[feed], body, self.decryptor, feed)

    def request_recover(self, feed: str) -> None:
        page = self.pages.get(feed)
        if self.tab_status.get(feed) in {"challenge", "booting"}:
            return
        if (
            self.tab_status.get(feed) == "open"
            and page is not None
            and not _closed(page)
        ):
            return
        now = time.time()
        if now - self._last_recover.get(feed, 0.0) < _RECOVER_GAP:
            return
        self._last_recover[feed] = now
        if self._thread_running():
            self._commands.put(("recover", feed))
            return
        self._recover_now(feed)

    def recover(self, feed: str) -> None:
        """Synchronous recover for tests. Production lanes enqueue instead."""
        if self._thread_running():
            self.request_recover(feed)
            return
        self._recover_now(feed)

    def status(self, feed: str) -> dict:
        card = self.books[feed].status()
        card["tab"] = self.tab_status.get(feed)
        card["page"] = self.page_urls.get(feed)
        card["last_navigation"] = self.last_navigation.get(feed)
        card["reconnect_count"] = self.reconnects.get(feed, 0)
        card["frames"] = ",".join(self.frame_hosts.get(feed) or [])
        if self.tab_error.get(feed) and not card.get("error"):
            card["error"] = self.tab_error[feed]
        return card

    def close_tab(self, feed: str) -> None:
        if self._thread_running():
            self._commands.put(("close", feed))
            return
        self._close_tab_now(feed)

    def close(self) -> None:
        self._stop_flag = True
        self._processor_stop.set()
        try:
            self._inbox.put_nowait(None)
        except queue.Full:
            pass
        try:
            self._commands.put(("stop", None))
        except Exception:
            pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=5)
        self._close_tab_now("live")
        self._close_tab_now("prematch")
        self._stop_browser()

    def _start_thread(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_flag = False
            self._ready.clear()
            self._thread = threading.Thread(
                target=self._browser_loop,
                name="grandpasha-browser",
                daemon=True,
            )
            self._thread.start()

    def _thread_running(self) -> bool:
        thread = self._thread
        return (
            thread is not None
            and thread.is_alive()
            and threading.current_thread() is not thread
        )

    def _browser_loop(self) -> None:
        try:
            self._launch()
            for feed in ("live", "prematch"):
                self._recover_now(feed)
        except Exception as exc:
            for feed in ("live", "prematch"):
                if self.tab_status.get(feed) != "open":
                    self.tab_status[feed] = "error"
                    self.tab_error[feed] = type(exc).__name__
            log("BROWSER", f"launch failed ({type(exc).__name__})")
        finally:
            self._ready.set()
        while not self._stop_flag:
            self._drain()
            if self._stop_flag:
                break
            self._watch_tabs()
            self._pump()
        self._stop_browser()

    def _drain(self) -> None:
        while True:
            try:
                command, feed = self._commands.get_nowait()
            except queue.Empty:
                return
            if command == "stop":
                self._stop_flag = True
                return
            if command == "close" and feed in _PAGES:
                self._close_tab_now(feed)
                if not self.pages:
                    self._stop_flag = True
                    return
            elif command == "recover" and feed in _PAGES:
                self._recover_now(feed)

    def _watch_tabs(self) -> None:
        for feed in ("live", "prematch"):
            if self.tab_status.get(feed) == "stopped":
                continue
            page = self.pages.get(feed)
            if self.tab_status.get(feed) == "challenge":
                self._poll_challenge(feed)
                continue
            if self.tab_status.get(feed) == "booting":
                self._poll_sportsbook(feed)
                continue
            healthy = (
                self.tab_status.get(feed) == "open"
                and page is not None
                and not _closed(page)
            )
            if healthy:
                continue
            now = time.time()
            if now - self._last_recover.get(feed, 0.0) < _RECOVER_GAP:
                continue
            self._last_recover[feed] = now
            self._recover_now(feed)

    def _pump(self) -> None:
        page = next(
            (item for item in self.pages.values() if item is not None and not _closed(item)),
            None,
        )
        if page is None:
            time.sleep(0.2)
            return
        try:
            page.wait_for_timeout(200)
        except Exception:
            time.sleep(0.2)

    def _process_inbox(self) -> None:
        while not self._processor_stop.is_set():
            try:
                item = self._inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                return
            feed, url, body = item
            try:
                self.accept(feed, url, body)
            except Exception as exc:
                book = self.books.get(feed)
                if book is not None:
                    book.note("failed", type(exc).__name__)
                log(str(feed).upper(), f"intercept failed ({type(exc).__name__})")

    def _recover_now(self, feed: str) -> None:
        page = self.pages.get(feed)
        if self.tab_status.get(feed) == "challenge":
            self._poll_challenge(feed)
            return
        if self.tab_status.get(feed) == "booting":
            self._poll_sportsbook(feed)
            return
        if page is not None and not _closed(page) and self.tab_status.get(feed) == "open":
            return
        self._last_recover[feed] = time.time()
        try:
            if _context_dead(self._context):
                self._stop_browser()
                self.pages.clear()
                self._listeners.clear()
                for other in _PAGES:
                    if other != feed and self.tab_status.get(other) == "open":
                        self.tab_status[other] = "error"
                        self.tab_error[other] = "browser disconnected"
                self._launch()
            self._ensure_tab(feed)
        except Exception as exc:
            self.tab_status[feed] = "error"
            self.tab_error[feed] = str(exc) or type(exc).__name__
            log(feed.upper(), f"recover failed ({type(exc).__name__}: {exc})")

    def _launch(self) -> None:
        if self._context is not None and not _context_dead(self._context):
            return
        from engine.sync_playwright_thread import start_sync_playwright

        endpoint = _first_listening(cdp_candidates())
        if not endpoint:
            tried = ", ".join(cdp_candidates())
            raise RuntimeError(f"no existing Chrome on {tried}")
        self.cdp = endpoint
        playwright = start_sync_playwright()
        self._playwright = playwright
        self._browser = playwright.chromium.connect_over_cdp(endpoint)
        self._context = (
            self._browser.contexts[0]
            if self._browser.contexts
            else self._browser.new_context()
        )
        self._bind_context()
        log("BROWSER", f"attached to existing Chrome {endpoint}")

    def _ensure_tab(self, feed: str) -> None:
        page = self.pages.get(feed)
        if page is not None and not _closed(page) and self.tab_status.get(feed) == "open":
            return
        if self.tab_status.get(feed) == "error":
            self.reconnects[feed] = self.reconnects.get(feed, 0) + 1
        if page is None or _closed(page):
            if self._context is None:
                self.tab_status[feed] = "error"
                self.tab_error[feed] = "no browser context"
                return
            page = self._reuse_page(feed)
            if page is None:
                try:
                    page = self._context.new_page()
                except Exception as exc:
                    self.tab_status[feed] = "error"
                    self.tab_error[feed] = type(exc).__name__
                    log(feed.upper(), f"tab open failed ({type(exc).__name__})")
                    return
            self._listeners.discard(feed)
        if feed not in self._listeners:
            # Registered before goto so the first odds response is not missed.
            page.on("response", lambda response, lane=feed: self._on_response(lane, response))
            self._listeners.add(feed)
        url = _PAGES[feed]
        self.tab_status[feed] = "opening"
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            self.tab_status[feed] = "error"
            self.tab_error[feed] = type(exc).__name__
            self.pages[feed] = page
            log(feed.upper(), f"navigation failed ({type(exc).__name__})")
            return
        self.pages[feed] = page
        self.page_urls[feed] = url
        self.last_navigation[feed] = time.time()
        if _is_challenge(page):
            self._mark_challenge(feed)
            return
        self.tab_status[feed] = "open"
        self.tab_error[feed] = None
        log(feed.upper(), f"tab open {url}")

    def _bind_context(self) -> None:
        if self._context_bound or self._context is None:
            return
        try:
            self._context.on("response", self._on_context_response)
            self._context_bound = True
        except Exception:
            self._context_bound = False

    def _on_context_response(self, response) -> None:
        feed = self._feed_for_response(response)
        if feed is not None:
            self._on_response(feed, response)

    def _feed_for_response(self, response) -> str | None:
        try:
            page = response.frame.page
        except Exception:
            return None
        for feed, owned in self.pages.items():
            if owned is page:
                return feed
        return None

    def _on_response(self, feed: str, response) -> None:
        if getattr(response, "_gp_seen", False):
            return
        try:
            response._gp_seen = True
        except Exception:
            pass
        try:
            url = response.url or ""
        except Exception:
            return
        self._note_path(feed, url)
        if _challenge_url(url):
            self._mark_challenge(feed)
        if is_odds_request(url) and self.tab_status.get(feed) in {"challenge", "booting"}:
            self._clear_challenge(feed)
        if not is_odds_request(url):
            return
        try:
            body = response.text()
        except Exception as exc:
            self.books[feed].note("failed", type(exc).__name__)
            return
        try:
            self._inbox.put_nowait((feed, url, body))
        except queue.Full:
            self.books[feed].note("failed", "odds queue full")

    def _close_tab_now(self, feed: str) -> None:
        page = self.pages.pop(feed, None)
        self._listeners.discard(feed)
        self.tab_status[feed] = "stopped"
        self.page_urls[feed] = ""
        if page is not None:
            try:
                page.close()
            except Exception:
                pass

    def _note_path(self, feed: str, url: str) -> None:
        host = urlsplit(url).netloc.lower()
        interesting = "grndspr2.com" in host or "grandpasha" in host or _challenge_url(url)
        if not interesting:
            return
        path = urlsplit(url).path or "/"
        seen = self.seen_paths.setdefault(feed, [])
        if path in seen:
            return
        seen.append(path)
        if "grndspr2.com" in host or _challenge_url(url) or len(seen) <= 8:
            log(feed.upper(), f"page request {host}{path}")

    def _mark_challenge(self, feed: str) -> None:
        now = time.time()
        self._last_challenge_hit[feed] = now
        if self.tab_status.get(feed) in {"challenge", "booting"}:
            return
        self.tab_status[feed] = "challenge"
        self.tab_error[feed] = None
        self.challenge_since[feed] = now
        log(feed.upper(), "cloudflare challenge, waiting without reload")

    def _poll_challenge(self, feed: str) -> None:
        page = self.pages.get(feed)
        if page is None or _closed(page):
            self.tab_status[feed] = "error"
            self.tab_error[feed] = "tab closed during challenge"
            return
        now = time.time()
        if _is_challenge(page) or now - self._last_challenge_hit.get(feed, 0.0) < challenge_quiet():
            if now - self._last_challenge_log.get(feed, 0.0) >= 15:
                self._last_challenge_log[feed] = now
                log(feed.upper(), "still waiting for cloudflare, tab left idle")
            return
        self._clear_challenge(feed)

    def _clear_challenge(self, feed: str) -> None:
        if self.tab_status.get(feed) != "challenge":
            return
        self.tab_status[feed] = "booting"
        self.tab_error[feed] = None
        self.challenge_since[feed] = None
        log(feed.upper(), "challenge cleared, waiting for sportsbook frame")
        self._poll_sportsbook(feed)

    def _poll_sportsbook(self, feed: str) -> None:
        page = self.pages.get(feed)
        if page is None or _closed(page):
            self.tab_status[feed] = "error"
            self.tab_error[feed] = "tab closed while waiting for sportsbook"
            return
        hosts = _frame_hosts(page)
        self.frame_hosts[feed] = hosts
        if any("grndspr2" in host for host in hosts):
            self.tab_status[feed] = "open"
            self.tab_error[feed] = None
            log(feed.upper(), f"sportsbook frame ready {','.join(hosts)}")
            return
        now = time.time()
        if now - self._last_challenge_log.get(feed, 0.0) >= 15:
            self._last_challenge_log[feed] = now
            shown = ",".join(hosts) or "no frames"
            log(feed.upper(), f"sportsbook frame not ready, tab left idle ({shown})")

    def _reuse_page(self, feed: str):
        """Use a GrandPasha tab already open in the shared Chrome."""
        marker = "/sport/live/" if feed == "live" else "/sport/pre-match/"
        try:
            pages = list(self._context.pages)
        except Exception:
            return None
        for page in pages:
            if _closed(page):
                continue
            try:
                url = page.url or ""
            except Exception:
                continue
            if "grandpasha" in url.lower() and marker in url:
                log(feed.upper(), "reusing existing tab")
                return page
        return None

    def _stop_browser(self) -> None:
        # Drop the CDP client only. Do not close the shared Chrome or its tabs.
        playwright = self._playwright
        self._browser = None
        self._context = None
        self._playwright = None
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass


def _first_listening(endpoints: list[str]) -> str:
    for endpoint in endpoints:
        if _cdp_alive(endpoint):
            return endpoint
    return ""


def _cdp_alive(endpoint: str) -> bool:
    try:
        with urllib.request.urlopen(endpoint.rstrip("/") + "/json/version", timeout=2) as response:
            return getattr(response, "status", 200) == 200
    except Exception:
        return False


def _challenge_url(url: str) -> bool:
    lowered = (url or "").lower()
    return "cdn-cgi/challenge" in lowered or "/cdn-cgi/" in lowered or "challenges.cloudflare" in lowered


def _is_challenge(page) -> bool:
    try:
        url = page.url or ""
    except Exception:
        url = ""
    if _challenge_url(url):
        return True
    title = ""
    titled = getattr(page, "title", None)
    if callable(titled):
        try:
            title = titled() or ""
        except Exception:
            title = ""
    lowered = title.lower()
    return any(marker in lowered for marker in ("just a moment", "cloudflare", "checking your browser", "bir dakika"))


def _frame_hosts(page) -> list[str]:
    frames = getattr(page, "frames", None)
    if callable(frames):
        try:
            frames = frames()
        except Exception:
            return []
    if not frames:
        return []
    hosts = []
    for frame in frames:
        try:
            url = frame.url or ""
        except Exception:
            continue
        host = urlsplit(url).netloc.lower()
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def _closed(page) -> bool:
    if page is None:
        return True
    closed = getattr(page, "is_closed", None)
    if closed is None:
        return False
    try:
        return bool(closed())
    except Exception:
        return True


def _context_dead(context) -> bool:
    if context is None:
        return True
    try:
        context.pages
        return False
    except Exception:
        return True

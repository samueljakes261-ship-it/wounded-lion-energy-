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

from parsers.grandpasha.constants import LIVE_PAGE, PREMATCH_PAGE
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
        self.reconnects = {"live": 0, "prematch": 0}
        self._last_recover = {"live": 0.0, "prematch": 0.0}
        self._playwright = None
        self._browser = None
        self._context = None
        self._lock = threading.Lock()
        self._listeners: set[str] = set()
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
            self.tab_error[feed] = type(exc).__name__
            log(feed.upper(), f"recover failed ({type(exc).__name__})")

    def _launch(self) -> None:
        if self._context is not None and not _context_dead(self._context):
            return
        from engine.sync_playwright_thread import start_sync_playwright

        playwright = start_sync_playwright()
        self._playwright = playwright
        endpoint = (os.environ.get("GRANDPASHA_CDP_URL") or "").strip()
        if endpoint:
            self._browser = playwright.chromium.connect_over_cdp(endpoint)
            self._context = (
                self._browser.contexts[0]
                if self._browser.contexts
                else self._browser.new_context()
            )
            log("BROWSER", "attached to GRANDPASHA_CDP_URL")
            return
        headed = os.getenv("GRANDPASHA_HEADED", "0").strip().lower() in {"1", "true", "yes"}
        self._browser = playwright.chromium.launch(headless=not headed)
        self._context = self._browser.new_context()
        log("BROWSER", f"launched chromium headless={not headed}")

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
        self.tab_status[feed] = "open"
        self.tab_error[feed] = None
        log(feed.upper(), f"tab open {url}")

    def _on_response(self, feed: str, response) -> None:
        try:
            url = response.url or ""
        except Exception:
            return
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

    def _stop_browser(self) -> None:
        browser = self._browser
        playwright = self._playwright
        self._browser = None
        self._context = None
        self._playwright = None
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass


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

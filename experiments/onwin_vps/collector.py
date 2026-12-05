"""Onwin collector for the real Chrome window on the VPS.

experiments/onwin_vps/chrome.sh opens Google Chrome the same way the PC
opens the Kolay91 window: a normal window with remote debugging, not a
headless browser. It opens the live tab and the prematch tab. This
process attaches to that window and does not launch a browser.

Odds endpoints from those tabs are intercepted and written into the
live and prematch snapshot files the engine already reads. No ingest
token. The debugging port is 9223, not Kolay91's 9222.

Response bodies are read on the collector loop, never inside a debugger
event. Reading them there stopped the connection after a short burst and
the dashboard returned to error.

The live tab is reloaded every 60 seconds and the prematch tab every
120. A reload starts a cycle. Each odds endpoint observed after that
reload is parsed and written to the engine as the response arrives.
The next reload starts the next cycle. A Cloudflare check is not
reloaded. The collector does not call the feed endpoints itself.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from experiments.onwin_vps.book import CollectionBook
from experiments.onwin_vps.cdp_frames import CdpFrameFeed
from experiments.onwin_vps.safety import OnwinVpsGuardError, validate_target
from parsers.kolay90_prematch.login import is_challenge_text, read_tab_quickly
from parsers.onwin.kickoff import (
    catalogue_needs_reload,
    catalogue_prices_are_current,
    kickoff_is_current,
)
from parsers.onwin.local_collector import (
    _open_tabs,
    feed_kind,
    PREMATCH_REOPEN_SECONDS,
    resolve_lane,
    should_reload_live,
    should_reload_prematch,
    sports_bodies,
)
from parsers.onwin.prematch_snapshot import peek_stored as peek_prematch
from parsers.onwin.prematch_snapshot import store_local_snapshot as store_prematch
from tools.onwin_feed_diagnostic import observation_path, record_observation
from parsers.onwin.remote_snapshot import peek_stored as peek_live
from parsers.onwin.remote_snapshot import store_local_snapshot as store_live
from parsers.onwin.state import OnwinState

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "experiments" / "onwin_vps" / "output"
DEFAULT_PORT = 9223
DEFAULT_PAGE = "https://onwin4505.com/sportsbook/live/main-line/soccer"
DEFAULT_PREMATCH_PAGE = "https://onwin4505.com/sportsbook/prelive/main-line/soccer"
LOCK = OUTPUT / "collector.lock"
CHROME_SCRIPT = ROOT / "experiments" / "onwin_vps" / "chrome.sh"


def _log(message: str) -> None:
    print(f"[ONWIN VPS] {message}", flush=True)


def publish_enabled() -> bool:
    """Local snapshot writes are on unless ONWIN_VPS_PUBLISH is explicitly off."""
    raw = os.environ.get("ONWIN_VPS_PUBLISH")
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def cdp_port() -> int:
    raw = (os.environ.get("ONWIN_VPS_CDP_PORT") or str(DEFAULT_PORT)).strip()
    return int(raw)


def cdp_url() -> str:
    explicit = (os.environ.get("ONWIN_VPS_CDP_URL") or "").strip()
    if explicit:
        return explicit
    return f"http://127.0.0.1:{cdp_port()}"


def profile_dir() -> Path:
    raw = (os.environ.get("ONWIN_VPS_CHROME_PROFILE") or "").strip()
    if raw:
        return Path(raw)
    return ROOT / "experiments" / "onwin_vps" / "chrome_profile"


def live_page_url() -> str:
    return (os.environ.get("ONWIN_VPS_LIVE_PAGE") or DEFAULT_PAGE).strip()


def prematch_page_url() -> str:
    return (os.environ.get("ONWIN_VPS_PREMATCH_PAGE") or DEFAULT_PREMATCH_PAGE).strip()


def _load_config() -> None:
    path = ROOT / "experiments" / "onwin_vps" / "config.env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, value = text.split("=", 1)
        key = key.strip()
        if key and key not in os.environ:
            os.environ[key] = value.strip().strip('"').strip("'")


def _guard() -> None:
    validate_target(cdp_port(), profile_dir())
    if ":9222" in cdp_url():
        raise OnwinVpsGuardError("refusing to attach to port 9222")


_status_written = {"at": 0.0}


def _write_status(book: CollectionBook, force: bool = False) -> None:
    now = time.time()
    if not force and now - _status_written["at"] < 2:
        return
    _status_written["at"] = now
    OUTPUT.mkdir(parents=True, exist_ok=True)
    payload = book.status(
        publish=publish_enabled(),
        cdp_url=cdp_url(),
        profile=str(profile_dir()),
    )
    path = OUTPUT / "status.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(path)


def _shape(matches) -> tuple[int, int]:
    events = set()
    markets = set()
    for match in matches:
        events.add((getattr(match, "home_team", ""), getattr(match, "away_team", "")))
        markets.add(getattr(match, "market", "") or "")
    return len(events), len(markets)


def _catalogue_meta(book_state) -> dict:
    """Identity of the catalogue this process is publishing.

    catalogue_captured_at is when this process applied the complete
    body. It is not Onwin's updatedAt and it does not move when the
    same book is written to disk again.
    """
    captured = getattr(book_state, "catalogue_captured_at", None)
    return {
        "catalogue_generation": int(getattr(book_state, "catalogue_generation", 0) or 0),
        "catalogue_captured_at": captured.isoformat() if isinstance(captured, datetime) else None,
        "catalogue_version": getattr(book_state, "last_version", None),
        "updates_applied": int(getattr(book_state, "updates_applied", 0) or 0),
        "updates_unchanged": int(getattr(book_state, "updates_unchanged", 0) or 0),
        "updates_unresolved": int(getattr(book_state, "updates_unresolved", 0) or 0),
        "prices_refused_as_older": int(getattr(book_state, "prices_refused", 0) or 0),
        "prices_applied_unordered": int(getattr(book_state, "prices_applied_unordered", 0) or 0),
    }


def _deliver(
    matches,
    label: str,
    collected_at: datetime | None = None,
    *,
    allow_empty: bool = False,
    meta: dict | None = None,
) -> bool | None:
    """True when the engine snapshot file was replaced. None when writes are paused."""
    if not publish_enabled():
        _log(f"{label} odds={len(matches)} held locally (ONWIN_VPS_PUBLISH is off)")
        return None
    store = store_live if label == "live" else store_prematch
    try:
        result = store(matches, collected_at, allow_empty=allow_empty, meta=meta)
    except Exception as exc:
        _log(f"{label} snapshot was not stored ({type(exc).__name__})")
        return False
    if result.get("accepted") is True:
        _log(
            f"stored {result.get('count')} {label} odds "
            f"collected_at={result.get('collected_at')}"
        )
        return True
    _log(f"kept the previous {label} snapshot ({result.get('reason')})")
    return False


def _split_kickoffs(matches, feed: str) -> tuple[list, int]:
    """Rows still on this feed, and how many have already left it."""
    current = []
    passed = 0
    for match in matches or []:
        start = getattr(match, "start_time", None)
        if start is not None and not kickoff_is_current(start, feed=feed):
            passed += 1
            continue
        current.append(match)
    return current, passed


def _chrome_listening() -> bool:
    try:
        with urllib.request.urlopen(cdp_url().rstrip("/") + "/json/version", timeout=2) as response:
            return int(getattr(response, "status", 0) or 0) == 200
    except Exception:
        return False


# Live odds older than this are not rewritten, so the engine stops using
# them. Three minutes covers a debugger reconnect without serving a book
# that has gone quiet. Prematch odds stay valid for the engine's own
# fifteen-minute window. Rewrites stay inside those windows so one stalled
# Playwright call cannot expire both snapshot files.
LIVE_HOLD_SECONDS = 180.0
PREMATCH_HOLD_SECONDS = 900.0
LIVE_REWRITE_SECONDS = 8.0
PREMATCH_REWRITE_SECONDS = 45.0
LIVE_RELOAD_SECONDS = 60.0
PREMATCH_RELOAD_SECONDS = 120.0
# A tab that keeps answering with finished matches is not a live feed.
# The first time that happens, reload it. Another reload waits six hours
# so a catalogue that really does contain old fixtures cannot restart
# Cloudflare on a timer.
STALE_CATALOGUE_RELOAD_SECONDS = 6 * 60 * 60.0


def should_refresh_quiet_tab(
    *,
    challenge: bool,
    on_sportsbook: bool,
    seconds_since_response: float,
    seconds_since_refresh: float,
) -> bool:
    """A quiet sportsbook tab stays open.

    Reloading after a silence sent both tabs through Cloudflare. The last
    good odds keep the engine fed until the page sends again.
    """
    del challenge, on_sportsbook, seconds_since_response, seconds_since_refresh
    return False


def live_page_is_challenge(title: str, url: str, text: str = "") -> bool:
    """True when the visible page is a Cloudflare check, not the sportsbook.

    The address bar can still show the sportsbook URL while the document
    says "Just a moment". Reloading then starts the check again.
    """
    if is_challenge_text(title, url):
        return True
    return is_challenge_text(text, "")


def should_open_live_page(
    *,
    live_requests: int,
    seconds_open: float,
    challenge: bool,
    opened: bool,
    readable: bool,
    saw_challenge: bool,
    seconds_since_clear: float,
) -> bool:
    """Do not navigate to a sportsbook tab that is already attached.

    Opening it again restarts Cloudflare. The check has to finish on the
    document that is already showing.
    """
    del live_requests, seconds_open, challenge, opened, readable, saw_challenge, seconds_since_clear
    return False


def should_load_live_page(
    *,
    live_requests: int,
    seconds_since_traffic: float,
    challenge: bool,
    loads: int,
    quiet_reloads: int,
    saw_challenge: bool,
    seconds_since_clear: float,
    max_loads: int = 3,
    max_quiet_reloads: int = 2,
) -> bool:
    """Never reload an attached sportsbook tab.

    A reload starts the Cloudflare check again. The open document is left
    in front, and its responses are captured as the page sends them.
    """
    del (
        live_requests,
        seconds_since_traffic,
        challenge,
        loads,
        quiet_reloads,
        saw_challenge,
        seconds_since_clear,
        max_loads,
        max_quiet_reloads,
    )
    return False


def should_wake_silent_live(
    *,
    live_requests: int,
    seconds_open: float,
    on_sportsbook: bool,
    challenge: bool,
    already_woke: bool,
    minimum_seconds: float = 8,
    wakes: int = 0,
    max_wakes: int = 1,
    gap_seconds: float = 30,
) -> bool:
    """Open a silent sportsbook tab again until it sends a feed.

    The tabs usually fetch get_main_line before the collector is listening.
    Leaving an already-open tab alone then keeps the previous snapshot and
    records no new responses. Live may need more than one open, because the
    first one can be backgrounded before the page subscribes. A Cloudflare
    check is left alone.
    """
    done = wakes if wakes else (1 if already_woke else 0)
    if done >= max_wakes or challenge or not on_sportsbook or live_requests > 0:
        return False
    return seconds_open >= minimum_seconds + done * gap_seconds


def should_reload_quiet_page(
    *,
    seconds_since_response: float,
    seconds_since_reload: float,
    challenge: bool,
) -> bool:
    """Reload only after the open page has stopped sending odds.

    A reload on a timer restarts Cloudflare. The last catalogue then
    stays on the dashboard while the site itself has moved on.
    """
    if challenge or seconds_since_response < 180 or seconds_since_reload < 180:
        return False
    return True


def should_start_reload_cycle(
    *,
    seconds_since_reload: float,
    interval: float,
    challenge: bool,
) -> bool:
    """True when this tab's reload window has elapsed and the page is usable.

    A Cloudflare check is left on the document that is already showing.
    Reloading that check starts it again and both feeds go quiet.
    """
    if challenge or interval <= 0:
        return False
    return seconds_since_reload >= interval


def should_republish(*, seconds_since_network: float, hold_seconds: float) -> bool:
    """True while the last good book is still inside its hold window.

    The watch loop no longer stops rewriting at this window. A frozen
    success time made the dashboard call a running collector degraded.
    """
    return 0 <= seconds_since_network <= hold_seconds


def adopt_live_book(state: OnwinState, payload) -> bool:
    """Install a snapshot. Keep the current live 1X2 if the new body has none."""
    trial = OnwinState()
    try:
        trial.load_initial(payload)
    except Exception:
        return False
    current = state.get_match_odds()
    incoming = trial.get_match_odds()
    if current and not incoming:
        if trial.event_count:
            state.apply_update(payload, allow_equal=False)
        return False
    if not state.initialized or not state._events:
        state._events = trial._events
        state.last_version = trial.last_version
        state.initialized = trial.initialized
        state.note_catalogue()
        return bool(incoming) or state.event_count > 0
    # A full line that finishes after a newer patch must not put the
    # older coefficient back. An equal timestamp keeps the patch. An
    # older catalogue must not delete events the patch already added.
    previous_version = state.last_version
    state.apply_update(payload, allow_equal=False)
    incoming_version = trial.last_version
    if (
        incoming_version is None
        or previous_version is None
        or incoming_version >= previous_version
    ):
        present = set(trial._events)
        for event_id in list(state._events):
            if event_id not in present:
                del state._events[event_id]
        state.note_catalogue()
    state.initialized = True
    return bool(state.get_match_odds()) or state.event_count > 0


# A listening port that still refuses a client is a wedged debugger.
# One blip reattaches. Several failures in a row mean Chrome has to be
# started again or the collector sits in "starting" with no responses.
ATTACH_FAILURES_BEFORE_RESTART = 4


def needs_chrome_restart(
    error_name: str,
    listening: bool,
    failed_while_listening: int = 0,
) -> bool:
    """Restart Chrome when its port is down, or when the websocket will not connect.

    One ordinary error while port 9223 is open is a dropped Playwright
    session. Attach again. A TimeoutError from connect_over_cdp means
    /json/version answered and the DevTools websocket did not. That Chrome
    has to be replaced.
    """
    if not listening:
        return True
    # /json/version can answer while the DevTools websocket never accepts
    # a client. That is the stuck Chrome this collector keeps hitting.
    text = error_name or ""
    if "TimeoutError" in text or "connect_over_cdp" in text:
        return failed_while_listening >= 1
    return failed_while_listening >= ATTACH_FAILURES_BEFORE_RESTART


def chrome_log_excerpt(lines: list[str]) -> str:
    """Keep the launch error and drop crashpad noise from a dead Chrome."""
    kept = []
    for line in lines:
        lowered = line.lower()
        if "crashpad" in lowered or "ptrace:" in lowered or "short read" in lowered:
            continue
        text = line.strip()
        if text:
            kept.append(text)
    return " | ".join(kept[-8:])[:800]


def _acquire_lock():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    handle = LOCK.open("a+", encoding="utf-8")
    try:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise OnwinVpsGuardError("another Onwin VPS collector already holds the lock")
    except ImportError:
        # Windows has no fcntl. The VPS service is the intended host.
        pass
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def _disconnect(playwright) -> None:
    """Drop the debugger client. Chrome and its tabs stay open.

    Closing the sportsbook tabs on a dropped debugger threw away the
    session that had already cleared Cloudflare and was sending odds.
    """
    if playwright is None:
        return
    try:
        playwright.stop()
    except Exception:
        pass


def read_captured_body(session, request_id: str):
    """Read one finished response.

    The watch loop does not call this. Playwright's send waits until
    Chrome answers, and Chrome will not answer while the browser socket
    is unread. Odds bodies are taken on that socket instead, so a later
    poll is not dropped.
    """
    result = session.send("Network.getResponseBody", {"requestId": request_id})
    body = result.get("body") or ""
    if result.get("base64Encoded"):
        body = base64.b64decode(body)
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    if not body:
        return None
    return json.loads(body)


def _goto(page, url: str, label: str, wait_until: str = "domcontentloaded", timeout: int = 60000) -> None:
    _log(f"Opening {label} {url}")
    try:
        page.goto(url, wait_until=wait_until, timeout=timeout)
    except Exception as exc:
        _log(f"{label} navigation did not finish ({type(exc).__name__}). The tab stays open.")


def _payload_key(url: str, raw) -> str:
    """Identity of one feed body.

    A short prefix treated two different live updates as the same body
    and dropped the second. The full body is hashed so only a real
    repeat is recognized, and that repeat still refreshes the book.
    """
    try:
        blob = json.dumps(raw, default=str, separators=(",", ":"))
    except Exception:
        blob = ""
    digest = hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()
    return _safe_path(url) + "|" + digest


def _safe_path(url: str) -> str:
    return (url or "").split("?", 1)[0][-160:]


def looks_like_onwin_feed(url: str) -> bool:
    """True for hosts and paths the sportsbook uses for odds calls."""
    lowered = (url or "").lower()
    return any(
        token in lowered
        for token in ("erisgaming", "4297.lol", "538.lol", "api-onwin")
    )


def _reload_sportsbook(page, url: str, label: str, session=None, feed=None) -> bool:
    """Reload one sportsbook tab, or open it when the address has left.

    Returns True when a navigation was issued. The caller then reads
    odds endpoints as they arrive. A challenge, or a tab that is still
    loading, is left alone. The reload is sent on the browser socket.
    Playwright's session.send waits with no timeout, and a reload that
    never answered left both success times frozen.
    """
    del session
    read = read_tab_quickly(page)
    if read is None:
        _log(f"{label} tab is still loading. Reload waits.")
        return False
    title, page_url = read
    if live_page_is_challenge(title, page_url):
        _log(f"Cloudflare check is on the {label} tab. Not reloading.")
        return False
    marker = "sportsbook/live" if label == "live" else "sportsbook/prelive"
    on_book = marker in (page_url or "").lower()
    try:
        if feed is not None and feed.reload_lane(label, "" if on_book else url):
            if on_book:
                _log(f"{label} reload started.")
            else:
                _log(f"{label} tab left the sportsbook. Opening it for this cycle.")
            return True
        page.set_default_timeout(5000)
        if on_book:
            _log(f"{label} reload started.")
            page.reload(wait_until="commit", timeout=5000)
        else:
            _log(f"{label} tab left the sportsbook. Opening it for this cycle.")
            page.goto(url, wait_until="commit", timeout=5000)
        return True
    except Exception as exc:
        _log(f"{label} reload did not finish ({type(exc).__name__}).")
        return False
    finally:
        try:
            page.set_default_timeout(20000)
        except Exception:
            pass


def _refresh(page, url: str, label: str) -> None:
    """Leave an open tab alone. Navigate only a blank tab created this run.

    A tab that already has a document, including one on Cloudflare or one
    whose address left the sportsbook, is not opened again. Doing that
    after the feed had started was putting the live page back on
    "Just a moment..." and the dashboard returned to error.
    """
    read = read_tab_quickly(page)
    if read is None:
        _log(f"{label} tab is still loading. Leaving it open.")
        return
    _title, page_url = read
    if page_url and not page_url.lower().startswith("about:"):
        _log(f"{label} tab is already on the sportsbook. Leaving it open.")
        return
    _goto(page, url, label)


def _pages_loaded(live_url: str, prematch_url: str) -> bool:
    live = (live_url or "").lower()
    prematch = (prematch_url or "").lower()
    return "sportsbook/live" in live and "sportsbook/prelive" in prematch


def run_forever(book: CollectionBook | None = None) -> int:
    _load_config()
    _guard()
    book = book or CollectionBook()
    lock = _acquire_lock()
    state = OnwinState()
    prematch_state = OnwinState()
    saw_live = {"ok": False}
    prematch = {"matches": [], "last_post": 0.0}
    live_post = {"last": 0.0}
    publish_lock = threading.Lock()
    held = {"live": [], "prematch": [], "live_at": 0.0, "prematch_at": 0.0}

    def _seed_lane(lane: str, peeked, hold_seconds: float) -> None:
        if not peeked:
            return
        age = float(peeked.get("age") or 0)
        matches = peeked.get("matches") or []
        if age < -30 or age > hold_seconds or not matches:
            return
        current, passed = _split_kickoffs(matches, lane)
        if not catalogue_prices_are_current(len(current), passed, lane):
            _deliver([], lane, allow_empty=True)
            _log(
                f"stored {lane} odds came from a catalogue of matches that have already kicked off "
                f"({passed} finished, {len(current)} still listed). "
                "The snapshot was cleared so those prices are not served."
            )
            return
        held[lane] = list(current)
        held[lane + "_at"] = time.time() - max(age, 0.0)
        if passed:
            _log(f"left {passed} finished {lane} matches out of the stored book")
        _log(f"kept {len(current)} stored {lane} odds from {age:.0f}s ago")

    try:
        _seed_lane("live", peek_live(), LIVE_HOLD_SECONDS)
        _seed_lane("prematch", peek_prematch(), PREMATCH_HOLD_SECONDS)
    except Exception as exc:
        _log(f"stored odds were not reloaded ({type(exc).__name__})")
    if held["prematch"]:
        prematch["matches"] = list(held["prematch"])

    def remember(lane: str, matches) -> str:
        """Hold the rows that are still on this feed.

        "current" is a book to publish. "finished" means the body is a
        catalogue of matches that have already kicked off, so the
        snapshot is cleared instead of keeping the rows that have not.
        "unchanged" means this body had no rows, so the held book stays.
        """
        current, passed = _split_kickoffs(matches, lane)
        if not current and passed == 0:
            return "unchanged"
        # The events still to come were priced in the same catalogue as
        # the ones that have already kicked off. Publishing only those
        # rows kept the prices the site has since moved.
        if not catalogue_prices_are_current(len(current), passed, lane):
            with publish_lock:
                held[lane] = []
                held[lane + "_at"] = 0.0
            return "finished"
        with publish_lock:
            held[lane] = list(current)
            held[lane + "_at"] = time.time()
        return "current"

    def _publish_held(lane: str, outcome: str, *, from_network: bool) -> None:
        if outcome == "current":
            if lane == "live":
                publish_live(from_network=from_network)
            else:
                publish_prematch(from_network=from_network)
            return
        if outcome == "finished":
            _deliver([], lane, allow_empty=True)
            _log(
                f"{lane} odds are matches that have already kicked off. "
                "The snapshot was cleared."
            )
            _write_status(book, force=True)

    def publish_live(from_network: bool = True, heartbeat: bool = False) -> None:
        with publish_lock:
            matches = list(held["live"])
            now = time.time()
            if not matches:
                return
            if heartbeat or not from_network:
                # A later poll must replace the stored book. Stopping
                # after the hold left last_live_success frozen, and the
                # dashboard then treated that frozen time as stale.
                if now - live_post["last"] < LIVE_REWRITE_SECONDS:
                    return
            started = time.perf_counter()
            # A heartbeat keeps the collector badge alive. It must not
            # stamp the odds as collected now, or the engine keeps using
            # a book the site has already left behind.
            collected_at = None
            if not from_network:
                seen_at = float(held.get("live_at") or 0)
                if seen_at > 0:
                    collected_at = datetime.fromtimestamp(seen_at, tz=timezone.utc)
            meta = _catalogue_meta(state)
            book.live_catalogue_generation = meta["catalogue_generation"]
            book.live_catalogue_captured_at = meta["catalogue_captured_at"]
            published = _deliver(matches, "live", collected_at, meta=meta)
            events, markets = _shape(matches)
            book.note_odds(
                "live",
                len(matches),
                events=events,
                markets=markets,
                publish_ok=published,
                poll_ms=(time.perf_counter() - started) * 1000,
                from_network=from_network,
            )
            if published is not False:
                live_post["last"] = now
            _write_status(book, force=True)

    def publish_prematch(from_network: bool = True, heartbeat: bool = False) -> None:
        with publish_lock:
            matches = list(held["prematch"])
            now = time.time()
            if not matches:
                return
            if heartbeat or not from_network:
                if now - prematch["last_post"] < PREMATCH_REWRITE_SECONDS:
                    return
            started = time.perf_counter()
            collected_at = None
            if not from_network:
                seen_at = float(held.get("prematch_at") or 0)
                if seen_at > 0:
                    collected_at = datetime.fromtimestamp(seen_at, tz=timezone.utc)
            meta = _catalogue_meta(prematch_state)
            book.prematch_catalogue_generation = meta["catalogue_generation"]
            book.prematch_catalogue_captured_at = meta["catalogue_captured_at"]
            published = _deliver(matches, "prematch", collected_at, meta=meta)
            events, markets = _shape(matches)
            book.note_odds(
                "prematch",
                len(matches),
                events=events,
                markets=markets,
                publish_ok=published,
                poll_ms=(time.perf_counter() - started) * 1000,
                from_network=from_network,
            )
            if published is not False:
                prematch["last_post"] = now
            _write_status(book, force=True)

    def republish() -> None:
        """Rewrite the last good book on this thread.

        Playwright's sync client breaks if another thread is running, which
        left the collector at phase starting with responses_received at 0.
        """
        try:
            publish_live(from_network=False, heartbeat=True)
            publish_prematch(from_network=False, heartbeat=True)
        except Exception as exc:
            _log(f"snapshot rewrite skipped ({type(exc).__name__})")

    seen_payloads: set[str] = set()
    noted_dead = {"live": False, "prematch": False}

    def _note_feed_url(url: str) -> None:
        lowered = (url or "").lower()
        if looks_like_onwin_feed(url):
            book.note_api(_safe_path(url))

    noted_observation = {"logged": False}

    def _observe(kind_name: str, lane_name: str, url: str) -> None:
        try:
            record_observation(
                state,
                prematch_state,
                kind=kind_name,
                lane=lane_name,
                path=_safe_path(url),
            )
        except Exception as exc:
            detail = str(exc).replace("\n", " ")[:160]
            _log(f"feed observation skipped ({type(exc).__name__}: {detail})")
            return
        if not noted_observation["logged"]:
            noted_observation["logged"] = True
            _log(f"feed observation file {observation_path()}")

    def apply_captured(url: str, raw, lane: str, kind: str | None = None) -> None:
        try:
            _apply_captured(url, raw, lane, kind)
        except Exception:
            seen_payloads.discard(_payload_key(url, raw))
            raise

    def _apply_captured(url: str, raw, lane: str, kind: str | None = None) -> None:
        kind = kind or feed_kind(url)
        if kind is None:
            _note_feed_url(url)
            _write_status(book)
            return
        key = _payload_key(url, raw)
        if key in seen_payloads:
            # The same body still proves the feed is alive. Refresh the
            # book it belongs to. An untagged repeat used to refresh the
            # live book and leave the prematch prices untouched.
            book.note_response()
            book.duplicate_bodies += 1
            last_body["at"] = time.time()
            trees = sports_bodies(raw)
            body = trees if len(trees) > 1 else (trees[0] if trees else None)
            resolved = resolve_lane(lane, kind, body) if body is not None else (lane or "")
            book.note_traffic(kind, resolved or lane or "live")
            targets = (
                ["live", "prematch"]
                if resolved == "both"
                else ["prematch"]
                if resolved == "prematch"
                else ["live"]
            )
            wrote = False
            for fresh in targets:
                rows = held.get(fresh) or []
                if not rows:
                    continue
                current_rows, passed = _split_kickoffs(rows, fresh)
                if not catalogue_prices_are_current(len(current_rows), passed, fresh):
                    # The same bytes were moving the receipt to now. The
                    # engine then kept every price in that finished
                    # catalogue, including prices the site had moved.
                    if not noted_dead[fresh]:
                        noted_dead[fresh] = True
                        _log(
                            f"{fresh} catalogue is matches that have already kicked off "
                            f"({passed} finished, {len(current_rows)} still listed). "
                            "That book was cleared."
                        )
                    outcome = remember(fresh, rows)
                    _publish_held(fresh, outcome, from_network=False)
                    continue
                outcome = remember(fresh, rows)
                _publish_held(fresh, outcome, from_network=True)
                wrote = wrote or outcome == "current"
            if not wrote:
                _write_status(book)
            _observe(kind, resolved or lane or "", url)
            return
        seen_payloads.add(key)
        if len(seen_payloads) > 4000:
            seen_payloads.clear()
        _note_feed_url(url)
        trees = sports_bodies(raw)
        if not trees:
            if kind == "snapshot" and isinstance(raw, dict):
                _log(
                    "snapshot body had no sports tree "
                    f"keys={sorted(raw)[:8]} path={_safe_path(url)}"
                )
            book.note_traffic(kind, lane)
            # This body had no price tree. Republishing the held book
            # stamped the old coefficients as just collected.
            _write_status(book)
            return
        # A gap is often several trees in one response. The state merger
        # already walks that list; handing it only the first tree kept
        # every other event on the catalogue price.
        payload = trees if len(trees) > 1 else trees[0]
        last_body["at"] = time.time()
        book.note_response()
        lane = resolve_lane(lane, kind, payload)
        book.note_traffic(kind, lane)
        if lane == "both":
            # One body covers both books. Merge it into each. Do not let
            # it replace either catalogue, or a mixed gap would wipe the
            # book it only partially contains.
            if saw_live["ok"] or kind != "snapshot":
                state.apply_update(payload)
            else:
                adopt_live_book(state, payload)
            saw_live["ok"] = state.initialized and (
                state.event_count > 0 or bool(held["live"])
            )
            live_odds = state.get_match_odds()
            if live_odds:
                _publish_held("live", remember("live", live_odds), from_network=True)
            prematch_kind = "update" if prematch_state.initialized else kind
            matches = prematch_state.accept_prematch(payload, prematch_kind)
            if matches:
                outcome = remember("prematch", matches)
                if outcome == "current":
                    prematch["matches"] = list(held["prematch"])
                _publish_held("prematch", outcome, from_network=True)
            elif not live_odds:
                _write_status(book)
            _observe(kind, lane, url)
            return
        if lane == "prematch":
            # The prelive page keeps patching coefficients after the
            # opening catalogue. Publishing only that catalogue left the
            # dashboard on the prices from the last full line.
            matches = prematch_state.accept_prematch(payload, kind)
            if not matches:
                if kind == "snapshot":
                    _log(f"prematch snapshot had no 1X2 rows path={_safe_path(url)}")
                _write_status(book)
                _observe(kind, lane, url)
                return
            outcome = remember("prematch", matches)
            if outcome == "current":
                prematch["matches"] = list(held["prematch"])
            _publish_held("prematch", outcome, from_network=True)
            _observe(kind, lane, url)
            return
        if lane != "live":
            _write_status(book)
            return
        if kind == "snapshot" or not saw_live["ok"]:
            if kind == "snapshot":
                adopted = adopt_live_book(state, payload)
            else:
                state.apply_update(payload)
                if state.event_count:
                    state.initialized = True
                adopted = state.event_count > 0
            saw_live["ok"] = state.initialized and (
                state.event_count > 0 or bool(held["live"])
            )
            odds = state.get_match_odds()
            _log(
                f"snapshot events={state.event_count} odds={len(odds)} "
                f"replaced={adopted} path={_safe_path(url)}"
            )
            if odds:
                _publish_held("live", remember("live", odds), from_network=True)
            else:
                _write_status(book)
            _observe(kind, lane, url)
            return
        changed = state.apply_update(payload)
        odds = state.get_match_odds()
        if odds:
            outcome = remember("live", odds)
            if outcome == "current" and changed:
                _log(f"update changed_1x2={len(changed)} events={state.event_count}")
            _publish_held("live", outcome, from_network=True)
        else:
            _write_status(book)
        _observe(kind, lane, url)

    from playwright.sync_api import sync_playwright

    last_chrome_restart = 0.0
    attach_failures = 0
    try:
        while True:
            playwright = None
            frame_feed: CdpFrameFeed | None = None
            created: list = []
            failed = False
            try:
                republish()
                book.chrome_listening = _chrome_listening()
                book.phase = "attaching"
                book.attached = False
                _write_status(book, force=True)
                if not book.chrome_listening:
                    raise RuntimeError("cdp down")
                _log(f"Attaching to dedicated Chrome at {cdp_url()}")
                playwright = sync_playwright().start()
                browser = playwright.chromium.connect_over_cdp(cdp_url(), timeout=20000)
                if not browser.contexts:
                    raise RuntimeError("Chrome has no window")
                context, live_page, prematch_page, created = _open_tabs(browser)
                book.attached = True
                book.chrome_listening = True
                book.last_error = None
                book.phase = "attaching"
                book.live_page = live_page.url or ""
                book.prematch_page = prematch_page.url or ""
                _write_status(book)

                # Odds bodies are read on the browser socket only. A Playwright
                # callback that asks for the response waits on the same
                # connection, the watch loop never comes back, and later
                # polls stay unread while this process still says watching.
                def _on_finished(_request) -> None:
                    return

                try:
                    context.on("requestfinished", _on_finished)
                except Exception:
                    pass
                _log("Capturing odds responses on the browser socket.")

                try:
                    live_page.set_default_timeout(20000)
                    prematch_page.set_default_timeout(20000)
                except Exception:
                    pass
                _refresh(live_page, live_page_url(), "live")
                book.live_page = live_page.url or ""
                _write_status(book)
                _refresh(prematch_page, prematch_page_url(), "prematch")
                book.live_page = live_page.url or ""
                book.prematch_page = prematch_page.url or ""
                book.page_loaded = _pages_loaded(book.live_page, book.prematch_page)
                book.phase = "watching"
                book.last_error = None
                attach_failures = 0
                try:
                    live_page.bring_to_front()
                except Exception:
                    pass
                _write_status(book, force=True)
                _log("Watching get_main_line.erisgaming. Ctrl+C stops only this collector.")
                _log(f"tabs={len(context.pages)} live={book.live_page}")
                _log(f"prematch tab {book.prematch_page}")
                _log(
                    "The open sportsbook is asked again for the odds request it already made. "
                    "A tab is reloaded only after three minutes with no odds body."
                )
                _disconnect(playwright)
                playwright = None
                _log("Playwright released. Chrome stays open and the browser socket keeps the odds.")
                frame_socket = {"url": "", "next": 0.0}

                def _open_frame_feed() -> None:
                    nonlocal frame_feed
                    if frame_feed is not None and frame_feed.alive:
                        return
                    now_open = time.time()
                    if now_open < frame_socket["next"]:
                        return
                    frame_socket["next"] = now_open + 5
                    try:
                        if not frame_socket["url"]:
                            version_url = cdp_url().rstrip("/") + "/json/version"
                            with urllib.request.urlopen(version_url, timeout=2) as response:
                                version = json.loads(response.read().decode("utf-8"))
                            frame_socket["url"] = str(version.get("webSocketDebuggerUrl") or "")
                        if frame_feed is not None:
                            frame_feed.close()
                        frame_feed = CdpFrameFeed()
                        frame_feed.connect(frame_socket["url"])
                        _log("Listening on the browser socket for sportsbook frames.")
                    except Exception as exc:
                        frame_feed = None
                        _log(f"browser frame socket was not opened ({type(exc).__name__}).")

                def _pump_frames() -> None:
                    _open_frame_feed()
                    if frame_feed is None or not frame_feed.alive:
                        return
                    try:
                        frame_feed.pump()
                    except Exception as exc:
                        frame_feed.alive = False
                        _log(f"browser frame socket stopped ({type(exc).__name__}).")
                        return
                    book.cdp_frames = frame_feed.targets_seen
                    book.last_target_url = _safe_path(frame_feed.last_target_url)
                    for seen_url in frame_feed.take_noticed():
                        book.note_api(_safe_path(seen_url))
                    for item in frame_feed.take():
                        try:
                            apply_captured(
                                item["url"],
                                item["raw"],
                                item.get("lane") or "",
                                item.get("kind"),
                            )
                        except Exception as exc:
                            book.last_error = type(exc).__name__
                            _log(f"frame response skipped ({type(exc).__name__})")

                started = time.time()
                last_heartbeat = started
                cycles = {"live": started, "prematch": started}
                stale_reloads = {"live": 0.0, "prematch": 0.0}

                def _lane_catalogue_is_stale(lane_name: str) -> bool:
                    book_state = state if lane_name == "live" else prematch_state
                    if book_state.initialized:
                        rows = (
                            book_state.get_match_odds()
                            if lane_name == "live"
                            else book_state.get_prematch_match_odds()
                        )
                    else:
                        # The stored file can be a finished catalogue before
                        # the first body of this process arrives.
                        rows = list(held.get(lane_name) or [])
                    current, passed = _split_kickoffs(rows, lane_name)
                    return catalogue_needs_reload(len(current), passed, lane_name)
                saw_challenge = {"live": False, "prematch": False}
                last_body = {"at": started}
                # The first catalogue is fetched before this socket is
                # listening. One reload, with the socket already up,
                # records the request. Later prices come from asking
                # for that request again, not from reloading the tab.
                _pump_frames()
                if frame_feed is not None and frame_feed.alive:
                    for lane_name, _page_url, _interval in (
                        ("live", live_page_url(), LIVE_RELOAD_SECONDS),
                        ("prematch", prematch_page_url(), PREMATCH_RELOAD_SECONDS),
                    ):
                        if frame_feed.reload_lane(lane_name, ""):
                            _log(f"{lane_name} reload started.")
                            cycles[lane_name] = time.time()
                    frame_feed.pump_for(1.0)
                    _pump_frames()
                while True:
                    _pump_frames()
                    republish()
                    feed = frame_feed
                    if feed is not None and feed.alive:
                        feed.keep_page_awake()
                        feed.replay_saved_feeds()
                    if feed is not None:
                        if feed.lane_url.get("live"):
                            book.live_page = feed.lane_url["live"]
                        if feed.lane_url.get("prematch"):
                            book.prematch_page = feed.lane_url["prematch"]
                        if feed.lane_title.get("live"):
                            book.live_title = feed.lane_title["live"]
                        book.page_loaded = _pages_loaded(book.live_page, book.prematch_page)
                        book.live_challenge = is_challenge_text(
                            book.live_title or "", book.live_page or ""
                        )
                        book.chrome_listening = True
                        book.attached = True
                    now = time.time()
                    for lane_name, page_url, _interval in (
                        ("live", live_page_url(), LIVE_RELOAD_SECONDS),
                        ("prematch", prematch_page_url(), PREMATCH_RELOAD_SECONDS),
                    ):
                        page_now = feed.lane_url.get(lane_name, "") if feed is not None else ""
                        title_now = feed.lane_title.get(lane_name, "") if feed is not None else ""
                        challenge = is_challenge_text(title_now, page_now)
                        if challenge and not saw_challenge[lane_name]:
                            saw_challenge[lane_name] = True
                            _log(
                                f"Cloudflare check is on the {lane_name} tab. "
                                "Leaving that page until it renders."
                            )
                        if (
                            not challenge
                            and feed is not None
                            and now - stale_reloads[lane_name] >= STALE_CATALOGUE_RELOAD_SECONDS
                            and _lane_catalogue_is_stale(lane_name)
                        ):
                            marker = "sportsbook/live" if lane_name == "live" else "sportsbook/prelive"
                            on_book = marker in page_now.lower() if page_now else True
                            if feed.reload_lane(lane_name, "" if on_book else page_url):
                                stale_reloads[lane_name] = now
                                cycles[lane_name] = time.time()
                                _log(
                                    f"{lane_name} catalogue is matches that have already kicked off. "
                                    "Reloading that tab."
                                )
                                feed.pump_for(1.0)
                                _pump_frames()
                            else:
                                stale_reloads[lane_name] = now - STALE_CATALOGUE_RELOAD_SECONDS + 60
                            continue
                        if not should_reload_quiet_page(
                            seconds_since_response=now - last_body["at"],
                            seconds_since_reload=now - cycles[lane_name],
                            challenge=challenge,
                        ):
                            continue
                        cycles[lane_name] = time.time()
                        if challenge:
                            continue
                        marker = "sportsbook/live" if lane_name == "live" else "sportsbook/prelive"
                        on_book = marker in page_now.lower() if page_now else True
                        if feed is None or not feed.reload_lane(lane_name, "" if on_book else page_url):
                            _log(f"{lane_name} reload is waiting for the sportsbook frame.")
                            continue
                        _log(f"{lane_name} reload started.")
                        feed.pump_for(1.0)
                        _pump_frames()
                    if now - last_heartbeat >= 30:
                        last_heartbeat = now
                        _log(
                            f"still watching api_seen={book.api_seen} "
                            f"get_main_line={book.snapshots_seen} "
                            f"updates={book.updates_seen} "
                            f"responses={book.responses_received} "
                            f"last_api={book.last_api_path} "
                            f"live={book.live_page}"
                        )
                    _write_status(book)
                    time.sleep(0.5)
            except KeyboardInterrupt:
                _log("Stopped. The dedicated Chrome stays open.")
                _disconnect(playwright)
                return 0
            except Exception as exc:
                failed = True
                book.attached = False
                book.chrome_listening = _chrome_listening()
                book.recovery_attempts += 1
                if book.chrome_listening:
                    attach_failures += 1
                else:
                    attach_failures = 0
                detail = f"{type(exc).__name__}: {exc}".replace("\n", " ")[:200]
                book.last_error = detail
                _write_status(book, force=True)
                _log(f"Chrome attach failed ({detail}).")
                live_post["last"] = 0.0
                prematch["last_post"] = 0.0
                republish()
            finally:
                if frame_feed is not None:
                    frame_feed.close()
                if failed:
                    _disconnect(playwright)
            if not failed:
                continue
            delay = 3
            restart = needs_chrome_restart(
                book.last_error or "",
                book.chrome_listening,
                attach_failures,
            )
            if not restart:
                _log("Chrome is still listening on port 9223. Attaching again.")
            elif time.time() - last_chrome_restart > 180:
                attach_failures = 0
                last_chrome_restart = time.time()
                if book.chrome_listening:
                    _log(
                        "Chrome answers on port 9223 but the collector cannot attach. "
                        "Restarting the Onwin Chrome only."
                    )
                else:
                    _log("Chrome's debugging port is down. Restarting the Onwin Chrome only.")
                try:
                    completed = subprocess.run(
                        [str(CHROME_SCRIPT), "restart"],
                        cwd=str(ROOT),
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=90,
                    )
                except subprocess.TimeoutExpired as exc:
                    chrome_output = f"{exc.stdout or ''}{exc.stderr or ''}".strip()
                    if chrome_output:
                        _log(chrome_output)
                    _log("chrome.sh restart timed out")
                    book.last_error = "chrome did not start"
                    _write_status(book)
                    time.sleep(180)
                    continue
                chrome_output = f"{completed.stdout or ''}{completed.stderr or ''}".strip()
                if chrome_output:
                    _log(chrome_output)
                _log(f"chrome.sh restart exited {completed.returncode}")
                if completed.returncode != 0:
                    log_path = OUTPUT / "chrome.log"
                    if log_path.is_file():
                        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
                        excerpt = chrome_log_excerpt(lines)
                        if excerpt:
                            _log("chrome.log: " + excerpt)
                    book.last_error = "chrome did not start"
                    _write_status(book)
                    delay = 30
                else:
                    delay = 5
            time.sleep(delay)
    finally:
        try:
            lock.close()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    del argv
    try:
        return run_forever()
    except OnwinVpsGuardError as exc:
        _log(str(exc))
        return 2


if __name__ == "__main__":
    sys.exit(main())

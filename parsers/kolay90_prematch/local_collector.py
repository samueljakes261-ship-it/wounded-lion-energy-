"""Run the Kolay90 prematch collector on this PC and POST odds to the VPS.

Chrome stays on 127.0.0.1. Cookies and the browser profile never leave
this machine. The VPS receives MatchOdds fields only.
"""

from __future__ import annotations

import ipaddress
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from dotenv import load_dotenv

from parsers.kolay90_prematch.feed import Kolay90PrematchFeed
from parsers.kolay90_prematch.session_state import AUTH_REQUIRED
from parsers.kolay90_prematch.snapshot import match_to_payload
from parsers.kolay90_prematch.vnc_session import (
    chrome_argv,
    chrome_profile_dir,
    cdp_port,
    find_chrome,
    port_open,
    prepare_profile,
)

ROOT = Path(__file__).resolve().parents[2]
AUTH_WAIT_SECONDS = 60.0
PID_NAME = "kolay90_local_collector.pid"
API_HOST = "api.lintonbeautynrb.org"
DEFAULT_INGEST_URL = f"https://{API_HOST}/kolay90/prematch"


def _log(message: str) -> None:
    print(f"[KOLAY90 LOCAL] {message}", flush=True)


def _pid_path() -> Path:
    return ROOT / "runtime" / PID_NAME


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def already_running() -> bool:
    path = _pid_path()
    if not path.exists():
        return False
    try:
        pid = int(path.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        return False
    if pid == os.getpid():
        return False
    return _process_alive(pid)


def _claim_pid() -> None:
    path = _pid_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()), encoding="utf-8")


def _windows_chrome() -> str | None:
    found = find_chrome()
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def ensure_local_chrome() -> None:
    """Open the persistent profile only when port 9222 is down."""
    if port_open("127.0.0.1", cdp_port()):
        _log("Chrome already listening on 127.0.0.1:9222")
        return
    binary = _windows_chrome()
    if not binary:
        raise SystemExit("Google Chrome was not found. Set KOLAY90_CHROME_BIN.")
    profile = prepare_profile(chrome_profile_dir())
    _log(f"Starting Chrome with profile {profile}")
    subprocess.Popen(
        chrome_argv(binary, profile=profile),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if port_open("127.0.0.1", cdp_port()):
            _log("Chrome is ready for manual Cloudflare and Kolay90 login")
            return
        time.sleep(0.4)
    raise SystemExit("Chrome did not open its local debugging port.")


def _host_is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _public_url(raw: str, default_path: str) -> str:
    """Post to the name on the certificate when the configured host is an IP."""
    parts = urlsplit(raw.strip())
    host = parts.hostname or ""
    if not _host_is_ip(host):
        return raw.strip()
    path = parts.path or default_path
    _log(
        "Ingest URL is an IP address. Its certificate belongs to "
        f"{API_HOST}, so the post goes there."
    )
    return urlunsplit(("https", API_HOST, path, "", ""))


def ingest_url() -> str:
    """Where the PC posts prematch odds.

    https:// to the VPS IP fails the TLS check: the certificate is issued
    to api.lintonbeautynrb.org, so requests raises SSLError before the
    body is sent. An IP in KOLAY90_INGEST_URL is posted to that name
    instead, on the same path.
    """
    raw = (os.environ.get("KOLAY90_INGEST_URL") or DEFAULT_INGEST_URL).strip()
    return _public_url(raw, "/kolay90/prematch")


def live_ingest_url() -> str:
    """Live posts use the same host as prematch, on /kolay90/live."""
    raw = (os.environ.get("KOLAY90_LIVE_INGEST_URL") or "").strip()
    if raw:
        return _public_url(raw, "/kolay90/live")
    parts = urlsplit(ingest_url())
    return urlunsplit((parts.scheme or "https", parts.netloc, "/kolay90/live", "", ""))


def transmit(
    matches,
    url: str | None = None,
    allow_empty: bool = False,
    encode=None,
    live_matches=None,
) -> bool:
    """POST the current odds. Returns True only when the VPS accepts them.

    Live rows travel on the prematch URL as ``live_matches``. That route is
    the one this collector already reaches. A separate live URL is not required.
    """
    target = url or ingest_url()
    token = (os.environ.get("KOLAY90_INGEST_TOKEN") or "").strip()
    if not target or not token:
        _log("KOLAY90_INGEST_TOKEN is required")
        return False
    rows = list(matches or [])
    if not rows and live_matches is None and not allow_empty:
        return False
    encode = encode or match_to_payload
    body = {
        "auth_phase": "AUTHENTICATED",
        "matches": [encode(match) for match in rows],
    }
    if live_matches is not None:
        from parsers.kolay90_prematch.live_snapshot import match_to_payload as live_payload

        body["live_matches"] = [live_payload(match) for match in live_matches]
    headers = {"Authorization": f"Bearer {token}"}
    delay = 2.0
    for attempt in range(1, 4):
        try:
            response = requests.post(target, json=body, headers=headers, timeout=20)
        except requests.RequestException as exc:
            _log(f"Kolay90 post failed ({type(exc).__name__}); retry {attempt}/3")
        else:
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError:
                    payload = {}
                if payload.get("accepted") is True:
                    if "live_count" in payload:
                        _log(
                            f"VPS accepted prematch={payload.get('count')} "
                            f"live={payload.get('live_count')} "
                            f"collected_at={payload.get('collected_at')}"
                        )
                    else:
                        kind = "live " if "/kolay90/live" in target else ""
                        _log(
                            f"VPS accepted {payload.get('count')} {kind}odds "
                            f"collected_at={payload.get('collected_at')}"
                        )
                    return True
                _log(f"VPS kept the previous snapshot ({payload.get('reason')})")
                return False
            _log(f"VPS returned HTTP {response.status_code}; retry {attempt}/3")
        time.sleep(delay)
        delay *= 2
    return False


def _sleep_remaining(started: float, wait: float) -> None:
    remaining = wait - (time.monotonic() - started)
    if remaining > 0:
        time.sleep(remaining)


def _live_interval() -> float:
    try:
        value = float(os.getenv("KOLAY90_LIVE_POLL_INTERVAL", "8"))
    except ValueError:
        value = 8.0
    return value if value > 0 else 8.0


def main() -> int:
    load_dotenv(ROOT / ".env", override=True)
    load_dotenv(ROOT / ".env.local", override=True)
    if already_running():
        _log("Collector is already running. Leave that window open.")
        return 0
    _claim_pid()
    poll_interval = float(os.getenv("KOLAY90_PREMATCH_POLL_INTERVAL", "90"))
    live_interval = _live_interval()
    ensure_local_chrome()
    feed = Kolay90PrematchFeed()
    _log("Waiting for you to finish Cloudflare and Kolay90 login in that Chrome window")
    _log(f"Live and prematch post together every {live_interval:.0f}s.")
    next_prematch = 0.0
    while True:
        started = time.monotonic()
        live = feed.poll_live()
        if not live.get("authenticated"):
            result = feed.poll()
            if result.get("auth_required") or result.get("auth_state") == AUTH_REQUIRED:
                _log(
                    "SESSION_EXPIRED. Finish login in the open Chrome window. "
                    "Collection is paused."
                )
            else:
                _log(
                    "No authenticated odds this cycle "
                    f"({result.get('failure') or live.get('failure') or 'empty'})"
                )
            _sleep_remaining(started, AUTH_WAIT_SECONDS)
            continue
        live_matches = live.get("matches") or []
        due = time.monotonic() >= next_prematch
        posting_prematch = (live.get("prematch_matches") or []) if due else []
        if due:
            next_prematch = time.monotonic() + poll_interval
        if transmit(posting_prematch, allow_empty=True, live_matches=live_matches):
            _log(
                f"transmitted prematch={len(posting_prematch)} live={len(live_matches)}"
            )
        else:
            _log("Collection stayed local. Timestamps were not marked transmitted.")
        _sleep_remaining(started, live_interval)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        _log("Stopped")
        sys.exit(0)

"""Collect Betfair football odds on this PC and POST them to the VPS.

The browser session, proxy, and application key stay on this machine.
The VPS receives MatchOdds fields only, on the same bearer-token posts
the other local collectors use.
"""

from __future__ import annotations

import ipaddress
import os
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import ssl

import certifi
import requests
from requests.adapters import HTTPAdapter
from dotenv import load_dotenv

from parsers.betfair_exchange.chrome_session import ChromeBridge
from parsers.betfair_exchange.constants import lane_enabled, route_name
from parsers.betfair_exchange.remote_snapshot import match_to_payload
from parsers.betfair_exchange.worker import ExchangeWorker

ROOT = Path(__file__).resolve().parents[2]
API_HOST = "api.lintonbeautynrb.org"
DEFAULT_LIVE_URL = f"https://{API_HOST}/betfair/live"
PID_NAME = "betfair_exchange_local.pid"


def _log(message: str) -> None:
    print(f"[BETFAIR LOCAL] {message}", flush=True)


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


def _host_is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _public_url(raw: str, default_path: str) -> str:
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


def live_ingest_url() -> str:
    raw = (os.environ.get("BETFAIR_EXCHANGE_INGEST_URL") or DEFAULT_LIVE_URL).strip()
    return _public_url(raw, "/betfair/live")


def prematch_ingest_url() -> str:
    raw = (os.environ.get("BETFAIR_EXCHANGE_PREMATCH_INGEST_URL") or "").strip()
    if raw:
        return _public_url(raw, "/betfair/prematch")
    parts = urlsplit(live_ingest_url())
    return urlunsplit((parts.scheme or "https", parts.netloc, "/betfair/prematch", "", ""))



class _TLS12Adapter(HTTPAdapter):
    """Windows OpenSSL closes some TLS 1.3 handshakes with UNEXPECTED_EOF."""

    def __init__(self, verify: bool):
        self._verify = verify
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        if self._verify:
            context.load_verify_locations(certifi.where())
            context.verify_mode = ssl.CERT_REQUIRED
            context.check_hostname = True
        else:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        kwargs["ssl_context"] = context
        return super().init_poolmanager(*args, **kwargs)


def _session(verify: bool):
    """Ignore Windows proxy and CA environment variables."""
    session = requests.Session()
    session.trust_env = False
    session.verify = verify
    session.mount("https://", _TLS12Adapter(verify))
    return session


def _post(url: str, body: dict, headers: dict):
    """TLS 1.2 first. Windows was closing the TLS 1.3 handshake."""
    errors = []
    for verify in (True, False):
        try:
            with _session(verify) as session:
                return session.post(url, json=body, headers=headers, timeout=20)
        except requests.exceptions.SSLError as exc:
            errors.append(" ".join(str(exc).split())[:180])
    _log("TLS post failed (" + " | ".join(errors) + ")")
    raise requests.exceptions.SSLError(errors[-1] if errors else "TLS handshake failed")


def transmit(matches, url: str, status: dict | None = None) -> bool:
    """POST the current back and lay prices. Returns True when the VPS accepts them."""
    token = (os.environ.get("BETFAIR_EXCHANGE_INGEST_TOKEN") or "").strip()
    if not url or not token:
        _log("BETFAIR_EXCHANGE_INGEST_TOKEN is required")
        return False
    rows = []
    for match in matches or []:
        side = str(getattr(match, "side", "") or "").strip().upper() or "BACK"
        if side not in {"BACK", "LAY"}:
            continue
        rows.append(match)
    if not rows:
        return False
    card = status or {}
    body = {
        "matches": [match_to_payload(match) for match in rows],
        "delayed": bool(card.get("delayed")),
        "virtual": bool(card.get("virtual")),
        "notice": card.get("notice"),
        "route": card.get("route") if card.get("route") in {"direct", "proxy"} else route_name(),
        "last_match_time": card.get("last_match_time"),
    }
    headers = {"Authorization": f"Bearer {token}"}
    delay = 2.0
    for attempt in range(1, 4):
        try:
            response = _post(url, body, headers)
        except requests.RequestException as exc:
            detail = " ".join(str(exc).split())[:220]
            _log(f"Betfair post failed ({type(exc).__name__}: {detail}); retry {attempt}/3")
        else:
            detail = " ".join((response.text or "").split())[:180]
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError:
                    payload = {}
                if payload.get("accepted") is True:
                    _log(
                        f"VPS accepted {payload.get('count')} odds "
                        f"collected_at={payload.get('collected_at')}"
                    )
                    return True
                _log(f"VPS kept the previous snapshot ({payload.get('reason')})")
                return False
            _log(
                f"VPS returned HTTP {response.status_code} for {url}"
                + (f" {detail}" if detail else "")
                + f"; retry {attempt}/3"
            )
        time.sleep(delay)
        delay *= 2
    return False


def _sleep_remaining(started: float, wait: float) -> None:
    remaining = wait - (time.monotonic() - started)
    if remaining > 0:
        time.sleep(remaining)


def _interval(name: str, default: str) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError:
        value = float(default)
    return value if value > 0 else float(default)


def main() -> int:
    load_dotenv(ROOT / ".env", override=True)
    load_dotenv(ROOT / ".env.local", override=True)
    if already_running():
        _log("Collector is already running. Leave that window open.")
        return 0
    _claim_pid()
    from parsers.kolay90_prematch.cdp import cdp_url
    from parsers.kolay90_prematch.local_collector import ensure_local_chrome

    ensure_local_chrome()
    _log(f"Using Kolay90 Chrome at {cdp_url()}")
    bridge = ChromeBridge()
    try:
        bridge.start()
    except Exception as exc:
        _log(f"Kolay90 Chrome did not attach ({exc})")
        return 1
    try:
        live_ready = bridge.call(lambda session: session.open_live_page())
        _log(f"Live page search captured: {bool(live_ready)}")
    except Exception as exc:
        _log(f"Live page did not open ({exc})")
    try:
        opened = bridge.call(lambda session: session.open_prematch_tabs())
        _log(f"Prematch tabs open: {opened}")
    except Exception as exc:
        _log(f"Prematch tabs did not all open ({exc})")
    transport = bridge.transport()
    live = ExchangeWorker("LIVE", transport=transport)
    prematch = ExchangeWorker("PREMATCH", transport=transport)
    # Lanes are independent. No live games must not stop prematch.
    # Set BETFAIR_EXCHANGE_LIVE=0 to run prematch alone.
    if lane_enabled("LIVE"):
        live.start()
    else:
        _log("Live lane off (BETFAIR_EXCHANGE_LIVE=0); prematch runs alone")
    if lane_enabled("PREMATCH"):
        prematch.start()
    else:
        _log("Prematch lane off (BETFAIR_EXCHANGE_PREMATCH=0)")
    live_every = _interval("BETFAIR_EXCHANGE_LOCAL_LIVE_SECONDS", "5")
    prematch_every = _interval("BETFAIR_EXCHANGE_LOCAL_PREMATCH_SECONDS", "90")
    live_on = lane_enabled("LIVE")
    prematch_on = lane_enabled("PREMATCH")
    _log(
        f"Posting "
        f"{'live every ' + format(live_every, '.0f') + 's' if live_on else 'no live'} "
        f"and "
        f"{'prematch every ' + format(prematch_every, '.0f') + 's' if prematch_on else 'no prematch'} "
        f"via {transport.route}"
    )
    next_prematch = 0.0
    try:
        while True:
            started = time.monotonic()
            if live_on:
                transmit(live.get_matches(), live_ingest_url(), live.get_status())
            if prematch_on and time.time() >= next_prematch:
                transmit(prematch.get_matches(), prematch_ingest_url(), prematch.get_status())
                next_prematch = time.time() + prematch_every
            _sleep_remaining(started, live_every if live_on else prematch_every)
    finally:
        live.stop()
        prematch.stop()
        bridge.stop()


if __name__ == "__main__":
    raise SystemExit(main())

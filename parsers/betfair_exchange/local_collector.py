"""Collect Betfair football odds on this PC and POST them to the VPS.

The browser session, proxy, and application key stay on this machine.
The VPS receives MatchOdds fields only, on the same bearer-token posts
the other local collectors use.
"""

from __future__ import annotations

import ipaddress
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import shutil
import ssl
import subprocess
import tempfile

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
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            size = wintypes.DWORD(512)
            buf = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return False
            return "python" in buf.value.lower()
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except (OSError, SystemError):
        return False
    return True


def already_running() -> bool:
    path = _pid_path()
    if not path.exists():
        return False
    try:
        pid = int(path.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        path.unlink(missing_ok=True)
        return False
    if pid == os.getpid() or not _process_alive(pid):
        path.unlink(missing_ok=True)
        return False
    _log(f"Collector pid {pid} is still running")
    return True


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



class _CurlResponse:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text

    def json(self):
        return json.loads(self.text or "{}")


def _curl_post(url: str, body: dict, headers: dict, insecure: bool):
    curl = shutil.which("curl") or shutil.which("curl.exe")
    if not curl:
        raise requests.exceptions.SSLError("curl.exe is not on PATH")
    payload = json.dumps(body).encode("utf-8")
    with tempfile.NamedTemporaryFile(delete=False) as handle:
        handle.write(payload)
        path = handle.name
    command = [
        curl,
        "--silent",
        "--show-error",
        "--ssl-no-revoke",
        "--max-time",
        "25",
        "--output",
        "-",
        "--write-out",
        "\n%{http_code}",
        "--header",
        "Content-Type: application/json",
    ]
    for name, value in headers.items():
        command.extend(["--header", f"{name}: {value}"])
    if insecure:
        command.append("--insecure")
    command.extend(["--data-binary", f"@{path}", url])
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            timeout=30,
            check=False,
        )
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    output = (completed.stdout or b"").decode("utf-8", "replace")
    if completed.returncode != 0:
        detail = (completed.stderr or b"").decode("utf-8", "replace").strip()
        raise requests.exceptions.SSLError(detail or f"curl exit {completed.returncode}")
    text, _, status = output.rpartition("\n")
    try:
        code = int(status.strip() or "0")
    except ValueError:
        text, code = output, 0
    return _CurlResponse(code, text)


def _probe(url: str) -> None:
    """One plain status check, so a dead path is obvious."""
    curl = shutil.which("curl") or shutil.which("curl.exe")
    if not curl:
        return
    status_url = url.split("/betfair/", 1)[0] + "/status"
    completed = subprocess.run(
        [curl, "--silent", "--ssl-no-revoke", "--max-time", "15", "--output", "NUL", "--write-out", "%{http_code}", status_url],
        capture_output=True,
        timeout=20,
        check=False,
    )
    detail = (completed.stderr or b"").decode("utf-8", "replace").strip()
    _log(f"API status probe {status_url} -> {(completed.stdout or b'').decode().strip() or completed.returncode} {detail}")


def _post(url: str, body: dict, headers: dict):
    """Use Windows curl without forcing a TLS version."""
    if not getattr(_post, "probed", False):
        _probe(url)
        _post.probed = True
    errors = []
    for insecure in (False, True):
        try:
            return _curl_post(url, body, headers, insecure)
        except requests.exceptions.SSLError as exc:
            errors.append(" ".join(str(exc).split())[:180])
    _log("curl post failed (" + " | ".join(errors) + ")")
    raise requests.exceptions.SSLError(errors[-1] if errors else "curl post failed")



def _price(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "  -  "
    if number <= 1:
        return "  -  "
    return f"{number:5.2f}"


_live_response = 0


def _response_mark() -> str:
    global _live_response
    _live_response += 1
    return f"========== RESPONSE {_live_response} =========="


def _flag_lines(worker) -> list[str]:
    report = getattr(worker, "last_flag_report", None) if worker is not None else None
    return list(report or [])


def report_live(worker) -> None:
    """Print every discovered in-play match, with BACK and LAY when priced."""
    rows = worker._book.catalogue() if worker is not None else []
    mark = _response_mark()
    flags = _flag_lines(worker)
    if rows and all(stored.book is None for stored in rows):
        _log(f"LIVE board: {len(rows)} discovered, prices not back from Chrome yet")
        if flags:
            print("\n".join(flags), flush=True)
        print(mark, flush=True)
        return
    if not rows:
        if worker is not None and getattr(worker, "cycling", False):
            _log("LIVE board: refreshing in-play prices, previous book kept")
        else:
            _log("LIVE board: no in-play matches discovered yet")
        if flags:
            print("\n".join(flags), flush=True)
        print(mark, flush=True)
        return
    priced = 0
    lines = [f"LIVE board: {len(rows)} discovered match(es)"]
    lines.append("match                          side   home   draw   away")
    for stored in rows:
        info = stored.info
        name = f"{info.home or '?'} vs {info.away or '?'}"
        if len(name) > 30:
            name = name[:29] + "…"
        book = stored.book
        if book is None:
            lines.append(f"{name:<30} BACK  awaiting prices")
            lines.append(f"{name:<30} LAY   awaiting prices")
            lines.append("-" * 62)
            continue
        from parsers.betfair_exchange.catalogue import runners_role
        from parsers.betfair_exchange.prices import best_back, best_lay

        for side, picker in (("BACK", best_back), ("LAY", best_lay)):
            values = []
            complete = True
            for role in ("HOME", "DRAW", "AWAY"):
                runner = runners_role(info.runners, role)
                if runner is None:
                    complete = False
                    values.append("  -  ")
                    continue
                level = picker(book.runners.get(runner.selection_id))
                if level is None:
                    complete = False
                    values.append("  -  ")
                else:
                    values.append(_price(level.price))
            if complete:
                priced += 1
            lines.append(f"{name:<30} {side:<5} {'  '.join(values)}")
        lines.append("-" * 62)
    lines[0] = f"LIVE board: {len(rows)} discovered, {priced} priced side(s)"
    lines.extend(flags)
    lines.append(mark)
    print("\n".join(lines), flush=True)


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
        _log("Betfair post skipped: no publishable matches")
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
    legacy = os.getenv("BETFAIR_EXCHANGE_LEGACY", "").strip() == "1"
    if not legacy:
        from parsers.betfair_exchange.lanes import CollectorLanes

        lanes = CollectorLanes(bridge)
        lanes.start()
        _log("Using reconstructed live poll and competition-batch prematch")
        live_on = lane_enabled("LIVE")
        prematch_on = lane_enabled("PREMATCH")
        live_every = _interval("BETFAIR_EXCHANGE_LOCAL_LIVE_SECONDS", "5")
        prematch_every = _interval("BETFAIR_EXCHANGE_LOCAL_PREMATCH_SECONDS", "180")
        next_prematch = 0.0
        try:
            while True:
                started = time.monotonic()
                if live_on:
                    report_live(lanes.live_view)
                    transmit(lanes.live_matches(), live_ingest_url(), lanes.live_status())
                if prematch_on and time.time() >= next_prematch:
                    transmit(
                        lanes.prematch_matches(),
                        prematch_ingest_url(),
                        lanes.prematch_status(),
                    )
                    next_prematch = time.time() + prematch_every
                _sleep_remaining(started, live_every if live_on else prematch_every)
        finally:
            lanes.stop()
            bridge.stop()
        return 0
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
                live_matches = live.get_matches()
                report_live(live)
                transmit(live_matches, live_ingest_url(), live.get_status())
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

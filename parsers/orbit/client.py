import asyncio
import json
import random
import string
from urllib.parse import urlparse

import websockets

from config import ORBIT_COOKIES
from parsers.orbit.proxy import (
    log_acquisition_mode,
    proxy_urls,
    python_socks_url,
    reached_http_response,
)

# config.ORBIT_WS_URL hardcodes a specific SockJS server-id/session-id
# pair (".../multiple-market-prices/610/2a9f9a94-.../websocket") that
# was captured from a single past browser session. SockJS session ids
# are single-use/ephemeral -- reusing an old one after that original
# connection ended causes the server to silently drop the opening
# handshake (observed: connect() then TimeoutError, no error frame).
# A fresh, randomly-generated server-id/session-id pair on the SAME
# base path works immediately as long as ORBIT_COOKIES is still a
# valid authenticated session (verified live). So we only reuse the
# fixed base path from config and generate the volatile suffix here,
# every time connect() is called (including on reconnects).
ORBIT_WS_BASE = (
    "wss://www.orbitxch.com/customer/ws/multiple-market-prices"
)

# Returned by receive() for a SockJS heartbeat ("h"). Distinct from a
# market-price payload (those always carry "marketDefinition") so the
# feed can treat heartbeats as connection liveness without pretending
# they are odds updates.
ORBIT_HEARTBEAT = {"__orbit_internal__": "heartbeat"}


def _fresh_sockjs_path() -> str:
    server_id = str(random.randint(0, 999)).zfill(3)
    session_id = "".join(
        random.choices(string.ascii_letters + string.digits, k=8)
    )
    return f"{ORBIT_WS_BASE}/{server_id}/{session_id}/websocket"


def is_orbit_heartbeat(frame) -> bool:
    return isinstance(frame, dict) and frame.get("__orbit_internal__") == "heartbeat"


def _coerce_market(item):
    if not isinstance(item, dict):
        return None
    if "id" not in item and item.get("marketId") not in (None, ""):
        item = dict(item)
        item["id"] = item["marketId"]
    return item


def decode_wire_message(message):
    """Turn one SockJS frame into logical messages.

    A price update often arrives as a JSON list, or as several markets
    inside one ``a[...]`` frame. Reading only the first element dropped
    the prices, so the workers never published and the dashboard stayed
    on STARTING.
    """
    if isinstance(message, bytes):
        message = message.decode("utf-8", "replace")
    if not isinstance(message, str):
        return []
    if message == "o":
        return []
    if message == "h":
        return [ORBIT_HEARTBEAT]
    if message.startswith("c"):
        return [None]

    payloads = []
    if message.startswith("a"):
        try:
            outer = json.loads(message[1:])
        except ValueError:
            return []
        if not isinstance(outer, list):
            outer = [outer]
        for item in outer:
            payloads.extend(_payload_messages(item))
        return payloads
    try:
        return _payload_messages(json.loads(message))
    except ValueError:
        return []


def _payload_messages(item):
    if isinstance(item, str):
        try:
            item = json.loads(item)
        except ValueError:
            return []
    if isinstance(item, list):
        messages = []
        for part in item:
            messages.extend(_payload_messages(part))
        return messages
    if isinstance(item, dict) and isinstance(item.get("mc"), list):
        return [
            market
            for change in item["mc"]
            if (market := _coerce_market(change)) is not None
        ]
    market = _coerce_market(item)
    return [market] if market is not None else []


_WS_HEADERS = {
    "Origin": "https://www.orbitxch.com",
    "Cookie": ORBIT_COOKIES,
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/150.0.0.0 Safari/537.36"
    ),
}


async def open_orbit_websocket(url, *, ping_interval, ping_timeout):
    """Connect the Orbit SockJS URL. Proxy is applied only when configured."""
    log_acquisition_mode()
    connect_kwargs = {
        "additional_headers": _WS_HEADERS,
        "open_timeout": 15,
        "ping_interval": ping_interval,
        "ping_timeout": ping_timeout,
        # websockets treats a missing proxy as "use HTTP_PROXY". That
        # default stalls both Orbit handshakes on this host. Direct
        # mode stays direct. The SOCKS socket below is the only proxy.
        "proxy": None,
    }
    proxies = proxy_urls()
    if proxies:
        last_error: Exception | None = None
        for proxy_url in proxies:
            try:
                return await _connect_through_proxy(url, proxy_url, connect_kwargs)
            except Exception as exc:
                status = _http_status(exc)
                if status is not None and status != 403:
                    raise
                last_error = exc
                print(
                    "[ORBIT] proxy connection failed "
                    f"({type(exc).__name__})"
                )
        if last_error is not None:
            raise last_error
    return await websockets.connect(url, **connect_kwargs)


def _http_status(exc: BaseException):
    if not reached_http_response(exc):
        return None
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


async def _connect_through_proxy(url, proxy_url, connect_kwargs):
    """Open the SockJS socket through ORBIT_SOCKS5_PROXY.

    The socket is closed if the handshake fails so a retry cannot leak it.
    """
    dest = urlparse(url)
    dest_host = dest.hostname
    dest_port = dest.port or 443
    from python_socks.sync import Proxy

    def _open_socks():
        return Proxy.from_url(python_socks_url(proxy_url)).connect(
            dest_host,
            dest_port,
            timeout=15,
        )

    sock = await asyncio.to_thread(_open_socks)
    try:
        if hasattr(sock, "setblocking"):
            sock.setblocking(False)
        kwargs = dict(connect_kwargs)
        kwargs["sock"] = sock
        kwargs["server_hostname"] = dest_host
        return await websockets.connect(url, **kwargs)
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


class OrbitWebSocketClient:
    def __init__(self):
        self.ws = None
        self._inbound: asyncio.Queue = asyncio.Queue()
        self._pending: list = []
        self._reader: asyncio.Task | None = None
        self._reader_closed = False

    async def connect(self):
        url = _fresh_sockjs_path()

        print("[ORBIT] Connecting websocket...")

        self.ws = await open_orbit_websocket(
            url,
            ping_interval=20,
            ping_timeout=20,
        )
        await self._confirm_open()

    async def _confirm_open(self):
        """Read the SockJS open frame, then keep reading in the background.

        Subscribing every market before the first recv filled the TCP
        window. send() then waited forever, and both workers stayed on
        the dashboard's STARTING badge because no price was ever published.
        """
        open_frame = await asyncio.wait_for(self.ws.recv(), timeout=10)
        if open_frame != "o":
            raise ConnectionError(
                f"Expected SockJS open frame 'o', got: {open_frame!r}"
            )
        self._reader_closed = False
        self._start_reader()
        print("[ORBIT] Websocket connected")

    def _start_reader(self):
        if self._reader is not None and not self._reader.done():
            return
        self._reader = asyncio.create_task(self._read_loop(), name="orbit-ws-reader")

    async def _read_loop(self):
        try:
            while self.ws is not None and not self._reader_closed:
                message = await self.ws.recv()
                await self._inbound.put(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._reader_closed:
                await self._inbound.put(exc)

    async def subscribe(self, market_id: str, event_id: str):
        payload = json.dumps(
            [
                json.dumps(
                    [
                        {
                            "marketId": str(market_id),
                            "eventId": str(event_id),
                            "applicationType": "WEB",
                        }
                    ]
                )
            ]
        )

        await asyncio.wait_for(self.ws.send(payload), timeout=10)

    async def receive(self):
        while True:
            if self._pending:
                return self._pending.pop(0)
            message = await self._inbound.get()
            if isinstance(message, Exception):
                raise message
            decoded = decode_wire_message(message)
            if not decoded:
                continue
            if decoded[0] is None:
                print(f"[ORBIT] Socket closed by server: {message}")
            self._pending.extend(decoded[1:])
            return decoded[0]

    async def close(self):
        self._reader_closed = True
        reader = self._reader
        self._reader = None
        if reader is not None:
            reader.cancel()
            try:
                await reader
            except (asyncio.CancelledError, Exception):
                pass
        if self.ws:
            await self.ws.close()
            self.ws = None


async def demo():
    client = OrbitWebSocketClient()

    await client.connect()

    await client.subscribe(
        "1.260338641",
        "35856607",
    )

    while True:
        msg = await client.receive()

        if msg:
            print(json.dumps(msg, indent=2))


if __name__ == "__main__":
    asyncio.run(demo())

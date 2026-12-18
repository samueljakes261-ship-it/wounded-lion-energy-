"""Read Onwin odds from every Chrome target, including the sportsbook frame.

Playwright's page session does not see an out-of-process frame. Chrome
will attach those targets on the browser socket when auto-attach is on.
Silence on that socket is normal. Only a closed socket means it died.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time
from urllib.parse import urlparse

from experiments.onwin_vps.listen import replay_headers
from parsers.onwin.local_collector import feed_kind, sports_bodies


def lane_for_target(url: str) -> str:
    lowered = (url or "").lower()
    if "sportsbook/prelive" in lowered or "sportsbook/prematch" in lowered:
        return "prematch"
    if "sportsbook/live" in lowered:
        return "live"
    return ""


def read_available(sock) -> bytes | None:
    """Return new bytes. b'' means nothing is waiting. None means the socket closed."""
    try:
        chunk = sock.recv(1 << 16)
    except (TimeoutError, BlockingIOError, InterruptedError, socket.timeout):
        return b""
    except OSError as exc:
        if getattr(exc, "errno", None) in (11, 35, 10035):
            return b""
        return None
    if chunk == b"":
        return None
    return chunk


def encode_client_frame(payload: bytes, mask: bytes, opcode: int = 0x1) -> bytes:
    raw = payload
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(raw)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask)
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(raw))
    return bytes(header) + masked


def take_frames(buf: bytearray) -> list[tuple[bool, int, bytes]]:
    """Pop complete websocket frames. An unfinished frame stays in buf."""
    frames = []
    while True:
        if len(buf) < 2:
            return frames
        first, second = buf[0], buf[1]
        opcode = first & 0x0F
        masked = second & 0x80
        length = second & 0x7F
        offset = 2
        if length == 126:
            if len(buf) < 4:
                return frames
            length = struct.unpack("!H", buf[2:4])[0]
            offset = 4
        elif length == 127:
            if len(buf) < 10:
                return frames
            length = struct.unpack("!Q", buf[2:10])[0]
            offset = 10
        mask = b""
        if masked:
            if len(buf) < offset + 4:
                return frames
            mask = bytes(buf[offset : offset + 4])
            offset += 4
        if len(buf) < offset + length:
            return frames
        payload = bytes(buf[offset : offset + length])
        del buf[: offset + length]
        if mask:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        frames.append((bool(first & 0x80), opcode, payload))


class CdpFrameFeed:
    """Browser-level CDP client. One socket, one thread: the collector loop."""

    def __init__(self):
        self.sock = None
        self.alive = False
        self.buf = bytearray()
        self.commands: list[dict] = []
        self.captures: list[dict] = []
        self.noticed: list[str] = []
        self.targets_seen = 0
        self.last_target_url = ""
        self.lane_url = {"live": "", "prematch": ""}
        self.lane_title = {"live": "", "prematch": ""}
        self._next_id = 0
        self._session_lane: dict[str, str] = {}
        self._session_parent: dict[str, str] = {}
        self._target_session: dict[str, str] = {}
        self._lane_page: dict[str, str] = {}
        self._pending: dict[tuple[str, str], dict] = {}
        self._bodies: dict[int, dict] = {}
        self._fragments: list[bytes] = []
        self._fragment_opcode = 1
        self._socket_buffers: dict[str, str] = {}
        # The last odds request each frame already made. Replayed in the
        # page so a hidden tab keeps receiving prices. Not written out.
        self._feed_calls: dict[tuple[str, str], dict] = {}
        self._replay_at: dict[tuple[str, str], float] = {}
        self._awake_at = 0.0

    def connect(self, ws_url: str) -> None:
        parsed = urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        sock = socket.create_connection((host, port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        sock.sendall(request.encode("ascii"))
        sock.settimeout(5)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise ConnectionError("cdp socket closed during handshake")
            data += chunk
            if len(data) > 65536:
                sock.close()
                raise ConnectionError("cdp handshake too large")
        status = data.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            sock.close()
            raise ConnectionError(status.decode("ascii", "replace"))
        self.sock = sock
        self.buf = bytearray(data.split(b"\r\n\r\n", 1)[1])
        self.alive = True
        sock.settimeout(0)
        try:
            sock.setblocking(False)
        except Exception:
            pass
        self._command("Target.setDiscoverTargets", {"discover": True})
        self._command(
            "Target.setAutoAttach",
            {
                "autoAttach": True,
                "waitForDebuggerOnStart": True,
                "flatten": True,
            },
        )

    def close(self) -> None:
        self.alive = False
        sock = self.sock
        self.sock = None
        if sock is None:
            return
        try:
            sock.close()
        except Exception:
            pass

    def pump(self) -> None:
        if not self.alive or self.sock is None:
            return
        while True:
            chunk = read_available(self.sock)
            if chunk is None:
                self.alive = False
                return
            if chunk == b"":
                break
            self.buf.extend(chunk)
        self._consume()

    def pump_for(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while self.alive and time.monotonic() < end:
            self.pump()
            time.sleep(0.02)

    def take(self) -> list[dict]:
        found = self.captures
        self.captures = []
        return found

    def take_noticed(self) -> list[str]:
        found = self.noticed
        self.noticed = []
        return found

    def handle_message(self, msg: dict) -> None:
        if "id" in msg and ("result" in msg or "error" in msg):
            self._finish_command(msg)
            return
        method = msg.get("method")
        params = msg.get("params") or {}
        parent = msg.get("sessionId")
        if method == "Target.attachedToTarget":
            self._attach(params, parent if isinstance(parent, str) else "")
        elif method == "Target.targetInfoChanged":
            self._target_info(params.get("targetInfo") or {})
        elif method == "Network.requestWillBeSent":
            self._remember_feed_request(params, parent if isinstance(parent, str) else "")
        elif method == "Network.responseReceived":
            self._response(params, parent if isinstance(parent, str) else "")
        elif method == "Network.loadingFinished":
            self._finished(params, parent if isinstance(parent, str) else "")
        elif method == "Network.webSocketFrameReceived":
            self._socket_frame(params, parent if isinstance(parent, str) else "")

    def _assign_lane(self, session_id: str, lane: str) -> None:
        """Give a frame the sportsbook lane, including frames already attached."""
        if not session_id or not lane:
            return
        self._session_lane[session_id] = lane
        for child, parent_id in list(self._session_parent.items()):
            if parent_id == session_id and self._session_lane.get(child) != lane:
                self._assign_lane(child, lane)

    def _attach(self, params: dict, parent: str) -> None:
        child = str(params.get("sessionId") or "")
        if not child:
            return
        info = params.get("targetInfo") or {}
        url = str(info.get("url") or "")
        target_id = str(info.get("targetId") or "")
        if target_id:
            self._target_session[target_id] = child
        if parent:
            self._session_parent[child] = parent
        direct = lane_for_target(url)
        inherited = self._lane_of(parent) if parent else ""
        lane = direct or inherited
        self._session_lane[child] = lane
        if lane:
            self._assign_lane(child, lane)
        if direct:
            self._bind_page(direct, child, info)
            self._remember_page(direct, url, str(info.get("title") or ""))
        self.targets_seen += 1
        if url:
            self.last_target_url = url
        self._command(
            "Network.enable",
            {
                "maxTotalBufferSize": 100 * 1024 * 1024,
                "maxResourceBufferSize": 50 * 1024 * 1024,
            },
            child,
        )
        # A service-worker or memory cache kept serving the opening
        # catalogue after the site had already moved the price.
        self._command("Network.setCacheDisabled", {"cacheDisabled": True}, child)
        self._command("Network.setBypassServiceWorker", {"bypass": True}, child)
        self._command(
            "Target.setAutoAttach",
            {
                "autoAttach": True,
                "waitForDebuggerOnStart": True,
                "flatten": True,
            },
            child,
        )
        # The frame stays paused only until Network is on, then it is
        # released. That catches the live tab's first odds call. Leaving
        # it paused is what stopped later polls.
        self._command("Runtime.runIfWaitingForDebugger", {}, child)

    def _bind_page(self, lane: str, session_id: str, info: dict) -> None:
        """Remember the tab to reload. An iframe must not replace that tab."""
        if not session_id or lane not in self.lane_url:
            return
        target_type = str(info.get("type") or "")
        if target_type == "page" or lane not in self._lane_page:
            self._lane_page[lane] = session_id

    def _lane_of(self, session_id: str) -> str:
        seen: set[str] = set()
        current = session_id
        while current and current not in seen:
            seen.add(current)
            lane = self._session_lane.get(current) or ""
            if lane:
                return lane
            current = self._session_parent.get(current, "")
        return ""

    def _remember_page(self, lane: str, url: str, title: str) -> None:
        if lane not in self.lane_url:
            return
        if url:
            self.lane_url[lane] = url
        if title:
            self.lane_title[lane] = title

    def _target_info(self, info: dict) -> None:
        url = str(info.get("url") or "")
        lane = lane_for_target(url)
        if not lane:
            return
        session_id = self._target_session.get(str(info.get("targetId") or ""), "")
        if session_id:
            self._assign_lane(session_id, lane)
            self._bind_page(lane, session_id, info)
        self._remember_page(lane, url, str(info.get("title") or ""))
        self.last_target_url = url

    def forget_lane_feeds(self, lane: str) -> None:
        """Drop the odds request saved for one tab.

        Reloading the page and then repeating that request fetches the
        catalogue from the day the tab was opened.
        """
        for key in list(self._feed_calls):
            session_id = key[0]
            if self._lane_of(session_id) == lane or self._session_lane.get(session_id) == lane:
                self._feed_calls.pop(key, None)
                self._replay_at.pop(key, None)

    def reload_lane(self, lane: str, url: str = "") -> bool:
        """Reload one sportsbook page without waiting for Playwright.

        The command is sent on the browser socket and the loop keeps
        reading. Waiting on the Playwright connection fills this socket
        and Chrome then stops delivering later odds responses.
        """
        self.forget_lane_feeds(lane)
        session_id = self._lane_page.get(lane)
        if not session_id or not self.alive:
            return False
        if url:
            self._command("Page.navigate", {"url": url}, session_id)
        else:
            self._command("Page.reload", {"ignoreCache": True}, session_id)
        return self.alive

    def nudge_lane(self, lane: str) -> None:
        """Ask Chrome to treat the sportsbook page as visible."""
        session_id = self._lane_page.get(lane)
        if not session_id or not self.alive:
            return
        for method, params in (
            ("Emulation.setFocusEmulationOverride", {"focus": True}),
            ("Emulation.setIdleOverride", {"isUserActive": True, "isScreenUnlocked": True}),
            ("Page.setWebLifecycleState", {"state": "active"}),
        ):
            self._command(method, params, session_id)
            if not self.alive:
                return

    def _remember_feed_request(self, params: dict, session_id: str) -> None:
        request = params.get("request") or {}
        url = str(request.get("url") or "")
        kind = feed_kind(url)
        if not kind or not session_id:
            return
        post = request.get("postData")
        self._feed_calls[(session_id, kind)] = {
            "url": url,
            "method": str(request.get("method") or "GET").upper(),
            "headers": replay_headers(request.get("headers") or {}),
            "body": post if isinstance(post, str) else None,
            "kind": kind,
            "session_id": session_id,
        }

    def keep_page_awake(self) -> None:
        """Tell a background tab it is visible so its own poll continues."""
        now = time.monotonic()
        if now - self._awake_at < 15:
            return
        self._awake_at = now
        sessions = {session for session in self._lane_page.values() if session}
        sessions.update(session for session, _kind in self._feed_calls)
        for session_id in sessions:
            self._command(
                "Runtime.evaluate",
                {"expression": KEEP_AWAKE_JS, "returnByValue": True},
                session_id,
            )

    def replay_saved_feeds(self) -> None:
        """Ask the open document for the odds request it already made.

        A hidden sportsbook stops polling. Reloading it starts Cloudflare
        and the dashboard stays on the last catalogue. The same request,
        from the document that already cleared the check, returns the
        current price.
        """
        now = time.monotonic()
        for key, call in list(self._feed_calls.items()):
            interval = 4.0 if call.get("kind") == "update" else 45.0
            if now - self._replay_at.get(key, 0.0) < interval:
                continue
            session_id = str(call.get("session_id") or "")
            if not session_id or not call.get("url"):
                continue
            self._replay_at[key] = now
            self._command(
                "Runtime.evaluate",
                {
                    "expression": feed_replay_expression(call),
                    "awaitPromise": True,
                    "returnByValue": True,
                },
                session_id,
            )

    def _response(self, params: dict, session_id: str) -> None:
        response = params.get("response") or {}
        url = str(response.get("url") or "")
        request_id = str(params.get("requestId") or "")
        if not request_id or not url:
            return
        if looks_like_feed_url(url):
            self.noticed.append(url)
        kind = feed_kind(url)
        if kind is None or int(response.get("status") or 0) >= 400:
            return
        lane = self._lane_of(session_id) or lane_for_target(url)
        self._pending[(session_id, request_id)] = {
            "url": url,
            "lane": lane,
            "kind": kind,
            "request_id": request_id,
            "session_id": session_id,
        }

    def _finished(self, params: dict, session_id: str) -> None:
        request_id = str(params.get("requestId") or "")
        meta = self._pending.pop((session_id, request_id), None)
        if meta is None:
            return
        command_id = self._command(
            "Network.getResponseBody",
            {"requestId": request_id},
            session_id or None,
        )
        self._bodies[command_id] = meta

    def _finish_command(self, msg: dict) -> None:
        meta = self._bodies.pop(msg.get("id"), None)
        if meta is None:
            return
        if "result" not in msg:
            # One missed body used to drop that price forever. Ask once more.
            if meta.get("retried"):
                return
            meta["retried"] = True
            command_id = self._command(
                "Network.getResponseBody",
                {"requestId": str(meta.get("request_id") or "")},
                meta.get("session_id") or None,
            )
            self._bodies[command_id] = meta
            return
        result = msg.get("result") or {}
        body = result.get("body") or ""
        if result.get("base64Encoded"):
            try:
                body = base64.b64decode(body).decode("utf-8", "replace")
            except Exception:
                return
        if not body:
            return
        try:
            raw = json.loads(body)
        except Exception:
            return
        self.captures.append({
            "url": meta["url"],
            "lane": meta["lane"],
            "raw": raw,
            "kind": meta.get("kind"),
        })

    def _socket_frame(self, params: dict, session_id: str) -> None:
        """The sportsbook pushes the current price on its own socket.

        HTTP get_main_line is the opening catalogue. The page then moves
        the numbers over the websocket. Those frames were ignored, so the
        dashboard kept the catalogue price.
        """
        response = params.get("response") or {}
        try:
            opcode = int(response.get("opcode") or 0)
        except (TypeError, ValueError):
            return
        if opcode not in (0, 1, 2):
            return
        data = response.get("payloadData") or ""
        if not isinstance(data, str) or not data:
            return
        if opcode == 2:
            try:
                data = base64.b64decode(data).decode("utf-8", "replace")
            except Exception:
                return
        request_id = str(params.get("requestId") or session_id or "socket")
        if opcode == 1 or opcode == 2:
            text = data
        else:
            text = self._socket_buffers.get(request_id, "") + data
        raw = socket_json(text)
        if raw is None or not sports_bodies(raw):
            if len(text) < 2_000_000:
                self._socket_buffers[request_id] = text
            return
        self._socket_buffers.pop(request_id, None)
        lane = self._lane_of(session_id) or ""
        self.captures.append({
            "url": "wss://onwin/sumstats.frontserver.command.get_main_line_gap.erisgaming",
            "lane": lane,
            "raw": raw,
            "kind": "update",
        })
        self.noticed.append("wss://onwin/get_main_line_gap.erisgaming")

    def _consume(self) -> None:
        for fin, opcode, payload in take_frames(self.buf):
            if opcode == 0x8:
                self.alive = False
                return
            if opcode == 0x9:
                self._send_text_opcode(payload, 0xA)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                self._fragments = [payload]
            elif opcode == 0x0:
                self._fragments.append(payload)
            else:
                continue
            if fin:
                whole = b"".join(self._fragments)
                self._fragments = []
                if whole:
                    self._accept_text(whole)

    def _accept_text(self, payload: bytes) -> None:
        try:
            msg = json.loads(payload.decode("utf-8", "replace"))
        except Exception:
            return
        if isinstance(msg, dict):
            self.handle_message(msg)

    def _command(self, method: str, params: dict, session_id: str | None = None) -> int:
        self._next_id += 1
        msg = {"id": self._next_id, "method": method, "params": params}
        if session_id:
            msg["sessionId"] = session_id
        self.commands.append(msg)
        if len(self.commands) > 40:
            del self.commands[:-40]
        if self.sock is not None and self.alive:
            self._send_text_opcode(json.dumps(msg).encode("utf-8"), 0x1)
        return self._next_id

    def _send_text_opcode(self, payload: bytes, opcode: int) -> None:
        self._send_frame(encode_client_frame(payload, os.urandom(4), opcode))

    def _send_frame(self, frame: bytes) -> None:
        sock = self.sock
        if sock is None:
            return
        previous = sock.gettimeout()
        try:
            sock.settimeout(2)
            sock.sendall(frame)
        except Exception:
            # A short write leaves a partial websocket frame. Later odds
            # events are then parsed as garbage and dropped. Close the
            # socket so the loop opens a new one.
            self.alive = False
            self.sock = None
            try:
                sock.close()
            except Exception:
                pass
        finally:
            try:
                sock.settimeout(previous)
            except Exception:
                pass


KEEP_AWAKE_JS = """
(() => {
  const define = (obj, prop, value) => {
    try {
      Object.defineProperty(obj, prop, {
        configurable: true,
        get: () => value,
        set: () => {},
      });
    } catch (e) {}
  };
  define(Document.prototype, "hidden", false);
  define(Document.prototype, "visibilityState", "visible");
  define(document, "hidden", false);
  define(document, "visibilityState", "visible");
  try { document.hasFocus = () => true; } catch (e) {}
  try { document.dispatchEvent(new Event("visibilitychange")); } catch (e) {}
  return document.visibilityState || "";
})()
"""


def feed_replay_expression(call: dict) -> str:
    """Fetch one odds request again from the document that already holds the session.

    cache no-store so Chrome cannot answer with the opening catalogue.
    The expression is sent only to that document. It is not logged.
    """
    spec = json.dumps(
        {
            "url": call.get("url") or "",
            "method": call.get("method") or "GET",
            "headers": call.get("headers") or {},
            "body": call.get("body"),
        }
    )
    return (
        "(async () => {"
        f" const spec = JSON.parse({json.dumps(spec)});"
        " const response = await fetch(spec.url, {"
        " method: spec.method || 'GET',"
        " headers: spec.headers || {},"
        " body: spec.body == null ? undefined : spec.body,"
        " credentials: 'include',"
        " cache: 'no-store'"
        " });"
        " await response.arrayBuffer();"
        " return response.status;"
        "})()"
    )


def socket_json(text: str):
    """Decode one sportsbook socket message, including a SockJS array frame."""
    raw = (text or "").strip()
    if not raw:
        return None
    if raw[0] == "a":
        try:
            items = json.loads(raw[1:])
        except Exception:
            items = None
        if isinstance(items, list) and items:
            first = items[0]
            if isinstance(first, str):
                try:
                    return json.loads(first)
                except Exception:
                    return None
            if isinstance(first, (dict, list)):
                return first
    if raw[0] not in "{[":
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def looks_like_feed_url(url: str) -> bool:
    lowered = (url or "").lower()
    return any(token in lowered for token in ("erisgaming", "4297.lol", "538.lol", "api-onwin"))

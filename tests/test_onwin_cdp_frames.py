"""Browser-socket capture of Onwin sportsbook frames. No Chrome required."""

from experiments.onwin_vps.cdp_frames import (
    CdpFrameFeed,
    encode_client_frame,
    read_available,
    take_frames,
)


class _Silent:
    def recv(self, _n):
        raise BlockingIOError

    def gettimeout(self):
        return 0

    def settimeout(self, _timeout):
        return None


class _Closed:
    def recv(self, _n):
        return b""


def test_silence_on_the_browser_socket_is_not_death():
    feed = CdpFrameFeed()
    feed.alive = True
    feed.sock = _Silent()
    feed.pump()
    assert feed.alive is True
    assert read_available(_Silent()) == b""
    assert read_available(_Closed()) is None


def test_partial_websocket_frame_stays_buffered():
    buf = bytearray(bytes([0x81, 5]) + b"hel")
    assert take_frames(buf) == []
    assert bytes(buf) == bytes([0x81, 5]) + b"hel"
    buf.extend(b"lo")
    frames = take_frames(buf)
    assert frames == [(True, 1, b"hello")]
    assert buf == bytearray()


def test_client_frame_round_trip():
    mask = b"\x01\x02\x03\x04"
    frame = encode_client_frame(b"{}", mask)
    frames = take_frames(bytearray(frame))
    assert frames == [(True, 1, b"{}")]


def test_attached_sportsbook_frame_gets_network_enabled_on_its_session():
    feed = CdpFrameFeed()
    feed.handle_message(
        {
            "method": "Target.attachedToTarget",
            "params": {
                "sessionId": "child",
                "waitingForDebugger": True,
                "targetInfo": {
                    "type": "iframe",
                    "url": "https://onwin4921.com/sportsbook/live/main-line/soccer",
                },
            },
        }
    )
    methods = [(item["method"], item.get("sessionId")) for item in feed.commands]
    assert ("Network.enable", "child") in methods
    assert ("Network.setCacheDisabled", "child") in methods
    assert ("Network.setBypassServiceWorker", "child") in methods
    assert ("Runtime.runIfWaitingForDebugger", "child") in methods
    assert feed._session_lane["child"] == "live"
    assert feed.targets_seen == 1


def test_reload_uses_the_sportsbook_page_not_a_blob_frame():
    feed = CdpFrameFeed()
    feed.alive = True
    feed.handle_message(
        {
            "method": "Target.attachedToTarget",
            "params": {
                "sessionId": "page",
                "targetInfo": {
                    "type": "page",
                    "url": "https://onwin4921.com/sportsbook/live/main-line/soccer",
                },
            },
        }
    )
    feed.handle_message(
        {
            "method": "Target.attachedToTarget",
            "sessionId": "page",
            "params": {
                "sessionId": "blob",
                "targetInfo": {"type": "iframe", "url": "blob:https://onwin4921.com/abc"},
            },
        }
    )
    assert feed.reload_lane("live") is True
    reloads = [item for item in feed.commands if item["method"] == "Page.reload"]
    assert reloads[-1]["sessionId"] == "page"


def test_a_frame_attached_before_its_page_inherits_the_lane():
    feed = CdpFrameFeed()
    feed.handle_message(
        {
            "method": "Target.attachedToTarget",
            "sessionId": "page",
            "params": {
                "sessionId": "blob",
                "targetInfo": {"type": "iframe", "url": "blob:https://onwin4921.com/abc"},
            },
        }
    )
    assert feed._session_lane["blob"] == ""
    feed.handle_message(
        {
            "method": "Target.attachedToTarget",
            "params": {
                "sessionId": "page",
                "targetInfo": {
                    "type": "page",
                    "url": "https://onwin4921.com/sportsbook/prelive/main-line/soccer",
                },
            },
        }
    )
    assert feed._session_lane["blob"] == "prematch"


def test_a_short_socket_write_closes_the_feed():
    feed = CdpFrameFeed()
    feed.alive = True

    class Stuck:
        def gettimeout(self):
            return 0

        def settimeout(self, _value):
            return None

        def sendall(self, _data):
            raise TimeoutError("timed out")

        def close(self):
            return None

    feed.sock = Stuck()
    feed._send_frame(b"abc")
    assert feed.alive is False
    assert feed.sock is None


def test_target_info_keeps_the_sportsbook_address():
    feed = CdpFrameFeed()
    feed.handle_message(
        {
            "method": "Target.targetInfoChanged",
            "params": {
                "targetInfo": {
                    "url": "https://onwin4921.com/sportsbook/live/main-line/soccer",
                    "title": "Live soccer",
                }
            },
        }
    )
    assert feed.lane_url["live"].endswith("/sportsbook/live/main-line/soccer")
    assert feed.lane_title["live"] == "Live soccer"


def test_attached_frame_is_released_after_network_is_enabled():
    """Hold a new frame only until Network is on, then let it run.

    The live tab's first odds call happens as the frame starts. Missing
    that call left live_requests at 0. Leaving the frame paused stopped
    later polls.
    """
    feed = CdpFrameFeed()
    feed.handle_message(
        {
            "method": "Target.attachedToTarget",
            "params": {
                "sessionId": "child",
                "waitingForDebugger": True,
                "targetInfo": {
                    "type": "iframe",
                    "url": "https://onwin4921.com/sportsbook/live/main-line/soccer",
                },
            },
        }
    )
    methods = [item["method"] for item in feed.commands]
    assert "Fetch.enable" not in methods
    assert "Fetch.continueResponse" not in methods
    assert methods.index("Network.enable") < methods.index("Runtime.runIfWaitingForDebugger")
    attach = [
        item for item in feed.commands if item["method"] == "Target.setAutoAttach"
    ][-1]
    assert attach["params"]["waitForDebuggerOnStart"] is True


def test_live_navigation_labels_the_blob_frame():
    feed = CdpFrameFeed()
    feed.handle_message(
        {
            "method": "Target.attachedToTarget",
            "params": {
                "sessionId": "live-page",
                "targetInfo": {"targetId": "t-live", "type": "page", "url": "about:blank"},
            },
        }
    )
    feed.handle_message(
        {
            "method": "Target.attachedToTarget",
            "sessionId": "live-page",
            "params": {
                "sessionId": "blob",
                "targetInfo": {
                    "targetId": "t-blob",
                    "type": "iframe",
                    "url": "blob:https://onwin4921.com/abc",
                },
            },
        }
    )
    assert feed._session_lane["blob"] == ""
    feed.handle_message(
        {
            "method": "Target.targetInfoChanged",
            "params": {
                "targetInfo": {
                    "targetId": "t-live",
                    "type": "page",
                    "url": "https://onwin4921.com/sportsbook/live/main-line/soccer",
                    "title": "Live",
                }
            },
        }
    )
    assert feed._session_lane["blob"] == "live"
    assert feed._lane_page["live"] == "live-page"


def test_blank_iframe_keeps_its_parent_lane_and_a_body_is_captured():
    feed = CdpFrameFeed()
    feed._session_lane["parent"] = "prematch"
    feed.handle_message(
        {
            "method": "Target.attachedToTarget",
            "sessionId": "parent",
            "params": {
                "sessionId": "iframe",
                "targetInfo": {"type": "iframe", "url": "about:blank"},
            },
        }
    )
    assert feed._session_lane["iframe"] == "prematch"
    url = (
        "https://api-onwin-tr--prd--sb.538.lol/rpc/"
        "sumstats.frontserver.command.get_main_line.erisgaming"
    )
    feed.handle_message(
        {
            "method": "Network.responseReceived",
            "sessionId": "iframe",
            "params": {"requestId": "9", "response": {"url": url, "status": 200}},
        }
    )
    feed.handle_message(
        {
            "method": "Network.loadingFinished",
            "sessionId": "iframe",
            "params": {"requestId": "9"},
        }
    )
    body_call = [item for item in feed.commands if item["method"] == "Network.getResponseBody"]
    assert body_call and body_call[-1]["sessionId"] == "iframe"
    feed.handle_message(
        {
            "id": body_call[-1]["id"],
            "sessionId": "iframe",
            "result": {"body": '{"sports":{"1":{}}}', "base64Encoded": False},
        }
    )
    captured = feed.take()
    assert captured[0]["lane"] == "prematch"
    assert captured[0]["raw"] == {"sports": {"1": {}}}
    assert url in feed.take_noticed()


def test_a_failed_body_read_is_asked_for_once_more():
    feed = CdpFrameFeed()
    url = (
        "https://api-onwin-tr--prd--sb.538.lol/rpc/"
        "sumstats.frontserver.command.get_main_line.erisgaming"
    )
    feed.handle_message(
        {
            "method": "Network.responseReceived",
            "sessionId": "iframe",
            "params": {"requestId": "9", "response": {"url": url, "status": 200}},
        }
    )
    feed.handle_message(
        {
            "method": "Network.loadingFinished",
            "sessionId": "iframe",
            "params": {"requestId": "9"},
        }
    )
    reads = [item for item in feed.commands if item["method"] == "Network.getResponseBody"]
    feed.handle_message({"id": reads[-1]["id"], "error": {"code": -32000, "message": "No resource"}})
    reads = [item for item in feed.commands if item["method"] == "Network.getResponseBody"]
    assert len(reads) == 2
    assert reads[-1]["params"]["requestId"] == "9"
    feed.handle_message({"id": reads[-1]["id"], "error": {"code": -32000, "message": "No resource"}})
    assert len([item for item in feed.commands if item["method"] == "Network.getResponseBody"]) == 2
    assert feed.take() == []
    feed.handle_message(
        {
            "method": "Network.loadingFinished",
            "sessionId": "iframe",
            "params": {"requestId": "10"},
        }
    )
    feed.handle_message(
        {
            "method": "Network.responseReceived",
            "sessionId": "iframe",
            "params": {"requestId": "11", "response": {"url": url, "status": 200}},
        }
    )
    feed.handle_message(
        {
            "method": "Network.loadingFinished",
            "sessionId": "iframe",
            "params": {"requestId": "11"},
        }
    )
    reads = [item for item in feed.commands if item["method"] == "Network.getResponseBody"]
    feed.handle_message({"id": reads[-1]["id"], "error": {"code": -32000, "message": "No resource"}})
    reads = [item for item in feed.commands if item["method"] == "Network.getResponseBody"]
    feed.handle_message(
        {
            "id": reads[-1]["id"],
            "result": {"body": '{"sports":{"1":{}}}', "base64Encoded": False},
        }
    )
    assert feed.take()[0]["raw"] == {"sports": {"1": {}}}


def test_a_hidden_page_is_asked_again_for_the_odds_request_it_already_made():
    feed = CdpFrameFeed()
    feed.alive = True
    url = (
        "https://api-onwin-tr--prd--sb.538.lol/rpc/"
        "sumstats.frontserver.command.get_main_line_gap.erisgaming"
    )
    feed.handle_message(
        {
            "method": "Network.requestWillBeSent",
            "sessionId": "iframe",
            "params": {
                "request": {
                    "url": url,
                    "method": "POST",
                    "headers": {"x-token": "secret-token", "accept": "application/json"},
                    "postData": "{\"v\":1}",
                }
            },
        }
    )
    feed.replay_saved_feeds()
    replays = [
        item
        for item in feed.commands
        if item["method"] == "Runtime.evaluate" and "no-store" in item["params"]["expression"]
    ]
    assert len(replays) == 1
    assert replays[0]["sessionId"] == "iframe"
    assert url in replays[0]["params"]["expression"]
    assert "secret-token" not in "\n".join(feed.take_noticed())
    feed.replay_saved_feeds()
    replays = [
        item
        for item in feed.commands
        if item["method"] == "Runtime.evaluate" and "no-store" in item["params"]["expression"]
    ]
    assert len(replays) == 1


def test_a_socket_price_is_captured_as_a_gap():
    import json

    from experiments.onwin_vps.cdp_frames import socket_json

    feed = CdpFrameFeed()
    feed._session_lane["iframe"] = "prematch"
    body = {"sports": {"football": {"categories": {}}}}
    feed.handle_message(
        {
            "method": "Network.webSocketFrameReceived",
            "sessionId": "iframe",
            "params": {
                "requestId": "s1",
                "response": {"opcode": 1, "payloadData": json.dumps(body)},
            },
        }
    )
    captured = feed.take()
    assert captured[0]["lane"] == "prematch"
    assert captured[0]["kind"] == "update"
    assert captured[0]["raw"] == body
    wrapped = 'a[' + json.dumps(json.dumps(body)) + ']'
    assert socket_json(wrapped) == body

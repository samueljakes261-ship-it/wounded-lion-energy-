"""
Orbit websocket liveness: SockJS heartbeats must keep the session
alive without being treated as odds updates, and catalogue-refresh
failures must not tear down the price socket.
"""
import asyncio

import pytest

from parsers.orbit.client import ORBIT_HEARTBEAT, decode_wire_message, is_orbit_heartbeat
from parsers.orbit.feed import OrbitFeed


class _QueueClient:
    def __init__(self, frames):
        self._frames = list(frames)
        self.closed = False
        self.subscribe_calls = []

    async def receive(self):
        if not self._frames:
            await asyncio.sleep(0)
            return None
        return self._frames.pop(0)

    async def subscribe(self, market_id, event_id):
        self.subscribe_calls.append((market_id, event_id))

    async def close(self):
        self.closed = True


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _make_feed(frames):
    feed = OrbitFeed()
    feed.client = _QueueClient(frames)
    feed._catalogue["1.1"] = {
        "marketId": "1.1",
        "runners": [
            {"selectionId": 1, "runnerName": "Home FC"},
            {"selectionId": 2, "runnerName": "Away FC"},
            {"selectionId": 3, "runnerName": "The Draw"},
        ],
        "event": {"homeTeam": "Home FC", "awayTeam": "Away FC"},
        "competition": {"name": "Test League"},
        "eventType": {"name": "Soccer"},
        "marketName": "Match Odds",
        "marketStartTime": 1_700_000_000_000,
        "totalMatched": 500.0,
    }
    feed._last_catalogue_refresh = float("inf")
    return feed


@pytest.mark.anyio
async def test_heartbeat_frame_is_liveness_not_odds():
    feed = _make_feed([ORBIT_HEARTBEAT])
    matches = await feed.receive_next()
    assert matches == []
    assert feed.last_frame_kind == "heartbeat"
    assert is_orbit_heartbeat(ORBIT_HEARTBEAT)


@pytest.mark.anyio
async def test_true_socket_close_raises_connection_error():
    feed = _make_feed([])
    with pytest.raises(ConnectionError):
        await feed.receive_next()


def _market(market_id, event_id=9):
    return {
        "marketId": market_id,
        "runners": [
            {"selectionId": 1, "runnerName": "Home FC"},
            {"selectionId": 2, "runnerName": "Away FC"},
            {"selectionId": 3, "runnerName": "The Draw"},
        ],
        "event": {"id": event_id, "name": "Home FC vs Away FC"},
        "competition": {"name": "Test League"},
        "eventType": {"name": "Soccer"},
        "marketName": "Match Odds",
        "marketStartTime": 1_700_000_000_000,
        "totalMatched": 10,
    }


@pytest.mark.anyio
async def test_price_feed_starts_from_the_first_catalogue_page(monkeypatch):
    pages = {
        0: ([_market("1.1")], False),
        1: ([_market("1.2", event_id=10)], True),
    }
    calls = []

    def fake_page(page):
        calls.append(page)
        return pages[page]

    monkeypatch.setattr("parsers.orbit.feed.fetch_live_page", fake_page)
    feed = OrbitFeed()

    async def connect():
        return None

    feed.client.connect = connect
    feed.client.subscribe = _QueueClient([]).subscribe
    subscribed = []

    async def subscribe(market_id, event_id):
        subscribed.append(market_id)

    feed.client.subscribe = subscribe
    count = await feed.connect_and_subscribe()
    assert count == 1
    assert calls == [0]
    assert subscribed == ["1.1"]
    await feed._bootstrap_task
    assert subscribed == ["1.1", "1.2"]
    await feed.close()


@pytest.mark.anyio
async def test_empty_first_page_does_not_look_like_a_live_session(monkeypatch):
    monkeypatch.setattr(
        "parsers.orbit.feed.fetch_live_page",
        lambda page: ([], True),
    )
    monkeypatch.setattr(
        "parsers.orbit.feed.fetch_soccer_inplay_markets",
        lambda: [],
    )
    feed = OrbitFeed()

    async def connect():
        return None

    feed.client.connect = connect
    with pytest.raises(RuntimeError, match="no subscribable markets"):
        await feed.connect_and_subscribe()
    await feed.close()


@pytest.mark.anyio
async def test_named_event_without_home_team_is_still_subscribed(monkeypatch):
    row = _market("1.1")
    row["event"] = {"id": 9, "name": "Home FC vs Away FC"}
    monkeypatch.setattr(
        "parsers.orbit.feed.fetch_live_page",
        lambda page: ([row], True),
    )
    feed = OrbitFeed()

    async def connect():
        return None

    subscribed = []

    async def subscribe(market_id, event_id):
        subscribed.append((market_id, event_id))

    feed.client.connect = connect
    feed.client.subscribe = subscribe
    count = await feed.connect_and_subscribe()
    assert count == 1
    assert subscribed == [("1.1", 9)]
    assert feed._catalogue["1.1"]["event"]["homeTeam"] == "Home FC"
    await feed.close()


@pytest.mark.anyio
async def test_empty_highlights_uses_inplay_rows_from_the_sport_page(monkeypatch):
    monkeypatch.setattr(
        "parsers.orbit.feed.fetch_live_page",
        lambda page: ([], True),
    )
    row = _market("1.9")
    row["inPlay"] = True
    monkeypatch.setattr(
        "parsers.orbit.feed.fetch_soccer_inplay_markets",
        lambda: [row],
    )
    feed = OrbitFeed()

    async def connect():
        return None

    subscribed = []

    async def subscribe(market_id, event_id):
        subscribed.append(market_id)

    feed.client.connect = connect
    feed.client.subscribe = subscribe
    count = await feed.connect_and_subscribe()
    assert count == 1
    assert subscribed == ["1.9"]
    assert feed._inplay_from_sport_page is True
    await feed.close()


@pytest.mark.anyio
async def test_catalogue_refresh_keeps_team_names(monkeypatch):
    raw = _market("1.1")
    raw["event"] = {"id": 9, "name": "Home FC vs Away FC"}
    monkeypatch.setattr(
        "parsers.orbit.feed.get_all_live_markets",
        lambda: [raw],
    )
    feed = OrbitFeed()
    subscribed = []

    async def subscribe(market_id, event_id):
        subscribed.append(market_id)

    feed.client.subscribe = subscribe
    added = await feed._refresh_catalogue()
    assert added == 1
    assert feed._catalogue["1.1"]["event"]["homeTeam"] == "Home FC"
    await feed._refresh_catalogue()
    assert feed._catalogue["1.1"]["event"]["homeTeam"] == "Home FC"
    assert subscribed == ["1.1"]


@pytest.mark.anyio
async def test_catalogue_refresh_failure_does_not_close_socket(monkeypatch):
    feed = _make_feed([ORBIT_HEARTBEAT])
    feed._closed = False

    def boom():
        raise RuntimeError("catalogue rest failed")

    monkeypatch.setattr("parsers.orbit.feed.get_all_live_markets", boom)

    with pytest.raises(RuntimeError):
        await feed._refresh_catalogue()

    assert feed.client.closed is False
    matches = await feed.receive_next()
    assert feed.last_frame_kind == "heartbeat"
    assert matches == []


def test_batched_sockjs_prices_are_all_returned():
    import json

    batch = json.dumps([{"id": "1.1", "rc": []}, {"marketId": "1.2", "rc": []}])
    wire = "a" + json.dumps([batch])
    messages = decode_wire_message(wire)
    assert [item["id"] for item in messages] == ["1.1", "1.2"]

    wrapped = "a" + json.dumps([json.dumps({"mc": [{"id": "1.9", "rc": []}]})])
    assert decode_wire_message(wrapped)[0]["id"] == "1.9"
    assert decode_wire_message("h") == [ORBIT_HEARTBEAT]


@pytest.mark.anyio
async def test_socket_reader_keeps_frames_while_subscribing():
    from parsers.orbit.client import OrbitWebSocketClient

    class FakeWS:
        def __init__(self):
            self.incoming = asyncio.Queue()
            self.sent = []

        async def recv(self):
            return await self.incoming.get()

        async def send(self, payload):
            self.sent.append(payload)

        async def close(self):
            await self.incoming.put(ConnectionError("closed"))

    client = OrbitWebSocketClient()
    socket = FakeWS()
    client.ws = socket
    await socket.incoming.put("o")
    await client._confirm_open()
    await socket.incoming.put("h")
    await client.subscribe("1.1", "9")
    frame = await asyncio.wait_for(client.receive(), timeout=1)
    assert is_orbit_heartbeat(frame)
    assert socket.sent
    await client.close()

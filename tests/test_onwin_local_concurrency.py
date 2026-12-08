"""Live and prematch Onwin collection run on separate threads."""

import json
import threading
import time

from parsers.onwin.local_collector import ConcurrentFeeds
from parsers.onwin.parser import FOOTBALL_SPORT_ID


BODY = b'{"sports": {}}'


def _wait(predicate, timeout=2.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _feeds(on_live, on_prematch, on_live_idle=None, on_prematch_idle=None):
    return ConcurrentFeeds(
        on_live,
        on_live_idle or (lambda: None),
        on_prematch,
        on_prematch_idle or (lambda: None),
    )


def _tree(status):
    return {
        "sports": {
            FOOTBALL_SPORT_ID: {
                "categories": {
                    "c": {
                        "tournaments": {
                            "t": {
                                "events": {
                                    "e": {"diff": {"status": status}},
                                }
                            }
                        }
                    }
                }
            }
        }
    }


def test_live_collection_continues_during_a_slow_prematch_fetch():
    prematch_started = threading.Event()
    release_prematch = threading.Event()
    live_done = threading.Event()

    def on_prematch(item):
        if item is None:
            return
        prematch_started.set()
        release_prematch.wait(timeout=2)

    def on_live(item):
        if item is None:
            return
        live_done.set()

    feeds = _feeds(on_live, on_prematch)
    try:
        feeds.submit("prematch", "snapshot", BODY)
        assert prematch_started.wait(1)
        started = time.perf_counter()
        feeds.submit("live", "update", BODY)
        assert live_done.wait(1)
        elapsed = time.perf_counter() - started
        assert elapsed < 0.3
    finally:
        release_prematch.set()
        feeds.close()


def test_live_submission_continues_during_a_slow_prematch_post():
    entered = threading.Event()
    release = threading.Event()
    live_posts = []

    def on_prematch(item):
        if item is None:
            return
        entered.set()
        release.wait(timeout=2)

    def on_live(item):
        if item is None:
            return
        live_posts.append(time.perf_counter())

    feeds = _feeds(on_live, on_prematch)
    try:
        feeds.submit("prematch", "snapshot", BODY)
        assert entered.wait(1)
        feeds.submit("live", "snapshot", BODY)
        assert _wait(lambda: len(live_posts) == 1)
    finally:
        release.set()
        feeds.close()


def test_prematch_continues_during_a_slow_live_post():
    entered = threading.Event()
    release = threading.Event()
    prematch_posts = []

    def on_live(item):
        if item is None:
            return
        entered.set()
        release.wait(timeout=2)

    def on_prematch(item):
        if item is None:
            return
        prematch_posts.append(item[1])

    feeds = _feeds(on_live, on_prematch)
    try:
        feeds.submit("live", "update", BODY)
        assert entered.wait(1)
        feeds.submit("prematch", "snapshot", BODY)
        assert _wait(lambda: prematch_posts == ["snapshot"])
    finally:
        release.set()
        feeds.close()


def test_both_lanes_overlap_for_a_sustained_run():
    live_spans = []
    prematch_spans = []
    lock = threading.Lock()

    def occupy(bucket, delay):
        def run(item):
            if item is None:
                return
            started = time.perf_counter()
            time.sleep(delay)
            finished = time.perf_counter()
            with lock:
                bucket.append((started, finished))

        return run

    feeds = _feeds(occupy(live_spans, 0.02), occupy(prematch_spans, 0.05))
    try:
        for _ in range(8):
            feeds.submit("live", "update", BODY)
            feeds.submit("prematch", "snapshot", BODY)
        assert _wait(lambda: len(live_spans) == 8 and len(prematch_spans) == 8, timeout=3)
        overlapped = False
        for live_start, live_end in live_spans:
            for pre_start, pre_end in prematch_spans:
                if live_start < pre_end and pre_start < live_end:
                    overlapped = True
        assert overlapped
    finally:
        feeds.close()


def test_lanes_do_not_receive_each_others_responses():
    seen = {"live": [], "prematch": []}
    lock = threading.Lock()

    def remember(lane):
        def run(item):
            if item is None:
                return
            with lock:
                seen[lane].append(item[1])

        return run

    feeds = _feeds(remember("live"), remember("prematch"))
    try:
        feeds.submit("live", "update", BODY)
        feeds.submit("prematch", "snapshot", BODY)
        feeds.submit("", "update", BODY)
        feeds.submit("", "snapshot", json.dumps(_tree("not_started")).encode())
        assert _wait(
            lambda: seen["live"] == ["update", "update"] and seen["prematch"] == ["snapshot", "snapshot"]
        )
    finally:
        feeds.close()


def test_one_response_is_submitted_once():
    calls = []

    def on_live(item):
        if item is not None:
            calls.append(item[1])

    feeds = _feeds(on_live, lambda item: None)
    try:
        feeds.submit("live", "update", BODY)
        assert _wait(lambda: calls == ["update"])
        time.sleep(0.2)
        assert calls == ["update"]
    finally:
        feeds.close()


def test_close_stops_both_collection_loops():
    feeds = _feeds(lambda item: None, lambda item: None)
    feeds.close()
    assert all(not thread.is_alive() for thread in feeds._threads)


def test_live_no_longer_waits_behind_prematch_work():
    prematch_delay = 0.35
    started = time.perf_counter()
    time.sleep(prematch_delay)
    sequential_live_start = time.perf_counter() - started

    holding = threading.Event()
    release = threading.Event()
    live_started = threading.Event()

    def on_prematch(item):
        if item is None:
            return
        holding.set()
        release.wait(timeout=2)

    def on_live(item):
        if item is None:
            return
        live_started.set()

    feeds = _feeds(on_live, on_prematch)
    try:
        feeds.submit("prematch", "snapshot", BODY)
        assert holding.wait(1)
        began = time.perf_counter()
        feeds.submit("live", "update", BODY)
        assert live_started.wait(1)
        concurrent_live_start = time.perf_counter() - began
    finally:
        release.set()
        feeds.close()

    assert sequential_live_start >= prematch_delay
    assert concurrent_live_start < 0.2
    assert concurrent_live_start < sequential_live_start / 2

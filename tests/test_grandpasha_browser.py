"""GrandPasha browser tabs, interception, and odds replacement.

Playwright is not started. Pages are fakes. Captured payloads still go
through the real decryptor.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from parsers.grandpasha.browser import GrandpashaSession
from parsers.grandpasha.constants import LIVE_PAGE, PREMATCH_PAGE
from parsers.grandpasha.decryptor import GrandpashaDecryptor
from parsers.grandpasha.intercept import is_odds_request
from parsers.grandpasha.worker import GrandpashaLiveWorker, _publish_browser

FIXTURES = Path("parsers/grandpasha/fixtures")
ATTACHMENT = Path("/workspace/attachments/grandpasha get events2.txt")
ODDS = "https://sport.grndspr2.com/x/live/geteventslistwithstaketypes?sportId=1"
PREMATCH_ODDS = "https://sport.grndspr2.com/x/prematch/geteventslist?champId=10"
TOURNAMENTS = "https://sport.grndspr2.com/x/prematch/gettournamentsbygroupid?groupId=2348"
SPORTS = "https://sport.grndspr2.com/x/live/sports?langId=4"


class StubDecryptor:
    def __init__(self):
        self.calls = 0

    def decrypt(self, payload: str) -> str:
        self.calls += 1
        if payload == "bad":
            raise RuntimeError("rejected")
        return payload


class Page:
    def __init__(self, fail=False):
        self.fail = fail
        self.closed = False
        self.listeners = []
        self.order = []
        self.url = ""

    def is_closed(self):
        return self.closed

    def on(self, event, callback):
        self.order.append("listen")
        self.listeners.append(callback)

    def goto(self, url, wait_until=None, timeout=None):
        self.order.append("goto")
        if self.fail:
            raise TimeoutError("navigation")
        self.url = url

    def close(self):
        self.closed = True

    def wait_for_timeout(self, ms):
        return None


class Context:
    def __init__(self, fail_feed=None):
        self.pages = []
        self.fail_feed = fail_feed
        self._n = 0

    def new_page(self):
        self._n += 1
        page = Page(fail=self.fail_feed == "live" and self._n == 1)
        self.pages.append(page)
        return page


class DeadContext:
    @property
    def pages(self):
        raise RuntimeError("disconnected")


def event(event_id, home_odds, draw_odds, away_odds, status="Başlamadı", ou=None, suspend=None):
    stakes = []
    for code, name, price in (
        (1, "Ev sahibi", home_odds),
        (2, "Beraberlik", draw_odds),
        (3, "Deplasman", away_odds),
    ):
        stakes.append(
            {
                "SC": code,
                "N": name,
                "F": price,
                "IsA": False if suspend == code else True,
            }
        )
    markets = [{"Id": 1, "N": "Sonuç", "Stakes": stakes}]
    if ou is not None:
        markets.append(
            {
                "Id": 3,
                "N": "Toplam",
                "Stakes": [
                    {"N": "Üst", "F": ou[0], "A": 2.5, "IsA": True},
                    {"N": "Alt", "F": ou[1], "A": 2.5, "IsA": True},
                ],
            }
        )
    return {
        "Id": event_id,
        "HT": "Home",
        "AT": "Away",
        "ESN": "Football",
        "CN": "League",
        "CId": 10,
        "D": "2026-12-28T18:00:00Z",
        "ES": status,
        "StakeTypes": markets,
    }


def envelope(events, timestamp=None):
    body = {"payload": json.dumps(events)}
    if timestamp is not None:
        body["timestamp"] = timestamp
    return json.dumps(body)


def priced(book, event_id, market="1X2"):
    rows = [
        match
        for match in book.matches()
        if match.event_id == str(event_id) and match.market == market
    ]
    assert len(rows) == 1
    return rows[0]


@pytest.fixture
def session():
    opened = GrandpashaSession(decryptor=StubDecryptor())
    yield opened
    opened.close()


def test_odds_urls_are_the_existing_event_lists_only():
    assert is_odds_request(ODDS)
    assert is_odds_request(PREMATCH_ODDS)
    assert not is_odds_request(TOURNAMENTS)
    assert not is_odds_request(SPORTS)
    assert not is_odds_request("https://grandpashabet9105.com/tr/sport/live/")


def test_each_tab_navigates_to_its_own_page_and_listens_first(session):
    session._context = Context()
    session._ensure_tab("live")
    session._ensure_tab("prematch")
    live = session.pages["live"]
    prematch = session.pages["prematch"]
    assert live is not prematch
    assert live.order == ["listen", "goto"]
    assert prematch.order == ["listen", "goto"]
    assert live.url == LIVE_PAGE
    assert prematch.url == PREMATCH_PAGE
    assert session.page_urls["live"] == LIVE_PAGE
    assert session.page_urls["prematch"] == PREMATCH_PAGE
    assert session.tab_status["live"] == "open"
    assert session.tab_status["prematch"] == "open"
    session._ensure_tab("live")
    session._ensure_tab("prematch")
    assert live.order == ["listen", "goto"]
    assert prematch.order == ["listen", "goto"]
    assert len(live.listeners) == 1
    assert len(prematch.listeners) == 1


def test_a_failed_live_navigation_leaves_prematch_open(session):
    session._context = Context(fail_feed="live")
    session._ensure_tab("live")
    session._ensure_tab("prematch")
    assert session.tab_status["live"] == "error"
    assert session.tab_error["live"] == "TimeoutError"
    assert session.tab_status["prematch"] == "open"
    assert session.pages["prematch"].url == PREMATCH_PAGE


def test_reopening_a_crashed_tab_does_not_touch_the_other(session):
    session._context = Context()
    session._ensure_tab("live")
    session._ensure_tab("prematch")
    prematch = session.pages["prematch"]
    session.pages["live"].closed = True
    session.tab_status["live"] = "error"
    session.recover("live")
    assert session.pages["prematch"] is prematch
    assert prematch.order == ["listen", "goto"]
    assert session.tab_status["live"] == "open"
    assert session.pages["live"] is not prematch
    assert len(session.pages["live"].listeners) == 1
    assert session.reconnects["live"] == 1
    assert session.reconnects["prematch"] == 0


def test_unrelated_responses_are_not_decrypted(session):
    decryptor = session.decryptor
    assert session.accept("live", TOURNAMENTS, envelope([event(1, 2, 3, 4)], 1)) == "ignored"
    assert session.accept("live", SPORTS, envelope([event(1, 2, 3, 4)], 1)) == "ignored"
    assert session.accept("prematch", "https://grandpashabet9105.com/tr/sport/pre-match/", "{}") == "ignored"
    assert decryptor.calls == 0
    assert session.book("live").decrypted == 0
    assert session.book("prematch").decrypted == 0
    assert session.book("live").ignored_unrelated == 2


def test_listener_queues_only_odds_responses(session):
    class Response:
        def __init__(self, url, body=None, explode=False):
            self.url = url
            self._body = body
            self._explode = explode

        def text(self):
            if self._explode:
                raise TimeoutError("body")
            return self._body

    session._on_response("live", Response(TOURNAMENTS, envelope([event(1, 2, 3, 4, status="1. Yarı")], 1)))
    session._on_response("prematch", Response(SPORTS, envelope([event(1, 2, 3, 4)], 1)))
    session._on_response(
        "live",
        Response(ODDS, envelope([event(7, 1.5, 3.4, 5.0, status="1. Yarı")], 3)),
    )
    deadline = time.time() + 2
    while time.time() < deadline and session.book("live").decrypted == 0:
        time.sleep(0.02)
    assert session.decryptor.calls == 1
    assert session.book("prematch").decrypted == 0
    match = priced(session.book("live"), 7)
    assert match.home_odds == 1.5
    assert match.feed_type == "live"
    session._on_response("prematch", Response(PREMATCH_ODDS, explode=True))
    time.sleep(0.05)
    assert session.book("prematch").failed == 1
    assert session.book("live").match_odds == 1 or session.book("live").status()["match_odds"] == 1


def test_prices_replace_in_place_and_ignore_stale_or_partial_gaps(session):
    first = [
        event(1, 1.8, 3.2, 4.4, status="1. Yarı", ou=(1.9, 1.9)),
        event(2, 2.1, 3.1, 3.3, status="1. Yarı"),
    ]
    assert session.accept("live", ODDS, envelope(first, 100)) == "applied"
    assert len(session.book("live").matches()) == 3
    updated = [event(1, 1.4, 4.0, 6.0, status="1. Yarı")]
    session.accept("live", ODDS, envelope(updated, 120))
    assert priced(session.book("live"), 1).home_odds == 1.4
    assert priced(session.book("live"), 1, "over_under").home_odds == 1.9
    assert priced(session.book("live"), 2).home_odds == 2.1
    assert len([match for match in session.book("live").matches() if match.event_id == "1"]) == 2
    session.accept("live", ODDS, envelope([event(1, 9.0, 9.0, 9.0, status="1. Yarı")], 90))
    assert priced(session.book("live"), 1).home_odds == 1.4
    assert session.book("live").ignored_stale >= 1
    session.accept("live", ODDS, envelope([event(1, 8.0, 8.0, 8.0, status="1. Yarı")]))
    assert priced(session.book("live"), 1).home_odds == 1.4


def test_explicit_suspension_and_finish_remove_only_what_the_source_closed(session):
    session.accept(
        "prematch",
        PREMATCH_ODDS,
        envelope(
            [
                event(5, 2.0, 3.0, 4.0, ou=(1.8, 2.0)),
                event(6, 1.7, 3.5, 4.2),
            ],
            10,
        ),
    )
    session.accept(
        "prematch",
        PREMATCH_ODDS,
        envelope([event(5, 2.0, 3.0, 4.0, ou=(1.8, 2.0), suspend=2)], 11),
    )
    rows = session.book("prematch").matches()
    assert not any(match.event_id == "5" and match.market == "1X2" for match in rows)
    assert priced(session.book("prematch"), 5, "over_under").away_odds == 2.0
    assert priced(session.book("prematch"), 6).home_odds == 1.7
    session.accept(
        "prematch",
        PREMATCH_ODDS,
        envelope([event(6, 1.7, 3.5, 4.2, status="Bitti")], 12),
    )
    assert all(match.event_id != "6" for match in session.book("prematch").matches())
    assert priced(session.book("prematch"), 5, "over_under").home_odds == 1.8


def test_an_older_suspension_does_not_remove_a_newer_price(session):
    session.accept("live", ODDS, envelope([event(3, 1.6, 3.6, 5.5, status="1. Yarı")], 50))
    session.accept(
        "live",
        ODDS,
        envelope([event(3, 1.6, 3.6, 5.5, status="1. Yarı", suspend=1)], 40),
    )
    assert priced(session.book("live"), 3).home_odds == 1.6


def test_live_and_prematch_books_stay_separate_for_the_same_event(session):
    session.accept("live", ODDS, envelope([event(9, 1.5, 3.8, 6.0, status="1. Yarı")], 4))
    session.accept("prematch", PREMATCH_ODDS, envelope([event(9, 2.4, 3.1, 2.9)], 4))
    session.accept("live", ODDS, envelope([event(9, 1.2, 5.0, 8.0, status="1. Yarı")], 5))
    assert priced(session.book("live"), 9).home_odds == 1.2
    assert priced(session.book("live"), 9).feed_type == "live"
    assert priced(session.book("prematch"), 9).home_odds == 2.4
    assert priced(session.book("prematch"), 9).feed_type == "prematch"
    live_status = session.status("live")
    prematch_status = session.status("prematch")
    assert live_status["match_odds"] == 1
    assert prematch_status["match_odds"] == 1
    assert live_status["selections"] == 3
    assert live_status["applied"] == 2
    assert prematch_status["intercepted"] == 1


def test_a_bad_payload_does_not_wipe_odds_already_stored(session):
    session.accept("live", ODDS, envelope([event(4, 1.9, 3.3, 4.1, status="1. Yarı")], 2))
    assert session.accept("live", ODDS, json.dumps({"payload": "bad", "timestamp": 3})) == "decrypt_failed"
    assert priced(session.book("live"), 4).home_odds == 1.9
    assert session.book("live").failed == 1
    assert session.status("live")["error"]


def test_browser_death_reopens_only_the_requested_tab(session, monkeypatch):
    launched = []

    def fake_launch(self):
        launched.append(self)
        self._context = Context()

    monkeypatch.setattr(GrandpashaSession, "_launch", fake_launch)
    session.accept("prematch", PREMATCH_ODDS, envelope([event(8, 2.2, 3.2, 3.2)], 6))
    session._context = DeadContext()
    session.pages["prematch"] = Page()
    session.tab_status["prematch"] = "open"
    session.page_urls["prematch"] = PREMATCH_PAGE
    session.recover("live")
    assert launched
    assert session.tab_status["live"] == "open"
    assert session.pages["live"].url == LIVE_PAGE
    assert "prematch" not in session.pages
    assert session.tab_status["prematch"] == "error"
    assert priced(session.book("prematch"), 8).home_odds == 2.2
    assert session.book("live").matches() == []


def test_worker_copies_one_tab_into_its_own_book(session, monkeypatch):
    import parsers.grandpasha.browser as browser

    session.accept("live", ODDS, envelope([event(11, 1.7, 3.4, 4.8, status="1. Yarı")], 8))
    session.tab_status["live"] = "open"
    session.page_urls["live"] = LIVE_PAGE
    session.ensure = lambda timeout=120: None
    session.request_recover = lambda feed: None
    monkeypatch.setattr(browser, "shared_session", lambda: session)
    worker = GrandpashaLiveWorker(transport=object(), interval=999)
    _publish_browser(worker, "live")
    copied = worker.get_matches()
    assert len(copied) == 1
    assert copied[0].home_odds == 1.7
    assert copied[0].feed_type == "live"
    status = worker.get_status()
    assert status["tab"] == "open"
    assert status["page"] == LIVE_PAGE
    assert status["match_odds"] == 1
    assert status["event_count"] == 1
    assert status["status"] == "running"
    assert worker._book.get_matches() is not session.book("prematch").matches()


def test_captured_live_and_prematch_payloads_publish_match_odds():
    decryptor = GrandpashaDecryptor()
    session = GrandpashaSession(decryptor=decryptor)
    try:
        live_body = (FIXTURES / "live_events.json").read_text(encoding="utf-8")
        earlier_body = (FIXTURES / "live_events_earlier.json").read_text(encoding="utf-8")
        assert session.accept("live", ODDS, live_body) == "applied"
        assert session.accept("prematch", PREMATCH_ODDS, earlier_body) == "applied"
        live = session.book("live").matches()
        prematch = session.book("prematch").matches()
        assert any(match.market == "1X2" and match.feed_type == "live" for match in live)
        assert any(match.market == "1X2" and match.feed_type == "prematch" for match in prematch)
        assert {match.feed_type for match in live} == {"live"}
        assert {match.feed_type for match in prematch} == {"prematch"}
        live_card = session.status("live")
        prematch_card = session.status("prematch")
        assert live_card["decrypted"] == 1
        assert prematch_card["decrypted"] == 1
        assert live_card["match_odds"] >= 1
        assert prematch_card["match_odds"] >= 1
        assert live_card["failed"] == 0
        assert prematch_card["failed"] == 0
    finally:
        session.close()


def test_attached_grandpasha_capture_contains_match_odds():
    if not ATTACHMENT.exists():
        pytest.skip("captured GrandPasha response is not in this workspace")
    decryptor = GrandpashaDecryptor()
    body = ATTACHMENT.read_text(encoding="utf-8")
    decoded = json.loads(decryptor.decrypt(json.loads(body)["payload"]))
    assert isinstance(decoded, list) and decoded
    complete = 0
    for item in decoded:
        markets = [market for market in (item.get("StakeTypes") or []) if market.get("Id") == 1]
        for market in markets:
            name = str(market.get("N") or "")
            folded = name.lower().replace("ç", "c").replace("ü", "u")
            if "sonuc" not in folded:
                continue
            sides = {
                stake.get("SC")
                for stake in (market.get("Stakes") or [])
                if stake.get("IsA") is not False and stake.get("F")
            }
            if {1, 2, 3} <= sides:
                complete += 1
    assert complete >= 1
    session = GrandpashaSession(decryptor=decryptor)
    try:
        session.accept("live", ODDS, body)
        session.accept("prematch", PREMATCH_ODDS, body)
        published = session.book("live").status()["match_odds"] + session.book("prematch").status()["match_odds"]
        assert published >= 1
        assert session.book("live").failed == 0
        assert session.book("prematch").failed == 0
    finally:
        session.close()


def test_production_attaches_to_existing_kolay90_or_onwin_chrome():
    from parsers.grandpasha.constants import cdp_candidates

    source = Path("parsers/grandpasha/browser.py").read_text(encoding="utf-8")
    assert "chromium.launch" not in source
    assert "connect_over_cdp" in source
    assert "_ensure_remote_chrome" not in source
    assert cdp_candidates() == [
        "http://127.0.0.1:9222",
        "http://127.0.0.1:9223",
    ]


def test_cloudflare_challenge_is_left_idle_on_both_tabs(session):
    session._context = Context()
    session._ensure_tab("live")
    session._ensure_tab("prematch")
    live = session.pages["live"]
    prematch = session.pages["prematch"]

    class Challenge:
        url = "https://grandpashabet9105.com/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1"

    session._on_response("live", Challenge())
    session._on_response("prematch", Challenge())
    assert session.tab_status["live"] == "challenge"
    assert session.tab_status["prematch"] == "challenge"

    session.recover("live")
    session.recover("prematch")
    assert live.order == ["listen", "goto"]
    assert prematch.order == ["listen", "goto"]
    assert session.tab_status["live"] == "challenge"
    assert session.tab_status["prematch"] == "challenge"


def test_challenge_clears_without_a_reload_then_waits_for_sportsbook(session):
    session._context = Context()
    session._ensure_tab("live")
    live = session.pages["live"]
    session._mark_challenge("live")
    session._last_challenge_hit["live"] = time.time() - 30
    live.url = LIVE_PAGE
    session._poll_challenge("live")
    assert session.tab_status["live"] == "booting"
    assert live.order == ["listen", "goto"]
    live.frames = [type("Frame", (), {"url": "https://sport.grndspr2.com/live"})()]
    session._poll_sportsbook("live")
    assert session.tab_status["live"] == "open"
    assert live.order == ["listen", "goto"]

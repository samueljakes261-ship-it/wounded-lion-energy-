"""Betfair uses the Kolay90 Chrome tab. No real browser is started."""

from __future__ import annotations

import gzip
import json

from parsers.betfair_exchange.chrome_session import (
    ChromeBridge,
    ChromeSession,
    betfair_host,
    facet_request,
    interpret_fetch,
    request_headers,
    request_post_text,
    pick_betfair_page,
)
from parsers.betfair_exchange.constants import PAGE_URL
from parsers.betfair_exchange.fetch import FetchError


class _Request:
    def __init__(self, url):
        self.url = url


class _Page:
    def __init__(self, url="about:blank", entries="", html="<html></html>"):
        self.url = url
        self.entries = entries
        self.html = html
        self.handlers = []
        self.opened = False

    def on(self, _event, handler):
        self.handlers.append(handler)

    def evaluate(self, script, arg=None):
        if isinstance(script, str) and "fetch(" in script:
            return {"status": 200, "text": '{"currencyCode": "RON"}'}
        return self.entries

    def goto(self, url, **_kwargs):
        self.opened = True
        self.url = url
        for handler in self.handlers:
            handler(_Request(url + "?_ak=fromchrome1&alt=json"))

    def wait_for_timeout(self, _ms):
        return None

    def content(self):
        return self.html


def test_kolay90_tab_is_not_treated_as_betfair():
    kolay = _Page("https://kolay91.com/sports")
    betfair = _Page("https://www.betfair.ro/exchange/plus/football")
    assert betfair_host(kolay.url) is False
    assert pick_betfair_page([kolay, betfair]) is betfair


def test_existing_betfair_tab_supplies_the_key_without_a_new_navigation():
    page = _Page(
        "https://www.betfair.ro/exchange/plus/football",
        entries="https://scan-inbf.betfair.ro/search?_ak=fromchrome1&alt=json",
    )
    session = ChromeSession(pages=[page], opener=lambda: (_ for _ in ()).throw(AssertionError("opened")))
    session.connect()
    assert session.app_key() == "fromchrome1"
    assert page.opened is False
    assert session.fetch_json("GET", "https://ero.betfair.ro/bymarket", None)["currencyCode"] == "RON"


def test_a_new_tab_is_opened_only_when_chrome_has_no_betfair_page():
    opened = _Page("about:blank")
    session = ChromeSession(pages=[_Page("https://kolay91.com/")], opener=lambda: opened)
    session.connect()
    assert session._page is opened
    assert session.app_key() == "fromchrome1"
    assert opened.opened is True


def test_restricted_chrome_page_is_reported():
    page = _Page("about:blank", html="<h1>Restricted</h1><p>Region: RO</p>")
    page.goto = lambda url, **_kwargs: None
    session = ChromeSession(pages=[page], opener=lambda: page)
    session.connect()
    try:
        session.app_key()
    except FetchError as exc:
        assert exc.restricted is True
    else:
        raise AssertionError("restricted page was accepted")


def test_browser_fetch_status_is_preserved():
    try:
        interpret_fetch({"status": 403, "text": "<h1>Restricted</h1>"})
    except FetchError as exc:
        assert exc.status == 403
        assert exc.restricted is True
    else:
        raise AssertionError("403 was accepted")
    assert interpret_fetch({"status": 200, "text": '{"ok": 1}'}) == {"ok": 1}


def test_api_host_page_is_replaced_with_the_exchange_website():
    page = _Page(
        "https://ero.betfair.ro/exchange/plus/football",
        html=(
            "<title>Service not Found</title>"
            "<b>The URL you specified did not correspond to a service.</b>"
        ),
    )
    session = ChromeSession(pages=[page], opener=lambda: page)
    session.connect()
    assert session.app_key() == "fromchrome1"
    assert page.url == PAGE_URL
    assert PAGE_URL.startswith("https://www.betfair.ro/exchange/")


def test_service_not_found_exchange_tab_is_sent_to_football():
    page = _Page(
        "https://www.betfair.ro/exchange/plus/",
        html=(
            "<title>Service not Found</title>"
            "<b>The URL you specified did not correspond to a service.</b>"
        ),
    )
    session = ChromeSession(pages=[page], opener=lambda: page)
    session.connect()
    assert session.app_key() == "fromchrome1"
    assert page.url == "https://www.betfair.ro/exchange/plus/ro/fotbal-pariuri-1"


def test_service_not_found_body_is_not_treated_as_odds():
    try:
        interpret_fetch(
            {
                "status": 200,
                "text": "<title>Service not Found</title> did not correspond to a service",
            }
        )
    except FetchError as exc:
        assert "Service not Found" in str(exc)
    else:
        raise AssertionError("service page was accepted")


def test_catalogue_search_reuses_the_page_request_and_sets_in_play():
    template = {
        "filter": {
            "eventTypeIds": [1],
            "contentGroup": {"language": "ro", "regionCode": "UK"},
            "inPlayOnly": False,
        },
        "currencyCode": "RON",
        "locale": "ro",
    }
    url, body = facet_request(
        "https://scan-inbf.betfair.ro/www/sports/navigation/facet/v1/search?_ak=fromchrome1&alt=json",
        json.dumps(template),
        "https://fallback.example/search",
        {"filter": {"inPlayOnly": True, "contentGroup": {"regionCode": "RO"}}},
        in_play_only=True,
    )
    assert url.startswith("https://scan-inbf.betfair.ro/")
    assert body["filter"]["inPlayOnly"] is True
    assert body["filter"]["contentGroup"]["regionCode"] == "UK"
    assert body["currencyCode"] == "RON"


def test_session_sends_the_page_search_instead_of_the_rejected_body():
    page = _Page(
        "https://www.betfair.ro/exchange/plus/ro/fotbal-pariuri-1",
        entries="https://scan-inbf.betfair.ro/search?_ak=fromchrome1",
    )
    sent = {}

    def evaluate(script, arg=None):
        if isinstance(script, str) and "fetch(" in script:
            sent.update(arg or {})
            return {"status": 200, "text": '{"attachments": {"markets": {}}}'}
        return page.entries

    page.evaluate = evaluate
    session = ChromeSession(pages=[page], opener=lambda: page)
    session.connect()
    session._capture(
        type(
            "Request",
            (),
            {
                "url": "https://scan-inbf.betfair.ro/www/sports/navigation/facet/v1/search?_ak=fromchrome1&alt=json",
                "method": "POST",
                "post_data": json.dumps(
                    {"filter": {"region": "keep-me", "inPlayOnly": False}, "locale": "ro"}
                ),
                "headers": {"content-type": "application/json", "cookie": "secret"},
            },
        )()
    )
    session.fetch_json(
        "POST",
        "https://scan-inbf.betfair.ro/www/sports/navigation/facet/v1/search?_ak=fallback",
        {"filter": {"inPlayOnly": True, "contentGroup": {"regionCode": "RO"}}},
    )
    assert sent["body"]["filter"]["region"] == "keep-me"
    assert sent["url"].startswith("https://scan-inbf.betfair.ro/")
    names = [str(key).lower() for key in sent["headers"]]
    assert names.count("content-type") == 1
    assert "cookie" not in names


def test_gzip_search_body_is_read_without_raising():
    body = json.dumps({"filter": {"inPlayOnly": False}, "locale": "ro"}).encode("utf-8")

    class GzipRequest:
        url = "https://scan-inbf.betfair.ro/www/sports/navigation/facet/v1/search?_ak=fromchrome1&alt=json"
        method = "POST"
        headers = {}
        post_data_buffer = gzip.compress(body)

        @property
        def post_data(self):
            raise UnicodeDecodeError("utf-8", b"\x1f\x8b", 1, 2, "invalid start byte")

    assert json.loads(request_post_text(GzipRequest()))["locale"] == "ro"
    page = _Page(
        "https://www.betfair.ro/exchange/plus/ro/fotbal-pariuri-1",
        entries="https://scan-inbf.betfair.ro/search?_ak=fromchrome1",
    )
    session = ChromeSession(pages=[page], opener=lambda: page)
    session.connect()
    session._capture(GzipRequest())
    assert "inPlayOnly" in (session._facet_post or "")


def test_content_type_is_sent_once_and_not_on_get():
    headers = request_headers(
        {"Content-Type": "application/json", "content-type": "application/json; charset=UTF-8", "cookie": "secret"},
        method="POST",
    )
    assert list(headers).count("content-type") == 1
    assert headers["content-type"] == "application/json"
    assert "cookie" not in headers
    assert "content-type" not in request_headers({}, method="GET")


def test_http_400_keeps_a_short_reason():
    try:
        interpret_fetch({"status": 400, "text": '{"detail":{"errorcode":"DSC-0015"}}'})
    except FetchError as exc:
        assert exc.status == 400
        assert "DSC-0015" in str(exc)
    else:
        raise AssertionError("400 was accepted")


def test_local_transport_names_the_kolay90_chrome():
    bridge = ChromeBridge()
    transport = bridge.transport()
    assert transport.route == "kolay90-chrome"
    assert "ensure_local_chrome" in open(
        "parsers/betfair_exchange/local_collector.py", encoding="utf-8"
    ).read()


def test_prematch_pages_are_opened_and_catalogues_merge():
    from parsers.betfair_exchange.chrome_session import merge_facet_payloads
    from parsers.betfair_exchange.constants import PREMATCH_PAGE_URLS

    merged = merge_facet_payloads(
        [
            {"attachments": {"markets": {"1": {"marketId": "1"}}, "events": {"9": {}}}},
            {"attachments": {"markets": {"2": {"marketId": "2"}}, "events": {"9": {"name": "keep"}}}},
        ]
    )
    assert set(merged["attachments"]["markets"]) == {"1", "2"}
    assert merged["attachments"]["events"]["9"] == {}

    class PrematchPage(_Page):
        def expect_response(self, _predicate, timeout=0):
            class _Caught:
                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, *args):
                    return False

                @property
                def value(self_inner):
                    return type(
                        "Response",
                        (),
                        {
                            "url": "https://scan-inbf.betfair.ro/facet/v1/search",
                            "text": lambda self_text: json.dumps(
                                {"attachments": {"markets": {str(self.url): {}}}}
                            ),
                        },
                    )()

            return _Caught()

    opened = []

    def opener():
        page = PrematchPage("about:blank")
        opened.append(page)
        return page

    session = ChromeSession(
        pages=[_Page("https://www.betfair.ro/exchange/plus/en/football-betting-1")],
        opener=opener,
    )
    session.connect()
    count = session.open_prematch_tabs()
    from parsers.betfair_exchange.constants import INPLAY_PAGE_URL
    assert count == len(PREMATCH_PAGE_URLS)
    assert [page.url for page in opened] == list(PREMATCH_PAGE_URLS) + [INPLAY_PAGE_URL]
    assert len(session._captured) == len(PREMATCH_PAGE_URLS)

"""Orbit REST/access classification -- no live network."""

from unittest.mock import Mock

import pytest
import requests

from parsers.orbit.access import (
    OrbitAccessError,
    classify_http_status,
    classify_response_body_kind,
)
from parsers.orbit import rest as orbit_rest


def test_403_is_access_denied_not_parser_failure():
    assert classify_http_status(403) == "auth_or_access_denied"
    assert classify_http_status(401) == "auth_or_access_denied"
    assert classify_http_status(200) == "ok"


def test_html_challenge_is_not_json_catalogue():
    assert classify_response_body_kind("text/html", "<!doctype html><html>") == "html"
    assert classify_response_body_kind("application/json", '{"marketCatalogueList":{}}') == "json"


def test_rest_http_403_raises_orbit_access_error(monkeypatch):
    response = Mock()
    response.status_code = 403
    response.raise_for_status.side_effect = requests.HTTPError(response=response)

    monkeypatch.setattr(
        orbit_rest.requests,
        "post",
        lambda *args, **kwargs: response,
    )

    with pytest.raises(OrbitAccessError) as exc:
        orbit_rest._download_page(0, [1])

    assert exc.value.http_status == 403
    assert exc.value.category == "auth_or_access_denied"
    assert "Cookie" not in str(exc.value)
    assert "CSRF" not in str(exc.value)


def test_rest_network_error_is_classified(monkeypatch):
    monkeypatch.setattr(
        orbit_rest.requests,
        "post",
        Mock(side_effect=requests.Timeout("timed out")),
    )

    with pytest.raises(OrbitAccessError) as exc:
        orbit_rest._download_page(0, [1])

    assert exc.value.category == "network"
    assert exc.value.http_status is None


def test_live_catalogue_accepts_the_prematch_wrapper():
    rows = orbit_rest.catalogue_markets(
        {"content": [{"marketId": "1.1", "event": {"id": 9}}]}
    )
    assert rows == [{"marketId": "1.1", "event": {"id": 9}}]
    assert orbit_rest.catalogue_markets({"marketCatalogueList": {}}) == []
    assert orbit_rest.catalogue_markets({"unexpected": True}) == []


def test_live_catalogue_flattens_event_wrappers():
    rows = orbit_rest.catalogue_markets(
        {
            "marketCatalogueList": {
                "content": [
                    {
                        "event": {"id": 9, "name": "Home vs Away"},
                        "markets": [
                            {"marketId": "1.1", "runners": [{"selectionId": 1}]}
                        ],
                    }
                ]
            }
        }
    )
    assert rows[0]["marketId"] == "1.1"
    assert rows[0]["event"]["id"] == 9


def test_soccer_inplay_rows_come_from_the_sport_page(monkeypatch):
    pages = [
        {
            "marketCatalogueList": {
                "content": [
                    {
                        "marketId": "1.1",
                        "marketName": "Match Odds",
                        "inPlay": True,
                        "event": {"id": "9", "inPlay": True, "name": "Home vs Away"},
                        "runners": [{"selectionId": 1, "runnerName": "Home"}],
                    },
                    {
                        "marketId": "1.2",
                        "marketName": "Match Odds",
                        "inPlay": False,
                        "event": {"id": "10", "name": "Later vs Side"},
                        "runners": [{"selectionId": 2, "runnerName": "Later"}],
                    },
                ],
                "last": True,
            }
        }
    ]

    def fake_post(tab, page):
        assert tab == "TODAY"
        return pages[page]

    monkeypatch.setattr("parsers.orbit_prematch.rest._post_page", fake_post)
    rows = orbit_rest.fetch_soccer_inplay_markets()
    assert [row["marketId"] for row in rows] == ["1.1"]


def test_repeated_highlights_page_does_not_keep_paging(monkeypatch):
    page = {
        "marketCatalogueList": {
            "content": [{"marketId": "1.1", "event": {"id": 9}}],
            "last": False,
        }
    }
    calls = []

    def fake_download(page_no, sports):
        calls.append(page_no)
        return page

    monkeypatch.setattr(orbit_rest, "_download_page", fake_download)
    markets = orbit_rest.get_all_live_markets()
    assert [row["marketId"] for row in markets] == ["1.1"]
    assert calls == [0, 1]

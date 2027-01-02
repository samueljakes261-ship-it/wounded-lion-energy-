"""Request URLs for the two captured Betfair Exchange endpoints."""

from __future__ import annotations

from urllib.parse import urlencode

from parsers.betfair_exchange.constants import (
    CURRENCY,
    LOCALE,
    NAV_HOST,
    PRICE_HOST,
    PREMATCH_LOCALE,
    PREMATCH_PRICE_TYPES,
    PRICE_TYPES,
)


def facet_url(app_key: str) -> str:
    query = urlencode({"_ak": app_key, "alt": "json"})
    return f"{NAV_HOST}/www/sports/navigation/facet/v1/search?{query}"


def bymarket_url(app_key: str, market_ids: list[str], *, types: str | None = None, locale: str | None = None) -> str:
    query = urlencode(
        {
            "_ak": app_key,
            "alt": "json",
            "currencyCode": CURRENCY,
            "locale": locale or LOCALE,
            "marketIds": ",".join(market_ids),
            "rollupLimit": "10",
            "rollupModel": "STAKE",
            "types": types or PRICE_TYPES,
        }
    )
    return f"{PRICE_HOST}/www/sports/exchange/readonly/v1/bymarket?{query}"


def prematch_bymarket_url(app_key: str, market_ids: list[str]) -> str:
    """Prematch poll. Same market ids, plus event and runner names."""
    return bymarket_url(
        app_key,
        market_ids,
        types=PREMATCH_PRICE_TYPES,
        locale=PREMATCH_LOCALE,
    )


def _facet(kind: str, nxt: dict | None = None) -> dict:
    node = {"type": kind, "maxValues": 0, "skipValues": 0}
    if nxt is not None:
        node["next"] = nxt
    return node


def search_body(*, in_play_only: bool) -> dict:
    """Football exchange match-odds search.

    The uploaded response nests EVENT_TYPE → EVENT → MARKET →
    COMPETITION and attaches runner roles. `inPlayOnly` is the filter
    on this same search that separates the in-play book. Locale and
    currency match the captured bymarket request. The content-group
    region is UK: `RO` is not a region this search accepts.
    """
    event = _facet("EVENT", _facet("MARKET", _facet("COMPETITION")))
    return {
        "filter": {
            "marketBettingTypes": ["ODDS"],
            "eventTypeIds": [1],
            "marketTypeCodes": ["MATCH_ODDS"],
            "productTypes": ["EXCHANGE"],
            "selectBy": "RANK",
            "contentGroup": {"language": LOCALE, "regionCode": "UK"},
            "turnInPlayEnabled": True,
            "maxResults": 0,
            "inPlayOnly": bool(in_play_only),
        },
        "facets": [_facet("EVENT_TYPE", event)],
        "attachments": ["EVENT_TYPE", "COMPETITION", "EVENT", "MARKET"],
        "currencyCode": CURRENCY,
        "locale": LOCALE,
    }


def competition_search_body(competition_id: int) -> dict:
    """Match Odds catalogue for one competition page."""
    body = search_body(in_play_only=False)
    body["filter"]["competitionIds"] = [int(competition_id)]
    body["filter"]["inPlayOnly"] = False
    return body

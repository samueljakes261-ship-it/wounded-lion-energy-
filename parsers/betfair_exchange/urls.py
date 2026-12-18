"""Request URLs for the two captured Betfair Exchange endpoints."""

from __future__ import annotations

from urllib.parse import urlencode

from parsers.betfair_exchange.constants import (
    CURRENCY,
    LOCALE,
    NAV_HOST,
    PRICE_HOST,
    PRICE_TYPES,
)


def facet_url(app_key: str) -> str:
    query = urlencode({"_ak": app_key, "alt": "json"})
    return f"{NAV_HOST}/www/sports/navigation/facet/v1/search?{query}"


def bymarket_url(app_key: str, market_ids: list[str]) -> str:
    query = urlencode(
        {
            "_ak": app_key,
            "alt": "json",
            "currencyCode": CURRENCY,
            "locale": LOCALE,
            "marketIds": ",".join(market_ids),
            "rollupLimit": "10",
            "rollupModel": "STAKE",
            "types": PRICE_TYPES,
        }
    )
    return f"{PRICE_HOST}/www/sports/exchange/readonly/v1/bymarket?{query}"


def search_body(*, in_play_only: bool) -> dict:
    """Football exchange match-odds search.

    The uploaded response nests EVENT_TYPE → EVENT → MARKET →
    COMPETITION and attaches runner roles. `inPlayOnly` is the filter
    on this same search that separates the in-play book. Locale and
    currency match the captured bymarket request.
    """
    competition = {"type": "COMPETITION", "maxValues": 0, "skipValues": 0, "applyNextTo": 0}
    market = {
        "type": "MARKET",
        "maxValues": 0,
        "skipValues": 0,
        "applyNextTo": 0,
        "next": competition,
    }
    event = {"type": "EVENT", "maxValues": 0, "skipValues": 0, "applyNextTo": 0, "next": market}
    return {
        "filter": {
            "marketBettingTypes": ["ODDS"],
            "eventTypeIds": [1],
            "marketTypeCodes": ["MATCH_ODDS"],
            "productTypes": ["EXCHANGE"],
            "selectBy": "RANK",
            "contentGroup": {"language": LOCALE, "regionCode": "RO"},
            "turnInPlayEnabled": True,
            "maxResults": 0,
            "inPlayOnly": bool(in_play_only),
        },
        "facets": [
            {
                "type": "EVENT_TYPE",
                "maxValues": 0,
                "skipValues": 0,
                "applyNextTo": 0,
                "next": event,
            }
        ],
        "currencyCode": CURRENCY,
        "locale": LOCALE,
    }

import requests
from requests import HTTPError

from config import ORBIT_COOKIES, ORBIT_CSRF_TOKEN
from parsers.orbit.access import OrbitAccessError, classify_http_status
from parsers.orbit.proxy import is_country_block, post_json

BASE_URL = "https://www.orbitxch.com"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/150.0.0.0 Safari/537.36"
    ),
    "Origin": "https://www.orbitxch.com",
    "Referer": "https://www.orbitxch.com/customer/inplay/highlights",
    "Content-Type": "application/json",
    "x-csrf-token": ORBIT_CSRF_TOKEN,
    "Cookie": ORBIT_COOKIES,
}


def _download_page(page, sports):

    url = (
        BASE_URL
        + f"/customer/api/inplay/highlights?page={page}&size=100"
    )

    payload = {
        "eventTypeIds": sports
    }

    try:
        response = post_json(
            url,
            json=payload,
            headers=HEADERS,
            timeout=20,
        )
        if is_country_block(response.status_code, response.text or ""):
            raise OrbitAccessError("geo_blocked", 403, "cloudfront_country")
    except requests.RequestException as exc:
        detail = type(exc).__name__
        message = str(exc)
        if message.startswith("Orbit proxy connection failed"):
            detail = message
        raise OrbitAccessError(
            "network",
            None,
            detail,
        ) from exc

    try:
        response.raise_for_status()
    except HTTPError as exc:
        status = getattr(exc.response, "status_code", None)
        raise OrbitAccessError(
            classify_http_status(status or 0),
            status,
            "rest_highlights",
        ) from exc

    try:
        return response.json()
    except ValueError as exc:
        raise OrbitAccessError(
            "non_json_body",
            response.status_code,
            "rest_highlights",
        ) from exc


def _flatten_catalogue_rows(rows) -> list:
    """Turn event wrappers into market rows.

    A highlights page is sometimes a list of events, each holding its
    markets underneath, instead of a flat marketCatalogueList. Those
    wrappers have no marketId, so subscribing to them used to fail the
    whole session before any price frame arrived.
    """
    flat = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        nested = None
        if not row.get("marketId"):
            for key in ("markets", "marketCatalogues", "marketCatalogue"):
                value = row.get(key)
                if (
                    isinstance(value, list)
                    and value
                    and isinstance(value[0], dict)
                    and (value[0].get("marketId") or value[0].get("runners"))
                ):
                    nested = value
                    break
        if not nested:
            flat.append(row)
            continue
        for market in nested:
            if not isinstance(market, dict):
                continue
            if "event" not in market and isinstance(row.get("event"), dict):
                market = dict(market)
                market["event"] = row["event"]
            flat.append(market)
    return flat


def catalogue_markets(data) -> list:
    """Rows from the in-play highlights body.

    The old body is marketCatalogueList.content. A later body uses the
    same wrappers as the prematch sport page. An unrecognised page is
    empty instead of raising, so one odd response does not drop the session.
    """
    if isinstance(data, list):
        rows = [row for row in data if isinstance(row, dict)]
        return _flatten_catalogue_rows(rows)
    if not isinstance(data, dict):
        return []
    catalogue = data.get("marketCatalogueList")
    if isinstance(catalogue, list):
        return _flatten_catalogue_rows(
            [row for row in catalogue if isinstance(row, dict)]
        )
    if isinstance(catalogue, dict):
        content = catalogue.get("content") or catalogue.get("markets") or []
        if isinstance(content, list):
            return _flatten_catalogue_rows(
                [row for row in content if isinstance(row, dict)]
            )
    for key in ("content", "marketCatalogues", "marketCatalogue", "markets"):
        value = data.get(key)
        if isinstance(value, list):
            return _flatten_catalogue_rows(
                [row for row in value if isinstance(row, dict)]
            )
        if isinstance(value, dict):
            inner = value.get("content") or value.get("markets")
            if isinstance(inner, list):
                return _flatten_catalogue_rows(
                    [row for row in inner if isinstance(row, dict)]
                )
    return []


def page_is_last(data) -> bool:
    if not isinstance(data, dict):
        return True
    catalogue = data.get("marketCatalogueList")
    if isinstance(catalogue, dict) and catalogue.get("last") is True:
        return True
    if data.get("last") is True:
        return True
    return False


LIVE_SPORTS = [
    1,   # Soccer
    2,   # Tennis
    3,   # Golf
    4,   # Cricket
    5,
    6,
    7,
    8,
    9,
    10,
    11,
    12,
    13,
    14,
    15,
    16,
    17,
    18,
    19,
    20,
]
MAX_LIVE_PAGES = 40


def fetch_live_page(page: int):
    """One highlights page and whether the catalogue says it is the last."""
    data = _download_page(page, LIVE_SPORTS)
    return catalogue_markets(data), page_is_last(data)


def get_all_live_markets():
    all_markets = []
    seen = set()
    page = 0

    while page <= MAX_LIVE_PAGES:
        markets, last_page = fetch_live_page(page)
        if not markets:
            break
        fresh = []
        for market in markets:
            market_id = market.get("marketId") if isinstance(market, dict) else None
            if market_id and market_id in seen:
                continue
            if market_id:
                seen.add(market_id)
            fresh.append(market)
        # The same page coming back again used to keep this loop in
        # "connecting", which the dashboard reports as STARTING.
        if not fresh:
            break
        all_markets.extend(fresh)
        page += 1
        if last_page or page > MAX_LIVE_PAGES:
            break

    return all_markets


def fetch_soccer_inplay_markets(max_pages: int = 5):
    """In-play soccer from the sport page prematch already uses.

    The highlights feed is what live subscribes to first. When that
    page has no market the parser can price, prematch's TODAY catalogue
    still carries the in-play rows it deliberately skips. Those rows
    are the live book.
    """
    from parsers.orbit_prematch.rest import (
        _extract_markets,
        _is_match_odds,
        _is_over_under_2_5,
        _post_page,
    )

    kept = []
    seen = set()
    for page in range(max_pages):
        data = _post_page("TODAY", page)
        markets = _extract_markets(data)
        for market in markets:
            if not isinstance(market, dict):
                continue
            event = market.get("event") or {}
            if market.get("inPlay") is not True and event.get("inPlay") is not True:
                continue
            if not (_is_match_odds(market) or _is_over_under_2_5(market)):
                continue
            market_id = market.get("marketId")
            if not market_id or market_id in seen:
                continue
            seen.add(market_id)
            kept.append(market)
        catalogue = data.get("marketCatalogueList") if isinstance(data, dict) else None
        last = isinstance(catalogue, dict) and catalogue.get("last") is True
        if last or not markets:
            break
    return kept

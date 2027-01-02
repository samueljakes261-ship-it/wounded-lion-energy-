"""GrandPasha request URLs.

Live sports and live events use the captured paths. Prematch tournament
discovery uses the captured gettournamentsbygroupid request. No prematch
event URL is built here: one was not present in the captured traffic.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from parsers.grandpasha.constants import (
    API_HOST,
    API_PREFIX,
    COUNTRY_CODE,
    LANG_ID,
    LIVE_STAKES,
    PARTNER_ID,
)


def _root() -> str:
    return f"{API_HOST}/{API_PREFIX}"


def _event_query(sport_id: int, extra: list[tuple[str, str]] | None = None) -> str:
    pairs = [("stakesId", str(stake)) for stake in LIVE_STAKES]
    pairs.append(("sportId", str(int(sport_id))))
    if extra:
        pairs.extend(extra)
    pairs.extend(
        (
            ("langId", LANG_ID),
            ("partnerId", PARTNER_ID),
            ("countryCode", COUNTRY_CODE),
        )
    )
    return urlencode(pairs)


def live_sports_url() -> str:
    query = urlencode(
        {
            "langId": LANG_ID,
            "partnerId": PARTNER_ID,
            "countryCode": COUNTRY_CODE,
        }
    )
    return f"{_root()}/live/sports?{query}"


def prematch_sports_url() -> str:
    """Prematch sports catalogue. Not interchangeable with the live list."""
    query = urlencode(
        {
            "timeFilter": "0",
            "langId": LANG_ID,
            "partnerId": PARTNER_ID,
            "countryCode": COUNTRY_CODE,
        }
    )
    return f"{_root()}/prematch/getsportswithcount?{query}"


def live_events_url(sport_id: int) -> str:
    """Event and odds request. Repeated stakesId parameters are preserved."""
    return f"{_root()}/live/geteventslistwithstaketypes?{_event_query(sport_id)}"


def events_url(sport_id: int) -> str:
    """Same event-and-odds endpoint, used for both modes with the sport id."""
    return live_events_url(sport_id)


# Stake types on the captured prematch geteventslist request. The last live
# stake (447974) is not on that request and is not added here.
PREMATCH_STAKE_TYPES = (1, 702, 3, 2533, 2, 2532, 313638, 313639, 37, 402315)


def prematch_events_url(championship_id: int) -> str:
    """Prematch events for one championship.

    Captured shape: /prematch/geteventslist with champId, repeated
    stakeTypes, and timeFilter=0. This is not the live events path.
    """
    pairs = [("champId", str(int(championship_id)))]
    pairs.extend(("stakeTypes", str(stake)) for stake in PREMATCH_STAKE_TYPES)
    pairs.extend(
        (
            ("timeFilter", "0"),
            ("langId", LANG_ID),
            ("partnerId", PARTNER_ID),
            ("countryCode", COUNTRY_CODE),
        )
    )
    return f"{_root()}/prematch/geteventslist?{urlencode(pairs)}"


def tournaments_by_group_url(group_id: int, time_filter: int = 0) -> str:
    """Captured prematch discovery request. It does not include countryCode."""
    query = urlencode(
        [
            ("groupId", str(int(group_id))),
            ("timeFilter", str(int(time_filter))),
            ("langId", LANG_ID),
            ("partnerId", PARTNER_ID),
        ]
    )
    return f"{_root()}/prematch/gettournamentsbygroupid?{query}"


def describe_url(url: str) -> str:
    """Path and query names only. Values can be session-sized and are not logged."""
    parts = urlsplit(url)
    keys = []
    for key, _value in parse_qsl(parts.query, keep_blank_values=True):
        if key not in keys:
            keys.append(key)
    query = "&".join(keys)
    return f"{parts.path}?{query}" if query else parts.path


def championship_param(url: str, championship_ids: set[int]) -> str | None:
    """Query parameter whose value is one of the navigation championship ids."""
    if "grndspr2.com" not in url or "getevent" not in url:
        return None
    for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        if key in {"sportId", "langId", "partnerId", "countryCode", "stakesId"}:
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number in championship_ids:
            return key
    return None


def with_championship(url: str, param: str, championship_id: int) -> str:
    parts = urlsplit(url)
    pairs = []
    replaced = False
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == param:
            if not replaced:
                pairs.append((key, str(int(championship_id))))
                replaced = True
            continue
        pairs.append((key, value))
    if not replaced:
        pairs.append((param, str(int(championship_id))))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(pairs), "")
    )

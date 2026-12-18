"""GrandPasha request URLs.

Live reads one board per sport. Prematch pages are one championship
at a time (`sport`, `country`, `champ`). The event request uses that
championship id as `champId`.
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


def live_events_url(sport_id: int) -> str:
    return f"{_root()}/live/geteventslistwithstaketypes?{_event_query(sport_id)}"


def prematch_sports_url() -> str:
    """Same sports query as live, on the prematch path."""
    return live_sports_url().replace("/live/sports?", "/prematch/sports?", 1)


def prematch_events_url(
    champ_id: int,
    sport_id: int = 1,
    country_id: int | None = None,
) -> str:
    """Prematch board for one captured championship.

    The page URL carries `sport`, `country` and `champ`. `champ` is the
    tournament id. The stake list matches the live event request.
    """
    extra = []
    if country_id is not None:
        extra.append(("countryId", str(int(country_id))))
    extra.append(("champId", str(int(champ_id))))
    return (
        f"{_root()}/prematch/geteventslistwithstaketypes?"
        f"{_event_query(sport_id, extra)}"
    )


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

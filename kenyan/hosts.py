"""Kenyan 1xBet and 22Bet hosts.

1xbet.co.ke and 22bet.co.ke no longer resolve. The same service-api
paths answer on 1xbet.mobi and 22bet.com. 1xbet.com is the fallback
when 1xbet.mobi does not return odds JSON. games1x2 is rejected on
these hosts, so a moved request keeps Get1x2_VZip only.
"""

from __future__ import annotations

import socket
from urllib.parse import urlsplit, urlunsplit

ONEXBET_ORIGINS = (
    # requests receives a challenge page from 1xbet.com and odds JSON
    # from 1xbet.mobi. 1xbet.com stays as the fallback.
    "https://1xbet.mobi",
    "https://1xbet.com",
)
BET22_ORIGINS = (
    "https://22bet.com",
)


def host_resolves(origin: str) -> bool:
    host = urlsplit(origin).hostname
    if not host:
        return False
    try:
        socket.getaddrinfo(host, 443)
    except OSError:
        return False
    return True


def choose_origin(origins: tuple[str, ...]) -> str:
    """First origin whose hostname resolves. The list itself is the last resort."""
    for origin in origins:
        if host_resolves(origin):
            return origin
    return origins[0]


def rewrite_origin(url: str, origin: str) -> str:
    """Keep the path and query. Replace only the scheme and host."""
    current = urlsplit(url)
    chosen = urlsplit(origin)
    return urlunsplit(
        (
            chosen.scheme or current.scheme,
            chosen.netloc,
            current.path,
            current.query,
            current.fragment,
        )
    )


def urls_on_origin(
    urls,
    origin: str,
    *,
    drop_when_moved: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Rewrite every URL onto origin.

    `drop_when_moved` path fragments are omitted when origin is not the
    host already written in the URL. games1x2 is a valid query on the
    old Kenya host and is rejected on the replacement host, while
    Get1x2_VZip on that host still returns odds.
    """
    original_host = urlsplit(urls[0]).hostname if urls else ""
    moved = (urlsplit(origin).hostname or "") != original_host
    chosen = []
    for url in urls:
        if moved and any(fragment in urlsplit(url).path for fragment in drop_when_moved):
            continue
        chosen.append(rewrite_origin(url, origin))
    if chosen:
        return tuple(chosen)
    return tuple(rewrite_origin(url, origin) for url in urls if "Get1x2_VZip" in url)

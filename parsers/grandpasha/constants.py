"""GrandPasha host, confirmed live query, and poll intervals.

The live event URL and stake list come from a browser capture that
decrypted into the live football board. Prematch championship ids come
from the captured prematch page URLs. A prematch XHR is only used after
a browser response decrypts into the known event list, or after the
page itself requests that URL.
"""

from __future__ import annotations

import os

BOOKMAKER = "GrandPasha"

API_HOST = "https://sport.grndspr2.com"
API_PREFIX = "f60bc2c4-e963-442d-bd37-c3e6a49c9493"
LANG_ID = "4"
PARTNER_ID = "255"
COUNTRY_CODE = "KE"

# Stake ids on the captured live geteventslistwithstaketypes request.
LIVE_STAKES = (
    1,
    702,
    3,
    2533,
    2,
    2532,
    313638,
    313639,
    37,
    402315,
    447974,
)

SITE = "https://grandpashabet9105.com/"
LIVE_PAGE = "https://grandpashabet9105.com/tr/sport/live/?sport=1&data=IntcIjFcIjp7fX0i"
PREMATCH_PAGE = "https://grandpashabet9105.com/tr/sport/pre-match/?sport=1&data=IntcIjFcIjp7fX0i"

TARGET_OU_LINE = 2.5
MIN_ODDS = 1.01
MAX_ODDS = 1000.0

# Match result and full-time totals, verified on decrypted football rows.
MATCH_RESULT_MARKET_ID = 1
TOTAL_MARKET_IDS = (3, -3)


def _interval(name: str, default: str) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError:
        return float(default)
    return value if value > 0 else float(default)


def live_interval() -> float:
    return _interval("GRANDPASHA_LIVE_INTERVAL", "4")


def prematch_interval() -> float:
    return _interval("GRANDPASHA_PREMATCH_INTERVAL", "90")


def enabled() -> bool:
    return os.getenv("GRANDPASHA_ENABLED", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def fetch_batch_size() -> int:
    """Same bound BetKanyon uses for one concurrent prematch batch."""
    try:
        value = int(os.getenv("GRANDPASHA_FETCH_BATCH", "8"))
    except ValueError:
        return 8
    return value if value > 0 else 8


def group_ids() -> list[int]:
    """Prematch groups the site has actually requested. Default is the captured id."""
    raw = os.getenv("GRANDPASHA_GROUP_IDS", "2348")
    ids = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.append(int(part))
        except ValueError:
            continue
    return ids or [2348]


def browser_sync_interval() -> float:
    """How often a browser lane copies intercepted odds into the engine book.

    The pages themselves are not reloaded on this interval. Prematch HTTP
    polling stays on GRANDPASHA_PREMATCH_INTERVAL. Browser mode needs a
    shorter copy so a price that arrived on the prematch tab is not held
    for the old 90s poll before the engine can see it.
    """
    return _interval("GRANDPASHA_BROWSER_SYNC", "4")


def challenge_quiet() -> float:
    """Seconds with no Cloudflare traffic before a waiting tab is ready."""
    return _interval("GRANDPASHA_CHALLENGE_QUIET", "8")


def browser_collection() -> bool:
    """Production lanes navigate a browser. HTTP polling stays available."""
    mode = os.getenv("GRANDPASHA_FETCH", "browser").strip().lower()
    return mode not in {"http", "direct", "requests"}


def cdp_candidates() -> list[str]:
    """Existing Chromes to attach to. Kolay90 first, then OnWin.

    GrandPasha does not start a browser. GRANDPASHA_CDP_URL overrides both.
    """
    explicit = (os.environ.get("GRANDPASHA_CDP_URL") or "").strip()
    if explicit:
        return [explicit]
    kolay = (os.environ.get("KOLAY90_CDP_URL") or "http://127.0.0.1:9222").strip()
    onwin = (os.environ.get("ONWIN_VPS_CDP_URL") or "http://127.0.0.1:9223").strip()
    seen: list[str] = []
    for url in (kolay, onwin):
        if url and url not in seen:
            seen.append(url)
    return seen


def cdp_endpoint() -> str:
    return cdp_candidates()[0]


def cdp_url() -> str:
    return cdp_endpoint()

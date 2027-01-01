"""Timing and hosts for the Betfair Exchange readonly feed.

The valuebets poller in `betfair/` is a different product and is not
configured here.
"""

from __future__ import annotations

import os

NAV_HOST = "https://scan-inbf.betfair.ro"
PRICE_HOST = "https://ero.betfair.ro"
# Football exchange. A bare /exchange/plus/ or an ero.betfair.ro browser
# path answers "Service not Found". ero.betfair.ro stays the price API.
PAGE_URL = "https://www.betfair.ro/exchange/plus/ro/fotbal-pariuri-1"
# Prematch pages. The main football page does not request today, tomorrow
# or future, so each is opened in its own tab of the same Chrome.
PREMATCH_PAGE_URLS = (
    "https://www.betfair.ro/exchange/plus/en/football-betting-1",
    "https://www.betfair.ro/exchange/plus/en/football-betting-1/today",
    "https://www.betfair.ro/exchange/plus/en/football-betting-1/tomorrow",
    "https://www.betfair.ro/exchange/plus/en/football-betting-1/future",
)
INPLAY_PAGE_URL = "https://www.betfair.ro/exchange/plus/en/football-betting-1/inplay"

CURRENCY = "RON"
LOCALE = "ro"
# Football on this site. The captured catalogue is eventTypeId 1, "Fotbal".
FOOTBALL_EVENT_TYPE = 1
MATCH_ODDS = "MATCH_ODDS"

# The captured bymarket call asked for these three views and nothing else.
PRICE_TYPES = "MARKET_STATE,RUNNER_STATE,RUNNER_EXCHANGE_PRICES_BEST"
# Prematch poll asks for the same ladders plus the event and runner names.
PREMATCH_PRICE_TYPES = (
    "MARKET_STATE,MARKET_RATES,MARKET_DESCRIPTION,EVENT,"
    "RUNNER_DESCRIPTION,RUNNER_STATE,RUNNER_EXCHANGE_PRICES_BEST,"
    "RUNNER_METADATA,MARKET_LICENCE,MARKET_LINE_RANGE_INFO"
)
PREMATCH_LOCALE = "en_GB"

# Eight market ids were sent together in the captured request.
BATCH_SIZE = 8
# Two batches in flight. A slow batch does not start a third wave.
BATCH_CONCURRENCY = 2

# Logged-out bymarket responses in the capture are flagged delayed.
# Polling faster than a few seconds does not turn that into a live book.
LIVE_INTERVAL_SECONDS = 5.0
# In-play membership changes when matches start. Rediscover on that cadence
# and refresh prices on the shorter interval above.
LIVE_DISCOVERY_SECONDS = 15.0
# Prematch kickoffs move slowly. Same cadence as the other prematch lanes.
PREMATCH_INTERVAL_SECONDS = 90.0
# Same freshness bars the engine already applies to live and prematch quotes.
LIVE_QUOTE_MAX_AGE_SECONDS = 30.0
PREMATCH_QUOTE_MAX_AGE_SECONDS = 900.0

HTTP_TIMEOUT_SECONDS = 12.0

BOOKMAKER = "Betfair"


def enabled() -> bool:
    value = os.getenv("BETFAIR_EXCHANGE_ENABLED", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def lane_enabled(lane: str) -> bool:
    """Each lane is independent. No live games must not stop prematch.

    BETFAIR_EXCHANGE_LIVE=0 skips the in-play lane.
    BETFAIR_EXCHANGE_PREMATCH=0 skips the prematch lane.
    BETFAIR_EXCHANGE_ENABLED=0 still disables both.
    """
    if not enabled():
        return False
    name = "BETFAIR_EXCHANGE_LIVE" if lane.upper() == "LIVE" else "BETFAIR_EXCHANGE_PREMATCH"
    value = os.getenv(name, "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def app_key() -> str:
    """Optional operator override. The page is the normal source of `_ak`."""
    return os.getenv("BETFAIR_EXCHANGE_APP_KEY", "").strip()


def exchange_proxy() -> str | None:
    """Explicit Betfair proxy. Ambient HTTP_PROXY is not a Betfair route."""
    raw = os.getenv("BETFAIR_EXCHANGE_PROXY", "").strip()
    return raw or None


def route_name() -> str:
    return "proxy" if exchange_proxy() else "direct"

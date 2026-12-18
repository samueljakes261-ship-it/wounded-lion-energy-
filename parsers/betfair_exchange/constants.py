"""Timing and hosts for the Betfair Exchange readonly feed.

The valuebets poller in `betfair/` is a different product and is not
configured here.
"""

from __future__ import annotations

import os

NAV_HOST = "https://scan-inbf.betfair.ro"
PRICE_HOST = "https://ero.betfair.ro"
PAGE_URL = "https://ero.betfair.ro/exchange/plus/football"

CURRENCY = "RON"
LOCALE = "ro"
# Football on this site. The captured catalogue is eventTypeId 1, "Fotbal".
FOOTBALL_EVENT_TYPE = 1
MATCH_ODDS = "MATCH_ODDS"

# The captured bymarket call asked for these three views and nothing else.
PRICE_TYPES = "MARKET_STATE,RUNNER_STATE,RUNNER_EXCHANGE_PRICES_BEST"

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


def app_key() -> str:
    """Operator-supplied application key. The captured URL value is not stored."""
    return os.getenv("BETFAIR_EXCHANGE_APP_KEY", "").strip()


def commission_rate() -> float | None:
    """Explicit exchange commission on net winnings, as a fraction.

    There is no default. A missing or invalid value means back prices
    are collected but not offered to the arbitrage engine.
    """
    raw = os.getenv("BETFAIR_EXCHANGE_COMMISSION", "").strip()
    if not raw:
        return None
    try:
        rate = float(raw)
    except ValueError:
        return None
    if rate < 0 or rate >= 1:
        return None
    return rate

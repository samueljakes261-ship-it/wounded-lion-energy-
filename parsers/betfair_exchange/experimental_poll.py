"""Experimental live poller. Does not replace the current collector.

Discovery is still taken from the open Kolay90 Chrome window. The market
ids that search returns are then polled with a reconstructed bymarket
GET every 1.5 seconds. Nothing is posted to the VPS.

Run it beside the current collector:

    python -m parsers.betfair_exchange.experimental_poll
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from dotenv import load_dotenv

from parsers.betfair_exchange.book import ExchangeBook
from parsers.betfair_exchange.catalogue import CatalogueError, parse_catalogue
from parsers.betfair_exchange.chrome_session import ChromeBridge
from parsers.betfair_exchange.fetch import ExchangeTransport, FetchError
from parsers.betfair_exchange.local_collector import ROOT, _log, report_live
from parsers.betfair_exchange.prices import PriceError, parse_prices
from parsers.betfair_exchange.urls import facet_url, search_body

POLL_SECONDS = 1.5
DISCOVERY_SECONDS = 15.0


class _Board:
    """The live printer reads worker._book."""

    def __init__(self, book: ExchangeBook):
        self._book = book
        self.cycling = False


def _shape(payload) -> str:
    if not isinstance(payload, dict):
        return type(payload).__name__
    attachments = payload.get("attachments")
    if not isinstance(attachments, dict):
        return "no attachments"
    markets = attachments.get("markets")
    events = attachments.get("events")
    return (
        f"markets={len(markets) if isinstance(markets, dict) else 0} "
        f"events={len(events) if isinstance(events, dict) else 0}"
    )


def _discover(bridge: ChromeBridge, key: str) -> list:
    url = facet_url(key)
    body = search_body(in_play_only=True)
    payload = bridge.call(lambda session: session.fetch_json("POST", url, body))
    markets = parse_catalogue(payload)
    flagged = [market for market in markets if market.inplay]
    kept = flagged or markets
    _log(
        f"EXPERIMENT discovery raw={len(markets)} "
        f"inplay_flagged={len(flagged)} kept={len(kept)} {_shape(payload)}"
    )
    return kept


def _poll(http: ExchangeTransport, book: ExchangeBook) -> None:
    ids = book.market_ids()
    if not ids:
        return
    batches = http.prices(ids)
    failed: set[str] = set()
    parsed = []
    currency = None
    for batch in batches:
        if batch.error or not isinstance(batch.body, dict):
            failed.update(batch.market_ids)
            _log(f"EXPERIMENT batch failed ids={len(batch.market_ids)} reason={batch.error}")
            continue
        try:
            payload = parse_prices(batch.body)
        except PriceError as exc:
            failed.update(batch.market_ids)
            _log(f"EXPERIMENT batch parse failed ({exc})")
            continue
        returned = {market.market_id for market in payload.markets}
        omitted = [market_id for market_id in batch.market_ids if market_id not in returned]
        if omitted:
            book.unpublish(omitted)
        currency = payload.currency or currency
        parsed.extend(payload.markets)
    book.apply_prices(parsed, currency, datetime.now(timezone.utc), failed)
    if failed:
        book.mark_failed(list(failed))


def main() -> int:
    load_dotenv(ROOT / ".env", override=True)
    load_dotenv(ROOT / ".env.local", override=True)
    from parsers.kolay90_prematch.cdp import cdp_url
    from parsers.kolay90_prematch.local_collector import ensure_local_chrome

    ensure_local_chrome()
    _log(f"EXPERIMENT using Kolay90 Chrome at {cdp_url()}")
    _log("EXPERIMENT discovery from Chrome, prices by reconstructed bymarket GET")
    _log(f"EXPERIMENT poll every {POLL_SECONDS:.1f}s, discovery every {DISCOVERY_SECONDS:.0f}s")
    bridge = ChromeBridge()
    try:
        bridge.start()
    except Exception as exc:
        _log(f"Kolay90 Chrome did not attach ({exc})")
        return 1
    try:
        bridge.call(
            lambda session: session._open_catalog_tab(
                "https://www.betfair.ro/exchange/plus/en/football-betting-1/inplay",
                capture_for_prematch=False,
            )
        )
        _log("EXPERIMENT in-play tab opened")
    except Exception as exc:
        _log(f"EXPERIMENT in-play tab did not open ({exc})")
    try:
        key = bridge.call(lambda session: session.app_key())
    except Exception as exc:
        _log(f"EXPERIMENT application key was not available ({exc})")
        return 1
    http = ExchangeTransport(route="experiment-http")
    http._key = key
    http._key_source = "chrome"
    book = ExchangeBook()
    board = _Board(book)
    next_discovery = 0.0
    try:
        while True:
            started = time.monotonic()
            now = time.time()
            if now >= next_discovery or not book.market_ids():
                try:
                    markets = _discover(bridge, key)
                except (FetchError, CatalogueError, TypeError, ValueError) as exc:
                    _log(f"EXPERIMENT discovery failed ({exc})")
                    markets = []
                if markets:
                    book.replace_catalogue(markets)
                elif book.market_ids():
                    _log("EXPERIMENT empty discovery ignored; previous market ids kept")
                next_discovery = now + DISCOVERY_SECONDS
            try:
                _poll(http, book)
            except FetchError as exc:
                _log(f"EXPERIMENT poll failed ({exc})")
            report_live(board)
            remaining = POLL_SECONDS - (time.monotonic() - started)
            if remaining > 0:
                time.sleep(remaining)
    except KeyboardInterrupt:
        _log("EXPERIMENT stopped")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

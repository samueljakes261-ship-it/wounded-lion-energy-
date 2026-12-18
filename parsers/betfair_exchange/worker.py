"""Independent live and prematch loops for the exchange.

A cycle that is still running is skipped. The other lane is not waited
on, and a failed price batch does not erase prices that succeeded.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from parsers.betfair_exchange.book import ExchangeBook
from parsers.betfair_exchange.catalogue import CatalogueError, parse_catalogue
from parsers.betfair_exchange.constants import (
    LIVE_DISCOVERY_SECONDS,
    LIVE_INTERVAL_SECONDS,
    LIVE_QUOTE_MAX_AGE_SECONDS,
    PREMATCH_INTERVAL_SECONDS,
    PREMATCH_QUOTE_MAX_AGE_SECONDS,
    commission_rate,
    enabled,
)
from parsers.betfair_exchange.fetch import ExchangeTransport, FetchError
from parsers.betfair_exchange.prices import PriceError, parse_prices


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def log(lane: str, message: str) -> None:
    print(f"{_stamp()} [EXCHANGE {lane}] {message}", flush=True)


class Lane:
    def __init__(self, name: str, interval: float, work):
        self.name = name
        self.interval = interval
        self.work = work
        self._gate = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name=f"exchange-{self.name.lower()}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    @property
    def thread(self):
        return self._thread

    def _loop(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            if self._gate.acquire(blocking=False):
                try:
                    self.work()
                except Exception as exc:
                    log(self.name, f"cycle error {type(exc).__name__}: {exc}")
                finally:
                    self._gate.release()
            else:
                log(self.name, "skip cycle already running")
            remaining = self.interval - (time.monotonic() - started)
            if remaining > 0:
                self._stop.wait(remaining)


class ExchangeWorker:
    def __init__(self, lane: str, transport=None, interval: float | None = None, discovery_interval: float | None = None):
        self.lane = lane
        self.in_play = lane == "LIVE"
        self._transport = transport or ExchangeTransport()
        self._book = ExchangeBook()
        self._interval = (
            LIVE_INTERVAL_SECONDS if self.in_play else PREMATCH_INTERVAL_SECONDS
        ) if interval is None else interval
        self._discovery_interval = (
            LIVE_DISCOVERY_SECONDS if self.in_play else self._interval
        ) if discovery_interval is None else discovery_interval
        self._discovered_at = 0.0
        self._status = {
            "status": "stopped",
            "error": None,
            "last_update_at": None,
            "last_attempt_at": None,
            "last_discovery_at": None,
            "consecutive_failures": 0,
            "consecutive_successes": 0,
            "event_count": 0,
            "markets_discovered": 0,
            "markets_parsed": 0,
            "published": 0,
            "delayed": False,
            "currency": None,
            "session": "not-started",
            "restricted": False,
        }
        self._status_lock = threading.Lock()
        self._lane = Lane(lane, self._interval, self._cycle)

    def start(self) -> None:
        if not enabled():
            log(self.lane, "disabled (BETFAIR_EXCHANGE_ENABLED=0)")
            return
        log(self.lane, f"worker starting interval={self._interval}s")
        with self._status_lock:
            self._status["status"] = "running"
        self._lane.start()

    def stop(self) -> None:
        self._lane.stop()
        with self._status_lock:
            self._status["status"] = "stopped"

    @property
    def _thread(self):
        return self._lane.thread

    def get_matches(self):
        limit = LIVE_QUOTE_MAX_AGE_SECONDS if self.in_play else PREMATCH_QUOTE_MAX_AGE_SECONDS
        return self._book.publishable(
            commission_rate(),
            want_inplay=self.in_play,
            max_age_seconds=limit,
        )

    def get_status(self) -> dict:
        with self._status_lock:
            return dict(self._status)

    def _cycle(self) -> None:
        now = time.time()
        with self._status_lock:
            self._status["last_attempt_at"] = now
        try:
            if now - self._discovered_at >= self._discovery_interval or not self._book.market_ids():
                self._discover()
                self._discovered_at = time.time()
            self._price()
        except FetchError as exc:
            self._fail(str(exc), restricted=exc.restricted)
        except (CatalogueError, PriceError, TypeError, ValueError) as exc:
            self._fail(str(exc))

    def _discover(self) -> None:
        payload = self._transport.discover(in_play_only=self.in_play)
        markets = parse_catalogue(payload)
        if self.in_play:
            markets = [market for market in markets if market.inplay]
        else:
            markets = [market for market in markets if not market.inplay]
        self._book.replace_catalogue(markets)
        with self._status_lock:
            self._status["last_discovery_at"] = time.time()
            self._status["markets_discovered"] = len(markets)
            self._status["event_count"] = len({market.event_id for market in markets})
            self._status["session"] = "public-readonly"
            self._status["error"] = None
        log(
            self.lane,
            f"discovery events={self._status['event_count']} markets={len(markets)}",
        )

    def _price(self) -> None:
        ids = self._book.market_ids()
        if not ids:
            self._succeed()
            return
        batches = self._transport.prices(ids)
        failed: set[str] = set()
        parsed = []
        currency = None
        for batch in batches:
            if batch.error or not isinstance(batch.body, dict):
                failed.update(batch.market_ids)
                log(self.lane, f"batch failed ids={len(batch.market_ids)} reason={batch.error}")
                continue
            try:
                payload = parse_prices(batch.body)
            except PriceError as exc:
                failed.update(batch.market_ids)
                log(self.lane, f"batch parse failed ({exc})")
                continue
            currency = payload.currency or currency
            parsed.extend(payload.markets)
        collected = datetime.now(timezone.utc)
        self._book.apply_prices(parsed, currency, collected, failed)
        self._succeed(failed=len(failed))

    def _succeed(self, failed: int = 0) -> None:
        snap = self._book.snapshot()
        published = len(self.get_matches())
        with self._status_lock:
            self._status["status"] = "running"
            self._status["last_update_at"] = time.time()
            self._status["markets_parsed"] = snap.parsed
            self._status["published"] = published
            self._status["delayed"] = snap.delayed
            self._status["currency"] = snap.currency
            self._status["consecutive_failures"] = 0
            self._status["consecutive_successes"] = self._status["consecutive_successes"] + 1
            if failed:
                self._status["error"] = f"{failed} market(s) failed; successful markets were kept"
            elif snap.delayed:
                self._status["error"] = "delayed exchange data; not published as executable"
            elif commission_rate() is None and snap.parsed:
                self._status["error"] = "commission is not configured; back prices were not published"
            else:
                self._status["error"] = None
        log(
            self.lane,
            f"prices parsed={snap.parsed} published={published} "
            f"delayed={snap.delayed} currency={snap.currency}",
        )

    def _fail(self, message: str, restricted: bool = False) -> None:
        with self._status_lock:
            self._status["status"] = "degraded"
            self._status["error"] = message
            self._status["restricted"] = restricted
            self._status["session"] = "restricted" if restricted else self._status["session"]
            self._status["consecutive_failures"] = self._status["consecutive_failures"] + 1
            self._status["consecutive_successes"] = 0
        log(self.lane, f"cycle failed {message}")

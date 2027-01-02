"""Join the catalogue to the price ladders and decide what may be published.

Delayed and virtual flags stay on the book and on the health card.
During this observation phase they do not block raw back prices.
BACK and LAY are published as separate rows. The matcher keeps them apart.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

from models.match import MatchOdds
from parsers.betfair_exchange.catalogue import MarketInfo, runners_role
from parsers.betfair_exchange.constants import BOOKMAKER, CURRENCY
from parsers.betfair_exchange.prices import MarketBook, best_back, best_lay


@dataclass
class StoredMarket:
    info: MarketInfo
    book: MarketBook | None = None
    currency: str | None = None
    collected_at: datetime | None = None
    price_error: str | None = None


@dataclass
class BookSnapshot:
    events: int = 0
    markets: int = 0
    parsed: int = 0
    published: int = 0
    delayed: bool = False
    virtual: bool = False
    currency: str | None = None
    last_match_time: datetime | None = None
    collected_at: datetime | None = None
    quotes: list[StoredMarket] = field(default_factory=list)


class ExchangeBook:
    def __init__(self):
        self._lock = threading.Lock()
        self._markets: dict[str, StoredMarket] = {}
        self._currency: str | None = None

    def replace_catalogue(self, markets: list[MarketInfo]) -> None:
        with self._lock:
            incoming = {market.market_id: market for market in markets}
            kept = {}
            for market_id, market in incoming.items():
                previous = self._markets.get(market_id)
                kept[market_id] = StoredMarket(
                    info=market,
                    book=previous.book if previous else None,
                    currency=previous.currency if previous else None,
                    collected_at=previous.collected_at if previous else None,
                    price_error=None,
                )
            self._markets = kept

    def apply_names(self, markets: list[MarketInfo]) -> None:
        """Fill fixture names from a rich prematch response. Keep other markets."""
        with self._lock:
            for market in markets:
                previous = self._markets.get(market.market_id)
                if previous is None:
                    self._markets[market.market_id] = StoredMarket(info=market)
                    continue
                previous.info = market

    def apply_prices(self, payload_markets: list[MarketBook], currency: str | None, collected_at: datetime, failed_ids: set[str]) -> None:
        with self._lock:
            if currency:
                self._currency = currency
            by_id = {market.market_id: market for market in payload_markets}
            for market_id, stored in self._markets.items():
                if market_id in failed_ids:
                    continue
                incoming = by_id.get(market_id)
                if incoming is None:
                    continue
                stored.book = incoming
                stored.currency = currency
                stored.collected_at = collected_at
                stored.price_error = None

    def mark_failed(self, market_ids: list[str]) -> None:
        """A failed retrieval is not a fresh price. Drop it from publication."""
        with self._lock:
            for market_id in market_ids:
                stored = self._markets.get(market_id)
                if stored is not None:
                    stored.book = None
                    stored.price_error = "request failed"

    def unpublish(self, market_ids: list[str]) -> None:
        """A successful response omitted these ids. They are not current."""
        with self._lock:
            for market_id in market_ids:
                stored = self._markets.get(market_id)
                if stored is not None:
                    stored.book = None
                    stored.price_error = "omitted"

    def catalogue(self) -> list[StoredMarket]:
        with self._lock:
            return list(self._markets.values())

    def market_ids(self) -> list[str]:
        with self._lock:
            return list(self._markets)

    def snapshot(self) -> BookSnapshot:
        with self._lock:
            rows = list(self._markets.values())
        parsed = [row for row in rows if row.book is not None and row.price_error is None]
        delayed = any(row.book.delayed for row in parsed if row.book is not None)
        virtual = any(row.book.virtual for row in parsed if row.book is not None)
        currencies = {row.currency for row in parsed if row.currency}
        last_match = None
        collected = None
        for row in parsed:
            if row.book and row.book.last_match_time is not None:
                if last_match is None or row.book.last_match_time > last_match:
                    last_match = row.book.last_match_time
            if row.collected_at is not None and (collected is None or row.collected_at > collected):
                collected = row.collected_at
        return BookSnapshot(
            events=len({row.info.event_id for row in rows}),
            markets=len(rows),
            parsed=len(parsed),
            delayed=delayed,
            virtual=virtual,
            currency=next(iter(currencies), self._currency),
            last_match_time=last_match,
            collected_at=collected,
            quotes=rows,
        )

    def publishable(
        self,
        *,
        want_inplay: bool,
        max_age_seconds: float | None = None,
        lane_is_live: bool = False,
    ) -> list[MatchOdds]:
        """Raw best back prices. Delayed and virtual books stay eligible."""
        matches = []
        seen: set[str] = set()
        now = datetime.now(timezone.utc)
        with self._lock:
            rows = list(self._markets.values())
        for stored in rows:
            book = stored.book
            if book is None or stored.price_error or stored.collected_at is None:
                continue
            if max_age_seconds is not None:
                age = (now - stored.collected_at).total_seconds()
                if age > max_age_seconds:
                    continue
            if stored.info.market_id in seen:
                continue
            if book.status not in {"OPEN", ""} or stored.info.status not in {"OPEN", ""}:
                continue
            # The live book is already the in-play lane. Delayed and virtual
            # bymarket responses often leave state.inplay false, which used
            # to drop every priced live market before the VPS post.
            if not lane_is_live and book.inplay != want_inplay:
                continue
            currency = stored.currency or self._currency
            if currency and currency != CURRENCY:
                continue
            seen.add(stored.info.market_id)
            for side, picker in (("BACK", best_back), ("LAY", best_lay)):
                odds = _three_way(stored, book, picker)
                if odds is None:
                    continue
                home, draw, away = odds
                matches.append(
                    MatchOdds(
                        bookmaker=BOOKMAKER,
                        competition=stored.info.competition,
                        sport="football",
                        market="1x2",
                        home_team=stored.info.home,
                        away_team=stored.info.away,
                        home_odds=home,
                        draw_odds=draw,
                        away_odds=away,
                        start_time=stored.info.kickoff,
                        collected_at=stored.collected_at,
                        side=side,
                        feed_type="live" if want_inplay else "prematch",
                        event_status="OPEN",
                        in_play=want_inplay,
                        event_id=str(stored.info.event_id),
                    )
                )
        return matches


def _three_way(stored, book, picker) -> tuple[float, float, float] | None:
    prices = []
    for role in ("HOME", "DRAW", "AWAY"):
        info = runners_role(stored.info.runners, role)
        if info is None or (info.status and info.status != "ACTIVE"):
            return None
        runner = book.runners.get(info.selection_id)
        if runner is None or (runner.status and runner.status != "ACTIVE"):
            return None
        level = picker(runner)
        if level is None:
            return None
        if level.price <= 1.01 or level.price >= 1000:
            return None
        prices.append(round(level.price, 4))
    return prices[0], prices[1], prices[2]

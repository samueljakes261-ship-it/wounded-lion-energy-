"""Parse a bymarket response into ladders keyed by selection id.

`availableToBack` and `availableToLay` stay separate. The first level
is the level the endpoint returned first; the list order is kept.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


class PriceError(ValueError):
    pass


@dataclass
class Level:
    price: float
    size: float
    level: int


@dataclass
class RunnerBook:
    selection_id: int
    status: str
    handicap: float
    back: list[Level] = field(default_factory=list)
    lay: list[Level] = field(default_factory=list)


@dataclass
class MarketBook:
    market_id: str
    event_id: int | None
    status: str
    inplay: bool
    delayed: bool
    virtual: bool
    bet_delay: int | None
    total_matched: float | None
    last_match_time: datetime | None = None
    runners: dict[int, RunnerBook] = field(default_factory=dict)


@dataclass
class PricePayload:
    currency: str | None
    indicative: bool | None
    markets: list[MarketBook]


def parse_prices(payload) -> PricePayload:
    if not isinstance(payload, dict):
        raise PriceError("bymarket response is not an object")
    currency = payload.get("currencyCode")
    markets: list[MarketBook] = []
    seen: set[str] = set()
    for event_type in payload.get("eventTypes") or []:
        if not isinstance(event_type, dict):
            continue
        for event in event_type.get("eventNodes") or []:
            if not isinstance(event, dict):
                continue
            event_id = _int(event.get("eventId"))
            for node in event.get("marketNodes") or []:
                if not isinstance(node, dict):
                    continue
                market_id = str(node.get("marketId") or "")
                if not market_id or market_id in seen:
                    continue
                seen.add(market_id)
                state = node.get("state") if isinstance(node.get("state"), dict) else {}
                markets.append(
                    MarketBook(
                        market_id=market_id,
                        event_id=event_id,
                        status=str(state.get("status") or ""),
                        inplay=bool(state.get("inplay")),
                        delayed=node.get("isMarketDataDelayed") is True,
                        virtual=node.get("isMarketDataVirtual") is True,
                        bet_delay=_int(state.get("betDelay")),
                        total_matched=_float(state.get("totalMatched")),
                        last_match_time=_stamp(state.get("lastMatchTime")),
                        runners=_runner_books(node.get("runners")),
                    )
                )
    return PricePayload(
        currency=str(currency) if currency else None,
        indicative=payload.get("indicative") if isinstance(payload.get("indicative"), bool) else None,
        markets=markets,
    )


def _valid(levels: list[Level]) -> list[Level]:
    return [level for level in levels if level.price > 1 and level.size > 0]


def best_back(runner: RunnerBook | None) -> Level | None:
    """Highest valid BACK. List order is not trusted."""
    if runner is None:
        return None
    valid = _valid(runner.back)
    return max(valid, key=lambda level: level.price) if valid else None


def best_lay(runner: RunnerBook | None) -> Level | None:
    """Lowest valid LAY. List order is not trusted."""
    if runner is None:
        return None
    valid = _valid(runner.lay)
    return min(valid, key=lambda level: level.price) if valid else None


def _runner_books(rows) -> dict[int, RunnerBook]:
    parsed: dict[int, RunnerBook] = {}
    if not isinstance(rows, list):
        return parsed
    for row in rows:
        if not isinstance(row, dict):
            continue
        selection_id = _int(row.get("selectionId"))
        if selection_id is None or selection_id in parsed:
            continue
        state = row.get("state") if isinstance(row.get("state"), dict) else {}
        exchange = row.get("exchange") if isinstance(row.get("exchange"), dict) else {}
        parsed[selection_id] = RunnerBook(
            selection_id=selection_id,
            status=str(state.get("status") or ""),
            handicap=float(row.get("handicap") or 0),
            back=_ladder(exchange.get("availableToBack")),
            lay=_ladder(exchange.get("availableToLay")),
        )
    return parsed


def _ladder(rows) -> list[Level]:
    if not isinstance(rows, list):
        return []
    levels = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            continue
        price = _float(row.get("price"))
        size = _float(row.get("size"))
        if price is None or size is None or price <= 1:
            continue
        levels.append(Level(price=price, size=size, level=index))
    return levels


def _stamp(value) -> datetime | None:
    """Parse Betfair's lastMatchTime. That clock is not our collection time."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

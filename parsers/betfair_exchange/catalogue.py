"""Parse the navigation facet search into football match-odds markets.

The uploaded response nests EVENT_TYPE, then EVENT, then MARKET, then
COMPETITION. Team names, kickoff, and runner roles live in
`attachments`, not in the facet keys.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from parsers.betfair_exchange.constants import FOOTBALL_EVENT_TYPE, MATCH_ODDS


class CatalogueError(ValueError):
    pass


@dataclass
class RunnerInfo:
    selection_id: int
    name: str
    role: str
    status: str
    handicap: float
    sort_priority: int


@dataclass
class MarketInfo:
    market_id: str
    event_id: int
    event_name: str
    competition_id: int | None
    competition: str
    home: str
    away: str
    kickoff: datetime
    inplay: bool
    status: str
    market_type: str
    runners: dict[int, RunnerInfo] = field(default_factory=dict)


def _stamp(value) -> datetime | None:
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


def parse_catalogue(payload) -> list[MarketInfo]:
    if not isinstance(payload, dict):
        raise CatalogueError("facet response is not an object")
    attachments = payload.get("attachments")
    if not isinstance(attachments, dict):
        # A valid empty search (nothing in-play) has no attachments
        # object. That is an empty book, not a protocol error.
        if payload.get("facets") is not None or payload.get("results") is not None:
            return []
        raise CatalogueError("facet response has no attachments")
    markets = attachments.get("markets")
    events = attachments.get("events") or {}
    competitions = attachments.get("competitions") or {}
    if not isinstance(markets, dict):
        # Same case: the search succeeded but attached no markets.
        if "markets" not in attachments:
            return []
        raise CatalogueError("facet response has no market attachments")

    parsed: list[MarketInfo] = []
    seen: set[str] = set()
    for market_id, market in markets.items():
        if not isinstance(market, dict):
            continue
        if str(market.get("marketType") or "") != MATCH_ODDS:
            continue
        if int(market.get("eventTypeId") or 0) != FOOTBALL_EVENT_TYPE:
            continue
        mid = str(market.get("marketId") or market_id)
        if mid in seen:
            continue
        event_id = market.get("eventId")
        event = events.get(str(event_id)) if isinstance(events, dict) else None
        if not isinstance(event, dict):
            continue
        runners = _runners(market.get("runners"))
        if runners is None:
            continue
        home = runners_role(runners, "HOME")
        away = runners_role(runners, "AWAY")
        if home is None or away is None or runners_role(runners, "DRAW") is None:
            continue
        competition_id = market.get("competitionId")
        competition = ""
        if isinstance(competitions, dict) and competition_id is not None:
            row = competitions.get(str(competition_id)) or {}
            if isinstance(row, dict):
                competition = str(row.get("name") or "")
        kickoff = _stamp(event.get("openDate")) or _stamp(market.get("marketTime"))
        if kickoff is None:
            continue
        seen.add(mid)
        try:
            event_number = int(event_id)
        except (TypeError, ValueError):
            continue
        parsed.append(
            MarketInfo(
                market_id=mid,
                event_id=event_number,
                event_name=str(event.get("name") or ""),
                competition_id=int(competition_id) if competition_id is not None else None,
                competition=competition,
                home=home.name,
                away=away.name,
                kickoff=kickoff,
                inplay=bool(market.get("inplay")),
                status=str(market.get("marketStatus") or ""),
                market_type=MATCH_ODDS,
                runners=runners,
            )
        )
    return parsed


def runners_role(runners: dict[int, RunnerInfo], role: str) -> RunnerInfo | None:
    for runner in runners.values():
        if runner.role == role:
            return runner
    return None


def _runners(rows) -> dict[int, RunnerInfo] | None:
    if not isinstance(rows, list):
        return None
    parsed: dict[int, RunnerInfo] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        role = str((row.get("result") or {}).get("type") or "").upper()
        if role not in {"HOME", "AWAY", "DRAW"}:
            continue
        try:
            selection_id = int(row["selectionId"])
        except (KeyError, TypeError, ValueError):
            continue
        parsed[selection_id] = RunnerInfo(
            selection_id=selection_id,
            name=str(row.get("runnerName") or "").strip(),
            role=role,
            status=str(row.get("runnerStatus") or ""),
            handicap=float(row.get("handicap") or 0),
            sort_priority=int(row.get("sortPriority") or 0),
        )
    return parsed

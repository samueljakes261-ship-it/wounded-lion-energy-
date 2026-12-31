"""Prematch market-id library written by discovery and read by the poller."""

from __future__ import annotations

import json
from pathlib import Path

from parsers.betfair_exchange.catalogue import MarketInfo, RunnerInfo

LIBRARY_PATH = Path("runtime/betfair_prematch_markets.json")


def save_markets(markets: list[MarketInfo], path: Path = LIBRARY_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for market in markets:
        rows.append(
            {
                "market_id": market.market_id,
                "event_id": market.event_id,
                "event_name": market.event_name,
                "competition_id": market.competition_id,
                "competition": market.competition,
                "home": market.home,
                "away": market.away,
                "kickoff": market.kickoff.isoformat(),
                "inplay": market.inplay,
                "status": market.status,
                "market_type": market.market_type,
                "runners": [
                    {
                        "selection_id": runner.selection_id,
                        "name": runner.name,
                        "role": runner.role,
                        "status": runner.status,
                        "handicap": runner.handicap,
                        "sort_priority": runner.sort_priority,
                    }
                    for runner in market.runners.values()
                ],
            }
        )
    path.write_text(json.dumps(rows, indent=2), encoding="utf-8")


def load_markets(path: Path = LIBRARY_PATH) -> list[MarketInfo]:
    if not path.exists():
        return []
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    markets = []
    from datetime import datetime

    for row in rows or []:
        if not isinstance(row, dict) or not row.get("market_id"):
            continue
        try:
            kickoff = datetime.fromisoformat(row["kickoff"])
        except (KeyError, TypeError, ValueError):
            continue
        runners = {
            int(item["selection_id"]): RunnerInfo(
                selection_id=int(item["selection_id"]),
                name=str(item.get("name") or ""),
                role=str(item.get("role") or ""),
                status=str(item.get("status") or ""),
                handicap=float(item.get("handicap") or 0),
                sort_priority=int(item.get("sort_priority") or 0),
            )
            for item in row.get("runners") or []
            if isinstance(item, dict) and item.get("selection_id") is not None
        }
        markets.append(
            MarketInfo(
                market_id=str(row["market_id"]),
                event_id=int(row.get("event_id") or 0),
                event_name=str(row.get("event_name") or ""),
                competition_id=row.get("competition_id"),
                competition=str(row.get("competition") or ""),
                home=str(row.get("home") or ""),
                away=str(row.get("away") or ""),
                kickoff=kickoff,
                inplay=bool(row.get("inplay")),
                status=str(row.get("status") or ""),
                market_type=str(row.get("market_type") or "MATCH_ODDS"),
                runners=runners,
            )
        )
    return markets

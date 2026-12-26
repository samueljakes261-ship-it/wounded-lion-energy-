"""Sports list and the captured prematch navigation catalogue."""

from __future__ import annotations

import json
from pathlib import Path

_NAVIGATION = Path(__file__).resolve().parent / "data" / "prematch_navigation.json"


class CatalogueError(Exception):
    pass


def parse_sports(data) -> list[dict]:
    """Sports rows from a decrypted `/live/sports` or `/prematch/sports` body.

    The captured live body is a flat list. `CNT` was empty there, so
    tournament ids are not invented from this list.
    """
    if isinstance(data, dict):
        data = data.get("sports") or data.get("data")
    if not isinstance(data, list):
        raise CatalogueError("sports response is not a list")
    sports = []
    for row in data:
        if not isinstance(row, dict) or row.get("Id") is None:
            continue
        try:
            sport_id = int(row["Id"])
        except (TypeError, ValueError):
            continue
        sports.append(
            {
                "id": sport_id,
                "name": str(row.get("N") or "").strip(),
                "english": str(row.get("EGN") or "").strip(),
                "events": _count(row.get("EC")),
                "in_play": _count(row.get("LIC")),
                "scheduled": _count(row.get("LSC")),
                "not_started": _count(row.get("NPTLEC")),
                "championships": row.get("CNT") if isinstance(row.get("CNT"), list) else [],
            }
        )
    return sports


def live_sport_ids(sports: list[dict]) -> list[int]:
    """Football plus every non-virtual sport that currently has in-play events."""
    return _sport_ids(sports, "in_play")


def prematch_sport_ids(sports: list[dict]) -> list[int]:
    """Football plus every non-virtual sport that currently has fixtures not yet started."""
    return _sport_ids(sports, "not_started")


def _sport_ids(sports: list[dict], counter: str) -> list[int]:
    ids: list[int] = []
    for sport in sports:
        if _virtual(sport):
            continue
        if sport["id"] == 1 or sport.get(counter, 0) > 0:
            if sport["id"] not in ids:
                ids.append(sport["id"])
    if 1 not in ids:
        ids.insert(0, 1)
    return ids


def parse_tournaments(data) -> list[dict]:
    """Rows from a decrypted gettournamentsbygroupid body.

    The captured group 2348 body is a flat list of tournaments. It has
    names and event counts, and no prices.
    """
    if isinstance(data, dict):
        data = data.get("tournaments") or data.get("data")
    if not isinstance(data, list):
        raise CatalogueError("tournament response is not a list")
    rows = []
    seen = set()
    for row in data:
        if not isinstance(row, dict) or row.get("TournamentId") is None:
            continue
        try:
            tournament_id = int(row["TournamentId"])
        except (TypeError, ValueError):
            continue
        if tournament_id in seen:
            continue
        seen.add(tournament_id)
        try:
            championship_id = int(row["ChampionshipId"]) if row.get("ChampionshipId") is not None else None
        except (TypeError, ValueError):
            championship_id = None
        try:
            sport_id = int(row["SportId"]) if row.get("SportId") is not None else None
        except (TypeError, ValueError):
            sport_id = None
        rows.append(
            {
                "tournament_id": tournament_id,
                "tournament": str(row.get("TournamentName") or "").strip(),
                "tournament_en": str(row.get("EnglishTournamentName") or "").strip(),
                "championship_id": championship_id,
                "championship": str(row.get("ChampionshipName") or "").strip(),
                "championship_en": str(row.get("EnglishChampionshipName") or "").strip(),
                "sport_id": sport_id,
                "sport": str(row.get("EnglishSportName") or row.get("SportName") or "").strip(),
                "events": _count(row.get("EventsCount")),
            }
        )
    return rows


def load_navigation(path: Path | None = None) -> list[dict]:
    raw = json.loads((path or _NAVIGATION).read_text(encoding="utf-8"))
    rows = []
    seen = set()
    for row in raw:
        sport = int(row["sport"])
        country = int(row["country"])
        champ = int(row["champ"])
        key = (sport, country, champ)
        if key in seen:
            continue
        seen.add(key)
        rows.append({"sport": sport, "country": country, "champ": champ})
    return rows


def championship_ids(rows: list[dict], sport_id: int | None = None) -> set[int]:
    return {
        int(row["champ"])
        for row in rows
        if sport_id is None or int(row["sport"]) == int(sport_id)
    }


def _count(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _virtual(sport: dict) -> bool:
    label = f"{sport.get('english', '')} {sport.get('name', '')}".lower()
    return "sanal" in label or "virtual" in label

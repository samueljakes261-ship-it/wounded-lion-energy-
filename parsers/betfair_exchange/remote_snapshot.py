"""Betfair MatchOdds posted by the PC collector.

The file holds odds fields only. It does not store the application
key, a proxy address, or the ingest token. A newer post replaces the
previous book for that lane.
"""

from __future__ import annotations

import hmac
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from models.match import MatchOdds
from parsers.betfair_exchange.constants import (
    LIVE_QUOTE_MAX_AGE_SECONDS,
    PREMATCH_QUOTE_MAX_AGE_SECONDS,
)

ROOT = Path(__file__).resolve().parents[2]
BOOKMAKER = "Betfair"


class IngestRejected(Exception):
    def __init__(self, status_code: int, reason: str):
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason


def snapshot_path(lane: str) -> Path:
    name = "betfair_exchange_live.json" if lane == "live" else "betfair_exchange_prematch.json"
    override = "BETFAIR_EXCHANGE_LIVE_SNAPSHOT" if lane == "live" else "BETFAIR_EXCHANGE_PREMATCH_SNAPSHOT"
    raw = (os.environ.get(override) or "").strip()
    if raw:
        return Path(raw)
    return ROOT / "runtime" / name


def max_age_seconds(lane: str) -> float:
    if lane == "live":
        return LIVE_QUOTE_MAX_AGE_SECONDS
    return PREMATCH_QUOTE_MAX_AGE_SECONDS


def _parse_time(value) -> datetime | None:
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


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def match_to_payload(match: MatchOdds) -> dict:
    return {
        "bookmaker": BOOKMAKER,
        "competition": match.competition,
        "sport": match.sport,
        "market": match.market,
        "home_team": match.home_team,
        "away_team": match.away_team,
        "home_odds": match.home_odds,
        "draw_odds": match.draw_odds,
        "away_odds": match.away_odds,
        "start_time": _iso(match.start_time),
        "collected_at": _iso(match.collected_at),
        "side": match.side,
        "feed_type": match.feed_type,
        "event_status": match.event_status,
        "in_play": match.in_play,
        "event_id": match.event_id,
    }


def match_from_payload(row: dict, lane: str) -> MatchOdds:
    if not isinstance(row, dict):
        raise IngestRejected(400, "match row is not an object")
    bookmaker = str(row.get("bookmaker") or "").strip().lower()
    if bookmaker != BOOKMAKER.lower():
        raise IngestRejected(400, "only Betfair rows are accepted")
    feed_type = str(row.get("feed_type") or "").strip().lower()
    if feed_type != lane:
        raise IngestRejected(400, f"only {lane} rows are accepted")
    side = str(row.get("side") or "").strip().upper()
    # Older collectors omit side. This ingest only stores back prices, so a
    # missing side is BACK. An explicit other side is still rejected.
    if not side:
        side = "BACK"
    if side != "BACK":
        raise IngestRejected(400, "only back prices are accepted")
    start = _parse_time(row.get("start_time"))
    collected = _parse_time(row.get("collected_at"))
    if start is None or collected is None:
        raise IngestRejected(400, "match timestamps are missing")
    # Receipt time is the VPS clock, applied by the caller. The PC clock
    # is not compared here: a difference of more than 30 seconds was
    # rejecting every post with HTTP 409 before the engine saw it.
    try:
        home = float(row["home_odds"])
        draw = float(row["draw_odds"])
        away = float(row["away_odds"])
    except (KeyError, TypeError, ValueError) as exc:
        raise IngestRejected(400, "match odds are missing") from exc
    if home <= 1 or draw <= 1 or away <= 1:
        raise IngestRejected(400, "match odds are missing")
    return MatchOdds(
        bookmaker=BOOKMAKER,
        competition=str(row.get("competition") or ""),
        sport=str(row.get("sport") or "football"),
        market=str(row.get("market") or "1x2"),
        home_team=str(row.get("home_team") or ""),
        away_team=str(row.get("away_team") or ""),
        home_odds=home,
        draw_odds=draw,
        away_odds=away,
        start_time=start,
        collected_at=collected,
        side="BACK",
        feed_type=lane,
        event_status=str(row.get("event_status") or "OPEN"),
        in_play=bool(row.get("in_play")),
        event_id=None if row.get("event_id") is None else str(row.get("event_id")),
    )


def _read(lane: str) -> dict | None:
    path = snapshot_path(lane)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _write(lane: str, payload: dict) -> None:
    path = snapshot_path(lane)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.chmod(temporary, 0o644)
    temporary.replace(path)
    os.chmod(path, 0o644)


def _authorized(header: str) -> bool:
    expected = (os.environ.get("BETFAIR_EXCHANGE_INGEST_TOKEN") or "").strip()
    if not expected:
        raise IngestRejected(503, "ingest token is not configured")
    offered = (header or "").strip()
    if offered.lower().startswith("bearer "):
        offered = offered[7:].strip()
    if not offered:
        return False
    return hmac.compare_digest(offered.encode("utf-8"), expected.encode("utf-8"))


def accept_remote_snapshot(lane: str, body: dict, authorization: str, now: datetime | None = None) -> dict:
    """Store one lane. An empty post leaves the previous book in place."""
    if lane not in {"live", "prematch"}:
        raise IngestRejected(400, "unknown lane")
    if not isinstance(body, dict):
        raise IngestRejected(400, "body must be an object")
    if not _authorized(authorization):
        raise IngestRejected(401, "unauthorized")
    current_time = now or datetime.now(timezone.utc)
    rows = body.get("matches")
    if not isinstance(rows, list) or not rows:
        return {"accepted": False, "reason": "no matches"}
    parsed = []
    skipped = 0
    for row in rows:
        try:
            parsed.append(match_from_payload(row, lane))
        except IngestRejected as exc:
            if exc.reason != "only back prices are accepted":
                raise
            skipped += 1
    if not parsed:
        raise IngestRejected(400, "only back prices are accepted")
    newest = max(match.collected_at for match in parsed)
    stamped = _iso(current_time)
    stored_rows = []
    for match in parsed:
        row = match_to_payload(match)
        row["collected_at"] = stamped
        stored_rows.append(row)
    stored = {
        "collected_at": stamped,
        "received_at": stamped,
        "odds_at": _iso(newest),
        "count": len(stored_rows),
        "matches": stored_rows,
        "delayed": bool(body.get("delayed")),
        "virtual": bool(body.get("virtual")),
        "notice": body.get("notice") if isinstance(body.get("notice"), str) else None,
        "route": body.get("route") if body.get("route") in {"direct", "proxy"} else None,
        "last_match_time": body.get("last_match_time") if isinstance(body.get("last_match_time"), str) else None,
    }
    _write(lane, stored)
    return {"accepted": True, "count": stored["count"], "collected_at": stored["collected_at"]}


def load_fresh_matches(lane: str, now: datetime | None = None) -> list[MatchOdds] | None:
    payload = _read(lane)
    if not payload:
        return None
    current_time = now or datetime.now(timezone.utc)
    collected = _parse_time(payload.get("received_at")) or _parse_time(payload.get("collected_at"))
    if collected is None:
        return None
    age = (current_time - collected).total_seconds()
    if age < -30 or age > max_age_seconds(lane):
        return None
    rows = payload.get("matches")
    if not isinstance(rows, list) or not rows:
        return None
    loaded = []
    for row in rows:
        if isinstance(row, dict):
            refreshed = dict(row)
            refreshed["collected_at"] = payload.get("collected_at")
            loaded.append(match_from_payload(refreshed, lane))
    return loaded or None


def dashboard_receipt(lane: str, now: datetime | None = None) -> dict | None:
    payload = _read(lane)
    if not payload:
        return None
    current_time = now or datetime.now(timezone.utc)
    stamp = _parse_time(payload.get("received_at")) or _parse_time(payload.get("collected_at"))
    if stamp is None:
        return None
    age = (current_time - stamp).total_seconds()
    if age < -30 or age > max_age_seconds(lane):
        return None
    try:
        count = int(payload.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    return {
        "age": max(age, 0.0),
        "count": count,
        "delayed": bool(payload.get("delayed")),
        "virtual": bool(payload.get("virtual")),
        "notice": payload.get("notice"),
        "route": payload.get("route") or "local-pc",
        "last_match_time": payload.get("last_match_time"),
        "collected_at": payload.get("collected_at"),
    }


def live_feed(now: datetime | None = None) -> dict | None:
    return _feed("live", now)


def prematch_feed(now: datetime | None = None) -> dict | None:
    return _feed("prematch", now)


def _feed(lane: str, now: datetime | None) -> dict | None:
    matches = load_fresh_matches(lane, now)
    receipt = dashboard_receipt(lane, now)
    if matches is None or receipt is None:
        return None
    current = now or datetime.now(timezone.utc)
    return {
        "matches": matches,
        "age": receipt["age"],
        "last_update_at": current.timestamp() - receipt["age"],
        "event_count": len(matches),
        "receipt": receipt,
    }

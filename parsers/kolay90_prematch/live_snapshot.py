"""Kolay90 live snapshot sent from the Windows collector.

The logged-in Chrome stays on the PC. This file holds MatchOdds fields
only. The VPS Chrome worker is not the source of these rows.
"""

from __future__ import annotations

import hmac
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from models.match import MatchOdds

ROOT = Path(__file__).resolve().parents[2]
BOOKMAKER = "kolay90"


class IngestRejected(Exception):
    def __init__(self, status_code: int, reason: str):
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason


def max_age_seconds() -> float:
    """How long accepted live prices may enter the matcher.

    The dashboard uses a longer window. This one only decides whether
    the prices themselves are still usable.
    """
    try:
        value = float(os.getenv("KOLAY90_LIVE_MAX_AGE_SECONDS", "90"))
    except ValueError:
        value = 90.0
    return value if value > 0 else 90.0


def dashboard_max_age_seconds() -> float:
    """How long the live card stays running after the PC posts.

    Prematch already stays running for this long. The live card was
    falling back to the VPS Chrome worker after 90 seconds, which is
    why it stayed degraded while prematch stayed running.
    """
    from prematch.pipeline import PREMATCH_MAX_ODDS_AGE_SECONDS

    return float(PREMATCH_MAX_ODDS_AGE_SECONDS)


def snapshot_path() -> Path:
    raw = (os.environ.get("KOLAY90_LIVE_REMOTE_SNAPSHOT") or "").strip()
    if raw:
        return Path(raw)
    return ROOT / "runtime" / "kolay90_live_remote_snapshot.json"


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
    return value.astimezone(timezone.utc).isoformat()


def match_to_payload(match: MatchOdds) -> dict:
    payload = {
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
        "feed_type": "live",
    }
    if match.line is not None:
        payload["line"] = match.line
    return payload


def match_from_payload(row: dict, now: datetime) -> MatchOdds:
    if not isinstance(row, dict):
        raise IngestRejected(400, "match row is not an object")
    bookmaker = str(row.get("bookmaker") or "").strip().lower()
    if bookmaker != BOOKMAKER:
        raise IngestRejected(400, "only kolay90 live rows are accepted")
    feed_type = str(row.get("feed_type") or "live").strip().lower()
    if feed_type != "live":
        raise IngestRejected(400, "only live rows are accepted")
    start = _parse_time(row.get("start_time"))
    if start is None:
        raise IngestRejected(400, "match timestamps are missing")
    try:
        home = float(row["home_odds"])
        draw = float(row["draw_odds"])
        away = float(row["away_odds"])
    except (KeyError, TypeError, ValueError) as exc:
        raise IngestRejected(400, "match odds are missing") from exc
    line = row.get("line")
    if line not in (None, ""):
        line = float(line)
    else:
        line = None
    return MatchOdds(
        bookmaker=BOOKMAKER,
        competition=str(row.get("competition") or ""),
        sport=str(row.get("sport") or "Football"),
        market=str(row.get("market") or "1X2"),
        home_team=str(row.get("home_team") or ""),
        away_team=str(row.get("away_team") or ""),
        home_odds=home,
        draw_odds=draw,
        away_odds=away,
        start_time=start,
        collected_at=now,
        feed_type="live",
        line=line,
    )


def _read() -> dict | None:
    path = snapshot_path()
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _write(payload: dict) -> None:
    path = snapshot_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.chmod(temporary, 0o644)
    temporary.replace(path)
    os.chmod(path, 0o644)


def _authorized(header: str) -> bool:
    expected = (os.environ.get("KOLAY90_INGEST_TOKEN") or "").strip()
    if not expected:
        raise IngestRejected(503, "ingest token is not configured")
    offered = (header or "").strip()
    if offered.lower().startswith("bearer "):
        offered = offered[7:].strip()
    if not offered:
        return False
    return hmac.compare_digest(offered.encode("utf-8"), expected.encode("utf-8"))


def store_live_board(rows: list, now: datetime, *, drop_invalid: bool = False) -> dict:
    """Store an authenticated live board. An empty list still refreshes the card."""
    if not isinstance(rows, list):
        raise IngestRejected(400, "matches must be a list")
    if len(rows) > 20000:
        raise IngestRejected(413, "too many matches")
    parsed = []
    for row in rows:
        try:
            parsed.append(match_from_payload(row, now))
        except IngestRejected:
            if not drop_invalid:
                raise
    stamped = _iso(now)
    stored = {
        "collected_at": stamped,
        "odds_at": stamped,
        "received_at": stamped,
        "auth_phase": "AUTHENTICATED",
        "count": len(parsed),
        "matches": [match_to_payload(match) for match in parsed],
    }
    _write(stored)
    return {"accepted": True, "count": len(parsed), "collected_at": stored["collected_at"]}


def note_pc_session(now: datetime) -> None:
    """The working prematch post is the same PC login. Keep the live card on it.

    This does not replace live prices. It only moves the receipt the
    dashboard reads, so the VPS Chrome worker cannot paint the card
    degraded between posts.
    """
    payload = _read()
    stamped = _iso(now)
    if payload and payload.get("auth_phase") == "AUTHENTICATED":
        updated = dict(payload)
        updated["received_at"] = stamped
        _write(updated)
        return
    _write(
        {
            "collected_at": stamped,
            "received_at": stamped,
            "auth_phase": "AUTHENTICATED",
            "count": 0,
            "matches": [],
        }
    )


def accept_remote_snapshot(body: dict, authorization: str, now: datetime | None = None) -> dict:
    """Store live rows, or an authenticated empty board, from the PC."""
    if not isinstance(body, dict):
        raise IngestRejected(400, "body must be an object")
    if not _authorized(authorization):
        raise IngestRejected(401, "unauthorized")
    current_time = now or datetime.now(timezone.utc)
    phase = str(body.get("auth_phase") or "")
    if phase in {"SESSION_EXPIRED", "AWAITING_MANUAL_AUTH", "AUTHENTICATION_FAILED"}:
        return {"accepted": False, "reason": "session_expired"}
    rows = body.get("matches")
    if rows is None:
        return {"accepted": False, "reason": "no matches"}
    return store_live_board(rows, current_time)


def load_fresh_matches(now: datetime | None = None) -> list[MatchOdds] | None:
    payload = _read()
    if not payload or payload.get("auth_phase") != "AUTHENTICATED":
        return None
    current_time = now or datetime.now(timezone.utc)
    collected = _parse_time(payload.get("odds_at")) or _parse_time(payload.get("collected_at"))
    if collected is None:
        return None
    age = (current_time - collected).total_seconds()
    if age < -30 or age > max_age_seconds():
        return None
    rows = payload.get("matches")
    if not isinstance(rows, list):
        return None
    return [match_from_payload(row, current_time) for row in rows]


def dashboard_receipt(now: datetime | None = None) -> dict | None:
    """Age of the VPS accept. An empty authenticated board still counts."""
    payload = _read()
    if not payload or payload.get("auth_phase") != "AUTHENTICATED":
        return None
    current_time = now or datetime.now(timezone.utc)
    stamp = _parse_time(payload.get("received_at")) or _parse_time(payload.get("collected_at"))
    if stamp is None:
        return None
    age = (current_time - stamp).total_seconds()
    if age < -30 or age > dashboard_max_age_seconds():
        return None
    try:
        count = int(payload.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    return {"age": max(age, 0.0), "count": count}


def remote_collection_age(now: datetime | None = None) -> float | None:
    """Seconds since the VPS accepted a live post, including an empty board."""
    receipt = dashboard_receipt(now)
    if receipt is None:
        return None
    return receipt["age"]


def live_feed(now: datetime | None = None) -> dict | None:
    """Fresh PC live rows for one engine tick. None when the post is stale."""
    matches = load_fresh_matches(now)
    age = remote_collection_age(now)
    if matches is None or age is None:
        return None
    current = now or datetime.now(timezone.utc)
    return {
        "matches": matches,
        "age": age,
        "last_update_at": current.timestamp() - age,
        "event_count": len(matches),
    }

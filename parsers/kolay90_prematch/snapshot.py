"""Kolay90 prematch snapshot sent from a local Windows collector.

The file holds MatchOdds fields only. It never stores cookies, passwords,
or browser-profile data. A newer successful snapshot replaces the previous
one. An older or unauthenticated payload does not refresh it.
"""

from __future__ import annotations

import hmac
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from models.match import MatchOdds
from prematch.pipeline import PREMATCH_MAX_ODDS_AGE_SECONDS

ROOT = Path(__file__).resolve().parents[2]
BOOKMAKER = "kolay90"


class IngestRejected(Exception):
    def __init__(self, status_code: int, reason: str):
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason


def snapshot_path() -> Path:
    raw = (os.environ.get("KOLAY90_REMOTE_SNAPSHOT") or "").strip()
    if raw:
        return Path(raw)
    return ROOT / "runtime" / "kolay90_remote_snapshot.json"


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
        "feed_type": "prematch",
        "tournament_id": match.tournament_id,
        "line": match.line,
    }


def match_from_payload(row: dict, now: datetime) -> MatchOdds:
    if not isinstance(row, dict):
        raise IngestRejected(400, "match row is not an object")
    bookmaker = str(row.get("bookmaker") or "").strip().lower()
    if bookmaker != BOOKMAKER:
        raise IngestRejected(400, "only kolay90 prematch rows are accepted")
    feed_type = str(row.get("feed_type") or "prematch").strip().lower()
    if feed_type != "prematch":
        raise IngestRejected(400, "only prematch rows are accepted")
    start = _parse_time(row.get("start_time"))
    collected = _parse_time(row.get("collected_at"))
    if start is None or collected is None:
        raise IngestRejected(400, "match timestamps are missing")
    age = (now - collected).total_seconds()
    if age < -30 or age > PREMATCH_MAX_ODDS_AGE_SECONDS:
        raise IngestRejected(409, "stale")
    try:
        home = float(row["home_odds"])
        draw = float(row["draw_odds"])
        away = float(row["away_odds"])
    except (KeyError, TypeError, ValueError) as exc:
        raise IngestRejected(400, "match odds are missing") from exc
    line = row.get("line")
    if line is not None:
        line = float(line)
    return MatchOdds(
        bookmaker=BOOKMAKER,
        competition=str(row.get("competition") or ""),
        sport=str(row.get("sport") or ""),
        market=str(row.get("market") or ""),
        home_team=str(row.get("home_team") or ""),
        away_team=str(row.get("away_team") or ""),
        home_odds=home,
        draw_odds=draw,
        away_odds=away,
        start_time=start,
        collected_at=collected,
        side=row.get("side"),
        feed_type="prematch",
        tournament_id=row.get("tournament_id"),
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
    # The API process writes this file and the engine process reads it.
    # 0600 hides a fresh snapshot from the engine when those are different
    # users, so the dashboard stays on the failed VPS Chrome worker.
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


def _touch_receipt(payload: dict, now: datetime) -> dict:
    """Reconfirm the stored book. Repeat posts must not let the card age out."""
    stamped = _iso(now)
    matches = []
    for row in payload.get("matches") or []:
        if isinstance(row, dict):
            row = dict(row)
            row["collected_at"] = stamped
            matches.append(row)
    stored = {
        "collected_at": stamped,
        "received_at": stamped,
        "odds_at": payload.get("odds_at") or payload.get("collected_at"),
        "auth_phase": "AUTHENTICATED",
        "count": len(matches),
        "matches": matches,
    }
    _write(stored)
    return stored


def _confirmed_rows(parsed: list, now: datetime) -> list:
    stamped = _iso(now)
    rows = []
    for match in parsed:
        row = match_to_payload(match)
        row["collected_at"] = stamped
        rows.append(row)
    return rows


def _store_live_rows(rows, now: datetime) -> dict | None:
    if not isinstance(rows, list):
        return None
    try:
        from parsers.kolay90_prematch.live_snapshot import store_live_board

        return store_live_board(rows, now, drop_invalid=True)
    except Exception:
        return None


def _with_live_session(result: dict, now: datetime, live_result: dict | None) -> dict:
    """A prematch accept already proves the PC session. Do not leave live on the VPS worker."""
    if not result.get("accepted") or live_result is not None:
        return result
    try:
        from parsers.kolay90_prematch.live_snapshot import note_pc_session

        note_pc_session(now)
    except Exception:
        return result
    return result


def accept_remote_snapshot(body: dict, authorization: str, now: datetime | None = None) -> dict:
    """Store a fresh Kolay90 snapshot. Rejects secrets and stale rows.

    ``live_matches`` rides on this same post. The prematch URL is the one
    the PC already uses, so the live card updates even when ``/kolay90/live``
    is not what the collector reached.
    """
    if not isinstance(body, dict):
        raise IngestRejected(400, "body must be an object")
    if not _authorized(authorization):
        raise IngestRejected(401, "unauthorized")
    current_time = now or datetime.now(timezone.utc)
    phase = str(body.get("auth_phase") or "")
    if phase in {"SESSION_EXPIRED", "AWAITING_MANUAL_AUTH", "AUTHENTICATION_FAILED"}:
        return {"accepted": False, "reason": "session_expired"}
    rows = body.get("matches")
    live_rows = body.get("live_matches")
    if rows is None and not isinstance(live_rows, list):
        return {"accepted": False, "reason": "no matches"}
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise IngestRejected(400, "matches must be a list")
    if len(rows) > 20000:
        raise IngestRejected(413, "too many matches")
    parsed = []
    for row in rows:
        try:
            parsed.append(match_from_payload(row, current_time))
        except IngestRejected as exc:
            if exc.reason == "stale":
                continue
            raise
    live_result = _store_live_rows(live_rows, current_time)
    previous = _read()
    if not parsed:
        if previous and previous.get("matches"):
            stored = _touch_receipt(previous, current_time)
            result = {
                "accepted": True,
                "unchanged": True,
                "count": stored["count"],
                "collected_at": stored["collected_at"],
            }
        else:
            result = {"accepted": False, "reason": "no matches"}
        if live_result is not None:
            result = {
                "accepted": True,
                "unchanged": result.get("unchanged", False),
                "count": result.get("count", 0),
                "collected_at": result.get("collected_at"),
                "live_count": live_result["count"],
            }
        return _with_live_session(result, current_time, live_result)
    newest = max(match.collected_at for match in parsed)
    previous_odds = _parse_time((previous or {}).get("odds_at")) or _parse_time(
        (previous or {}).get("collected_at")
    )
    if previous_odds is not None and newest <= previous_odds and previous.get("matches"):
        stored = _touch_receipt(previous, current_time)
        result = {
            "accepted": True,
            "unchanged": True,
            "count": stored["count"],
            "collected_at": stored["collected_at"],
        }
    else:
        stamped = _iso(current_time)
        stored = {
            "collected_at": stamped,
            "received_at": stamped,
            "odds_at": _iso(newest),
            "auth_phase": "AUTHENTICATED",
            "count": len(parsed),
            "matches": _confirmed_rows(parsed, current_time),
        }
        _write(stored)
        result = {"accepted": True, "count": len(parsed), "collected_at": stored["collected_at"]}
    if live_result is not None:
        result["live_count"] = live_result["count"]
    return _with_live_session(result, current_time, live_result)


def load_fresh_matches(now: datetime | None = None) -> list[MatchOdds] | None:
    """Return the stored rows when their collection time is still fresh."""
    payload = _read()
    if not payload:
        return None
    current_time = now or datetime.now(timezone.utc)
    collected = _parse_time(payload.get("received_at")) or _parse_time(payload.get("collected_at"))
    if collected is None:
        return None
    age = (current_time - collected).total_seconds()
    if age < -30 or age > PREMATCH_MAX_ODDS_AGE_SECONDS:
        return None
    if payload.get("auth_phase") != "AUTHENTICATED":
        return None
    rows = payload.get("matches")
    if not isinstance(rows, list) or not rows:
        return None
    return [match_from_payload(row, current_time) for row in rows]


def prefer_remote_kolay90(worker_matches, now: datetime | None = None) -> list:
    """Use a fresh PC snapshot when one exists. Otherwise keep worker rows."""
    remote = load_fresh_matches(now)
    if remote is not None:
        return remote
    return list(worker_matches or [])


def remote_is_fresh(now: datetime | None = None) -> bool:
    return load_fresh_matches(now) is not None


def dashboard_receipt(now: datetime | None = None) -> dict | None:
    """Age of the VPS accept, for the dashboard. The PC clock is not used.

    A post the API just accepted must keep this card running. The VPS
    Chrome worker's own failures are a different collector.
    """
    payload = _read()
    if not payload or payload.get("auth_phase") != "AUTHENTICATED":
        return None
    current_time = now or datetime.now(timezone.utc)
    stamp = _parse_time(payload.get("received_at")) or _parse_time(payload.get("collected_at"))
    if stamp is None:
        return None
    age = (current_time - stamp).total_seconds()
    if age < -30 or age > PREMATCH_MAX_ODDS_AGE_SECONDS:
        return None
    try:
        count = int(payload.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    return {"age": max(age, 0.0), "count": count}


def remote_collection_age(now: datetime | None = None) -> float | None:
    """Seconds since the VPS accepted the snapshot, while that book is fresh."""
    receipt = dashboard_receipt(now)
    if receipt is None:
        return None
    return receipt["age"]

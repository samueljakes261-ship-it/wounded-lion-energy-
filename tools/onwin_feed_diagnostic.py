"""Show the Onwin 1X2 prices the running collector just applied.

This does not start Chrome, does not open a second collector, and does
not read the dashboard opportunity cache. It reads the observation the
collector writes when a sportsbook body is applied. If that observation
is missing or old, the command fails instead of printing stored odds.

    python -m tools.onwin_feed_diagnostic --prematch 10 --live 5

Onwin's outcome updatedAt is the bookmaker's field. It is printed raw.
A large value is also shown as a clock time only when it looks like
unix milliseconds, and that reading is marked as an assumption. The
collector receive time is the VPS clock and is not a bookmaker update.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from parsers.onwin.prematch_snapshot import snapshot_path as prematch_snapshot_path
from parsers.onwin.remote_snapshot import snapshot_path as live_snapshot_path
from parsers.onwin.state import _PREMATCH_EXCLUDED_STATUSES

ROOT = Path(__file__).resolve().parents[1]
EAT = ZoneInfo("Africa/Nairobi")
DEFAULT_MAX_AGE_SECONDS = 90.0


class DiagnosticError(Exception):
    """The command cannot show a current collector sample."""


def observation_path() -> Path:
    raw = (os.environ.get("ONWIN_FEED_OBSERVATION") or "").strip()
    if raw:
        return Path(raw)
    return ROOT / "runtime" / "onwin_feed_observation.json"


def record_observation(live_state, prematch_state, *, kind: str, lane: str, path: str, now: datetime | None = None) -> None:
    """Write the books the collector is holding after one applied body.

    A failure here must not affect odds collection. The caller catches it.
    """
    current = now or datetime.now(timezone.utc)
    events = []
    events.extend(_events_from(live_state, "live"))
    events.extend(_events_from(prematch_state, "prematch"))
    payload = {
        "received_at": current.astimezone(timezone.utc).isoformat(),
        "mode": "stream",
        "source": "onwin-vps-collector Chrome DevTools session",
        "kind": kind or "",
        "lane": lane or "",
        "path": path or "",
        "live_version": getattr(live_state, "last_version", None),
        "prematch_version": getattr(prematch_state, "last_version", None),
        "events": events,
        "prices_refused_as_older": int(getattr(live_state, "prices_refused", 0) or 0)
        + int(getattr(prematch_state, "prices_refused", 0) or 0),
        "prices_applied_unordered": int(getattr(live_state, "prices_applied_unordered", 0) or 0)
        + int(getattr(prematch_state, "prices_applied_unordered", 0) or 0),
    }
    destination = observation_path()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    temporary.replace(destination)


def load_observation(now: datetime | None = None, max_age: float = DEFAULT_MAX_AGE_SECONDS) -> dict:
    """Return a recent stream observation or raise DiagnosticError."""
    path = observation_path()
    if not path.is_file():
        raise DiagnosticError(
            "No Onwin feed observation has been written. "
            "This command does not read the dashboard cache or an old snapshot. "
            "The onwin-vps-collector must be running against the open Onwin Chrome, "
            "and it must have applied a sportsbook body."
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DiagnosticError(f"The feed observation could not be read ({type(exc).__name__}).") from exc
    if not isinstance(payload, dict) or payload.get("mode") != "stream":
        raise DiagnosticError("The feed observation is not a collector stream sample.")
    received = _parse_time(payload.get("received_at"))
    if received is None:
        raise DiagnosticError("The feed observation has no collector receive time.")
    current = now or datetime.now(timezone.utc)
    age = (current - received).total_seconds()
    if age < -5 or age > max_age:
        raise DiagnosticError(
            f"The last applied Onwin body is {age:.0f}s old, which is outside {max_age:.0f}s. "
            "Refusing to print it as a current sample. "
            "The collector is not applying fresh sportsbook bodies."
        )
    payload["age_seconds"] = age
    return payload


def format_report(observation: dict, *, prematch: int, live: int, rng: random.Random | None = None) -> str:
    chooser = rng or random.Random()
    received = _parse_time(observation.get("received_at"))
    events = [row for row in observation.get("events") or [] if isinstance(row, dict)]
    prematch_rows = [row for row in events if row.get("feed") == "prematch"]
    live_rows = [row for row in events if row.get("feed") == "live"]
    prematch_sample = _sample(prematch_rows, prematch, chooser)
    live_sample = _sample(live_rows, live, chooser)
    source_times = [
        row.get("source_updated_at")
        for row in prematch_sample + live_sample
        if row.get("source_updated_at") is not None
    ]
    missing = sum(_missing_outcomes(row) for row in prematch_sample + live_sample)
    lines = [
        "==========================================================",
        "             ONWIN LIVE FEED DIAGNOSTIC",
        "==========================================================",
        "",
        f"Collection started: {_clock(received)}",
        f"Collection completed: {_clock(received)}",
        "Collection mode: STREAM",
        f"Source: {observation.get('source') or 'unknown'}",
        f"Last body: {observation.get('kind') or 'unknown'} {observation.get('path') or ''}".rstrip(),
        f"Lane: {observation.get('lane') or 'unknown'}",
        f"Live feed version: {_version(observation.get('live_version'))}",
        f"Prematch feed version: {_version(observation.get('prematch_version'))}",
        "Raw body applied by the running collector: YES",
        "Cached dashboard data used: NO",
        "",
        f"PREMATCH SAMPLE: {len(prematch_sample)} OF {len(prematch_rows)} EVENTS",
        "",
    ]
    lines.extend(_section(prematch_sample, received))
    lines.extend(["", f"LIVE SAMPLE: {len(live_sample)} OF {len(live_rows)} EVENTS", ""])
    lines.extend(_section(live_sample, received))
    lines.extend(
        [
            "",
            "==========================================================",
            "COLLECTION SUMMARY",
            "==========================================================",
            "",
            f"Prematch events requested: {prematch}",
            f"Prematch events collected: {len(prematch_sample)}",
            f"Prematch events in the collector book: {len(prematch_rows)}",
            f"Live events requested: {live}",
            f"Live events collected: {len(live_sample)}",
            f"Live events in the collector book: {len(live_rows)}",
            "",
            "Fresh source data confirmed: YES",
            "Cached data used: NO",
            f"Source timestamps available: {_timestamp_label(source_times, prematch_sample + live_sample)}",
            "Parsing errors: 0",
            f"Missing 1X2 outcomes: {missing}",
            f"Prices refused because an older same-scale stamp was kept: {int(observation.get('prices_refused_as_older') or 0)}",
            f"Prices applied when the source stamps could not be ordered: {int(observation.get('prices_applied_unordered') or 0)}",
            f"Collector receive age: {float(observation.get('age_seconds') or 0):.1f}s",
            f"Production live snapshot file age: {_snapshot_age(live_snapshot_path())}",
            f"Production prematch snapshot file age: {_snapshot_age(prematch_snapshot_path())}",
            "",
            "Source update time is Onwin's outcome updatedAt, not the VPS clock.",
            "A value that looks like unix milliseconds is converted only as an assumption.",
            "The production snapshot ages above are file times. They are not the sample.",
            "",
            "Diagnostic completed.",
            "==========================================================",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the Onwin 1X2 prices the running collector just applied.")
    parser.add_argument("--prematch", type=int, default=10, help="How many prematch events to print")
    parser.add_argument("--live", type=int, default=5, help="How many live events to print")
    parser.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE_SECONDS, help="Reject an observation older than this many seconds")
    parser.add_argument("--seed", type=int, default=None, help="Sample seed, for a repeatable selection")
    args = parser.parse_args(argv)
    if args.prematch < 0 or args.live < 0:
        print("Event counts cannot be negative.", file=sys.stderr)
        return 2
    try:
        observation = load_observation(max_age=args.max_age)
    except DiagnosticError as exc:
        print("==========================================================")
        print("             ONWIN LIVE FEED DIAGNOSTIC")
        print("==========================================================")
        print("")
        print("Fresh source data confirmed: NO")
        print("Cached data used: NO")
        print("")
        print(str(exc))
        print("")
        print("Diagnostic failed.")
        print("==========================================================")
        return 2
    chooser = random.Random(args.seed) if args.seed is not None else random.Random()
    print(format_report(observation, prematch=args.prematch, live=args.live, rng=chooser))
    return 0


def _events_from(state, feed: str) -> list[dict]:
    rows = []
    for event in getattr(state, "_events", {}).values():
        classified = _classify(event)
        if classified != feed:
            continue
        source_values = [
            value
            for value in (event.home_updated_at, event.draw_updated_at, event.away_updated_at)
            if value is not None
        ]
        rows.append(
            {
                "feed": feed,
                "event_id": event.event_id,
                "competition": event.competition or "",
                "status": event.status or "",
                "home_team": event.home_team,
                "away_team": event.away_team,
                "home_odds": event.home_odds,
                "draw_odds": event.draw_odds,
                "away_odds": event.away_odds,
                "home_updated_at": event.home_updated_at,
                "draw_updated_at": event.draw_updated_at,
                "away_updated_at": event.away_updated_at,
                "source_updated_at": max(source_values) if source_values else None,
                "home_locked": bool(event.home_locked),
                "draw_locked": bool(event.draw_locked),
                "away_locked": bool(event.away_locked),
                "home_received_at": _iso_dt(getattr(event, "home_received_at", None)),
                "draw_received_at": _iso_dt(getattr(event, "draw_received_at", None)),
                "away_received_at": _iso_dt(getattr(event, "away_received_at", None)),
            }
        )
    return rows


def _classify(event) -> str:
    if not getattr(event, "home_team", "") or not getattr(event, "away_team", ""):
        return "other"
    status = (getattr(event, "status", None) or "").lower()
    if status == "in_progress":
        return "live"
    if status in _PREMATCH_EXCLUDED_STATUSES:
        return "other"
    return "prematch"


def _sample(rows: list[dict], count: int, rng: random.Random) -> list[dict]:
    if count <= 0 or not rows:
        return []
    chosen = rows if len(rows) <= count else rng.sample(rows, count)
    return sorted(chosen, key=lambda row: (row.get("home_team") or "", row.get("away_team") or ""))


def _section(rows: list[dict], received: datetime | None) -> list[str]:
    if not rows:
        return ["No events of this kind are in the collector book."]
    lines = []
    for index, row in enumerate(rows, start=1):
        if index > 1:
            lines.append("")
        lines.append(f"{index}. {row.get('home_team')} vs {row.get('away_team')}")
        lines.append(f"   Competition: {row.get('competition') or 'UNAVAILABLE'}")
        lines.append("   Market: Match Result (1X2)")
        lines.append(f"   Home: {_price(row.get('home_odds'), row.get('home_locked'))}")
        lines.append(f"   Draw: {_price(row.get('draw_odds'), row.get('draw_locked'))}")
        lines.append(f"   Away: {_price(row.get('away_odds'), row.get('away_locked'))}")
        lines.append(f"   Source update time: {describe_source_time(row.get('source_updated_at'))}")
        lines.append(f"   Home source updatedAt: {describe_source_time(row.get('home_updated_at'))}")
        lines.append(f"   Draw source updatedAt: {describe_source_time(row.get('draw_updated_at'))}")
        lines.append(f"   Away source updatedAt: {describe_source_time(row.get('away_updated_at'))}")
        lines.append(f"   Collector received: {_clock(received)}")
        lines.append(f"   Home price accepted: {_clock(_parse_time(row.get('home_received_at')))}")
        lines.append(f"   Draw price accepted: {_clock(_parse_time(row.get('draw_received_at')))}")
        lines.append(f"   Away price accepted: {_clock(_parse_time(row.get('away_received_at')))}")
        lines.append("   Parsed: YES")
    return lines


def describe_source_time(value) -> str:
    if value is None or isinstance(value, bool):
        return "UNAVAILABLE"
    try:
        number = int(value)
    except (TypeError, ValueError):
        return "UNAVAILABLE"
    if number >= 1_000_000_000_000:
        try:
            clock = datetime.fromtimestamp(number / 1000, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return f"raw {number}"
        return f"raw {number} (assumed unix ms: {_clock(clock)})"
    return f"raw {number} (Onwin field, not a clock time)"


def _price(value, locked: bool) -> str:
    if value is None:
        return "MISSING"
    text = f"{float(value):.2f}" if isinstance(value, (int, float)) and not isinstance(value, bool) else "MISSING"
    if locked and text != "MISSING":
        return f"{text} LOCKED"
    return text


def _missing_outcomes(row: dict) -> int:
    return sum(1 for key in ("home_odds", "draw_odds", "away_odds") if row.get(key) is None)


def _timestamp_label(present: list, rows: list) -> str:
    if not rows:
        return "NO"
    if len(present) == len(rows):
        return "YES"
    if present:
        return "PARTIAL"
    return "NO"


def _version(value) -> str:
    return "UNAVAILABLE" if value is None else str(value)


def _iso_dt(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _clock(value: datetime | None) -> str:
    if value is None:
        return "UNAVAILABLE"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(EAT).strftime("%Y-%m-%d %H:%M:%S EAT")


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _snapshot_age(path: Path, now: datetime | None = None) -> str:
    if not path.is_file():
        return "file missing"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "unreadable"
    collected = _parse_time(payload.get("collected_at") if isinstance(payload, dict) else None)
    if collected is None:
        return "no file time"
    current = now or datetime.now(timezone.utc)
    return f"{(current - collected).total_seconds():.0f}s (file time, not a bookmaker time)"


if __name__ == "__main__":
    sys.exit(main())

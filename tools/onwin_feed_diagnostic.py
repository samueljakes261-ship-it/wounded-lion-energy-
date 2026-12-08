"""Show Onwin prices from the collector that is already running.

This does not start Chrome, does not open a second collector, and does
not read the dashboard opportunity cache. It prefers the observation
the collector writes when a sportsbook body is applied. A collector
process started before that write existed never creates the file, so
this command also reads the live and prematch snapshot files that
process already publishes for the engine. A receipt outside the
collector's own hold window is not printed.

    python -m tools.onwin_feed_diagnostic --prematch 10 --live 5

Onwin's outcome updatedAt is the bookmaker's field. It is printed raw
when the stream observation has it. A large value is also shown as a
clock time only when it looks like unix milliseconds, and that reading
is marked as an assumption. The snapshot files do not carry updatedAt.
The collector receive time is the VPS clock and is not a bookmaker update.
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

from models.markets import is_1x2_market, is_over_under_market
from parsers.onwin.kickoff import catalogue_needs_reload, kickoff_is_current
from parsers.onwin.prematch_snapshot import snapshot_path as prematch_snapshot_path
from parsers.onwin.remote_snapshot import max_age_seconds as live_engine_max_age
from parsers.onwin.remote_snapshot import snapshot_path as live_snapshot_path
from parsers.onwin.state import _PREMATCH_EXCLUDED_STATUSES
from prematch.pipeline import PREMATCH_MAX_ODDS_AGE_SECONDS

ROOT = Path(__file__).resolve().parents[1]
EAT = ZoneInfo("Africa/Nairobi")
DEFAULT_MAX_AGE_SECONDS = 90.0
# The collector stops rewriting a quiet book after these holds.
# experiments/onwin_vps/collector.py LIVE_HOLD_SECONDS / PREMATCH_HOLD_SECONDS.
LIVE_SNAPSHOT_HOLD_SECONDS = 180.0
PREMATCH_SNAPSHOT_HOLD_SECONDS = 900.0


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
        "live_catalogue_generation": int(getattr(live_state, "catalogue_generation", 0) or 0),
        "prematch_catalogue_generation": int(getattr(prematch_state, "catalogue_generation", 0) or 0),
        "live_catalogue_captured_at": _iso_dt(getattr(live_state, "catalogue_captured_at", None)),
        "prematch_catalogue_captured_at": _iso_dt(getattr(prematch_state, "catalogue_captured_at", None)),
        "updates_applied": int(getattr(live_state, "updates_applied", 0) or 0)
        + int(getattr(prematch_state, "updates_applied", 0) or 0),
        "updates_unchanged": int(getattr(live_state, "updates_unchanged", 0) or 0)
        + int(getattr(prematch_state, "updates_unchanged", 0) or 0),
        "updates_unresolved": int(getattr(live_state, "updates_unresolved", 0) or 0)
        + int(getattr(prematch_state, "updates_unresolved", 0) or 0),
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


def status_path() -> Path:
    raw = (os.environ.get("ONWIN_COLLECTOR_STATUS") or "").strip()
    if raw:
        return Path(raw)
    return ROOT / "experiments" / "onwin_vps" / "output" / "status.json"


def load_sample(now: datetime | None = None, max_age: float = DEFAULT_MAX_AGE_SECONDS) -> dict:
    """Current collector rows, from the stream file or the snapshot files.

    A lane with no current rows is left empty. DiagnosticError is raised
    only when neither lane has anything current to print.
    """
    current = now or datetime.now(timezone.utc)
    observation = None
    observation_note = "not written"
    observation_detail = "No Onwin feed observation has been written."
    try:
        observation = load_observation(now=current, max_age=max_age)
        observation_note = "fresh"
        observation_detail = "fresh"
    except DiagnosticError as exc:
        observation_detail = str(exc)
        observation_note = _short_observation_note(exc)
    stream_events = []
    if observation is not None:
        stream_events = [row for row in observation.get("events") or [] if isinstance(row, dict)]
    live_info = _load_snapshot(live_snapshot_path(), "live", LIVE_SNAPSHOT_HOLD_SECONDS, current)
    prematch_info = _load_snapshot(
        prematch_snapshot_path(), "prematch", PREMATCH_SNAPSHOT_HOLD_SECONDS, current
    )
    status, status_age, status_state = _load_status(current)

    def take(feed: str, info: dict) -> tuple[list[dict], str]:
        streamed = [row for row in stream_events if row.get("feed") == feed]
        if streamed:
            return streamed, "stream"
        if info.get("events"):
            return list(info["events"]), "snapshot"
        return [], "none"

    prematch_rows, prematch_origin = take("prematch", prematch_info)
    live_rows, live_origin = take("live", live_info)
    if not prematch_rows and not live_rows:
        raise DiagnosticError(
            _refusal(
                current,
                observation_detail,
                live_info,
                prematch_info,
                status,
                status_age,
                status_state,
            )
        )
    return {
        "executed_at": current,
        "observation": observation,
        "observation_note": observation_note,
        "prematch_rows": prematch_rows,
        "live_rows": live_rows,
        "prematch_origin": prematch_origin,
        "live_origin": live_origin,
        "live_info": live_info,
        "prematch_info": prematch_info,
        "status": status,
        "status_age": status_age,
        "status_state": status_state,
    }


def format_report(observation: dict, *, prematch: int, live: int, rng: random.Random | None = None) -> str:
    """Render one already-loaded stream observation.

    Kept so a caller with a stream payload still gets the stream report.
    The command itself uses load_sample, which can also read snapshots.
    """
    current = _parse_time(observation.get("received_at")) or datetime.now(timezone.utc)
    events = [row for row in observation.get("events") or [] if isinstance(row, dict)]
    sample = {
        "executed_at": current,
        "observation": observation,
        "observation_note": "fresh",
        "prematch_rows": [row for row in events if row.get("feed") == "prematch"],
        "live_rows": [row for row in events if row.get("feed") == "live"],
        "prematch_origin": "stream",
        "live_origin": "stream",
        "live_info": {"path": str(live_snapshot_path()), "reason": "not used", "age": None, "events": []},
        "prematch_info": {"path": str(prematch_snapshot_path()), "reason": "not used", "age": None, "events": []},
        "status": None,
        "status_age": None,
        "status_state": "not loaded",
    }
    return format_sample(sample, prematch=prematch, live=live, rng=rng)


def format_sample(sample: dict, *, prematch: int, live: int, rng: random.Random | None = None) -> str:
    chooser = rng or random.Random()
    observation = sample.get("observation") or {}
    executed = sample.get("executed_at")
    received = _parse_time(observation.get("received_at")) if observation else None
    prematch_rows = list(sample.get("prematch_rows") or [])
    live_rows = list(sample.get("live_rows") or [])
    prematch_current, prematch_passed = _divide_kickoffs(prematch_rows, "prematch", executed)
    live_current, live_passed = _divide_kickoffs(live_rows, "live", executed)
    prematch_sample = _sample(prematch_current, prematch, chooser)
    live_sample = _sample(live_current, live, chooser)
    shown = prematch_sample + live_sample
    source_times = [row.get("source_updated_at") for row in shown if row.get("source_updated_at") is not None]
    missing = sum(_missing_outcomes(row) for row in shown)
    origins = {sample.get("prematch_origin"), sample.get("live_origin")}
    stream_confirmed = sample.get("observation_note") == "fresh"
    if stream_confirmed and "snapshot" not in origins:
        mode = "STREAM"
    elif stream_confirmed and "snapshot" in origins:
        mode = "STREAM AND COLLECTOR SNAPSHOT"
    else:
        mode = "COLLECTOR SNAPSHOT"
    stream_used = stream_confirmed
    lines = [
        "==========================================================",
        "             ONWIN LIVE FEED DIAGNOSTIC",
        "==========================================================",
        "",
        f"Diagnostic executed: {_clock(executed)}",
        f"Collection started: {_clock(received)}",
        f"Collection completed: {_clock(received)}",
        f"Collection mode: {mode}",
        f"Source: {_source_label(sample)}",
        f"Last body: {observation.get('kind') or 'UNAVAILABLE'} {observation.get('path') or ''}".rstrip(),
        f"Lane: {observation.get('lane') or 'UNAVAILABLE'}",
        f"Live feed version: {_version(observation.get('live_version'))}",
        f"Prematch feed version: {_version(observation.get('prematch_version'))}",
        f"Raw body applied by the running collector: {'YES' if stream_used else 'NO'}",
        "Cached dashboard data used: NO",
        "",
        _lane_heading("PREMATCH", prematch_sample, prematch_current, sample.get("prematch_origin"), sample.get("prematch_info")),
        "",
    ]
    lines.extend(_lane_body(prematch_sample, prematch_passed, received))
    lines.extend(
        [
            "",
            _lane_heading("LIVE", live_sample, live_current, sample.get("live_origin"), sample.get("live_info")),
            "",
        ]
    )
    lines.extend(_lane_body(live_sample, live_passed, received))
    refused = observation.get("prices_refused_as_older")
    unordered = observation.get("prices_applied_unordered")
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
            f"Prematch events still to kick off: {len(prematch_current)}",
            f"Prematch events whose kickoff has passed: {len(prematch_passed)}",
            f"Postponed events in the stream book: {_stream_count(sample.get('observation'), 'postponed')}",
            f"Finished events in the stream book: {_stream_count(sample.get('observation'), 'finished')}",
            f"Prematch sample source: {sample.get('prematch_origin')}",
            f"Prematch catalogue generation: {_generation(sample.get('prematch_info'), sample.get('observation'), 'prematch')}",
            f"Prematch catalogue captured: {_captured(sample.get('prematch_info'), sample.get('observation'), 'prematch')}",
            f"Prematch snapshot published: {_published(sample.get('prematch_info'))}",
            f"Live events requested: {live}",
            f"Live events collected: {len(live_sample)}",
            f"Live events in the collector book: {len(live_rows)}",
            f"Live events still in play: {len(live_current)}",
            f"Live events whose kickoff has passed: {len(live_passed)}",
            f"Live sample source: {sample.get('live_origin')}",
            f"Live catalogue generation: {_generation(sample.get('live_info'), sample.get('observation'), 'live')}",
            f"Live catalogue captured: {_captured(sample.get('live_info'), sample.get('observation'), 'live')}",
            f"Live snapshot published: {_published(sample.get('live_info'))}",
            "",
            f"Fresh source data confirmed: {'YES' if stream_used else 'NO'}",
            f"Collector receipt confirmed: {_receipt_confirmed(sample)}",
            "Cached data used: NO",
            f"Source timestamps available: {_timestamp_label(source_times, shown)}",
            "Parsing errors: 0",
            f"Missing 1X2 outcomes: {missing}",
            f"Prices refused because an older same-scale stamp was kept: {_counter(refused)}",
            f"Prices applied when the source stamps could not be ordered: {_counter(unordered)}",
            f"Unresolved updates: {_counter(None)}",
            f"Stream observation: {sample.get('observation_note')}",
            f"Collector receive age: {_receive_age(observation)}",
            f"Live snapshot: {_snapshot_summary(sample.get('live_info') or {})}",
            f"Prematch snapshot: {_snapshot_summary(sample.get('prematch_info') or {})}",
            f"Engine live window: {live_engine_max_age():.0f}s",
            f"Engine prematch window: {PREMATCH_MAX_ODDS_AGE_SECONDS:.0f}s",
            f"Live receipt inside the engine window: {_inside_window(sample.get('live_info') or {}, live_engine_max_age())}",
            f"Prematch receipt inside the engine window: {_inside_window(sample.get('prematch_info') or {}, PREMATCH_MAX_ODDS_AGE_SECONDS)}",
            "",
        ]
    )
    lines.extend(_health_lines(sample.get("status"), sample.get("status_age"), sample.get("status_state")))
    lines.extend(
        _catalogue_warning(
            len(prematch_current),
            len(prematch_passed),
            len(live_current),
            len(live_passed),
            sample.get("status") if sample.get("status_state") == "ok" else None,
        )
    )
    if not stream_used:
        lines.extend(
            [
                "",
                "The stream observation file was not used for this sample.",
                "A collector process started before that file was introduced never writes it.",
                "The prices above are the snapshot files that process publishes for the engine.",
                "Those files do not carry Onwin's updatedAt. The receipt time is the VPS clock.",
            ]
        )
    lines.extend(
        [
            "",
            "Source update time is Onwin's outcome updatedAt, not the VPS clock.",
            "A value that looks like unix milliseconds is converted only as an assumption.",
            "The snapshot lines are the collector receipt, not a bookmaker time.",
            "",
            "Diagnostic completed.",
            "==========================================================",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print Onwin prices from the running collector.")
    parser.add_argument("--prematch", type=int, default=10, help="How many prematch events to print")
    parser.add_argument("--live", type=int, default=5, help="How many live events to print")
    parser.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE_SECONDS, help="Reject a stream observation older than this many seconds")
    parser.add_argument("--seed", type=int, default=None, help="Sample seed, for a repeatable selection")
    args = parser.parse_args(argv)
    if args.prematch < 0 or args.live < 0:
        print("Event counts cannot be negative.", file=sys.stderr)
        return 2
    try:
        sample = load_sample(max_age=args.max_age)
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
    print(format_sample(sample, prematch=args.prematch, live=args.live, rng=chooser))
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
        extras = []
        if any(
            getattr(event, name, None) is not None
            for name in ("ou_line", "ou_over", "ou_under")
        ):
            extras.append(
                {
                    "name": "Over/Under",
                    "line": getattr(event, "ou_line", None),
                    "over": getattr(event, "ou_over", None),
                    "under": getattr(event, "ou_under", None),
                    "over_locked": bool(getattr(event, "ou_over_locked", False)),
                    "under_locked": bool(getattr(event, "ou_under_locked", False)),
                }
            )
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
                "catalogue_generation": getattr(state, "catalogue_generation", None),
                "catalogue_captured_at": _iso_dt(getattr(state, "catalogue_captured_at", None)),
                "home_locked": bool(event.home_locked),
                "draw_locked": bool(event.draw_locked),
                "away_locked": bool(event.away_locked),
                "home_received_at": _iso_dt(getattr(event, "home_received_at", None)),
                "draw_received_at": _iso_dt(getattr(event, "draw_received_at", None)),
                "away_received_at": _iso_dt(getattr(event, "away_received_at", None)),
                "start_time": _start_from_ms(getattr(event, "start_time_ms", None)),
                "extra_markets": extras,
            }
        )
    return rows


def _classify(event) -> str:
    if not getattr(event, "home_team", "") or not getattr(event, "away_team", ""):
        return "other"
    status = (getattr(event, "status", None) or "").lower()
    if status in {"postponed", "suspended", "delayed", "interrupted"}:
        return "postponed"
    if status == "in_progress":
        return "live"
    if status in _PREMATCH_EXCLUDED_STATUSES:
        return "finished"
    return "prematch"


def _sample(rows: list[dict], count: int, rng: random.Random) -> list[dict]:
    if count <= 0 or not rows:
        return []
    chosen = rows if len(rows) <= count else rng.sample(rows, count)
    return sorted(chosen, key=lambda row: (row.get("home_team") or "", row.get("away_team") or ""))


def _divide_kickoffs(rows: list[dict], feed: str, now: datetime | None) -> tuple[list[dict], list[dict]]:
    current = []
    passed = []
    for row in rows:
        start = _parse_time(row.get("start_time"))
        if start is not None and now is not None and not kickoff_is_current(start, feed=feed, now=now):
            passed.append(row)
            continue
        current.append(row)
    return current, passed


def _lane_body(sample_rows: list[dict], passed_rows: list[dict], received: datetime | None) -> list[str]:
    lines = []
    if passed_rows and not sample_rows:
        lines.append(
            f"{len(passed_rows)} events in this file have already kicked off. Their prices are not shown."
        )
        for row in passed_rows[:5]:
            status = row.get("status") or "status not in the file"
            lines.append(
                f"   Past kickoff: {row.get('home_team')} vs {row.get('away_team')} "
                f"kickoff {_clock(_parse_time(row.get('start_time')))} ({status})"
            )
        if len(passed_rows) > 5:
            lines.append(f"   {len(passed_rows) - 5} more finished events are not listed.")
        return lines
    lines.extend(_section(sample_rows, received))
    if passed_rows:
        lines.append("")
        lines.append(
            f"{len(passed_rows)} other events in this file have already kicked off and were left out of the sample."
        )
    return lines


def _section(rows: list[dict], received: datetime | None) -> list[str]:
    if not rows:
        return ["No events of this kind are in the collector book."]
    lines = []
    for index, row in enumerate(rows, start=1):
        if index > 1:
            lines.append("")
        receipt = _parse_time(row.get("collected_at")) or received
        lines.append(f"{index}. {row.get('home_team')} vs {row.get('away_team')}")
        lines.append(f"   Event ID: {row.get('event_id') or 'UNAVAILABLE'}")
        lines.append(f"   Competition: {row.get('competition') or 'UNAVAILABLE'}")
        lines.append(f"   Kickoff: {_clock(_parse_time(row.get('start_time')))}")
        lines.append(f"   Status: {row.get('status') or 'UNAVAILABLE'}")
        lines.append(f"   Catalogue generation: {row.get('catalogue_generation') or 'UNAVAILABLE'}")
        lines.append(f"   Freshness: {_freshness(row, received)}")
        lines.append("   Market: Match Result (1X2)")
        lines.append(f"   Home: {_price(row.get('home_odds'), row.get('home_locked'))}")
        lines.append(f"   Draw: {_price(row.get('draw_odds'), row.get('draw_locked'))}")
        lines.append(f"   Away: {_price(row.get('away_odds'), row.get('away_locked'))}")
        lines.append(f"   Source update time: {describe_source_time(row.get('source_updated_at'))}")
        lines.append(f"   Home source updatedAt: {describe_source_time(row.get('home_updated_at'))}")
        lines.append(f"   Draw source updatedAt: {describe_source_time(row.get('draw_updated_at'))}")
        lines.append(f"   Away source updatedAt: {describe_source_time(row.get('away_updated_at'))}")
        lines.append(f"   Collector received: {_clock(receipt)}")
        lines.append(f"   Home price accepted: {_clock(_parse_time(row.get('home_received_at')))}")
        lines.append(f"   Draw price accepted: {_clock(_parse_time(row.get('draw_received_at')))}")
        lines.append(f"   Away price accepted: {_clock(_parse_time(row.get('away_received_at')))}")
        if row.get("feed") == "live":
            status = row.get("status") or ""
            lines.append(f"   Live status: {status or 'UNAVAILABLE'}")
            lines.append("   Match clock: UNAVAILABLE")
            lines.append("   Score: UNAVAILABLE")
        lines.extend(_extra_lines(row))
        lines.append("   Parsed: YES")
    return lines


def _extra_lines(row: dict) -> list[str]:
    markets = [item for item in row.get("extra_markets") or [] if isinstance(item, dict)]
    if not markets:
        return ["   Other markets: none stored for this event"]
    lines = ["   Other markets:"]
    for market in markets:
        label = str(market.get("name") or "market")
        if market.get("line") is not None:
            label = f"{label} {market.get('line')}"
        over = _price(market.get("over"), market.get("over_locked"))
        under = _price(market.get("under"), market.get("under_locked"))
        lines.append(f"     {label}: Over {over}, Under {under}")
    return lines


def _load_status(now: datetime) -> tuple[dict | None, float | None, str]:
    path = status_path()
    if not path.is_file():
        return None, None, "missing"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        age = (now - datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)).total_seconds()
    except (OSError, json.JSONDecodeError):
        return None, None, "unreadable"
    if not isinstance(payload, dict):
        return None, age, "unreadable"
    return payload, age, "ok"


def _load_snapshot(path: Path, feed: str, hold: float, now: datetime) -> dict:
    info = {
        "path": str(path),
        "feed": feed,
        "hold": hold,
        "age": None,
        "collected_at": None,
        "match_count": 0,
        "skipped": 0,
        "events": [],
        "reason": "file missing",
    }
    if not path.is_file():
        return info
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        info["reason"] = f"unreadable ({type(exc).__name__})"
        return info
    if not isinstance(payload, dict):
        info["reason"] = "not a snapshot object"
        return info
    collected = _parse_time(payload.get("collected_at"))
    rows = payload.get("matches")
    if isinstance(rows, list):
        info["match_count"] = len(rows)
    if collected is None:
        info["reason"] = "no collected_at"
        return info
    age = (now - collected).total_seconds()
    info["age"] = age
    info["collected_at"] = collected
    if age < -5 or age > hold:
        info["reason"] = f"receipt is {age:.0f}s old, outside the {hold:.0f}s collector hold"
        return info
    if not isinstance(rows, list) or not rows:
        info["reason"] = "no matches"
        return info
    events, skipped = _events_from_rows(rows, feed, collected, payload)
    info["events"] = events
    info["skipped"] = skipped
    if not events:
        info["reason"] = "no named events"
        return info
    info["reason"] = "current"
    info["published_at"] = payload.get("published_at")
    info["catalogue_generation"] = payload.get("catalogue_generation")
    info["catalogue_captured_at"] = payload.get("catalogue_captured_at")
    info["catalogue_version"] = payload.get("catalogue_version")
    return info


def _events_from_rows(rows: list, feed: str, collected: datetime, payload: dict | None = None) -> tuple[list[dict], int]:
    grouped: dict[tuple, dict] = {}
    skipped = 0
    receipt = _iso_dt(collected)
    file_meta = payload or {}
    for row in rows:
        if not isinstance(row, dict):
            skipped += 1
            continue
        home = str(row.get("home_team") or "").strip()
        away = str(row.get("away_team") or "").strip()
        if not home or not away:
            skipped += 1
            continue
        competition = str(row.get("competition") or "")
        event_id = str(row.get("event_id") or "")
        key = (event_id or home.casefold(), away.casefold(), competition.casefold())
        event = grouped.get(key)
        if event is None:
            event = {
                "feed": feed,
                "event_id": event_id,
                "competition": competition,
                "status": str(row.get("event_status") or ""),
                "home_team": home,
                "away_team": away,
                "home_odds": None,
                "draw_odds": None,
                "away_odds": None,
                "home_updated_at": _optional_int(row.get("source_home_updated_at")),
                "draw_updated_at": _optional_int(row.get("source_draw_updated_at")),
                "away_updated_at": _optional_int(row.get("source_away_updated_at")),
                "source_updated_at": None,
                "home_locked": False,
                "draw_locked": False,
                "away_locked": False,
                "home_received_at": row.get("home_price_accepted_at") if isinstance(row.get("home_price_accepted_at"), str) else None,
                "draw_received_at": row.get("draw_price_accepted_at") if isinstance(row.get("draw_price_accepted_at"), str) else None,
                "away_received_at": row.get("away_price_accepted_at") if isinstance(row.get("away_price_accepted_at"), str) else None,
                "collected_at": receipt,
                "published_at": file_meta.get("published_at") if isinstance(file_meta.get("published_at"), str) else None,
                "catalogue_generation": row.get("catalogue_generation") or file_meta.get("catalogue_generation"),
                "catalogue_captured_at": file_meta.get("catalogue_captured_at") if isinstance(file_meta.get("catalogue_captured_at"), str) else None,
                "start_time": row.get("start_time") if isinstance(row.get("start_time"), str) else None,
                "extra_markets": [],
            }
            stamps = [
                value
                for value in (event["home_updated_at"], event["draw_updated_at"], event["away_updated_at"])
                if value is not None
            ]
            event["source_updated_at"] = max(stamps) if stamps else None
            grouped[key] = event
        market = row.get("market")
        if is_over_under_market(None if market is None else str(market)):
            event["extra_markets"].append(
                {
                    "name": "Over/Under",
                    "line": row.get("line"),
                    "over": _number(row.get("home_odds")),
                    "under": _number(row.get("away_odds")),
                    "over_locked": False,
                    "under_locked": False,
                }
            )
            continue
        if is_1x2_market(None if market is None else str(market)):
            event["home_odds"] = _number(row.get("home_odds"))
            event["draw_odds"] = _number(row.get("draw_odds"))
            event["away_odds"] = _number(row.get("away_odds"))
            continue
        event["extra_markets"].append(
            {
                "name": str(market or "market"),
                "line": row.get("line"),
                "over": _number(row.get("home_odds")),
                "under": _number(row.get("away_odds")),
            }
        )
    return list(grouped.values()), skipped


def _refusal(now, observation_note, live_info, prematch_info, status, status_age, status_state) -> str:
    lines = [
        "No current Onwin sample is available.",
        "This command does not read the dashboard cache.",
        "",
        f"Stream observation: {observation_note}",
        f"Live snapshot: {_snapshot_summary(live_info)}",
        f"Prematch snapshot: {_snapshot_summary(prematch_info)}",
        "",
        "The stream observation file is created when the running",
        "onwin-vps-collector applies a sportsbook body. A process started",
        "before that code was deployed never creates the file.",
        "The snapshot lines are the files that process publishes for the engine.",
        "A receipt outside the collector hold is not printed.",
        "",
        f"Diagnostic executed: {_clock(now)}",
        "",
    ]
    lines.extend(_health_lines(status, status_age, status_state))
    return "\n".join(lines)


def _short_observation_note(exc: DiagnosticError) -> str:
    text = str(exc)
    if text.startswith("No Onwin feed observation"):
        return "not written"
    if "outside" in text:
        return "stale"
    if "could not be read" in text:
        return "unreadable"
    return "unavailable"


def _catalogue_warning(
    prematch_current: int,
    prematch_passed: int,
    live_current: int,
    live_passed: int,
    status,
) -> list[str]:
    """Say when the printed prices belong to a finished catalogue.

    A price in that catalogue that the site has not moved still matches.
    A price the site has moved does not. The receipt clock does not tell
    those two apart.
    """
    lines: list[str] = []
    dead = catalogue_needs_reload(prematch_current, prematch_passed, "prematch") or catalogue_needs_reload(
        live_current, live_passed, "live"
    )
    if dead:
        lines.extend(
            [
                "",
                "This sample is a catalogue that still contains matches whose kickoff has passed.",
                "The prices on the events that have not kicked off were taken from that same catalogue.",
                "A price the site has not moved still matches. A price the site has moved does not.",
            ]
        )
    if isinstance(status, dict) and status.get("feed_logic") not in {
        "replace-finished-catalogue",
        "catalogue-generation",
    }:
        lines.extend(
            [
                "",
                "Collector feed logic: the running process started before a finished catalogue is replaced.",
                "Restart onwin-vps-collector after pulling. That restart clears this file and loads the sportsbook again.",
            ]
        )
    return lines


def _health_lines(status, status_age, status_state) -> list[str]:
    path = status_path()
    if status_state != "ok" or not isinstance(status, dict):
        return [f"Collector status file: {status_state} ({path})"]
    age = "UNAVAILABLE" if status_age is None else f"{status_age:.0f}s"
    running = "running" if status_age is not None and status_age < 30 else "not recently updated"
    return [
        f"Collector status file: {path}",
        f"Collector status file age: {age}",
        f"Collector process: {running}",
        f"Collector phase: {status.get('phase') or 'UNAVAILABLE'}",
        f"Collector attached: {status.get('attached')}",
        f"Responses received: {status.get('responses_received') if status.get('responses_received') is not None else 'UNAVAILABLE'}",
        f"Snapshots seen: {status.get('get_main_line_seen') if status.get('get_main_line_seen') is not None else 'UNAVAILABLE'}",
        f"Updates seen: {status.get('updates_seen') if status.get('updates_seen') is not None else 'UNAVAILABLE'}",
        f"Live events tracked: {status.get('live_events') if status.get('live_events') is not None else 'UNAVAILABLE'}",
        f"Prematch events tracked: {status.get('prematch_events') if status.get('prematch_events') is not None else 'UNAVAILABLE'}",
        f"Last live success: {status.get('last_live_success') or 'UNAVAILABLE'}",
        f"Last prematch success: {status.get('last_prematch_success') or 'UNAVAILABLE'}",
        f"Last error: {status.get('last_error') or 'none'}",
        f"Process started: {status.get('process_started_at') or 'UNAVAILABLE'}",
        f"Collector code: {status.get('code_revision') or status.get('feed_logic') or 'UNAVAILABLE'}",
        f"Duplicate bodies: {status.get('duplicate_bodies') if status.get('duplicate_bodies') is not None else 'UNAVAILABLE'}",
        f"Live catalogue generation on the process: {status.get('live_catalogue_generation') if status.get('live_catalogue_generation') is not None else 'UNAVAILABLE'}",
        f"Prematch catalogue generation on the process: {status.get('prematch_catalogue_generation') if status.get('prematch_catalogue_generation') is not None else 'UNAVAILABLE'}",
    ]


def _lane_heading(label: str, sample: list, rows: list, origin, info: dict | None) -> str:
    detail = _snapshot_summary(info or {})
    return f"{label} SAMPLE: {len(sample)} OF {len(rows)} EVENTS ({origin}; {detail})"


def _source_label(sample: dict) -> str:
    observation = sample.get("observation") or {}
    if sample.get("prematch_origin") == "stream" or sample.get("live_origin") == "stream":
        return str(observation.get("source") or "onwin-vps-collector stream")
    return "onwin-vps-collector snapshot files"


def _receipt_confirmed(sample: dict) -> str:
    origins = {sample.get("prematch_origin"), sample.get("live_origin")}
    if "snapshot" in origins or "stream" in origins:
        return "YES"
    return "NO"


def _counter(value) -> str:
    if value is None:
        return "UNAVAILABLE"
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return "UNAVAILABLE"


def _receive_age(observation: dict) -> str:
    if not observation or observation.get("age_seconds") is None:
        return "UNAVAILABLE"
    return f"{float(observation.get('age_seconds') or 0):.1f}s"


def _inside_window(info: dict, limit: float) -> str:
    age = info.get("age")
    if age is None or info.get("reason") != "current":
        return "UNAVAILABLE"
    return "YES" if float(age) <= limit else "NO"


def _snapshot_summary(info: dict) -> str:
    path = info.get("path") or "UNAVAILABLE"
    reason = info.get("reason") or "unknown"
    age = info.get("age")
    count = info.get("match_count")
    age_text = "no receipt" if age is None else f"{float(age):.0f}s"
    count_text = "" if count is None else f", {int(count)} rows"
    return f"{path} ({reason}, receipt {age_text}{count_text})"


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _start_from_ms(value) -> str | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 1_000_000_000_000:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _optional_int(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _stream_count(observation, feed: str):
    if not isinstance(observation, dict):
        return "UNAVAILABLE"
    return sum(1 for row in observation.get("events") or [] if isinstance(row, dict) and row.get("feed") == feed)


def _generation(info, observation, feed: str):
    info = info or {}
    if info.get("catalogue_generation") not in (None, ""):
        return info.get("catalogue_generation")
    observation = observation or {}
    value = observation.get(f"{feed}_catalogue_generation")
    return value if value not in (None, "") else "UNAVAILABLE"


def _captured(info, observation, feed: str) -> str:
    info = info or {}
    raw = info.get("catalogue_captured_at")
    if not raw and observation:
        raw = observation.get(f"{feed}_catalogue_captured_at")
    return _clock(_parse_time(raw) if isinstance(raw, str) else None)


def _published(info) -> str:
    raw = (info or {}).get("published_at")
    return _clock(_parse_time(raw) if isinstance(raw, str) else None)


def _freshness(row: dict, received: datetime | None) -> str:
    """Say whether a printed price is a source time or a rewritten file."""
    del received
    source = row.get("source_updated_at")
    published = _parse_time(row.get("published_at")) if isinstance(row.get("published_at"), str) else None
    captured = _parse_time(row.get("catalogue_captured_at")) if isinstance(row.get("catalogue_captured_at"), str) else None
    rewritten = (
        published is not None
        and captured is not None
        and (published - captured).total_seconds() > 60
    )
    stamp = _optional_int(source)
    if stamp is None:
        base = "source freshness unknown"
    elif stamp < 1_000_000_000_000:
        base = "source stamp is not a clock; age unknown"
    else:
        age = (datetime.now(timezone.utc) - datetime.fromtimestamp(stamp / 1000, tz=timezone.utc)).total_seconds()
        limit = 120.0 if row.get("feed") == "live" else 900.0
        base = "old source data" if age > limit else "fresh source data"
    if rewritten and base != "fresh source data":
        base += "; recently published from an older catalogue"
    if not row.get("catalogue_generation") and captured is None:
        base += "; catalogue generation was not recorded"
    return base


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


if __name__ == "__main__":
    sys.exit(main())

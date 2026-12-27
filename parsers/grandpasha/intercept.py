"""Recognize the existing GrandPasha odds responses and fold them in.

Only geteventslist responses are decrypted. Tournament and sports
catalogue calls stay out of the decryptor.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

from parsers.grandpasha.odds_book import OddsBook
from parsers.grandpasha.parser import ParseError, is_finished, parse_events
from parsers.grandpasha.schedule import log

_ODDS_PATHS = ("geteventslistwithstaketypes", "geteventslist")


def is_odds_request(url: str) -> bool:
    path = urlsplit(url or "").path.lower()
    if not path or "gettournaments" in path:
        return False
    return any(marker in path for marker in _ODDS_PATHS)


def extract_payload(body: str) -> tuple[str | None, float | None]:
    text = (body or "").strip()
    if not text.startswith("{"):
        return None, None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None, None
    payload = parsed.get("payload") if isinstance(parsed, dict) else None
    if not isinstance(payload, str) or not payload.strip():
        return None, None
    stamp = parsed.get("timestamp")
    try:
        source_ts = float(stamp) if stamp is not None else None
    except (TypeError, ValueError):
        source_ts = None
    return payload.strip(), source_ts


def explicit_drops(events: list) -> tuple[set[str], set[tuple]]:
    """Event ids and market keys the source explicitly closed or suspended."""
    event_ids: set[str] = set()
    keys: set[tuple] = set()
    for event in events:
        if not isinstance(event, dict) or event.get("Id") is None:
            continue
        event_id = str(event["Id"])
        if is_finished(str(event.get("ES") or event.get("S") or "")):
            event_ids.add(event_id)
            continue
        for market in event.get("StakeTypes") or []:
            if not isinstance(market, dict) or _market_id(market) != 1:
                continue
            stakes = [row for row in (market.get("Stakes") or []) if isinstance(row, dict)]
            if not stakes:
                continue
            if any(row.get("IsA") is False and row.get("SC") in (1, 2, 3) for row in stakes):
                keys.add((event_id, "1X2", None))
    return event_ids, keys


def consume_body(book: OddsBook, body: str, decryptor, feed: str) -> str:
    """Decrypt one intercepted body into this feed's book. Returns a stage name."""
    book.note("intercepted")
    book.note("response")
    payload, source_ts = extract_payload(body)
    if payload is None:
        book.note("unrelated")
        return "ignored"
    try:
        decoded = decryptor.decrypt(payload)
        events = json.loads(decoded)
    except Exception as exc:
        book.note("failed", f"decrypt {type(exc).__name__}")
        log(feed.upper(), f"decrypt failed ({type(exc).__name__})")
        return "decrypt_failed"
    if isinstance(events, dict):
        events = events.get("events") or events.get("data")
    if not isinstance(events, list):
        book.note("failed", "decrypt result was not an event list")
        log(feed.upper(), "parse failed (not an event list)")
        return "parse_failed"
    book.note("decrypted")
    try:
        parsed = parse_events(events, feed)
    except ParseError as exc:
        book.note("failed", f"parse {exc}")
        log(feed.upper(), f"parse failed ({exc})")
        return "parse_failed"
    remove_events, remove_keys = explicit_drops(events)
    match_odds = sum(1 for match in parsed["matches"] if match.market == "1X2")
    result = book.apply(
        parsed["matches"],
        source_ts=source_ts,
        remove_event_ids=remove_events,
        remove_keys=remove_keys,
        events_seen=parsed["events"],
        match_odds=match_odds,
        selections=parsed["raw_selections"],
    )
    log(
        feed.upper(),
        f"odds events={parsed['events']} match_odds={match_odds} "
        f"applied={result['applied']} stale={result['ignored']} "
        f"removed={result['removed']}",
    )
    return "applied"


def _market_id(market: dict) -> int | None:
    try:
        return int(market.get("Id"))
    except (TypeError, ValueError):
        return None

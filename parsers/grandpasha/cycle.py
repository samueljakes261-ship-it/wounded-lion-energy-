"""One live poll and one prematch poll.

A failed sport or championship is recorded and skipped. It does not
discard results that already decrypted. Prematch championship requests
are sent only for ids the broader sport response did not already
return as prematch events, and only when the browser observed the
championship parameter.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from parsers.grandpasha.catalogue import CatalogueError, live_sport_ids, parse_sports
from parsers.grandpasha.decryptor import DecryptError
from parsers.grandpasha.parser import ParseError, parse_events
from parsers.grandpasha.schedule import log
from parsers.grandpasha.urls import (
    describe_url,
    live_events_url,
    live_sports_url,
    prematch_events_url,
    prematch_sports_url,
    with_championship,
)


class DecodeError(Exception):
    pass


@dataclass
class FetchResult:
    url: str
    status: int = 0
    body: str = ""
    error: str | None = None

    @property
    def bytes(self) -> int:
        return len(self.body.encode("utf-8", errors="replace")) if self.body else 0


@dataclass
class SportPoll:
    sport_id: int
    ok: bool
    key: tuple = ()
    matches: list = field(default_factory=list)
    events: int = 0
    markets: int = 0
    selections: int = 0
    championships: set = field(default_factory=set)
    error: str | None = None


@dataclass
class LiveCycle:
    sports_ok: bool
    sport_ids: list[int]
    polls: list[SportPoll]
    sport_count: int = 0
    championship_count: int = 0


@dataclass
class PrematchCycle:
    polls: list[SportPoll]
    championships_requested: int = 0
    championships_deferred: int = 0
    covered: set = field(default_factory=set)
    cursor: int = 0
    discovery: str = ""


def decode_body(body: str, decryptor) -> object:
    text = (body or "").lstrip()
    if not text or text[0] == "<":
        raise DecodeError("response was not JSON")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DecodeError("response was not JSON") from exc
    if isinstance(data, dict) and isinstance(data.get("payload"), str):
        try:
            plain = decryptor.decrypt(data["payload"])
        except DecryptError as exc:
            raise DecodeError(f"decrypt failed: {exc}") from exc
        try:
            return json.loads(plain)
        except json.JSONDecodeError as exc:
            raise DecodeError("decrypted body was not JSON") from exc
    return data


def run_live_cycle(transport, decryptor, sport_ids: list[int] | None = None) -> LiveCycle:
    known = list(sport_ids or [1])
    log("LIVE", f"poll start endpoint={describe_url(live_sports_url())}")
    sports_result = _one(transport, live_sports_url())
    _log_http("LIVE", sports_result)
    sports_ok = False
    sport_count = 0
    championship_count = 0
    try:
        sports = parse_sports(decode_body(sports_result.body, decryptor))
        sports_ok = True
        sport_count = len(sports)
        championship_count = sum(len(sport["championships"]) for sport in sports)
        known = live_sport_ids(sports)
        log(
            "LIVE",
            f"sports={sport_count} championships_in_sports_list={championship_count} "
            f"in_play_sports={','.join(str(item) for item in known)} decrypt=ok parse=ok",
        )
    except (DecodeError, CatalogueError, TypeError, ValueError) as exc:
        log("LIVE", f"sports decrypt/parse failed ({exc}); using sport ids {known}")

    urls = [live_events_url(sport_id) for sport_id in known]
    log("LIVE", f"poll start events sports={','.join(str(item) for item in known)} requests={len(urls)}")
    fetched = {item.url: item for item in transport.get_many(urls)}
    polls = []
    for sport_id, url in zip(known, urls):
        result = fetched.get(url) or FetchResult(url=url, error="missing response")
        _log_http("LIVE", result, suffix=f"sport={sport_id}")
        polls.append(_poll_events("LIVE", sport_id, result, decryptor, "live"))
    return LiveCycle(
        sports_ok=sports_ok,
        sport_ids=known,
        polls=polls,
        sport_count=sport_count,
        championship_count=championship_count,
    )


def run_prematch_cycle(
    transport,
    decryptor,
    navigation: list[dict],
    championship_template: tuple[str, str] | None,
    cursor: int,
    deadline_s: float = 70,
    batch_size: int = 6,
) -> PrematchCycle:
    """Collect prematch events.

    `championship_template` is (url, query parameter) observed from the
    browser. It is unused when the sport-level response already contains
    that championship as a prematch event.
    """
    del deadline_s  # the caller stops between batches using its own clock
    log("PREMATCH", f"poll start endpoint={describe_url(prematch_sports_url())}")
    sports_result = _one(transport, prematch_sports_url())
    _log_http("PREMATCH", sports_result)
    sport_ids = [1]
    try:
        sports = parse_sports(decode_body(sports_result.body, decryptor))
        extra = [
            sport["id"]
            for sport in sports
            if sport["events"] > 0 and not _virtual_label(sport) and sport["id"] != 1
        ]
        sport_ids = [1, *extra]
        log(
            "PREMATCH",
            f"sports={len(sports)} eventful={len(sport_ids)} decrypt=ok parse=ok",
        )
    except (DecodeError, CatalogueError, TypeError, ValueError) as exc:
        log(
            "PREMATCH",
            f"sports probe was not a sports list ({exc}); requesting sport 1 events",
        )

    event_urls = [prematch_events_url(sport_id) for sport_id in sport_ids]
    log("PREMATCH", f"poll start sport-level events requests={len(event_urls)}")
    fetched = {item.url: item for item in transport.get_many(event_urls)}
    polls: list[SportPoll] = []
    covered: set[int] = set()
    for sport_id, url in zip(sport_ids, event_urls):
        result = fetched.get(url) or FetchResult(url=url, error="missing response")
        _log_http("PREMATCH", result, suffix=f"sport={sport_id}")
        poll = _poll_events("PREMATCH", sport_id, result, decryptor, "prematch")
        polls.append(poll)
        if poll.ok:
            covered.update(int(item) for item in poll.championships if item is not None)

    remaining = [
        row
        for row in navigation
        if int(row["champ"]) not in covered and int(row["sport"]) in set(sport_ids)
    ]
    requested = 0
    deferred = len(remaining)
    next_cursor = cursor
    discovery = "sport-level"
    started = time.monotonic()
    if championship_template and remaining:
        template, param = championship_template
        discovery = f"championship parameter {param}"
        queue = remaining
        pos = cursor % len(queue)
        tried: set[int] = set()
        got: set[int] = set()
        while len(tried) < len(queue):
            if requested and (time.monotonic() - started) >= deadline_s:
                break
            window = []
            while len(window) < batch_size and len(tried) < len(queue):
                row = queue[pos]
                pos = (pos + 1) % len(queue)
                champ_id = int(row["champ"])
                if champ_id in tried:
                    break
                tried.add(champ_id)
                window.append(row)
            if not window:
                break
            requested += len(window)
            champ_urls = [
                with_championship(template, param, int(row["champ"])) for row in window
            ]
            log(
                "PREMATCH",
                f"poll start championships={len(window)} "
                f"deferred={len(queue) - len(tried)} already_covered={len(covered)}",
            )
            champ_fetched = list(transport.get_many(champ_urls))
            if len(champ_fetched) < len(window):
                champ_fetched.extend(
                    FetchResult(url=url, error="missing response")
                    for url in champ_urls[len(champ_fetched):]
                )
            for row, result in zip(window, champ_fetched):
                _log_http("PREMATCH", result, suffix=f"champ={row['champ']}")
                poll = _poll_events(
                    "PREMATCH",
                    int(row["sport"]),
                    result,
                    decryptor,
                    "prematch",
                )
                poll.key = ("champ", int(row["champ"]))
                polls.append(poll)
                if poll.ok:
                    got.add(int(row["champ"]))
                    covered.update(
                        int(item) for item in poll.championships if item is not None
                    )
        deferred = len(queue) - len(got)
        next_cursor = 0 if deferred == 0 else pos
        if deferred:
            log(
                "PREMATCH",
                f"championships deferred to the next cycle={deferred}; "
                "this cycle will not queue them",
            )
    elif remaining:
        discovery = "sport-level only; championship query parameter was not observed"
        log(
            "PREMATCH",
            f"navigation championships={len(navigation)} covered_by_sport_response="
            f"{len(covered)} unrequested={len(remaining)} "
            "(no observed championship parameter)",
        )
    else:
        log(
            "PREMATCH",
            f"navigation championships={len(navigation)} "
            f"covered_by_sport_response={len(covered)}",
        )

    return PrematchCycle(
        polls=polls,
        championships_requested=requested,
        championships_deferred=deferred,
        covered=covered,
        cursor=next_cursor,
        discovery=discovery,
    )


def _poll_events(lane: str, sport_id: int, result: FetchResult, decryptor, feed: str) -> SportPoll:
    if result.error or result.status != 200 or not result.body:
        reason = result.error or f"HTTP {result.status}"
        log(lane, f"sport={sport_id} decrypt=skipped parse=skipped reason={reason}")
        return SportPoll(sport_id=sport_id, ok=False, key=("sport", sport_id), error=reason)
    try:
        decoded = decode_body(result.body, decryptor)
        parsed = parse_events(decoded, feed)
    except (DecodeError, ParseError, TypeError, ValueError) as exc:
        log(lane, f"sport={sport_id} decrypt/parse failed ({exc})")
        return SportPoll(sport_id=sport_id, ok=False, key=("sport", sport_id), error=str(exc))
    log(
        lane,
        f"sport={sport_id} decrypt=ok parse=ok events={parsed['events']} "
        f"markets={parsed['raw_markets']} selections={parsed['raw_selections']} "
        f"published={parsed['published']} championships={len(parsed['tournaments'])} "
        f"dropped_status={parsed['dropped_status']} dropped_identity={parsed['dropped_identity']}",
    )
    return SportPoll(
        sport_id=sport_id,
        ok=True,
        key=("sport", sport_id),
        matches=parsed["matches"],
        events=parsed["events"],
        markets=parsed["raw_markets"],
        selections=parsed["raw_selections"],
        championships=set(parsed["tournaments"]),
        error=None,
    )


def _one(transport, url: str) -> FetchResult:
    rows = transport.get_many([url])
    return rows[0] if rows else FetchResult(url=url, error="missing response")


def _log_http(lane: str, result: FetchResult, suffix: str = "") -> None:
    extra = f" {suffix}" if suffix else ""
    log(
        lane,
        f"http={result.status} bytes={result.bytes} endpoint={describe_url(result.url)}{extra}",
    )


def _virtual_label(sport: dict) -> bool:
    label = f"{sport.get('english', '')} {sport.get('name', '')}".lower()
    return "sanal" in label or "virtual" in label

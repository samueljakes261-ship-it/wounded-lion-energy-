"""Live and prematch collection cycles.

Live discovers sports, then requests events for every in-play sport.
Prematch loads the captured championship ids and requests each one from
/prematch/geteventslist. An empty list means that championship has no
matches right now. Live still requests in-play sports from the live path.

The older group-catalogue function is kept so existing tournament
fixtures can still be decoded. The worker uses the sports-and-events
cycle for actual odds.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from parsers.grandpasha.catalogue import (
    CatalogueError,
    live_sport_ids,
    load_navigation,
    parse_sports,
    parse_tournaments,
)
from parsers.grandpasha.decryptor import DecryptError
from parsers.grandpasha.parser import ParseError, parse_events
from parsers.grandpasha.schedule import log
from parsers.grandpasha.urls import (
    describe_url,
    events_url,
    live_events_url,
    live_sports_url,
    prematch_events_url,
    prematch_sports_url,
    tournaments_by_group_url,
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
    http_status: int = 0
    body_bytes: int = 0
    payload_found: bool = False
    decrypted: bool = False
    parsed: bool = False
    complete_1x2: int = 0
    home: int = 0
    draw: int = 0
    away: int = 0


@dataclass
class LiveCycle:
    sports_ok: bool
    sport_ids: list[int]
    polls: list[SportPoll]
    sport_count: int = 0
    championship_count: int = 0
    catalogue_status: int = 0
    catalogue_bytes: int = 0


@dataclass
class GroupResult:
    group_id: int
    ok: bool
    tournaments: list = field(default_factory=list)
    error: str | None = None


@dataclass
class PrematchCycle:
    groups: list[GroupResult]
    tournaments: list = field(default_factory=list)


@dataclass
class OddsCycle:
    """Sports discovery plus per-sport event polls. Used by both modes."""

    mode: str
    sports_ok: bool
    sport_ids: list[int]
    polls: list[SportPoll]
    sport_count: int = 0
    catalogue_status: int = 0
    catalogue_bytes: int = 0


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


def _one(transport, url: str) -> FetchResult:
    rows = transport.get_many([url])
    return rows[0] if rows else FetchResult(url=url, error="missing response")


def _log_http(lane: str, result: FetchResult, suffix: str = "") -> None:
    extra = f" {suffix}" if suffix else ""
    log(
        lane,
        f"http status={result.status} bytes={result.bytes} "
        f"endpoint={describe_url(result.url)}{extra}",
    )


def _payload_present(body: str) -> bool:
    try:
        data = json.loads(body or "")
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(data, dict) and isinstance(data.get("payload"), str) and bool(data["payload"].strip())


def _count_1x2(matches: list) -> tuple[int, int, int, int]:
    complete = home = draw = away = 0
    for match in matches:
        if getattr(match, "market", None) != "1X2":
            continue
        sides = {
            getattr(match, "home_odds", None),
            getattr(match, "draw_odds", None),
            getattr(match, "away_odds", None),
        }
        if all(side and side > 1.0 for side in sides):
            complete += 1
            home += 1
            draw += 1
            away += 1
    return complete, home, draw, away


def _poll_events(lane: str, sport_id: int, result: FetchResult, decryptor, feed: str) -> SportPoll:
    poll = SportPoll(
        sport_id=sport_id,
        ok=False,
        key=("sport", sport_id),
        http_status=result.status,
        body_bytes=result.bytes,
        payload_found=_payload_present(result.body),
        error=result.error,
    )
    if result.error or not result.body:
        log(lane, f"sport={sport_id} no body ({result.error or 'empty'})")
        return poll
    try:
        data = decode_body(result.body, decryptor)
        poll.decrypted = True
    except DecodeError as exc:
        poll.error = str(exc)
        log(lane, f"sport={sport_id} decrypt failed ({exc})")
        return poll
    try:
        parsed = parse_events(data, feed)
        poll.parsed = True
    except (ParseError, TypeError, ValueError) as exc:
        poll.error = str(exc)
        log(lane, f"sport={sport_id} parse failed ({exc})")
        return poll
    poll.matches = list(parsed.get("matches") or [])
    poll.events = int(parsed.get("events") or 0)
    poll.markets = int(parsed.get("raw_markets") or 0)
    poll.selections = int(parsed.get("raw_selections") or 0)
    poll.championships = set(parsed.get("tournaments") or [])
    poll.complete_1x2, poll.home, poll.draw, poll.away = _count_1x2(poll.matches)
    poll.ok = True
    log(
        lane,
        f"sport={sport_id} events={poll.events} markets={poll.markets} "
        f"1x2={poll.complete_1x2} decrypt=ok parse=ok",
    )
    return poll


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
        catalogue_status=sports_result.status,
        catalogue_bytes=sports_result.bytes,
    )


def run_prematch_cycle(transport, decryptor, group_ids: list[int]) -> PrematchCycle:
    """Legacy group catalogue. Kept for the existing tournament fixture test.

    The worker does not use this for odds. Odds come from run_odds_cycle.
    """
    ids = []
    for group_id in group_ids:
        number = int(group_id)
        if number not in ids:
            ids.append(number)
    urls = [tournaments_by_group_url(group_id) for group_id in ids]
    log(
        "PREMATCH",
        f"legacy groups={','.join(str(group_id) for group_id in ids)} "
        f"requests={len(urls)} endpoint={describe_url(urls[0]) if urls else 'none'}",
    )
    fetched = list(transport.get_many(urls))
    if len(fetched) < len(urls):
        fetched.extend(
            FetchResult(url=url, error="missing response")
            for url in urls[len(fetched):]
        )
    groups = []
    tournaments = []
    for group_id, result in zip(ids, fetched):
        group = GroupResult(group_id=group_id, ok=False, error=result.error)
        if result.body and not result.error:
            try:
                rows = parse_tournaments(decode_body(result.body, decryptor))
                group.ok = True
                group.tournaments = rows
                tournaments.extend(rows)
            except (DecodeError, CatalogueError, TypeError, ValueError) as exc:
                group.error = str(exc)
        groups.append(group)
    return PrematchCycle(groups=groups, tournaments=tournaments)


def _prematch_sport_ids(sports: list[dict]) -> list[int]:
    """Every non-virtual prematch sport that has scheduled or not-started events."""
    ids: list[int] = []
    for sport in sports:
        label = f"{sport.get('english', '')} {sport.get('name', '')}".lower()
        if "sanal" in label or "virtual" in label:
            continue
        if sport["id"] == 1 or sport["scheduled"] > 0 or sport["not_started"] > 0 or sport["events"] > 0:
            if sport["id"] not in ids:
                ids.append(sport["id"])
    if 1 not in ids:
        ids.insert(0, 1)
    return ids


def prematch_championship_ids() -> list[int]:
    """Championship ids from the captured prematch navigation, stable order."""
    ids: list[int] = []
    for row in load_navigation():
        champ = int(row["champ"])
        if champ not in ids:
            ids.append(champ)
    return ids


def _poll_championship(champ_id: int, result: FetchResult, decryptor) -> SportPoll:
    """One prematch championship. An empty list is a successful empty book."""
    poll = SportPoll(
        sport_id=champ_id,
        ok=False,
        key=("sport", champ_id),
        http_status=result.status,
        body_bytes=result.bytes,
        payload_found=_payload_present(result.body),
        error=result.error,
    )
    if result.error:
        log("PREMATCH", f"champ={champ_id} failed ({result.error})")
        return poll
    if not result.body or result.body.strip() in {"", "[]"}:
        poll.ok = True
        poll.parsed = True
        log("PREMATCH", f"champ={champ_id} empty")
        return poll
    try:
        data = decode_body(result.body, decryptor)
        poll.decrypted = True
    except DecodeError as exc:
        poll.error = str(exc)
        log("PREMATCH", f"champ={champ_id} decrypt failed ({exc})")
        return poll
    if data == [] or data is None:
        poll.ok = True
        poll.parsed = True
        log("PREMATCH", f"champ={champ_id} empty")
        return poll
    try:
        parsed = parse_events(data, "prematch")
        poll.parsed = True
    except (ParseError, TypeError, ValueError) as exc:
        poll.error = str(exc)
        log("PREMATCH", f"champ={champ_id} parse failed ({exc})")
        return poll
    poll.matches = list(parsed.get("matches") or [])
    poll.events = int(parsed.get("events") or 0)
    poll.markets = int(parsed.get("raw_markets") or 0)
    poll.selections = int(parsed.get("raw_selections") or 0)
    poll.championships = set(parsed.get("tournaments") or []) or {champ_id}
    poll.complete_1x2, poll.home, poll.draw, poll.away = _count_1x2(poll.matches)
    poll.ok = True
    log(
        "PREMATCH",
        f"champ={champ_id} events={poll.events} markets={poll.markets} "
        f"1x2={poll.complete_1x2} decrypt=ok parse=ok",
    )
    return poll


def run_prematch_championship_cycle(
    transport, decryptor, championship_ids: list[int] | None = None
) -> OddsCycle:
    """Poll every prematch championship. Live is not involved."""
    ids = []
    for champ_id in championship_ids or prematch_championship_ids():
        number = int(champ_id)
        if number not in ids:
            ids.append(number)
    urls = [prematch_events_url(champ_id) for champ_id in ids]
    log(
        "PREMATCH",
        f"poll start championships={len(ids)} "
        f"endpoint={describe_url(urls[0]) if urls else 'none'}",
    )
    fetched = {item.url: item for item in transport.get_many(urls)} if urls else {}
    polls = []
    for champ_id, url in zip(ids, urls):
        result = fetched.get(url) or FetchResult(url=url, error="missing response")
        _log_http("PREMATCH", result, suffix=f"champ={champ_id}")
        polls.append(_poll_championship(champ_id, result, decryptor))
    return OddsCycle(
        mode="prematch",
        sports_ok=bool(ids),
        sport_ids=ids,
        polls=polls,
        sport_count=len(ids),
        catalogue_status=polls[0].http_status if polls else 0,
        catalogue_bytes=sum(poll.body_bytes for poll in polls),
    )


def run_odds_cycle(mode: str, transport, decryptor, sport_ids: list[int] | None = None) -> OddsCycle:
    """Discover sports for the mode, then request events for every sport id."""
    lane = mode.upper()
    known = list(sport_ids or [1])
    catalogue_url = live_sports_url() if mode == "live" else prematch_sports_url()
    log(lane, f"poll start catalogue endpoint={describe_url(catalogue_url)}")
    sports_result = _one(transport, catalogue_url)
    _log_http(lane, sports_result)
    sports_ok = False
    sport_count = 0
    try:
        sports = parse_sports(decode_body(sports_result.body, decryptor))
        sports_ok = True
        sport_count = len(sports)
        known = live_sport_ids(sports) if mode == "live" else _prematch_sport_ids(sports)
        log(
            lane,
            f"sports={sport_count} ids={','.join(str(item) for item in known)} decrypt=ok parse=ok",
        )
    except (DecodeError, CatalogueError, TypeError, ValueError) as exc:
        log(lane, f"sports decrypt/parse failed ({exc}); using sport ids {known}")

    urls = [events_url(sport_id) for sport_id in known]
    log(lane, f"poll start events sports={','.join(str(item) for item in known)} requests={len(urls)}")
    fetched = {item.url: item for item in transport.get_many(urls)}
    polls = []
    for sport_id, url in zip(known, urls):
        result = fetched.get(url) or FetchResult(url=url, error="missing response")
        _log_http(lane, result, suffix=f"sport={sport_id}")
        polls.append(_poll_events(lane, sport_id, result, decryptor, mode))
    return OddsCycle(
        mode=mode,
        sports_ok=sports_ok,
        sport_ids=known,
        polls=polls,
        sport_count=sport_count,
        catalogue_status=sports_result.status,
        catalogue_bytes=sports_result.bytes,
    )

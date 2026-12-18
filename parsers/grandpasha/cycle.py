"""One live poll and one prematch poll.

Both lanes request the sports list, then the event board for each
sport that has fixtures. A failed sport is recorded and skipped. It
does not discard a sport that already decrypted. The prematch lane
uses the `/prematch/` paths and keeps not-started fixtures.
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
    live_events_url,
    live_sports_url,
    COMMON_MIXED_PATH,
    prematch_tournament_url,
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


@dataclass
class LiveCycle:
    sports_ok: bool
    sport_ids: list[int]
    polls: list[SportPoll]
    sport_count: int = 0
    championship_count: int = 0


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
    return _sport_cycle(
        "LIVE",
        transport,
        decryptor,
        sport_ids,
        live_sports_url(),
        live_events_url,
        "live",
        live_sport_ids,
    )


def run_prematch_cycle(
    transport,
    decryptor,
    group_ids: list[int] | None = None,
    championships: list[dict] | None = None,
) -> LiveCycle:
    """Prematch prices for each captured championship.

    `gettournamentsbygroupid` adds championships the site listed after
    the captured navigation file. Each championship is then the same
    event request the prematch page makes, with that champ id.
    """
    from parsers.grandpasha.constants import group_ids as default_groups

    ids = []
    for group_id in group_ids if group_ids is not None else default_groups():
        number = int(group_id)
        if number not in ids:
            ids.append(number)
    catalogue = _prematch_catalogue(transport, decryptor, ids)
    rows = load_navigation() if championships is None else list(championships)
    targets = _prematch_targets(rows, catalogue)
    log(
        "PREMATCH",
        f"championships={len(targets)} "
        f"from_navigation={len(rows)} from_groups={len(catalogue)}",
    )
    if not targets:
        return LiveCycle(sports_ok=bool(catalogue) or bool(rows), sport_ids=[], polls=[])
    requests = [
        (champ_id, sport_id, prematch_tournament_url(champ_id))
        for champ_id, (sport_id, _country_id) in targets.items()
    ]
    log("PREMATCH", f"poll start events championships={len(requests)}")
    fetched = {item.url: item for item in transport.get_many([url for _champ, _sport, url in requests])}
    retry_for = {}
    for champ_id, _sport_id, url in requests:
        if _needs_other_path(fetched.get(url)):
            retry_for[champ_id] = prematch_tournament_url(champ_id, COMMON_MIXED_PATH)
    if retry_for:
        log("PREMATCH", f"empty mixed boards={len(retry_for)} retrying common path")
        for item in transport.get_many(list(retry_for.values())):
            fetched[item.url] = item
    polls = []
    for champ_id, sport_id, url in requests:
        result = fetched.get(url) or FetchResult(url=url, error="missing response")
        if champ_id in retry_for:
            retry_url = retry_for[champ_id]
            result = fetched.get(retry_url) or result
        _log_http("PREMATCH", result, suffix=f"tournament={champ_id}")
        poll = _poll_events("PREMATCH", champ_id, result, decryptor, "prematch")
        poll.key = ("champ", champ_id)
        poll.sport_id = sport_id
        polls.append(poll)
    published = sum(len(poll.matches) for poll in polls if poll.ok)
    log(
        "PREMATCH",
        f"published={published} championships_ok="
        f"{sum(1 for poll in polls if poll.ok)} "
        f"championships_failed={sum(1 for poll in polls if not poll.ok)}",
    )
    return LiveCycle(
        sports_ok=True,
        sport_ids=sorted({sport_id for sport_id, _country in targets.values()}),
        polls=polls,
        sport_count=len({sport_id for sport_id, _country in targets.values()}),
        championship_count=len(targets),
    )


def _needs_other_path(result: FetchResult | None) -> bool:
    if result is None:
        return True
    if result.error or result.status != 200 or not result.body:
        return True
    return False


def _prematch_catalogue(transport, decryptor, group_ids: list[int]) -> list[dict]:
    if not group_ids:
        return []
    urls = [tournaments_by_group_url(group_id) for group_id in group_ids]
    log("PREMATCH", f"poll start groups={','.join(str(group_id) for group_id in group_ids)}")
    fetched = list(transport.get_many(urls))
    if len(fetched) < len(urls):
        fetched.extend(
            FetchResult(url=url, error="missing response")
            for url in urls[len(fetched):]
        )
    rows = []
    seen = set()
    for group_id, result in zip(group_ids, fetched):
        _log_http("PREMATCH", result, suffix=f"group={group_id}")
        if result.error or result.status != 200 or not result.body:
            reason = result.error or ("empty body" if result.status == 200 else f"HTTP {result.status}")
            log("PREMATCH", f"group={group_id} decrypt=skipped parse=skipped reason={reason}")
            continue
        try:
            parsed = parse_tournaments(decode_body(result.body, decryptor))
        except (DecodeError, CatalogueError, TypeError, ValueError) as exc:
            log("PREMATCH", f"group={group_id} decrypt/parse failed ({exc})")
            continue
        fresh = 0
        for row in parsed:
            if row["tournament_id"] in seen:
                continue
            seen.add(row["tournament_id"])
            rows.append(row)
            fresh += 1
        log("PREMATCH", f"group={group_id} decrypt=ok parse=ok tournaments={len(parsed)} new={fresh}")
    return rows


def _prematch_targets(navigation: list[dict], tournaments: list[dict]) -> dict[int, tuple]:
    """champ id -> (sport id, country id or None). Football only."""
    targets: dict[int, tuple] = {}
    for row in navigation:
        try:
            sport_id = int(row["sport"])
            champ_id = int(row["champ"])
            country_id = int(row["country"])
        except (KeyError, TypeError, ValueError):
            continue
        if sport_id != 1:
            continue
        targets[champ_id] = (sport_id, country_id)
    for row in tournaments:
        try:
            sport_id = 1 if row.get("sport_id") is None else int(row["sport_id"])
            champ_id = int(row["tournament_id"])
            events = int(row.get("events") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if sport_id != 1 or events <= 0:
            continue
        country = row.get("championship_id")
        try:
            country_id = int(country) if country is not None else None
        except (TypeError, ValueError):
            country_id = None
        current = targets.get(champ_id)
        if current is None or country_id is not None:
            targets[champ_id] = (sport_id, country_id if country_id is not None else (current[1] if current else None))
    return targets


def _sport_cycle(
    lane: str,
    transport,
    decryptor,
    sport_ids: list[int] | None,
    sports_url: str,
    events_url,
    feed: str,
    choose_ids,
) -> LiveCycle:
    known = list(sport_ids or [1])
    log(lane, f"poll start endpoint={describe_url(sports_url)}")
    sports_result = _one(transport, sports_url)
    _log_http(lane, sports_result)
    sports_ok = False
    sport_count = 0
    championship_count = 0
    try:
        sports = parse_sports(decode_body(sports_result.body, decryptor))
        sports_ok = True
        sport_count = len(sports)
        championship_count = sum(len(sport["championships"]) for sport in sports)
        known = choose_ids(sports)
        log(
            lane,
            f"sports={sport_count} championships_in_sports_list={championship_count} "
            f"sports_to_poll={','.join(str(item) for item in known)} decrypt=ok parse=ok",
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
        polls.append(_poll_events(lane, sport_id, result, decryptor, feed))
    return LiveCycle(
        sports_ok=sports_ok,
        sport_ids=known,
        polls=polls,
        sport_count=sport_count,
        championship_count=championship_count,
    )


def _event_list(decoded):
    """Flat event list, or the nested CNT/CL/E catalogue some prematch calls return."""
    if isinstance(decoded, list) or not isinstance(decoded, dict):
        return decoded
    nested = decoded.get("events") if isinstance(decoded.get("events"), list) else None
    if nested is None and isinstance(decoded.get("data"), list):
        nested = decoded.get("data")
    if nested is not None:
        return decoded
    rows = []
    for country in decoded.get("CNT") or []:
        if not isinstance(country, dict):
            continue
        for competition in country.get("CL") or []:
            if not isinstance(competition, dict):
                continue
            for event in competition.get("E") or []:
                if not isinstance(event, dict):
                    continue
                row = dict(event)
                row.setdefault("CN", competition.get("EGN") or competition.get("N"))
                row.setdefault("CId", competition.get("Id"))
                row.setdefault("ESN", competition.get("ESN") or decoded.get("EGN") or "Football")
                row.setdefault("SN", competition.get("SN") or decoded.get("N") or "Futbol")
                rows.append(row)
    return rows or decoded


def _poll_events(lane: str, sport_id: int, result: FetchResult, decryptor, feed: str) -> SportPoll:
    if result.error or result.status != 200 or not result.body:
        if result.error:
            reason = result.error
        elif not result.body and result.status == 200:
            reason = "empty body"
        else:
            reason = f"HTTP {result.status}"
        log(lane, f"sport={sport_id} decrypt=skipped parse=skipped reason={reason}")
        return SportPoll(sport_id=sport_id, ok=False, key=("sport", sport_id), error=reason)
    try:
        decoded = _event_list(decode_body(result.body, decryptor))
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


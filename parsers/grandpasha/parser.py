"""Parse a decrypted GrandPasha event list into MatchOdds.

Built from the captured flat event arrays. Market id 1 with selection
codes 1/2/3 is Maç Sonucu. Market ids 3 and -3 named Toplam, line field
`A` equal to 2.5, are over/under. Other market ids are left unmapped.

On the captured payloads every market object has IsA false while its
selections have IsA true and a decimal price, so market IsA is not
treated as suspended. A selection with IsA false is omitted. A missing
1X2 side drops that market rather than being stored as zero.
"""

from __future__ import annotations

from datetime import datetime, timezone

from debug import odds_trace
from models.match import MatchOdds
from parsers.grandpasha.constants import (
    BOOKMAKER,
    MATCH_RESULT_MARKET_ID,
    MAX_ODDS,
    MIN_ODDS,
    TARGET_OU_LINE,
    TOTAL_MARKET_IDS,
)

_NOT_STARTED = {
    "baslamadi",
    "başlamadı",
    "not started",
    "ns",
}
_IN_PLAY_MARKERS = ("yari", "yarı", "uzatma", "penalt", "devre")
_FINISHED_MARKERS = ("bitti", "tamamland", "iptal", "ertelendi", "abandoned", "cancel")
_RESULT_SIDES = {1: "home", 2: "draw", 3: "away"}


class ParseError(Exception):
    pass


def parse_events(data, feed: str, now: datetime | None = None) -> dict:
    if isinstance(data, dict):
        data = data.get("events") or data.get("data")
    if not isinstance(data, list):
        raise ParseError("event response is not a list")
    collected = now or datetime.now(timezone.utc)
    if collected.tzinfo is None:
        collected = collected.replace(tzinfo=timezone.utc)

    matches: list[MatchOdds] = []
    seen = set()
    events = 0
    raw_markets = 0
    raw_selections = 0
    sports = set()
    tournaments = set()
    dropped_status = 0
    dropped_identity = 0
    in_play_events = 0

    for event in data:
        if not isinstance(event, dict):
            dropped_identity += 1
            continue
        events += 1
        identity = _identity(event)
        if identity is None:
            dropped_identity += 1
            continue
        status = str(event.get("ES") or event.get("S") or "").strip()
        playing = is_in_play(status)
        finished = is_finished(status)
        if finished or (feed == "live" and not playing) or (feed == "prematch" and playing):
            dropped_status += 1
            continue
        if playing:
            in_play_events += 1
        stake_types = event.get("StakeTypes") or []
        if isinstance(stake_types, list):
            raw_markets += len(stake_types)
            for market in stake_types:
                if isinstance(market, dict):
                    raw_selections += len(market.get("Stakes") or [])
        sports.add(identity["sport"])
        tournaments.add(identity["championship_id"])
        for match in _markets(event, identity, feed, status, playing, collected):
            key = (match.event_id, match.market, match.line)
            if key in seen:
                continue
            seen.add(key)
            matches.append(match)

    return {
        "matches": matches,
        "events": events,
        "raw_markets": raw_markets,
        "raw_selections": raw_selections,
        "published": len(matches),
        "sports": sports,
        "tournaments": tournaments,
        "dropped_status": dropped_status,
        "dropped_identity": dropped_identity,
        "in_play_events": in_play_events,
    }


def is_in_play(status: str) -> bool:
    folded = _fold(status)
    if not folded or folded in _NOT_STARTED:
        return False
    return any(marker in folded for marker in _IN_PLAY_MARKERS)


def is_finished(status: str) -> bool:
    folded = _fold(status)
    return any(marker in folded for marker in _FINISHED_MARKERS)


def _identity(event: dict) -> dict | None:
    if event.get("IsOUTRGT") is True or event.get("Id") is None:
        return None
    home = str(event.get("HT") or event.get("EHT") or "").strip()
    away = str(event.get("AT") or event.get("EAT") or "").strip()
    sport = _sport(event)
    kickoff = _kickoff(event.get("D"))
    if not home or not away or not sport or kickoff is None:
        return None
    try:
        championship_id = int(event.get("CId")) if event.get("CId") is not None else None
    except (TypeError, ValueError):
        championship_id = None
    competition = str(event.get("CN") or event.get("ECN") or "").strip()
    return {
        "event_id": str(event.get("Id")),
        "home": home,
        "away": away,
        "sport": sport,
        "kickoff": kickoff,
        "competition": competition,
        "championship_id": championship_id,
    }


def _markets(event, identity, feed, status, playing, collected) -> list[MatchOdds]:
    rows = []
    result = _match_result(event)
    if result is not None:
        rows.append(
            _quote(
                identity,
                "1X2",
                result["home"],
                result["draw"],
                result["away"],
                None,
                feed,
                status,
                playing,
                collected,
                {
                    "home": result["home"],
                    "draw": result["draw"],
                    "away": result["away"],
                },
            )
        )
    total = _total_2_5(event)
    if total is not None:
        rows.append(
            _quote(
                identity,
                "over_under",
                total["over"],
                0.0,
                total["under"],
                TARGET_OU_LINE,
                feed,
                status,
                playing,
                collected,
                {"over": total["over"], "under": total["under"], "line": TARGET_OU_LINE},
            )
        )
    return rows


def _quote(identity, market, home, draw, away, line, feed, status, playing, collected, raw):
    odds_trace.record(
        "PARSED",
        BOOKMAKER,
        identity["home"],
        identity["away"],
        market,
        None,
        home,
        draw,
        away,
        raw=raw,
    )
    return MatchOdds(
        bookmaker=BOOKMAKER,
        competition=identity["competition"],
        sport=identity["sport"],
        market=market,
        home_team=identity["home"],
        away_team=identity["away"],
        home_odds=home,
        draw_odds=draw,
        away_odds=away,
        start_time=identity["kickoff"],
        collected_at=collected,
        feed_type=feed,
        tournament_id=(
            None
            if identity["championship_id"] is None
            else str(identity["championship_id"])
        ),
        line=line,
        event_status=status or None,
        in_play=playing,
        event_id=identity["event_id"],
    )


def _match_result(event: dict) -> dict | None:
    market = _market(event, lambda item: _market_id(item) == MATCH_RESULT_MARKET_ID)
    folded = _fold(market.get("N")) if market is not None else ""
    # Captured boards name this market "Sonuç" (sonuc) or "Maç Sonucu".
    if market is None or "sonuc" not in folded:
        return None
    prices = {}
    for stake in market.get("Stakes") or []:
        if not isinstance(stake, dict) or stake.get("IsA") is False:
            continue
        side = _result_side(stake)
        price = _price(stake.get("F"))
        if side is None or price is None or side in prices:
            continue
        prices[side] = price
    if set(prices) != {"home", "draw", "away"}:
        return None
    return prices


def _total_2_5(event: dict) -> dict | None:
    preferred = None
    for market_id in TOTAL_MARKET_IDS:
        market = _market(event, lambda item, wanted=market_id: _market_id(item) == wanted)
        if market is None or "toplam" not in _fold(market.get("N")):
            continue
        if "asya" in _fold(market.get("N")):
            continue
        prices = {}
        for stake in market.get("Stakes") or []:
            if not isinstance(stake, dict) or stake.get("IsA") is False:
                continue
            if _line(stake.get("A")) != TARGET_OU_LINE:
                continue
            side = _total_side(stake.get("N"))
            price = _price(stake.get("F"))
            if side is None or price is None or side in prices:
                continue
            prices[side] = price
        if set(prices) == {"over", "under"}:
            preferred = prices
            break
    return preferred


def _market(event: dict, predicate) -> dict | None:
    for market in event.get("StakeTypes") or []:
        if isinstance(market, dict) and predicate(market):
            return market
    return None


def _market_id(market: dict) -> int | None:
    try:
        return int(market.get("Id"))
    except (TypeError, ValueError):
        return None


def _result_side(stake: dict) -> str | None:
    by_code = None
    try:
        if stake.get("SC") is not None:
            by_code = _RESULT_SIDES.get(int(stake.get("SC")))
    except (TypeError, ValueError):
        by_code = None
    by_name = _result_name(stake.get("N"))
    if by_code and by_name and by_code != by_name:
        return None
    return by_code or by_name


def _result_name(name) -> str | None:
    folded = _fold(name)
    if folded == "x" or folded.startswith("beraber"):
        return "draw"
    if folded.startswith("ev sahibi"):
        return "home"
    if folded.startswith("deplasman"):
        return "away"
    return None


def _total_side(name) -> str | None:
    folded = _fold(name)
    if folded.startswith("ust"):
        return "over"
    if folded.startswith("alt"):
        return "under"
    return None


def _price(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < MIN_ODDS or number > MAX_ODDS:
        return None
    return number


def _line(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, 2)


def _sport(event: dict) -> str:
    raw = str(event.get("ESN") or event.get("SN") or "").strip().lower()
    if raw in {"football", "soccer", "futbol"}:
        return "football"
    return raw


def _kickoff(value):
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


def _fold(value) -> str:
    text = str(value or "").strip().lower()
    return (
        text.replace("ü", "u")
        .replace("ö", "o")
        .replace("ç", "c")
        .replace("ş", "s")
        .replace("ı", "i")
        .replace("ğ", "g")
        .replace("â", "a")
    )

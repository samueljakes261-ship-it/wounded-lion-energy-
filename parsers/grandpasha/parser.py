"""Parse a decrypted GrandPasha event list into MatchOdds.

Built from the captured flat event arrays. The full-time match result
is market id 1 named Maç Sonucu (or Sonuç on the main event only),
with selection codes 1/2/3. Market ids 3 and -3 named Toplam, line
field `A` equal to 2.5, are over/under. Other market ids are left
unmapped.

The same fixture is also sent as separate events for each half,
corners, cards, fouls and players. Those events reuse market id 1 and
the same team names. Only the main event (empty period name, no
market-family suffix) is priced. On that event the full-time result
is chosen by its name, not by whichever id-1 market appears first.

On the captured payloads every market object has IsA false while its
selections have IsA true and a decimal price, so market IsA is not
treated as suspended. A selection with IsA false is omitted. A missing
1X2 side drops that market rather than being stored as zero. A 1X2
whose prices cannot be a match-result book is dropped rather than
published.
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
from parsers.grandpasha.schedule import log

# Same bounds the BetKanyon prematch parser uses. A real 1X2 sits
# around 1.0-1.3. A sum near 0.17 is another market's prices.
_MIN_IMPLIED = 0.95
_MAX_IMPLIED = 1.35
_MATCH_RESULT_NAMES = {
    "mac sonucu",
    "sonuc",
    "match result",
    "match odds",
    "full time result",
    "1x2",
}
# Digitain appends these to the event name for sibling boards that
# share the fixture's teams and reuse market id 1.
_SIBLING_SUFFIXES = (
    "1. yari",
    "2. yari",
    "ilk yari",
    "kornerler",
    "sari kartlar",
    "kartlar",
    "fauller",
    "oyuncular",
    "handikap",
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

    matches = _drop_ambiguous(matches)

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
    if not _is_main_fixture(event):
        _note_skipped_sibling(event)
        return []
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
                    "event_id": identity["event_id"],
                    "event_name": str(event.get("N") or ""),
                    "market_id": result["market_id"],
                    "market_name": result["market_name"],
                    "home": result["runners"]["home"],
                    "draw": result["runners"]["draw"],
                    "away": result["runners"]["away"],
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
    market = _full_time_result_market(event)
    if market is None:
        return None
    prices = {}
    runners = {}
    for stake in market.get("Stakes") or []:
        if not isinstance(stake, dict) or stake.get("IsA") is False:
            continue
        # A line on the selection means this is a handicap or total
        # stuffed into an id-1 market, not the plain 1X2.
        if _line(stake.get("A")) is not None:
            continue
        side = _result_side(stake)
        price = _price(stake.get("F"))
        if side is None or price is None or side in prices:
            continue
        prices[side] = price
        runners[side] = {
            "stake_id": stake.get("Id"),
            "code": stake.get("SC"),
            "name": stake.get("N"),
            "odds": price,
        }
    if set(prices) != {"home", "draw", "away"}:
        return None
    implied = (1.0 / prices["home"]) + (1.0 / prices["draw"]) + (1.0 / prices["away"])
    if not _MIN_IMPLIED <= implied <= _MAX_IMPLIED:
        log(
            "PARSE",
            "reject 1X2 "
            f"event={event.get('Id')} {event.get('HT')} vs {event.get('AT')} "
            f"market={market.get('N')!r} "
            f"prices={prices['home']}/{prices['draw']}/{prices['away']} "
            f"implied={implied:.4f}",
        )
        return None
    return {
        "home": prices["home"],
        "draw": prices["draw"],
        "away": prices["away"],
        "market_id": _market_id(market),
        "market_name": market.get("N"),
        "runners": runners,
        "implied": implied,
    }


def explain_1x2(event: dict, feed: str = "live", now: datetime | None = None) -> dict:
    """Source identifiers beside the parsed 1X2 for one event.

    `parsed` is what this parser would publish. It stays empty when the
    event is a period, corner, card or other sibling, or when the prices
    are not a complete valid match result.
    """
    parsed = parse_events([event], feed, now=now)
    row = next((match for match in parsed["matches"] if match.market == "1X2"), None)
    market = _full_time_result_market(event) if _is_main_fixture(event) else None
    runners = []
    if isinstance(market, dict):
        for stake in market.get("Stakes") or []:
            if not isinstance(stake, dict):
                continue
            runners.append(
                {
                    "stake_id": stake.get("Id"),
                    "code": stake.get("SC"),
                    "name": stake.get("N"),
                    "odds": stake.get("F"),
                    "side": _result_side(stake),
                }
            )
    return {
        "source_event_id": None if event.get("Id") is None else str(event.get("Id")),
        "source_event_name": event.get("N"),
        "period": event.get("PN") or "",
        "source_market_id": None if market is None else _market_id(market),
        "source_market_name": None if market is None else market.get("N"),
        "runners": runners,
        "parsed": None
        if row is None
        else {
            "home": row.home_odds,
            "draw": row.draw_odds,
            "away": row.away_odds,
            "home_team": row.home_team,
            "away_team": row.away_team,
            "collected_at": row.collected_at.isoformat(),
        },
    }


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


def _full_time_result_market(event: dict) -> dict | None:
    for market in event.get("StakeTypes") or []:
        if not isinstance(market, dict):
            continue
        if _market_id(market) != MATCH_RESULT_MARKET_ID:
            continue
        if _is_full_time_result_name(market.get("N")):
            return market
    return None


def _is_full_time_result_name(name) -> bool:
    return _fold(name) in _MATCH_RESULT_NAMES


def _is_main_fixture(event: dict) -> bool:
    if str(event.get("PN") or "").strip():
        return False
    name = _fold(event.get("N"))
    return not any(name.endswith(suffix) for suffix in _SIBLING_SUFFIXES)


def _note_skipped_sibling(event: dict) -> None:
    """Log a sibling that the old name check would have priced as 1X2."""
    for market in event.get("StakeTypes") or []:
        if not isinstance(market, dict):
            continue
        if _market_id(market) != MATCH_RESULT_MARKET_ID:
            continue
        folded = _fold(market.get("N"))
        # "Sonuç" on a half was already ignored. Log the names the old
        # substring check would have accepted, plus a full-time label
        # sitting on a sibling event.
        if "sonucu" not in folded and folded != "mac sonucu":
            continue
        log(
            "PARSE",
            "skip sibling "
            f"event={event.get('Id')} name={event.get('N')!r} "
            f"period={event.get('PN')!r} market={market.get('N')!r}",
        )
        return


def _drop_ambiguous(matches: list[MatchOdds]) -> list[MatchOdds]:
    """Drop every GrandPasha row the matcher cannot tell apart.

    Two different event ids that share the engine's event key would
    let the first row's prices be published against the other fixture.
    Neither row is published.
    """
    from engine.matcher import EventMatcher

    matcher = EventMatcher()
    groups: dict[tuple, set] = {}
    keyed = []
    for match in matches:
        key = (matcher.same_event_key(match), match.market, match.line)
        keyed.append(key)
        groups.setdefault(key, set()).add(match.event_id)
    ambiguous = {key for key, event_ids in groups.items() if len(event_ids) > 1}
    if not ambiguous:
        return matches
    for match, key in zip(matches, keyed):
        if key in ambiguous:
            log(
                "PARSE",
                "reject ambiguous "
                f"event={match.event_id} {match.home_team} vs {match.away_team} "
                f"market={match.market}",
            )
    return [match for match, key in zip(matches, keyed) if key not in ambiguous]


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
    """HOME/DRAW/AWAY from the selection code and the short and long names.

    Live stakes carry `N` (`Ev sahibi kazanır`, `X`, `Deplasman kazanır`)
    and `SC` 1/2/3. Prematch stakes carry `SN` of `1`/`X`/`2` as well.
    A code and a name that name different outcomes are not guessed.
    """
    by_code = None
    try:
        if stake.get("SC") is not None:
            by_code = _RESULT_SIDES.get(int(stake.get("SC")))
    except (TypeError, ValueError):
        by_code = None
    by_short = _result_name(stake.get("SN"))
    by_name = _result_name(stake.get("N"))
    labels = {label for label in (by_code, by_short, by_name) if label}
    if len(labels) != 1:
        return None
    return labels.pop()


def _result_name(name) -> str | None:
    folded = _fold(name)
    compact = folded.replace(" ", "")
    if folded == "x" or folded.startswith("beraber") or compact in {"x", "draw"}:
        return "draw"
    if folded.startswith("ev sahibi") or compact in {"1", "w1", "win1", "home", "kazanan1"}:
        return "home"
    if folded.startswith("deplasman") or compact in {"2", "w2", "win2", "away", "kazanan2"}:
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

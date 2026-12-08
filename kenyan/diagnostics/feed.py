"""Read-only Kenyan feed check.

One real request cycle per bookmaker. It does not start the production
workers and does not read the dashboard cache.

    python -m kenyan.diagnostics.feed
"""

from __future__ import annotations

import random
from collections import Counter
from datetime import datetime, timezone

from kenyan.engine import _is_stale
from kenyan.hosts import BET22_ORIGINS, ONEXBET_ORIGINS, choose_origin, rewrite_origin
from kenyan.http_utils import fetch_json
from kenyan.parsers.bet22_parser import parse_all_markets as parse_bet22
from kenyan.parsers.onexbet_parser import parse_all_markets as parse_onexbet
from kenyan.parsers.sportpesa_parser import (
    build_todays_games_url,
    parse_todays_games,
)
from kenyan.workers.base import Diagnostics
from kenyan.workers.bet22 import LIVE_EXTRA_URLS as BET22_LIVE_EXTRA
from kenyan.workers.bet22 import LIVE_URL as BET22_LIVE
from kenyan.workers.bet22 import PREMATCH_URL as BET22_PREMATCH
from kenyan.workers.bet22 import _poll as bet22_poll
from kenyan.workers.betika import LIVE_URL as BETIKA_LIVE
from kenyan.workers.betika import PREMATCH_URLS as BETIKA_PREMATCH
from kenyan.workers.betika import _poll as betika_poll
from kenyan.workers.onexbet import LIVE_EXTRA_URLS as ONEXBET_LIVE_EXTRA
from kenyan.workers.onexbet import LIVE_URL as ONEXBET_LIVE
from kenyan.workers.onexbet import PREMATCH_URL as ONEXBET_PREMATCH
from kenyan.workers.onexbet import _poll as onexbet_poll
from kenyan.workers.sportpesa import PREMATCH_HEADERS, _fetch as sportpesa_fetch
from kenyan.workers.sportpesa import _poll_live as sportpesa_live
from kenyan.workers.sportpesa import establish_prematch_session


def _first_page(name: str, url: str, parse, status: str, note: str) -> dict:
    result = fetch_json(url, timeout=25)
    matches = parse(result.json_body, status=status) if result.ok and result.json_body else []
    return _summary(
        name,
        matches,
        Diagnostics(
            endpoint_status="ok" if result.ok else ("http_error" if result.status_code else "exception"),
            http_status_code=result.status_code,
            parser_error=result.error,
        ),
        note=note,
    )


def _summary(name: str, matches, diagnostics: Diagnostics | None, note: str = "") -> dict:
    markets = Counter(getattr(match, "market", "") for match in matches)
    live = [match for match in matches if str(getattr(match, "status", "")).upper() == "LIVE"]
    prematch = [match for match in matches if str(getattr(match, "status", "")).upper() == "PREMATCH"]
    with_prices = [
        match
        for match in matches
        if getattr(match, "home_odds", None) or getattr(match, "away_odds", None)
    ]
    now = datetime.now(timezone.utc)
    stale = sum(1 for match in with_prices if _is_stale(match, now))
    return {
        "name": name,
        "note": note,
        "status": diagnostics.endpoint_status if diagnostics else "ok",
        "http": diagnostics.http_status_code if diagnostics else None,
        "host": getattr(diagnostics, "request_host", None),
        "error": diagnostics.parser_error if diagnostics else None,
        "events": len({(m.home_team, m.away_team) for m in matches}),
        "priced": len(with_prices),
        "live": len({(m.home_team, m.away_team) for m in live}),
        "prematch": len({(m.home_team, m.away_team) for m in prematch}),
        "markets": markets,
        "stale": stale,
        "matches": matches,
    }


def _print_report(rows: list[dict]) -> None:
    print("Kenyan feed diagnostic")
    print(f"1xBet host: {choose_origin(ONEXBET_ORIGINS)}")
    print(f"22Bet host: {choose_origin(BET22_ORIGINS)}")
    print()
    for row in rows:
        print(
            f"{row['name']}: host={row.get('host')} status={row['status']} http={row['http']} "
            f"events={row['events']} priced={row['priced']} "
            f"live={row['live']} prematch={row['prematch']} "
            f"stale={row['stale']} markets={dict(row['markets'])}"
        )
        if row["error"]:
            print(f"  error: {row['error']}")
        if row["note"]:
            print(f"  note: {row['note']}")
        priced = [
            match
            for match in row["matches"]
            if getattr(match, "home_odds", None) or getattr(match, "away_odds", None)
        ]
        sample = random.sample(priced, k=min(3, len(priced)))
        now = datetime.now(timezone.utc)
        for match in sample:
            stamp = getattr(match, "confirmed_at", None) or getattr(match, "collected_at", None)
            freshness = "stale" if _is_stale(match, now) else ("fresh" if stamp else "no source timestamp")
            print(
                f"  {match.status} {match.bookmaker} | {match.competition} | "
                f"{match.home_team} vs {match.away_team} | {match.market} "
                f"line={match.line} | {match.home_odds}/{match.draw_odds}/{match.away_odds} "
                f"| {freshness} collected={stamp}"
            )
        if not sample:
            print("  no priced events in this sample")
        print()


def collect() -> list[dict]:
    """One live cycle and one first prematch page from each bookmaker."""
    rows = []

    live_matches, live_diag = sportpesa_live()
    rows.append(_summary("SportPesa live", live_matches, live_diag))
    session, session_failure = establish_prematch_session()
    if session_failure is not None:
        rows.append(
            _summary(
                "SportPesa prematch",
                [],
                Diagnostics(
                    endpoint_status="http_error" if session_failure.status_code else "exception",
                    http_status_code=session_failure.status_code,
                    parser_error=session_failure.error or "session failed",
                ),
            )
        )
    else:
        prematch_page = sportpesa_fetch(
            build_todays_games_url(page_min=1, page_count=15),
            session=session,
            headers=PREMATCH_HEADERS,
        )
        games = prematch_page.json_body if isinstance(prematch_page.json_body, list) else []
        rows.append(
            _summary(
                "SportPesa prematch",
                parse_todays_games(games) if prematch_page.ok else [],
                Diagnostics(
                    endpoint_status="ok" if prematch_page.ok else "http_error",
                    http_status_code=prematch_page.status_code,
                    parser_error=prematch_page.error,
                ),
                note="first catalogue page only",
            )
        )

    matches, diagnostics = betika_poll((BETIKA_LIVE,), "LIVE")
    rows.append(_summary("Betika live", matches, diagnostics))
    matches, diagnostics = betika_poll((BETIKA_PREMATCH[0],), "PREMATCH")
    rows.append(_summary("Betika prematch", matches, diagnostics, note="football catalogue"))

    matches, diagnostics = onexbet_poll((ONEXBET_LIVE,) + ONEXBET_LIVE_EXTRA, "LIVE")
    rows.append(_summary("1xBet live", matches, diagnostics))
    rows.append(
        _first_page(
            "1xBet prematch",
            rewrite_origin(ONEXBET_PREMATCH, choose_origin(ONEXBET_ORIGINS)),
            parse_onexbet,
            "PREMATCH",
            "football VZip page, not every championship",
        )
    )

    matches, diagnostics = bet22_poll((BET22_LIVE,) + BET22_LIVE_EXTRA, "LIVE")
    rows.append(_summary("22Bet live", matches, diagnostics))
    rows.append(
        _first_page(
            "22Bet prematch",
            rewrite_origin(BET22_PREMATCH, choose_origin(BET22_ORIGINS)),
            parse_bet22,
            "PREMATCH",
            "football VZip page, not every championship",
        )
    )
    return rows


def main() -> int:
    _print_report(collect())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

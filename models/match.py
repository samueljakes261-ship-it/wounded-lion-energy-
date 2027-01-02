from dataclasses import dataclass
from datetime import datetime
from typing import Optional


@dataclass
class MatchOdds:
    """
    Represents one betting market from one bookmaker.
    """

    bookmaker: str
    competition: str
    sport: str
    market: str

    home_team: str
    away_team: str

    home_odds: float
    draw_odds: float
    away_odds: float

    start_time: datetime
    collected_at: datetime

    # Exchange semantics (Orbit, etc.). None means "ordinary fixed-odds
    # bookmaker" (OnWin, BetKanyon) -- there is no BACK/LAY distinction
    # for those, so this field is simply absent/None for them. Exchange
    # sources MUST set this to "BACK" or "LAY" explicitly; a LAY price
    # is NOT a normal bookmaker price and must never be treated as one
    # (see engine/best_odds_selector.py and engine/back_lay_detector.py).
    side: Optional[str] = None

    # live | prematch -- default "live" so existing adapters are
    # unchanged. Prematch feeds set this explicitly so a live event
    # and a prematch event with the same team names can never collapse
    # into one opportunity.
    feed_type: str = "live"

    # BetKanyon prematch tournament/competition id this event came
    # from. Unused (None) for live feeds and for Orbit.
    tournament_id: Optional[str] = None

    # Totals line for Over/Under markets (e.g. 2.5). None for 1X2.
    # For over_under records, home_odds carries OVER and away_odds
    # carries UNDER; draw_odds is unused and must not enter 1X2 math.
    line: Optional[float] = None

    # Bookmaker market lifecycle, when the feed actually sends one.
    # None means the feed did not say — that is not treated as finished.
    event_status: Optional[str] = None
    in_play: Optional[bool] = None
    event_id: Optional[str] = None

    # Onwin's own outcome updatedAt, copied through unchanged. None means
    # the source did not send one. This is never the collector clock.
    source_home_updated_at: Optional[int] = None
    source_draw_updated_at: Optional[int] = None
    source_away_updated_at: Optional[int] = None
    home_price_accepted_at: Optional[datetime] = None
    draw_price_accepted_at: Optional[datetime] = None
    away_price_accepted_at: Optional[datetime] = None
    catalogue_generation: Optional[int] = None

    def __str__(self):
        side_label = f" [{self.side}]" if self.side else ""
        return (
            f"\nBookmaker : {self.bookmaker}{side_label}\n"
            f"Competition : {self.competition}\n"
            f"Sport : {self.sport}\n"
            f"Market : {self.market}\n"
            f"Match : {self.home_team} vs {self.away_team}\n"
            f"Odds : {self.home_odds} | {self.draw_odds} | {self.away_odds}\n"
            f"Start : {self.start_time}\n"
            f"Collected : {self.collected_at}"
        )
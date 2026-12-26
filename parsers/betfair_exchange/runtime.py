"""Process-wide live and prematch exchange lanes.

Imported by the engine under names that do not start the separate
valuebets poller.
"""

from __future__ import annotations

from parsers.betfair_exchange.constants import enabled
from parsers.betfair_exchange.worker import ExchangeWorker

_live: ExchangeWorker | None = None
_prematch: ExchangeWorker | None = None


def start_live_lane() -> None:
    global _live
    if not enabled():
        return
    if _live is None:
        _live = ExchangeWorker("LIVE")
    _live.start()


def start_prematch_lane() -> None:
    global _prematch
    if not enabled():
        return
    if _prematch is None:
        _prematch = ExchangeWorker("PREMATCH")
    _prematch.start()


def stop_lanes() -> None:
    global _live, _prematch
    if _live is not None:
        _live.stop()
        _live = None
    if _prematch is not None:
        _prematch.stop()
        _prematch = None
    from parsers.betfair_exchange.chrome_session import stop_shared_chrome
    from parsers.betfair_exchange.fetch import reset_engine_transport

    stop_shared_chrome()
    reset_engine_transport()


def live_quotes():
    if _live is None:
        return []
    try:
        return _live.get_matches()
    except Exception:
        return []


def prematch_quotes():
    if _prematch is None:
        return []
    try:
        return _prematch.get_matches()
    except Exception:
        return []


def prematch_running() -> bool:
    return _prematch is not None


def lane_status(worker: ExchangeWorker | None) -> dict:
    if worker is None:
        return {
            "status": "stopped",
            "error": None,
            "last_update_at": None,
            "event_count": 0,
            "markets_discovered": 0,
            "markets_parsed": 0,
            "published": 0,
            "delayed": False,
            "currency": None,
            "session": "stopped",
        }
    return worker.get_status()


def live_status() -> dict:
    return lane_status(_live)


def prematch_status() -> dict:
    return lane_status(_prematch)

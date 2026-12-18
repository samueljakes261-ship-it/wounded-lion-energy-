"""Orbit connection view, shared by the live and prematch workers.

A fresh SockJS heartbeat means the socket is up. It does not mean the
prices are fresh. Each feed passes its own odds window.
"""


HEARTBEAT_FRESH_SECONDS = 15.0


def reconnect_delay(backoff_seconds: float, unit_random: float) -> float:
    """Exponential backoff with jitter. `unit_random` is in [0, 1]."""
    spread = 0.5 + (max(0.0, min(1.0, unit_random)) * 1.0)
    return max(0.0, float(backoff_seconds)) * spread


def badge_override(status: dict, now: float, *, odds_limit: float, quiet_window: float) -> str | None:
    """Override the shared collector badge for one Orbit feed.

    Heartbeats prove the socket. Odds age proves the book. A quiet but
    connected stretch is RECOVERING, not a hard failure. Odds older than
    the quiet window, or a dead socket, are left to the shared classifier
    (which reports DEGRADED once the odds age is past the feed limit).
    """
    raw = str(status.get("status") or "")
    if raw in {"stopped", "error", "starting"}:
        return None
    odds_at = status.get("last_update_at")
    heartbeat_at = status.get("last_heartbeat_at")
    if odds_at is None or heartbeat_at is None:
        return None
    odds_age = now - float(odds_at)
    heartbeat_age = now - float(heartbeat_at)
    if heartbeat_age > HEARTBEAT_FRESH_SECONDS:
        return None
    if odds_age <= odds_limit:
        return None
    if odds_age <= quiet_window:
        return "RECOVERING"
    return "DEGRADED"

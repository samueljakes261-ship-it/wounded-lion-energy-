"""
Persistent Orbit Exchange acquisition worker.

Unlike OnWin/BetKanyon, Orbit needs no browser at all: REST for the
market catalogue, then one persistent WebSocket (parsers/orbit/client.py)
that pushes price-update frames continuously and independently per
market -- genuinely event-driven, not a fixed-interval poll. So this
worker runs as a plain asyncio.Task on the SAME event loop as
run_engine.py's main loop (see collector.start_workers()), not a
separate thread/process like BetKanyon/OnWin needed for their
Playwright sessions.
"""

import asyncio
import random
import threading
import time
from datetime import datetime

from engine.collector_health import (
    DEGRADE_AFTER_CONSECUTIVE_FAILURES,
    INPLACE_RETRY_PAUSE_SECONDS,
    MAX_INPLACE_RETRIES,
    is_connection_dead_error,
)
from parsers.orbit.feed import OrbitFeed
from parsers.orbit.health import reconnect_delay
from parsers.orbit.thread_loop import OrbitWorkerThread


INITIAL_BACKOFF_SECONDS = 3
MAX_BACKOFF_SECONDS = 60

# Odds-freshness (distinct from socket liveness). Derived from the
# existing collector stale bar (collector.MAX_ODDS_AGE_SECONDS default
# 30s) and from live observation that a healthy Orbit book ticks far
# more often than that across ~200 subscribed markets. A warning fires
# earlier so a quiet stretch is visible before the feed is marked
# unhealthy. Neither threshold reconnects the websocket by itself --
# only socket silence / close does that.
ODDS_STALE_WARN_SECONDS = 12.0
ODDS_UNHEALTHY_SECONDS = 30.0
HEALTH_LOG_SECONDS = 15.0
RESUBSCRIBE_COOLDOWN_SECONDS = 20.0
# Page fetch is 25s and the socket open is 20s. Past this, the connect
# itself is stuck and must be reported instead of left on "connecting".
CONNECT_BUDGET_SECONDS = 55.0
STUCK_CONNECT_SECONDS = 70.0


class OrbitWorker:
    """
    Owns exactly ONE persistent Orbit WebSocket session (via one
    long-lived OrbitFeed) and reacts to incoming frames as they
    arrive, forever, until stop().

    Interface intentionally mirrors parsers.betkanyon.worker.BetkanyonWorker
    (get_matches()/get_status()/start()/stop()) so collector.py can
    treat all three bookmaker workers uniformly.
    """

    def __init__(self):
        self._feed = None
        self._service = OrbitWorkerThread("orbit-worker")
        self._thread = None
        self._task = None
        self._watchdog = None
        self._stop_requested = False
        self._last_health_log_at = 0.0
        self._last_stale_warn_at = 0.0
        self._odds_unhealthy_logged = False
        self._degraded_logged_reason = None
        self._last_resubscribe_at = 0.0

        self._state = {
            "matches": [],
            "status": "starting",
            "error": None,
            "last_update_at": None,
            "last_attempt_at": None,
            "last_heartbeat_at": None,
            "frame_count": 0,
            "success_count": 0,
            "failed_count": 0,
            "consecutive_failures": 0,
            "consecutive_successes": 0,
            "reconnect_count": 0,
            "last_processing_ms": None,
            "avg_processing_ms": None,
            "market_count": 0,
            "back_count": 0,
            "lay_count": 0,
            "feed_healthy": False,
        }

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return

        print("[ORBIT] Starting persistent session...")

        self._stop_requested = False
        self._service.start(self._run)
        self._thread = self._service.thread
        self._task = self._service.task
        self._start_watchdog()

    def _start_watchdog(self):
        if self._watchdog is not None and self._watchdog.is_alive():
            return
        self._watchdog = threading.Thread(
            target=self._watch_stuck_connect,
            name="orbit-connect-watch",
            daemon=True,
        )
        self._watchdog.start()

    def _watch_stuck_connect(self):
        """A blocked handshake never reaches its own timeout.

        This thread does not touch the socket. It only records that
        connect has not returned, so the engine can publish the failure
        instead of leaving the badge on STARTING.
        """
        while not self._stop_requested:
            time.sleep(0.2)
            state = self._state
            if state.get("status") != "connecting":
                continue
            started = state.get("last_attempt_at")
            if not started or time.time() - started < STUCK_CONNECT_SECONDS:
                continue
            state["error"] = (
                f"connect exceeded {STUCK_CONNECT_SECONDS:.0f}s without a session"
            )
            state["consecutive_failures"] = max(
                int(state.get("consecutive_failures") or 0),
                DEGRADE_AFTER_CONSECUTIVE_FAILURES,
            )
            state["status"] = "error"

    async def stop(self, timeout=10):
        self._stop_requested = True
        await self._service.stop(timeout)
        self._state["status"] = "stopped"

    # ------------------------------------------------------------------
    # Reads (called from the collector/engine side)
    # ------------------------------------------------------------------

    def get_matches(self):
        return list(self._state["matches"])

    def get_status(self):
        return dict(self._state)

    # ------------------------------------------------------------------
    # Worker loop
    # ------------------------------------------------------------------

    async def _run(self):
        try:
            await self._run_loop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._state["status"] = "error"
            self._state["error"] = f"{type(exc).__name__}: {exc}"
            print(
                f"[ORBIT] Worker task crashed "
                f"({type(exc).__name__}: {exc}). Supervisor will restart it."
            )
        finally:
            feed = self._feed
            self._feed = None
            if feed is not None:
                try:
                    await feed.close()
                except Exception:
                    pass

    async def _run_loop(self):
        backoff = INITIAL_BACKOFF_SECONDS

        while not self._stop_requested:

            self._state["last_attempt_at"] = time.time()

            failure_during_connect = False

            try:
                if self._feed is None:
                    self._state["status"] = "connecting"

                    self._feed = OrbitFeed()

                    failure_during_connect = True
                    try:
                        market_count = await asyncio.wait_for(
                            self._feed.connect_and_subscribe(),
                            timeout=CONNECT_BUDGET_SECONDS,
                        )
                    except asyncio.TimeoutError as exc:
                        raise TimeoutError(
                            f"Orbit live connect exceeded {CONNECT_BUDGET_SECONDS:.0f}s"
                        ) from exc
                    failure_during_connect = False

                    self._state["market_count"] = market_count

                    print(
                        f"[ORBIT] Session established | "
                        f"subscribed to {market_count} live markets"
                    )
                    print("[ORBIT] Feed healthy")

                cycle_start = time.monotonic()

                matches = await self._feed.receive_next()

                elapsed_ms = (time.monotonic() - cycle_start) * 1000
                kind = getattr(self._feed, "last_frame_kind", "odds")

                if kind == "heartbeat":
                    self._note_heartbeat()
                    await self._maybe_lightweight_recovery()
                elif kind == "odds":
                    self._publish_success(matches, elapsed_ms)
                    backoff = INITIAL_BACKOFF_SECONDS
                else:
                    self._note_activity()
                    await self._maybe_lightweight_recovery()

                self._maybe_log_health()

                await asyncio.sleep(0)

            except asyncio.CancelledError:
                raise

            except Exception as exc:
                consecutive_failures = self._publish_failure(exc)

                # TimeoutError here means SOCKET_SILENCE_SECONDS with
                # no frames at all (heartbeats included). That is a
                # dead socket, not "prices were quiet".
                must_reconnect = (
                    failure_during_connect
                    or is_connection_dead_error(exc)
                    or consecutive_failures >= MAX_INPLACE_RETRIES
                )

                if must_reconnect:
                    self._state["status"] = "reconnecting"
                    self._state["reconnect_count"] += 1
                    self._state["feed_healthy"] = False

                    print(
                        f"[ORBIT] ERROR: Feed recovery needed "
                        f"({type(exc).__name__}: {exc})"
                    )
                    print(
                        f"[ORBIT] Recreating Orbit session in {backoff}s..."
                    )

                    if self._feed is not None:
                        try:
                            await self._feed.close()
                        except Exception:
                            pass
                        self._feed = None

                    try:
                        await asyncio.sleep(reconnect_delay(backoff, random.random()))
                    except asyncio.CancelledError:
                        raise

                    backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
                    print("[ORBIT] Attempting recovery...")
                else:
                    print(
                        f"[ORBIT] Transient error "
                        f"({type(exc).__name__}: {exc}), retrying in "
                        f"place ({consecutive_failures}/{MAX_INPLACE_RETRIES})..."
                    )

                    try:
                        await asyncio.sleep(INPLACE_RETRY_PAUSE_SECONDS)
                    except asyncio.CancelledError:
                        raise

    def _note_heartbeat(self):
        now = time.time()
        self._state["last_heartbeat_at"] = now
        self._state["last_attempt_at"] = now
        self._state["frame_count"] += 1
        self._state["error"] = None
        if self._state["status"] == "connecting":
            self._state["status"] = "running"
        self._refresh_odds_health()

    def _note_activity(self):
        self._state["last_attempt_at"] = time.time()
        self._state["frame_count"] += 1
        self._refresh_odds_health()

    def _publish_success(self, new_matches, elapsed_ms):
        state = self._state

        state["status"] = "running"
        state["error"] = None
        state["last_update_at"] = time.time()
        state["frame_count"] += 1
        state["success_count"] += 1
        state["consecutive_failures"] = 0
        state["consecutive_successes"] += 1
        state["last_processing_ms"] = elapsed_ms

        prev_avg = state["avg_processing_ms"]
        n = state["success_count"]
        state["avg_processing_ms"] = (
            elapsed_ms if prev_avg is None
            else prev_avg + (elapsed_ms - prev_avg) / n
        )

        if self._feed is not None:
            all_matches = self._feed.get_match_odds()
            state["matches"] = all_matches
            state["back_count"] = sum(
                1 for m in all_matches if m.side == "BACK"
            )
            state["lay_count"] = sum(
                1 for m in all_matches if m.side == "LAY"
            )

        if state["success_count"] == 1:
            print("[ORBIT] Feed response received")

        recovered = self._odds_unhealthy_logged
        self._refresh_odds_health()
        if recovered and state["feed_healthy"]:
            print("[ORBIT] Feed recovered")
            self._odds_unhealthy_logged = False
            self._degraded_logged_reason = None

    def _refresh_odds_health(self):
        last = self._state.get("last_update_at")
        if last is None:
            self._state["feed_healthy"] = False
            return

        age = time.time() - last
        now_mono = time.monotonic()

        if age >= ODDS_UNHEALTHY_SECONDS:
            self._state["feed_healthy"] = False
            if not self._odds_unhealthy_logged:
                print(
                    f"[ORBIT] WARNING: No valid feed update for {age:.1f}s"
                )
                print("[ORBIT] Feed marked unhealthy")
                self._odds_unhealthy_logged = True
                self._log_degraded("odds_stale")
            return

        self._state["feed_healthy"] = True

        if age >= ODDS_STALE_WARN_SECONDS:
            if now_mono - self._last_stale_warn_at >= ODDS_STALE_WARN_SECONDS:
                print(
                    f"[ORBIT] WARNING: No valid feed update for {age:.1f}s"
                )
                self._last_stale_warn_at = now_mono

    async def _maybe_lightweight_recovery(self):
        """
        Heartbeats still flowing but the book is past the unhealthy
        odds age: resubscribe on the SAME websocket. Do not open a
        second session. A shorter quiet stretch only logs a warning.
        """
        if self._feed is None or not hasattr(self._feed, "resubscribe_all"):
            return

        last_odds = self._state.get("last_update_at")
        last_hb = self._state.get("last_heartbeat_at")
        if last_odds is None or last_hb is None:
            return
        # A warning at ODDS_STALE_WARN_SECONDS is only a log. Resubscribing
        # on that shorter window replaced a quiet but healthy book every
        # cooldown and made "last odds" sit just under the unhealthy bar.
        if time.time() - last_odds < ODDS_UNHEALTHY_SECONDS:
            return
        if time.time() - last_hb > 15:
            return

        now = time.monotonic()
        if now - self._last_resubscribe_at < RESUBSCRIBE_COOLDOWN_SECONDS:
            return

        self._last_resubscribe_at = now
        print("[ORBIT] Attempting recovery...")
        try:
            n = await self._feed.resubscribe_all()
            print(
                f"[ORBIT] Resubscribed {n} markets on existing session"
            )
        except Exception as exc:
            print(
                f"[ORBIT] ERROR: Page recovery failed "
                f"({type(exc).__name__}: {exc})"
            )
            raise

    def _log_degraded(self, reason: str, extra: str = ""):
        """
        One structured line when Orbit becomes untrustworthy.

        Never logs cookies, CSRF, URLs with query strings, or frame
        bodies -- only counters and ages already held in worker state.
        """
        if self._degraded_logged_reason == reason:
            return
        self._degraded_logged_reason = reason

        now = time.time()
        last_odds = self._state.get("last_update_at")
        last_hb = self._state.get("last_heartbeat_at")
        last_attempt = self._state.get("last_attempt_at")
        feed_diag = {}
        if self._feed is not None and hasattr(self._feed, "diagnostics"):
            try:
                feed_diag = self._feed.diagnostics()
            except Exception:
                feed_diag = {}

        print(
            "[ORBIT] ORBIT_DEGRADED "
            f"reason={reason} "
            f"last_odds_age={None if last_odds is None else round(now - last_odds, 1)} "
            f"last_heartbeat_age={None if last_hb is None else round(now - last_hb, 1)} "
            f"last_attempt_age={None if last_attempt is None else round(now - last_attempt, 1)} "
            f"socket_connected={feed_diag.get('socket_connected')} "
            f"socket_age={feed_diag.get('socket_age')} "
            f"markets_seen={feed_diag.get('markets_with_odds', self._state.get('market_count'))} "
            f"full_snapshots={feed_diag.get('full_snapshots')} "
            f"deltas={feed_diag.get('deltas')} "
            f"skipped_frames={feed_diag.get('skipped_frames')} "
            f"valid_ladders BACK={self._state.get('back_count')} "
            f"LAY={self._state.get('lay_count')} "
            f"{extra}".rstrip()
        )

    def _maybe_log_health(self):
        now = time.monotonic()
        if now - self._last_health_log_at < HEALTH_LOG_SECONDS:
            return
        self._last_health_log_at = now

        last = self._state.get("last_update_at")
        if last is None:
            age_label = "n/a"
        else:
            age_label = f"{time.time() - last:.1f}s ago"

        healthy = "healthy" if self._state.get("feed_healthy") else "unhealthy"
        hb = self._state.get("last_heartbeat_at")
        hb_label = f"{time.time() - hb:.1f}s ago" if hb else "n/a"
        print(
            f"[ORBIT] {datetime.now().strftime('%H:%M:%S')} | "
            f"feed {healthy} | last odds {age_label} | "
            f"last heartbeat {hb_label} | "
            f"markets={self._state.get('market_count', 0)} "
            f"BACK={self._state.get('back_count', 0)} "
            f"LAY={self._state.get('lay_count', 0)}"
        )

    def _publish_failure(self, exc) -> int:
        """
        Records one failed cycle and returns the new consecutive
        failure count.

        Deliberately does NOT set status="reconnecting" here -- only
        true once the caller actually decides to reconnect.
        """
        state = self._state
        state["error"] = f"{type(exc).__name__}: {exc}"
        state["frame_count"] += 1
        state["failed_count"] += 1
        state["consecutive_successes"] = 0
        state["consecutive_failures"] += 1
        if state["consecutive_failures"] >= DEGRADE_AFTER_CONSECUTIVE_FAILURES:
            self._log_degraded(
                "consecutive_failures",
                extra=f"error={state['error']}",
            )
        return state["consecutive_failures"]

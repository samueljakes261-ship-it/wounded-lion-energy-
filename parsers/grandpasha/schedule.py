"""Two loops that do not share a lock.

Each lane has its own gate. A cycle that is still running when the
next interval arrives is skipped and logged. The other lane is not
waited on.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def log(lane: str, message: str) -> str:
    line = f"{stamp()} [GRANDPASHA {lane}] {message}"
    print(line, flush=True)
    return line


class Lane:
    def __init__(self, name: str, interval: float, work, on_stop=None):
        self.name = name
        self.interval = interval
        self.work = work
        self.on_stop = on_stop
        self._gate = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name=f"grandpasha-{self.name.lower()}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    @property
    def thread(self):
        return self._thread

    def try_cycle(self) -> str:
        """Run one cycle, or log a skip when this lane is already in a cycle."""
        if not self._gate.acquire(blocking=False):
            log(self.name, "skip cycle already running")
            return "skipped"
        started = time.monotonic()
        log(self.name, "cycle start")
        outcome = "ok"
        try:
            self.work()
        except Exception as exc:
            outcome = "error"
            log(self.name, f"cycle error {type(exc).__name__}: {exc}")
        finally:
            elapsed = time.monotonic() - started
            self._gate.release()
        log(self.name, f"cycle end duration_ms={int(elapsed * 1000)} outcome={outcome}")
        if elapsed > self.interval:
            missed = int(elapsed // self.interval)
            log(
                self.name,
                f"overran interval by {elapsed - self.interval:.3f}s; "
                f"skipped {missed} scheduled cycle(s); no backlog queued",
            )
            return "overran"
        return outcome

    def _loop(self) -> None:
        try:
            while not self._stop.is_set():
                started = time.monotonic()
                self.try_cycle()
                remaining = self.interval - (time.monotonic() - started)
                if remaining > 0 and self._stop.wait(remaining):
                    return
        finally:
            if self.on_stop is not None:
                try:
                    self.on_stop()
                except Exception as exc:
                    log(self.name, f"browser close failed ({type(exc).__name__})")

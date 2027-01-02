"""Run one Orbit worker off the engine event loop.

Live and prematch both used to be tasks on the engine loop. Catalogue
fetches and the socket handshake then shared that loop with matching.
A blocking connect stalled the loop, so timeouts never fired, status
stopped being written, and both badges stayed at connecting/STARTING.
"""

import asyncio
import threading


class OrbitWorkerThread:
    def __init__(self, name: str):
        self.name = name
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._ready = threading.Event()
        self._runner = None

    @property
    def thread(self):
        return self._thread

    @property
    def task(self):
        return self._task

    def start(self, runner):
        if self._thread is not None and self._thread.is_alive():
            return
        self._runner = runner
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._main,
            name=self.name,
            daemon=True,
        )
        self._thread.start()
        self._ready.wait(timeout=5)

    def _main(self):
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        self._task = loop.create_task(self._runner(), name=self.name)
        self._ready.set()
        try:
            loop.run_until_complete(self._task)
        except asyncio.CancelledError:
            pass
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()
            self._loop = None

    async def stop(self, timeout: float = 10):
        loop = self._loop
        task = self._task
        if (
            loop is not None
            and task is not None
            and loop.is_running()
            and not task.done()
        ):
            loop.call_soon_threadsafe(task.cancel)
        thread = self._thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            await asyncio.to_thread(thread.join, timeout)

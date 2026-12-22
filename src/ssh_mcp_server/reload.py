"""Single stable-content worker driven by native hints and bounded rescans."""

import asyncio
import hashlib
import os
import stat
import time

from .config import parse_inventory
from .errors import StartupError, safe_diagnostic
from .inventory import InventoryRegistry
from .inventory_watch import WatchHint, make_directory_watcher, _local
from .models import InventoryBootstrap
from .operations import _settle

NATIVE_TICK_S = 0.05
RESCAN_INTERVAL_S = 2.0
DEBOUNCE_S = 0.2
MAX_DEBOUNCE_S = 1.0
STABLE_SAMPLE_GAP_S = 0.5
REBUILD_RETRY_S = 0.5
REBUILD_WINDOW_S = 10.0
RESOURCE_RETRY_S = 5.0
DIAGNOSTIC_INTERVAL_S = 60.0


def _sample(path) -> bytes:
    """Reopen the fixed path; verify regular-file identity around the read."""
    def identity(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                info.st_mtime_ns)
    try:
        before = path.stat()
        if not stat.S_ISREG(before.st_mode):
            raise StartupError("CONFIG_READ_FAILED")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            raw = stream.read()
            after = os.fstat(stream.fileno())
        final = path.stat()
        if (identity(before) != identity(opened) or identity(opened) != identity(after)
                or identity(after) != identity(final) or len(raw) != final.st_size
                # CPython Windows stat/fstat differ in ctime semantics; compare
                # ctime within each API, never creation time against change time.
                or before.st_ctime_ns != final.st_ctime_ns
                or opened.st_ctime_ns != after.st_ctime_ns):
            raise StartupError("INVENTORY_UNSTABLE")
        return raw
    except (OSError, ValueError):
        raise StartupError("CONFIG_READ_FAILED") from None


class InventoryReloader:
    """Own two bounded tasks, finite local work and a single native adapter."""

    def __init__(self, bootstrap: InventoryBootstrap, registry: InventoryRegistry,
                 *, watcher_factory=make_directory_watcher) -> None:
        self.bootstrap, self.registry = bootstrap, registry
        self._factory = watcher_factory
        self.watcher = None
        self.state = "new"
        self.watch_epoch = 0
        self._stopping = False
        self.shutdown_deadline: float | None = None
        self._event = asyncio.Event()
        self._first_hint = self._last_hint = None
        self.hint_seq = 0
        self._pump_task = self._worker_task = self._close_task = None
        self._closed = False
        self.close_complete = None
        self._accepted_digest = bootstrap.source_digest
        self._checked_digest = None
        self._retry_at = 0.0
        self._last_error = None
        self._last_diagnostic = float("-inf")

    def _hint(self) -> None:
        if self._stopping:
            return
        now = time.monotonic()
        if self._first_hint is None:
            self._first_hint = now
        self._last_hint = now
        self.hint_seq += 1
        self._event.set()

    def _valid_epoch(self, epoch: int) -> bool:
        return not self._stopping and self.state == "active" and self.watch_epoch == epoch

    async def _work(self, epoch: int, function, *args):
        """Seal queued, not-yet-started local work when stop/epoch invalidates it."""
        def guarded():
            return function(*args) if self._valid_epoch(epoch) else None
        return await _local(guarded)

    def _task_done(self, task) -> None:
        if self._stopping:
            return
        if not task.cancelled():
            task.exception()
        # A task ending unexpectedly, even without an exception, disables reload.
        self.state = "degraded"
        self.watch_epoch += 1
        self._stopping = True
        if self.watcher is not None:
            self.watcher.begin_stopping()
        self._event.set()
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(
                time.monotonic() + 1, StartupError("WATCH_DEGRADED")))

    async def start(self) -> str:
        if self.state != "new":
            return self.state
        try:
            self.watcher = self._factory(self.bootstrap.source)
            self.watcher.start()
            if not await self.watcher.check_identity():
                raise StartupError("WATCH_UNAVAILABLE")
        except Exception:
            self.state = "degraded"
            if self.watcher is not None:
                self.close_complete = await self.watcher.aclose(time.monotonic() + 1)
            code = "WATCH_SHUTDOWN_INCOMPLETE" if self.close_complete is False else "WATCH_UNAVAILABLE"
            if self.close_complete is False:
                safe_diagnostic(StartupError(code).format())
            await self.registry.record("watch_degraded", error=StartupError(code))
            return "degraded"
        self.state = "active"
        self.watch_epoch += 1
        self._hint()  # Registration precedes rescan: prepare->watch changes cannot be lost.
        self._pump_task = asyncio.create_task(self._pump(), name="inventory-native-pump")
        self._worker_task = asyncio.create_task(self._worker(), name="inventory-candidate-worker")
        for task in (self._pump_task, self._worker_task):
            task.add_done_callback(self._task_done)
        return "active"

    async def _recover(self) -> bool:
        self.state = "recovering"
        self.watch_epoch += 1
        end = time.monotonic() + REBUILD_WINDOW_S
        self.watcher.begin_stopping()
        complete, cancelled = await _settle(asyncio.create_task(
            self.watcher.aclose(min(end, time.monotonic() + 1))))
        if cancelled:
            raise asyncio.CancelledError
        if not complete:
            self.close_complete = False
            raise StartupError("WATCH_SHUTDOWN_INCOMPLETE")
        while not self._stopping and time.monotonic() < end:
            candidate = None
            try:
                candidate = self._factory(self.bootstrap.source)
                candidate.start()
                if self._stopping:
                    await candidate.aclose(end)
                    return False
                self.watcher = candidate
                self.state = "active"
                self.watch_epoch += 1
                self._hint()
                await self.registry.record("watch_recovered")
                return True
            except (OSError, StartupError) as error:
                if candidate is not None:
                    complete = await candidate.aclose(min(end, time.monotonic() + 1))
                    if not complete:
                        self.watcher = candidate
                        self.close_complete = False
                        raise StartupError("WATCH_SHUTDOWN_INCOMPLETE") from None
                # Missing paths may recover; permission/unsupported failures do not.
                if isinstance(error, PermissionError):
                    break
            await asyncio.sleep(min(REBUILD_RETRY_S, max(0, end - time.monotonic())))
        if not self._stopping:
            raise StartupError("WATCH_DEGRADED")
        return False

    async def _pump(self) -> None:
        identity_at = time.monotonic() + RESCAN_INTERVAL_S
        while not self._stopping:
            hint = self.watcher.poll_nowait()
            now = time.monotonic()
            rebuild = hint == WatchHint.REBUILD or self.watcher.needs_rebuild
            if now >= identity_at or hint == WatchHint.RESCAN:
                rebuild |= not await self.watcher.check_identity()
                identity_at = time.monotonic() + RESCAN_INTERVAL_S
            if self._stopping:
                return
            if rebuild:
                if not await self._recover():
                    return
                identity_at = time.monotonic() + RESCAN_INTERVAL_S
            elif hint != WatchHint.NONE:
                self._hint()
            await asyncio.sleep(NATIVE_TICK_S)

    async def _reject(self, error: StartupError, digest: bytes | None) -> None:
        now = time.monotonic()
        key = (digest, error.code, error.location)
        if key != self._last_error or now - self._last_diagnostic >= DIAGNOSTIC_INTERVAL_S:
            self._last_error, self._last_diagnostic = key, now
            await self.registry.record("rejected", error=error)

    async def _worker(self) -> None:
        previous = None
        previous_at = 0.0
        previous_epoch = -1
        stable_at = None
        rescan_at = time.monotonic() + RESCAN_INTERVAL_S
        while not self._stopping:
            now = time.monotonic()
            due = rescan_at
            if self._first_hint is not None:
                due = min(due, self._last_hint + DEBOUNCE_S,
                          self._first_hint + MAX_DEBOUNCE_S)
            if stable_at is not None:
                due = min(due, stable_at)
            if now < due:
                self._event.clear()
                try:
                    async with asyncio.timeout_at(due):
                        await self._event.wait()
                except TimeoutError:
                    pass
                continue
            self._event.clear()
            self._first_hint = self._last_hint = None
            rescan_at = now + RESCAN_INTERVAL_S
            stable_at = None
            epoch = self.watch_epoch
            if not self._valid_epoch(epoch):
                previous = None
                continue
            raw = None
            try:
                raw = await self._work(epoch, _sample, self.bootstrap.source.path)
                sampled_at = time.monotonic()
                if not self._valid_epoch(epoch):
                    previous = None
                    continue
                digest = hashlib.sha256(raw).digest()
                if digest == self._accepted_digest:
                    previous = None
                    continue
                if digest == self._checked_digest and sampled_at < self._retry_at:
                    previous = None
                    continue
                if previous != raw or previous_epoch != epoch:
                    previous, previous_at, previous_epoch = raw, sampled_at, epoch
                    stable_at = sampled_at + STABLE_SAMPLE_GAP_S
                    continue
                if sampled_at - previous_at < STABLE_SAMPLE_GAP_S:
                    stable_at = previous_at + STABLE_SAMPLE_GAP_S
                    continue
                candidate = await self._work(epoch, parse_inventory, raw, self.bootstrap.source,
                                             self.bootstrap.environment, self.bootstrap.switch_templates)
                if not self._valid_epoch(epoch):
                    previous = None
                    continue
                prepared = await self.registry.sessions.prepare_inventory(candidate)
                if not self._valid_epoch(epoch):
                    previous = None
                    continue
                final = await self._work(epoch, _sample, self.bootstrap.source.path)
                if final != raw or not self._valid_epoch(epoch):
                    previous = None
                    self._hint()
                    continue
                await self.registry.publish(candidate, prepared,
                    publication_guard=lambda: self._valid_epoch(epoch))
                if self._valid_epoch(epoch) and candidate == self.registry._accepted_candidate:
                    self._accepted_digest = digest
                    self._checked_digest = None
                    self._last_error = None
                previous = None
            except StartupError as error:
                digest = hashlib.sha256(raw).digest() if raw is not None else None
                self._checked_digest = digest
                retryable = error.code in {"KEY_LOAD_FAILED", "CONFIG_READ_FAILED", "INVENTORY_UNSTABLE"}
                self._retry_at = time.monotonic() + RESOURCE_RETRY_S if retryable else float("inf")
                previous = None
                await self._reject(error, digest)

    def begin_stopping(self, deadline: float | None = None) -> None:
        if self.shutdown_deadline is None and deadline is not None:
            self.shutdown_deadline = deadline
        if self.watcher is not None:
            self.watcher.shutdown_deadline = self.shutdown_deadline
        if not self._stopping:
            self._stopping = True
            self.state = "stopping"
            self.watch_epoch += 1
            if self.watcher is not None:
                self.watcher.begin_stopping()
            self._event.set()

    async def aclose(self, deadline: float) -> bool:
        self.begin_stopping(deadline)
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(self.shutdown_deadline))
        result, cancelled = await _settle(self._close_task)
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def _close(self, deadline: float, error: StartupError | None = None) -> bool:
        # Join the pump before closing native resources. Finite local workers are
        # settled by _local; cancellation of an await never abandons a thread.
        tasks = [task for task in (self._pump_task, self._worker_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, StartupError):
                    error = result
        complete = True if self.close_complete is None else self.close_complete
        if self.watcher is not None:
            complete &= await self.watcher.aclose(deadline)
        self.close_complete = complete
        if not complete:
            error = StartupError("WATCH_SHUTDOWN_INCOMPLETE")
            safe_diagnostic(error.format())
        if error is not None:
            await self.registry.record("watch_degraded", error=error)
        self._closed = True
        if self.state != "degraded":
            self.state = "closed"
        return complete

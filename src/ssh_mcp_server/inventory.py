"""Atomic immutable inventory publication and operation reservations."""

import asyncio
from datetime import UTC, datetime
from typing import Callable

from .audit import JsonlAuditSink
from .catalog import Catalog
from .errors import OperationError, StartupError, safe_diagnostic
from .models import InventoryCandidate, InventoryGeneration, OperationBinding, ReloadRecord
from .operations import _settle
from .ssh import PreparedInventory, SessionManager


class InventoryRegistry:
    """Coordinate one catalog pointer, revision pool and redaction barrier."""

    def __init__(self, initial: InventoryCandidate, sessions: SessionManager,
                 sink: JsonlAuditSink) -> None:
        self.sessions, self.sink = sessions, sink
        self._accepted_candidate = initial
        self._current = InventoryGeneration(1, Catalog(initial.nodes), sessions.revisions,
                                            initial.group_names)
        self._stopping = False

    @property
    def current(self) -> InventoryGeneration:
        return self._current

    async def admit(self, node_name: str | None) -> OperationBinding:
        """Reserve exactly one generation before started or business queueing."""
        async with self.sessions._lock:
            if self._stopping or self.sessions._stopping:
                raise OperationError("SERVICE_STOPPING")
            return self.sessions.hold_binding(self._current, node_name)

    async def release(self, binding: OperationBinding) -> None:
        await self.sessions.release_binding(binding)

    def begin_stopping(self) -> None:
        self._stopping = True

    async def publish(self, candidate: InventoryCandidate, prepared: PreparedInventory,
                      *, publication_guard: Callable[[], bool] | None = None) -> bool:
        """Internal automatic-worker transaction; not a configuration control API."""
        catalog = Catalog(candidate.nodes)
        async with self.sink.redaction_barrier():
            # Prepare inside the barrier so concurrent internal publishers cannot
            # discard a previously installed extension. No I/O or awaits here.
            redaction = self.sink.redactor.prepare_extension(candidate.known_secrets)
            async with self.sessions._lock:
                if (self._stopping or self.sessions._stopping or not self.sink.available
                        or (publication_guard is not None and not publication_guard())):
                    return False
                if candidate == self._accepted_candidate:
                    return False
                if tuple(node for node, _, _ in prepared.nodes) != candidate.nodes:
                    raise StartupError("CREDENTIALS_INVALID")
                plan = self.sessions.plan_inventory(prepared)
                old = self._current
                new = InventoryGeneration(old.number + 1, catalog, plan.revisions,
                                          candidate.group_names)
                self.sink.redactor.install_extension(redaction)
                self.sessions.install_inventory(plan)
                self._accepted_candidate = candidate
                self._current = new
                self.sessions.drain_inventory()
        # Audit failure does not roll back or replay the committed publication.
        await self.record("published", old=old.number)
        return True

    async def record(self, result: str, *, old: int | None = None,
                     error: StartupError | None = None) -> None:
        """Emit fixed categories/counts, never source names, paths or digests."""
        generation = self._current
        record = ReloadRecord(
            datetime.now(UTC).isoformat(), result,
            generation.number if old is None else old, generation.number,
            len(generation.catalog._nodes), len(generation.group_names),
            error.code if error else None, error.location if error else (),
        )
        try:
            _, cancelled = await _settle(asyncio.create_task(self.sink.append(record)))
            if cancelled:
                raise asyncio.CancelledError
        except Exception:
            safe_diagnostic("Inventory 审计失败；后续操作已停止，请修复后重启。")

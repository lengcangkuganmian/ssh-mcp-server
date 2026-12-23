"""Shared operation admission, auditing and stable result construction."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
import time
from typing import Awaitable, Callable, Generic, TypeVar, TYPE_CHECKING

if TYPE_CHECKING:
    from .inventory import InventoryRegistry
    from .reload import InventoryReloader
from uuid import uuid4

import anyio

from ssh_mcp_server.errors import OperationError, public_message, safe_diagnostic
from ssh_mcp_server.models import (
    OperationContext, OperationRecord, PublicError, ToolResult,
)
from ssh_mcp_server.ports import AuditSink

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class OperationOutcome(Generic[T]):
    """Actual business data and optional stable failure category."""

    data: T | None = None
    error_code: str | None = None
    exit_code: int | None = None
    partial: bool | None = None

    @property
    def ok(self) -> bool:
        return self.error_code is None


async def _settle(task: asyncio.Task[T]) -> tuple[T, bool]:
    """Defer cancellation until a local cleanup or audit action has settled."""
    cancelled = False
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        return task.result(), cancelled


class OperationRunner:
    """Own operation admission, cleanup, completion and shutdown registration."""

    def __init__(self, sink: AuditSink, *, sessions=None,
                 registry: "InventoryRegistry | None" = None,
                 reloader: "InventoryReloader | None" = None) -> None:
        self.sink = sink
        self.sessions = sessions
        self.registry, self.reloader = registry, reloader
        self.shutdown_deadline: float | None = None
        self._stopping = False
        self._active: set[asyncio.Task[object]] = set()
        self._admissions = {}

    def begin_stopping(self, deadline: float | None = None) -> None:
        """Reject new calls and retain one shutdown budget for all resources."""
        self._stopping = True
        if self.shutdown_deadline is None and deadline is not None:
            self.shutdown_deadline = deadline
        if self.registry is not None:
            self.registry.begin_stopping()
        if self.reloader is not None:
            self.reloader.begin_stopping(self.shutdown_deadline)
        if self.sessions is not None:
            self.sessions.begin_stopping(self.shutdown_deadline)

    async def run(
        self, tool, operation, inputs, invoke, *, node_name=None, timeout_s=None,
        on_timeout=None, prepare=None, activate=None, finalize=None,
    ):
        """Reversible local admission precedes started; remote activation follows it."""
        operation_id = str(uuid4())
        if self._stopping:
            return self._result(False, operation_id, None, "SERVICE_STOPPING")
        if not self.sink.available:
            return self._result(False, operation_id, None, "AUDIT_UNAVAILABLE")
        now = time.monotonic()
        context = OperationContext(operation_id, datetime.now(UTC), now,
            now + timeout_s if timeout_s is not None else None, node_name,
            tool, operation, AsyncExitStack())
        owner = asyncio.current_task()
        admission = None
        pending = None
        self._active.add(owner)
        try:
            if prepare is not None:
                try:
                    admission = await prepare(context)
                except OperationError as error:
                    pending = OperationOutcome(error_code=error.code)
                except Exception:
                    pending = OperationOutcome(error_code="INTERNAL_ERROR")
            try:
                _, cancelled = await _settle(asyncio.create_task(
                    self.sink.append(self._record(context, "started", inputs=inputs))))
            except Exception:
                if finalize is not None:
                    await _settle(asyncio.create_task(finalize(context, admission, None)))
                return self._result(False, operation_id, None, "AUDIT_UNAVAILABLE")
            if cancelled:
                # Started was committed: completion still has exactly one owner.
                pending = OperationOutcome(error_code="OPERATION_CANCELLED")
            task = asyncio.create_task(self._finish_call(
                context, inputs, invoke, admission, pending, activate, finalize, on_timeout))
            self._active.add(task)
            self._admissions[task] = admission
            task.add_done_callback(lambda done: self._admissions.pop(done, None))
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            task.add_done_callback(self._active.discard)
            try:
                result = await asyncio.shield(task)
            except asyncio.CancelledError:
                if admission is not None and hasattr(admission, "request_stop"):
                    admission.request_stop("OPERATION_CANCELLED")
                elif not task.done():
                    task.cancel()
                raise
            if cancelled:
                raise asyncio.CancelledError
            return result
        except asyncio.CancelledError:
            if admission is not None and finalize is not None and 'task' not in locals():
                await _settle(asyncio.create_task(finalize(context, admission, None)))
            raise
        finally:
            self._active.discard(owner)

    async def _finish_call(self, context, inputs, invoke, admission, pending,
                           activate, finalize, on_timeout):
        outcome = pending
        cancelled = False
        try:
            if outcome is None:
                try:
                    # CommandService owns its own deadline and bounded cleanup. Its
                    # worker is never the outer MCP request or this audit owner.
                    if context.tool in {"execute_command", "set_switch_privilege"} and admission is not None and hasattr(admission, "request_stop"):
                        if activate is not None:
                            await activate(context, admission)
                        outcome = await invoke(context)
                    else:
                        async with asyncio.timeout_at(context.deadline_monotonic):
                            if activate is not None:
                                await activate(context, admission)
                            outcome = await invoke(context)
                    if not isinstance(outcome, OperationOutcome):
                        raise TypeError
                except OperationError as error:
                    outcome = (on_timeout(context) if error.code == "OPERATION_TIMEOUT" and on_timeout
                               else OperationOutcome(error_code=error.code))
                except TimeoutError:
                    outcome = (on_timeout(context) if on_timeout else OperationOutcome(
                        error_code="SESSION_CLOSE_FAILED" if context.tool == "close_session" else "OPERATION_TIMEOUT"))
                except asyncio.CancelledError:
                    cancelled = True
                    if admission is not None and hasattr(admission, "request_stop"):
                        admission.request_stop("OPERATION_CANCELLED")
                    outcome = OperationOutcome(error_code="SERVICE_STOPPING" if self._stopping else "OPERATION_CANCELLED")
                except Exception:
                    outcome = OperationOutcome(error_code="INTERNAL_ERROR")
            try:
                _, cleanup_cancelled = await _settle(asyncio.create_task(context.cleanup.aclose()))
                cancelled |= cleanup_cancelled
            except Exception:
                safe_diagnostic("操作资源清理失败。")
            try:
                result = self._result(outcome.ok, context.operation_id, outcome.data, outcome.error_code)
            except Exception:
                outcome = OperationOutcome(error_code="INTERNAL_ERROR")
                result = self._result(False, context.operation_id, None, "INTERNAL_ERROR")
            warning = False
            try:
                await _settle(asyncio.create_task(self.sink.append(self._record(
                    context, "finished", inputs=inputs,
                    duration_ms=max(0, int((time.monotonic() - context.started_monotonic) * 1000)),
                    success=outcome.ok, error_code=outcome.error_code,
                    exit_code=outcome.exit_code, partial=outcome.partial))))
            except Exception:
                warning = True
                safe_diagnostic("操作完成审计失败；后续操作已停止，请修复后重启。")
            return result.model_copy(update={"audit_warning": warning})
        finally:
            if finalize is not None:
                await _settle(asyncio.create_task(finalize(context, admission, outcome)))
            context.terminal = True

    async def aclose(self, deadline: float) -> None:
        """Drain registered calls, then cancel and await their finalizers."""
        self.begin_stopping(deadline)
        if self.reloader is not None:
            await self.reloader.aclose(self.shutdown_deadline)
        current = asyncio.current_task()
        active = tuple(
            task for task in self._active
            if task is not current and not task.done()
        )
        if not active:
            return
        _, pending = await asyncio.wait(
            active, timeout=max(0.0, deadline - time.monotonic()),
        )
        for task in pending:
            admission = self._admissions.get(task)
            if admission is not None and hasattr(admission, 'request_stop'):
                admission.request_stop('SERVICE_STOPPING')
            else:
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    @staticmethod
    def _record(
        context: OperationContext, event: str, *, inputs: dict[str, object],
        duration_ms: int | None = None, success: bool | None = None,
        error_code: str | None = None, exit_code: int | None = None,
        partial: bool | None = None,
    ) -> OperationRecord:
        return OperationRecord(
            event=event, operation_id=context.operation_id,
            started_at=context.started_at.isoformat(),
            recorded_at=datetime.now(UTC).isoformat(), node_name=context.node_name,
            tool=context.tool, operation=context.operation, inputs=inputs,
            duration_ms=duration_ms, success=success, error_code=error_code,
            exit_code=exit_code, partial=partial,
            session_ref=context.session_ref, force=context.force,
        )

    @staticmethod
    def _result(
        ok: bool, operation_id: str, data: T | None, code: str | None,
    ) -> ToolResult[T]:
        error = (
            PublicError(code=code, message=public_message(code)) if code else None
        )
        return ToolResult(
            ok=ok, operation_id=operation_id, data=data,
            error=error, audit_warning=False,
        )

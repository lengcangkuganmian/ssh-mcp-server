"""Shared operation admission, auditing and stable result construction."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
import sys
import time
from typing import Awaitable, Callable, Generic, TypeVar
from uuid import uuid4

import anyio

from ssh_mcp_server.errors import OperationError, public_message
from ssh_mcp_server.models import (
    OperationContext, OperationRecord, PublicError, ToolResult,
)
from ssh_mcp_server.ports import AuditSink, SessionProvider

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class TransferCounts:
    """Committed transfer counters for the finished audit record."""

    files_transferred: int
    directories_created: int
    bytes_transferred: int
    skipped_links: int


@dataclass(frozen=True, slots=True)
class OperationOutcome(Generic[T]):
    """Actual business data and optional stable failure category."""

    data: T | None = None
    error_code: str | None = None
    exit_code: int | None = None
    partial: bool | None = None
    transfer_counts: TransferCounts | None = None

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

    def __init__(self, sink: AuditSink, *, sessions: SessionProvider | None = None) -> None:
        self.sink = sink
        self.sessions = sessions
        self.shutdown_deadline: float | None = None
        self._stopping = False
        self._active: set[asyncio.Task[object]] = set()

    def begin_stopping(self, deadline: float | None = None) -> None:
        """Reject new calls and retain one shutdown budget for all resources."""
        self._stopping = True
        if self.shutdown_deadline is None and deadline is not None:
            self.shutdown_deadline = deadline
        if self.sessions is not None:
            self.sessions.begin_stopping(self.shutdown_deadline)

    async def run(
        self,
        tool: str,
        operation: str,
        inputs: dict[str, object],
        invoke: Callable[[OperationContext], Awaitable[OperationOutcome[T]]],
        *,
        node_name: str | None = None,
        timeout_s: float | None = None,
        on_timeout: Callable[[OperationContext], OperationOutcome[T]] | None = None,
        on_cancel: Callable[[OperationContext, str], OperationOutcome[T]] | None = None,
    ) -> ToolResult[T]:
        """Persist started before invocation; never replay an actual outcome."""
        operation_id = str(uuid4())
        if self._stopping:
            return self._result(False, operation_id, None, "SERVICE_STOPPING")
        if not self.sink.available:
            return self._result(False, operation_id, None, "AUDIT_UNAVAILABLE")
        now = time.monotonic()
        context = OperationContext(
            operation_id=operation_id, started_at=datetime.now(UTC),
            started_monotonic=now,
            deadline_monotonic=now + timeout_s if timeout_s is not None else None,
            node_name=node_name, tool=tool, operation=operation,
            cleanup=AsyncExitStack(),
        )
        current = asyncio.current_task()
        if current is not None:
            self._active.add(current)
        cancelled = False
        try:
            try:
                _, cancelled = await _settle(asyncio.create_task(
                    self.sink.append(self._record(context, "started", inputs=inputs)),
                ))
            except Exception:
                return self._result(False, operation_id, None, "AUDIT_UNAVAILABLE")

            outcome: OperationOutcome[T] | None = None
            try:
                if cancelled:
                    raise asyncio.CancelledError
                async with asyncio.timeout_at(context.deadline_monotonic):
                    outcome = await invoke(context)
                if not isinstance(outcome, OperationOutcome):
                    outcome = None
                    raise TypeError
            except OperationError as error:
                outcome = (on_timeout(context) if error.code == "OPERATION_TIMEOUT" and on_timeout
                           else OperationOutcome(error_code=error.code))
            except TimeoutError:
                outcome = on_timeout(context) if on_timeout else OperationOutcome(error_code="OPERATION_TIMEOUT")
            except asyncio.CancelledError:
                cancelled = True
                code = "SERVICE_STOPPING" if self._stopping else "EXECUTION_FAILED"
                outcome = on_cancel(context, code) if on_cancel else OperationOutcome(error_code=code)
            except Exception:
                outcome = OperationOutcome(error_code="INTERNAL_ERROR")
            finally:
                try:
                    cleanup_task = asyncio.create_task(context.cleanup.aclose())
                    _, cleanup_cancelled = await _settle(cleanup_task)
                    cancelled |= cleanup_cancelled
                except Exception:
                    print("操作资源清理失败。", file=sys.stderr)
                    if outcome is None:
                        outcome = OperationOutcome(error_code="INTERNAL_ERROR")
                context.terminal = True

            # Validate the public outcome before writing its completion summary.
            try:
                result = self._result(
                    outcome.ok, operation_id, outcome.data, outcome.error_code,
                )
            except Exception:
                outcome = OperationOutcome(error_code="INTERNAL_ERROR")
                result = self._result(False, operation_id, None, "INTERNAL_ERROR")
            warning = False
            try:
                record = self._record(
                    context, "finished", inputs=inputs,
                    duration_ms=max(0, int((time.monotonic() - now) * 1000)),
                    success=outcome.ok, error_code=outcome.error_code,
                    exit_code=outcome.exit_code, partial=outcome.partial,
                    transfer_counts=outcome.transfer_counts,
                )
                finish_task = asyncio.create_task(self.sink.append(record))
                _, finish_cancelled = await _settle(finish_task)
                cancelled |= finish_cancelled
            except Exception:
                warning = True
                print("操作完成审计失败；后续操作已停止，请修复后重启。", file=sys.stderr)
            if cancelled:
                raise asyncio.CancelledError
            return result.model_copy(update={"audit_warning": warning})
        finally:
            if current is not None:
                self._active.discard(current)

    async def aclose(self, deadline: float) -> None:
        """Drain registered calls, then cancel and await their finalizers."""
        self.begin_stopping()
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
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    @staticmethod
    def _record(
        context: OperationContext, event: str, *, inputs: dict[str, object],
        duration_ms: int | None = None, success: bool | None = None,
        error_code: str | None = None, exit_code: int | None = None,
        partial: bool | None = None,
        transfer_counts: TransferCounts | None = None,
    ) -> OperationRecord:
        return OperationRecord(
            event=event, operation_id=context.operation_id,
            started_at=context.started_at.isoformat(),
            recorded_at=datetime.now(UTC).isoformat(), node_name=context.node_name,
            tool=context.tool, operation=context.operation, inputs=inputs,
            duration_ms=duration_ms, success=success, error_code=error_code,
            exit_code=exit_code, partial=partial,
            files_transferred=transfer_counts.files_transferred if transfer_counts else None,
            directories_created=transfer_counts.directories_created if transfer_counts else None,
            bytes_transferred=transfer_counts.bytes_transferred if transfer_counts else None,
            skipped_links=transfer_counts.skipped_links if transfer_counts else None,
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

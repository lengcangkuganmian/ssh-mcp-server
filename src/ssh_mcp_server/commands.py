"""Synchronous SSH command execution with a shared raw-byte output budget."""

import asyncio
import codecs
import time

from .catalog import Catalog
from .errors import OperationError
from .models import CommandData, Limits, OperationContext, SetSwitchPrivilegeData
from .operations import OperationOutcome, OperationRunner, _settle
from .policy import CompiledCommandPolicy
from .switch_cli import require_supported


class _OutputLimit(Exception):
    pass


class _BomDecoder:
    """Decode BOM-dependent codecs without guessing missing byte order."""

    def __init__(self, encoding: str) -> None:
        self.decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        self.size = 2 if encoding == "utf-16" else 4
        self.boms = ((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE) if self.size == 2
                     else (codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE))
        self.pending = b""
        self.mode = None

    def decode(self, data: bytes, final: bool = False) -> str:
        if self.mode is None:
            self.pending += data
            if len(self.pending) < self.size and not final:
                return ""
            data, self.pending = self.pending, b""
            self.mode = "decode" if data.startswith(self.boms) else "replace"
        if self.mode == "replace":
            return "\ufffd" * len(data)
        return self.decoder.decode(data, final=final)


class CommandState:
    """Per-call output; readers must stop before finalizing or snapshotting."""

    def __init__(self, limit: int) -> None:
        self.remaining = limit
        self.parts = [[], []]
        self.decoders = None
        self.limit_confirmed = False
        self.finalized = False

    def initialize(self, encoding: str) -> None:
        canonical = codecs.lookup(encoding).name
        if canonical in {"utf-16", "utf-32"}:
            self.decoders = [_BomDecoder(canonical), _BomDecoder(canonical)]
        else:
            factory = codecs.getincrementaldecoder(encoding)
            self.decoders = [factory(errors="replace"), factory(errors="replace")]

    async def read(self, stream, index: int) -> None:
        while chunk := await stream.read(16384):
            if self.finalized:
                return
            take = min(self.remaining, len(chunk))
            self.remaining -= take
            self.parts[index].append(self.decoders[index].decode(chunk[:take], final=False))
            if take < len(chunk):
                raise _OutputLimit

    def finalize(self) -> None:
        if not self.finalized and self.decoders is not None:
            for index, decoder in enumerate(self.decoders):
                self.parts[index].append(decoder.decode(b"", final=True))
        self.finalized = True

    def result(self, context: OperationContext, *, code: str | None = None,
               exit_code: int | None = None) -> OperationOutcome[CommandData]:
        self.finalize()
        data = CommandData(
            stdout="".join(self.parts[0]), stderr="".join(self.parts[1]),
            exit_code=exit_code, duration_ms=max(0, int((time.monotonic() - context.started_monotonic) * 1000)),
            timed_out=code == "OPERATION_TIMEOUT", output_limited=code == "OUTPUT_LIMIT_EXCEEDED",
        )
        return OperationOutcome(data=data, error_code=code, exit_code=exit_code,
                                partial=code in {"OPERATION_TIMEOUT", "OUTPUT_LIMIT_EXCEEDED", "EXECUTION_FAILED", "OPERATION_CANCELLED"})


class PrivilegeState:
    """Privilege workers expose only a strict mode result, including on failure."""

    def __init__(self):
        self.data = None

    def finalize(self):
        pass

    def result(self, context, *, code=None, exit_code=None):
        return OperationOutcome(data=self.data if code is None else None, error_code=code)


class CommandService:
    def __init__(self, catalog: Catalog, sessions, limits: Limits,
                 policy: CompiledCommandPolicy, runner: OperationRunner) -> None:
        self.sessions, self.limits = sessions, limits
        self.policy, self.runner = policy, runner

    async def execute(self, operation, command: str | None = None, *, enabled: bool | None = None):
        """Start an independently owned worker and await only its result."""
        context = operation.context
        state = operation.state = (CommandState(self.limits.max_output_bytes)
                                   if enabled is None else PrivilegeState())
        if enabled is None:
            state.initialize(operation.node.encoding)
        if operation.cancel_reason:
            outcome = state.result(context, code=operation.cancel_reason)
            operation.result.set_result(outcome)
            return outcome
        operation.worker = self.sessions._track(self._worker(operation, command, enabled))
        def completed(task):
            if not operation.result.done():
                # Cancellation before the worker's first scheduling point owns no
                # channel, but still needs a result and its finished audit.
                operation.result.set_result(state.result(context, code=(
                    operation.cancel_reason or "INTERNAL_ERROR")))
        operation.worker.add_done_callback(completed)
        return await asyncio.shield(operation.result)

    async def _worker(self, operation, command, enabled=None):
        context, state = operation.context, operation.state
        code = status = None
        try:
            async with asyncio.timeout_at(context.deadline_monotonic):
                if operation.cancel_reason:
                    raise OperationError(operation.cancel_reason)
                switch = operation.node.os_type in {"ios", "vrp"}
                require_supported(operation.node)
                if enabled is None:
                    allowed = (self.policy.allows_switch(command, operation.node.template)
                               if switch else self.policy.allows(command))
                    if not allowed:
                        raise OperationError("COMMAND_REJECTED")
                if context.remaining_s() == 0:
                    raise OperationError("OPERATION_TIMEOUT")
                if enabled is not None:
                    state.data = await self._set_privilege(operation, enabled)
                elif switch:
                    cli = getattr(operation.physical.transport, "switch_cli", None)
                    if cli is None:
                        raise OperationError("SWITCH_UNSUPPORTED")
                    operation.attempt = cli
                    operation.exec_attempted = True
                    body, device_error = await cli.query(command)
                    if operation.node.enable_password and operation.node.enable_password in body:
                        cli.discard()
                        raise OperationError("SWITCH_DESYNCHRONIZED")
                    state.parts[0].append(body)
                    if device_error:
                        code = "SWITCH_DEVICE_ERROR"
                else:
                    operation.exec_attempted = True
                    operation.attempt = operation.physical.transport.begin_exec(command, operation)
                    channel = await operation.attempt.wait_started()
                    operation.readers = [asyncio.create_task(state.read(channel.stdout, 0)),
                                         asyncio.create_task(state.read(channel.stderr, 1))]
                    done, _ = await asyncio.wait(operation.readers, return_when=asyncio.FIRST_EXCEPTION)
                    for reader in done:
                        reader.result()
                    await channel.wait_closed()
                    status = channel.exit_status
                    if status is None or status < 0 or getattr(channel, "exit_signal", None):
                        code, status = "EXECUTION_FAILED", None
                    elif status:
                        code = "REMOTE_EXIT_NONZERO"
        except _OutputLimit:
            state.limit_confirmed = True
            code = "OUTPUT_LIMIT_EXCEEDED"
        except TimeoutError:
            code = "OPERATION_TIMEOUT"
        except asyncio.CancelledError:
            code = operation.cancel_reason or "OPERATION_CANCELLED"
        except OperationError as error:
            code = error.code
        except Exception:
            code = operation.cancel_reason or "EXECUTION_FAILED"
        if code and operation.attempt is not None:
            operation.attempt.request_stop(code)
        for reader in operation.readers:
            if not reader.done():
                reader.cancel()
        operation.resources = self.sessions._track(self._settle_resources(operation))
        budget = time.monotonic() + self.limits.shutdown_grace_s
        if self.runner.shutdown_deadline is not None:
            budget = min(budget, self.runner.shutdown_deadline)
        try:
            async with asyncio.timeout_at(budget):
                await asyncio.shield(operation.resources)
        except (TimeoutError, asyncio.CancelledError):
            await self.sessions.mark_unsettled(operation)
        state.finalize()
        outcome = state.result(context, code=code, exit_code=status)
        if not operation.result.done():
            operation.result.set_result(outcome)

    async def _set_privilege(self, operation, enabled):
        node = operation.node
        if node.os_type not in {"ios", "vrp"}:
            raise OperationError("SWITCH_UNSUPPORTED")
        cli = getattr(operation.physical.transport, "switch_cli", None)
        if cli is None or not cli.synced or cli.discarded:
            raise OperationError("SESSION_UNAVAILABLE")
        reason = None
        if node.os_type == "vrp":
            reason = "not_applicable"
        elif cli.mode == ("privileged" if enabled else "user"):
            reason = "already_in_mode"
        elif enabled and node.enable_password is None:
            reason = "not_configured"
        if reason is not None:
            return SetSwitchPrivilegeData(mode=cli.mode, changed=False, reason=reason)
        operation.attempt = cli
        operation.exec_attempted = True
        await cli.set_privilege(enabled, node.enable_password)
        return SetSwitchPrivilegeData(mode=cli.mode, changed=True, reason=None)

    async def _settle_resources(self, operation):
        if operation.readers:
            await asyncio.gather(*operation.readers, return_exceptions=True)
        if operation.attempt is not None:
            await operation.attempt.wait_settled()

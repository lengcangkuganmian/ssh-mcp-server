"""Synchronous SSH command execution with a shared raw-byte output budget."""

import asyncio
import codecs
import time

from .catalog import Catalog
from .errors import OperationError
from .models import CommandData, Limits, OperationContext
from .operations import OperationOutcome, OperationRunner, _settle
from .policy import CompiledCommandPolicy
from .ports import SessionProvider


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
                                partial=code in {"OPERATION_TIMEOUT", "OUTPUT_LIMIT_EXCEEDED", "EXECUTION_FAILED"})


class CommandService:
    def __init__(self, catalog: Catalog, sessions: SessionProvider, limits: Limits,
                 policy: CompiledCommandPolicy, runner: OperationRunner) -> None:
        self.sessions, self.limits = sessions, limits
        self.policy, self.runner = policy, runner

    async def execute(self, name: str, command: str, context: OperationContext,
                      state: CommandState) -> OperationOutcome[CommandData]:
        if context.binding is None:
            raise OperationError("INTERNAL_ERROR")
        node = context.binding.require_node(name)
        if not self.policy.allows(command):
            raise OperationError("COMMAND_REJECTED")
        lease = await self.sessions.acquire(context.binding, context)
        state.initialize(node.encoding)
        channel = None
        readers = []
        failed = True
        code = None
        status = None
        try:
            channel = await lease.open_exec(command)
            readers = [asyncio.create_task(state.read(channel.stdout, 0)),
                       asyncio.create_task(state.read(channel.stderr, 1))]
            done, _ = await asyncio.wait(readers, return_when=asyncio.FIRST_EXCEPTION)
            for reader in done:
                reader.result()
            await channel.wait_closed()
            status = channel.exit_status
            if status is None or status < 0 or getattr(channel, "exit_signal", None):
                code, status = "EXECUTION_FAILED", None
            else:
                failed = False
                if status:
                    code = "REMOTE_EXIT_NONZERO"
        except _OutputLimit:
            state.limit_confirmed = True
            code, status = "OUTPUT_LIMIT_EXCEEDED", None
        except asyncio.CancelledError:
            raise
        except Exception:
            code, status = "EXECUTION_FAILED", None
        finally:
            cleanup = asyncio.create_task(self._cleanup(lease, channel, readers, failed, state))
            _, cancelled = await _settle(cleanup)
            if cancelled:
                raise asyncio.CancelledError
        return state.result(context, code=code, exit_code=status)

    async def _cleanup(self, lease, channel, readers, failed, state) -> None:
        deadline = time.monotonic() + self._cleanup_budget()
        if channel is not None:
            try:
                if failed:
                    channel.terminate()
            except Exception:
                pass
            try:
                channel.close()
            except Exception:
                await lease.invalidate()
        for reader in readers:
            if not reader.done():
                reader.cancel()
        if readers:
            done, pending = await asyncio.wait(readers, timeout=max(0, deadline - time.monotonic()))
            for task in done:
                if not task.cancelled():
                    task.exception()
            if pending:
                await lease.invalidate()
                await asyncio.gather(*pending, return_exceptions=True)
        if channel is not None:
            try:
                waiter = asyncio.create_task(channel.wait_closed())
                done, pending = await asyncio.wait((waiter,), timeout=max(0, deadline - time.monotonic()))
                if pending:
                    waiter.cancel()
                    await lease.invalidate()
                    await asyncio.gather(waiter, return_exceptions=True)
                else:
                    waiter.result()
            except Exception:
                await lease.invalidate()
        state.finalize()

    def _cleanup_budget(self) -> float:
        deadline = self.runner.shutdown_deadline
        return 1.0 if deadline is None else max(0.0, min(1.0, deadline - time.monotonic()))

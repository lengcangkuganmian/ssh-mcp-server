"""Narrow internal service protocols."""

from typing import Protocol

from ssh_mcp_server.models import AuditRecord, OperationContext, OperationBinding


class AuditSink(Protocol):
    """Selected outputs must accept and flush each event before admission."""

    @property
    def available(self) -> bool:
        """Whether new operations may be admitted."""
        ...

    async def append(self, record: AuditRecord) -> None:
        """Project and serialize once, then flush every selected output."""
        ...

    async def aclose(self) -> None:
        """Settle in-flight I/O without closing borrowed stdout."""
        ...


class ByteReader(Protocol):
    async def read(self, size: int) -> bytes: ...


class CommandChannel(Protocol):
    stdout: ByteReader
    stderr: ByteReader
    exit_status: int | None

    def terminate(self) -> None: ...
    def close(self) -> None: ...
    async def wait_closed(self) -> None: ...


class SessionLease(Protocol):
    """One operation's shared connection and quota ownership."""

    @property
    def node_name(self) -> str: ...
    async def open_exec(self, command: str) -> CommandChannel: ...
    async def open_sftp(self): ...
    async def open_scp(self, direction: str, path: str): ...

    async def invalidate(self) -> None: ...

    async def aclose(self) -> None: ...


class SessionProvider(Protocol):
    """Redeem an admitted revision with the operation's original budget."""

    async def acquire(self, binding: OperationBinding, context: OperationContext) -> SessionLease: ...

    def begin_stopping(self, deadline: float | None = None) -> None: ...

    async def aclose(self, deadline: float) -> None: ...

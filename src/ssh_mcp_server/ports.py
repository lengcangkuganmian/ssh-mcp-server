"""Narrow internal service protocols."""

from typing import Protocol

from ssh_mcp_server.models import AuditRecord, OperationContext


class AuditSink(Protocol):
    """Durable append boundary shared by operation handlers."""

    @property
    def available(self) -> bool:
        """Whether new operations may be admitted."""
        ...

    async def append(self, record: AuditRecord) -> None:
        """Append and flush one fixed-shape event."""
        ...

    async def aclose(self) -> None:
        """Close after in-flight writes settle."""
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
    """Acquire by configured node name with the operation's original budget."""

    async def acquire(self, name: str, context: OperationContext) -> SessionLease: ...

    def begin_stopping(self, deadline: float | None = None) -> None: ...

    async def aclose(self, deadline: float) -> None: ...

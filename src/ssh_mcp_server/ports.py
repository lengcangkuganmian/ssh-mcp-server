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


class SessionLease(Protocol):
    """One operation's shared connection and quota ownership."""

    @property
    def node_name(self) -> str: ...

    async def aclose(self) -> None: ...


class SessionProvider(Protocol):
    """Acquire by configured node name with the operation's original budget."""

    async def acquire(self, name: str, context: OperationContext) -> SessionLease: ...

    def begin_stopping(self, deadline: float | None = None) -> None: ...

    async def aclose(self, deadline: float) -> None: ...

"""Narrow internal service protocols."""

from typing import Protocol

from ssh_mcp_server.models import AuditRecord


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

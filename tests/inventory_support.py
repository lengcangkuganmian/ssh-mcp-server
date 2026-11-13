"""Explicit connect and ID helpers; no name-based execute/acquire compatibility path."""

import asyncio
from ssh_mcp_server.models import InventoryCandidate
from ssh_mcp_server.inventory import InventoryRegistry
from ssh_mcp_server.operations import OperationRunner


async def connect_session(manager, name, context, generation=None):
    """Exercise reserve/approve/commit with an explicit connect operation context."""
    context.deadline_monotonic = min(context.deadline_monotonic,
        context.started_monotonic + manager._limits.connect_timeout_s)
    reservation = await manager.reserve_connect(generation or manager.generation(), name, context)
    try:
        data = await manager.activate_connect(reservation)
        return manager._sessions[data.session_id]
    finally:
        await manager.rollback(reservation)


async def settle_manager(manager):
    """Observe finite test finalizers before inspecting zero resource counts."""
    async with asyncio.timeout(3):
        while any(not t.done() for t in manager._tasks if t is not manager._reaper):
            await asyncio.sleep(0)


class BindingRunner(OperationRunner):
    """Initial registry construction for tests using the real coordinator."""

    def __init__(self, sink, *, sessions=None, **kwargs):
        if sessions is not None and 'registry' not in kwargs:
            kwargs['registry'] = InventoryRegistry(
                InventoryCandidate(sessions._catalog._nodes, (), ()), sessions, sink)
        super().__init__(sink, sessions=sessions, **kwargs)

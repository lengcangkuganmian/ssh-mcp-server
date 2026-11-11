"""Explicit test-only migration helpers; production acquire never accepts names."""

from types import MappingProxyType

from ssh_mcp_server.commands import CommandService as ProductionCommandService
from ssh_mcp_server.inventory import InventoryRegistry
from ssh_mcp_server.models import InventoryCandidate, InventoryGeneration, OperationBinding
from ssh_mcp_server.operations import OperationRunner as ProductionRunner


class StaticRegistry:
    """Binding-only test double for unit tests with fake session providers."""

    def __init__(self, catalog):
        self.current = InventoryGeneration(1, catalog, MappingProxyType({}), ())
        self.bindings = set()

    async def admit(self, name):
        from ssh_mcp_server.errors import OperationError
        try:
            node = self.current.catalog.require_node(name) if name is not None else None
        except OperationError:
            node = None
        binding = OperationBinding(self.current, node, None)
        self.bindings.add(binding)
        return binding

    async def release(self, binding):
        self.bindings.discard(binding)

    def begin_stopping(self):
        pass


class BindingRunner(ProductionRunner):
    """Existing operation tests explicitly construct an initial registry."""

    def __init__(self, sink, *, sessions=None, **kwargs):
        if sessions is not None and hasattr(sessions, "_all_entries") and "registry" not in kwargs:
            kwargs["registry"] = InventoryRegistry(
                InventoryCandidate(sessions._catalog._nodes, (), ()), sessions, sink)
        super().__init__(sink, sessions=sessions, **kwargs)


class BoundCommandService(ProductionCommandService):
    """Fake command providers still exercise pre-started admission binding."""

    def __init__(self, catalog, sessions, limits, policy, runner):
        if runner.registry is None:
            runner.registry = StaticRegistry(catalog)
        super().__init__(catalog, sessions, limits, policy, runner)


def install_test_bindings(manager):
    """Adapt old direct pool tests through explicit hold/release, only in tests."""
    acquire = manager.acquire
    generation = InventoryGeneration(1, manager._catalog, manager.revisions, ())

    async def bound_acquire(name_or_binding, context):
        if not isinstance(name_or_binding, str):
            return await acquire(name_or_binding, context)
        if context.binding is None:
            async with manager._lock:
                context.binding = manager.hold_binding(generation, name_or_binding)
            context.cleanup.push_async_callback(manager.release_binding, context.binding)
        return await acquire(context.binding, context)
    manager.acquire = bound_acquire

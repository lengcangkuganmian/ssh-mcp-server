"""Task 1 inventory/session admission contracts for switch nodes."""

import asyncio
from datetime import UTC, datetime
from contextlib import AsyncExitStack
import time

import pytest

from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.errors import OperationError
from ssh_mcp_server.models import Limits, OperationContext, ResolvedNode, SwitchTemplate
from ssh_mcp_server.sessions import SessionManager

pytestmark = pytest.mark.async_runtime


class NoConnectFactory:
    def prepare(self, node):
        return node

    async def connect(self, *args, **kwargs):
        raise AssertionError("switch admission must precede transport allocation")


def operation_context():
    now = time.monotonic()
    return OperationContext("TEST_ONLY_OPERATION", datetime.now(UTC), now, now + 5,
                            "edge", "test", "connect", AsyncExitStack())


def switch_node(template):
    return ResolvedNode(
        name="edge", group="switches", host="switch.example.invalid", port=22,
        username="TEST_ONLY_SWITCH_USER", tags=(), description="", os_type="ios",
        encoding="utf-8", password="TEST_ONLY_SWITCH_SECRET", private_key=None,
        passphrase=None, private_key_bytes=None, template=template,
    )


def test_reserve_connect_rejects_switch_before_allocating_pool():
    async def scenario():
        node = switch_node(SwitchTemplate("ios-basic", "ios", "ios", ("show version",)))
        limits = Limits(5, 5, 1, 1024)
        manager = SessionManager(Catalog((node,)), NoConnectFactory(), limits)
        await manager.start()
        try:
            with pytest.raises(OperationError, match="SWITCH_UNSUPPORTED"):
                await manager.reserve_connect(manager.generation(), "edge", operation_context())
            assert not manager._pools
            assert not manager._sessions
        finally:
            await manager.aclose(time.monotonic() + 1)

    asyncio.run(scenario())


def test_switch_template_is_part_of_connection_identity():
    from ssh_mcp_server.sessions import _identity

    first = switch_node(SwitchTemplate("ios-basic", "ios", "ios", ("show version",)))
    second = switch_node(SwitchTemplate("ios-expanded", "ios", "ios", ("show version", "show vlan",)))
    assert _identity(first) != _identity(second)

"""Switch profile admission, exclusive reservations and connection identity."""

import asyncio
from datetime import UTC, datetime
from dataclasses import replace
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


@pytest.mark.parametrize("os_type,cli_profile,profile,pinned", [
    ("ios", "ios", "unknown", False),
    ("vrp", "vrp", "legacy-kex", False), ("vrp", "vrp", "legacy-kex", True),
    ("vrp", "comware", "legacy-kex", False), ("vrp", "comware", "legacy-kex", True),
    ("vrp", "comware", "unknown", True),
])
def test_reserve_connect_rejects_incompatible_profile_before_allocating_pool(os_type, cli_profile, profile, pinned):
    async def scenario():
        query = "show version" if os_type == "ios" else "display version"
        node = replace(switch_node(SwitchTemplate("basic", os_type, cli_profile, (query,))),
                       os_type=os_type, ssh_profile=profile,
                       host_key_sha256="TEST_ONLY_PIN" if pinned else None)
        limits = Limits(5, 5, 1, 1024)
        manager = SessionManager(Catalog((node,)), NoConnectFactory(), limits)
        await manager.start()
        try:
            with pytest.raises(OperationError, match="SSH_PROFILE_INCOMPATIBLE"):
                await manager.reserve_connect(manager.generation(), "edge", operation_context())
            assert not manager._pools
            assert not manager._sessions
        finally:
            await manager.aclose(time.monotonic() + 1)

    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,cli_profile,ssh_profile", [
    ("ios", "ios", "standard"), ("vrp", "vrp", "standard"),
    ("vrp", "comware", "standard"), ("ios", "ios", "legacy-ctr"),
    ("vrp", "vrp", "legacy-ctr"), ("vrp", "comware", "legacy-ctr"),
    ("ios", "ios", "legacy-cbc"), ("vrp", "vrp", "legacy-cbc"),
    ("vrp", "comware", "legacy-cbc"),
    ("ios", "ios", "legacy-kex"),
])
def test_switch_connecting_reservations_are_exclusive_and_count_node_capacity(os_type, cli_profile, ssh_profile):
    async def scenario():
        query = "show version" if os_type == "ios" else "display version"
        node = replace(switch_node(SwitchTemplate("basic", os_type, cli_profile, (query,))),
                       os_type=os_type, ssh_profile=ssh_profile)
        manager = SessionManager(Catalog((node,)), NoConnectFactory(),
                                 Limits(5, 5, 1, 1024, max_connections_per_node=2))
        await manager.start()
        try:
            a = await manager.reserve_connect(manager.generation(), "edge", operation_context())
            b = await manager.reserve_connect(manager.generation(), "edge", operation_context())
            assert a.physical is not b.physical
            with pytest.raises(OperationError, match="NODE_CAPACITY_EXCEEDED"):
                await manager.reserve_connect(manager.generation(), "edge", operation_context())
            await manager.rollback(a)
            await manager.rollback(b)
            assert not manager._pools["edge"].physicals
        finally:
            await manager.aclose(time.monotonic() + 1)
    asyncio.run(scenario())


def test_switch_template_is_part_of_connection_identity():
    from ssh_mcp_server.sessions import _identity

    first = switch_node(SwitchTemplate("ios-basic", "ios", "ios", ("show version",)))
    second = switch_node(SwitchTemplate("ios-expanded", "ios", "ios", ("show version", "show vlan",)))
    assert _identity(first) != _identity(second)

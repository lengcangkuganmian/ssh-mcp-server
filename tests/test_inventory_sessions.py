"""Revision pool reservations, cross-generation quotas and late cleanup races."""

import asyncio
from copy import deepcopy
from dataclasses import replace
import time

import asyncssh
import pytest

from ssh_mcp_server.errors import OperationError
from ssh_mcp_server.models import OperationBinding
from test_inventory_reload import runtime, inventory, admit, publish
from test_sessions import checkpoint, context

pytestmark = pytest.mark.async_runtime


async def until(predicate, seconds=2):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("field", ["host", "port", "username", "password", "encoding",
                                   "private_key", "private_key_bytes", "passphrase"])
def test_P1_effective_connection_changes_allocate_revision(load, tmp_path, monkeypatch, keys, field):
    async def scenario():
        data = inventory()
        defaults = data["groups"][0]["defaults"]
        defaults["private_key"] = str(keys[0])
        async with runtime(load, tmp_path, monkeypatch, document=data) as s:
            ctx = await admit(s)
            lease = await s.manager.acquire(ctx.binding, ctx)
            old = lease._entry
            changed = deepcopy(data)
            new = changed["groups"][0]["defaults"]
            if field == "private_key_bytes":
                keys[0].write_bytes(asyncssh.generate_private_key("ssh-ed25519").export_private_key())
            elif field == "private_key":
                path = tmp_path / "same-key-new-path"
                path.write_bytes(keys[0].read_bytes())
                new[field] = str(path)
            else:
                new[field] = {"host": "b.example.invalid", "port": 2222,
                    "username": "TEST_ONLY_OTHER_USER", "password": {"value": "TEST_ONLY_ROTATED"},
                    "encoding": "gbk", "passphrase": {"value": "TEST_ONLY_PHRASE"}}[field]
            try:
                assert await publish(s, changed)
                current = s.manager._entries["node"]
                assert current.revision != old.revision and old.draining
                assert current.quota is old.quota
                assert lease.connection.close_count == 0
                assert old.revision in s.manager._all_entries
                await lease.aclose()
                assert lease.connection.close_count == 0  # binding still owns cleanup rights
            finally:
                await ctx.cleanup.aclose()
            await until(lambda: old.revision not in s.manager._all_entries)
            assert lease.connection.closed.is_set()
    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["tags", "description", "os_type", "group", "order"])
def test_P1_metadata_reuses_connection_but_not_bound_node(load, tmp_path, monkeypatch, field):
    async def scenario():
        data = inventory("node", "second")
        async with runtime(load, tmp_path, monkeypatch, document=data) as s:
            ctx = await admit(s)
            lease = await s.manager.acquire(ctx.binding, ctx)
            entry = lease._entry
            old_node = ctx.binding.node
            changed = deepcopy(data)
            group = changed["groups"][0]
            if field == "group": group["name"] = "other"
            elif field == "order": group["nodes"].reverse()
            else: group["defaults"][field] = {"tags": ["new"], "description": "new", "os_type": "linux"}[field]
            try:
                await publish(s, changed)
                assert s.manager._entries["node"] is entry and not entry.draining
                fresh = await admit(s)
                try:
                    assert fresh.binding.node is not old_node
                    assert fresh.binding.revision == ctx.binding.revision
                    await lease.aclose()
                    second = await s.manager.acquire(fresh.binding, fresh)
                    assert second.connection is lease.connection
                    assert len(s.connector.calls) == 1
                finally:
                    await fresh.cleanup.aclose()
            finally:
                await ctx.cleanup.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("delete_first", [False, True])
def test_P2_cross_revision_quota_and_old_reservation_redeem(load, tmp_path, monkeypatch, delete_first):
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            old = await admit(s)
            lease = await s.manager.acquire(old.binding, old)
            queued = await admit(s)
            old_entry = lease._entry
            pending = asyncio.create_task(s.manager.acquire(queued.binding, queued))
            fresh = None
            new_task = None
            try:
                await checkpoint()
                if delete_first: await publish(s, {"groups": []})
                await publish(s, inventory(host="b.example.invalid"))
                fresh = await admit(s)
                new_task = asyncio.create_task(s.manager.acquire(fresh.binding, fresh))
                await checkpoint()
                assert s.manager._entries["node"].quota is old_entry.quota
                assert not pending.done() and not new_task.done()
                assert len(s.connector.calls) == 1
                await lease.aclose()
                prior = await asyncio.wait_for(pending, 2)
                assert prior._entry is old_entry
                assert not new_task.done()
                await queued.cleanup.aclose()
                latest = await asyncio.wait_for(new_task, 2)
                assert latest._entry.node.host == "b.example.invalid"
                assert latest._entry.quota._value == 0
                # An old invalidation/close can never detach the new map/handle.
                await lease.invalidate()
                assert s.manager._entries["node"].handle is latest._handle
            finally:
                for task in (pending, new_task):
                    if task is not None and not task.done(): task.cancel()
                await asyncio.gather(*[t for t in (pending, new_task) if t], return_exceptions=True)
                await old.cleanup.aclose()
                await queued.cleanup.aclose()
                if fresh: await fresh.cleanup.aclose()
            await until(lambda: old_entry.revision not in s.manager._all_entries)
            assert s.manager._entries["node"].quota._value == 1
    asyncio.run(scenario())


def test_P2_flight_is_revision_local_and_late_old_release_is_exact(load, tmp_path, monkeypatch):
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch, slots=2) as s:
            gate = s.connector.gate = asyncio.Event()
            old = await admit(s)
            task = asyncio.create_task(s.manager.acquire(old.binding, old))
            new_task = None
            fresh = None
            try:
                await s.connector.entered.get()
                old_entry = s.manager._entries["node"]
                flight = old_entry.flight
                await publish(s, inventory(host="b.example.invalid"))
                fresh = await admit(s)
                new_task = asyncio.create_task(s.manager.acquire(fresh.binding, fresh))
                await asyncio.wait_for(s.connector.entered.get(), 2)
                assert old_entry.flight is flight and not flight.abandoned
                assert s.manager._entries["node"].flight is not flight
                gate.set()
                old_lease, new_lease = await asyncio.gather(task, new_task)
                assert old_lease._entry is old_entry and old_lease.connection is not new_lease.connection
                await s.manager._reap_once(time.monotonic() + 10000)
                assert old_lease.connection.close_count == new_lease.connection.close_count == 0
                await old.cleanup.aclose()
                await until(lambda: old_entry.revision not in s.manager._all_entries)
                assert s.manager._entries["node"].handle is new_lease._handle
            finally:
                gate.set()
                for pending in (task, new_task):
                    if pending is not None and not pending.done(): pending.cancel()
                await asyncio.gather(*[t for t in (task, new_task) if t], return_exceptions=True)
                await old.cleanup.aclose()
                if fresh: await fresh.cleanup.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("invalid", ["missing", "released", "foreign", "terminal", "name"])
def test_P2_production_acquire_has_no_name_or_current_fallback(load, tmp_path, monkeypatch, invalid):
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            ctx = await admit(s)
            binding = ctx.binding
            if invalid == "missing": binding = "node"
            if invalid == "released": await s.registry.release(binding)
            if invalid == "foreign": binding = OperationBinding(binding.generation, binding.node, binding.revision)
            if invalid == "terminal": ctx.terminal = True
            if invalid == "name": ctx.node_name = "other"
            try:
                with pytest.raises(OperationError, match="INTERNAL_ERROR"):
                    await s.manager.acquire(binding, ctx)
                assert not s.connector.calls
            finally:
                await ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_P2_many_generations_reclaim_and_shutdown_is_idempotent(load, tmp_path, monkeypatch):
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            previous = 0
            for index in range(25):
                ctx = await admit(s)
                lease = await s.manager.acquire(ctx.binding, ctx)
                assert lease._entry.revision > previous
                previous = lease._entry.revision
                await publish(s, inventory(host=f"host{index}.example.invalid"))
                assert not lease.connection.closed.is_set()
                await ctx.cleanup.aclose()
                await until(lambda: len(s.manager._all_entries) == 1)
                assert s.manager._entries["node"].quota._value == 1
            await s.manager.aclose(time.monotonic() + 0.2)
            await s.manager.aclose(time.monotonic() + 0.2)
            await lease.aclose()
            await s.registry.release(ctx.binding)
            assert not s.manager._all_entries and not s.manager._bindings
    asyncio.run(scenario())

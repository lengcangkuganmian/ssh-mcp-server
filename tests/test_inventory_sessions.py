"""Cross revision capacity, retirement, frozen bindings and metadata retention."""

import asyncio
from copy import deepcopy
from dataclasses import replace
import time
import asyncssh
import pytest

from ssh_mcp_server.errors import OperationError
from test_inventory_reload import runtime, inventory, publish
from test_sessions import checkpoint, context, invariants
from inventory_support import connect_session, settle_manager

pytestmark = pytest.mark.async_runtime


async def until(predicate, seconds=2):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize('field', ['host', 'port', 'username', 'password', 'encoding',
                                   'private_key', 'private_key_bytes', 'passphrase'])
def test_M8_effective_identity_retires_ids_but_busy_old_target_drains(load, tmp_path, monkeypatch, keys, field):
    async def scenario():
        data = inventory()
        data['groups'][0]['defaults']['private_key'] = str(keys[0])
        async with runtime(load, tmp_path, monkeypatch, document=data, slots=2) as s:
            logical = await connect_session(s.manager, 'node', context(), s.registry.current)
            old = logical.physical.revision
            operation = await s.manager.reserve_execute(logical.session_id, context(), s.registry.current)
            changed = deepcopy(data)
            target = changed['groups'][0]['defaults']
            if field == 'private_key_bytes':
                keys[0].write_bytes(asyncssh.generate_private_key('ssh-ed25519').export_private_key())
            elif field == 'private_key':
                key_path = tmp_path / 'same-key-new-path'
                key_path.write_bytes(keys[0].read_bytes())
                target[field] = str(key_path)
            else:
                target[field] = {'host': 'b.example.invalid', 'port': 2222,
                    'username': 'TEST_ONLY_OTHER_USER', 'password': {'value': 'TEST_ONLY_ROTATED'},
                    'encoding': 'gbk', 'passphrase': {'value': 'TEST_ONLY_PHRASE'}}[field]
            assert await publish(s, changed)
            assert not old.accepting and logical.retiring
            assert s.manager._current['node'].revision != old.revision
            assert operation.node.host == 'a.example.invalid'
            assert not logical.physical.transport.connection.is_closed()
            with pytest.raises(OperationError, match='SESSION_UNAVAILABLE'):
                await s.manager.reserve_execute(logical.session_id, context(), s.registry.current)
            await s.manager.complete_operation(operation)
            await settle_manager(s.manager)
            assert logical.session_id not in s.manager._sessions
            assert old.revision not in s.manager._all_revisions
    asyncio.run(scenario())


@pytest.mark.parametrize('field', ['tags', 'description', 'os_type', 'group', 'order'])
def test_M8_metadata_preserves_id_physical_idle_and_latest_binding(load, tmp_path, monkeypatch, field):
    async def scenario():
        data = inventory('node', 'second')
        async with runtime(load, tmp_path, monkeypatch, document=data) as s:
            logical = await connect_session(s.manager, 'node', context(), s.registry.current)
            physical, idle = logical.physical, logical.idle_since
            old_generation = s.registry.current
            changed = deepcopy(data)
            group = changed['groups'][0]
            if field == 'group': group['name'] = 'other'
            elif field == 'order': group['nodes'].reverse()
            else: group['defaults'][field] = {'tags': ['new'], 'description': 'new', 'os_type': 'linux'}[field]
            await publish(s, changed)
            assert s.manager._sessions[logical.session_id] is logical
            assert logical.physical is physical and logical.idle_since == idle
            operation = await s.manager.reserve_execute(logical.session_id, context(), s.registry.current)
            assert operation.context.binding.generation is not old_generation
            assert operation.context.binding.revision == old_generation.revisions['node']
            assert operation.node is s.registry.current.catalog.require_node('node')
            await s.manager.complete_operation(operation)
            assert logical.idle_since == idle and len(s.connector.calls) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize('delete_first', [False, True])
def test_M8_delete_readd_cross_revision_closing_capacity_and_old_finalizer(load, tmp_path, monkeypatch, delete_first):
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch, slots=1) as s:
            old = await connect_session(s.manager, 'node', context(), s.registry.current)
            conn = old.physical.transport.connection
            conn.close_gate = asyncio.Event()
            if delete_first:
                await publish(s, {'groups': []})
            await publish(s, inventory(host='b.example.invalid'))
            await conn.wait_entered.wait()
            invariants(s.manager)
            with pytest.raises(OperationError, match='NODE_CAPACITY_EXCEEDED'):
                await connect_session(s.manager, 'node', context(), s.registry.current)
            conn.close_gate.set()
            await settle_manager(s.manager)
            new = await connect_session(s.manager, 'node', context(), s.registry.current)
            await s.manager.on_disconnect(old.physical)
            await settle_manager(s.manager)
            assert s.manager._sessions[new.session_id] is new and new.physical.healthy()
            assert new.physical.revision.node.host == 'b.example.invalid'
    asyncio.run(scenario())


@pytest.mark.parametrize('metadata', [False, True])
def test_M8_connect_flight_revision_change_or_metadata_commit(load, tmp_path, monkeypatch, metadata):
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch, slots=2) as s:
            s.connector.gate = asyncio.Event()
            task = asyncio.create_task(connect_session(s.manager, 'node', context(), s.registry.current))
            await s.connector.entered.get()
            old = s.manager._pools['node'].physicals[0]
            changed = inventory()
            changed['groups'][0]['defaults'].update({'tags': ['new']} if metadata else {'host': 'b.example.invalid'})
            await publish(s, changed)
            s.connector.gate.set()
            if metadata:
                logical = await task
                assert logical.physical is old
            else:
                with pytest.raises(OperationError, match='NODE_CHANGED'):
                    await task
                await settle_manager(s.manager)
                assert not s.manager._sessions and old not in s.manager._pools['node'].physicals
            invariants(s.manager)
    asyncio.run(scenario())


def test_M10_many_revisions_reclaim_and_shutdown_idempotent(load, tmp_path, monkeypatch):
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            for index in range(25):
                logical = await connect_session(s.manager, 'node', context(), s.registry.current)
                await publish(s, inventory(host=f'host{index}.example.invalid'))
                await settle_manager(s.manager)
                assert logical.session_id not in s.manager._sessions
                assert len(s.manager._all_revisions) == 1
            await s.manager.aclose(time.monotonic() + 1)
            await s.manager.aclose(time.monotonic() + 1)
            assert not s.manager._sessions and not s.manager._tasks
            assert all(not pool.physicals for pool in s.manager._pools.values())
    asyncio.run(scenario())

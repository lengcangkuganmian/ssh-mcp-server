"""Isolated SSH cleanup ownership and stateless HTTP with native inventory."""

import asyncio
from copy import deepcopy
from dataclasses import replace
import json
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest

from conftest import FAKE_PASSWORD, FAKE_TOKEN
from ssh_mcp_server.audit import JsonlAuditSink, Redactor
from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.inventory import InventoryRegistry
from ssh_mcp_server.models import InventoryCandidate, ListNodesInput
from ssh_mcp_server.operations import OperationRunner
from test_inventory_reload import inventory, raw
from test_inventory_sessions import until
from test_ssh_integration import configuration, manager_for


@pytest.mark.http_integration
@pytest.mark.ssh_integration
@pytest.mark.parametrize('mode', ['split', 'legacy'])
def test_H1_same_sdk_client_new_calls_new_inventory_old_command_old_target(
        ssh_service, http_service, write_config, tmp_path, mode):
    async def scenario():
        entered, gate = asyncio.Event(), asyncio.Event()
        calls = []
        async def process_a(proc):
            calls.append(('A', proc.command))
            await proc.stdin.read()
            entered.set()
            await gate.wait()
            proc.stdout.write('A-old-binding')
            proc.exit(0)
        async def process_b(proc):
            calls.append(('B', proc.command))
            await proc.stdin.read()
            proc.stdout.write('B-new-binding')
            proc.exit(0)
        async with ssh_service(process_factory=process_a) as server_a:
            async with ssh_service(process_factory=process_b) as server_b:
                document = inventory(host='127.0.0.1', password=FAKE_PASSWORD)
                document['groups'][0]['defaults']['port'] = server_a.port
                document['groups'][0]['defaults']['password'] = {'env': 'FROZEN_PASSWORD'}
                if mode == 'split':
                    inventory_path = write_config(document, 'config.inventory.json')
                    service_path = write_config({'inventory_file': './config.inventory.json'})
                else:
                    service_path = inventory_path = write_config(document)
                env_file = tmp_path / '.env'
                env_file.write_text(f'SSH_MCP_BEARER_TOKEN={FAKE_TOKEN}\nFROZEN_PASSWORD={FAKE_PASSWORD}\n', encoding='utf-8')
                async with http_service(config_path=service_path, env_file=env_file, environ={}) as live:
                    immutable = live.snapshot
                    identities = (live.runner.sink, live.runner.sessions.factory.store, live.snapshot.filter, live.snapshot.limits)
                    async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + FAKE_TOKEN}, trust_env=False, timeout=6) as client:
                        async with streamable_http_client(live.url, http_client=client) as (read, write, session_id):
                            async with ClientSession(read, write) as session:
                                await session.initialize()
                                assert session_id() is None
                                tools = await session.list_tools()
                                assert [t.name for t in tools.tools] == ['list_nodes', 'connect_node', 'execute_command', 'close_session', 'set_switch_privilege', 'list_switch_command']
                                sid = (await session.call_tool('connect_node', {'name': 'node'})).structuredContent['data']['session_id']
                                pending = asyncio.create_task(session.call_tool('execute_command', {'session_id': sid, 'command': 'long'}))
                                try:
                                    await asyncio.wait_for(entered.wait(), 2)
                                    trust = immutable.state.known_hosts.read_bytes()
                                    old_session = live.runner.sessions._sessions[sid]
                                    old_entry = old_session.physical.revision
                                    changed = deepcopy(document)
                                    changed['groups'][0]['defaults'].update(port=server_b.port, encoding='gbk', tags=['new'])
                                    env_file.write_text('SSH_MCP_BEARER_TOKEN=TEST_ONLY_CHANGED\nFROZEN_PASSWORD=TEST_ONLY_CHANGED\n', encoding='utf-8')
                                    if mode == 'split':
                                        service_path.write_bytes(b'INVALID SERVICE FILE IS NOT REOPENED')
                                    else:
                                        changed.update(http=None, limits=False, logging='invalid but ignored', state=[])
                                    temp = inventory_path.with_name('editor-tmp')
                                    temp.write_bytes(raw(changed))
                                    temp.replace(inventory_path)
                                    await until(lambda: live.runner.registry.current.number == 2, 4)
                                    assert immutable.state.known_hosts.read_bytes() == trust
                                    listing = await session.call_tool('list_nodes', {})
                                    assert listing.structuredContent['data']['nodes'][0]['tags'] == ['new']
                                    denied = await session.call_tool('execute_command', {'session_id': sid, 'command': 'never'})
                                    assert denied.structuredContent['error']['code'] == 'SESSION_UNAVAILABLE'
                                    fresh_sid = (await session.call_tool('connect_node', {'name': 'node'})).structuredContent['data']['session_id']
                                    result = await session.call_tool('execute_command', {'session_id': fresh_sid, 'command': 'new'})
                                    assert result.structuredContent['data']['stdout'] == 'B-new-binding'
                                    assert old_session.operation is not None and old_entry.node.port == server_a.port
                                    gate.set()
                                    prior = await pending
                                    assert prior.structuredContent['data']['stdout'] == 'A-old-binding'
                                    assert session_id() is None and live.snapshot is immutable
                                    assert identities == (live.runner.sink, live.runner.sessions.factory.store, live.snapshot.filter, live.snapshot.limits)
                                    await session.send_ping()
                                    assert calls == [('A', 'long'), ('B', 'new')]
                                finally:
                                    gate.set()
                                    if not pending.done(): pending.cancel()
                                    await asyncio.gather(pending, return_exceptions=True)
                assert live.runner.reloader.close_complete
                assert live.runner.reloader._pump_task.done() and live.runner.reloader._worker_task.done()
    asyncio.run(scenario())


@pytest.mark.async_runtime
@pytest.mark.parametrize('failure', ['adapter', 'server'])
def test_L1_native_watcher_closed_on_prelisten_failure(load, tmp_path, monkeypatch, failure):
    from ssh_mcp_server import app
    from ssh_mcp_server.reload import InventoryReloader
    controllers = []
    class Observed(InventoryReloader):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            controllers.append(self)
    def fail(*args, **kwargs): raise RuntimeError('TEST_ONLY_PRIVATE_STARTUP')
    monkeypatch.setattr(app, 'InventoryReloader', Observed)
    monkeypatch.setattr(app, 'McpAdapter' if failure == 'adapter' else '_Server', fail)
    async def scenario():
        with pytest.raises(RuntimeError): await app.serve(load(inventory()))
        assert len(controllers) == 1
        controller = controllers[0]
        assert controller.close_complete and controller._closed
        assert controller._pump_task.done() and controller._worker_task.done()
    asyncio.run(scenario())


@pytest.mark.ssh_integration
@pytest.mark.parametrize('failure', ['error', 'cancel'])
@pytest.mark.parametrize('deleted', [False, True])
def test_old_command_cleanup_keeps_original_generation(ssh_service, load, tmp_path, monkeypatch, failure, deleted):
    """Real old channel cleanup remains owned while the same name points to B."""
    from ssh_mcp_server.commands import CommandService, CommandState
    from ssh_mcp_server.mcp_server import McpAdapter
    from test_commands import tool
    from inventory_support import settle_manager
    async def scenario():
        entered, gate, executing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls, captured = [], []
        async def process_a(proc):
            calls.append(('A', proc.command))
            await proc.stdin.read()
            executing.set()
            if failure == 'cancel':
                await proc.wait_closed()
            else:
                proc.stdout.write('prefix')
                proc.exit(0)
        async def process_b(proc):
            calls.append(('B', proc.command))
            await proc.stdin.read()
            proc.stdout.write('new')
            proc.exit(0)
        async with ssh_service(process_factory=process_a) as a, ssh_service(process_factory=process_b) as b:
            snapshot = configuration(load, a.port)
            snapshot = replace(snapshot, limits=replace(snapshot.limits, shutdown_grace_s=0.05))
            async with manager_for(snapshot) as (manager, _):
                sink = JsonlAuditSink(tmp_path / 'cleanup-audit', 1000000, 1, Redactor(snapshot.known_secrets, ()))
                await sink.start()
                bootstrap = snapshot.inventory_bootstrap
                registry = InventoryRegistry(InventoryCandidate(snapshot.nodes, bootstrap.group_names,
                                             bootstrap.known_secrets), manager, sink)
                runner = OperationRunner(sink, sessions=manager, registry=registry)
                adapter = McpAdapter(snapshot, Catalog(snapshot.nodes), runner)
                sid = (await tool(adapter, 'connect_node', {'name': 'node'}))['data']['session_id']
                original = adapter.commands._settle_resources
                async def paused(operation):
                    captured.append(operation)
                    entered.set()
                    await gate.wait()
                    await original(operation)
                monkeypatch.setattr(adapter.commands, '_settle_resources', paused)
                original_read = CommandState.read
                if failure == 'error':
                    async def broken(self, stream, index):
                        await executing.wait()
                        raise OSError('PRIVATE_EXECUTION_FAILURE')
                    monkeypatch.setattr(CommandState, 'read', broken)
                task = asyncio.create_task(tool(adapter, 'execute_command', {'session_id': sid, 'command': 'old'}))
                try:
                    await asyncio.wait_for(executing.wait(), 3)
                    if failure == 'cancel':
                        task.cancel()
                    await asyncio.wait_for(entered.wait(), 3)
                    old = captured[0]
                    assert old.context.binding.node.port == old.physical.revision.node.port == a.port
                    trust = snapshot.state.known_hosts.read_bytes()
                    nodes = () if deleted else (replace(snapshot.nodes[0], port=b.port),)
                    candidate = InventoryCandidate(nodes, bootstrap.group_names, bootstrap.known_secrets)
                    assert await registry.publish(candidate, await manager.prepare_inventory(candidate))
                    assert snapshot.state.known_hosts.read_bytes() == trust
                    if deleted:
                        candidate = replace(candidate, nodes=(replace(snapshot.nodes[0], port=b.port),))
                        assert await registry.publish(candidate, await manager.prepare_inventory(candidate))
                    fresh_sid = (await tool(adapter, 'connect_node', {'name': 'node'}))['data']['session_id']
                    fresh = manager._sessions[fresh_sid]
                    assert fresh.physical.revision.node.port == b.port
                    assert fresh.physical is not old.physical and old.session.retiring
                    assert len(manager._pools['node'].physicals) == 2
                    assert not old.terminal.done()
                    gate.set()
                    if failure == 'cancel':
                        with pytest.raises(asyncio.CancelledError):
                            await task
                    else:
                        assert (await task)['error']['code'] == 'EXECUTION_FAILED'
                    await asyncio.wait_for(asyncio.shield(old.terminal), 3)
                    await settle_manager(manager)
                    assert sid not in manager._sessions and manager._sessions[fresh_sid] is fresh
                    monkeypatch.setattr(CommandState, 'read', original_read)
                    monkeypatch.setattr(adapter.commands, '_settle_resources', original)
                    result = await tool(adapter, 'execute_command', {'session_id': fresh_sid, 'command': 'new'})
                    assert result['ok'] and result['data']['stdout'] == 'new'
                    assert calls == [('A', 'old'), ('B', 'new')]
                    rows = [json.loads(line) for line in sink.path.read_text(encoding='utf-8').splitlines()]
                    events = [r for r in rows if r.get('operation_id') == old.context.operation_id]
                    assert [r['event'] for r in events] == ['started', 'finished']
                finally:
                    gate.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    await settle_manager(manager)
                    await sink.aclose()
    asyncio.run(scenario())


@pytest.mark.http_integration
@pytest.mark.ssh_integration
def test_legacy_native_reload_rejects_removed_field_and_recovers(http_service, ssh_service, write_config, monkeypatch):
    """Atomic native candidate rejection/recovery preserves live command pool and trust."""
    from ssh_mcp_server import reload as reload_module
    monkeypatch.setattr(reload_module, 'RESCAN_INTERVAL_S', 10000)
    async def scenario():
        seen = []
        async def process(proc):
            seen.append(proc.command)
            await proc.stdin.read()
            proc.stdout.write('ok')
            proc.exit(0)
        async with ssh_service(process_factory=process) as ssh:
            document = inventory(host='127.0.0.1', password=FAKE_PASSWORD)
            document['groups'][0]['defaults']['port'] = ssh.port
            path = write_config(document)
            env = path.with_name('fixture.env')
            env.write_text('SSH_MCP_BEARER_TOKEN=' + FAKE_TOKEN, encoding='utf-8')
            async with http_service(config_path=path, env_file=env) as live:
                registry = live.runner.registry
                current = registry.current
                secrets = live.sink.redactor._secrets
                identities = (live.snapshot, live.runner.sessions, live.sink, live.snapshot.limits)
                async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + FAKE_TOKEN}, trust_env=False) as client:
                    async with streamable_http_client(live.url, http_client=client) as (read, write, get_id):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            assert get_id() is None
                            sid = (await session.call_tool('connect_node', {'name': 'node'})).structuredContent['data']['session_id']
                            logical = live.runner.sessions._sessions[sid]
                            idle = logical.idle_since
                            assert (await session.call_tool('execute_command', {'session_id': sid, 'command': 'before'})).structuredContent['ok']
                            handle = live.runner.sessions._sessions[sid].physical
                            trust = live.snapshot.state.known_hosts.read_bytes()
                            candidate = deepcopy(document)
                            candidate['groups'][0]['nodes'][0]['tags'] = ['recovered']
                            candidate['limits'] = {'transfer_timeout_s': {'REMOVED_VALUE_SECRET': []}}
                            temporary = path.with_name('editor-tmp')
                            temporary.write_bytes(raw(candidate)); temporary.replace(path)
                            def records():
                                return [json.loads(line) for line in live.sink.path.read_text(encoding='utf-8').splitlines()]
                            await until(lambda: any(r.get('error_code') == 'CONFIG_FIELD_REMOVED' for r in records()), 4)
                            assert live.runner.reloader.hint_seq > 1
                            assert registry.current is current and live.sink.redactor._secrets == secrets
                            assert identities == (live.snapshot, live.runner.sessions, live.sink, live.snapshot.limits)
                            assert live.runner.sessions._sessions[sid].physical is handle and handle.healthy()
                            assert live.snapshot.state.known_hosts.read_bytes() == trust
                            rejected = next(r for r in records() if r.get('error_code') == 'CONFIG_FIELD_REMOVED')
                            assert rejected['result'] == 'rejected' and rejected['location'] == ['limits', 'transfer_timeout_s']
                            assert 'REMOVED_VALUE_SECRET' not in repr(records())
                            del candidate['limits']['transfer_timeout_s']
                            temporary.write_bytes(raw(candidate)); temporary.replace(path)
                            await until(lambda: registry.current.number == 2, 4)
                            listing = await session.call_tool('list_nodes')
                            assert listing.structuredContent['data']['nodes'][0]['tags'] == ['recovered']
                            assert (await session.call_tool('execute_command', {'session_id': sid, 'command': 'after'})).structuredContent['ok']
                            assert seen == ['before', 'after'] and len(ssh.connections) == 1
                            assert live.runner.sessions._sessions[sid].physical is handle
                            assert live.snapshot.state.known_hosts.read_bytes() == trust
            assert live.runner.reloader.close_complete
    asyncio.run(scenario())

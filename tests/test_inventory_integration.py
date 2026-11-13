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
                    identities = (live.runner.sink, live.runner.sessions._store, live.snapshot.filter, live.snapshot.limits)
                    async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + FAKE_TOKEN}, trust_env=False, timeout=6) as client:
                        async with streamable_http_client(live.url, http_client=client) as (read, write, session_id):
                            async with ClientSession(read, write) as session:
                                await session.initialize()
                                assert session_id() is None
                                tools = await session.list_tools()
                                assert [t.name for t in tools.tools] == ['list_nodes', 'execute_command']
                                pending = asyncio.create_task(session.call_tool('execute_command', {'name': 'node', 'command': 'long'}))
                                try:
                                    await asyncio.wait_for(entered.wait(), 2)
                                    trust = immutable.state.known_hosts.read_bytes()
                                    old_entry = live.runner.sessions._entries['node']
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
                                    result = await session.call_tool('execute_command', {'name': 'node', 'command': 'new'})
                                    assert result.structuredContent['data']['stdout'] == 'B-new-binding'
                                    assert old_entry.admissions == 1 and old_entry.node.port == server_a.port
                                    gate.set()
                                    prior = await pending
                                    assert prior.structuredContent['data']['stdout'] == 'A-old-binding'
                                    assert session_id() is None and live.snapshot is immutable
                                    assert identities == (live.runner.sink, live.runner.sessions._store, live.snapshot.filter, live.snapshot.limits)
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
    """A cleanup barrier retains A ownership across removal/replacement and late release."""
    from ssh_mcp_server.commands import CommandService, CommandState
    from ssh_mcp_server.policy import CompiledCommandPolicy
    async def scenario():
        entered, gate, executing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls, captured, contexts = [], [], []
        async def process_a(proc):
            calls.append(('A', proc.command))
            await proc.stdin.read()
            executing.set()
            if failure == 'cancel': await asyncio.Event().wait()
            proc.stdout.write('prefix')
            proc.exit(0)
        async def process_b(proc):
            calls.append(('B', proc.command))
            await proc.stdin.read()
            proc.stdout.write('new')
            proc.exit(0)
        async with ssh_service(process_factory=process_a) as a, ssh_service(process_factory=process_b) as b:
            snapshot = configuration(load, a.port)
            async with manager_for(snapshot) as (manager, _):
                sink = JsonlAuditSink(tmp_path / 'cleanup-audit', 1000000, 1, Redactor(snapshot.known_secrets, ()))
                await sink.start()
                bootstrap = snapshot.inventory_bootstrap
                registry = InventoryRegistry(InventoryCandidate(snapshot.nodes, bootstrap.group_names,
                                             bootstrap.known_secrets), manager, sink)
                runner = OperationRunner(sink, sessions=manager, registry=registry)
                service = CommandService(Catalog(snapshot.nodes), manager, snapshot.limits,
                                         CompiledCommandPolicy.from_config(snapshot.filter), runner)
                original = service._cleanup
                async def paused(lease, channel, readers, failed, state):
                    captured.append(lease)
                    entered.set()
                    await gate.wait()
                    await lease.invalidate()
                    await original(lease, channel, readers, failed, state)
                monkeypatch.setattr(service, '_cleanup', paused)
                original_read = CommandState.read
                if failure == 'error':
                    async def broken(self, stream, index):
                        await executing.wait()
                        raise OSError('PRIVATE_EXECUTION_FAILURE')
                    monkeypatch.setattr(CommandState, 'read', broken)
                async def invoke(ctx):
                    contexts.append(ctx)
                    return await service.execute('node', 'old', ctx, CommandState(100))
                task = asyncio.create_task(runner.run('execute_command', 'execute', {'command': 'old'}, invoke,
                                                     node_name='node', timeout_s=10))
                fresh_ctx = None
                try:
                    await asyncio.wait_for(executing.wait(), 3)
                    if failure == 'cancel': task.cancel()
                    await asyncio.wait_for(entered.wait(), 3)
                    old = captured[0]
                    assert contexts[0].binding.node.port == old._entry.node.port == a.port
                    trust = snapshot.state.known_hosts.read_bytes()
                    nodes = () if deleted else (replace(snapshot.nodes[0], port=b.port),)
                    candidate = InventoryCandidate(nodes, bootstrap.group_names, bootstrap.known_secrets)
                    assert await registry.publish(candidate, await manager.prepare_inventory(candidate))
                    assert snapshot.state.known_hosts.read_bytes() == trust
                    if deleted:
                        # Publish B after the deletion, while the original cleanup is still blocked.
                        candidate = replace(candidate, nodes=(replace(snapshot.nodes[0], port=b.port),))
                        assert await registry.publish(candidate, await manager.prepare_inventory(candidate))
                    from test_ssh_integration import context
                    fresh_ctx = context()
                    fresh_ctx.binding = await registry.admit('node')
                    fresh = await manager.acquire(fresh_ctx.binding, fresh_ctx)
                    handle, quota = fresh._handle, fresh._entry.quota._value
                    assert handle.usable() and fresh._entry.node.port == b.port
                    assert old._entry.admissions == 1 and not task.done()
                    rows = [json.loads(line) for line in sink.path.read_text(encoding='utf-8').splitlines()]
                    assert [r['event'] for r in rows if r.get('tool') == 'execute_command'] == ['started']
                    gate.set()
                    if failure == 'cancel':
                        with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(task, 3)
                    else:
                        assert (await asyncio.wait_for(task, 3)).error.code == 'EXECUTION_FAILED'
                    # Same-name revisions intentionally share the old quota; A returns its own slot.
                    assert fresh._entry.quota._value == quota + 1
                    settled_quota = fresh._entry.quota._value
                    await old.aclose()
                    await old.invalidate()
                    assert manager._entries['node'].handle is handle and handle.usable()
                    assert fresh._entry.quota._value == settled_quota
                    monkeypatch.setattr(CommandState, 'read', original_read)
                    channel = await fresh.open_exec('new')
                    assert await channel.stdout.read() == b'new'
                    await channel.wait_closed()
                    await fresh_ctx.cleanup.aclose()
                    await registry.release(fresh_ctx.binding)
                    fresh_ctx = None
                    assert not manager._bindings and not manager._leases
                    assert manager._global._value == snapshot.limits.max_concurrent_operations
                    assert manager._entries['node'].quota._value == snapshot.limits.max_operations_per_node
                    assert calls == [('A', 'old'), ('B', 'new')]
                    rows = [json.loads(line) for line in sink.path.read_text(encoding='utf-8').splitlines()]
                    assert [r['event'] for r in rows if r.get('tool') == 'execute_command'] == ['started', 'finished']
                finally:
                    gate.set()
                    if not task.done(): task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    if fresh_ctx is not None:
                        await fresh_ctx.cleanup.aclose()
                        await registry.release(fresh_ctx.binding)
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
                            assert (await session.call_tool('execute_command', {'name': 'node', 'command': 'before'})).structuredContent['ok']
                            handle = live.runner.sessions._entries['node'].handle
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
                            assert live.runner.sessions._entries['node'].handle is handle and handle.usable()
                            assert live.snapshot.state.known_hosts.read_bytes() == trust
                            rejected = next(r for r in records() if r.get('error_code') == 'CONFIG_FIELD_REMOVED')
                            assert rejected['result'] == 'rejected' and rejected['location'] == ['limits', 'transfer_timeout_s']
                            assert 'REMOVED_VALUE_SECRET' not in repr(records())
                            del candidate['limits']['transfer_timeout_s']
                            temporary.write_bytes(raw(candidate)); temporary.replace(path)
                            await until(lambda: registry.current.number == 2, 4)
                            listing = await session.call_tool('list_nodes')
                            assert listing.structuredContent['data']['nodes'][0]['tags'] == ['recovered']
                            assert (await session.call_tool('execute_command', {'name': 'node', 'command': 'after'})).structuredContent['ok']
                            assert seen == ['before', 'after'] and len(ssh.connections) == 1
                            assert live.runner.sessions._entries['node'].handle is handle
                            assert live.snapshot.state.known_hosts.read_bytes() == trust
            assert live.runner.reloader.close_complete
    asyncio.run(scenario())

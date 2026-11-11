"""TASK-010 real isolated SSH cleanup traps and persistent HTTP/SDK sessions."""

import asyncio
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import time
from types import SimpleNamespace

import asyncssh
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest

from conftest import FAKE_PASSWORD, FAKE_TOKEN
from ssh_mcp_server.audit import JsonlAuditSink, Redactor
from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.errors import OperationError
from ssh_mcp_server.inventory import InventoryRegistry
from ssh_mcp_server.models import InventoryCandidate
from ssh_mcp_server.operations import OperationRunner
from ssh_mcp_server.transfer import TransferService, TransferState
from test_inventory_reload import inventory, raw
from test_inventory_sessions import until
from test_ssh_integration import configuration, manager_for


@pytest.mark.ssh_integration
@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
@pytest.mark.parametrize('failure', ['error', 'cancel'])
@pytest.mark.parametrize('deleted', [False, True])
def test_T1_old_remote_cleanup_never_visits_same_name_new_endpoint(
        ssh_service, load, tmp_path, monkeypatch, protocol, failure, deleted):
    async def scenario():
        a, b = tmp_path / 'A', tmp_path / 'B'
        a.mkdir(); b.mkdir()
        local = tmp_path / 'payload'
        local.write_bytes(b'TEST_ONLY_PAYLOAD' * 100)
        entered, gate = asyncio.Event(), asyncio.Event()
        captured, payloads = [], []
        original_create = asyncssh.SSHClientConnection.create_process
        async def counted(connection, command, **kwargs):
            if command.startswith('scp -t '): payloads.append(command)
            return await original_create(connection, command, **kwargs)
        monkeypatch.setattr(asyncssh.SSHClientConnection, 'create_process', counted)
        async with ssh_service(sftp_factory=lambda ch: asyncssh.SFTPServer(ch, chroot=str(a).encode()), allow_scp=True) as server_a:
            async with ssh_service(sftp_factory=lambda ch: asyncssh.SFTPServer(ch, chroot=str(b).encode()), allow_scp=True) as server_b:
                snapshot = configuration(load, server_a.port)
                snapshot = replace(snapshot, limits=replace(snapshot.limits,
                    max_concurrent_operations=1, max_operations_per_node=1))
                async with manager_for(snapshot) as (manager, store):
                    sink = JsonlAuditSink(tmp_path / 'cleanup-audit', 1000000, 1, Redactor(snapshot.known_secrets, ()))
                    await sink.start()
                    bootstrap = snapshot.inventory_bootstrap
                    initial = InventoryCandidate(snapshot.nodes, bootstrap.group_names, bootstrap.known_secrets)
                    registry = InventoryRegistry(initial, manager, sink)
                    runner = OperationRunner(sink, sessions=manager, registry=registry)
                    service = TransferService(Catalog(snapshot.nodes), manager, runner)
                    async def paused(sftp, lease, temp, target, overwrite, state, size, item=None, deadline=None):
                        captured.append((lease, temp))
                        entered.set()
                        await gate.wait()
                        raise OperationError('REMOTE_IO_FAILED')
                    monkeypatch.setattr(service, '_publish', paused)
                    state = TransferState('upload', protocol)
                    request = SimpleNamespace(name='node', local_path=str(local), remote_path='/out',
                                              protocol=protocol, recursive=False, overwrite=False)
                    task = asyncio.create_task(runner.run('upload', 'upload', {},
                        lambda ctx: service.execute(request, ctx, state), node_name='node', timeout_s=5,
                        on_cancel=lambda ctx, code: state.result(ctx, code)))
                    try:
                        await asyncio.wait_for(entered.wait(), 2)
                        lease, temporary = captured[0]
                        assert (a / temporary.lstrip('/')).read_bytes() == local.read_bytes()
                        trap = b / temporary.lstrip('/')
                        trap.write_bytes(b'TEST_ONLY_DO_NOT_DELETE')
                        trust = snapshot.state.known_hosts.read_bytes()
                        nodes = () if deleted else (replace(snapshot.nodes[0], port=server_b.port),)
                        candidate = InventoryCandidate(nodes, bootstrap.group_names, bootstrap.known_secrets)
                        prepared = await manager.prepare_inventory(candidate)
                        assert await registry.publish(candidate, prepared)
                        assert snapshot.state.known_hosts.read_bytes() == trust
                        await lease.invalidate()
                        if failure == 'cancel': task.cancel()
                        else: gate.set()
                        if failure == 'cancel':
                            with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(task, 3)
                        else:
                            result = await asyncio.wait_for(task, 3)
                            assert result.error.code == 'REMOTE_IO_FAILED'
                        assert trap.read_bytes() == b'TEST_ONLY_DO_NOT_DELETE'
                        assert not list(a.glob('.ssh-mcp-*')) and not (a / 'out').exists()
                        assert len(server_a.connections) == 2 and not server_b.connections
                        assert len(captured) == 1 and len(payloads) == int(protocol == 'scp')
                        assert not manager._bindings and not manager._leases
                        assert manager._global._value == 1 and not service.lock.locked()
                        assert state.files == state.bytes == 0
                    finally:
                        gate.set()
                        if not task.done(): task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        await sink.aclose()
    asyncio.run(scenario())


@pytest.mark.http_integration
@pytest.mark.ssh_integration
@pytest.mark.parametrize('mode', ['split', 'legacy'])
def test_H1_same_http_session_new_calls_new_inventory_old_command_old_target(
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
                                sid = session_id()
                                tools = await session.list_tools()
                                assert [t.name for t in tools.tools] == ['list_nodes', 'execute_command', 'upload', 'download']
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
                                    assert session_id() == sid and live.snapshot is immutable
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
@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
@pytest.mark.parametrize('failure', ['error', 'cancel'])
def test_T1_download_cleanup_keeps_original_generation_and_local_ownership(
        ssh_service, load, tmp_path, monkeypatch, protocol, failure):
    async def scenario():
        a, b = tmp_path / 'download-A', tmp_path / 'download-B'
        a.mkdir(); b.mkdir()
        (a / 'source').write_bytes(b'TEST_ONLY_ORIGINAL_PAYLOAD')
        (b / 'source').write_bytes(b'TEST_ONLY_NEW_TARGET_TRAP')
        destination = tmp_path / 'not-committed'
        entered, gate = asyncio.Event(), asyncio.Event()
        async with ssh_service(sftp_factory=lambda ch: asyncssh.SFTPServer(ch, chroot=str(a).encode()), allow_scp=True) as server_a:
            async with ssh_service(sftp_factory=lambda ch: asyncssh.SFTPServer(ch, chroot=str(b).encode()), allow_scp=True) as server_b:
                snapshot = configuration(load, server_a.port)
                snapshot = replace(snapshot, limits=replace(snapshot.limits,
                    max_concurrent_operations=1, max_operations_per_node=1))
                async with manager_for(snapshot) as (manager, _):
                    sink = JsonlAuditSink(tmp_path / 'download-audit', 1000000, 1, Redactor(snapshot.known_secrets, ()))
                    await sink.start()
                    bootstrap = snapshot.inventory_bootstrap
                    registry = InventoryRegistry(InventoryCandidate(snapshot.nodes, bootstrap.group_names,
                                                 bootstrap.known_secrets), manager, sink)
                    runner = OperationRunner(sink, sessions=manager, registry=registry)
                    service = TransferService(Catalog(snapshot.nodes), manager, runner)
                    close_local = service._close_local
                    async def paused(local, state, active_error):
                        await close_local(local, state, active_error)
                        entered.set()
                        await gate.wait()
                        raise OperationError('REMOTE_IO_FAILED')
                    monkeypatch.setattr(service, '_close_local', paused)
                    state = TransferState('download', protocol)
                    request = SimpleNamespace(name='node', local_path=str(destination), remote_path='/source',
                                              protocol=protocol, recursive=False, overwrite=False)
                    task = asyncio.create_task(runner.run('download', 'download', {},
                        lambda ctx: service.execute(request, ctx, state), node_name='node', timeout_s=5,
                        on_cancel=lambda ctx, code: state.result(ctx, code)))
                    try:
                        await asyncio.wait_for(entered.wait(), 2)
                        temporary, = list(tmp_path.glob('.ssh-mcp-*'))
                        assert temporary.read_bytes() == b'TEST_ONLY_ORIGINAL_PAYLOAD'
                        old_entry = manager._entries['node']
                        candidate = InventoryCandidate((replace(snapshot.nodes[0], port=server_b.port),),
                                                       bootstrap.group_names, bootstrap.known_secrets)
                        await registry.publish(candidate, await manager.prepare_inventory(candidate))
                        assert old_entry.admissions == 1
                        if failure == 'cancel': task.cancel()
                        else: gate.set()
                        if failure == 'cancel':
                            with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(task, 3)
                        else:
                            assert (await asyncio.wait_for(task, 3)).error.code == 'REMOTE_IO_FAILED'
                        assert not temporary.exists() and not destination.exists()
                        assert (b / 'source').read_bytes() == b'TEST_ONLY_NEW_TARGET_TRAP'
                        assert len(server_a.connections) == 1 and not server_b.connections
                        assert not manager._bindings and not manager._leases
                        assert manager._global._value == 1 and not service.lock.locked()
                    finally:
                        gate.set()
                        if not task.done(): task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        await sink.aclose()
    asyncio.run(scenario())

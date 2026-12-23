"""TASK-013: real HTTP/SDK -> SSH -> audit -> native combined faults.

Request cancellation below explicitly cancels a captured server request owner;
closing a client TCP connection is NOT claimed to cancel a server operation.
"""

import asyncio
from copy import deepcopy
import hashlib
import json

import httpx
import pytest

from conftest import FAKE_PASSWORD, FAKE_TOKEN, FAKE_PASSPHRASE
from cross_module_support import (
    TOOLS, TARGETS, DeadlineControl, NativeObserver, RequestOwner, SinkFault,
    assert_capacity, assert_envelope, assert_gate, assert_owned_settled,
    assert_service_stopped, atomic_replace, native_inputs, raw_call, sdk_client, until,
    capture_operations, assert_safe_rows, run_bounded,
)
from inventory_support import settle_manager
from ssh_protocol_support import ProtocolBarrier
from test_session_http import config
from test_http_integration import protocol_headers

pytestmark = [pytest.mark.http_integration, pytest.mark.ssh_integration]


async def connect(client, live):
    result = await raw_call(client, live.url, 'connect_node', {'name': 'node'})
    assert result['ok'] and not result['audit_warning']
    return result['data']['session_id']


async def execute(client, live, sid, command, code=None):
    return await raw_call(client, live.url, 'execute_command',
                          {'session_id': sid, 'command': command}, code)


async def close(client, live, sid, force=False, code=None):
    return await raw_call(client, live.url, 'close_session',
                          {'session_id': sid, 'force': force}, code)


async def read_prefix(operation, stdout, stderr):
    await until(lambda: tuple(''.join(parts) for parts in operation.state.parts) == (stdout, stderr))


def test_C1_sdk_http_reconnect_and_exact_logical_idle(ssh_service, http_service, monkeypatch):
    async def scenario():
        from ssh_mcp_server.mcp_server import McpAdapter
        clients, headers, seen = [], [], []
        handlers = []
        original = McpAdapter.asgi

        def asgi(adapter, *args):
            application = original(adapter, *args)

            async def observed(scope, receive, send):
                if scope['type'] == 'http':
                    clients.append(scope['client'])
                await application(scope, receive, send)
            return observed
        monkeypatch.setattr(McpAdapter, 'asgi', asgi)
        fault = SinkFault(monkeypatch, 'file')  # observation only, never armed

        async def process(proc):
            handlers.append(asyncio.current_task())
            seen.append(proc.command)
            await proc.stdin.read()
            proc.stdout.write('ok')
            proc.exit(0)

        async with ssh_service(process_factory=process) as ssh:
            async with http_service(config=config(ssh.port, session_idle_timeout_s=1800)) as live:
                manager = live.runner.sessions
                captured = capture_operations(monkeypatch, manager)
                clock = [100.0]
                manager.clock = lambda: clock[0]
                entered, release = asyncio.Event(), asyncio.Event()
                original_reap = manager.reap_once

                async def reap():
                    entered.set()
                    await release.wait()
                    return await original_reap()
                monkeypatch.setattr(manager, 'reap_once', reap)
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    async with sdk_client(live.url, headers) as sdk:
                        assert [t.name for t in (await sdk.list_tools()).tools] == list(TOOLS)
                        assert assert_envelope(await sdk.call_tool('list_nodes'))['ok']
                        a = assert_envelope(await sdk.call_tool('connect_node', {'name': 'node'}))['data']['session_id']
                        clock[0] = 200.0
                        b = assert_envelope(await sdk.call_tool('connect_node', {'name': 'node'}))['data']['session_id']
                        logical_a, logical_b = manager._sessions[a], manager._sessions[b]
                        physical = logical_a.physical
                        assert logical_b.physical is physical
                    first_clients = set(clients)
                    async with sdk_client(live.url, headers) as sdk:
                        assert [t.name for t in (await sdk.list_tools()).tools] == list(TOOLS)
                        assert assert_envelope(await sdk.call_tool('list_nodes'))['ok']
                        assert assert_envelope(await sdk.call_tool('execute_command', {'session_id': b, 'command': 'B-before'}))['ok']
                        assert logical_a.idle_since == 100 and logical_b.idle_since == 200
                        assert bool(manager._sessions.get(a) is logical_a)
                        clock[0] = 1900.0  # A exactly expires; B has 100 seconds left.
                        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                            expired = await execute(client, live, a, 'A-never', 'SESSION_UNAVAILABLE')
                            assert expired['data'] is None
                        assert logical_a.idle_since == 100
                        assert assert_envelope(await sdk.call_tool('execute_command', {'session_id': b, 'command': 'B-after'}))['ok']
                        assert manager._sessions[b] is logical_b and logical_b.physical is physical
                        assert assert_envelope(await sdk.call_tool('close_session', {'session_id': b}))['ok']
                    assert set(clients) - first_clients and len(set(clients)) > 2
                    assert 'Request' in headers and 'Response' in headers
                    assert seen == ['B-before', 'B-after'] and len(ssh.connections) == 1
                    await assert_owned_settled(captured, [physical], manager, live.runner)
                    assert len(captured) == 2
                    await asyncio.wait_for(asyncio.gather(*handlers), 5)
                    fault.delivered()
                    ids = {r.operation_id for r in fault.attempts if getattr(r, 'tool', None) in TOOLS}
                    assert all(fault.events(opid) == ['started', 'finished'] for opid in ids)
                finally:
                    release.set()
            await assert_service_stopped(live, [physical], captured, [ssh])
    asyncio.run(scenario())


def test_C2_raw_state_and_transport_failures_are_envelopes(ssh_service, http_service, monkeypatch):
    async def scenario():
        gate = asyncio.Event()
        async with ssh_service(auth_gate=gate) as ssh:
            async with http_service(config=config(ssh.port)) as live:
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    assert (await client.post(live.url, json={})).status_code == 401
                    bad_origin = dict(protocol_headers(), Origin='https://not-authorized.invalid')
                    assert (await client.post(live.url, headers=bad_origin, json={})).status_code == 403
                    assert (await client.post(live.url + '/missing', headers=protocol_headers(), json={})).status_code == 404
                    malformed = await client.post(live.url, headers=protocol_headers(), json={
                        'jsonrpc': '2.0', 'id': 13, 'method': 'tools/call', 'params': []})
                    assert malformed.status_code == 400 and malformed.text == 'Bad request.'
                    malformed = await client.post(live.url, headers=protocol_headers(), json={
                        'jsonrpc': '2.0', 'id': 13, 'method': 'tools/call',
                        'params': {'name': 'list_nodes', 'arguments': []}})
                    assert malformed.status_code == 200 and 'error' in malformed.json()
                    assert 'result' not in malformed.json()
                    await execute(client, live, 'missing', 'never', 'SESSION_UNAVAILABLE')
                    assert not ssh.connections
                    pending = asyncio.create_task(raw_call(client, live.url, 'connect_node',
                        {'name': 'node'}, 'SSH_CONNECT_FAILED'))
                    try:
                        await asyncio.wait_for(ssh.auth_entered.wait(), 5)
                        ssh.connections[0].abort()
                        gate.set()
                        result = await asyncio.wait_for(asyncio.shield(pending), 5)
                        assert result['data'] is None and not result['audit_warning']
                        assert len(ssh.connections) == 1
                        assert not live.runner.sessions._sessions
                        assert not live.snapshot.state.known_hosts.exists()
                        await settle_manager(live.runner.sessions)
                        assert all(not pool.physicals for pool in live.runner.sessions._pools.values())
                    finally:
                        gate.set()
                        await asyncio.gather(pending, return_exceptions=True)
            await assert_service_stopped(live, servers=[ssh])
        # No process/session handler: the actual server refuses channel-open.
        async with ssh_service() as ssh:
            async with http_service(config=config(ssh.port)) as live:
                captured = capture_operations(monkeypatch, live.runner.sessions)
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    sid = await connect(client, live)
                    logical = live.runner.sessions._sessions[sid]
                    physical = logical.physical
                    result = await execute(client, live, sid, 'channel-refused', 'EXECUTION_FAILED')
                    assert result['data']['exit_code'] is None
                    assert live.runner.sessions._sessions[sid] is logical
                    assert physical.healthy() and len(ssh.connections) == 1
                    assert (await close(client, live, sid))['ok']
                    await assert_owned_settled(captured, [physical], live.runner.sessions, live.runner)
            await assert_service_stopped(live, [physical], captured, [ssh])
    asyncio.run(scenario())


@pytest.mark.parametrize('opening', ['channel', 'exec', 'accepted'])
@pytest.mark.parametrize('stop', ['force', 'timeout', 'request'])
def test_C3_http_protocol_stop_late_opener_keeps_B(ssh_service, http_service, monkeypatch, opening, stop):
    async def scenario():
        b_entered, b_release = asyncio.Event(), asyncio.Event()
        seen, handlers = [], []
        fault = SinkFault(monkeypatch, 'file')
        deadlines = DeadlineControl(monkeypatch)
        request_owner = RequestOwner(monkeypatch, 'uncertain')

        async def process(proc):
            handlers.append(asyncio.current_task())
            seen.append(proc.command)
            if proc.command == 'B-inflight':
                b_entered.set()
                await b_release.wait()
            if proc.command == 'uncertain':
                await proc.wait_closed()
                return
            await proc.stdin.read()
            proc.stdout.write('B-ok')
            proc.exit(0)

        async with ssh_service(process_factory=process) as ssh:
            async with http_service(config=config(ssh.port, max_sessions_per_connection=2,
                    max_connections_per_node=1, command_timeout_s=30)) as live:
                manager = live.runner.sessions
                captured = capture_operations(monkeypatch, manager)
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    a, b = await connect(client, live), await connect(client, live)
                    logical = manager._sessions[a]
                    physical = logical.physical
                    transport = physical.transport.connection
                    assert manager._sessions[b].physical is physical
                    pending_b = asyncio.create_task(execute(client, live, b, 'B-inflight'))
                    await asyncio.wait_for(b_entered.wait(), 5)
                    b_operation = manager._sessions[b].operation
                    barrier = ProtocolBarrier(monkeypatch, ssh, opening, client_connection=transport)
                    barrier.armed = True
                    pending_a = asyncio.create_task(execute(client, live, a, 'uncertain'))
                    try:
                        await asyncio.wait_for(barrier.entered.wait(), 5)
                        operation = logical.operation
                        assert_capacity(manager)
                        assert request_owner.task is not None and request_owner.task is not operation.worker
                        assert operation.attempt.opener is barrier.openers[0]
                        if opening == 'exec':
                            assert barrier.exec_received and not barrier.ack_sent and not operation.attempt.accepted
                        if opening == 'accepted':
                            assert barrier.callbacks == [(True, True)]
                        await execute(client, live, a, 'never', 'SESSION_BUSY')
                        await close(client, live, a, code='SESSION_BUSY')
                        assert operation.cancel_reason is None
                        if stop == 'request':
                            # Explicit fault injection into the actual HTTP server request task.
                            request_owner.task.cancel()
                            pending_a.cancel()
                            await asyncio.gather(pending_a, return_exceptions=True)
                            await until(lambda: operation.cancel_reason == 'OPERATION_CANCELLED')
                        elif stop == 'timeout':
                            deadlines.expire(operation)
                            result = await asyncio.wait_for(asyncio.shield(pending_a), 5)
                            assert result['error']['code'] == 'OPERATION_TIMEOUT' and result['data']['timed_out']
                        else:
                            closed = await close(client, live, a, force=True)
                            if opening != 'exec':
                                assert closed['error']['code'] == 'SESSION_CLOSE_FAILED'
                            result = await asyncio.wait_for(asyncio.shield(pending_a), 5)
                            assert result['error']['code'] == 'OPERATION_CANCELLED'
                            assert result['data']['remote_process_may_continue'] and not pending_a.cancelled()
                        if opening != 'exec':
                            await asyncio.wait_for(asyncio.shield(operation.result), 5)
                            assert manager._sessions[a] is logical and logical.state == 'CLOSING'
                            assert not operation.terminal.done() and not operation.attempt.opener.done()
                            assert operation.resources is not None and not operation.resources.done()
                            await until(lambda: operation.finalizer is not None)
                            assert not operation.finalizer.done() and operation.finalizer in manager._tasks
                            assert not operation.attempt.settled.done() and not operation.attempt.opener.cancelled()
                            assert logical in physical.ids and len(physical.ids) == 2
                            assert manager._tasks - {manager._reaper}
                            await execute(client, live, a, 'never', 'SESSION_CLOSING')
                            await close(client, live, a, True, 'SESSION_CLOSE_FAILED')
                            owner = logical.close_task
                            assert owner in manager._tasks and not owner.done()
                            await close(client, live, a, True, 'SESSION_CLOSE_FAILED')
                            assert logical.close_task is owner
                            await raw_call(client, live.url, 'connect_node', {'name': 'node'}, 'NODE_CAPACITY_EXCEEDED')
                        assert_capacity(manager)
                        assert physical.healthy() and not pending_b.done()
                        b_release.set()
                        assert (await pending_b)['data']['stdout'] == 'B-ok'
                        assert (await execute(client, live, b, 'B-after'))['ok']
                        assert manager._sessions[b].physical is physical
                        assert physical.transport.connection is transport and len(ssh.connections) == 1
                        assert barrier.exec_requests.count('uncertain') == (0 if opening == 'channel' else 1)
                        barrier.release()
                        await asyncio.wait_for(asyncio.shield(operation.terminal), 5)
                        await settle_manager(manager)
                        if a in manager._sessions:
                            assert (await close(client, live, a))['ok']
                        c = await connect(client, live)
                        assert manager._sessions[c].physical is physical
                        assert (await close(client, live, b))['ok']
                        assert (await close(client, live, c))['ok']
                        await assert_owned_settled(captured, [physical], manager, live.runner)
                        assert len(captured) == 3
                        assert fault.events(operation.context.operation_id) == ['started', 'finished']
                        assert barrier.exec_requests.count('uncertain') <= 1 and len(barrier.openers) == 1
                        if opening == 'channel':
                            assert barrier.exec_requests.count('uncertain') == 0
                        assert not operation.attempt.opener.cancelled()
                        assert seen.count('uncertain') <= 1
                        await asyncio.wait_for(asyncio.gather(*handlers), 5)
                    finally:
                        b_release.set()
                        await barrier.aclose()
                        for task in (pending_a, pending_b):
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(pending_a, pending_b, return_exceptions=True)
            await assert_service_stopped(live, [physical], captured, [ssh])
    run_bounded(scenario)


@pytest.mark.parametrize('mode', ['split', 'legacy'])
def test_C4_native_metadata_identity_and_cross_revision_capacity(
        ssh_service, http_service, write_config, tmp_path, monkeypatch, mode):
    async def scenario():
        observer = NativeObserver(monkeypatch)
        old_entered, old_release = asyncio.Event(), asyncio.Event()
        close_entered, close_release = asyncio.Event(), asyncio.Event()
        calls, handlers = [], []
        new_password = 'TEST_ONLY_C4_NEW_PASSWORD'

        async def old_process(proc):
            handlers.append(asyncio.current_task())
            calls.append(('A', proc.command))
            await proc.stdin.read()
            old_entered.set()
            await old_release.wait()
            proc.stdout.write('A-old')
            proc.exit(0)

        async def new_process(proc):
            handlers.append(asyncio.current_task())
            calls.append(('N', proc.command))
            await proc.stdin.read()
            proc.stdout.write('N-new')
            proc.exit(0)

        async with ssh_service(process_factory=old_process) as a, ssh_service(
                process_factory=new_process, password=new_password) as n:
            document = config(a.port)
            document.pop('limits')
            service_path, path, env = native_inputs(write_config, tmp_path, document, mode,
                max_sessions_per_connection=1, max_connections_per_node=2)
            async with http_service(config_path=service_path, env_file=env) as live:
                await observer.attach(live)
                manager = live.runner.sessions
                captured = capture_operations(monkeypatch, manager)
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    sid = await connect(client, live)
                    logical = manager._sessions[sid]
                    physical = logical.physical
                    revision, idle = physical.revision, logical.idle_since
                    trust = live.snapshot.state.known_hosts.read_bytes()
                    metadata = deepcopy(document)
                    metadata['groups'][0]['nodes'][0].update(description='metadata', tags=['new'])
                    await observer.publish(path, metadata)
                    assert manager._sessions[sid] is logical and logical.physical is physical
                    assert physical.revision is revision and logical.idle_since == idle
                    async with sdk_client(live.url) as sdk:
                        listing = assert_envelope(await sdk.call_tool('list_nodes'))
                        assert listing['data']['nodes'][0]['description'] == 'metadata'
                        assert listing['data']['nodes'][0]['tags'] == ['new']
                    assert_capacity(manager)
                    assert live.snapshot.state.known_hosts.read_bytes() == trust
                    pending = asyncio.create_task(execute(client, live, sid, 'old-command'))
                    try:
                        await asyncio.wait_for(old_entered.wait(), 5)
                        operation = logical.operation
                        original_wait = physical.transport.wait_closed

                        async def wait_closed():
                            close_entered.set()
                            await close_release.wait()
                            await original_wait()
                        monkeypatch.setattr(physical.transport, 'wait_closed', wait_closed)
                        changed = deepcopy(metadata)
                        changed['groups'][0]['defaults'].update(port=n.port, password={'value': new_password})
                        await observer.publish(path, changed)
                        assert live.snapshot.state.known_hosts.read_bytes() == trust
                        await execute(client, live, sid, 'never', 'SESSION_UNAVAILABLE')
                        fresh_id = await connect(client, live)
                        fresh = manager._sessions[fresh_id]
                        assert fresh.physical is not physical
                        assert (await execute(client, live, fresh_id, 'new-command'))['data']['stdout'] == 'N-new'
                        assert live.snapshot.state.known_hosts.read_bytes() != trust
                        new_trust = live.snapshot.state.known_hosts.read_bytes()
                        assert_capacity(manager)
                        assert len(manager._pools['node'].physicals) == 2
                        await raw_call(client, live.url, 'connect_node', {'name': 'node'}, 'NODE_CAPACITY_EXCEEDED')
                        assert not pending.done() and operation.cancel_reason is None
                        old_release.set()
                        assert (await pending)['data']['stdout'] == 'A-old'
                        await asyncio.wait_for(close_entered.wait(), 5)
                        assert sid not in manager._sessions and physical in manager._pools['node'].physicals
                        assert not physical.close_task.done()
                        await raw_call(client, live.url, 'connect_node', {'name': 'node'}, 'NODE_CAPACITY_EXCEEDED')
                        assert manager._sessions[fresh_id] is fresh and fresh.physical.healthy()
                        close_release.set()
                        await settle_manager(manager)
                        assert physical not in manager._pools['node'].physicals
                        assert (await execute(client, live, fresh_id, 'after'))['data']['stdout'] == 'N-new'
                        c = await connect(client, live)
                        third = manager._sessions[c].physical
                        assert third is not fresh.physical
                        assert (await close(client, live, c))['ok']
                        assert (await close(client, live, fresh_id))['ok']
                        assert live.snapshot.state.known_hosts.read_bytes() == new_trust
                        assert operation.node.port == a.port
                        rows = [json.loads(line) for line in live.sink.path.read_text(encoding='utf-8').splitlines()]
                        events = [r for r in rows if r.get('operation_id') == operation.context.operation_id]
                        assert [r['event'] for r in events] == ['started', 'finished']
                        assert all(r['session_ref'] == hashlib.sha256(sid.encode()).hexdigest() for r in events)
                        assert calls == [('A', 'old-command'), ('N', 'new-command'), ('N', 'after')]
                        await assert_owned_settled(captured, [physical, fresh.physical, third], manager, live.runner)
                        assert len(captured) == 3
                        await asyncio.wait_for(asyncio.gather(*handlers), 5)
                    finally:
                        old_release.set()
                        close_release.set()
                        await asyncio.gather(pending, return_exceptions=True)
            await assert_service_stopped(live, [physical, fresh.physical, third], captured, [a, n])
    asyncio.run(scenario())


@pytest.mark.parametrize('candidate', ['half-json', 'invalid-schema'])
def test_C4_native_halfwrite_invalid_candidate_preserves_snapshot(
        ssh_service, http_service, write_config, tmp_path, monkeypatch, candidate):
    async def scenario():
        observer = NativeObserver(monkeypatch)
        seen = []

        async def process(proc):
            seen.append(proc.command)
            await proc.stdin.read()
            proc.stdout.write('old-ok')
            proc.exit(0)

        async with ssh_service(process_factory=process) as ssh:
            document = config(ssh.port)
            document.pop('limits')
            service_path, path, env = native_inputs(write_config, tmp_path, document)
            async with http_service(config_path=service_path, env_file=env) as live:
                await observer.attach(live)
                manager = live.runner.sessions
                captured = capture_operations(monkeypatch, manager)
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    sid = await connect(client, live)
                    logical = manager._sessions[sid]
                    physical = logical.physical
                    idle = logical.idle_since
                    current = live.runner.registry.current
                    secrets = live.sink.redactor._secrets
                    trust = live.snapshot.state.known_hosts.read_bytes()
                    invalid = deepcopy(document)
                    invalid['groups'][0]['defaults']['password'] = {'value': ['TEST_ONLY_INVALID_SECRET']}
                    await observer.reject(path, b'{"groups":[' if candidate == 'half-json' else invalid)
                    assert live.runner.registry.current is current
                    assert live.runner.registry.current.catalog is current.catalog
                    assert live.sink.redactor._secrets == secrets
                    assert manager._sessions[sid] is logical and logical.physical is physical
                    assert logical.idle_since == idle and physical.revision.accepting
                    assert live.snapshot.state.known_hosts.read_bytes() == trust
                    assert len(ssh.connections) == 1
                    assert (await execute(client, live, sid, 'still-old'))['ok']
                    recovered = deepcopy(document)
                    recovered['groups'][0]['nodes'][0]['tags'] = ['recovered']
                    await observer.publish(path, recovered)
                    assert manager._sessions[sid] is logical
                    assert (await raw_call(client, live.url, 'list_nodes'))['data']['nodes'][0]['tags'] == ['recovered']
                    assert (await close(client, live, sid))['ok']
                    assert seen == ['still-old']
                    await assert_owned_settled(captured, [physical], manager, live.runner)
                    assert len(captured) == 1
            await assert_service_stopped(live, [physical], captured, [ssh])
    asyncio.run(scenario())


@pytest.mark.parametrize('target', TARGETS)
@pytest.mark.parametrize('tool,case', [(tool, 'idle') for tool in TOOLS] + [('close_session', 'busy-force')])
def test_C5_http_started_sink_failure_has_zero_remote_effects(
        ssh_service, http_service, monkeypatch, target, tool, case):
    async def scenario():
        fault = SinkFault(monkeypatch, target, phase='flush' if target.endswith('console') else 'write')
        entered, release = asyncio.Event(), asyncio.Event()
        seen, handlers, operations, physicals = [], [], [], []

        async def process(proc):
            handlers.append(asyncio.current_task())
            seen.append(proc.command)
            await proc.stdin.read()
            entered.set()
            await release.wait()
            proc.stdout.write('not-cancelled')
            proc.exit(0)

        async with ssh_service(process_factory=process) as ssh:
            document = config(ssh.port)
            document['logging'] = {'destination': fault.destination}
            async with http_service(config=document) as live:
                manager = live.runner.sessions
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    sid = await connect(client, live) if tool in ('execute_command', 'close_session', 'set_switch_privilege') else 'unknown'
                    logical = manager._sessions.get(sid)
                    if logical is not None:
                        physicals.append(logical.physical)
                    pending = None
                    try:
                        if case == 'busy-force':
                            pending = asyncio.create_task(execute(client, live, sid, 'inflight'))
                            await asyncio.wait_for(entered.wait(), 5)
                            operation = logical.operation
                            operations.append(operation)
                        idle = logical.idle_since if logical else None
                        before = len(seen), len(ssh.connections)
                        args = {'list_nodes': {}, 'connect_node': {'name': 'node'},
                            'execute_command': {'session_id': sid, 'command': 'never'},
                            'close_session': {'session_id': sid, 'force': case == 'busy-force'},
                            'set_switch_privilege': {'session_id': sid, 'enabled': True},
                            'list_switch_command': {'name': 'node'}}[tool]
                        fault.arm(tool, 'started')
                        result = await raw_call(client, live.url, tool, args, 'AUDIT_UNAVAILABLE')
                        assert result['data'] is None and not result['audit_warning']
                        assert fault.events(result['operation_id']) == ['started']
                        fault.assert_delivery(result['operation_id'], 'started')
                        assert before == (len(seen), len(ssh.connections))
                        assert_capacity(manager)
                        if logical:
                            assert manager._sessions[sid] is logical and logical.idle_since == idle
                            assert logical.close_reservation is None and logical.physical.healthy()
                            assert logical.close_task is None
                            assert not logical.physical.reservations
                            if pending:
                                assert operation.cancel_reason is None and not operation.worker.done()
                            else:
                                assert logical.state == 'IDLE' and logical.operation is None
                        else:
                            assert not manager._sessions
                            assert all(not pool.physicals for pool in manager._pools.values())
                        await assert_gate(client, live, sid, seen, ssh.connections)
                        if pending:
                            release.set()
                            result = await asyncio.wait_for(asyncio.shield(pending), 5)
                            assert result['ok'] and result['data']['stdout'] == 'not-cancelled'
                            assert result['audit_warning'] is target.endswith('console')
                            assert fault.events(operation.context.operation_id) == ['started', 'finished']
                    finally:
                        release.set()
                        if pending:
                            await asyncio.gather(pending, return_exceptions=True)
            await assert_service_stopped(live, physicals, operations, [ssh])
            await asyncio.wait_for(asyncio.gather(*handlers), 5)
    asyncio.run(scenario())


@pytest.mark.parametrize('target', TARGETS)
@pytest.mark.parametrize('outcome', ['success', 'nonzero', 'timeout', 'force'])
def test_C6_http_finished_sink_failure_preserves_outcome_and_closes_gate(
        ssh_service, http_service, monkeypatch, capsys, target, outcome):
    async def scenario():
        fault = SinkFault(monkeypatch, target, phase='flush' if target.endswith('console') else 'write')
        deadlines = DeadlineControl(monkeypatch)
        entered, release = asyncio.Event(), asyncio.Event()
        seen, handlers = [], []
        stdout, stderr = 'confirmed-out-' + FAKE_PASSWORD, 'confirmed-err-中文'

        async def process(proc):
            handlers.append(asyncio.current_task())
            seen.append(proc.command)
            await proc.stdin.read()
            proc.stdout.write(stdout)
            proc.stderr.write(stderr)
            entered.set()
            if outcome in ('timeout', 'force'):
                await proc.wait_closed()
            else:
                await release.wait()
                proc.exit(7 if outcome == 'nonzero' else 0)

        async with ssh_service(process_factory=process) as ssh:
            document = config(ssh.port, command_timeout_s=30)
            document['logging'] = {'destination': fault.destination}
            async with http_service(config=document) as live:
                manager = live.runner.sessions
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    sid = await connect(client, live)
                    physical = manager._sessions[sid].physical
                    fault.arm('execute_command', 'finished', command='outcome')
                    pending = asyncio.create_task(execute(client, live, sid, 'outcome'))
                    try:
                        await asyncio.wait_for(entered.wait(), 5)
                        operation = manager._sessions[sid].operation
                        await read_prefix(operation, stdout, stderr)
                        if outcome == 'timeout':
                            deadlines.expire(operation)
                        elif outcome == 'force':
                            assert (await close(client, live, sid, True))['ok']
                        else:
                            release.set()
                        result = await asyncio.wait_for(asyncio.shield(pending), 5)
                        code = {'success': None, 'nonzero': 'REMOTE_EXIT_NONZERO',
                                'timeout': 'OPERATION_TIMEOUT', 'force': 'OPERATION_CANCELLED'}[outcome]
                        assert result['ok'] is (code is None)
                        assert (result['error']['code'] if result['error'] else None) == code
                        assert result['audit_warning'] and not pending.cancelled()
                        assert result['operation_id'] == operation.context.operation_id == fault.operation_id
                        data = result['data']
                        assert (data['stdout'], data['stderr']) == (stdout, stderr)  # do not redact command output
                        assert data['exit_code'] == {'success': 0, 'nonzero': 7}.get(outcome)
                        assert data['timed_out'] is (outcome == 'timeout') and not data['output_limited']
                        # The public DTO conservatively defaults this flag to true, even on exit 0.
                        assert data['remote_process_may_continue'] is True
                        assert fault.events(result['operation_id']) == ['started', 'finished']
                        fault.assert_delivery(result['operation_id'], 'finished')
                        await assert_gate(client, live, sid, seen, ssh.connections)
                        assert seen == ['outcome'] and len(ssh.connections) == 1
                        for row in fault.file_rows + fault.console_rows:
                            assert FAKE_PASSWORD not in json.dumps(row) and sid not in json.dumps(row)
                    finally:
                        release.set()
                        await asyncio.gather(pending, return_exceptions=True)
            await assert_service_stopped(live, [physical], [operation], [ssh])
            await asyncio.wait_for(asyncio.gather(*handlers), 5)
    asyncio.run(scenario())
    diagnostic = capsys.readouterr().err
    assert 'PRIVATE_DIAGNOSTIC' not in diagnostic and FAKE_PASSWORD not in diagnostic


@pytest.mark.parametrize('target', TARGETS)
@pytest.mark.parametrize('tool', ['connect_node', 'close_session'])
def test_C7_http_finished_failure_preserves_committed_connect_and_close(
        ssh_service, http_service, monkeypatch, target, tool):
    async def scenario():
        fault = SinkFault(monkeypatch, target)
        async with ssh_service() as ssh:
            document = config(ssh.port)
            document['logging'] = {'destination': fault.destination}
            async with http_service(config=document) as live:
                manager = live.runner.sessions
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    if tool == 'close_session':
                        sid = await connect(client, live)
                        physical = manager._sessions[sid].physical
                    fault.arm(tool, 'finished')
                    result = await raw_call(client, live.url, tool,
                        {'name': 'node'} if tool == 'connect_node' else {'session_id': sid})
                    assert result['ok'] and result['error'] is None and result['audit_warning']
                    if tool == 'connect_node':
                        sid = result['data']['session_id']
                        logical = manager._sessions[sid]
                        physical = logical.physical
                        assert physical.healthy() and logical in physical.ids and logical.state == 'IDLE'
                        assert live.snapshot.state.known_hosts.exists()
                    else:
                        assert result['data'] == {'session_id': sid, 'closed': True}
                        assert sid not in manager._sessions
                        await assert_owned_settled([], [physical], manager, live.runner)
                    assert fault.events(result['operation_id']) == ['started', 'finished']
                    fault.assert_delivery(result['operation_id'], 'finished')
                    await assert_gate(client, live, sid, [], ssh.connections)
                    assert len(ssh.connections) == 1
            await assert_service_stopped(live, [physical], servers=[ssh])
    asyncio.run(scenario())


@pytest.mark.parametrize('destination', ['file', 'console', 'both'])
def test_C8_native_secret_union_late_opener_and_finished_sink_failure(
        ssh_service, http_service, write_config, tmp_path, monkeypatch, capsys, keys, destination):
    async def scenario():
        fault = SinkFault(monkeypatch, 'both-console' if destination == 'both' else destination, phase='flush')
        observer = NativeObserver(monkeypatch)
        deadlines = DeadlineControl(monkeypatch)
        new_password = 'TEST_ONLY_C8_NEW_PASSWORD'
        old_secrets = (FAKE_PASSWORD, FAKE_TOKEN, FAKE_PASSPHRASE, str(keys[1]),
                       keys[1].read_text(encoding='utf-8'))
        all_secrets = (*old_secrets, new_password, str(keys[0]), keys[0].read_text(encoding='utf-8'))
        old_command = 'old-inert ' + ' '.join(old_secrets)
        new_command = 'new-inert ' + ' '.join(all_secrets)
        calls, handlers = [], []

        async def old_process(proc):
            handlers.append(asyncio.current_task())
            calls.append(('A', proc.command))
            await proc.wait_closed()

        async def new_process(proc):
            handlers.append(asyncio.current_task())
            calls.append(('N', proc.command))
            await proc.stdin.read()
            proc.stdout.write(new_command)  # output intentionally retains known secrets
            proc.exit(0)

        async with ssh_service(process_factory=old_process) as a, ssh_service(
                process_factory=new_process, password=new_password) as n:
            document = config(a.port)
            document.pop('limits')
            document['groups'][0]['defaults'].update(private_key=str(keys[1]),
                passphrase={'value': FAKE_PASSPHRASE})
            service_path, path, env = native_inputs(write_config, tmp_path, document,
                max_sessions_per_connection=1, max_connections_per_node=2, command_timeout_s=30)
            service = json.loads(service_path.read_text(encoding='utf-8'))
            service['logging'] = {'destination': destination}
            atomic_replace(service_path, service)
            async with http_service(config_path=service_path, env_file=env) as live:
                await observer.attach(live)
                manager = live.runner.sessions
                captured = capture_operations(monkeypatch, manager)
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    sid = await connect(client, live)
                    logical = manager._sessions[sid]
                    physical = logical.physical
                    barrier = ProtocolBarrier(monkeypatch, a, 'accepted', command=old_command,
                                              client_connection=physical.transport.connection)
                    barrier.armed = True
                    pending = asyncio.create_task(execute(client, live, sid, old_command))
                    try:
                        await asyncio.wait_for(barrier.entered.wait(), 5)
                        operation = logical.operation
                        changed = deepcopy(document)
                        changed['groups'][0]['defaults'].update(port=n.port, password={'value': new_password})
                        # Generated fake private-key material also joins the live redactor.
                        changed['groups'][0]['defaults'].update(private_key=str(keys[0]), passphrase=None)
                        await observer.publish(path, changed)
                        current = live.runner.registry.current
                        union = live.sink.redactor._secrets
                        assert bool(set(all_secrets).issubset(union))
                        async with sdk_client(live.url) as sdk:
                            listing = assert_envelope(await sdk.call_tool('list_nodes'))
                            assert_safe_rows([listing], all_secrets)
                            fresh_id = assert_envelope(await sdk.call_tool('connect_node', {'name': 'node'}))['data']['session_id']
                            fresh = manager._sessions[fresh_id]
                            result = assert_envelope(await sdk.call_tool('execute_command', {'session_id': fresh_id, 'command': new_command}))
                            assert bool(result['data']['stdout'] == new_command) and result['ok']
                        await raw_call(client, live.url, 'connect_node', {'name': 'node'}, 'NODE_CAPACITY_EXCEEDED')
                        assert_capacity(manager)
                        file_rows, console_rows = fault.delivered()
                        assert_safe_rows(file_rows + console_rows, (*all_secrets, sid, fresh_id))
                        if destination == 'both':
                            assert fault.file_rows == fault.console_rows
                        fault.diagnostic = ' '.join((*all_secrets, sid, 'PRIVATE_DIAGNOSTIC'))
                        fault.arm('execute_command', 'finished', operation_id=operation.context.operation_id)
                        deadlines.expire(operation)
                        result = await asyncio.wait_for(asyncio.shield(pending), 5)
                        assert result['error']['code'] == 'OPERATION_TIMEOUT' and result['audit_warning']
                        assert_safe_rows([result], (*all_secrets, sid, fresh_id, 'PRIVATE_DIAGNOSTIC'))
                        assert result['data']['stdout'] == result['data']['stderr'] == ''
                        assert result['data']['timed_out'] and result['data']['exit_code'] is None
                        assert logical.state == 'CLOSING' and manager._sessions[sid] is logical
                        assert not operation.terminal.done() and not operation.attempt.opener.done()
                        assert operation.resources in manager._tasks and not operation.resources.done()
                        assert operation.finalizer in manager._tasks and not operation.finalizer.done()
                        assert logical.close_task in manager._tasks and not operation.attempt.settled.done()
                        assert physical in manager._pools['node'].physicals
                        assert fresh.physical.healthy() and len(manager._pools['node'].physicals) == 2
                        fault.assert_delivery(result['operation_id'], 'finished')
                        assert fault.events(result['operation_id']) == ['started', 'finished']
                        await assert_gate(client, live, fresh_id, calls, n.connections)
                        # A real native candidate is prepared after the audit trip, but cannot publish.
                        publication_done = asyncio.Event()
                        original_publish = live.runner.registry.publish
                        publications = []

                        async def publish(*args, **kwargs):
                            result = await original_publish(*args, **kwargs)
                            publications.append(result)
                            publication_done.set()
                            return result
                        monkeypatch.setattr(live.runner.registry, 'publish', publish)
                        changed['groups'][0]['nodes'][0]['tags'] = ['blocked-after-trip']
                        hints = len(observer.hints)
                        atomic_replace(path, changed)
                        await until(lambda: len(observer.hints) > hints)
                        await asyncio.wait_for(publication_done.wait(), 5)
                        assert publications == [False]
                        assert live.runner.registry.current is current and live.sink.redactor._secrets == union
                        barrier.release()
                        await asyncio.wait_for(asyncio.shield(operation.terminal), 5)
                        await settle_manager(manager)
                        assert physical not in manager._pools['node'].physicals
                        assert manager._sessions[fresh_id] is fresh and fresh.physical.healthy()
                        assert barrier.exec_requests.count(old_command) == 1
                        assert bool(calls == [('A', old_command), ('N', new_command)])
                        file_rows, console_rows = fault.delivered()
                        assert_safe_rows(file_rows + console_rows, (*all_secrets, sid, fresh_id, 'PRIVATE_DIAGNOSTIC'))
                    finally:
                        await barrier.aclose()
                        await asyncio.gather(pending, return_exceptions=True)
            await assert_service_stopped(live, [physical, fresh.physical], captured, [a, n])
            assert len(captured) == 2
            await asyncio.wait_for(asyncio.gather(*handlers), 5)
        assert_safe_rows([capsys.readouterr().err], (*all_secrets, sid, fresh_id, 'PRIVATE_DIAGNOSTIC'))
    asyncio.run(scenario())
    diagnostics = capsys.readouterr().err
    assert all(secret not in diagnostics for secret in (FAKE_PASSWORD, 'TEST_ONLY_C8_NEW_PASSWORD', 'PRIVATE_DIAGNOSTIC'))


def test_C9_repeated_disconnect_native_reload_shutdown_has_no_owned_leaks(
        ssh_service, http_service, write_config, tmp_path, monkeypatch):
    async def scenario():
        observer = NativeObserver(monkeypatch)
        fault = SinkFault(monkeypatch, 'file')
        entered = {command: asyncio.Event() for command in ('A-inflight', 'B-inflight')}
        seen, handlers, operations, physicals = [], [], [], []

        async def process(proc):
            handlers.append(asyncio.current_task())
            seen.append(proc.command)
            await proc.stdin.read()
            proc.stdout.write('out-' + proc.command)
            proc.stderr.write('err-' + proc.command)
            if proc.command in entered:
                entered[proc.command].set()
                await proc.wait_closed()
            else:
                proc.exit(0)

        async with ssh_service(process_factory=process) as a, ssh_service(process_factory=process) as n:
            document = config(a.port)
            document.pop('limits')
            service_path, path, env = native_inputs(write_config, tmp_path, document,
                max_sessions_per_connection=2, max_connections_per_node=2, command_timeout_s=30)
            async with http_service(config_path=service_path, env_file=env) as live:
                await observer.attach(live)
                manager = live.runner.sessions
                captured = capture_operations(monkeypatch, manager)
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    for index in range(10):
                        sid = await connect(client, live)
                        physicals.append(manager._sessions[sid].physical)
                        result = await execute(client, live, sid, 'cycle-' + str(index))
                        assert result['ok'] and result['data']['stdout'] == 'out-cycle-' + str(index)
                        assert (await close(client, live, sid))['ok']
                        await assert_owned_settled(captured, physicals, manager, live.runner)
                        assert len(captured) == index + 1
                    ids = [await connect(client, live) for _ in range(2)]
                    physical = manager._sessions[ids[0]].physical
                    physicals.append(physical)
                    assert manager._sessions[ids[1]].physical is physical
                    requests = [asyncio.create_task(execute(client, live, sid, command))
                                for sid, command in zip(ids, entered)]
                    try:
                        for event in entered.values():
                            await asyncio.wait_for(event.wait(), 5)
                        operations = [manager._sessions[sid].operation for sid in ids]
                        for operation, command in zip(operations, entered):
                            await read_prefix(operation, 'out-' + command, 'err-' + command)
                        a.connections[-1].abort()
                        results = await asyncio.wait_for(asyncio.gather(*requests), 5)
                        for result, operation, command in zip(results, operations, entered):
                            assert result['error']['code'] == 'EXECUTION_FAILED' and not result['audit_warning']
                            assert (result['data']['stdout'], result['data']['stderr']) == ('out-' + command, 'err-' + command)
                            assert result['data']['exit_code'] is None and not result['data']['timed_out']
                            assert result['data']['remote_process_may_continue']
                            assert fault.events(operation.context.operation_id) == ['started', 'finished']
                        for sid in ids:
                            await execute(client, live, sid, 'never', 'SESSION_UNAVAILABLE')
                        await assert_owned_settled(captured, physicals, manager, live.runner)
                        count = len(a.connections)
                        sid = await connect(client, live)
                        fresh = manager._sessions[sid]
                        physicals.append(fresh.physical)
                        assert fresh.physical is not physical and len(a.connections) == count + 1
                        metadata = deepcopy(document)
                        metadata['groups'][0]['nodes'][0]['tags'] = ['metadata']
                        await observer.publish(path, metadata)
                        assert manager._sessions[sid] is fresh
                        changed = deepcopy(metadata)
                        changed['groups'][0]['defaults']['port'] = n.port
                        await observer.publish(path, changed)
                        await execute(client, live, sid, 'never', 'SESSION_UNAVAILABLE')
                        await settle_manager(manager)
                        newest = await connect(client, live)
                        physicals.append(manager._sessions[newest].physical)
                        assert (await execute(client, live, newest, 'new-explicit'))['ok']
                        # Native candidate preparation races the real service shutdown epoch.
                        prepare_entered, prepare_release = asyncio.Event(), asyncio.Event()
                        original_prepare = manager.prepare_inventory

                        async def prepare(candidate):
                            prepare_entered.set()
                            try:
                                await asyncio.shield(prepare_release.wait())
                            except asyncio.CancelledError:
                                await prepare_release.wait()
                            return await original_prepare(candidate)
                        monkeypatch.setattr(manager, 'prepare_inventory', prepare)
                        before = live.runner.registry.current
                        changed['groups'][0]['nodes'][0]['tags'] = ['must-not-publish']
                        atomic_replace(path, changed)
                        await asyncio.wait_for(prepare_entered.wait(), 5)
                        live.server.should_exit = True
                        try:
                            await until(lambda: live.runner.reloader._stopping and live.runner._stopping)
                            prepare_release.set()
                            await asyncio.wait_for(asyncio.shield(live.task), 5)
                            assert live.runner.registry.current is before
                        finally:
                            prepare_release.set()
                        assert seen.count('A-inflight') == seen.count('B-inflight') == 1
                        assert seen[-1] == 'new-explicit' and 'never' not in seen
                    finally:
                        await asyncio.gather(*requests, return_exceptions=True)
            await assert_service_stopped(live, physicals, captured, [a, n])
            assert len(captured) == 13
            await asyncio.wait_for(asyncio.gather(*handlers), 5)
    asyncio.run(scenario())

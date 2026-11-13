"""Real SSH exec and three cancellation windows keep transport B isolated."""

import asyncio
from dataclasses import replace
import time

import asyncssh
import pytest

from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.mcp_server import McpAdapter
from ssh_mcp_server.operations import OperationRunner
from test_commands import Sink, tool
from test_sessions import checkpoint, invariants
from test_ssh_integration import configuration, manager_for
from inventory_support import settle_manager
from ssh_protocol_support import ProtocolBarrier

pytestmark = pytest.mark.ssh_integration


@pytest.mark.parametrize('opening', ['channel', 'exec', 'accepted'])
@pytest.mark.parametrize('stop', ['force', 'timeout', 'request'])
def test_three_real_windows_keep_same_transport_B(ssh_service, load, monkeypatch, opening, stop):
    async def scenario():
        b_entered, b_release = asyncio.Event(), asyncio.Event()
        seen, handlers = [], set()
        async def process(proc):
            task = asyncio.current_task()
            handlers.add(task)
            try:
                seen.append(proc.command)
                if proc.command == 'B-inflight':
                    b_entered.set()
                    await b_release.wait()
                if proc.command == 'uncertain':
                    proc.stdout.write('prefix')
                    await proc.wait_closed()
                    return
                await proc.stdin.read()
                proc.stdout.write('B-ok')
                proc.exit(0)
            finally:
                handlers.discard(task)
        async with ssh_service(process_factory=process) as server:
            snapshot = configuration(load, server.port)
            snapshot = replace(snapshot, limits=replace(snapshot.limits,
                command_timeout_s=5, shutdown_grace_s=0.04))
            async with manager_for(snapshot) as (manager, _):
                sink = Sink()
                runner = OperationRunner(sink, sessions=manager)
                adapter = McpAdapter(snapshot, Catalog(snapshot.nodes), runner)
                a = (await tool(adapter, 'connect_node', {'name': 'node'}))['data']['session_id']
                b = (await tool(adapter, 'connect_node', {'name': 'node'}))['data']['session_id']
                physical = manager._sessions[a].physical
                assert manager._sessions[b].physical is physical
                # B has a longer independently admitted deadline than timed A.
                b_task = asyncio.create_task(tool(adapter, 'execute_command', {'session_id': b, 'command': 'B-inflight'}))
                await asyncio.wait_for(b_entered.wait(), 2)
                if stop == 'timeout':
                    adapter.snapshot = replace(snapshot, limits=replace(snapshot.limits, command_timeout_s=0.15))
                barrier = ProtocolBarrier(monkeypatch, server, opening)
                barrier.armed = True
                a_task = asyncio.create_task(tool(adapter, 'execute_command', {'session_id': a, 'command': 'uncertain'}))
                a_operation = None
                try:
                    await asyncio.wait_for(barrier.entered.wait(), 2)
                    a_operation = manager._sessions[a].operation
                    assert a_operation.worker is not a_task
                    if opening == 'exec':
                        assert barrier.exec_received and not barrier.ack_sent
                        assert not a_operation.attempt.accepted
                    normal = await tool(adapter, 'close_session', {'session_id': a})
                    assert normal['error']['code'] == 'SESSION_BUSY' and a_operation.cancel_reason is None
                    if stop == 'request':
                        a_task.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await a_task
                    elif stop == 'force':
                        started = time.monotonic()
                        closed = await tool(adapter, 'close_session', {'session_id': a, 'force': True})
                        assert time.monotonic() - started < 1
                        if opening in {'channel', 'accepted'}:
                            assert closed['error']['code'] == 'SESSION_CLOSE_FAILED'
                        cancelled = await asyncio.wait_for(a_task, 2)
                        assert cancelled['error']['code'] == 'OPERATION_CANCELLED'
                        assert cancelled['data']['remote_process_may_continue']
                        assert not a_task.cancelled()
                    else:
                        result = await asyncio.wait_for(a_task, 2)
                        assert result['error']['code'] == 'OPERATION_TIMEOUT' and result['data']['timed_out']
                    if opening in {'channel', 'accepted'}:
                        await asyncio.wait_for(asyncio.shield(a_operation.result), 2)
                        assert manager._sessions[a].state == 'CLOSING'
                        assert not a_operation.terminal.done()
                        invariants(manager)
                        retry = await tool(adapter, 'close_session', {'session_id': a, 'force': True})
                        assert retry['error']['code'] == 'SESSION_CLOSE_FAILED'
                        assert manager._sessions[a].close_task is not None
                    assert physical.healthy() and not b_task.done()
                    b_release.set()
                    assert (await b_task)['ok']
                    assert (await tool(adapter, 'execute_command', {'session_id': b, 'command': 'B-after'}))['ok']
                    assert manager._sessions[b].physical is physical and len(server.connections) == 1
                    if opening == 'channel':
                        assert seen.count('uncertain') == 0
                    if opening == 'accepted':
                        assert barrier.callbacks == [(True, True)]
                    barrier.release()
                    await asyncio.wait_for(asyncio.shield(a_operation.terminal), 3)
                    await settle_manager(manager)
                    assert seen.count('uncertain') <= 1 and len(barrier.openers) == 1
                    assert all(t.done() for t in barrier.openers)
                    assert all(t.done() for t in a_operation.readers) and a_operation.worker.done()
                    assert physical.healthy() and manager._sessions[b].physical is physical
                    events = [r for r in sink.records if r.operation_id == a_operation.context.operation_id]
                    assert [r.event for r in events] == ['started', 'finished']
                    if opening in {'channel', 'accepted'} or stop == 'force':
                        assert a not in manager._sessions
                finally:
                    b_release.set()
                    await barrier.aclose()
                    if not a_task.done():
                        a_task.cancel()
                    await asyncio.gather(a_task, b_task, return_exceptions=True)
                    await settle_manager(manager)
    asyncio.run(scenario())


def test_real_exec_original_string_eof_dual_stream_independent_channels(ssh_service, load):
    async def scenario():
        seen, channels = [], []
        async def process(proc):
            seen.append((proc.command, proc.term_type, await proc.stdin.read(), proc.env))
            channels.append(proc.channel)
            proc.stdout.write('A' * 2200000)
            proc.stderr.write('B' * 2200000)
            proc.exit(0)
        async with ssh_service(process_factory=process) as server:
            snapshot = configuration(load, server.port)
            snapshot = replace(snapshot, limits=replace(snapshot.limits, max_output_bytes=4500000))
            async with manager_for(snapshot) as (manager, _):
                adapter = McpAdapter(snapshot, Catalog(snapshot.nodes), OperationRunner(Sink(), sessions=manager))
                session_id = (await tool(adapter, 'connect_node', {'name': 'node'}))['data']['session_id']
                command = '  first | second > file;\n中文 next  '
                for _ in range(2):
                    result = await tool(adapter, 'execute_command', {'session_id': session_id, 'command': command})
                    assert result['ok'] and len(result['data']['stdout']) == len(result['data']['stderr']) == 2200000
                assert seen == [(command, None, '', {}), (command, None, '', {})]
                assert channels[0] is not channels[1] and len(server.connections) == 1
    asyncio.run(scenario())


def test_real_keepalive_sends_no_exec_and_does_not_refresh_idle(ssh_service, load, monkeypatch):
    async def scenario():
        keepalive = asyncio.Event()
        original = asyncssh.SSHServerConnection._process_global_request
        def observed(connection, packet_type, packet_id, packet):
            # Fixture-only packet copy observes actual global requests.
            copy = asyncssh.packet.SSHPacket(packet.get_remaining_payload())
            if copy.get_string() == b'keepalive@openssh.com':
                keepalive.set()
            return original(connection, packet_type, packet_id, packet)
        monkeypatch.setattr(asyncssh.SSHServerConnection, '_process_global_request', observed)
        # AsyncSSH dispatch stores methods separately; replace this fixture dispatch entry.
        from asyncssh.constants import MSG_GLOBAL_REQUEST
        monkeypatch.setitem(asyncssh.SSHServerConnection._packet_handlers, MSG_GLOBAL_REQUEST, observed)
        async with ssh_service() as server:
            snapshot = configuration(load, server.port)
            snapshot = replace(snapshot, limits=replace(snapshot.limits, ssh_keepalive_interval_s=0.02))
            async with manager_for(snapshot) as (manager, _):
                adapter = McpAdapter(snapshot, Catalog(snapshot.nodes), OperationRunner(Sink(), sessions=manager))
                sid = (await tool(adapter, 'connect_node', {'name': 'node'}))['data']['session_id']
                logical = manager._sessions[sid]
                idle = logical.idle_since
                await asyncio.wait_for(keepalive.wait(), 2)
                assert logical.idle_since == idle and logical.operation is None
                server.connections[0].abort()
                await logical.physical.transport.wait_closed()
                assert (await tool(adapter, 'execute_command', {'session_id': sid, 'command': 'never'}))['error']['code'] == 'SESSION_UNAVAILABLE'
    asyncio.run(scenario())


def test_real_last_ID_deleted_but_physical_wait_closed_keeps_capacity(ssh_service, load, monkeypatch):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async with ssh_service() as server:
            snapshot = configuration(load, server.port)
            snapshot = replace(snapshot, limits=replace(snapshot.limits,
                shutdown_grace_s=0.03, max_connections_per_node=1))
            async with manager_for(snapshot) as (manager, _):
                adapter = McpAdapter(snapshot, Catalog(snapshot.nodes), OperationRunner(Sink(), sessions=manager))
                sid = (await tool(adapter, 'connect_node', {'name': 'node'}))['data']['session_id']
                physical = manager._sessions[sid].physical
                original = physical.transport.wait_closed
                async def wait_closed():
                    entered.set()
                    await release.wait()
                    await original()
                monkeypatch.setattr(physical.transport, 'wait_closed', wait_closed)
                closing = asyncio.create_task(tool(adapter, 'close_session', {'session_id': sid}))
                try:
                    await entered.wait()
                    assert sid not in manager._sessions
                    assert (await closing)['error']['code'] == 'SESSION_CLOSE_FAILED'
                    assert physical in manager._pools['node'].physicals and physical.close_task is not None
                    assert (await tool(adapter, 'connect_node', {'name': 'node'}))['error']['code'] == 'NODE_CAPACITY_EXCEEDED'
                    assert (await tool(adapter, 'close_session', {'session_id': sid, 'force': True}))['error']['code'] == 'SESSION_UNAVAILABLE'
                    release.set()
                    await settle_manager(manager)
                    assert physical not in manager._pools['node'].physicals
                    assert len(server.connections) == 1
                finally:
                    release.set()
                    await asyncio.gather(closing, return_exceptions=True)
    asyncio.run(scenario())


def test_real_disconnect_stops_both_inflight_IDs_and_releases_old_physical(ssh_service, load):
    """A server-side transport loss stops both workers without replay or rebinding."""
    async def scenario():
        commands = ('A-inflight', 'B-inflight')
        prefixes = {command: (f'{command}-stdout-中文', f'{command}-stderr')
                    for command in commands}
        entered = {command: asyncio.Event() for command in commands}
        finish_entered, finish_release = asyncio.Event(), asyncio.Event()
        seen, handlers, finish_attempts = [], [], []

        async def process(proc):
            handlers.append(asyncio.current_task())
            seen.append(proc.command)
            assert await proc.stdin.read() == ''
            if proc.command in prefixes:
                stdout, stderr = prefixes[proc.command]
                proc.stdout.write(stdout)
                proc.stderr.write(stderr)
                entered[proc.command].set()
                await proc.wait_closed()
            else:
                assert proc.command == 'explicit-new'
                proc.stdout.write('new-physical-ok')
                proc.exit(0)

        class CompletionBarrierSink(Sink):
            async def append(self, record):
                if (record.tool == 'execute_command' and record.event == 'finished'
                        and record.inputs.get('command') in commands):
                    finish_attempts.append(record)
                    if len(finish_attempts) == 2:
                        finish_entered.set()
                    await finish_release.wait()
                await super().append(record)

        async with ssh_service(process_factory=process) as server:
            snapshot = configuration(load, server.port)
            snapshot = replace(snapshot, limits=replace(snapshot.limits,
                command_timeout_s=10, shutdown_grace_s=0.1,
                max_sessions_per_connection=2, max_connections_per_node=2))
            async with manager_for(snapshot) as (manager, _):
                sink = CompletionBarrierSink()
                runner = OperationRunner(sink, sessions=manager)
                adapter = McpAdapter(snapshot, Catalog(snapshot.nodes), runner)
                ids = [(await tool(adapter, 'connect_node', {'name': 'node'}))['data']['session_id']
                       for _ in commands]
                logicals = [manager._sessions[sid] for sid in ids]
                physical = logicals[0].physical
                assert logicals[1].physical is physical and len(server.connections) == 1
                requests = [asyncio.create_task(tool(adapter, 'execute_command', {
                    'session_id': sid, 'command': command})) for sid, command in zip(ids, commands)]
                try:
                    async with asyncio.timeout(2):
                        await asyncio.gather(*(event.wait() for event in entered.values()))
                        operations = [logical.operation for logical in logicals]
                        while any(tuple(''.join(parts) for parts in operation.state.parts)
                                  != prefixes[command]
                                  for operation, command in zip(operations, commands)):
                            await asyncio.sleep(0)
                    assert all(logical.state == 'BUSY' for logical in logicals)
                    assert all(not operation.result.done() and operation.attempt.accepted
                               for operation in operations)
                    assert all(not request.done() for request in requests)
                    old_server = server.connections[0]
                    old_server.abort()  # Real fixture-owned SSH transport loss, no manager callback.
                    async with asyncio.timeout(2):
                        await old_server.wait_closed()
                        await finish_entered.wait()
                    for operation, command in zip(operations, commands):
                        outcome = operation.result.result()
                        assert outcome.error_code == 'EXECUTION_FAILED'
                        assert operation.cancel_reason == 'EXECUTION_FAILED'
                        assert (outcome.data.stdout, outcome.data.stderr) == prefixes[command]
                        assert outcome.data.exit_code is None
                        assert not outcome.data.timed_out and not outcome.data.output_limited
                        assert outcome.data.remote_process_may_continue
                        assert not operation.terminal.done()
                    assert all(logical.state == 'CLOSING' for logical in logicals)
                    assert physical in manager._pools['node'].physicals
                    invariants(manager)

                    for sid in ids:
                        rejected = await tool(adapter, 'execute_command', {
                            'session_id': sid, 'command': 'must-not-replay'})
                        assert rejected['error']['code'] == 'SESSION_UNAVAILABLE'
                        assert (await tool(adapter, 'close_session', {
                            'session_id': sid, 'force': True}))['error']['code'] == 'SESSION_UNAVAILABLE'
                    assert len(server.connections) == 1 and seen == list(commands)

                    # Reconnect explicitly while old finished/finalizers still own A/B.
                    fresh_id = (await tool(adapter, 'connect_node', {'name': 'node'}))['data']['session_id']
                    fresh = manager._sessions[fresh_id]
                    assert fresh.physical is not physical and fresh.physical.healthy()
                    assert fresh.physical.revision is physical.revision
                    assert len(manager._pools['node'].physicals) == 2
                    assert len(server.connections) == 2
                    result = await tool(adapter, 'execute_command', {
                        'session_id': fresh_id, 'command': 'explicit-new'})
                    assert result['ok'] and result['data']['stdout'] == 'new-physical-ok'

                    finish_release.set()
                    async with asyncio.timeout(2):
                        results = await asyncio.gather(*requests)
                        await asyncio.gather(*(asyncio.shield(operation.terminal)
                                               for operation in operations))
                        await asyncio.gather(*handlers)
                        await settle_manager(manager)
                        await physical.transport.wait_closed()
                    for request, operation, command, result in zip(requests, operations, commands, results):
                        assert not request.cancelled() and result['operation_id'] == operation.context.operation_id
                        assert result['error']['code'] == 'EXECUTION_FAILED' and not result['audit_warning']
                        assert (result['data']['stdout'], result['data']['stderr']) == prefixes[command]
                        records = [record for record in sink.records
                                   if record.operation_id == result['operation_id']]
                        assert [record.event for record in records] == ['started', 'finished']
                        attempts = [record for record in finish_attempts
                                    if record.operation_id == result['operation_id']]
                        assert len(attempts) == 1 and attempts[0] is records[1]
                        assert records[1].error_code == 'EXECUTION_FAILED'
                        assert records[1].success is False and records[1].partial is True
                        assert operation.finished and operation.context.terminal
                        assert operation.worker.done() and operation.resources.done()
                        assert operation.finalizer.done() and operation.attempt.opener.done()
                        assert operation.attempt.settled.done() and operation.attempt.channel_lost
                        assert len(operation.readers) == 2 and all(reader.done() for reader in operation.readers)
                        async with asyncio.timeout(2):
                            await operation.attempt.channel.wait_closed()
                            await operation.attempt.process.wait_closed()
                    assert physical.flight.task.done() and physical.close_task.done()
                    assert not physical.ids and not physical.reservations
                    assert physical.transport.connection.is_closed()
                    assert all(logical.operation is None and logical.close_task.done()
                               for logical in logicals)
                    assert all(sid not in manager._sessions for sid in ids)
                    assert manager._sessions == {fresh_id: fresh}
                    assert manager._pools['node'].physicals == [fresh.physical]
                    assert not fresh.physical.reservations and fresh.state == 'IDLE'
                    assert not runner._active and manager._tasks == {manager._reaper}
                    assert fresh.physical.healthy() and not server.connections[1].is_closed()
                    assert seen == ['A-inflight', 'B-inflight', 'explicit-new']
                    invariants(manager)
                    assert (await tool(adapter, 'close_session', {'session_id': fresh_id}))['ok']
                    await settle_manager(manager)
                    assert not manager._sessions and not manager._pools['node'].physicals
                finally:
                    finish_release.set()
                    for connection in server.connections:
                        connection.abort()
                    for request in requests:
                        if not request.done():
                            request.cancel()
                    await asyncio.wait_for(asyncio.gather(*requests, return_exceptions=True), 3)
                    if handlers:
                        await asyncio.wait_for(asyncio.gather(*handlers, return_exceptions=True), 3)
    asyncio.run(scenario())

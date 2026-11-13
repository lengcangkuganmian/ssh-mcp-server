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

"""Deterministic admission, audit, concurrency and terminal-resource races."""

import asyncio
from dataclasses import replace
import hashlib
import io
import time

import pytest

from ssh_mcp_server.audit import JsonlAuditSink, Redactor
from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.mcp_server import McpAdapter
from ssh_mcp_server.operations import OperationRunner
from ssh_mcp_server.sessions import SessionManager
from test_commands import Channel, Sink, Sessions, command_runtime, tool
from test_sessions import context, invariants, checkpoint
from inventory_support import settle_manager

pytestmark = pytest.mark.async_runtime


class ParallelFactory:
    """Independent fake transports/channels with explicit operation barriers."""
    def __init__(self):
        self.started = asyncio.Queue()
        self.release = asyncio.Event()
        self.transports = []

    def prepare(self, node):
        return node

    async def connect(self, node, deadline, on_lost):
        owner = self
        class Transport:
            closed = False
            close_count = 0
            def is_healthy(self): return not self.closed
            def close(self):
                self.close_count += 1
                self.closed = True
            def abort(self): self.closed = True
            async def wait_closed(self): pass
            def begin_exec(self, command, control):
                stopped = asyncio.Event()
                class Reader:
                    async def read(self, size):
                        await owner.release.wait()
                        return b''
                channel = Channel()
                channel.stdout = channel.stderr = Reader()
                class Attempt:
                    async def wait_started(self):
                        owner.started.put_nowait((command, control))
                        return channel
                    def request_stop(self, reason):
                        stopped.set()
                        channel.close()
                    async def wait_settled(self): pass
                return Attempt()
        transport = Transport()
        self.transports.append(transport)
        return transport


def test_M4_eighteen_workers_enter_before_release_and_same_ID_busy(load, document):
    async def scenario():
        factory = ParallelFactory()
        manager, runner, adapter, first, sink = await command_runtime(load(document), factory)
        ids = [first]
        for _ in range(17):
            ids.append((await tool(adapter, 'connect_node', {'name': document['groups'][0]['nodes'][0]['name']}))['data']['session_id'])
        tasks = [asyncio.create_task(tool(adapter, 'execute_command', {'session_id': sid, 'command': str(index)}))
                 for index, sid in enumerate(ids)]
        try:
            entered = [await asyncio.wait_for(factory.started.get(), 2) for _ in ids]
            assert len(entered) == 18 and len({id(op.worker) for _, op in entered}) == 18
            assert len(factory.transports) == 2
            assert all(not t.done() for t in tasks) and not factory.release.is_set()
            busy = await tool(adapter, 'execute_command', {'session_id': first, 'command': 'must-not-open'})
            assert busy['error']['code'] == 'SESSION_BUSY'
            normal = await tool(adapter, 'close_session', {'session_id': first})
            assert normal['error']['code'] == 'SESSION_BUSY'
            assert not entered[0][1].cancel_reason
            invariants(manager)
            factory.release.set()
            assert all(r['ok'] for r in await asyncio.gather(*tasks))
        finally:
            factory.release.set()
            await manager.aclose(time.monotonic() + 1)
            await settle_manager(manager)
    asyncio.run(scenario())


@pytest.mark.parametrize('destination', ['file', 'console', 'both'])
@pytest.mark.parametrize('target', ['connect_node', 'execute_command', 'close_session'])
def test_M9_started_failure_rolls_back_local_admission_zero_side_effects(load, document, tmp_path, monkeypatch, destination, target):
    async def scenario():
        snapshot = load(document)
        factory = ParallelFactory()
        sink = JsonlAuditSink(tmp_path / 'audit', 1000000, 1, Redactor((), ()),
                              destination=destination, console_stream=io.StringIO())
        await sink.start()
        manager = SessionManager(Catalog(snapshot.nodes), factory, snapshot.limits)
        await manager.start()
        adapter = McpAdapter(snapshot, Catalog(snapshot.nodes), OperationRunner(sink, sessions=manager))
        sid = None
        if target != 'connect_node':
            sid = (await tool(adapter, 'connect_node', {'name': snapshot.nodes[0].name}))['data']['session_id']
        endpoint = '_write_file' if destination == 'file' else '_write_console'
        def fail(line):
            raise OSError('PRIVATE_DIAGNOSTIC')
        monkeypatch.setattr(sink, endpoint, fail)
        args = {'name': snapshot.nodes[0].name} if target == 'connect_node' else {'session_id': sid}
        if target == 'execute_command': args['command'] = 'must-not-open'
        result = await tool(adapter, target, args)
        assert result['error']['code'] == 'AUDIT_UNAVAILABLE'
        assert factory.started.empty() and all(t.close_count == 0 for t in factory.transports)
        if sid:
            logical = manager._sessions[sid]
            assert logical.state == 'IDLE' and logical.close_reservation is None
            assert logical.operation is None
        else:
            assert not factory.transports and all(not p.physicals for p in manager._pools.values())
        await manager.aclose(time.monotonic() + 1)
        await sink.aclose()
    asyncio.run(scenario())


def test_M6_force_during_execute_started_audit_never_sends_exec(load, document, monkeypatch):
    async def scenario():
        factory = Sessions(Channel())
        manager, runner, adapter, sid, sink = await command_runtime(load(document), factory)
        entered, release = asyncio.Event(), asyncio.Event()
        original = sink.append
        async def append(record):
            if record.tool == 'execute_command' and record.event == 'started':
                entered.set()
                await release.wait()
            await original(record)
        sink.append = append
        execution = asyncio.create_task(tool(adapter, 'execute_command', {'session_id': sid, 'command': 'never'}))
        await entered.wait()
        closing = asyncio.create_task(tool(adapter, 'close_session', {'session_id': sid, 'force': True}))
        await checkpoint()
        release.set()
        result, close = await asyncio.gather(execution, closing)
        assert result['error']['code'] == 'OPERATION_CANCELLED' and close['ok']
        assert factory.sent == [] and not execution.cancelled()
        await manager.aclose(time.monotonic() + 1)
    asyncio.run(scenario())


def test_M5_finished_audit_pauses_idle_and_result_precedes_terminal(load, document):
    async def scenario():
        factory = Sessions(Channel([b'ok']))
        manager, runner, adapter, sid, sink = await command_runtime(load(document), factory)
        clock = [0.0]
        manager.clock = lambda: clock[0]
        logical = manager._sessions[sid]
        logical.idle_since = 0
        entered, release = asyncio.Event(), asyncio.Event()
        original = sink.append
        async def append(record):
            if record.tool == 'execute_command' and record.event == 'finished':
                entered.set()
                await release.wait()
            await original(record)
        sink.append = append
        task = asyncio.create_task(tool(adapter, 'execute_command', {'session_id': sid, 'command': 'x'}))
        await entered.wait()
        operation = logical.operation
        assert operation.result.done() and not operation.terminal.done() and logical.state == 'BUSY'
        clock[0] = 10000
        await manager.reap_once()
        assert logical.state == 'BUSY' and logical.idle_since == 0
        release.set()
        assert (await task)['ok']
        assert operation.terminal.done() and logical.idle_since == 10000
        digest = hashlib.sha256(sid.encode()).hexdigest()
        assert sink.records[-1].session_ref == digest and sid not in repr(sink.records)
        await manager.aclose(time.monotonic() + 1)
    asyncio.run(scenario())


@pytest.mark.parametrize('outcome', ['success', 'nonzero', 'timeout', 'cancel'])
def test_M9_finished_failure_keeps_real_command_data_and_warning(load, document, tmp_path, monkeypatch, outcome):
    async def scenario():
        snapshot = load(document)
        snapshot = replace(snapshot, limits=replace(snapshot.limits, command_timeout_s=0.02, shutdown_grace_s=0.05))
        factory = Sessions(Channel([b'prefix'], status=7 if outcome == 'nonzero' else 0,
                                   wait=outcome in {'timeout', 'cancel'}))
        sink = JsonlAuditSink(tmp_path / 'audit', 1000000, 1, Redactor((), ()))
        await sink.start()
        manager, runner, adapter, sid, _ = await command_runtime(snapshot, factory, sink)
        original = sink._sanitize
        def fail(record):
            if record.tool == 'execute_command' and record.event == 'finished':
                raise OSError('PRIVATE_DIAGNOSTIC')
            return original(record)
        monkeypatch.setattr(sink, '_sanitize', fail)
        task = asyncio.create_task(tool(adapter, 'execute_command', {'session_id': sid, 'command': 'x'}))
        await factory.entered.wait()
        if outcome == 'cancel':
            # Force has its own audit; the execution's failed finished must not
            # erase partial output or cancel the outer request.
            await checkpoint()
            await tool(adapter, 'close_session', {'session_id': sid, 'force': True})
        result = await task
        codes = {'success': None, 'nonzero': 'REMOTE_EXIT_NONZERO', 'timeout': 'OPERATION_TIMEOUT', 'cancel': 'OPERATION_CANCELLED'}
        assert (result['error']['code'] if result['error'] else None) == codes[outcome]
        assert result['audit_warning'] and result['data']['remote_process_may_continue']
        if outcome != 'cancel': assert result['data']['stdout'] == 'prefix'
        assert (await tool(adapter, 'list_nodes'))['error']['code'] == 'AUDIT_UNAVAILABLE'
        await manager.aclose(time.monotonic() + 1)
        await settle_manager(manager)
        assert not manager._sessions
        await sink.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize('target', ['connect_node', 'close_session'])
def test_M9_finished_failure_preserves_committed_connect_or_close(load, document, tmp_path, monkeypatch, target):
    async def scenario():
        snapshot = load(document)
        factory = ParallelFactory()
        sink = JsonlAuditSink(tmp_path / 'audit', 1000000, 1, Redactor((), ()))
        await sink.start()
        manager = SessionManager(Catalog(snapshot.nodes), factory, snapshot.limits)
        await manager.start()
        adapter = McpAdapter(snapshot, Catalog(snapshot.nodes), OperationRunner(sink, sessions=manager))
        sid = None
        if target == 'close_session':
            sid = (await tool(adapter, 'connect_node', {'name': snapshot.nodes[0].name}))['data']['session_id']
        original = sink._sanitize
        def fail(record):
            if record.tool == target and record.event == 'finished':
                raise OSError('PRIVATE_DIAGNOSTIC')
            return original(record)
        monkeypatch.setattr(sink, '_sanitize', fail)
        args = {'name': snapshot.nodes[0].name} if target == 'connect_node' else {'session_id': sid}
        result = await tool(adapter, target, args)
        assert result['ok'] and result['audit_warning'] and result['error'] is None
        if target == 'connect_node':
            assert result['data']['session_id'] in manager._sessions
        else:
            assert result['data'] == {'session_id': sid, 'closed': True} and sid not in manager._sessions
        assert (await tool(adapter, 'list_nodes'))['error']['code'] == 'AUDIT_UNAVAILABLE'
        await manager.aclose(time.monotonic() + 1)
        await settle_manager(manager)
        assert not manager._sessions and all(not p.physicals for p in manager._pools.values())
        await sink.aclose()
    asyncio.run(scenario())


def test_M7_stubborn_reader_retains_closing_slot_and_frozen_output_while_B_runs(load, document):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        class StubbornReader:
            async def read(self, size):
                entered.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    await release.wait()
                return b'late-must-not-append'
        snapshot = load(document)
        snapshot = replace(snapshot, limits=replace(snapshot.limits, command_timeout_s=0.02,
                           shutdown_grace_s=0.02, max_connections_per_node=1, max_sessions_per_connection=2))
        factory = Sessions(Channel())
        factory.channel.stdout = StubbornReader()
        manager, runner, adapter, a, _ = await command_runtime(snapshot, factory)
        b = (await tool(adapter, 'connect_node', {'name': snapshot.nodes[0].name}))['data']['session_id']
        task = asyncio.create_task(tool(adapter, 'execute_command', {'session_id': a, 'command': 'A'}))
        await entered.wait()
        operation = manager._sessions[a].operation
        result = await task
        assert result['error']['code'] == 'OPERATION_TIMEOUT' and result['data']['stdout'] == ''
        assert manager._sessions[a].state == 'CLOSING' and not operation.terminal.done()
        assert len(operation.readers) == 2 and not operation.readers[0].done()
        assert (await tool(adapter, 'connect_node', {'name': snapshot.nodes[0].name}))['error']['code'] == 'NODE_CAPACITY_EXCEEDED'
        factory.channel = Channel([b'B'])
        assert (await tool(adapter, 'execute_command', {'session_id': b, 'command': 'B'}))['data']['stdout'] == 'B'
        assert manager._sessions[b].physical is operation.physical
        release.set()
        await asyncio.wait_for(asyncio.shield(operation.terminal), 2)
        await settle_manager(manager)
        assert a not in manager._sessions and operation.state.result(operation.context).data.stdout == ''
        assert all(t.done() for t in operation.readers)
        await manager.aclose(time.monotonic() + 1)
    asyncio.run(scenario())

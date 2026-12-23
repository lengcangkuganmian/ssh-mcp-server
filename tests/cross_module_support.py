"""TASK-013 controls: real deadlines, delivery faults and owner-only evidence.

No fake runner, watcher or transport is installed. All deadlines remain asyncio
Timeouts; native observations delegate the real backend before recording hints.
"""

import asyncio
from contextlib import asynccontextmanager
import io
import json
import os
import socket
from uuid import UUID

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from conftest import FAKE_TOKEN
from inventory_support import settle_manager
from test_http_integration import EMPTY_LIST_GUIDANCE, protocol_headers

TOOLS = ('list_nodes', 'connect_node', 'execute_command', 'close_session', 'set_switch_privilege', 'list_switch_command')
TARGETS = ('file', 'console', 'both-file', 'both-console')


def assert_envelope(result, expected_code=None):
    """Compare both representations without censoring real command output."""
    if not isinstance(result, dict):
        result = result.model_dump(mode='json')
    payload = result['structuredContent']
    assert set(payload) == {'ok', 'operation_id', 'data', 'error', 'audit_warning'}
    assert str(UUID(payload['operation_id'])) == payload['operation_id']
    assert type(payload['ok']) is bool and type(payload['audit_warning']) is bool
    assert result['isError'] is (not payload['ok'])
    empty_list = payload['ok'] is True and payload['data'] == {'nodes': []}
    assert len(result['content']) == (2 if empty_list else 1)
    assert all(block['type'] == 'text' for block in result['content'])
    if empty_list:
        assert result['content'][1]['text'] == EMPTY_LIST_GUIDANCE
    assert json.loads(result['content'][0]['text']) == payload
    if expected_code is not None:
        assert payload['error']['code'] == expected_code
        assert not payload['ok']
    elif payload['ok']:
        assert payload['error'] is None
    return payload


async def raw_call(client, url, tool, arguments=None, code=None):
    response = await client.post(url, headers=protocol_headers(), json={
        'jsonrpc': '2.0', 'id': 13, 'method': 'tools/call',
        'params': {'name': tool, 'arguments': arguments or {}}})
    assert response.status_code == 200
    body = response.json()
    assert body['jsonrpc'] == '2.0' and body['id'] == 13 and 'error' not in body
    return assert_envelope(body['result'], code)


@asynccontextmanager
async def sdk_client(url, headers_seen=None):
    async def observe(message):
        assert 'mcp-session-id' not in message.headers
        if headers_seen is not None:
            headers_seen.append(type(message).__name__)
    async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + FAKE_TOKEN},
            trust_env=False, timeout=5, limits=httpx.Limits(max_keepalive_connections=0),
            event_hooks={'request': [observe], 'response': [observe]}) as client:
        async with streamable_http_client(url, http_client=client) as (read, write, get_id):
            async with ClientSession(read, write) as sdk:
                await sdk.initialize()
                assert get_id() is None
                yield sdk
                assert get_id() is None


async def until(predicate, timeout=5):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.001)


class DeadlineControl:
    """Proxy only commands.asyncio; expire the actual worker's real Timeout."""
    def __init__(self, monkeypatch):
        from ssh_mcp_server import commands
        self.timeouts = {}
        monkeypatch.setattr(commands, 'asyncio', self)

    def __getattr__(self, name):
        return getattr(asyncio, name)

    def timeout_at(self, when):
        timeout = asyncio.timeout_at(when)
        self.timeouts[asyncio.current_task()] = timeout
        return timeout

    def expire(self, operation):
        when = asyncio.get_running_loop().time()
        operation.context.deadline_monotonic = when
        self.timeouts[operation.worker].reschedule(when)


class RequestOwner:
    """Capture the actual server dispatch task, never its command worker."""
    def __init__(self, monkeypatch, command):
        from ssh_mcp_server.mcp_server import McpAdapter
        self.task = None
        original = McpAdapter._dispatch_tool

        async def dispatch(adapter, request):
            if (request.params.name == 'execute_command'
                    and (request.params.arguments or {}).get('command') == command):
                self.task = asyncio.current_task()
            return await original(adapter, request)
        monkeypatch.setattr(McpAdapter, '_dispatch_tool', dispatch)


class SinkFault:
    """One delivery failure through actual sanitize/serialize/write/flush/trip.

    Attempts are observed at append, not inferred from delivered JSONL rows.
    The test owns its StringIO; stdout is neither replaced nor closed globally.
    """
    def __init__(self, monkeypatch, target, phase='write'):
        from ssh_mcp_server import app
        self.target, self.phase = target, phase
        self.destination = 'both' if target.startswith('both') else target
        self.tool = self.event = self.operation_id = self.command = None
        self.fired = False
        self.attempts = []
        self.file_rows = []
        self.console_rows = []
        self.diagnostic = 'PRIVATE_DIAGNOSTIC'
        self.stream = self.Stream(self)
        original_class = app.JsonlAuditSink

        def construct(*args, **kwargs):
            kwargs['console_stream'] = self.stream
            sink = original_class(*args, **kwargs)
            self.sink = sink
            original_append, original_write = sink.append, sink._write_file

            async def append(record):
                self.attempts.append(record)
                if (getattr(record, 'tool', None) == self.tool
                        and getattr(record, 'event', None) == 'started'
                        and (self.command is None or record.inputs.get('command') == self.command)
                        and self.operation_id is None):
                    self.operation_id = record.operation_id
                await original_append(record)

            def write(data):
                row = json.loads(data)
                if self.matches(row) and self.target in ('file', 'both-file'):
                    self.fired = True
                    raise OSError(self.diagnostic)
                original_write(data)
                self.file_rows.append(row)

            monkeypatch.setattr(sink, 'append', append)
            monkeypatch.setattr(sink, '_write_file', write)
            return sink
        monkeypatch.setattr(app, 'JsonlAuditSink', construct)

    class Stream(io.StringIO):
        def __init__(self, owner):
            super().__init__()
            self.owner, self.fail_flush = owner, False

        def write(self, text):
            owner = self.owner
            row = json.loads(text)
            if owner.matches(row) and owner.target in ('console', 'both-console'):
                owner.fired = True
                if owner.phase == 'write':
                    raise BrokenPipeError(owner.diagnostic)
                self.fail_flush = True
            result = super().write(text)
            owner.console_rows.append(row)  # bytes reached stream, not a flush guarantee
            return result

        def flush(self):
            if self.fail_flush:
                self.fail_flush = False
                raise OSError(self.owner.diagnostic)
            return super().flush()

    def arm(self, tool, event, *, operation_id=None, command=None):
        self.tool, self.event = tool, event
        self.operation_id, self.command = operation_id, command

    def matches(self, row):
        return (not self.fired and self.tool is not None and row.get('tool') == self.tool
                and row.get('event') == self.event
                and row.get('operation_id') == self.operation_id)

    def events(self, operation_id):
        return [r.event for r in self.attempts if getattr(r, 'operation_id', None) == operation_id]

    def delivered(self):
        """Read the actual outputs; observers must agree with the written records."""
        file_rows = ([json.loads(line) for line in self.sink.path.read_text(encoding='utf-8').splitlines()]
                     if self.destination != 'console' and self.sink.path.exists() else [])
        console_rows = [json.loads(line) for line in self.stream.getvalue().splitlines()]
        assert file_rows == self.file_rows and console_rows == self.console_rows
        return file_rows, console_rows

    def assert_delivery(self, operation_id, event):
        """No retry; both can retain a file row when console delivery fails."""
        assert self.fired and not self.sink.available
        self.delivered()
        if self.target in ('console', 'both-console'):
            assert self.sink._console_uncertain
        for rows in (self.file_rows, self.console_rows):
            assert sum(r.get('operation_id') == operation_id and r['event'] == event
                       for r in rows) <= 1
        if self.target == 'both-console':
            assert sum(r.get('operation_id') == operation_id and r['event'] == event
                       for r in self.file_rows) == 1


class NativeObserver:
    """Observe startup sampling before readiness and real instance native hints."""
    def __init__(self, monkeypatch):
        from ssh_mcp_server import reload
        self.sampled = asyncio.Event()
        self.loop = asyncio.get_running_loop()
        self.hints = []
        self.records = []
        self.generations = []
        self.monkeypatch = monkeypatch
        original = reload._sample

        def sample(path):
            result = original(path)
            self.loop.call_soon_threadsafe(self.sampled.set)
            return result
        monkeypatch.setattr(reload, '_sample', sample)
        monkeypatch.setattr(reload, 'RESCAN_INTERVAL_S', 10000)

    async def attach(self, runtime):
        from ssh_mcp_server.inventory_watch import WatchHint
        await asyncio.wait_for(self.sampled.wait(), 5)
        self.runtime = runtime
        reloader = runtime.runner.reloader
        assert reloader.state == 'active'
        self.watcher = reloader.watcher
        original_poll = self.watcher.poll_nowait
        original_append = runtime.sink.append

        def poll():
            hint = original_poll()
            if hint != WatchHint.NONE:
                self.hints.append(hint)
            return hint

        async def append(record):
            await original_append(record)
            if record.event == 'inventory_reload':
                self.records.append(record)
                self.generations.append(runtime.runner.registry.current.number)
        self.monkeypatch.setattr(self.watcher, 'poll_nowait', poll)
        self.monkeypatch.setattr(runtime.sink, 'append', append)

    async def publish(self, path, document):
        hints = len(self.hints)
        number = self.runtime.runner.registry.current.number
        atomic_replace(path, document)
        await until(lambda: len(self.hints) > hints)
        await until(lambda: self.runtime.runner.registry.current.number > number)
        await until(lambda: any(r.result == 'published' and r.new_generation > number for r in self.records))

    async def reject(self, path, content):
        hints, count = len(self.hints), len(self.records)
        atomic_replace(path, content)
        await until(lambda: len(self.hints) > hints)
        await until(lambda: any(r.result == 'rejected' for r in self.records[count:]))


def atomic_replace(path, document):
    content = document if isinstance(document, bytes) else json.dumps(document).encode('utf-8')
    temporary = path.with_name(path.name + '.editor-tmp')
    with temporary.open('wb') as output:
        output.write(content)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


def native_inputs(write_config, tmp_path, document, mode='split', **limits):
    """Write fake credentials only in the pytest-owned scratch directory."""
    if mode == 'split':
        inventory_path = write_config(document, 'cross.inventory.json')
        service_path = write_config({'inventory_file': './cross.inventory.json', 'limits': limits})
    else:
        document = dict(document, limits=limits)
        service_path = inventory_path = write_config(document)
    env_file = tmp_path / 'cross.fixture.env'
    env_file.write_text('SSH_MCP_BEARER_TOKEN=' + FAKE_TOKEN, encoding='utf-8')
    return service_path, inventory_path, env_file


def assert_capacity(manager):
    for pool in manager._pools.values():
        assert len(pool.physicals) <= manager._limits.max_connections_per_node
        for physical in pool.physicals:
            assert len(physical.ids) + len(physical.reservations) <= manager._limits.max_sessions_per_connection
            assert not physical.ids.intersection(physical.reservations)


async def assert_owned_settled(operations, physicals, manager, runner, *, service_stopped=False):
    """Inspect captured owners and live ledgers, not global task/handle counts."""
    async with asyncio.timeout(5):
        for operation in operations:
            await asyncio.shield(operation.terminal)
            assert operation.finished and operation.context.terminal
            for task in [operation.worker, operation.resources, operation.finalizer, *operation.readers]:
                assert task is None or task.done()
            attempt = operation.attempt
            if attempt is not None:
                assert attempt.opener.done() and not attempt.opener.cancelled() and attempt.settled.done()
                if attempt.channel is not None:
                    await attempt.channel.wait_closed()
                if attempt.process is not None:
                    await attempt.process.wait_closed()
        await settle_manager(manager)
        assert_capacity(manager)
        assert not manager._sessions and not runner._active and not runner._admissions
        assert all(not pool.physicals for pool in manager._pools.values())
        assert all(revision.accepting for revision in manager._all_revisions.values())
        for physical in physicals:
            assert not physical.ids and not physical.reservations
            assert physical.flight is None or physical.flight.task.done()
            assert physical.close_task is not None and physical.close_task.done()
            assert physical.transport.connection.is_closed()
            await physical.transport.wait_closed()
        if service_stopped:
            assert not manager._tasks and manager._reaper.done()
        else:
            assert manager._tasks == {manager._reaper}


async def assert_service_stopped(runtime, physicals=(), operations=(), servers=()):
    """Checks precede SSH fixture abort and include locks, handles and listener."""
    from ssh_mcp_server.inventory_watch import _PENDING_WINDOWS
    from ssh_mcp_server.known_hosts import HostKeyStore
    manager = runtime.runner.sessions
    await assert_owned_settled(operations, physicals, manager, runtime.runner, service_stopped=True)
    reloader = runtime.runner.reloader
    if reloader is not None:
        assert reloader.close_complete and reloader._pump_task.done() and reloader._worker_task.done()
        watcher = reloader.watcher
        assert getattr(watcher, 'handle', None) is None
        assert getattr(watcher, 'event', None) is None
        assert getattr(watcher, 'fd', None) is None
        assert not getattr(watcher, 'pending', False)
        assert watcher not in _PENDING_WINDOWS
    for server in servers:
        await until(lambda: all(connection.is_closed() for connection in server.connections))
        await asyncio.gather(*(connection.wait_closed() for connection in server.connections))
    store = HostKeyStore(runtime.snapshot.state.known_hosts)
    await store.start()
    await store.aclose()
    if runtime.sink.path.exists():
        renamed = runtime.sink.path.with_suffix('.closed')
        runtime.sink.path.rename(renamed)
        renamed.rename(runtime.sink.path)
    policy = servers[0].policy if servers else None
    token = policy.listener.set(True) if policy else None
    endpoint = ('127.0.0.1', runtime.snapshot.http.port)
    if policy:
        policy.endpoints.add(endpoint)
    try:
        with socket.socket() as probe:
            probe.bind(endpoint)
    finally:
        if policy:
            policy.listener.reset(token)
            policy.endpoints.remove(endpoint)


async def assert_gate(client, runtime, session_id, seen, connections):
    """Every public tool stays closed even after a one-shot fault stops firing."""
    before = len(seen), len(connections)
    for tool, args in [('list_nodes', {}), ('connect_node', {'name': 'node'}),
            ('execute_command', {'session_id': session_id, 'command': 'never'}),
            ('close_session', {'session_id': session_id, 'force': True}),
            ('set_switch_privilege', {'session_id': session_id, 'enabled': True})]:
        result = await raw_call(client, runtime.url, tool, args, 'AUDIT_UNAVAILABLE')
        assert result['data'] is None and not result['audit_warning']
    assert before == (len(seen), len(connections))


def capture_operations(monkeypatch, manager):
    """Observe completed-operation ownership without replacing its finalizer."""
    captured = []
    original = manager.complete_operation

    async def complete(operation):
        captured.append(operation)
        return await original(operation)
    monkeypatch.setattr(manager, 'complete_operation', complete)
    return captured


def assert_safe_rows(rows, secrets):
    """Parse-then-check safety; never include row/secret/ID in failure diagnostics."""
    def strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from strings(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                yield from strings(item)
    for text in strings(rows):
        if any(secret and secret in text for secret in secrets):
            raise AssertionError('unsafe audit projection')


def run_bounded(scenario, seconds=10):
    async def guarded():
        async with asyncio.timeout(seconds):
            await scenario()
    asyncio.run(guarded())

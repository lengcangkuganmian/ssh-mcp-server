"""Raw HTTP envelopes and official SDK logical-session independence."""

import asyncio
from dataclasses import replace
import json
import time

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from conftest import FAKE_PASSWORD, FAKE_TOKEN
from test_http_integration import protocol_headers
from ssh_protocol_support import ProtocolBarrier
from inventory_support import settle_manager

pytestmark = [pytest.mark.http_integration, pytest.mark.ssh_integration]


def config(port, **limits):
    return {'groups': [{'name': 'g', 'defaults': {'host': '127.0.0.1', 'port': port,
        'username': 'TEST_ONLY_USER', 'password': {'value': FAKE_PASSWORD}},
        'nodes': [{'name': 'node'}]}], 'limits': limits}


async def raw_call(client, url, name, arguments=None, *, omit=False, extra=None):
    params = {'name': name, **(extra or {})}
    if not omit:
        params['arguments'] = arguments
    response = await client.post(url, headers=protocol_headers(), json={
        'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': params})
    assert response.status_code == 200 and 'error' not in response.json()
    result = response.json()['result']
    payload = result['structuredContent']
    assert set(payload) == {'ok', 'operation_id', 'data', 'error', 'audit_warning'}
    assert result['isError'] is (not payload['ok'])
    assert len(result['content']) == 1 and result['content'][0]['type'] == 'text'
    assert json.loads(result['content'][0]['text']) == payload
    assert FAKE_PASSWORD not in response.text and 'PRIVATE_DIAGNOSTIC' not in response.text
    return payload


def test_raw_http_strict_ID_priority_full_envelopes_and_capacity(ssh_service, http_service):
    async def scenario():
        seen = []
        async def process(proc):
            seen.append(proc.command)
            await proc.stdin.read()
            proc.stdout.write('out')
            proc.exit(7 if proc.command == 'nonzero' else 0)
        async with ssh_service(process_factory=process) as ssh:
            async with http_service(config=config(ssh.port, max_sessions_per_connection=2,
                                                  max_connections_per_node=1)) as runtime:
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    cases = [
                        ('execute_command', None, True, 'SESSION_ID_REQUIRED'),
                        ('close_session', None, True, 'SESSION_ID_REQUIRED'),
                        ('execute_command', {}, False, 'SESSION_ID_REQUIRED'),
                        ('execute_command', {'name': 'node', 'command': 'x'}, False, 'SESSION_ID_REQUIRED'),
                        ('execute_command', {'session_id': None, 'command': 'x'}, False, 'INVALID_ARGUMENT'),
                        ('execute_command', {'session_id': 2, 'command': 'x'}, False, 'INVALID_ARGUMENT'),
                        ('execute_command', {'session_id': '', 'command': 'x'}, False, 'SESSION_UNAVAILABLE'),
                        ('execute_command', {'session_id': 'x'*129, 'command': 'x'}, False, 'SESSION_UNAVAILABLE'),
                        ('execute_command', {'session_id': 'unknown', 'command': 'x'}, False, 'SESSION_UNAVAILABLE'),
                        ('execute_command', {'session_id': 'unknown', 'command': ''}, False, 'INVALID_ARGUMENT'),
                        ('execute_command', {'session_id': 'unknown', 'command': 1}, False, 'INVALID_ARGUMENT'),
                        ('execute_command', {'session_id': 'unknown', 'command': 'x', 'name': 'node'}, False, 'INVALID_ARGUMENT'),
                        ('close_session', {'session_id': 'unknown', 'force': 1}, False, 'INVALID_ARGUMENT'),
                        ('close_session', {'session_id': 'unknown', 'force': 'true'}, False, 'INVALID_ARGUMENT'),
                        ('close_session', {'session_id': 'unknown'}, False, 'SESSION_UNAVAILABLE'),
                        ('connect_node', {'name': 'missing'}, False, 'NODE_NOT_FOUND'),
                        ('connect_node', {'name': 'node', 'host': 'PRIVATE_DIAGNOSTIC'}, False, 'INVALID_ARGUMENT'),
                        ('upload', {}, False, 'INVALID_ARGUMENT'),
                        ('download', {}, False, 'INVALID_ARGUMENT'),
                        ('unknown', {}, False, 'INVALID_ARGUMENT'),
                    ]
                    for name, args, omit, code in cases:
                        result = await raw_call(client, runtime.url, name, args, omit=omit)
                        assert result['error']['code'] == code and result['data'] is None
                    assert not ssh.connections and not seen
                    a = (await raw_call(client, runtime.url, 'connect_node', {'name': 'node'}))['data']['session_id']
                    b = (await raw_call(client, runtime.url, 'connect_node', {'name': 'node'}))['data']['session_id']
                    assert a != b and len(ssh.connections) == 1
                    result = await raw_call(client, runtime.url, 'connect_node', {'name': 'node'})
                    assert result['error']['code'] == 'NODE_CAPACITY_EXCEEDED'
                    result = await raw_call(client, runtime.url, 'execute_command', {'session_id': a, 'command': 'nonzero'})
                    assert result['error']['code'] == 'REMOTE_EXIT_NONZERO'
                    assert result['data']['stdout'] == 'out' and result['data']['exit_code'] == 7
                    assert (await raw_call(client, runtime.url, 'close_session', {'session_id': a}))['ok']
                    assert (await raw_call(client, runtime.url, 'execute_command', {'session_id': a, 'command': 'never'}))['error']['code'] == 'SESSION_UNAVAILABLE'
                    assert (await raw_call(client, runtime.url, 'close_session', {'session_id': b}))['ok']
                    assert seen == ['nonzero']
    asyncio.run(scenario())


def test_official_sdk_six_tools_reconnect_HTTP_keeps_logical_ID(ssh_service, http_service):
    async def scenario():
        async def process(proc):
            await proc.stdin.read()
            proc.stdout.write('ok')
            proc.exit(0)
        async with ssh_service(process_factory=process) as ssh:
            async with http_service(config=config(ssh.port)) as runtime:
                for index in range(2):
                    async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + FAKE_TOKEN},
                            trust_env=False, limits=httpx.Limits(max_keepalive_connections=0)) as client:
                        async with streamable_http_client(runtime.url, http_client=client) as (read, write, get_id):
                            async with ClientSession(read, write) as sdk:
                                await sdk.initialize()
                                assert get_id() is None
                                tools = (await sdk.list_tools()).tools
                                assert [t.name for t in tools] == ['list_nodes', 'connect_node', 'execute_command', 'close_session', 'set_switch_privilege', 'list_switch_command']
                                assert tools[2].inputSchema['required'] == ['session_id', 'command']
                                if index == 0:
                                    assert (await sdk.call_tool('list_nodes')).structuredContent['ok']
                                    a = (await sdk.call_tool('connect_node', {'name': 'node'})).structuredContent['data']['session_id']
                                    b = (await sdk.call_tool('connect_node', {'name': 'node'})).structuredContent['data']['session_id']
                                    assert a != b
                                else:
                                    assert (await sdk.call_tool('execute_command', {'session_id': a, 'command': 'raw'})).structuredContent['ok']
                                    for sid in (a, b):
                                        assert (await sdk.call_tool('close_session', {'session_id': sid})).structuredContent['data'] == {'session_id': sid, 'closed': True}
                assert len(ssh.connections) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize('opening', ['channel', 'exec', 'accepted'])
def test_real_HTTP_force_returns_cancel_envelope_and_late_ACK_keeps_B(ssh_service, http_service, monkeypatch, opening):
    async def scenario():
        b_entered, b_release = asyncio.Event(), asyncio.Event()
        seen = []
        async def process(proc):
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
        async with ssh_service(process_factory=process) as ssh:
            async with http_service(config=config(ssh.port)) as runtime:
                async with httpx.AsyncClient(trust_env=False, timeout=6) as client:
                    a = (await raw_call(client, runtime.url, 'connect_node', {'name': 'node'}))['data']['session_id']
                    b = (await raw_call(client, runtime.url, 'connect_node', {'name': 'node'}))['data']['session_id']
                    manager = runtime.runner.sessions
                    physical = manager._sessions[a].physical
                    pending_b = asyncio.create_task(raw_call(client, runtime.url, 'execute_command', {'session_id': b, 'command': 'B-inflight'}))
                    await b_entered.wait()
                    barrier = ProtocolBarrier(monkeypatch, ssh, opening)
                    barrier.armed = True
                    pending_a = asyncio.create_task(raw_call(client, runtime.url, 'execute_command', {'session_id': a, 'command': 'uncertain'}))
                    try:
                        await asyncio.wait_for(barrier.entered.wait(), 3)
                        operation = manager._sessions[a].operation
                        busy = await raw_call(client, runtime.url, 'execute_command', {'session_id': a, 'command': 'never'})
                        assert busy['error']['code'] == 'SESSION_BUSY'
                        closed = await raw_call(client, runtime.url, 'close_session', {'session_id': a, 'force': True})
                        if opening != 'exec':
                            assert closed['error']['code'] == 'SESSION_CLOSE_FAILED'
                            assert manager._sessions[a].state == 'CLOSING'
                        result = await pending_a
                        assert result['error']['code'] == 'OPERATION_CANCELLED'
                        assert not pending_a.cancelled() and result['data']['remote_process_may_continue']
                        b_release.set()
                        assert (await pending_b)['ok']
                        assert (await raw_call(client, runtime.url, 'execute_command', {'session_id': b, 'command': 'B-after'}))['ok']
                        assert manager._sessions[b].physical is physical and len(ssh.connections) == 1
                        barrier.release()
                        await asyncio.wait_for(asyncio.shield(operation.terminal), 3)
                        await settle_manager(manager)
                        assert a not in manager._sessions
                        assert seen.count('uncertain') == (0 if opening == 'channel' else 1)
                    finally:
                        b_release.set()
                        await barrier.aclose()
                        await asyncio.gather(pending_a, pending_b, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize('mode,code', [('timeout', 'OPERATION_TIMEOUT'),
    ('limit', 'OUTPUT_LIMIT_EXCEEDED'), ('filter', 'COMMAND_REJECTED'),
    ('auth', 'SSH_AUTH_FAILED'), ('tofu', 'HOST_KEY_STORE_FAILED')])
def test_raw_HTTP_remote_and_policy_failures_preserve_results(ssh_service, http_service, monkeypatch, mode, code):
    async def scenario():
        entered = asyncio.Event()
        async def process(proc):
            await proc.stdin.read()
            entered.set()
            proc.stdout.write('prefix' + ('x' * 100 if mode == 'limit' else ''))
            if mode == 'timeout':
                await proc.wait_closed()
            else:
                proc.exit(0)
        async with ssh_service(process_factory=process, password='TEST_BAD' if mode == 'auth' else FAKE_PASSWORD) as ssh:
            document = config(ssh.port, command_timeout_s=0.05, max_output_bytes=10)
            if mode == 'filter':
                document['filter'] = {'blacklist': ['blocked']}
            async with http_service(config=document) as runtime:
                if mode == 'tofu':
                    from ssh_mcp_server.errors import OperationError
                    async def fail(*args, **kwargs):
                        raise OperationError('HOST_KEY_STORE_FAILED')
                    monkeypatch.setattr(runtime.runner.sessions.factory.store, 'commit', fail)
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    connected = await raw_call(client, runtime.url, 'connect_node', {'name': 'node'})
                    if mode in {'auth', 'tofu'}:
                        assert connected['error']['code'] == code and not entered.is_set()
                        assert not runtime.snapshot.state.known_hosts.exists()
                        return
                    sid = connected['data']['session_id']
                    result = await raw_call(client, runtime.url, 'execute_command', {
                        'session_id': sid, 'command': 'blocked' if mode == 'filter' else 'raw'})
                    assert result['error']['code'] == code
                    if mode == 'filter':
                        assert not entered.is_set()
                    else:
                        assert result['data']['stdout'].startswith('prefix')
                        assert result['data']['timed_out'] is (mode == 'timeout')
                        assert result['data']['output_limited'] is (mode == 'limit')
                        assert result['data']['remote_process_may_continue']
    asyncio.run(scenario())


@pytest.mark.parametrize('fault', ['handler', 'dto', 'serialization'])
def test_raw_HTTP_handler_DTO_serialization_faults_stay_safe_envelopes(http_service, monkeypatch, fault):
    async def scenario():
        from ssh_mcp_server.catalog import Catalog
        from ssh_mcp_server.models import ToolResult, ListNodesData
        from ssh_mcp_server.mcp_server import McpAdapter
        async with http_service(config={'groups': []}) as runtime:
            if fault == 'handler':
                async def fail(*args, **kwargs):
                    raise RuntimeError('PRIVATE_DIAGNOSTIC')
                monkeypatch.setattr(McpAdapter, '_dispatch_tool', fail)
            elif fault == 'dto':
                monkeypatch.setattr(Catalog, 'list_nodes', lambda *args: {'PRIVATE_DIAGNOSTIC': True})
            else:
                original = ToolResult[ListNodesData].model_dump
                def fail(self, *args, **kwargs):
                    if kwargs.get('mode') == 'json':
                        raise ValueError('PRIVATE_DIAGNOSTIC')
                    return original(self, *args, **kwargs)
                monkeypatch.setattr(ToolResult[ListNodesData], 'model_dump', fail)
            async with httpx.AsyncClient(trust_env=False) as client:
                result = await raw_call(client, runtime.url, 'list_nodes', {})
                assert result['error']['code'] == 'INTERNAL_ERROR' and result['data'] is None
    asyncio.run(scenario())


def test_real_HTTP_force_retains_already_read_partial_output(ssh_service, http_service):
    async def scenario():
        entered = asyncio.Event()
        async def process(proc):
            await proc.stdin.read()
            proc.stdout.write('confirmed-prefix')
            entered.set()
            await proc.wait_closed()
        async with ssh_service(process_factory=process) as ssh:
            async with http_service(config=config(ssh.port)) as runtime:
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    sid = (await raw_call(client, runtime.url, 'connect_node', {'name': 'node'}))['data']['session_id']
                    task = asyncio.create_task(raw_call(client, runtime.url, 'execute_command', {'session_id': sid, 'command': 'long'}))
                    await entered.wait()
                    operation = runtime.runner.sessions._sessions[sid].operation
                    async with asyncio.timeout(2):
                        while not operation.state.parts[0]:
                            await asyncio.sleep(0)
                    assert (await raw_call(client, runtime.url, 'close_session', {'session_id': sid, 'force': True}))['ok']
                    result = await task
                    assert result['error']['code'] == 'OPERATION_CANCELLED'
                    assert result['data']['stdout'] == 'confirmed-prefix' and not task.cancelled()
    asyncio.run(scenario())

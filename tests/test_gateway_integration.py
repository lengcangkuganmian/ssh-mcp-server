"""Real HTTP two-tool gateway to isolated SSH and audit integration."""
import asyncio
import json
import socket
from datetime import datetime

import asyncssh
import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from conftest import FAKE_PASSWORD, FAKE_PASSPHRASE, FAKE_TOKEN

pytestmark = [pytest.mark.http_integration, pytest.mark.ssh_integration]


@pytest.mark.parametrize("destination", ["file", "console", "both"])
@pytest.mark.parametrize("auth", ["password", "encrypted_key"])
def test_two_tools_http_ssh_audit(ssh_service, http_service, tmp_path, keys, auth, monkeypatch, destination, capsys):
    async def scenario():
        import io
        import sys
        console = io.StringIO()
        monkeypatch.setattr(sys, "stdout", console)
        seen = []
        async def process(proc):
            seen.append((proc.command, proc.term_type, await proc.stdin.read()))
            proc.stdout.write("OUTPUT_SENTINEL 中文")
            proc.stderr.write("ERROR_SENTINEL")
            proc.exit(0)
        key = asyncssh.read_private_key(str(keys[1]), passphrase=FAKE_PASSPHRASE)
        async with ssh_service(user_key=key, process_factory=process) as ssh:
            credentials = ({"password": {"value": FAKE_PASSWORD}} if auth == "password" else
                           {"private_key": str(keys[1]), "passphrase": {"value": FAKE_PASSPHRASE}})
            config = {"logging": {"destination": destination, "redact_patterns": ["PATTERN_SENTINEL"]}, "groups": [{
                "name": "group", "defaults": {"host": "127.0.0.1", "port": ssh.port,
                    "username": "TEST_USER", "tags": ["one", "two"], **credentials},
                "nodes": [{"name": "node"}]}]}
            async with http_service(config=config) as runtime:
                async with httpx.AsyncClient(headers={"Authorization": "Bearer " + FAKE_TOKEN}, trust_env=False, timeout=20) as client:
                    async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            assert [t.name for t in (await session.list_tools()).tools] == ["list_nodes", "connect_node", "execute_command", "close_session", "set_switch_privilege", "list_switch_command"]
                            results = []
                            async def call(tool, args, error=None):
                                response = await session.call_tool(tool, args)
                                data = response.structuredContent
                                assert json.loads(response.content[0].text) == data
                                assert response.isError == (error is not None)
                                if error:
                                    assert data["error"]["code"] == error
                                else:
                                    assert data["ok"]
                                results.append(data)
                                return data
                            listing = await call("list_nodes", {"name": "node", "group": "group", "tags": ["one", "two"]})
                            assert len(listing["data"]["nodes"]) == 1 and not ssh.connections
                            assert not runtime.snapshot.state.known_hosts.exists()
                            sid = (await call("connect_node", {"name": "node"}))["data"]["session_id"]
                            command = "  中文 " + (FAKE_PASSWORD if auth == "password" else FAKE_PASSPHRASE) + " PATTERN_SENTINEL\n next  "
                            result = await call("execute_command", {"session_id": sid, "command": command})
                            assert result["data"]["stdout"] == "OUTPUT_SENTINEL 中文"
                            assert result["data"]["stderr"] == "ERROR_SENTINEL"
                            assert result["data"]["exit_code"] == 0
                            assert seen == [(command, None, "")]
                            pin = runtime.snapshot.state.known_hosts.read_text(encoding="utf-8")
                            assert ssh.host_key.export_public_key().decode().strip() in pin
                            assert ssh.methods and len(ssh.connections) == 1
                            assert len({r["operation_id"] for r in results}) == len(results)
                if destination == "console":
                    assert not runtime.snapshot.logging.path.exists()
                    log = console.getvalue()
                else:
                    log = runtime.snapshot.logging.path.read_text(encoding="utf-8")
                rows = [json.loads(line) for line in log.splitlines()]
                if destination == "both":
                    assert rows == [json.loads(line) for line in console.getvalue().splitlines()]
                for result in results:
                    events = [row for row in rows if row.get("operation_id") == result["operation_id"]]
                    assert [e["event"] for e in events] == ["started", "finished"]
                    assert events[0]["node_name"] == (None if result is results[0] else "node")
                    assert datetime.fromisoformat(events[0]["started_at"]).utcoffset().total_seconds() == 0
                    assert events[1]["duration_ms"] >= 0
                decoded = repr(rows)
                diagnostics = capsys.readouterr().err
                for secret in (FAKE_TOKEN, FAKE_PASSWORD, FAKE_PASSPHRASE, "PATTERN_SENTINEL", "OUTPUT_SENTINEL", "ERROR_SENTINEL", "replacement"):
                    assert secret not in decoded
                    assert secret not in diagnostics
    asyncio.run(scenario())


def test_denied_requests_have_no_remote_effects(ssh_service, http_service, tmp_path):
    async def scenario():
        seen = []
        remote = tmp_path / "denied-remote"
        remote.mkdir()
        source = tmp_path / "denied-source"
        source.write_bytes(b"payload")
        async def process(proc):
            seen.append(proc.command)
            await proc.stdin.read()
            proc.exit(0)
        async with ssh_service(process_factory=process) as ssh:
            config = {"groups": [{"name": "group", "defaults": {"host": "127.0.0.1", "port": ssh.port,
                "username": "TEST_USER", "password": {"value": FAKE_PASSWORD}}, "nodes": [{"name": "node"}]}]}
            async with http_service(config=config) as runtime:
                async with httpx.AsyncClient(trust_env=False) as client:
                    calls = [("execute_command", {"name": "node", "command": "DO_NOT_RUN"}),
                             ("upload", {"name": "node", "local_path": str(source), "remote_path": "/denied"})]
                    for tool, arguments in calls:
                        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
                        for headers, status in [({}, 401), ({"Authorization": "Bearer wrong"}, 401), ({"Authorization": "Bearer " + FAKE_TOKEN, "Origin": "https://invalid.example"}, 403)]:
                            assert (await client.post(runtime.url, headers=headers, json=body)).status_code == status
                    assert not ssh.connections and not seen and not list(remote.iterdir())
                assert "DO_NOT_RUN" not in runtime.snapshot.logging.path.read_text(encoding="utf-8")
                async with httpx.AsyncClient(headers={"Authorization": "Bearer " + FAKE_TOKEN}, trust_env=False) as client:
                    async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            sid = (await session.call_tool("connect_node", {"name": "node"})).structuredContent["data"]["session_id"]
                            assert (await session.call_tool("execute_command", {"session_id": sid, "command": "authorized"})).structuredContent["ok"]
                            assert seen == ["authorized"]
    asyncio.run(scenario())


def test_restart_loads_json_env_and_rules(ssh_service, http_service, tmp_path):
    async def scenario():
        password = {"value": "TEST_PASSWORD_A"}
        async def process(proc):
            await proc.stdin.read()
            proc.stdout.write("ok")
            proc.exit(0)
        async with ssh_service(password_source=lambda: password["value"], process_factory=process) as ssh:
            config = {"filter": {"blacklist": ["blocked_a"]}, "groups": [{"name": "group", "defaults": {
                "host": "127.0.0.1", "port": ssh.port, "username": "TEST_USER",
                "password": {"env": "TEST_PASSWORD"}, "tags": ["old"]}, "nodes": [{"name": "node"}]}]}
            path, env = tmp_path / "restart.json", tmp_path / "restart.env"
            def write(token, secret):
                path.write_text(json.dumps(config), encoding="utf-8")
                env.write_text(f"SSH_MCP_BEARER_TOKEN={token}\nTEST_PASSWORD={secret}\n", encoding="utf-8")
            write("TEST_TOKEN_A", password["value"])
            async def inspect(runtime, token, tag, blocked):
                async with httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False) as client:
                    async with streamable_http_client(runtime.url, http_client=client) as (read, write_stream, _):
                        async with ClientSession(read, write_stream) as session:
                            await session.initialize()
                            nodes = (await session.call_tool("list_nodes", {})).structuredContent["data"]["nodes"]
                            assert nodes[0]["tags"] == [tag]
                            sid = (await session.call_tool("connect_node", {"name": "node"})).structuredContent["data"]["session_id"]
                            assert (await session.call_tool("execute_command", {"session_id": sid, "command": "allowed"})).structuredContent["ok"]
                            assert (await session.call_tool("execute_command", {"session_id": sid, "command": blocked})).isError
            async with http_service(config_path=path, env_file=env, environ={}, preserve_runtime_paths=True) as first:
                await inspect(first, "TEST_TOKEN_A", "old", "blocked_a")
                pin = first.snapshot.state.known_hosts.read_bytes()
                config["groups"][0]["defaults"]["tags"] = ["new"]
                config["filter"]["blacklist"] = ["blocked_b"]
                write("TEST_TOKEN_B", "TEST_PASSWORD_B")
                async with httpx.AsyncClient(trust_env=False) as client:
                    assert (await client.post(first.url, headers={"Authorization": "Bearer TEST_TOKEN_B"})).status_code == 401
                await inspect(first, "TEST_TOKEN_A", "old", "blocked_a")
            password["value"] = "TEST_PASSWORD_B"
            async with http_service(config_path=path, env_file=env, environ={}, preserve_runtime_paths=True) as second:
                async with httpx.AsyncClient(trust_env=False) as client:
                    assert (await client.post(second.url, headers={"Authorization": "Bearer TEST_TOKEN_A"})).status_code == 401
                await inspect(second, "TEST_TOKEN_B", "new", "blocked_b")
                assert second.snapshot.state.known_hosts.read_bytes() == pin
            log = second.snapshot.logging.path.read_text(encoding="utf-8")
            assert log.count('"service_started"') == 2
            for secret in ("TEST_TOKEN_A", "TEST_TOKEN_B", "TEST_PASSWORD_A", "TEST_PASSWORD_B"):
                assert secret not in log
    asyncio.run(scenario())


def test_config_path_defaults_to_fixture_environment(http_service, tmp_path):
    async def scenario():
        config = tmp_path / "config.json"
        env = tmp_path / ".env"
        config.write_text(json.dumps({"groups": []}), encoding="utf-8")
        env.write_text("SSH_MCP_BEARER_TOKEN=TEST_ENV_FILE_TOKEN\n", encoding="utf-8")
        async with http_service(config_path=config, env_file=env) as runtime:
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.post(runtime.url, headers={"Authorization": "Bearer TEST_ENV_FILE_TOKEN"})
                assert response.status_code == 401
            async with httpx.AsyncClient(headers={"Authorization": "Bearer " + FAKE_TOKEN}, trust_env=False) as client:
                async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        result = await session.call_tool("list_nodes", {})
                        assert not result.isError and result.structuredContent["data"]["nodes"] == []
    asyncio.run(scenario())


def test_dual_marker_network_guard(ssh_service, http_service):
    async def scenario():
        async with ssh_service() as ssh, http_service(config={"groups": []}) as http:
            async with httpx.AsyncClient(trust_env=False) as client:
                assert (await client.post(http.url)).status_code == 401
            loop = asyncio.get_running_loop()
            for host, port in (("127.0.0.1", 1), ("192.0.2.1", 22)):
                with pytest.raises(AssertionError):
                    await asyncssh.connect(host, port, config=None)
                with socket.socket() as sock:
                    with pytest.raises(AssertionError):
                        sock.connect((host, port))
                    with pytest.raises(AssertionError):
                        sock.connect_ex((host, port))
                    with pytest.raises(AssertionError):
                        await loop.sock_connect(sock, (host, port))
                with pytest.raises(AssertionError):
                    await loop.create_connection(asyncio.Protocol, host, port)
    asyncio.run(scenario())


def test_remote_failure_is_safe_over_http(ssh_service, http_service, tmp_path, capsys):
    async def scenario():
        service = ssh_service(password="OTHER_TEST_PASSWORD")
        async with service as ssh:
            config = {"groups": [{"name": "group", "defaults": {"host": "127.0.0.1", "port": ssh.port,
                "username": "SECRET_USERNAME_SENTINEL", "password": {"value": FAKE_PASSWORD}}, "nodes": [{"name": "node"}]}]}
            async with http_service(config=config) as runtime:
                async with httpx.AsyncClient(headers={"Authorization": "Bearer " + FAKE_TOKEN}, trust_env=False) as client:
                    async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            calls = [("connect_node", {"name": "node"}, "SSH_AUTH_FAILED")]
                            for tool, args, code in calls:
                                result = await session.call_tool(tool, args)
                                assert result.isError and result.structuredContent["error"]["code"] == code
                                assert json.loads(result.content[0].text) == result.structuredContent
                                assert "127.0.0.1" not in json.dumps(result.structuredContent)
                                assert "SECRET_USERNAME_SENTINEL" not in json.dumps(result.structuredContent)
                log = runtime.snapshot.logging.path.read_text(encoding="utf-8")
                assert "SECRET_USERNAME_SENTINEL" not in log and FAKE_PASSWORD not in log and FAKE_TOKEN not in log
    asyncio.run(scenario())
    assert "SECRET_USERNAME_SENTINEL" not in capsys.readouterr().err


def test_gateway_shutdown_releases_real_resources(ssh_service, http_service, tmp_path):
    from ssh_mcp_server.known_hosts import HostKeyStore
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def process(proc):
            await proc.stdin.read()
            if proc.command == "long":
                entered.set()
                await release.wait()
            else:
                proc.stdout.write("ok")
            proc.exit(0)
        async with ssh_service(process_factory=process) as ssh:
            config = {"groups": [{"name": "group", "defaults": {"host": "127.0.0.1", "port": ssh.port,
                "username": "TEST_USER", "password": {"value": FAKE_PASSWORD}}, "nodes": [{"name": "node"}]}]}
            async with http_service(config=config) as runtime:
                async def client_work():
                    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + FAKE_TOKEN}, trust_env=False, timeout=10) as client:
                        async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                            async with ClientSession(read, write) as session:
                                await session.initialize()
                                sid = (await session.call_tool("connect_node", {"name": "node"})).structuredContent["data"]["session_id"]
                                assert (await session.call_tool("execute_command", {"session_id": sid, "command": "short"})).structuredContent["ok"]
                                await session.call_tool("execute_command", {"session_id": sid, "command": "long"})
                client_task = asyncio.create_task(client_work())
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    runtime.server.should_exit = True
                    await asyncio.wait_for(asyncio.shield(runtime.task), 10)
                    await asyncio.wait_for(asyncio.gather(client_task, return_exceptions=True), 5)
                finally:
                    release.set()
                    if not client_task.done():
                        client_task.cancel()
                        await asyncio.gather(client_task, return_exceptions=True)
                manager = runtime.runner.sessions
                assert not runtime.runner._active and not manager._sessions
                from inventory_support import settle_manager
                await settle_manager(manager)
                assert not manager._tasks and manager._reaper.done()
                assert all(not pool.physicals for pool in manager._pools.values())
                assert not runtime.sink.available
                await asyncio.wait_for(asyncio.gather(*(conn.wait_closed() for conn in ssh.connections)), 5)
                store = HostKeyStore(runtime.snapshot.state.known_hosts)
                await store.start()
                await store.aclose()
                with socket.socket() as sock:
                    token = ssh.policy.listener.set(True)
                    try:
                        sock.bind(("127.0.0.1", runtime.snapshot.http.port))
                    finally:
                        ssh.policy.listener.reset(token)
                log = runtime.snapshot.logging.path
                rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
                long_start = next(row for row in rows if row.get("event") == "started" and row.get("inputs", {}).get("command") == "long")
                assert any(row.get("event") == "finished" and row.get("operation_id") == long_start["operation_id"] for row in rows)
                log.rename(log.with_suffix(".closed"))
    asyncio.run(scenario())


@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
def test_retired_tools_do_not_disturb_inflight_command(ssh_service, http_service, tmp_path, protocol, monkeypatch):
    """Retired names with full former inputs never acquire SSH or touch files."""
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        seen, connections = [], []
        original = asyncssh.connect
        async def connect(*args, **kwargs):
            connections.append(True)
            return await original(*args, **kwargs)
        monkeypatch.setattr(asyncssh, 'connect', connect)
        async def process(proc):
            seen.append(proc.command)
            await proc.stdin.read()
            if proc.command == 'long':
                entered.set()
                await release.wait()
            proc.stdout.write('healthy')
            proc.exit(0)
        sandbox = tmp_path / 'retired-tree'
        sandbox.mkdir()
        (sandbox / 'existing-directory').mkdir()
        sentinel = sandbox / 'sentinel'
        sentinel.write_bytes(b'TEST_ONLY_UNCHANGED')
        destination = sandbox / 'not-created'
        def tree():
            return {p.relative_to(sandbox): p.read_bytes() if p.is_file() else None
                    for p in sandbox.rglob('*')}
        async with ssh_service(process_factory=process) as ssh:
            config = {'groups': [{'name': 'group', 'defaults': {'host': '127.0.0.1', 'port': ssh.port,
                'username': 'TEST_USER', 'password': {'value': FAKE_PASSWORD}}, 'nodes': [{'name': 'node'}]}]}
            async with http_service(config=config) as runtime:
                manager = runtime.runner.sessions
                acquired = []
                acquire = manager.reserve_execute
                async def observed_acquire(*args, **kwargs):
                    acquired.append(True)
                    return await acquire(*args, **kwargs)
                monkeypatch.setattr(manager, 'reserve_execute', observed_acquire)
                results = []
                header_events = []
                async def no_session_header(message):
                    assert 'mcp-session-id' not in message.headers
                    header_events.append(True)
                async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + FAKE_TOKEN}, trust_env=False,
                        limits=httpx.Limits(max_keepalive_connections=0),
                        event_hooks={'request': [no_session_header], 'response': [no_session_header]}) as client:
                    async def retired():
                        before = tree()
                        acquired_before, connected_before, seen_before = len(acquired), len(connections), list(seen)
                        for tool in ('upload', 'download'):
                            full = {'name': 'node', 'local_path': str(sentinel if tool == 'upload' else destination),
                                    'remote_path': '/RETIRED_INPUT_SENTINEL', 'protocol': protocol,
                                    'recursive': True, 'overwrite': True}
                            for args in (full, {}, {**full, 'host': 'RETIRED_INPUT_SENTINEL'}):
                                response = await client.post(runtime.url, headers={'Accept': 'application/json, text/event-stream'},
                                    json={'jsonrpc': '2.0', 'id': 77, 'method': 'tools/call',
                                          'params': {'name': tool, 'arguments': args}})
                                assert response.status_code == 200 and 'mcp-session-id' not in response.headers
                                result = response.json()['result']
                                payload = result['structuredContent']
                                results.append(payload)
                                assert result['isError'] and not payload['ok'] and payload['data'] is None
                                assert set(payload) == {'ok', 'operation_id', 'data', 'error', 'audit_warning'}
                                assert payload['error'] == {'code': 'INVALID_ARGUMENT', 'message': __import__('ssh_mcp_server.errors', fromlist=['public_message']).public_message('INVALID_ARGUMENT')}
                                assert json.loads(result['content'][0]['text']) == payload
                                assert 'RETIRED_INPUT_SENTINEL' not in response.text
                        assert len(acquired) == acquired_before and len(connections) == connected_before and seen == seen_before
                        assert not destination.exists() and sentinel.read_bytes() == b'TEST_ONLY_UNCHANGED'
                        assert before == tree()
                    await retired()
                    assert not ssh.connections and not acquired
                    async with streamable_http_client(runtime.url, http_client=client) as (read, write, get_id):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            assert get_id() is None
                            sid = (await session.call_tool('connect_node', {'name': 'node'})).structuredContent['data']['session_id']
                            pending = asyncio.create_task(session.call_tool('execute_command', {'session_id': sid, 'command': 'long'}))
                            try:
                                await asyncio.wait_for(entered.wait(), 3)
                                handle = manager._sessions[sid].physical
                                await retired()
                                assert manager._sessions[sid].physical is handle and handle.healthy()
                                assert not pending.done() and manager._sessions[sid].operation is not None
                                release.set()
                                result = await pending
                                results.append(result.structuredContent)
                                assert result.structuredContent['data']['stdout'] == 'healthy'
                            finally:
                                release.set()
                                if not pending.done(): pending.cancel()
                                await asyncio.gather(pending, return_exceptions=True)
                    assert manager._sessions[sid].physical is handle and handle.healthy()
                # A fully new SDK/HTTP client can reuse the process pool, without an HTTP ID.
                async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + FAKE_TOKEN}, trust_env=False,
                        event_hooks={'request': [no_session_header], 'response': [no_session_header]}) as fresh:
                    async with streamable_http_client(runtime.url, http_client=fresh) as (read, write, get_id):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            assert get_id() is None
                            assert [t.name for t in (await session.list_tools()).tools] == ['list_nodes', 'connect_node', 'execute_command', 'close_session', 'set_switch_privilege', 'list_switch_command']
                            result = await session.call_tool('execute_command', {'session_id': sid, 'command': 'after'})
                            results.append(result.structuredContent)
                            assert result.structuredContent['data']['stdout'] == 'healthy'
                assert seen == ['long', 'after'] and len(connections) == len(ssh.connections) == 1
                assert header_events
                assert manager._sessions[sid].state == 'IDLE'
                assert len(manager._pools['node'].physicals) == 1
                rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding='utf-8').splitlines()]
                for result in results:
                    events = [row for row in rows if row.get('operation_id') == result['operation_id']]
                    assert [row['event'] for row in events] == ['started', 'finished']
                    if events[0]['tool'] == 'unknown':
                        assert events[0]['inputs'] == {} and events[0]['node_name'] is None
                assert 'RETIRED_INPUT_SENTINEL' not in repr(rows)
                for row in rows:
                    assert not set(row) & {'files_transferred', 'directories_created', 'bytes_transferred', 'skipped_links'}
                    if row.get('tool') == 'execute_command' and row['event'] == 'finished':
                        assert row['partial'] is False and row['exit_code'] == 0 and row['duration_ms'] >= 0
    asyncio.run(scenario())

"""Validate shipped examples with generated credentials only."""
import ast
import json
import shutil
import re
from dataclasses import asdict
import pytest

from conftest import FAKE_PASSPHRASE, ROOT
from ssh_mcp_server.app import prepare


def test_example_config_inheritance(tmp_path, keys):
    config = tmp_path / "config.example.json"
    shutil.copyfile(ROOT / "config.example.json", config)
    limits = {'connect_timeout_s': 15, 'command_timeout_s': 60,
              'max_output_bytes': 1048576, 'shutdown_grace_s': 5,
              'max_sessions_per_connection': 10, 'max_connections_per_node': 5,
              'session_idle_timeout_s': 1800, 'ssh_keepalive_interval_s': 15}
    raw_service = json.loads(config.read_text(encoding='utf-8'))
    assert raw_service['limits'] == limits
    retired = {'transfer_timeout_s', 'idle_connection_s', 'max_concurrent_operations', 'max_operations_per_node'}
    assert not retired & raw_service['limits'].keys()
    shutil.copyfile(ROOT / "config.inventory.example.json", tmp_path / "config.inventory.json")
    key_dir = tmp_path / "secrets"
    key_dir.mkdir()
    shutil.copyfile(keys[1], key_dir / "EXAMPLE_KEY")
    env = tmp_path / ".env"
    env.write_text("SSH_MCP_BEARER_TOKEN=TEST_TOKEN\nEXAMPLE_NODE_PASSWORD=TEST_PASSWORD\n"
                   f"EXAMPLE_KEY_PASSPHRASE={FAKE_PASSPHRASE}\n", encoding="utf-8")
    snapshot = prepare(config, env, env_file_explicit=True, environ={})
    assert asdict(snapshot.limits) == limits
    # Every retired key is rejected by the real loader, not merely absent in the sample.
    from ssh_mcp_server.errors import StartupError
    for field in retired:
        raw_service['limits'][field] = None
        config.write_text(json.dumps(raw_service), encoding='utf-8')
        with pytest.raises(StartupError) as failure:
            prepare(config, env, env_file_explicit=True, environ={})
        assert failure.value.code == 'CONFIG_FIELD_REMOVED'
        del raw_service['limits'][field]
    config.write_text(json.dumps(raw_service), encoding='utf-8')
    raw_service.pop('limits')
    config.write_text(json.dumps(raw_service), encoding='utf-8')
    assert asdict(prepare(config, env, env_file_explicit=True, environ={}).limits) == limits
    key, password, windows = snapshot.nodes
    assert key.tags == ("example", "linux") and key.private_key is not None
    assert password.tags == () and password.private_key is None and password.passphrase is None
    assert password.password == "TEST_PASSWORD"
    assert (snapshot.limits.max_sessions_per_connection, snapshot.limits.max_connections_per_node,
            snapshot.limits.session_idle_timeout_s, snapshot.limits.ssh_keepalive_interval_s) == (10, 5, 1800, 15)
    assert windows.group == "example-windows" and windows.private_key is None
    assert key.host == 'linux.example.invalid' and password.host == 'password.example.invalid'
    assert key.private_key_bytes and key.passphrase == FAKE_PASSPHRASE
    assert key.description == 'REPLACE_ME_DESCRIPTION' and password.description == ''
    assert key.encoding == password.encoding == 'utf-8' and windows.encoding == 'gbk'
    assert windows.tags == () and windows.passphrase is None
    raw = json.loads((tmp_path / "config.inventory.json").read_text(encoding="utf-8"))
    assert raw["groups"][1]["defaults"]["password"]["value"].startswith("REPLACE_ME_")
    assert all(line.split("=", 1)[1].startswith("REPLACE_ME_") for line in
               (ROOT / ".env.example").read_text(encoding="utf-8").splitlines() if line and not line.startswith("#"))


@pytest.mark.http_integration
@pytest.mark.parametrize("empty", [True, False], ids=["empty", "ordered-cross-group"])
def test_example_client_real_http(http_service, monkeypatch, capsys, empty):
    import asyncio
    import importlib.util
    from conftest import FAKE_PASSWORD, FAKE_TOKEN

    spec = importlib.util.spec_from_file_location("example_http_client", ROOT / "examples" / "http_client.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    defaults = {"host": "example.invalid", "username": "TEST_ONLY_USER",
                "password": {"value": FAKE_PASSWORD}, "port": 22408}
    config = {"groups": [] if empty else [
        {"name": "Z组", "defaults": defaults, "nodes": [
            {"name": "zulu", "tags": ["public"], "description": "公开节点", "os_type": "linux"},
        ]},
        {"name": "A组", "defaults": defaults, "nodes": [{"name": "alpha", "description": "另一个节点"}]},
    ]}
    expected = [] if empty else [
        {"name": "zulu", "group": "Z组", "tags": ["public"], "description": "公开节点", "os_type": "linux"},
        {"name": "alpha", "group": "A组", "tags": [], "description": "另一个节点"},
    ]

    async def scenario():
        from ssh_mcp_server.mcp_server import McpAdapter
        original = McpAdapter.asgi
        observed_headers = []
        def observed(adapter, snapshot, sink):
            application = original(adapter, snapshot, sink)
            async def wrapper(scope, receive, send):
                if scope['type'] == 'http':
                    assert all(key.lower() != b'mcp-session-id' for key, _ in scope['headers'])
                    observed_headers.append('request')
                async def checked(message):
                    if message['type'] == 'http.response.start':
                        assert all(key.lower() != b'mcp-session-id' for key, _ in message['headers'])
                        observed_headers.append('response')
                    await send(message)
                await application(scope, receive, checked)
            return wrapper
        monkeypatch.setattr(McpAdapter, 'asgi', observed)
        async with http_service(config=config) as runtime:
            monkeypatch.setenv("SSH_MCP_BEARER_TOKEN", FAKE_TOKEN)
            monkeypatch.setenv("SSH_MCP_URL", runtime.url)
            await module.main()
        assert observed_headers.count('request') == observed_headers.count('response') >= 3
        rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding="utf-8").splitlines()]
        operations = [row for row in rows if row.get("tool")]
        assert [row["tool"] for row in operations] == ["list_nodes", "list_nodes"]
        assert [row["event"] for row in operations] == ["started", "finished"]
        assert operations[1]["success"] is True
        assert operations[0]["operation_id"] == operations[1]["operation_id"]
    asyncio.run(scenario())
    captured = capsys.readouterr()
    lines = captured.out.strip().splitlines()
    assert lines[0] == 'Tools: list_nodes, connect_node, execute_command, close_session, set_switch_privilege'
    envelope = ast.literal_eval('\n'.join(lines[1:]))
    assert set(envelope) == {"ok", "operation_id", "data", "error", "audit_warning"}
    assert envelope["ok"] is True and envelope["error"] is None and envelope["audit_warning"] is False
    assert isinstance(envelope["operation_id"], str) and envelope["operation_id"]
    assert envelope["data"] == {"nodes": expected}
    for node in envelope["data"]["nodes"]:
        assert set(node) == ({"name", "group", "tags", "description", "os_type"}
                             if "os_type" in node else {"name", "group", "tags", "description"})
    for secret in (FAKE_TOKEN, FAKE_PASSWORD, "example.invalid", "TEST_ONLY_USER"):
        assert secret not in captured.out + captured.err


@pytest.mark.http_integration
@pytest.mark.ssh_integration
@pytest.mark.parametrize('fail_after_execute', [False, True], ids=['success', 'finally-close'])
def test_readme_four_tool_snippet_real_http(http_service, ssh_service, fail_after_execute):
    """Run the documented JSON sequence with fixture values against inert SSH."""
    import asyncio
    import hashlib
    import uuid
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from conftest import FAKE_PASSWORD, FAKE_TOKEN

    blocks = re.findall(r'^```json\n(.*?)^```', (ROOT / 'README.md').read_text(encoding='utf-8'), re.M | re.S)
    snippets = [block for block in blocks if '"connect_node"' in block]
    assert len(snippets) == 1
    requests = [json.loads(line) for line in snippets[0].splitlines()]
    assert [request['name'] for request in requests] == [
        'list_nodes', 'list_nodes', 'connect_node', 'execute_command', 'close_session']
    assert requests[0]['arguments'] == {}
    assert requests[1]['arguments'] == {'group': 'example-group'}
    assert requests[2]['arguments'] == {'name': 'example-node'}
    assert requests[3]['arguments'] == {'session_id': '<returned-session-id>', 'command': 'pwd'}
    assert requests[4]['arguments'] == {'session_id': '<returned-session-id>'}

    async def readme_example(session):
        for request in requests[:3]:
            result = await session.call_tool(**request)
            if request['name'] == 'list_nodes':
                assert [node['name'] for node in result.structuredContent['data']['nodes']] == ['example-node']
        session_id = result.structuredContent['data']['session_id']
        try:
            await session.call_tool(requests[3]['name'], requests[3]['arguments'] | {'session_id': session_id})
        finally:
            await session.call_tool(requests[4]['name'], requests[4]['arguments'] | {'session_id': session_id})
    calls, commands = [], []

    async def handler(process):
        assert process.command == 'pwd' and process.get_terminal_type() is None and not process.env
        assert await process.stdin.read() == ''
        commands.append(process.command)
        process.stdout.write('/TEST_ONLY_README\n')
        process.exit(0)
        await process.wait_closed()

    async def scenario():
        async with ssh_service(process_factory=handler) as ssh:
            config = {'groups': [{'name': 'example-group', 'nodes': [{'name': 'example-node', 'host': '127.0.0.1',
                      'port': ssh.port, 'username': 'TEST_ONLY_USER', 'password': {'value': FAKE_PASSWORD}}]}],
                      'filter': {'mode': 'whitelist', 'whitelist': ['pwd']}}
            async with http_service(config=config) as runtime:
                async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + FAKE_TOKEN}, trust_env=False) as client:
                    async with streamable_http_client(runtime.url, http_client=client) as (read, write, get_id):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            class Observed:
                                async def call_tool(self, name, arguments=None):
                                    result = await session.call_tool(name, arguments)
                                    payload = result.structuredContent
                                    assert set(payload) == {'ok', 'operation_id', 'data', 'error', 'audit_warning'}
                                    if json.loads(result.content[0].text) != payload:
                                        raise AssertionError('README result representations differ')
                                    assert result.isError is (not payload['ok'])
                                    assert payload['ok'] is True and payload['error'] is None
                                    assert payload['audit_warning'] is False
                                    assert str(uuid.UUID(payload['operation_id'])) == payload['operation_id']
                                    calls.append((name, arguments, payload['data']))
                                    if name == 'execute_command':
                                        assert payload['data']['stdout'] == '/TEST_ONLY_README\n'
                                        assert payload['data']['exit_code'] == 0
                                        if fail_after_execute:
                                            raise RuntimeError('TEST_ONLY_CLIENT_FAILURE')
                                    return result
                            if fail_after_execute:
                                with pytest.raises(RuntimeError, match='TEST_ONLY_CLIENT_FAILURE'):
                                    await readme_example(Observed())
                            else:
                                await readme_example(Observed())
                            assert get_id() is None
                assert [call[0] for call in calls] == [request['name'] for request in requests]
                session_id = calls[2][2]['session_id']
                if (calls[3][1] != {'session_id': session_id, 'command': 'pwd'}
                        or calls[4][1] != {'session_id': session_id}
                        or calls[4][2] != {'session_id': session_id, 'closed': True}):
                    raise AssertionError('README logical ID propagation/close contract')
                manager = runtime.runner.sessions
                counts = (len(manager._sessions), sum(len(pool.physicals) for pool in manager._pools.values()),
                          len(runtime.runner._active), len(runtime.runner._admissions))
                assert counts == (0, 0, 0, 0)
                assert len(ssh.connections) == len(commands) == 1
                await asyncio.wait_for(ssh.connections[0].wait_closed(), 5)
                assert ssh.connections[0].is_closed()
            owned_tasks = len(manager._tasks)
            assert owned_tasks == 0
            rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding='utf-8').splitlines()]
            selected = [row for row in rows if row.get('tool')]
            assert [row['tool'] for row in selected] == [name for name, _, _ in calls for _ in range(2)]
            assert [row['event'] for row in selected] == ['started', 'finished'] * 5
            reference = hashlib.sha256(session_id.encode()).hexdigest()
            for index in range(0, len(selected), 2):
                assert selected[index]['operation_id'] == selected[index + 1]['operation_id']
            assert all(row['session_ref'] == reference for row in selected if row['tool'] in {'execute_command', 'close_session'})
            if session_id in json.dumps(rows):
                raise AssertionError('README audit contains a raw logical ID')
    asyncio.run(scenario())

"""Validate shipped examples with generated credentials only."""
import ast
import json
import shutil

import pytest

from conftest import FAKE_PASSPHRASE, ROOT
from ssh_mcp_server.app import prepare


def test_example_config_inheritance(tmp_path, keys):
    config = tmp_path / "config.example.json"
    shutil.copyfile(ROOT / "config.example.json", config)
    assert 'transfer_timeout_s' not in json.loads(config.read_text(encoding='utf-8'))['limits']
    shutil.copyfile(ROOT / "config.inventory.example.json", tmp_path / "config.inventory.json")
    key_dir = tmp_path / "secrets"
    key_dir.mkdir()
    shutil.copyfile(keys[1], key_dir / "EXAMPLE_KEY")
    env = tmp_path / ".env"
    env.write_text("SSH_MCP_BEARER_TOKEN=TEST_TOKEN\nEXAMPLE_NODE_PASSWORD=TEST_PASSWORD\n"
                   f"EXAMPLE_KEY_PASSPHRASE={FAKE_PASSPHRASE}\n", encoding="utf-8")
    snapshot = prepare(config, env, env_file_explicit=True, environ={})
    key, password, windows = snapshot.nodes
    assert key.tags == ("example", "linux") and key.private_key is not None
    assert password.tags == () and password.private_key is None and password.passphrase is None
    assert password.password == "TEST_PASSWORD"
    assert (snapshot.limits.max_sessions_per_connection, snapshot.limits.max_connections_per_node,
            snapshot.limits.session_idle_timeout_s, snapshot.limits.ssh_keepalive_interval_s) == (10, 5, 1800, 15)
    assert windows.group == "example-windows" and windows.private_key is None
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
    assert lines[0] == 'Tools: list_nodes, connect_node, execute_command, close_session'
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

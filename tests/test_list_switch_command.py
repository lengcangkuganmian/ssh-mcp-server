"""Session-free switch template discovery over real local MCP HTTP."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
from uuid import UUID

import asyncssh
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest

from conftest import FAKE_PASSWORD, FAKE_TOKEN
from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.config import parse_inventory
from ssh_mcp_server.errors import public_message
from test_http_integration import protocol_headers
from test_inventory_sessions import until

pytestmark = pytest.mark.http_integration

ENVIRONMENT = {"SSH_MCP_BEARER_TOKEN": FAKE_TOKEN, "TEST_SWITCH_PASSWORD": FAKE_PASSWORD}
IOS_RULES = ["show interfaces GigabitEthernet*", "show version", "show *", "show vlan id *"]
OVERRIDE_RULES = ["show ip route 10.*", "show vlan id *"]
VRP_RULES = ["display vlan *", "display version"]


def document():
    return {"switch_templates": {
        "ios": {"os_type": "ios", "whitelist": list(IOS_RULES)},
        "override": {"os_type": "ios", "whitelist": list(OVERRIDE_RULES)},
        "comware": {"os_type": "vrp", "cli_profile": "comware", "whitelist": list(VRP_RULES)},
    }, "groups": [
        {"name": "switches", "defaults": {
            "host": "private.example.invalid", "port": 22999, "username": "TEST_PRIVATE_USER",
            "password": {"env": "TEST_SWITCH_PASSWORD"}, "os_type": "ios", "template": "ios",
        }, "nodes": [{"name": "Edge"}, {"name": "override", "template": "override"},
                     {"name": "vrp", "os_type": "vrp", "template": "comware"},
                     {"name": "all"}, {"name": "*"}]},
        {"name": "servers", "defaults": {
            "host": "private-server.example.invalid", "username": "TEST_PRIVATE_USER",
            "password": {"value": FAKE_PASSWORD},
        }, "nodes": [{"name": "linux", "os_type": "linux"}, {"name": "windows", "os_type": "windows"},
                     {"name": "untyped"}]},
    ]}


@pytest.fixture
def ssh_attempts(monkeypatch):
    attempts = []

    async def forbidden(*args, **kwargs):
        attempts.append((args, kwargs))
        raise AssertionError("template discovery attempted SSH")

    monkeypatch.setattr(asyncssh, "connect", forbidden)
    return attempts


@asynccontextmanager
async def sdk_client(runtime):
    async def sessionless(message):
        assert "mcp-session-id" not in message.headers

    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + FAKE_TOKEN}, trust_env=False,
            timeout=5, event_hooks={"request": [sessionless], "response": [sessionless]}) as client:
        async with streamable_http_client(runtime.url, http_client=client) as (read, write, get_id):
            async with ClientSession(read, write) as sdk:
                await sdk.initialize()
                assert get_id() is None
                yield sdk
                assert get_id() is None


def envelope(result, code=None):
    if not isinstance(result, dict):
        result = result.model_dump(mode="json")
    payload = result["structuredContent"]
    assert set(payload) == {"ok", "operation_id", "data", "error", "audit_warning"}
    assert str(UUID(payload["operation_id"])) == payload["operation_id"]
    assert len(result["content"]) == 1 and result["content"][0]["type"] == "text"
    assert json.loads(result["content"][0]["text"]) == payload
    assert result["isError"] is (code is not None) and payload["ok"] is (code is None)
    assert payload["error"] == ({"code": code, "message": public_message(code)} if code else None)
    if code:
        assert payload["data"] is None
    for secret in (FAKE_PASSWORD, FAKE_TOKEN, "private.example.invalid", "TEST_PRIVATE_USER",
                   "private-server.example.invalid", "TEST_UNTRUSTED"):
        assert secret not in json.dumps(result)
    return payload


def idle(runtime, ssh_attempts):
    manager = runtime.runner.sessions
    assert ssh_attempts == [] and not manager._sessions
    assert all(not pool.physicals for pool in manager._pools.values())
    assert not runtime.snapshot.state.known_hosts.exists()


@pytest.mark.parametrize("policy", [
    {"mode": "whitelist", "whitelist": ["^never-allowed$"]},
    {"mode": "blacklist", "blacklist": [".*"]},
])
def test_list_switch_command_schema_order_inheritance_and_no_connections(http_service, ssh_attempts, policy):
    async def scenario():
        config = document() | {"filter": policy}
        async with http_service(config=config, environ=ENVIRONMENT, listener_port=5002) as runtime:
            async with sdk_client(runtime) as sdk:
                tools = (await sdk.list_tools()).tools
                assert [tool.name for tool in tools] == ["list_nodes", "connect_node", "execute_command",
                    "close_session", "set_switch_privilege", "list_switch_command"]
                tool = tools[5]
                assert tool.inputSchema == {"type": "object", "additionalProperties": False,
                    "required": ["name"], "properties": tools[1].inputSchema["properties"]}
                assert tool.inputSchema["properties"]["name"]["type"] == "string"
                assert tool.inputSchema["properties"]["name"]["minLength"] == 1
                assert tool.inputSchema["properties"]["name"]["maxLength"] == 128
                assert tool.annotations.readOnlyHint is True
                assert tool.annotations.destructiveHint is False and tool.annotations.openWorldHint is False
                for hint in ("只读", "连接前", "不建立 SSH", "不需要会话", "全局唯一", "区分大小写", "不代表绕过全局过滤"):
                    assert hint in tool.description
                output = tool.outputSchema["$defs"]["ListSwitchCommandData"]
                assert output["type"] == "object" and output["additionalProperties"] is False
                assert output["required"] == ["name", "whitelist"]
                assert output["properties"]["name"]["type"] == "string"
                assert output["properties"]["whitelist"] == {
                    "type": "array", "items": {"type": "string"}, "title": "Whitelist"}
                expected = [("Edge", IOS_RULES), ("override", OVERRIDE_RULES), ("vrp", VRP_RULES),
                            ("all", IOS_RULES), ("*", IOS_RULES)]
                ids = []
                for name, rules in expected:
                    payload = envelope(await sdk.call_tool("list_switch_command", {"name": name}))
                    assert payload["data"] == {"name": name, "whitelist": rules}
                    assert payload["audit_warning"] is False
                    ids.append(payload["operation_id"])
                    idle(runtime, ssh_attempts)
            rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding="utf-8").splitlines()]
            operations = [row for row in rows if row.get("tool") == "list_switch_command"]
            assert [row["event"] for row in operations] == ["started", "finished"] * len(expected)
            assert [row["operation_id"] for row in operations] == [item for item in ids for _ in range(2)]
            assert [row["inputs"] for row in operations] == [{"name": name} for name, _ in expected for _ in range(2)]
            assert all(row["operation"] == "list" and row["session_ref"] is None for row in operations)
            assert all(row["success"] is True for row in operations if row["event"] == "finished")
            assert all("whitelist" not in row for row in operations)
    asyncio.run(scenario())


def test_list_switch_command_errors_are_strict_and_audited(http_service, ssh_attempts):
    async def scenario():
        async with http_service(config=document(), environ=ENVIRONMENT, listener_port=5002) as runtime:
            cases = [(args, "INVALID_ARGUMENT") for args in (
                {}, {"name": None}, {"name": 1}, {"name": True}, {"name": []}, {"name": {}},
                {"name": ""}, {"name": " "}, {"name": " Edge"}, {"name": "Edge "}, {"name": "x" * 129},
                {"host": "TEST_UNTRUSTED"}, {"group": "switches"}, {"session_id": "TEST_UNTRUSTED"},
                *({"name": "Edge", key: "TEST_UNTRUSTED"} for key in ("host", "group", "session_id", "item", "tags")),
            )] + [(None, "INVALID_ARGUMENT")]
            cases += [({"name": name}, "NODE_NOT_FOUND") for name in ("missing", "edge", "EDGE")]
            cases += [({"name": name}, "SWITCH_UNSUPPORTED") for name in ("linux", "windows", "untyped")]
            expected = []
            async with sdk_client(runtime) as sdk:
                for args, code in cases:
                    payload = envelope(await sdk.call_tool("list_switch_command", args), code)
                    assert payload["audit_warning"] is False
                    expected.append((payload["operation_id"], code))
            async with httpx.AsyncClient(headers=protocol_headers(), trust_env=False, timeout=5) as client:
                for extras in ({"task": {"ttl": 1000}}, {"unknown": "TEST_UNTRUSTED"}):
                    response = await client.post(runtime.url, json={"jsonrpc": "2.0", "id": 1,
                        "method": "tools/call", "params": {"name": "list_switch_command",
                        "arguments": {"name": "Edge"}, **extras}})
                    assert response.status_code == 200
                    payload = envelope(response.json()["result"], "INVALID_ARGUMENT")
                    expected.append((payload["operation_id"], "INVALID_ARGUMENT"))
            idle(runtime, ssh_attempts)
            rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding="utf-8").splitlines()]
            operations = [row for row in rows if row.get("tool") == "list_switch_command"]
            assert [row["event"] for row in operations] == ["started", "finished"] * len(expected)
            assert [(row["operation_id"], row["error_code"]) for row in operations if row["event"] == "finished"] == expected
            assert all(row["success"] is False and row["session_ref"] is None for row in operations if row["event"] == "finished")
            assert "TEST_UNTRUSTED" not in json.dumps(rows)
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["split", "legacy"])
def test_list_switch_command_follows_inventory_template_updates(http_service, write_config, tmp_path, ssh_attempts, mode):
    async def scenario():
        config = document()
        inventory = {"groups": config.pop("groups")}
        if mode == "split":
            inventory_path = write_config(inventory, "inventory.json")
            config_path = write_config(config | {"inventory_file": "inventory.json"})
        else:
            inventory = config | inventory
            inventory_path = config_path = write_config(inventory)
        env_file = tmp_path / "test.env"
        env_file.write_text("", encoding="utf-8")
        async with http_service(config_path=config_path, env_file=env_file, environ=ENVIRONMENT, listener_port=5002) as runtime:
            async with sdk_client(runtime) as sdk:
                assert envelope(await sdk.call_tool("list_switch_command", {"name": "Edge"}))["data"] == {
                    "name": "Edge", "whitelist": IOS_RULES}
                changed = deepcopy(inventory)
                changed["groups"][0]["defaults"]["template"] = "override"
                changed["groups"][0]["nodes"][1]["template"] = "ios"
                temporary = inventory_path.with_suffix(".new")
                temporary.write_text(json.dumps(changed), encoding="utf-8")
                temporary.replace(inventory_path)
                await until(lambda: runtime.runner.registry.current.number == 2, 5)
                for name, rules in (("Edge", OVERRIDE_RULES), ("override", IOS_RULES), ("vrp", VRP_RULES)):
                    assert envelope(await sdk.call_tool("list_switch_command", {"name": name}))["data"] == {
                        "name": name, "whitelist": rules}
                changed["groups"][0]["nodes"] = changed["groups"][0]["nodes"][1:]
                temporary.write_text(json.dumps(changed), encoding="utf-8")
                temporary.replace(inventory_path)
                await until(lambda: runtime.runner.registry.current.number == 3, 5)
                envelope(await sdk.call_tool("list_switch_command", {"name": "Edge"}), "NODE_NOT_FOUND")
                assert runtime.snapshot.nodes[0].template.whitelist == tuple(IOS_RULES)
                idle(runtime, ssh_attempts)
    asyncio.run(scenario())


def test_list_switch_command_pins_generation_before_started_audit(http_service, monkeypatch, ssh_attempts):
    async def scenario():
        async with http_service(config=document(), environ=ENVIRONMENT, listener_port=5002) as runtime:
            entered, release = asyncio.Event(), asyncio.Event()
            original = runtime.sink.append

            async def paused(record):
                if getattr(record, "tool", None) == "list_switch_command" and record.event == "started":
                    entered.set()
                    await release.wait()
                await original(record)

            monkeypatch.setattr(runtime.sink, "append", paused)
            async with sdk_client(runtime) as sdk:
                pending = asyncio.create_task(sdk.call_tool("list_switch_command", {"name": "Edge"}))
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    changed = document()
                    changed["groups"][0]["defaults"]["template"] = "override"
                    bootstrap = runtime.snapshot.inventory_bootstrap
                    candidate = parse_inventory(json.dumps(changed).encode(), bootstrap.source,
                                                bootstrap.environment, bootstrap.switch_templates)
                    registry, manager = runtime.runner.registry, runtime.runner.sessions
                    assert await registry.publish(candidate, await manager.prepare_inventory(candidate))
                    assert registry.current.number == 2
                    release.set()
                    assert envelope(await pending)["data"] == {"name": "Edge", "whitelist": IOS_RULES}
                    assert envelope(await sdk.call_tool("list_switch_command", {"name": "Edge"}))["data"] == {
                        "name": "Edge", "whitelist": OVERRIDE_RULES}
                    idle(runtime, ssh_attempts)
                finally:
                    release.set()
                    await asyncio.gather(pending, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["started", "finished"])
def test_list_switch_command_uses_existing_audit_failure_gate(http_service, monkeypatch, ssh_attempts, phase):
    async def scenario():
        invoked = []
        original_list = Catalog.list_switch_command

        def observed(self, name):
            invoked.append(name)
            return original_list(self, name)

        monkeypatch.setattr(Catalog, "list_switch_command", observed)
        async with http_service(config=document(), environ=ENVIRONMENT, listener_port=5002) as runtime:
            original = runtime.sink._sanitize

            def fail(record):
                if getattr(record, "tool", None) == "list_switch_command" and record.event == phase:
                    raise OSError("TEST_PRIVATE_AUDIT_FAILURE")
                return original(record)

            monkeypatch.setattr(runtime.sink, "_sanitize", fail)
            async with sdk_client(runtime) as sdk:
                first = envelope(await sdk.call_tool("list_switch_command", {"name": "Edge"}),
                                 "AUDIT_UNAVAILABLE" if phase == "started" else None)
                if phase == "started":
                    assert invoked == [] and first["audit_warning"] is False
                else:
                    assert invoked == ["Edge"] and first["audit_warning"] is True
                    assert first["data"] == {"name": "Edge", "whitelist": IOS_RULES}
                envelope(await sdk.call_tool("list_switch_command", {"name": "Edge"}), "AUDIT_UNAVAILABLE")
                assert invoked == ([] if phase == "started" else ["Edge"])
                idle(runtime, ssh_attempts)
    asyncio.run(scenario())

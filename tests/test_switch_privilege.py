"""Task 3 fifth-tool acceptance using only fixture-owned loopback endpoints."""

import asyncio
import hashlib
import json

import pytest

from inventory_support import settle_manager
from switch_support import call, switch_sdk, switch_server

pytestmark = [pytest.mark.http_integration, pytest.mark.ssh_integration]


@pytest.mark.parametrize("direct,challenge,fragment_size", [
    (False, None, 3), (True, None, 3),
    (False, "\r\nPassword required, but none set\r\nPassword: ", 4096),
    (False, "\r\nPassword required, but none set\r\nPassword: ", 3),
    (False, "\r\nPassword required, but none set\r\nPassword: ", 1),
])
def test_HTTP_privilege_round_trip_is_per_ID_and_preserves_whitelist(
        ssh_service, http_service, capsys, direct, challenge, fragment_size):
    async def scenario():
        async with switch_server(ssh_service, enable_configured=True, enable_challenge=challenge,
                                 fragment_size=fragment_size, privilege_fault="direct" if direct else None) as sim:
            async with http_service(config=sim.document(max_connections_per_node=2),
                                    environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    tools = (await sdk.list_tools()).tools
                    assert [tool.name for tool in tools] == ["list_nodes", "connect_node", "execute_command",
                                                            "close_session", "set_switch_privilege", "list_switch_command"]
                    schema = tools[4].inputSchema
                    assert schema["required"] == ["session_id", "enabled"]
                    assert schema["additionalProperties"] is False
                    assert schema["properties"]["enabled"] == {"type": "boolean"}
                    result_schema = tools[4].outputSchema["$defs"]["SetSwitchPrivilegeData"]
                    assert set(result_schema["properties"]) == {"mode", "changed", "reason"}
                    assert result_schema["additionalProperties"] is False
                    a = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    b = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    manager = runtime.runner.sessions
                    result = await call(sdk, "set_switch_privilege", session_id=a, enabled=True)
                    if not result["ok"]:
                        assert not sim.credentials
                        pytest.fail("IOS round trip rejected; credential_writes=0", pytrace=False)
                    assert result["ok"] and result["data"] == {"mode": "privileged", "changed": True, "reason": None}
                    assert sim.credentials == ([] if direct else [sim.enable_password])
                    assert manager._sessions[a].physical.transport.switch_cli.mode == "privileged"
                    assert manager._sessions[a].physical.transport.switch_cli.prompt == "lab-edge#"
                    assert manager._sessions[b].physical.transport.switch_cli.mode == "user"
                    assert len(sim.ssh.connections) == 2 and len(sim.requests) == 2
                    before = list(sim.commands)
                    idle = manager._sessions[a].idle_since
                    same = await call(sdk, "set_switch_privilege", session_id=a, enabled=True)
                    assert same["data"] == {"mode": "privileged", "changed": False, "reason": "already_in_mode"}
                    assert sim.commands == before and manager._sessions[a].idle_since == idle
                    for command in ("enable", "disable", "configure terminal", sim.enable_password, "show running-config"):
                        denied = await call(sdk, "execute_command", session_id=a, command=command)
                        assert denied["error"]["code"] == "COMMAND_REJECTED"
                    assert sim.commands == before
                    for sid in (a, b):
                        query = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                        assert query["ok"] and query["data"]["stdout"] == "模拟版本 1\nbody > # text"
                    down = await call(sdk, "set_switch_privilege", session_id=a, enabled=False)
                    assert down["ok"] and down["data"] == {"mode": "user", "changed": True, "reason": None}
                    assert manager._sessions[a].physical.transport.switch_cli.mode == "user"
                    for sid in (a, b):
                        assert (await call(sdk, "close_session", session_id=sid))["ok"]
                    assert sim.commands == [sim.initialize, sim.initialize, "enable", sim.query, sim.query,
                                            "disable", sim.exit, sim.exit]
                    assert all(command is None for command, _, _ in sim.requests)
                    assert not manager._sessions
                rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding="utf-8").splitlines()]
                privilege = [row for row in rows if row.get("tool") == "set_switch_privilege"]
                assert [row["event"] for row in privilege] == ["started", "finished"] * 3
                assert [row["inputs"] for row in privilege] == [{"enabled": True}] * 4 + [{"enabled": False}] * 2
                assert all(row["session_ref"] == hashlib.sha256(a.encode()).hexdigest() for row in privilege)
                captured = capsys.readouterr()
                evidence = json.dumps(rows) + json.dumps(result) + json.dumps(down) + captured.out + captured.err
                assert all(private not in evidence for private in (sim.enable_password, sim.password, sim.token, a, b,
                            "Password:", "Password required, but none set", "PRIVATE_LOGIN_BANNER"))
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,privileged,enabled,reason", [
    ("ios", False, False, "already_in_mode"), ("ios", False, True, "not_configured"),
    ("ios", True, True, "already_in_mode"), ("vrp", False, True, "not_applicable"),
    ("vrp", False, False, "not_applicable"),
])
def test_HTTP_privilege_noops_send_zero_bytes(ssh_service, http_service, os_type, privileged, enabled, reason):
    async def scenario():
        async with switch_server(ssh_service, os_type, privileged=privileged) as sim:
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    idle = runtime.runner.sessions._sessions[sid].idle_since
                    result = await call(sdk, "set_switch_privilege", session_id=sid, enabled=enabled)
                    assert result["ok"] and result["data"] == {"mode": "privileged" if privileged else "user",
                                                               "changed": False, "reason": reason}
                    assert sim.commands == [sim.initialize] and not sim.credentials
                    assert runtime.runner.sessions._sessions[sid].idle_since == idle
                    assert (await call(sdk, "close_session", session_id=sid))["ok"]
    asyncio.run(scenario())


def test_HTTP_disable_requires_no_enable_credential(ssh_service, http_service):
    async def scenario():
        async with switch_server(ssh_service, privileged=True) as sim:
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    result = await call(sdk, "set_switch_privilege", session_id=sid, enabled=False)
                    assert result["ok"] and result["data"] == {"mode": "user", "changed": True, "reason": None}
                    assert sim.commands == [sim.initialize, "disable"] and not sim.credentials
                    assert (await call(sdk, "execute_command", session_id=sid, command=sim.query))["ok"]
                    assert (await call(sdk, "close_session", session_id=sid))["ok"]
    asyncio.run(scenario())


@pytest.mark.parametrize("fault,credential_count,challenge", [
    (fault, count, None) for fault, count in [
        ("repeat", 1), ("reject", 1), ("wrong_view", 1), ("wrong_name", 1), ("echo_secret", 1),
        ("unexpected_password", 0), ("bad_echo", 0), ("timeout", 0), ("disable_password", 0),
    ]
] + [(fault, 1, "\r\nPassword required, but none set\r\nPassword: ")
     for fault in ("repeat", "reject", "wrong_view", "wrong_name", "echo_secret")])
def test_HTTP_privilege_faults_discard_ID_without_retry_or_dialogue_leak(
        ssh_service, http_service, capsys, fault, credential_count, challenge):
    async def scenario():
        async with switch_server(ssh_service, enable_configured=True, privilege_fault=fault,
                                 privileged=fault == "disable_password", enable_challenge=challenge) as sim:
            async with http_service(config=sim.document(command_timeout_s=0.3), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    result = await call(sdk, "set_switch_privilege", session_id=sid, enabled=fault != "disable_password")
                    assert not result["ok"] and result["data"] is None
                    assert result["error"]["code"] in {"SWITCH_DESYNCHRONIZED", "SWITCH_PRIVILEGE_FAILED", "OPERATION_TIMEOUT"}
                    assert (result["error"]["code"] == "OPERATION_TIMEOUT") is (fault == "timeout")
                    await settle_manager(runtime.runner.sessions)
                    assert sid not in runtime.runner.sessions._sessions
                    assert not runtime.runner.sessions._pools["edge"].physicals
                    later = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                    assert later["error"]["code"] == "SESSION_UNAVAILABLE"
                    assert len(sim.credentials) == credential_count
                    assert sim.commands == [sim.initialize, "disable" if fault == "disable_password" else "enable"]
                    assert len(sim.ssh.connections) == 1
                evidence = runtime.snapshot.logging.path.read_text(encoding="utf-8") + json.dumps(result) + json.dumps(later)
                captured = capsys.readouterr()
                evidence += captured.out + captured.err
                assert all(private not in evidence for private in (sim.enable_password, sim.password, sid,
                            "Password:", "Password required, but none set", "% Access denied", "wrong-echo"))
    asyncio.run(scenario())


@pytest.mark.parametrize("direct", [False, True])
def test_HTTP_privilege_credential_cannot_reappear_in_later_query(ssh_service, http_service, direct):
    async def scenario():
        async with switch_server(ssh_service, enable_configured=True,
                                 privilege_fault="direct" if direct else None) as sim:
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    assert (await call(sdk, "set_switch_privilege", session_id=sid, enabled=True))["ok"]
                    sim.privilege_fault = "secret_query"
                    query = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                    assert query["error"]["code"] == "SWITCH_DESYNCHRONIZED"
                    assert query["data"]["stdout"] == "" and sim.enable_password not in json.dumps(query)
                    await settle_manager(runtime.runner.sessions)
                    assert sid not in runtime.runner.sessions._sessions
    asyncio.run(scenario())


@pytest.mark.parametrize("owner", ["execute_command", "set_switch_privilege"])
def test_HTTP_privilege_shares_query_mutex_and_force_close(ssh_service, http_service, owner):
    async def scenario():
        async with switch_server(ssh_service, enable_configured=True) as sim:
            gate = asyncio.Event()
            if owner == "execute_command":
                sim.query_gate, entered = gate, sim.query_entered
                arguments = {"command": sim.query}
            else:
                sim.privilege_gate, entered = gate, sim.privilege_entered
                arguments = {"enabled": True}
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    pending = asyncio.create_task(call(sdk, owner, session_id=sid, **arguments))
                    try:
                        await asyncio.wait_for(entered.wait(), 3)
                        before = list(sim.commands)
                        for tool, args in (("execute_command", {"command": sim.query}),
                                           ("set_switch_privilege", {"enabled": True}),
                                           ("close_session", {})):
                            busy = await call(sdk, tool, session_id=sid, **args)
                            assert busy["error"]["code"] == "SESSION_BUSY"
                        assert sim.commands == before and not sim.credentials
                        closed = await call(sdk, "close_session", session_id=sid, force=True)
                        assert closed["ok"]
                        result = await asyncio.wait_for(pending, 3)
                        assert result["error"]["code"] == "OPERATION_CANCELLED"
                        assert not runtime.runner.sessions._sessions
                        assert not sim.credentials and sim.commands == before
                    finally:
                        gate.set()
                        await asyncio.gather(pending, return_exceptions=True)
    asyncio.run(scenario())


def test_HTTP_privilege_strict_arguments_do_not_touch_terminal_or_audit_inputs(ssh_service, http_service):
    async def scenario():
        async with switch_server(ssh_service, enable_configured=True) as sim:
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    cases = [({}, "SESSION_ID_REQUIRED"), ({"enabled": True}, "SESSION_ID_REQUIRED"),
                             ({"session_id": 1, "enabled": True}, "INVALID_ARGUMENT"),
                             ({"session_id": "", "enabled": True}, "SESSION_UNAVAILABLE"),
                             ({"session_id": "x" * 129, "enabled": True}, "SESSION_UNAVAILABLE"),
                             ({"session_id": "missing", "enabled": True}, "SESSION_UNAVAILABLE"),
                             ({"session_id": sid}, "INVALID_ARGUMENT")]
                    cases += [({"session_id": sid, "enabled": value}, "INVALID_ARGUMENT")
                              for value in (0, 1, "true", "false", None, [], {})]
                    cases += [({"session_id": sid, "enabled": True, key: "PRIVATE_CLIENT_INPUT"}, "INVALID_ARGUMENT")
                              for key in ("password", "enable_password", "command", "name", "force")]
                    for arguments, code in cases:
                        result = await call(sdk, "set_switch_privilege", **arguments)
                        assert result["error"]["code"] == code and result["data"] is None
                        assert "PRIVATE_CLIENT_INPUT" not in json.dumps(result)
                    assert sim.commands == [sim.initialize] and not sim.credentials
                    assert (await call(sdk, "close_session", session_id=sid))["ok"]
                rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding="utf-8").splitlines()]
                privilege = [r for r in rows if r.get("tool") == "set_switch_privilege"]
                assert privilege and all(r["inputs"] in ({}, {"enabled": True}) for r in privilege)
                assert "PRIVATE_CLIENT_INPUT" not in json.dumps(rows)
    asyncio.run(scenario())


def test_HTTP_server_privilege_fails_without_exec_and_keeps_server_response(ssh_service, http_service):
    async def scenario():
        seen = []
        async def process(proc):
            seen.append(proc.command)
            await proc.stdin.read()
            proc.stdout.write("server-output")
            proc.exit(0)
        async with ssh_service(process_factory=process) as ssh:
            from conftest import FAKE_PASSWORD
            document = {"groups": [{"name": "lab", "nodes": [{"name": "server", "host": "127.0.0.1",
                        "port": ssh.port, "username": "TEST_USER", "password": {"value": FAKE_PASSWORD}}]}]}
            async with http_service(config=document, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    connected = await call(sdk, "connect_node", name="server")
                    assert set(connected["data"]) == {"session_id", "name", "idle_timeout_s"}
                    sid = connected["data"]["session_id"]
                    for enabled in (True, False):
                        result = await call(sdk, "set_switch_privilege", session_id=sid, enabled=enabled)
                        assert result["error"]["code"] == "SWITCH_UNSUPPORTED" and result["data"] is None
                    assert seen == []
                    query = await call(sdk, "execute_command", session_id=sid, command="read")
                    assert query["ok"] and query["data"]["stdout"] == "server-output" and query["data"]["exit_code"] == 0
                    assert (await call(sdk, "close_session", session_id=sid))["ok"]
                    assert seen == ["read"] and len(ssh.connections) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("fragment_size", [4096, 3, 1])
@pytest.mark.parametrize("challenge", [
    "Warning: enable password needed\r\nPassword:",
    "\r\nPassword required, but none set!\r\nPassword:",
    "\r\nPassword required, but none set\r\nPassword required, but none set\r\nPassword:",
    "\r\nPassword required, but none set\r\nextra\r\nPassword:",
    "\r\nPassword required, but none set\r\n\r\nPassword:",
    "\r\n\x1b[32mPassword required, but none set\x1b[0m\r\nPassword:",
    "\r\nPassword required, but none set\x00\r\nPassword:",
    "\r\nPassword required, but none set\r\nPassword:\r\nPassword:",
    "\r\nPassword required, but none set\r\n% Access denied\r\nPassword:",
    "\r\nPassword required, but none set\r\nlab-edge#",
    "\r\nPassword required, but none set\r\n--More--",
    "\r\nPassword required, but none set\r\nProceed [confirm]",
    "\r\nPassword required, but none set\r\n",
])
def test_HTTP_privilege_visible_body_never_submits_or_leaks(
        ssh_service, http_service, capsys, fragment_size, challenge):
    async def scenario():
        async with switch_server(ssh_service, enable_configured=True, enable_challenge=challenge,
                                 fragment_size=fragment_size) as sim:
            async with http_service(config=sim.document(command_timeout_s=0.3), environ=sim.environment,
                                    listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    result = await call(sdk, "set_switch_privilege", session_id=sid, enabled=True)
                    assert not result["ok"] and result["data"] is None
                    assert result["error"]["code"] in {
                        "SWITCH_PRIVILEGE_FAILED", "SWITCH_DESYNCHRONIZED", "OPERATION_TIMEOUT"}
                    await settle_manager(runtime.runner.sessions)
                    assert sid not in runtime.runner.sessions._sessions
                    assert not runtime.runner.sessions._pools["edge"].physicals
                    later = await call(sdk, "set_switch_privilege", session_id=sid, enabled=True)
                    assert later["error"]["code"] == "SESSION_UNAVAILABLE"
                    assert sim.commands == [sim.initialize, "enable"] and not sim.credentials
                    assert len(sim.ssh.connections) == 1
                evidence = runtime.snapshot.logging.path.read_text(encoding="utf-8")
                captured = capsys.readouterr()
                evidence += json.dumps(result) + json.dumps(later) + captured.out + captured.err
                assert all(private not in evidence for private in (
                    sim.enable_password, sim.password, sim.token, sid, "Password:",
                    "Password required, but none set", "Warning: enable password needed", "PRIVATE_LOGIN_BANNER"))
    asyncio.run(scenario())

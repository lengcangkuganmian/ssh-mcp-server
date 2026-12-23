"""Real AsyncSSH and official HTTP MCP read-only switch acceptance."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
import json
import time

import asyncssh
import pytest

from inventory_support import connect_session, settle_manager
from switch_support import COMWARE_PAGING_SUCCESS, SwitchSimulator, call, switch_sdk, switch_server
from ssh_mcp_server.known_hosts import Endpoint, canonical_public_key
from ssh_mcp_server.models import InventoryCandidate, SwitchTemplate
from ssh_mcp_server.errors import OperationError
from test_ssh_integration import context, manager_for

pytestmark = [pytest.mark.http_integration, pytest.mark.ssh_integration]


def restricted_server_options(kex, cipher, *, rsa_only=False):
    options = dict(host_key=asyncssh.generate_private_key("ssh-rsa"),
                   kex_algs=[kex], encryption_algs=[cipher], mac_algs=["hmac-sha1"])
    if rsa_only:
        options["host_key_algorithms"] = (b"ssh-rsa",)
    return options


def assert_negotiated(sim, connection, cipher):
    for peer in (connection, sim.ssh.connections[0]):
        for direction in ("send", "recv"):
            assert peer.get_extra_info(direction + "_cipher") == cipher
            assert peer.get_extra_info(direction + "_mac") == "hmac-sha1"


@pytest.mark.parametrize("os_type,privileged", [("ios", False), ("ios", True), ("vrp", False)])
def test_official_HTTP_5002_switch_readonly_round_trip(ssh_service, http_service, os_type, privileged):
    async def scenario():
        async with switch_server(ssh_service, os_type, privileged=privileged) as sim:
            document = sim.document(max_connections_per_node=2, max_sessions_per_connection=10)
            document["groups"][0]["nodes"][0]["host_key_sha256"] = sim.ssh.host_key.get_fingerprint('sha256')
            async with http_service(config=document, environ=sim.environment, listener_port=5002) as runtime:
                assert runtime.url == "http://127.0.0.1:5002/mcp"
                async with switch_sdk(runtime) as sdk:
                    tools = (await sdk.list_tools()).tools
                    assert [tool.name for tool in tools] == [
                        "list_nodes", "connect_node", "execute_command", "close_session", "set_switch_privilege", "list_switch_command"]
                    assert tools[2].inputSchema["required"] == ["session_id", "command"]
                    found = await call(sdk, "list_nodes")
                    assert found["ok"] and found["data"]["nodes"][0]["os_type"] == os_type
                    connected = await call(sdk, "connect_node", name="edge")
                    assert connected["ok"], connected
                    data = connected["data"]
                    assert data["mode"] == ("privileged" if privileged else "user")
                    assert data["query_mode"] == "whitelist"
                    sid = data["session_id"]
                    manager = runtime.runner.sessions
                    for count in (1, 2):
                        result = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                        assert result["ok"], result
                        assert result["data"]["stdout"] == f"模拟版本 {count}\nbody > # text"
                        assert result["data"]["stderr"] == "" and result["data"]["exit_code"] is None
                    idle = manager._sessions[sid].idle_since
                    before = list(sim.commands)
                    for command in ("configure terminal", sim.query + "; secret-input", "show running-config"):
                        rejected = await call(sdk, "execute_command", session_id=sid, command=command)
                        assert rejected["error"]["code"] == "COMMAND_REJECTED"
                    assert sim.commands == before
                    assert manager._sessions[sid].idle_since == idle
                    other = await call(sdk, "connect_node", name="edge")
                    other_id = other["data"]["session_id"]
                    assert manager._sessions[sid].physical is not manager._sessions[other_id].physical
                    assert len(sim.ssh.connections) == 2
                    capacity = await call(sdk, "connect_node", name="edge")
                    assert capacity["error"]["code"] == "NODE_CAPACITY_EXCEEDED"
                    for current in (sid, other_id):
                        assert (await call(sdk, "close_session", session_id=current))["ok"]
                    assert sim.commands == [sim.initialize, sim.query, sim.query, sim.initialize, sim.exit, sim.exit]
                    assert all(command is None and term == "vt100" and size[:2] == (120, 40)
                               for command, term, size in sim.requests)
                    assert not manager._sessions
                records = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(
                    encoding="utf-8").splitlines()]
                execute = [r for r in records if r.get("tool") == "execute_command"]
                assert execute and all("command" not in r["inputs"] for r in execute)
                serialized = json.dumps(records)
                for private in (sim.password, sim.token, sid, "PRIVATE_LOGIN_BANNER", "secret-input"):
                    assert private not in serialized
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,cli_profile,profile,kex,cipher", [
    pytest.param("ios", "ios", "legacy-cbc", "diffie-hellman-group14-sha1", "aes256-cbc", id="IOS-C1"),
    pytest.param("ios", "ios", "legacy-cbc", "diffie-hellman-group14-sha1", "aes256-cbc", id="IOS-C2"),
    pytest.param("vrp", "comware", "legacy-cbc", "diffie-hellman-group14-sha1", "aes128-cbc", id="H3C-C1"),
    pytest.param("ios", "ios", "legacy-kex", "diffie-hellman-group1-sha1", "aes256-cbc", id="IOS-K1"),
])
def test_legacy_restricted_sample_HTTP_round_trip(ssh_service, http_service, os_type, cli_profile, profile, kex, cipher):
    async def scenario():
        # A completed handshake with the sole offered KEX proves it was used.
        # K1 restricts this temporary keypair's advertisement, not the client.
        options = restricted_server_options(kex, cipher, rsa_only=profile == "legacy-kex")
        async with switch_server(ssh_service, os_type, cli_profile=cli_profile,
                                 server_options=options) as sim:
            document = sim.document()
            document["groups"][0]["nodes"][0].update(
                ssh_profile=profile, host_key_sha256=sim.ssh.host_key.get_fingerprint("sha256"))
            async with http_service(config=document, environ=sim.environment, listener_port=5002) as runtime:
                assert runtime.url == "http://127.0.0.1:5002/mcp"
                async with switch_sdk(runtime) as sdk:
                    found = await call(sdk, "list_nodes")
                    assert found["ok"] and [(node["name"], node["os_type"]) for node in found["data"]["nodes"]] == [("edge", os_type)]
                    connected = await call(sdk, "connect_node", name="edge")
                    assert connected["ok"], connected
                    assert connected["data"]["mode"] == "user"
                    assert connected["data"]["query_mode"] == "whitelist"
                    sid = connected["data"]["session_id"]
                    manager = runtime.runner.sessions
                    connection = manager._sessions[sid].physical.transport.connection
                    assert len(sim.ssh.connections) == 1 and sim.ssh.methods == ["password"]
                    assert_negotiated(sim, connection, cipher)
                    if profile == "legacy-kex":
                        assert sim.ssh.connections[0].get_server_host_key().sig_algorithm == b"ssh-rsa"
                    for count in (1, 2):
                        result = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                        assert result["ok"], result
                        assert result["data"]["stdout"] == f"模拟版本 {count}\nbody > # text"
                        assert result["data"]["stderr"] == "" and result["data"]["exit_code"] is None
                        assert not result["data"]["output_limited"] and not result["data"]["timed_out"]
                    endpoint = Endpoint.from_node(runtime.snapshot.nodes[0])
                    assert manager.factory.store.pin_for(endpoint).public_key == canonical_public_key(sim.ssh.host_key)
                    assert (await call(sdk, "close_session", session_id=sid))["ok"]
                    await settle_manager(manager)
                    async with asyncio.timeout(3):
                        await sim.ssh.connections[0].wait_closed()
                    assert connection.is_closed() and sim.ssh.connections[0].is_closed()
                    assert sim.exited.is_set()
                    assert not manager._sessions and not manager._pools["edge"].physicals
                    assert len(sim.ssh.connections) == 1
                    assert sim.commands == [sim.initialize, sim.query, sim.query, sim.exit]
                    assert sim.initialize == ("terminal length 0" if os_type == "ios" else "screen-length disable")
                    assert sim.requests == [(None, "vt100", (120, 40, 0, 0))]
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,cli_profile,profile", [
    (os_type, cli_profile, profile)
    for os_type, cli_profile in (("ios", "ios"), ("vrp", "vrp"), ("vrp", "comware"))
    for profile in (("standard", "legacy-ctr", "legacy-cbc", "legacy-kex")
                    if os_type == "ios" else ("standard", "legacy-ctr", "legacy-cbc"))
])
def test_switch_first_use_restart_and_key_change_without_fingerprint(
    ssh_service, load, monkeypatch, capsys, os_type, cli_profile, profile,
):
    async def scenario():
        def server_options():
            return (restricted_server_options(
                "diffie-hellman-group1-sha1" if profile == "legacy-kex" else "diffie-hellman-group14-sha1",
                "aes256-cbc" if profile == "legacy-kex" else "aes128-cbc",
                rsa_only=profile == "legacy-kex") if profile in {"legacy-cbc", "legacy-kex"} else {})

        async with switch_server(ssh_service, os_type, cli_profile=cli_profile,
                                 server_options=server_options()) as sim:
            document = sim.document()
            document["groups"][0]["nodes"][0]["ssh_profile"] = profile
            snapshot = load(document, env=sim.environment)
            assert snapshot.nodes[0].host_key_sha256 is None
            endpoint = Endpoint.from_node(snapshot.nodes[0])
            public_key = canonical_public_key(sim.ssh.host_key)
            bad = replace(snapshot, nodes=(replace(snapshot.nodes[0], password="TEST_ONLY_BAD_PASSWORD"),))
            async with manager_for(bad) as (manager, store):
                with pytest.raises(OperationError, match="SSH_AUTH_FAILED"):
                    await connect_session(manager, "edge", context("edge"))
                assert store.pin_for(endpoint) is None and not store.path.exists()
                assert not manager._sessions and not sim.requests and not sim.commands
            assert sim.ssh.methods == ["password"]

            async with manager_for(snapshot) as (manager, store):
                ctx = context("edge")
                await connect_session(manager, "edge", ctx)
                assert store.pin_for(endpoint).public_key == public_key
                previous = store.path.read_bytes()
                await ctx.cleanup.aclose()

            # Reload persisted trust in a fresh store and physical connection.
            async with manager_for(snapshot) as (manager, store):
                assert store.pin_for(endpoint).public_key == public_key
                ctx = context("edge")
                session = await connect_session(manager, "edge", ctx)
                assert await session.physical.transport.switch_cli.query(sim.query) == ("模拟版本 1\nbody > # text", False)
                assert store.path.read_bytes() == previous
                await ctx.cleanup.aclose()
            assert sim.ssh.methods == ["password"] * 3 and len(sim.ssh.connections) == 3
            assert sim.commands == [sim.initialize, sim.exit, sim.initialize, sim.query, sim.exit]

            # Keep the configured endpoint and route only to another fixture-owned server.
            async with switch_server(ssh_service, os_type, cli_profile=cli_profile,
                                     server_options=server_options()) as changed:
                assert canonical_public_key(changed.ssh.host_key) != public_key
                original_connect = asyncssh.connect

                async def routed(host, port, **kwargs):
                    assert (host, port) == (endpoint.host, endpoint.port)
                    return await original_connect(host, changed.ssh.port, **kwargs)

                with monkeypatch.context() as patch:
                    patch.setattr(asyncssh, "connect", routed)
                    async with manager_for(snapshot) as (manager, store):
                        with pytest.raises(OperationError, match="HOST_KEY_CHANGED"):
                            await connect_session(manager, "edge", context("edge"))
                        assert store.pin_for(endpoint).public_key == public_key
                        assert store.path.read_bytes() == previous
                        assert not manager._sessions
                assert len(changed.ssh.connections) == 1
                assert not changed.ssh.methods and not changed.ssh.users
                assert not changed.requests and not changed.commands
            assert snapshot.state.known_hosts.read_bytes() == previous

    asyncio.run(scenario())
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("source", ["fingerprint", "known_hosts"])
@pytest.mark.parametrize("profile", ["standard", "legacy-ctr", "legacy-cbc", "legacy-kex"])
def test_switch_trust_conflicts_precede_password_and_preserve_pins(ssh_service, http_service, source, profile):
    async def scenario():
        options = (restricted_server_options(
            "diffie-hellman-group1-sha1" if profile == "legacy-kex" else "diffie-hellman-group14-sha1",
            "aes256-cbc" if profile == "legacy-kex" else "aes128-cbc",
            rsa_only=profile == "legacy-kex") if profile in {"legacy-cbc", "legacy-kex"} else {})
        async with switch_server(ssh_service, server_options=options) as sim:
            document = sim.document()
            document["groups"][0]["nodes"][0]["ssh_profile"] = profile
            other = asyncssh.generate_private_key("ssh-ed25519")
            document["groups"][0]["nodes"][0]["host_key_sha256"] = (
                other if source == "fingerprint" else sim.ssh.host_key).get_fingerprint('sha256')
            async with http_service(config=document, environ=sim.environment, listener_port=5002) as runtime:
                store = runtime.runner.sessions.factory.store
                if source == "known_hosts":
                    endpoint = Endpoint.from_node(runtime.snapshot.nodes[0])
                    async with store.endpoint_lock(endpoint):
                        await store.commit(endpoint, canonical_public_key(other), deadline=time.monotonic() + 3)
                previous = store.path.read_bytes() if store.path.exists() else None
                async with switch_sdk(runtime) as sdk:
                    result = await call(sdk, "connect_node", name="edge")
                    assert result["error"]["code"] == "HOST_KEY_CHANGED" and result["data"] is None
                assert sim.ssh.methods == [] and sim.ssh.users == []
                assert sim.commands == [] and sim.requests == []
                assert not runtime.runner.sessions._sessions
                assert (store.path.read_bytes() if store.path.exists() else None) == previous
                assert len(sim.ssh.connections) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,cli_profile", [("ios", "ios"), ("vrp", "vrp"), ("vrp", "comware")])
def test_switch_initialization_error_has_no_ID_or_retry(ssh_service, http_service, os_type, cli_profile):
    async def scenario():
        async with switch_server(ssh_service, os_type, cli_profile=cli_profile, init_error=True) as sim:
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    result = await call(sdk, "connect_node", name="edge")
                    assert result["error"]["code"] == "SWITCH_INIT_FAILED" and result["data"] is None
                    await settle_manager(runtime.runner.sessions)
                    assert not runtime.runner.sessions._sessions
                    assert not runtime.runner.sessions._pools["edge"].physicals
                    assert sim.commands == [sim.initialize]
                    assert len(sim.ssh.connections) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("cli_profile", ["vrp", "comware"])
def test_incompatible_switch_profile_never_connects_or_execs(ssh_service, http_service, cli_profile):
    async def scenario():
        async with switch_server(ssh_service, "vrp", cli_profile=cli_profile) as sim:
            document = sim.document()
            document["groups"][0]["nodes"][0].update(
                ssh_profile="legacy-kex", host_key_sha256=sim.ssh.host_key.get_fingerprint('sha256'))
            async with http_service(config=document, environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    result = await call(sdk, "connect_node", name="edge")
                    assert result["error"]["code"] == "SSH_PROFILE_INCOMPATIBLE" and result["data"] is None
                    assert not runtime.runner.sessions._pools
                    assert not sim.ssh.connections and not sim.commands and not sim.requests
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["connect_node", "execute_command", "set_switch_privilege", "close_session"])
def test_switch_started_audit_failure_has_zero_remote_actions(ssh_service, http_service, monkeypatch, capsys, phase):
    async def scenario():
        async with switch_server(ssh_service, enable_configured=True) as sim:
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = None
                    if phase != "connect_node":
                        sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                        idle = runtime.runner.sessions._sessions[sid].idle_since
                    before = list(sim.commands)
                    append = runtime.sink.append
                    async def fail_started(record):
                        if record.event == "started" and record.tool == phase:
                            raise RuntimeError("PRIVATE_AUDIT_DIAGNOSTIC " + sim.password + " " + sim.enable_password)
                        await append(record)
                    with monkeypatch.context() as patch:
                        patch.setattr(runtime.sink, "append", fail_started)
                        arguments = {"name": "edge"} if sid is None else {"session_id": sid, "command": sim.query}
                        if phase == "set_switch_privilege":
                            arguments = {"session_id": sid, "enabled": True}
                        if phase == "close_session":
                            arguments = {"session_id": sid}
                        result = await call(sdk, phase, **arguments)
                    assert result["error"]["code"] == "AUDIT_UNAVAILABLE"
                    assert sim.commands == before
                    if sid is None:
                        assert not sim.ssh.connections
                        await settle_manager(runtime.runner.sessions)
                        assert not runtime.runner.sessions._pools["edge"].physicals
                    else:
                        session = runtime.runner.sessions._sessions[sid]
                        assert session.idle_since == idle and session.state == "IDLE"
                        assert (await call(sdk, "close_session", session_id=sid))["ok"]
                evidence = json.dumps(result) + runtime.snapshot.logging.path.read_text(encoding="utf-8")
                captured = capsys.readouterr()
                evidence += captured.out + captured.err
                for private in ("PRIVATE_AUDIT_DIAGNOSTIC", sim.password, sim.enable_password, sim.token):
                    assert private not in evidence
                if sid is not None:
                    assert sid not in evidence
    asyncio.run(scenario())


def test_switch_unexpected_password_discards_ID_without_reply_or_retry(ssh_service, http_service):
    async def scenario():
        async with switch_server(ssh_service, query_fault="password") as sim:
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    result = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                    assert result["error"]["code"] == "SWITCH_DESYNCHRONIZED"
                    assert result["data"]["stdout"] == "" and result["data"]["exit_code"] is None
                    await settle_manager(runtime.runner.sessions)
                    assert sid not in runtime.runner.sessions._sessions
                    assert not runtime.runner.sessions._pools["edge"].physicals
                    unavailable = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                    assert unavailable["error"]["code"] == "SESSION_UNAVAILABLE"
                    assert sim.commands == [sim.initialize, sim.query]
                    assert len(sim.ssh.connections) == 1
    asyncio.run(scenario())


def test_switch_synchronized_device_error_keeps_ID_and_global_filter_still_applies(ssh_service, http_service):
    async def scenario():
        async with switch_server(ssh_service, query_fault="device_error") as sim:
            document = sim.document()
            document["switch_templates"]["basic"]["whitelist"].append("show clock")
            document["filter"] = {"blacklist": ["clock"]}
            async with http_service(config=document, environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    error = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                    assert error["error"]["code"] == "SWITCH_DEVICE_ERROR"
                    assert error["data"]["stdout"] == "% Invalid input detected"
                    assert error["data"]["exit_code"] is None
                    before = list(sim.commands)
                    denied = await call(sdk, "execute_command", session_id=sid, command="show clock")
                    assert denied["error"]["code"] == "COMMAND_REJECTED" and sim.commands == before
                    sim.query_fault = None
                    assert (await call(sdk, "execute_command", session_id=sid, command=sim.query))["ok"]
                    assert (await call(sdk, "close_session", session_id=sid))["ok"]
    asyncio.run(scenario())


def test_unclassified_execute_input_is_not_audited(http_service):
    async def scenario():
        async with http_service(config={"groups": []}, listener_port=5002) as runtime:
            async with switch_sdk(runtime) as sdk:
                result = await call(sdk, "execute_command", session_id="missing", command="PRIVATE_UNKNOWN_INPUT")
                assert result["error"]["code"] == "SESSION_UNAVAILABLE"
            text = runtime.snapshot.logging.path.read_text(encoding="utf-8")
            assert "PRIVATE_UNKNOWN_INPUT" not in text
    asyncio.run(scenario())


def test_switch_initialization_precedes_ID_and_same_ID_is_busy(ssh_service, http_service):
    async def scenario():
        async with switch_server(ssh_service) as sim:
            sim.init_gate = asyncio.Event()
            sim.query_gate = asyncio.Event()
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    connecting = asyncio.create_task(call(sdk, "connect_node", name="edge"))
                    try:
                        async with asyncio.timeout(3):
                            while sim.initialize not in sim.commands:
                                await asyncio.sleep(0)
                        manager = runtime.runner.sessions
                        assert not connecting.done() and not manager._sessions
                        assert manager._pools["edge"].physicals[0].state == "CONNECTING"
                        sim.init_gate.set()
                        sid = (await connecting)["data"]["session_id"]
                        query = asyncio.create_task(call(sdk, "execute_command", session_id=sid, command=sim.query))
                        try:
                            await asyncio.wait_for(sim.query_entered.wait(), 3)
                            busy = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                            assert busy["error"]["code"] == "SESSION_BUSY"
                            assert sim.commands == [sim.initialize, sim.query]
                            sim.query_gate.set()
                            assert (await query)["ok"]
                        finally:
                            sim.query_gate.set()
                            await asyncio.gather(query, return_exceptions=True)
                        assert (await call(sdk, "close_session", session_id=sid))["ok"]
                    finally:
                        sim.init_gate.set()
                        await asyncio.gather(connecting, return_exceptions=True)
    asyncio.run(scenario())


def test_group_vrp_defaults_cover_native_yunshan_and_comware(ssh_service, http_service):
    async def scenario():
        simulators = [SwitchSimulator("vrp", version="VRP Software"),
                      SwitchSimulator("vrp", version="Huawei YunShan OS"),
                      SwitchSimulator("vrp", cli_profile="comware", version="Comware Software")]
        remaining = iter(simulators)

        async def process(proc):
            await next(remaining).process(proc)

        async with ssh_service(process_factory=process, password=simulators[0].password,
                               encoding=None, line_editor=False) as ssh:
            simulators[0].ssh = ssh
            document = simulators[0].document()
            document["switch_templates"]["h3c-basic"] = {
                "os_type": "vrp", "cli_profile": "comware", "whitelist": ["display version"]}
            document["groups"][0]["nodes"] = [
                {"name": "native"}, {"name": "yunshan"}, {"name": "h3c", "template": "h3c-basic"}]
            async with http_service(config=document, environ=simulators[0].environment, listener_port=5002) as runtime:
                assert [node.os_type for node in runtime.snapshot.nodes] == ["vrp"] * 3
                assert [node.template.cli_profile for node in runtime.snapshot.nodes] == ["vrp", "vrp", "comware"]
                async with switch_sdk(runtime) as sdk:
                    for name, sim in zip(("native", "yunshan", "h3c"), simulators):
                        connected = await call(sdk, "connect_node", name=name)
                        assert connected["ok"], connected
                        sid = connected["data"]["session_id"]
                        for count in (1, 2):
                            result = await call(sdk, "execute_command", session_id=sid, command="display version")
                            assert result["ok"] and result["data"]["stdout"] == f"{sim.version} {count}\nbody > # text"
                        assert (await call(sdk, "close_session", session_id=sid))["ok"]
                        assert sim.commands == [sim.initialize, "display version", "display version", "quit"]
                        assert sim.exited.is_set()
                    assert not runtime.runner.sessions._sessions
    asyncio.run(scenario())


@pytest.mark.parametrize("device_profile,template_profile", [("comware", "vrp"), ("vrp", "comware")])
def test_wrong_vrp_template_does_not_guess_or_retry(ssh_service, http_service, device_profile, template_profile):
    async def scenario():
        async with switch_server(ssh_service, "vrp", cli_profile=device_profile) as sim:
            document = sim.document()
            document["switch_templates"]["basic"]["cli_profile"] = template_profile
            async with http_service(config=document, environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    result = await call(sdk, "connect_node", name="edge")
                    assert result["error"]["code"] == "SWITCH_INIT_FAILED" and result["data"] is None
                    await settle_manager(runtime.runner.sessions)
                    assert not runtime.runner.sessions._sessions
                    assert not runtime.runner.sessions._pools["edge"].physicals
                    assert sim.commands == ["screen-length disable" if template_profile == "comware"
                                            else "screen-length 0 temporary"]
                    assert len(sim.ssh.connections) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("body", [COMWARE_PAGING_SUCCESS + "\n% Invalid input detected",
                                 "Error: rejected\n" + COMWARE_PAGING_SUCCESS,
                                 COMWARE_PAGING_SUCCESS[:-1],
                                 COMWARE_PAGING_SUCCESS + " extra"])
def test_comware_initialization_does_not_swallow_mixed_or_approximate_errors(ssh_service, http_service, body):
    async def scenario():
        async with switch_server(ssh_service, "vrp", cli_profile="comware", init_body=body) as sim:
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    result = await call(sdk, "connect_node", name="edge")
                    assert result["error"]["code"] == "SWITCH_INIT_FAILED" and result["data"] is None
                    await settle_manager(runtime.runner.sessions)
                    assert not runtime.runner.sessions._sessions
                    assert sim.commands == ["screen-length disable"] and len(sim.ssh.connections) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("cli_profile", ["vrp", "comware"])
def test_paging_success_text_is_still_a_query_error(ssh_service, http_service, cli_profile):
    async def scenario():
        async with switch_server(ssh_service, "vrp", cli_profile=cli_profile, query_fault="paging_success") as sim:
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    result = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                    assert result["error"]["code"] == "SWITCH_DEVICE_ERROR"
                    assert result["data"]["stdout"] == COMWARE_PAGING_SUCCESS
                    assert (await call(sdk, "close_session", session_id=sid))["ok"]
                    assert sim.commands == [sim.initialize, sim.query, sim.exit]
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["template", "cli_profile"])
def test_real_switch_session_template_change_retires_old_ID(ssh_service, http_service, change):
    async def scenario():
        async with switch_server(ssh_service, "vrp") as sim:
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = (await call(sdk, "connect_node", name="edge"))["data"]["session_id"]
                    node = runtime.snapshot.nodes[0]
                    template = SwitchTemplate("h3c" if change == "template" else node.template.name,
                                              "vrp", "comware", ("display version",))
                    candidate = InventoryCandidate((replace(node, template=template),), (), ())
                    manager = runtime.runner.sessions
                    assert await runtime.runner.registry.publish(candidate, await manager.prepare_inventory(candidate))
                    before = list(sim.commands)
                    result = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                    assert result["error"]["code"] == "SESSION_UNAVAILABLE"
                    await settle_manager(manager)
                    assert sid not in manager._sessions
                    assert sim.query not in sim.commands[len(before):]
                    sim.initialize, sim.cli_profile = "screen-length disable", "comware"
                    sim.init_body = COMWARE_PAGING_SUCCESS
                    connected = await call(sdk, "connect_node", name="edge")
                    assert connected["ok"], connected
                    new_sid = connected["data"]["session_id"]
                    assert new_sid != sid
                    assert (await call(sdk, "execute_command", session_id=new_sid, command=sim.query))["ok"]
                    assert (await call(sdk, "close_session", session_id=new_sid))["ok"]
                    assert sim.commands == ["screen-length 0 temporary", "quit", "screen-length disable", sim.query, "quit"]
    asyncio.run(scenario())


@pytest.mark.parametrize("profile,kex,cipher", [
    ("standard", "diffie-hellman-group14-sha1", "aes256-cbc"),
    ("legacy-ctr", "diffie-hellman-group14-sha1", "aes128-cbc"),
    ("legacy-cbc", "diffie-hellman-group14-sha1", "aes128-ctr"),
    ("legacy-cbc", "diffie-hellman-group1-sha1", "aes256-cbc"),
    ("legacy-kex", "diffie-hellman-group14-sha1", "aes256-cbc"),
    ("legacy-kex", "diffie-hellman-group1-sha1", "aes128-cbc"),
])
def test_real_switch_wrong_profile_has_no_password_ID_or_retry(ssh_service, http_service, profile, kex, cipher):
    async def scenario():
        options = restricted_server_options(kex, cipher, rsa_only=profile == "legacy-kex")
        async with switch_server(ssh_service, server_options=options) as sim:
            document = sim.document()
            document["groups"][0]["nodes"][0].update(
                ssh_profile=profile, host_key_sha256=sim.ssh.host_key.get_fingerprint("sha256"))
            async with http_service(config=document, environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    result = await call(sdk, "connect_node", name="edge")
                    assert result["error"]["code"] == "SSH_PROFILE_INCOMPATIBLE" and result["data"] is None
                    manager = runtime.runner.sessions
                    await settle_manager(manager)
                    assert not manager._sessions and not manager._pools["edge"].physicals
                    assert not sim.commands and not sim.requests and not sim.ssh.methods and not sim.ssh.users
                    assert len(sim.ssh.connections) == 1
                    async with asyncio.timeout(3):
                        await sim.ssh.connections[0].wait_closed()
                    assert sim.ssh.connections[0].get_extra_info("send_cipher") is None
                    assert manager.factory.store.pin_for(Endpoint.from_node(runtime.snapshot.nodes[0])) is None
    asyncio.run(scenario())


@pytest.mark.parametrize("source_profile", ["legacy-cbc", "legacy-kex"])
@pytest.mark.parametrize("target_profile", ["standard", "legacy-ctr"])
def test_real_legacy_profile_hot_update_retires_ID_and_renegotiates(ssh_service, http_service, source_profile, target_profile):
    async def scenario():
        options = dict(host_key=asyncssh.generate_private_key("ssh-rsa"),
                       kex_algs=["diffie-hellman-group14-sha1", "diffie-hellman-group1-sha1"],
                       encryption_algs=["aes128-ctr", "aes128-cbc", "aes256-cbc"],
                       mac_algs=["hmac-sha1"])
        async with switch_server(ssh_service, server_options=options) as sim:
            document = sim.document()
            document["groups"][0]["nodes"][0].update(
                ssh_profile=source_profile, host_key_sha256=sim.ssh.host_key.get_fingerprint("sha256"))
            async with http_service(config=document, environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    connected = await call(sdk, "connect_node", name="edge")
                    assert connected["ok"], connected
                    sid = connected["data"]["session_id"]
                    manager = runtime.runner.sessions
                    old_connection = manager._sessions[sid].physical.transport.connection
                    # The client prefers AES-256 even when the server lists AES-128 first.
                    assert old_connection.get_extra_info("send_cipher") == "aes256-cbc"
                    store = manager.factory.store
                    previous = store.path.read_bytes()
                    node = runtime.snapshot.nodes[0]
                    candidate = InventoryCandidate((replace(node, ssh_profile=target_profile),), (), ())
                    assert await runtime.runner.registry.publish(candidate, await manager.prepare_inventory(candidate))
                    result = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                    assert result["error"]["code"] == "SESSION_UNAVAILABLE"
                    await settle_manager(manager)
                    assert sid not in manager._sessions and old_connection.is_closed()
                    assert sim.commands == [sim.initialize, sim.exit]
                    connected = await call(sdk, "connect_node", name="edge")
                    assert connected["ok"], connected
                    new_sid = connected["data"]["session_id"]
                    assert new_sid != sid
                    connection = manager._sessions[new_sid].physical.transport.connection
                    for direction in ("send", "recv"):
                        assert connection.get_extra_info(direction + "_cipher") == "aes128-ctr"
                        assert connection.get_extra_info(direction + "_mac") == "hmac-sha1"
                    assert (await call(sdk, "execute_command", session_id=new_sid, command=sim.query))["ok"]
                    assert (await call(sdk, "close_session", session_id=new_sid))["ok"]
                    await settle_manager(manager)
                    assert not manager._sessions and not manager._pools["edge"].physicals
                    assert len(sim.ssh.connections) == 2 and sim.ssh.methods == ["password", "password"]
                    assert sim.commands == [sim.initialize, sim.exit, sim.initialize, sim.query, sim.exit]
                    assert store.path.read_bytes() == previous
    asyncio.run(scenario())


def test_mixed_node_profiles_keep_negotiation_and_rejection_isolated(ssh_service, http_service):
    async def scenario():
        def defaults():
            options = asyncssh.SSHClientConnectionOptions(config=None)
            return tuple(tuple(getattr(options, field)) for field in (
                "kex_algs", "encryption_algs", "mac_algs", "signature_algs"))

        original_defaults = defaults()
        samples = [
            ("k1", "legacy-kex", "diffie-hellman-group1-sha1", "aes256-cbc"),
            ("cbc", "legacy-cbc", "diffie-hellman-group14-sha1", "aes256-cbc"),
            ("standard", "standard", "diffie-hellman-group14-sha1", "aes128-ctr"),
            ("ctr", "legacy-ctr", "diffie-hellman-group14-sha1", "aes256-ctr"),
        ]
        async with AsyncExitStack() as stack:
            simulators, nodes, environment = {}, [], {}
            for name, profile, kex, cipher in samples:
                sim = await stack.enter_async_context(switch_server(
                    ssh_service, version=name, server_options=restricted_server_options(
                        kex, cipher, rsa_only=profile == "legacy-kex")))
                simulators[name] = sim
                password_env = "TEST_PASSWORD_" + name.upper()
                environment[password_env] = sim.password
                nodes.append(dict(name=name, host="127.0.0.1", port=sim.ssh.port,
                                  ssh_profile=profile, password={"env": password_env},
                                  host_key_sha256=sim.ssh.host_key.get_fingerprint("sha256")))
            document = simulators["k1"].document()
            document["groups"][0]["defaults"].pop("password")
            document["groups"][0]["nodes"] = nodes + [
                dict(nodes[0], name="cbc-to-k1", ssh_profile="legacy-cbc"),
                dict(nodes[1], name="k1-to-group14", ssh_profile="legacy-kex"),
                dict(nodes[0], name="standard-to-k1", ssh_profile="standard"),
                dict(nodes[0], name="ctr-to-k1", ssh_profile="legacy-ctr"),
            ]
            environment["SSH_MCP_BEARER_TOKEN"] = simulators["k1"].token
            async with http_service(config=document, environ=environment, listener_port=5002) as runtime:
                manager = runtime.runner.sessions
                async with switch_sdk(runtime) as sdk:
                    found = await call(sdk, "list_nodes")
                    assert found["ok"] and len(found["data"]["nodes"]) == 8
                    sessions, connections = {}, {}
                    for name, _, _, cipher in samples:
                        connected = await call(sdk, "connect_node", name=name)
                        assert connected["ok"], connected
                        assert connected["data"]["mode"] == "user"
                        assert connected["data"]["query_mode"] == "whitelist"
                        sid = sessions[name] = connected["data"]["session_id"]
                        connections[name] = manager._sessions[sid].physical.transport.connection
                        assert_negotiated(simulators[name], connections[name], cipher)
                    assert len(manager._sessions) == len(set(sessions.values())) == 4
                    assert simulators["k1"].ssh.connections[0].get_server_host_key().sig_algorithm == b"ssh-rsa"
                    previous_trust = manager.factory.store.path.read_bytes()
                    for alias, name in (("cbc-to-k1", "k1"), ("k1-to-group14", "cbc"),
                                        ("standard-to-k1", "k1"), ("ctr-to-k1", "k1")):
                        sim = simulators[name]
                        before = len(sim.ssh.connections)
                        users = list(sim.ssh.users)
                        result = await call(sdk, "connect_node", name=alias)
                        assert result["error"]["code"] == "SSH_PROFILE_INCOMPATIBLE"
                        assert result["data"] is None
                        await settle_manager(manager)
                        assert len(sim.ssh.connections) == before + 1
                        assert sim.ssh.methods == ["password"] and sim.ssh.users == users
                        assert sim.commands == [sim.initialize]
                        assert sim.ssh.connections[-1].get_extra_info("send_cipher") is None
                        assert not manager._pools[alias].physicals
                        assert set(manager._sessions) == set(sessions.values())
                        assert manager.factory.store.path.read_bytes() == previous_trust
                    # Interleave queries while every successful node remains connected.
                    for count in (1, 2):
                        for name, _, _, cipher in samples:
                            sim = simulators[name]
                            result = await call(sdk, "execute_command", session_id=sessions[name], command=sim.query)
                            assert result["ok"], result
                            assert result["data"]["stdout"] == f"{name} {count}\nbody > # text"
                            assert result["data"]["stderr"] == "" and result["data"]["exit_code"] is None
                            assert not result["data"]["output_limited"] and not result["data"]["timed_out"]
                            assert_negotiated(sim, connections[name], cipher)
                    for name, _, _, _ in samples:
                        closed = await call(sdk, "close_session", session_id=sessions[name])
                        assert closed["ok"] and closed["data"]["closed"]
                    await settle_manager(manager)
                    assert not manager._sessions and all(not pool.physicals for pool in manager._pools.values())
                    for name, _, _, _ in samples:
                        sim = simulators[name]
                        async with asyncio.timeout(3):
                            await asyncio.gather(*(peer.wait_closed() for peer in sim.ssh.connections))
                        assert connections[name].is_closed()
                        assert all(peer.is_closed() for peer in sim.ssh.connections)
                        assert sim.exited.is_set()
                        assert sim.commands == [sim.initialize, sim.query, sim.query, sim.exit]
                        assert sim.requests == [(None, "vt100", (120, 40, 0, 0))]
                        assert sim.ssh.methods == ["password"]
        assert defaults() == original_defaults
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,cli_profile", [("ios", "ios"), ("vrp", "vrp"), ("vrp", "comware")])
@pytest.mark.parametrize("filter_mode", ["blacklist", "whitelist"])
def test_generic_wildcards_HTTP_execution_and_global_intersection(
    ssh_service, http_service, os_type, cli_profile, filter_mode,
):
    async def scenario():
        async with switch_server(ssh_service, os_type, cli_profile=cli_profile) as sim:
            prefix = "show" if os_type == "ios" else "display"
            document = sim.document()
            rules = [f"{prefix} interface *", f"{prefix} arbitrary* * detail**"]
            queries = [f"{prefix} interface", f"{prefix} interface Eth-Trunk1",
                       f"{prefix} interface GigabitEthernet0/0/1 brief",
                       f"{prefix} interface TenGigabitEthernet1/0/1",
                       f"{prefix} arbitrary-query Eth-Trunk1 details"]
            if os_type == "vrp":
                for word, argument in (("vlan", "100"), ("ip", "interface brief"), ("arp", "all"),
                                       ("mac-address", "dynamic"), ("stp", "brief"), ("eth-trunk", "1")):
                    rules.append(f"display {word} *")
                    queries.extend((f"display {word}", f"display {word} {argument}"))
            document["switch_templates"]["basic"]["whitelist"] = rules
            document["filter"] = ({"mode": "blacklist", "blacklist": ["blocked"]}
                                  if filter_mode == "blacklist" else
                                  {"mode": "whitelist", "whitelist": [f"{prefix} (?!.*blocked).*"]})
            async with http_service(config=document, environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    connected = await call(sdk, "connect_node", name="edge")
                    assert connected["ok"], connected
                    sid = connected["data"]["session_id"]
                    for count, query in enumerate(queries, 1):
                        # The existing fixture responds to exactly this query with a known body.
                        sim.query = query
                        result = await call(sdk, "execute_command", session_id=sid, command=query)
                        assert result["ok"], result
                        assert result["data"]["stdout"] == f"模拟版本 {count}\nbody > # text"
                    before = list(sim.commands)
                    idle = runtime.runner.sessions._sessions[sid].idle_since
                    for query in (f"{prefix} interface blocked", f"{prefix} interfaceXYZ",
                                  f"{prefix} Interface Eth-Trunk1", f"{prefix} version",
                                  f"{prefix} arbitrary-query details", f"{prefix} interface *",
                                  f"{prefix} interface;reboot", f"{prefix} interface | include x",
                                  f"{prefix} interface > file", f"{prefix} interface\nreboot",
                                  f"{prefix} interface\x00", f"{prefix} interface\tbrief"):
                        rejected = await call(sdk, "execute_command", session_id=sid, command=query)
                        assert rejected["error"]["code"] == "COMMAND_REJECTED", rejected
                    assert sim.commands == before == [sim.initialize, *queries]
                    assert runtime.runner.sessions._sessions[sid].idle_since == idle
                    assert (await call(sdk, "close_session", session_id=sid))["ok"]
                    assert sim.commands == [sim.initialize, *queries, sim.exit]
    asyncio.run(scenario())

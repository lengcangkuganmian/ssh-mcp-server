"""Verify both built distributions, never the checkout, in fresh isolated venvs."""
import argparse
import configparser
from contextlib import contextmanager
from datetime import datetime, timezone
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tomllib
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_MODULES = {'sessions', 'commands', 'ssh', 'inventory', 'reload', 'inventory_watch', 'switch_cli'}
CHECKS = ('cli_help', 'cli_version', 'installed_origin', 'six_tools', 'ssh_exec', 'switch_pty', 'switch_privilege', 'legacy_interop', 'audit', 'cleanup')
HELPER = r'''import asyncio, hashlib, json, socket, sys, uuid
from contextlib import asynccontextmanager
from pathlib import Path
from importlib.metadata import distribution, version
import asyncssh
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import ssh_mcp_server
from ssh_mcp_server import app
from ssh_mcp_server.known_hosts import HostKeyStore, canonical_public_key
from ssh_mcp_server.inventory_watch import _PENDING_WINDOWS

TOOLS = ["list_nodes", "connect_node", "execute_command", "close_session", "set_switch_privilege", "list_switch_command"]
LEGACY_SAMPLES = (
    ("ios-cbc", "ios", "ios", "legacy-cbc", "diffie-hellman-group14-sha1", "aes256-cbc"),
    ("comware-cbc", "vrp", "comware", "legacy-cbc", "diffie-hellman-group14-sha1", "aes128-cbc"),
    ("ios-kex", "ios", "ios", "legacy-kex", "diffie-hellman-group1-sha1", "aes256-cbc"),
)


def envelope(result, code=None):
    payload = result.structuredContent if hasattr(result, "structuredContent") else result["structuredContent"]
    content = result.content if hasattr(result, "content") else result["content"]
    text = content[0].text if hasattr(content[0], "text") else content[0]["text"]
    is_error = result.isError if hasattr(result, "isError") else result["isError"]
    assert set(payload) == {"ok", "operation_id", "data", "error", "audit_warning"}
    assert json.loads(text) == payload and is_error is (not payload["ok"])
    assert str(uuid.UUID(payload["operation_id"])) == payload["operation_id"]
    assert payload["audit_warning"] is False
    if code is None and payload['error'] is not None:
        global FAILED_CODE
        FAILED_CODE = payload['error']['code'] if payload['error']['code'] in {
            'SSH_CONNECT_FAILED', 'SSH_AUTH_FAILED', 'OPERATION_TIMEOUT', 'EXECUTION_FAILED',
            'INTERNAL_ERROR', 'AUDIT_UNAVAILABLE', 'SESSION_UNAVAILABLE'} else 'unexpected_business_error'
    if code is None:
        assert payload["error"] is None
    else:
        assert isinstance(payload["error"], dict) and payload["error"]["code"] == code
    assert payload["ok"] is (code is None)
    return payload["data"]

async def exercise_six_tools(client, expected_version):
    """Use two independent initialized SDK clients, carrying only the logical ID."""
    async with client() as session:
        init = await session.initialize()
        assert init.serverInfo.version == expected_version
        tools = (await session.list_tools()).tools
        assert [tool.name for tool in tools] == TOOLS
        required = [[], ["name"], ["session_id", "command"], ["session_id"], ["session_id", "enabled"], ["name"]]
        properties = [{"name", "group", "tags"}, {"name"}, {"session_id", "command"}, {"session_id", "force"}, {"session_id", "enabled"}, {"name"}]
        for tool, keys, fields in zip(tools, required, properties, strict=True):
            schema = tool.inputSchema
            assert schema["type"] == "object" and schema["additionalProperties"] is False
            assert schema.get("required", []) == keys and set(schema["properties"]) == fields
        assert tools[3].inputSchema["properties"]["force"] == {"type": "boolean", "default": False}
        assert tools[4].inputSchema["properties"]["enabled"] == {"type": "boolean"}
        assert tools[5].inputSchema["properties"]["name"] == tools[1].inputSchema["properties"]["name"]
        assert tools[5].annotations.readOnlyHint is True
        assert tools[5].annotations.destructiveHint is False and tools[5].annotations.openWorldHint is False
        nodes = envelope(await session.call_tool("list_nodes", {"name": "smoke"}))["nodes"]
        assert nodes == [{"name": "smoke", "group": "smoke-group", "tags": [], "description": ""}]
        assert envelope(await session.call_tool("list_switch_command", {"name": "smoke"}), "SWITCH_UNSUPPORTED") is None
        connected = envelope(await session.call_tool("connect_node", {"name": "smoke"}))
        session_id = connected["session_id"]
        assert type(session_id) is str and session_id and connected["idle_timeout_s"] == 1800
    async with client() as session:
        assert (await session.initialize()).serverInfo.version == expected_version
        data = envelope(await session.call_tool("execute_command", {"session_id": session_id, "command": "artifact-smoke"}))
        assert data["stdout"] == "artifact-ok 中文\n" and data["stderr"] == "" and data["exit_code"] == 0
        assert data["timed_out"] is False and data["output_limited"] is False
        assert envelope(await session.call_tool("set_switch_privilege", {"session_id": session_id, "enabled": True}),
                        "SWITCH_UNSUPPORTED") is None
        closed = envelope(await session.call_tool("close_session", {"session_id": session_id, "force": False}))
        assert closed == {"session_id": session_id, "closed": True}
    return session_id

async def exercise_switch(client, expected_version, manager):
    async with client() as session:
        assert (await session.initialize()).serverInfo.version == expected_version
        nodes = envelope(await session.call_tool("list_nodes", {"name": "switch-smoke"}))["nodes"]
        assert nodes == [{"name": "switch-smoke", "group": "switch-group", "tags": [], "description": "", "os_type": "ios"}]
        assert envelope(await session.call_tool("list_switch_command", {"name": "switch-smoke"})) == {
            "name": "switch-smoke", "whitelist": ["show version"]}
        connected = envelope(await session.call_tool("connect_node", {"name": "switch-smoke"}))
        sid = connected["session_id"]
        cli = manager._sessions[sid].physical.transport.switch_cli
        assert connected["mode"] == cli.mode == "user"
        for index, enabled in enumerate((True, False), 1):
            result = envelope(await session.call_tool("execute_command", {"session_id": sid, "command": "show version"}))
            assert type(result["duration_ms"]) is int and result["duration_ms"] >= 0
            assert {key: value for key, value in result.items() if key != "duration_ms"} == {
                "stdout": f"artifact-switch 中文 {index}\nbody > # text", "stderr": "", "exit_code": None,
                "timed_out": False, "output_limited": False, "remote_process_may_continue": True}
            changed = envelope(await session.call_tool("set_switch_privilege", {"session_id": sid, "enabled": enabled}))
            mode = "privileged" if enabled else "user"
            assert changed == {"mode": mode, "changed": True, "reason": None} and cli.mode == mode
            envelope(await session.call_tool("execute_command", {"session_id": sid, "command": "show running-config"}), "COMMAND_REJECTED")
        assert envelope(await session.call_tool("close_session", {"session_id": sid})) == {"session_id": sid, "closed": True}
        return sid

async def standard_main():
    root, expected, source = Path.cwd(), sys.argv[1], Path(sys.argv[2]).resolve()
    package = Path(ssh_mcp_server.__file__).resolve()
    dist = Path(distribution("ssh-mcp-server").locate_file("")).resolve()
    prefix = Path(sys.prefix).resolve()
    assert package.is_relative_to(prefix) and dist.is_relative_to(prefix)
    assert "site-packages" in package.parts and version("ssh-mcp-server") == expected
    assert not package.is_relative_to(source) and not dist.is_relative_to(source)
    assert all(not Path(p).resolve().is_relative_to(source) for p in sys.path)
    accepted, handlers, observations, operations, physicals = [], set(), [], [], []
    switch_requests, switch_commands, credentials = [], [], []
    async def switch_process(process):
        switch_requests.append((process.command, process.get_terminal_type(), process.get_terminal_size(), dict(process.env)))
        assert switch_requests[-1] == (None, "vt100", (120, 40, 0, 0), {})
        prompt, awaiting, queries = "artifact-edge>", False, 0
        process.stdout.write("PRIVATE_LOGIN_BANNER\r\n" + prompt)
        async for raw in process.stdin:
            command = raw.rstrip("\r\n")
            if awaiting:
                credentials.append(command)
                assert credentials == ["TEST_ONLY_ENABLE_PASSWORD"]
                awaiting, prompt = False, "artifact-edge#"
                process.stdout.write("\r\n" + prompt)
                continue
            switch_commands.append(command)
            if command == "exit":
                process.exit(0)
                await process.wait_closed()
                return
            process.stdout.write(command + "\r\n")
            if command == "enable":
                awaiting = True
                process.stdout.write("Password:")
                continue
            if command == "disable":
                prompt = "artifact-edge>"
            elif command == "show version":
                queries += 1
                process.stdout.write(f"artifact-switch 中文 {queries}\r\nbody > # text\r\n")
            else:
                assert command == "terminal length 0"
            process.stdout.write(prompt)
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    class FixtureSSH(asyncssh.SSHServer):
        def connection_made(self, conn):
            accepted.append(conn)
        def begin_auth(self, username):
            assert username == "TEST_ONLY_USER"
            return True
        def password_auth_supported(self):
            return True
        def validate_password(self, username, password):
            return username == "TEST_ONLY_USER" and password == "TEST_ONLY_PASSWORD"
    async def process_handler(process):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            if process.command is None:
                await switch_process(process)
                return
            observations.append((process.command, process.get_terminal_type(), dict(process.env), await process.stdin.read()))
            assert observations[-1] == ("artifact-smoke", None, {}, "")
            process.stdout.write("artifact-ok 中文\n")
            process.exit(0)
            await process.wait_closed()
        finally:
            handlers.discard(task)
    listener = await asyncssh.listen("127.0.0.1", 0, config=None, server_factory=FixtureSSH,
                                     server_host_keys=[host_key], process_factory=process_handler, line_editor=False)
    ssh_port = listener.get_port()
    original_connect = asyncssh.connect
    async def only_fixture(host, port, **kwargs):
        global SSH_FAILURE, SSH_ERRNO
        try:
            assert (host, port) == ("127.0.0.1", ssh_port)
            assert kwargs.get("config") is None and kwargs.get("agent_path") is None
            assert kwargs.get("tunnel") is None and kwargs.get("proxy_command") is None
            return await original_connect(host, port, **kwargs)
        except Exception as error:
            SSH_FAILURE = type(error).__name__
            SSH_ERRNO = getattr(error, 'winerror', None) or getattr(error, 'errno', None)
            raise
    asyncssh.connect = only_fixture
    port = 5002
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))  # Never stop another listener or choose a different HTTP port.
    (root / "inventory.json").write_text(json.dumps({"groups": [{"name": "smoke-group", "nodes": [{
        "name": "smoke", "host": "127.0.0.1", "port": ssh_port, "username": "TEST_ONLY_USER",
        "password": {"value": "TEST_ONLY_PASSWORD"}}]}, {"name": "switch-group", "nodes": [{
        "name": "switch-smoke", "host": "127.0.0.1", "port": ssh_port, "username": "TEST_ONLY_USER",
        "password": {"env": "TEST_SWITCH_PASSWORD"}, "os_type": "ios", "template": "ios-basic",
        "enable_password": {"env": "TEST_ENABLE_PASSWORD"}}]}]}), encoding="utf-8")
    (root / "config.json").write_text(json.dumps({"inventory_file": "inventory.json", "http": {"host": "127.0.0.1", "port": port},
        "switch_templates": {"ios-basic": {"os_type": "ios", "whitelist": ["show version"]}},
        "filter": {"mode": "whitelist", "whitelist": ["artifact-smoke", "show version"]}}), encoding="utf-8")
    (root / "env").write_text("SSH_MCP_BEARER_TOKEN=TEST_ONLY_SMOKE_TOKEN\n"
        "TEST_SWITCH_PASSWORD=TEST_ONLY_PASSWORD\nTEST_ENABLE_PASSWORD=TEST_ONLY_ENABLE_PASSWORD\n", encoding="utf-8")
    snapshot = app.prepare(root / "config.json", root / "env", env_file_explicit=True, environ={})
    ready, servers = asyncio.Event(), []
    original = app._Server
    class Server(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)
            manager = self.runner.sessions
            reserve = manager.reserve_execute
            async def observed(*args, **kwargs):
                operation = await reserve(*args, **kwargs)
                operations.append(operation)
                return operation
            manager.reserve_execute = observed
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            ready.set()
    app._Server = Server
    task = asyncio.create_task(app.serve(snapshot))
    waiter = asyncio.create_task(ready.wait())
    try:
        done, _ = await asyncio.wait((task, waiter), timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            await task
        assert waiter in done and servers and servers[0].started and not task.done()
        runner = servers[0].runner
        manager = runner.sessions
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient(trust_env=False) as raw:
            assert (await raw.post(url)).status_code == 401
        async def no_header(message):
            assert "mcp-session-id" not in message.headers
        @asynccontextmanager
        async def client():
            async with httpx.AsyncClient(headers={"Authorization": "Bearer TEST_ONLY_SMOKE_TOKEN"}, trust_env=False,
                    limits=httpx.Limits(max_keepalive_connections=0),
                    event_hooks={"request": [no_header], "response": [no_header]}) as http:
                async with streamable_http_client(url, http_client=http) as (read, write, get_id):
                    async with ClientSession(read, write) as session:
                        assert get_id() is None
                        yield session
                        assert get_id() is None
        session_id = await exercise_six_tools(client, expected)
        switch_id = await exercise_switch(client, expected, manager)
        assert switch_commands == ["terminal length 0", "show version", "enable", "show version", "disable", "exit"]
        assert credentials == ["TEST_ONLY_ENABLE_PASSWORD"] and len(switch_requests) == 1
        # Extra wire-level negative case is a business result, not a protocol error.
        async with httpx.AsyncClient(trust_env=False, event_hooks={"request": [no_header], "response": [no_header]}) as raw:
            response = await raw.post(url, headers={"Authorization": "Bearer TEST_ONLY_SMOKE_TOKEN",
                "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "execute_command",
                    "arguments": {"session_id": session_id, "command": "artifact-smoke"}}})
            assert response.status_code == 200 and "error" not in response.json()
            envelope(response.json()["result"], "SESSION_UNAVAILABLE")
        assert len(operations) == 8 and len(accepted) == 2 and len(observations) == 1
        physicals = [operations[0].physical, operations[2].physical]
        for operation in operations:
            await asyncio.wait_for(asyncio.shield(operation.terminal), 5)
            assert all(t.done() for t in [operation.worker, operation.resources, operation.finalizer, *operation.readers])
            if operation.attempt is not None and operation.physical is physicals[1]:
                cli = physicals[1].transport.switch_cli
                assert operation.attempt is cli and not cli.discarded
                assert cli._reader is None or cli._reader.done()
                await cli.terminal.wait_closed()
            elif operation.attempt is not None:
                assert operation.attempt.opener.done() and operation.attempt.settled.done()
                await operation.attempt.process.wait_closed()
            else:
                assert operation.physical in physicals
                if operation.physical is physicals[0]:
                    assert operation.context.tool == "set_switch_privilege" and not operation.exec_attempted
        for physical in physicals:
            assert not physical.ids and not physical.reservations
            assert physical.close_task.done() and physical.flight.task.done()
            assert physical.transport.connection.is_closed()
            await physical.transport.wait_closed()
        assert not manager._sessions and not any(p.physicals for p in manager._pools.values())
        assert not runner._active and not runner._admissions
        assert all(t is manager._reaper or t.done() for t in manager._tasks)
        await asyncio.wait_for(asyncio.gather(*(c.wait_closed() for c in accepted)), 5)
        assert all(c.is_closed() for c in accepted) and not handlers
        pins = json.loads(snapshot.state.known_hosts.read_text(encoding="utf-8"))["pins"]
        assert pins == [{"host": "127.0.0.1", "port": ssh_port, "public_key": canonical_public_key(host_key)}]
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        if servers:
            servers[0].should_exit = True
        try:
            await asyncio.wait_for(task, 15)
        finally:
            listener.close()
            await listener.wait_closed()
            # Failure-only fallback is not evidence of normal resource settlement.
            for connection in accepted:
                if not connection.is_closed():
                    connection.abort()
            await asyncio.gather(*(c.wait_closed() for c in accepted), return_exceptions=True)
            if handlers:
                await asyncio.gather(*handlers, return_exceptions=True)
            asyncssh.connect, app._Server = original_connect, original
    assert not manager._tasks and manager._reaper.done()
    assert not runner._active and not runner._admissions
    reloader = runner.reloader
    assert reloader.close_complete is True
    assert reloader._pump_task.done() and reloader._worker_task.done()
    watcher = reloader.watcher
    assert getattr(watcher, "handle", None) is None and getattr(watcher, "event", None) is None
    assert getattr(watcher, "fd", None) is None and not getattr(watcher, "pending", False)
    assert all(value is not watcher for value in _PENDING_WINDOWS)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
    store = HostKeyStore(snapshot.state.known_hosts)
    await store.start()
    await store.aclose()
    log = snapshot.logging.path
    moved = log.with_suffix(".checked")
    log.rename(moved)
    rows = [json.loads(line) for line in moved.read_text(encoding="utf-8").splitlines()]
    reference = hashlib.sha256(session_id.encode()).hexdigest()
    for tool, count in zip(TOOLS, [2, 2, 6, 2, 3, 2], strict=True):
        selected = [r for r in rows if r.get("tool") == tool]
        assert [r["event"] for r in selected] == ["started", "finished"] * count
        for i in range(0, len(selected), 2):
            assert selected[i]["operation_id"] == selected[i + 1]["operation_id"]
    switch_reference = hashlib.sha256(switch_id.encode()).hexdigest()
    switch_rows = [r for r in rows if r.get('session_ref') == switch_reference]
    executed = [r for r in rows if r.get('tool') == 'execute_command' and r.get('session_ref') != switch_reference]
    assert all(r['session_ref'] == reference for r in executed[:2])
    assert all(r['session_ref'] is None for r in executed[2:])  # closed/unknown ID has no binding
    assert all(r['session_ref'] in {reference, switch_reference} for r in rows if r.get('tool') == 'close_session')
    privilege = [r for r in rows if r.get('tool') == 'set_switch_privilege' and r.get('session_ref') != switch_reference]
    assert all(r['session_ref'] == reference and r['inputs'] == {'enabled': True} for r in privilege)
    assert privilege[-1]['success'] is False and privilege[-1]['error_code'] == 'SWITCH_UNSUPPORTED'
    connected = [r for r in rows if r.get('tool') == 'connect_node']
    assert connected[0]['session_ref'] is None and connected[1]['session_ref'] == reference
    switched = [r for r in switch_rows if r.get('tool') == 'set_switch_privilege']
    assert [r['inputs'] for r in switched] == [{'enabled': True}] * 2 + [{'enabled': False}] * 2
    assert all(r['success'] is True for r in switched if r['event'] == 'finished')
    queries = [r for r in switch_rows if r.get('tool') == 'execute_command' and r['event'] == 'finished']
    assert [r['success'] for r in queries] == [True, False, True, False]
    serialized = json.dumps(rows)
    assert all(secret not in serialized for secret in [session_id, switch_id, "TEST_ONLY_PASSWORD", "TEST_ONLY_ENABLE_PASSWORD",
        "TEST_ONLY_SMOKE_TOKEN", "artifact-ok", "artifact-switch", "PRIVATE_LOGIN_BANNER", "Password:"])
    return {"package": str(package), "distribution": str(dist), "version": expected, "tools": TOOLS,
        "installed_origin": True, "six_tools": True, "ssh_exec": True, "switch_pty": True, "switch_privilege": True,
        "audit": True, "cleanup": True, "ssh_connections": len(accepted), "exec_count": len(observations),
        "pty_count": len(switch_requests), "privilege_changes": 2, "credential_submissions": len(credentials),
        "sessions": 0, "physicals": 0, "reservations": 0, "owned_tasks": 0}

def negotiation_evidence(sample, client, server):
    _, _, _, profile, kex, cipher = sample
    peers = {}
    for name, peer in (("client", client), ("server", server)):
        peers[name] = {direction + "_" + kind: peer.get_extra_info(direction + "_" + kind)
                       for direction in ("send", "recv") for kind in ("cipher", "mac")}
        assert peers[name] == {"send_cipher": cipher, "recv_cipher": cipher,
                               "send_mac": "hmac-sha1", "recv_mac": "hmac-sha1"}
    signature = None
    if profile == "legacy-kex":
        signature = server.get_server_host_key().sig_algorithm.decode("ascii")
        assert signature == "ssh-rsa"
    # The listener offers exactly one KEX; reaching authenticated PTY proves the handshake.
    return {"offered_kex": [kex], "kex": kex, "kex_evidence": "sole_offer_completed_handshake",
            "peers": peers, "host_key_signature": signature}

async def exercise_legacy(client, expected_version, sample, manager):
    name, os_type, _, _, _, _ = sample
    query = "show version" if os_type == "ios" else "display version"
    async with client() as session:
        assert (await session.initialize()).serverInfo.version == expected_version
        nodes = envelope(await session.call_tool("list_nodes", {"name": name}))["nodes"]
        assert nodes == [{"name": name, "group": "legacy-group", "tags": [], "description": "", "os_type": os_type}]
        connected = envelope(await session.call_tool("connect_node", {"name": name}))
        sid = connected["session_id"]
        assert type(sid) is str and sid and connected["idle_timeout_s"] == 1800
        assert connected["mode"] == "user" and connected["query_mode"] == "whitelist"
        physical = manager._sessions[sid].physical
        cli = physical.transport.switch_cli
        assert cli.mode == "user" and cli.synced and not cli.discarded
        queries = []
        for index in (1, 2):
            result = envelope(await session.call_tool("execute_command", {"session_id": sid, "command": query}))
            assert type(result["duration_ms"]) is int and result["duration_ms"] >= 0
            body = f"模拟版本 {index}\nbody > # text"
            assert {key: value for key, value in result.items() if key != "duration_ms"} == {
                "stdout": body, "stderr": "", "exit_code": None, "timed_out": False,
                "output_limited": False, "remote_process_may_continue": True}
            queries.append({"stdout_sha256": hashlib.sha256(result["stdout"].encode("utf-8")).hexdigest(),
                            "stdout_chars": len(result["stdout"]), "stdout_lines": len(result["stdout"].splitlines()),
                            **{key: result[key] for key in ("stderr", "exit_code", "timed_out", "output_limited",
                                                           "remote_process_may_continue")}})
        assert cli.synced and not cli.discarded and cli.mode == "user"
        assert envelope(await session.call_tool("close_session", {"session_id": sid})) == {"session_id": sid, "closed": True}
    return sid, physical, queries

async def legacy_sample(sample, expected_version):
    name, os_type, cli_profile, profile, kex, cipher = sample
    root = Path.cwd() / name
    root.mkdir()
    accepted, methods, handlers, requests, commands, operations = [], [], set(), [], [], []
    attempts, exited = 0, asyncio.Event()
    query = "show version" if os_type == "ios" else "display version"
    paging = "terminal length 0" if os_type == "ios" else "screen-length disable"
    logout = "exit" if os_type == "ios" else "quit"
    prompt = "lab-edge>" if os_type == "ios" else "<lab-edge>"
    host_key = asyncssh.generate_private_key("ssh-rsa")
    server_key = host_key
    if profile == "legacy-kex":
        server_key = asyncssh.load_keypairs([host_key])[0]
        server_key.host_key_algorithms = (b"ssh-rsa",)
    class FixtureSSH(asyncssh.SSHServer):
        def connection_made(self, connection):
            accepted.append(connection)
        def begin_auth(self, username):
            assert username == "TEST_ONLY_USER"
            return True
        def password_auth_supported(self):
            return True
        def validate_password(self, username, password):
            methods.append("password")
            return username == "TEST_ONLY_USER" and password == "TEST_ONLY_PASSWORD"
    async def write(process, text):
        data = text.encode("utf-8")
        for offset in range(0, len(data), 3):
            process.stdout.write(data[offset:offset + 3])
            await process.stdout.drain()
            await asyncio.sleep(0)
    async def process_handler(process):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            requests.append((process.command, process.term_type, process.term_size, dict(process.env)))
            assert requests == [(None, "vt100", (120, 40, 0, 0), {})]
            await write(process, "PRIVATE_LOGIN_BANNER\r\n\x1b[32m" + prompt + "\x1b[0m")
            count = 0
            async for raw in process.stdin:
                command = raw.decode("utf-8").rstrip("\r\n")
                commands.append(command)
                if command == logout:
                    exited.set()
                    process.exit(0)
                    await process.wait_closed()
                    return
                await write(process, command + "\r\n")
                if command == paging:
                    if cli_profile == "comware":
                        await write(process, "% Screen-length configuration is disabled for current user.\r\n")
                else:
                    assert command == query
                    count += 1
                    await write(process, f"模拟版本 {count}\r\nbody > # text\r\n")
                await write(process, "\x1b[32m" + prompt + "\x1b[0m")
        finally:
            handlers.discard(task)
    listener = await asyncssh.listen("127.0.0.1", 0, config=None, server_factory=FixtureSSH,
        server_host_keys=[server_key], process_factory=process_handler, encoding=None, line_editor=False,
        kex_algs=[kex], encryption_algs=[cipher], mac_algs=["hmac-sha1"])
    ssh_port = listener.get_port()
    original_connect, original_server = asyncssh.connect, app._Server
    async def only_fixture(host, port, **kwargs):
        nonlocal attempts
        assert (host, port) == ("127.0.0.1", ssh_port)
        assert kwargs.get("config") is None and kwargs.get("agent_path") is None
        assert kwargs.get("tunnel") is None and kwargs.get("proxy_command") is None
        attempts += 1
        assert attempts == 1
        return await original_connect(host, port, **kwargs)
    ready, servers = asyncio.Event(), []
    class Server(original_server):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)
            reserve = self.runner.sessions.reserve_execute
            async def observed(*args, **kwargs):
                operation = await reserve(*args, **kwargs)
                operations.append(operation)
                return operation
            self.runner.sessions.reserve_execute = observed
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            ready.set()
    task = waiter = None
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 5002))
        (root / "inventory.json").write_text(json.dumps({"groups": [{"name": "legacy-group", "nodes": [{
            "name": name, "host": "127.0.0.1", "port": ssh_port, "username": "TEST_ONLY_USER",
            "password": {"env": "TEST_SWITCH_PASSWORD"}, "os_type": os_type, "template": "basic",
            "ssh_profile": profile, "host_key_sha256": host_key.get_fingerprint("sha256")}]}]}), encoding="utf-8")
        (root / "config.json").write_text(json.dumps({"inventory_file": "inventory.json",
            "http": {"host": "127.0.0.1", "port": 5002},
            "switch_templates": {"basic": {"os_type": os_type, "cli_profile": cli_profile, "whitelist": [query]}},
            "filter": {"mode": "whitelist", "whitelist": [query]}}), encoding="utf-8")
        (root / "env").write_text("SSH_MCP_BEARER_TOKEN=TEST_ONLY_SMOKE_TOKEN\n"
            "TEST_SWITCH_PASSWORD=TEST_ONLY_PASSWORD\n", encoding="utf-8")
        snapshot = app.prepare(root / "config.json", root / "env", env_file_explicit=True, environ={})
        asyncssh.connect, app._Server = only_fixture, Server
        task = asyncio.create_task(app.serve(snapshot))
        waiter = asyncio.create_task(ready.wait())
        done, _ = await asyncio.wait((task, waiter), timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            await task
        assert waiter in done and servers and servers[0].started and not task.done()
        runner, manager = servers[0].runner, servers[0].runner.sessions
        @asynccontextmanager
        async def client():
            async with httpx.AsyncClient(headers={"Authorization": "Bearer TEST_ONLY_SMOKE_TOKEN"}, trust_env=False) as http:
                async with streamable_http_client("http://127.0.0.1:5002/mcp", http_client=http) as (read, write, get_id):
                    async with ClientSession(read, write) as session:
                        assert get_id() is None
                        yield session
                        assert get_id() is None
        sid, physical, queries = await exercise_legacy(client, expected_version, sample, manager)
        connection, cli = physical.transport.connection, physical.transport.switch_cli
        assert attempts == len(accepted) == 1 and methods == ["password"]
        negotiation = negotiation_evidence(sample, connection, accepted[0])
        assert requests == [(None, "vt100", (120, 40, 0, 0), {})]
        assert commands == [paging, query, query, logout] and exited.is_set()
        assert len(operations) == 2
        for operation in operations:
            await asyncio.wait_for(asyncio.shield(operation.terminal), 5)
            assert operation.physical is physical and operation.attempt is cli
            assert all(t.done() for t in (operation.worker, operation.resources, operation.finalizer, *operation.readers))
        async with asyncio.timeout(5):
            while any(not t.done() for t in manager._tasks if t is not manager._reaper):
                await asyncio.sleep(0)
            await cli.terminal.wait_closed()
            await physical.transport.wait_closed()
            await accepted[0].wait_closed()
        assert not cli.discarded and (cli._reader is None or cli._reader.done())
        assert not physical.ids and not physical.reservations
        assert physical.close_task.done() and physical.flight.task.done()
        assert connection.is_closed() and accepted[0].is_closed() and not handlers
        assert not manager._sessions and not any(p.physicals for p in manager._pools.values())
        assert not runner._active and not runner._admissions
        pin = json.loads(snapshot.state.known_hosts.read_text(encoding="utf-8"))["pins"]
        assert pin == [{"host": "127.0.0.1", "port": ssh_port, "public_key": canonical_public_key(host_key)}]
        assert canonical_public_key(connection.get_server_host_key()) == canonical_public_key(host_key)
        assert connection.get_server_host_key().get_fingerprint("sha256") == snapshot.nodes[0].host_key_sha256
    finally:
        if waiter is not None:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
        if servers:
            servers[0].should_exit = True
        try:
            if task is not None:
                await asyncio.wait_for(task, 15)
        finally:
            listener.close()
            await listener.wait_closed()
            # Abort only on failure; the success assertions above require normal logout and closure.
            try:
                for peer in accepted:
                    if not peer.is_closed():
                        peer.abort()
                await asyncio.wait_for(asyncio.gather(*(c.wait_closed() for c in accepted)), 5)
                if handlers:
                    await asyncio.wait_for(asyncio.gather(*handlers, return_exceptions=True), 5)
            finally:
                asyncssh.connect, app._Server = original_connect, original_server
                for filename in ("env", "config.json", "inventory.json"):
                    (root / filename).unlink(missing_ok=True)
    assert not manager._tasks and manager._reaper.done()
    assert not runner._active and not runner._admissions
    reloader = runner.reloader
    assert reloader.close_complete and reloader._pump_task.done() and reloader._worker_task.done()
    watcher = reloader.watcher
    assert getattr(watcher, "handle", None) is None and getattr(watcher, "event", None) is None
    assert getattr(watcher, "fd", None) is None and not getattr(watcher, "pending", False)
    assert all(value is not watcher for value in _PENDING_WINDOWS)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 5002))
    store = HostKeyStore(snapshot.state.known_hosts)
    await store.start()
    await store.aclose()
    moved = snapshot.logging.path.with_suffix(".checked")
    snapshot.logging.path.rename(moved)
    rows = [json.loads(line) for line in moved.read_text(encoding="utf-8").splitlines()]
    tool_rows = [row for row in rows if "tool" in row]
    assert len(tool_rows) == 10
    assert [row["tool"] for row in tool_rows] == [tool for tool in
        ("list_nodes", "connect_node", "execute_command", "execute_command", "close_session") for _ in (0, 1)]
    reference = hashlib.sha256(sid.encode()).hexdigest()
    for index in range(0, len(tool_rows), 2):
        started, finished = tool_rows[index:index + 2]
        assert started["event"] == "started" and finished["event"] == "finished"
        assert started["operation_id"] == finished["operation_id"]
        assert finished["success"] is True and finished["error_code"] is None
        assert started["session_ref"] == (reference if index >= 4 else None)
        assert finished["session_ref"] == (reference if index >= 2 else None)
        if finished["tool"] == "execute_command":
            assert started["inputs"] == finished["inputs"] == {}
            assert finished["exit_code"] is None
    assert len({row["operation_id"] for row in tool_rows}) == 5
    serialized = json.dumps(rows, ensure_ascii=False)
    assert all(secret not in serialized for secret in (sid, "TEST_ONLY_PASSWORD", "TEST_ONLY_SMOKE_TOKEN",
        "PRIVATE_LOGIN_BANNER", "模拟版本", prompt, paging, query, host_key.get_fingerprint("sha256"),
        canonical_public_key(host_key), "Password:"))
    return {"os_type": os_type, "cli_profile": cli_profile, "ssh_profile": profile, "negotiation": negotiation,
        "discovered": True, "mode": "user", "query_mode": "whitelist", "ssh_connections": len(accepted),
        "connect_attempts": attempts, "password_authentications": len(methods), "pty_count": len(requests),
        "pty": {"command": requests[0][0], "term_type": requests[0][1], "term_size": list(requests[0][2]), "env": requests[0][3]},
        "commands": commands, "same_session_id": True, "exact_stdout": True, "queries": queries,
        "trust": {"node_fingerprint_matched": True, "pin_matched": True, "pins": len(pin)},
        "audit": {"pairs": 5, "tool_pairs": {"list_nodes": 1, "connect_node": 1, "execute_command": 2, "close_session": 1},
                  "same_session_ref": True, "redacted": True},
        "cleanup": {"normal_exit": exited.is_set(), "terminal_closed": True, "ssh_closed": connection.is_closed(),
            "server_ssh_closed": accepted[0].is_closed(), "http_port_released": True, "trust_lock_released": True,
            "audit_file_released": True, "watcher_closed": True, "sessions": 0, "physicals": 0, "reservations": 0,
            "owned_tasks": len(manager._tasks), "handlers": len(handlers)}}

async def main():
    summary = await standard_main()
    samples = {}
    for sample in LEGACY_SAMPLES:
        samples[sample[0]] = await legacy_sample(sample, sys.argv[1])
    summary.update(legacy_interop=True, legacy_samples=samples)
    print(json.dumps(summary))

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except BaseException as exc:
        # Numeric helper line only: never emit traceback frames or exception text.
        while isinstance(exc, BaseExceptionGroup):
            exc = exc.exceptions[0]
        trace, line = exc.__traceback__, 0
        while trace is not None:
            if trace.tb_frame.f_code.co_filename == __file__:
                line = trace.tb_lineno
            trace = trace.tb_next
        kind = type(exc).__name__ if type(exc).__module__ == 'builtins' else 'RuntimeError'
        print(json.dumps({"status": "failed", "category": "helper_assertion_or_runtime", "line": line, "kind": kind,
                          "business_code": globals().get('FAILED_CODE', 'none'), "ssh_kind": globals().get('SSH_FAILURE', 'none'),
                          "ssh_errno": globals().get('SSH_ERRNO')}))
        sys.exit(1)
'''


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(path):
    return {"path": str(path), "size": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def safe_names(names):
    for name in names:
        path = PurePosixPath(name)
        if not path.parts or path.is_absolute() or '..' in path.parts or '\\' in name or ':' in name:
            raise ValueError('unsafe archive path')
        lowered = [part.lower() for part in path.parts]
        if any(part in {'.env', 'config.json', 'secrets', 'runtime', '.ssh'} or
               part.endswith(('.pem', '.key', '.jsonl')) for part in lowered):
            raise ValueError('sensitive archive member')
        for index, part in enumerate(lowered[:-1]):
            if part == 'ssh_mcp_server':
                module = lowered[index + 1]
                if module == '__pycache__' and index + 2 < len(lowered):
                    module = lowered[index + 2]
                if module.split('.')[0] in {'transfer', 'local_io'}:
                    raise ValueError('retired runtime module in archive')


def expected_project():
    return tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']


def metadata(raw, project=None):
    project = expected_project() if project is None else project
    data = BytesParser().parsebytes(raw)
    assert data['Name'].lower().replace('_', '-') == project['name'].lower().replace('_', '-')
    assert data['Version'] == project['version'] == '0.1.0'
    assert data['Requires-Python'] == project['requires-python']
    return {'name': data['Name'], 'version': data['Version'], 'requires_python': data['Requires-Python']}


def runtime_members(names, prefix=''):
    for module in RUNTIME_MODULES:
        assert prefix + 'ssh_mcp_server/' + module + '.py' in names


def inspect_wheel(path, project=None):
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        safe_names(names)
        assert len(set(names)) == len(names)
        for member in archive.infolist():
            mode = member.external_attr >> 16
            if stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError('archive links and special files forbidden')
        runtime_members(names)
        infos = [x for x in names if x.endswith('.dist-info/METADATA')]
        entries = [x for x in names if x.endswith('.dist-info/entry_points.txt')]
        assert len(infos) == len(entries) == 1
        info = metadata(archive.read(infos[0]), project)
        parser = configparser.ConfigParser()
        parser.read_string(archive.read(entries[0]).decode())
        assert dict(parser['console_scripts']) == {'ssh-mcp-server': 'ssh_mcp_server:main'}
        return {**info, 'entrypoint': 'ssh_mcp_server:main', 'runtime_modules': sorted(RUNTIME_MODULES)}


def inspect_sdist(path, destination, project=None):
    with tarfile.open(path, 'r:gz') as archive:
        members = archive.getmembers()
        names = [m.name for m in members]
        safe_names(names)
        assert len(set(names)) == len(names)
        if any(not (m.isfile() or m.isdir()) for m in members):
            raise ValueError('archive links and special files forbidden')
        tops = {PurePosixPath(m.name).parts[0] for m in members}
        assert len(tops) == 1
        top = next(iter(tops))
        runtime_members(names, top + '/src/')
        info = metadata(archive.extractfile(top + '/PKG-INFO').read(), project)
        manifest = tomllib.loads(archive.extractfile(top + '/pyproject.toml').read().decode())['project']
        assert manifest['scripts'] == {'ssh-mcp-server': 'ssh_mcp_server:main'}
        assert manifest['version'] == info['version'] and manifest['requires-python'] == info['requires_python']
        destination.mkdir()
        archive.extractall(destination, filter='data')
        return {**info, 'entrypoint': 'ssh_mcp_server:main', 'runtime_modules': sorted(RUNTIME_MODULES)}, destination / top


def clean_environment(home):
    allowed = {'SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP', 'COMSPEC', 'PATHEXT', 'LOCALAPPDATA'}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    # Cache location is not configuration or credentials. --no-config suppresses uv user config.
    if os.environ.get('UV_CACHE_DIR'):
        env['UV_CACHE_DIR'] = os.environ['UV_CACHE_DIR']
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), XDG_CONFIG_HOME=str(home),
               USERNAME='TEST_ONLY_LOCAL_USER', USER='TEST_ONLY_LOCAL_USER',
               PYTHONUTF8='1', PYTHONIOENCODING='utf-8:strict', PIP_CONFIG_FILE=os.devnull)
    return env


class StageFailure(Exception):
    """Fixed failure category; never carries child output or exception text."""


def stop_process_tree(process):
    """Kill and reap the owned process tree before closing captured pipes."""
    try:
        if os.name == 'nt':
            subprocess.run([str(Path(os.environ.get('SYSTEMROOT', r'C:\Windows')) / 'System32/taskkill.exe'),
                            '/PID', str(process.pid), '/T', '/F'], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True, timeout=15)
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=15)


class CommandRunner:
    def __init__(self, run, result, env):
        self.run, self.result, self.env = run, result, env
        self.stage = 'initial'

    @contextmanager
    def check(self, name):
        """Record non-subprocess contracts, including failures before installation."""
        self.stage = name
        record = {'name': name, 'start': now(), 'end': None, 'status': 'running',
                  'command': [], 'cwd': str(self.run), 'exit_code': None,
                  'timeout': False, 'log': name + '.log'}
        self.result['stages'].append(record)
        try:
            yield
            record.update(status='passed', exit_code=0)
        finally:
            if record['status'] != 'passed':
                record['status'] = 'failed'
            record['end'] = now()
            (self.run / record['log']).write_text(json.dumps(record, indent=2), encoding='utf-8')

    def __call__(self, name, args, cwd, timeout=300):
        self.stage = name
        record = {'name': name, 'command': [str(x) for x in args], 'cwd': str(cwd),
                  'start': now(), 'end': None, 'exit_code': None, 'timeout': False,
                  'status': 'running', 'log': name + '.log', 'child_reaped': False}
        self.result['stages'].append(record)
        process = None
        output = b''
        try:
            options = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
            process = subprocess.Popen(record['command'], cwd=cwd, env=self.env,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **options)
            output, _ = process.communicate(timeout=timeout)
            record['exit_code'] = process.returncode
            record['child_reaped'] = True
            if process.returncode:
                lowered = output.lower()
                if '--offline' in record['command'] and any(pattern in lowered for pattern in
                        (b'not found in the cache', b'not cached', b'network is disabled')):
                    record['category'] = 'offline_cache_unavailable'
                if name.endswith('-http'):
                    try:
                        detail = json.loads(output.decode('utf-8').strip().splitlines()[-1])
                        if detail.get('category') == 'helper_assertion_or_runtime' and type(detail.get('line')) is int:
                            record['helper_failure_line'] = detail['line']
                            if detail.get('kind') in {'AssertionError', 'TimeoutError', 'AttributeError', 'TypeError', 'RuntimeError'}:
                                record['helper_failure_kind'] = detail['kind']
                            if detail.get('business_code') in {'SSH_CONNECT_FAILED', 'SSH_AUTH_FAILED', 'OPERATION_TIMEOUT',
                                    'EXECUTION_FAILED', 'INTERNAL_ERROR', 'AUDIT_UNAVAILABLE', 'SESSION_UNAVAILABLE'}:
                                record['helper_business_code'] = detail['business_code']
                            if detail.get('ssh_kind') in {'AssertionError', 'OSError', 'TypeError', 'ValueError', 'ConnectionLost', 'PermissionDenied'}:
                                record['helper_ssh_kind'] = detail['ssh_kind']
                            if type(detail.get('ssh_errno')) is int:
                                record['helper_ssh_errno'] = detail['ssh_errno']
                    except (ValueError, IndexError, UnicodeError, AttributeError):
                        pass
                raise StageFailure('command_failed')
            record['status'] = 'passed'
            return output.decode('utf-8', errors='replace')
        except subprocess.TimeoutExpired:
            record['timeout'] = True
            record['category'] = 'timeout'
            raise StageFailure('timeout') from None
        except Exception as exc:
            record.setdefault('category', 'command_failed' if isinstance(exc, StageFailure) else 'spawn_or_io_failed')
            raise StageFailure(record['category']) from None
        finally:
            try:
                if process is not None:
                    try:
                        if not record['child_reaped']:
                            stop_process_tree(process)
                            record['exit_code'] = process.returncode
                            record['child_reaped'] = True
                    except Exception:
                        record.update(status='failed', category='child_cleanup_failed')
                        raise StageFailure('child_cleanup_failed') from None
                    finally:
                        if process.stdout is not None:
                            process.stdout.close()
            finally:
                record['end'] = now()
                if record['status'] != 'passed':
                    record['status'] = 'failed'
                # Do not retain arbitrary subprocess diagnostics (index credentials, tracebacks).
                (self.run / record['log']).write_text(json.dumps(record, indent=2), encoding='utf-8')


def expected_legacy_samples():
    """Independent, exact evidence contract for the three installed-runtime samples."""
    samples = {}
    for name, os_type, cli, profile, kex, cipher in (
        ('ios-cbc', 'ios', 'ios', 'legacy-cbc', 'diffie-hellman-group14-sha1', 'aes256-cbc'),
        ('comware-cbc', 'vrp', 'comware', 'legacy-cbc', 'diffie-hellman-group14-sha1', 'aes128-cbc'),
        ('ios-kex', 'ios', 'ios', 'legacy-kex', 'diffie-hellman-group1-sha1', 'aes256-cbc'),
    ):
        query = 'show version' if os_type == 'ios' else 'display version'
        bodies = [f'模拟版本 {index}\nbody > # text' for index in (1, 2)]
        samples[name] = {
            'os_type': os_type, 'cli_profile': cli, 'ssh_profile': profile,
            'negotiation': {'offered_kex': [kex], 'kex': kex, 'kex_evidence': 'sole_offer_completed_handshake',
                'peers': {peer: {'send_cipher': cipher, 'recv_cipher': cipher,
                                 'send_mac': 'hmac-sha1', 'recv_mac': 'hmac-sha1'} for peer in ('client', 'server')},
                'host_key_signature': 'ssh-rsa' if profile == 'legacy-kex' else None},
            'discovered': True, 'mode': 'user', 'query_mode': 'whitelist', 'ssh_connections': 1,
            'connect_attempts': 1, 'password_authentications': 1, 'pty_count': 1,
            'pty': {'command': None, 'term_type': 'vt100', 'term_size': [120, 40, 0, 0], 'env': {}},
            'commands': ['terminal length 0' if os_type == 'ios' else 'screen-length disable', query, query,
                         'exit' if os_type == 'ios' else 'quit'],
            'same_session_id': True, 'exact_stdout': True,
            'queries': [{'stdout_sha256': hashlib.sha256(body.encode('utf-8')).hexdigest(),
                'stdout_chars': len(body), 'stdout_lines': len(body.splitlines()), 'stderr': '', 'exit_code': None,
                'timed_out': False, 'output_limited': False, 'remote_process_may_continue': True} for body in bodies],
            'trust': {'node_fingerprint_matched': True, 'pin_matched': True, 'pins': 1},
            'audit': {'pairs': 5, 'tool_pairs': {'list_nodes': 1, 'connect_node': 1, 'execute_command': 2, 'close_session': 1},
                      'same_session_ref': True, 'redacted': True},
            'cleanup': {'normal_exit': True, 'terminal_closed': True, 'ssh_closed': True, 'server_ssh_closed': True,
                'http_port_released': True, 'trust_lock_released': True, 'audit_file_released': True, 'watcher_closed': True,
                'sessions': 0, 'physicals': 0, 'reservations': 0, 'owned_tasks': 0, 'handlers': 0},
        }
    return samples


def exact_evidence(actual, expected):
    """Reject missing/extra fields and bool/int substitutions at every depth."""
    assert type(actual) is type(expected)
    if isinstance(expected, dict):
        assert actual.keys() == expected.keys()
        for key in expected:
            exact_evidence(actual[key], expected[key])
    elif isinstance(expected, list):
        assert len(actual) == len(expected)
        for value, wanted in zip(actual, expected, strict=True):
            exact_evidence(value, wanted)
    else:
        assert actual == expected


def validate_summary(summary, venv, expected):
    assert set(summary) == {'package', 'distribution', 'version', 'tools', 'installed_origin',
        'six_tools', 'ssh_exec', 'switch_pty', 'switch_privilege', 'audit', 'cleanup', 'ssh_connections', 'exec_count',
        'pty_count', 'privilege_changes', 'credential_submissions',
        'sessions', 'physicals', 'reservations', 'owned_tasks', 'legacy_interop', 'legacy_samples'}
    assert all(summary.get(key) is True for key in CHECKS if not key.startswith('cli_'))
    assert summary['version'] == expected
    assert summary['tools'] == ['list_nodes', 'connect_node', 'execute_command', 'close_session', 'set_switch_privilege', 'list_switch_command']
    for key in ('package', 'distribution'):
        path = Path(summary[key]).resolve()
        assert path.is_relative_to(venv.resolve()) and not path.is_relative_to(ROOT)
    for key, count in {'ssh_connections': 2, 'exec_count': 1, 'pty_count': 1,
                       'privilege_changes': 2, 'credential_submissions': 1}.items():
        assert type(summary[key]) is int and summary[key] == count
    assert all(type(summary[key]) is int and summary[key] == 0 for key in ('sessions', 'physicals', 'reservations', 'owned_tasks'))
    exact_evidence(summary['legacy_samples'], expected_legacy_samples())


def verify(run, wheel, sdist, uv, offline=False, runner_factory=CommandRunner):
    """Run the existing export/rebuild/two-venv chain; injectable only at subprocess boundary."""
    run.mkdir(parents=True, exist_ok=False)
    work, home = run / 'work', run / 'home'
    work.mkdir()
    home.mkdir()
    result = {'status': 'running', 'start': now(), 'end': None, 'offline': offline,
              'stages': [], 'python': sys.version, 'uv': str(uv),
              'artifacts': {}, 'environments': {name: {'status': 'not_run', **dict.fromkeys(CHECKS, False)}
                                                for name in ('wheel', 'sdist')}}
    command = runner_factory(run, result, clean_environment(home))
    uv_args = [str(uv), '--no-config'] + (['--offline'] if offline else [])
    try:
        result['lock_sha256'] = digest(ROOT / 'uv.lock')['sha256']
        project = expected_project()
        result['expected'] = {key: project[key] for key in ('name', 'version', 'requires-python')}
        result['uv_version'] = command('uv-version', [*uv_args, '--version'], work).strip()
        result['commit'] = command('git-commit', ['git', 'rev-parse', 'HEAD'], ROOT).strip()
        status = command('git-status', ['git', 'status', '--porcelain', '--untracked-files=normal'], ROOT)
        result['dirty'] = bool(status.strip())
        # Hash tracked content only; no config/.env or untracked credentials are opened.
        tracked = command('git-files', ['git', 'ls-files', '-z'], ROOT).split('\0')
        snapshot = hashlib.sha256()
        for name in sorted(n for n in tracked if n):
            snapshot.update(name.encode())
            try:
                safe_names([name])
            except ValueError:
                snapshot.update(b'EXCLUDED_SENSITIVE_NAME')
                continue
            path = ROOT / name
            if path.is_symlink():
                snapshot.update(b'EXCLUDED_LINK')
            else:
                snapshot.update(hashlib.sha256(path.read_bytes()).digest() if path.is_file() else b'MISSING')
        result['tracked_content_sha256'] = snapshot.hexdigest()
        with command.check('inspect-inputs'):
            result['artifacts']['wheel'] = {**digest(wheel), 'metadata': inspect_wheel(wheel, project)}
            info, source = inspect_sdist(sdist, run / 'sdist-source', project)
            result['artifacts']['sdist'] = {**digest(sdist), 'metadata': info}
        requirements = run / 'runtime-requirements.txt'
        command('export', [*uv_args, 'export', '--locked', '--no-dev', '--no-emit-project', '--format',
                           'requirements.txt', '--output-file', requirements], ROOT)
        rebuilt_dir = run / 'sdist-wheel'
        command('rebuild', [*uv_args, 'build', '--wheel', '--python', sys.executable, '--out-dir', rebuilt_dir], source)
        with command.check('inspect-rebuilt'):
            rebuilt_files = list(rebuilt_dir.glob('*.whl'))
            assert len(rebuilt_files) == 1
            rebuilt = rebuilt_files[0]
            result['artifacts']['rebuilt'] = {**digest(rebuilt), 'metadata': inspect_wheel(rebuilt, project)}
        helper = run / 'smoke.py'
        helper.write_text(HELPER, encoding='utf-8')
        for name, artifact in (('wheel', wheel), ('sdist', rebuilt)):
            state = result['environments'][name]
            state['status'] = 'running'
            venv, cwd = run / (name + '-env'), run / (name + '-work')
            python = venv / 'Scripts' / 'python.exe'
            exe = venv / 'Scripts' / 'ssh-mcp-server.exe'
            cwd.mkdir()
            command(name + '-venv', [*uv_args, 'venv', '--python', sys.executable, venv], work)
            command(name + '-sync', [*uv_args, 'pip', 'sync', '--python', python, requirements], work)
            command(name + '-install', [*uv_args, 'pip', 'install', '--python', python, '--no-deps', artifact], work)
            help_text = command(name + '-help', [exe, '--help'], cwd)
            with command.check(name + '-help-contract'):
                assert 'usage: ssh-mcp-server' in help_text and '--config' in help_text
                state['cli_help'] = True
            version_text = command(name + '-version', [exe, '--version'], cwd).strip()
            with command.check(name + '-version-contract'):
                assert version_text == 'ssh-mcp-server ' + project['version']
                state['cli_version'] = True
            smoke = command(name + '-http', [python, '-I', helper, project['version'], ROOT], cwd, timeout=120)
            with command.check(name + '-summary'):
                summary = json.loads(smoke.strip().splitlines()[-1])
                validate_summary(summary, venv, project['version'])
                state.update(summary, status='passed')
        assert all(state['status'] == 'passed' and all(state[key] is True for key in CHECKS)
                   for state in result['environments'].values())
        result['status'] = 'passed'
    except BaseException as exc:
        result.update(status='failed', failed_stage=command.stage,
                      category='interrupted' if isinstance(exc, KeyboardInterrupt) else 'stage_failed',
                      exception_type=type(exc).__name__ if type(exc).__module__ == 'builtins' else 'StageFailure')
        for state in result['environments'].values():
            if state['status'] == 'running':
                state['status'] = 'failed'
    finally:
        cleanup = True
        for name in ('wheel', 'sdist'):
            for relative in ('', 'ios-cbc', 'comware-cbc', 'ios-kex'):
                for filename in ('env', 'config.json', 'inventory.json'):
                    try:
                        (run / (name + '-work') / relative / filename).unlink(missing_ok=True)
                    except OSError:
                        cleanup = False
        result['temporary_inputs_removed'] = cleanup
        if not cleanup:
            result['status'] = 'failed'
        result['end'] = now()
        (run / 'result.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--wheel', type=Path, required=True)
    parser.add_argument('--sdist', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--offline', action='store_true')
    args = parser.parse_args()
    if os.name != 'nt' or sys.version_info[:2] != (3, 14):
        parser.error('Windows and Python 3.14 required')
    output = args.output_dir.resolve()
    if output == ROOT or output.is_relative_to(ROOT):
        parser.error('output directory must be outside source tree')
    uv = shutil.which('uv')
    if not uv:
        parser.error('uv not found')
    output.mkdir(parents=True, exist_ok=True)
    run = output / ('run-' + uuid.uuid4().hex)
    result = verify(run, args.wheel.resolve(), args.sdist.resolve(), Path(uv).resolve(), args.offline)
    print(run / 'result.json')
    return 0 if result['status'] == 'passed' else 1


if __name__ == '__main__':
    sys.exit(main())

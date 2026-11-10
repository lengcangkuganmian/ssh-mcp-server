"""Real HTTP gateway to isolated SSH and transfer integration."""
import asyncio
import hashlib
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
@pytest.mark.parametrize("protocol", ["sftp", "scp"])
@pytest.mark.parametrize("auth", ["password", "encrypted_key"])
def test_four_tools_http_ssh_audit(ssh_service, http_service, tmp_path, keys, protocol, auth, monkeypatch, destination, capsys):
    async def scenario():
        import io
        import sys
        console = io.StringIO()
        monkeypatch.setattr(sys, "stdout", console)
        from ssh_mcp_server.ssh import AsyncSSHSessionLease
        scp_calls = []
        original_scp = AsyncSSHSessionLease.open_scp
        async def observed_scp(self, direction, path):
            if protocol == "sftp":
                raise AssertionError("SCP used in SFTP mode")
            scp_calls.append((direction, path))
            return await original_scp(self, direction, path)
        monkeypatch.setattr(AsyncSSHSessionLease, "open_scp", observed_scp)
        if protocol == "scp":
            async def forbidden_payload(*args, **kwargs):
                raise AssertionError("SFTP used for SCP payload")
            monkeypatch.setattr(asyncssh.SFTPClientFile, "read", forbidden_payload)
            monkeypatch.setattr(asyncssh.SFTPClientFile, "write", forbidden_payload)
        remote = tmp_path / "remote"
        remote.mkdir()
        source = tmp_path / "中文 source"
        source.mkdir()
        (source / "empty").mkdir()
        payload = bytes(range(256)) * 1500
        (source / "中文 file.bin").write_bytes(payload)
        seen = []
        async def process(proc):
            seen.append((proc.command, proc.term_type, await proc.stdin.read()))
            proc.stdout.write("OUTPUT_SENTINEL 中文")
            proc.stderr.write("ERROR_SENTINEL")
            proc.exit(0)
        key = asyncssh.read_private_key(str(keys[1]), passphrase=FAKE_PASSPHRASE)
        async with ssh_service(user_key=key, process_factory=process,
                sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(remote).encode()),
                allow_scp=True) as ssh:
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
                            assert {t.name for t in (await session.list_tools()).tools} == {"list_nodes", "execute_command", "upload", "download"}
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
                            command = "  中文 " + (FAKE_PASSWORD if auth == "password" else FAKE_PASSPHRASE) + " PATTERN_SENTINEL\n next  "
                            result = await call("execute_command", {"name": "node", "command": command})
                            assert result["data"]["stdout"] == "OUTPUT_SENTINEL 中文"
                            assert result["data"]["stderr"] == "ERROR_SENTINEL"
                            assert result["data"]["exit_code"] == 0
                            assert seen == [(command, None, "")]
                            args = {"name": "node", "local_path": str(source), "remote_path": "/目标 dir", "protocol": protocol, "recursive": True}
                            up = await call("upload", args)
                            assert up["data"]["files_transferred"] == 1 and up["data"]["bytes_transferred"] == len(payload)
                            dest = tmp_path / "download"
                            down = await call("download", {**args, "local_path": str(dest)})
                            assert down["data"]["protocol"] == protocol
                            assert (dest / "empty").is_dir()
                            assert hashlib.sha256((dest / "中文 file.bin").read_bytes()).digest() == hashlib.sha256(payload).digest()
                            await call("upload", args, "TARGET_EXISTS")
                            assert (remote / "目标 dir" / "中文 file.bin").read_bytes() == payload
                            (source / "中文 file.bin").write_bytes(b"replacement")
                            await call("upload", {**args, "overwrite": True})
                            assert (remote / "目标 dir" / "中文 file.bin").read_bytes() == b"replacement"
                            await call("upload", {**args, "remote_path": "/other", "recursive": False}, "RECURSIVE_REQUIRED")
                            await call("upload", {**args, "local_path": str(source / "中文 file.bin")}, "PATH_TYPE_CONFLICT")
                            single = tmp_path / "single"
                            single.write_bytes(b"single")
                            await call("upload", {**args, "local_path": str(single), "remote_path": "/leaf", "recursive": False})
                            await call("download", {**args, "local_path": str(tmp_path / "leaf"), "remote_path": "/leaf", "recursive": False})
                            assert (tmp_path / "leaf").read_bytes() == b"single"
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
                    if result["data"] and "files_transferred" in result["data"]:
                        for field in ("files_transferred", "bytes_transferred", "directories_created", "skipped_links", "partial"):
                            assert events[1][field] == result["data"][field]
                decoded = repr(rows)
                diagnostics = capsys.readouterr().err
                for secret in (FAKE_TOKEN, FAKE_PASSWORD, FAKE_PASSPHRASE, "PATTERN_SENTINEL", "OUTPUT_SENTINEL", "ERROR_SENTINEL", "replacement"):
                    assert secret not in decoded
                    assert secret not in diagnostics
                if protocol == "scp":
                    assert {direction for direction, _ in scp_calls} == {"f", "t"}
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
        async with ssh_service(process_factory=process, sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(remote).encode())) as ssh:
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
                            assert (await session.call_tool("execute_command", {"name": "node", "command": "authorized"})).structuredContent["ok"]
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
                            assert (await session.call_tool("execute_command", {"name": "node", "command": "allowed"})).structuredContent["ok"]
                            assert (await session.call_tool("execute_command", {"name": "node", "command": blocked})).isError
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


@pytest.mark.parametrize("failure", ["auth", "protocol"])
def test_remote_failure_is_safe_over_http(ssh_service, http_service, tmp_path, capsys, failure):
    async def scenario():
        service = ssh_service(password="OTHER_TEST_PASSWORD") if failure == "auth" else ssh_service()
        async with service as ssh:
            config = {"groups": [{"name": "group", "defaults": {"host": "127.0.0.1", "port": ssh.port,
                "username": "SECRET_USERNAME_SENTINEL", "password": {"value": FAKE_PASSWORD}}, "nodes": [{"name": "node"}]}]}
            source = tmp_path / "source"
            source.write_bytes(b"payload")
            async with http_service(config=config) as runtime:
                async with httpx.AsyncClient(headers={"Authorization": "Bearer " + FAKE_TOKEN}, trust_env=False) as client:
                    async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            if failure == "auth":
                                calls = [("execute_command", {"name": "node", "command": "x"}, "SSH_AUTH_FAILED")]
                            else:
                                calls = [(direction, {"name": "node", "local_path": str(source), "remote_path": "/source"}, "PROTOCOL_UNAVAILABLE") for direction in ("upload", "download")]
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
        root = tmp_path / "remote"
        root.mkdir()
        source = tmp_path / "source"
        source.write_bytes(b"data")
        entered, release = asyncio.Event(), asyncio.Event()
        async def process(proc):
            await proc.stdin.read()
            if proc.command == "long":
                entered.set()
                await release.wait()
            else:
                proc.stdout.write("ok")
            proc.exit(0)
        async with ssh_service(process_factory=process, sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode())) as ssh:
            config = {"groups": [{"name": "group", "defaults": {"host": "127.0.0.1", "port": ssh.port,
                "username": "TEST_USER", "password": {"value": FAKE_PASSWORD}}, "nodes": [{"name": "node"}]}]}
            async with http_service(config=config) as runtime:
                async def client_work():
                    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + FAKE_TOKEN}, trust_env=False, timeout=10) as client:
                        async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                            async with ClientSession(read, write) as session:
                                await session.initialize()
                                assert (await session.call_tool("execute_command", {"name": "node", "command": "short"})).structuredContent["ok"]
                                assert (await session.call_tool("upload", {"name": "node", "local_path": str(source), "remote_path": "/file"})).structuredContent["ok"]
                                await session.call_tool("execute_command", {"name": "node", "command": "long"})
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
                assert not runtime.runner._active and not manager._leases and not manager._handles
                assert not manager._tasks and not manager._acquirers and manager._reaper.done()
                assert all(entry.flight is None and entry.handle is None for entry in manager._entries.values())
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
                assert not list(root.rglob(".ssh-mcp-*"))
    asyncio.run(scenario())


@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
def test_http_parent_refusal_and_missing_sftp_keep_generation(ssh_service, http_service, tmp_path, protocol):
    import os
    import subprocess
    real = tmp_path / 'real'
    real.mkdir()
    source = real / 'source'
    source.write_bytes(b'payload')
    linked = tmp_path / 'linked'
    if os.name == 'nt':
        cmd = os.path.join(os.environ.get('SYSTEMROOT', r'C:\Windows'), 'System32', 'cmd.exe')
        result = subprocess.run([cmd, '/c', 'mklink', '/J', str(linked), str(real)], capture_output=True)
        assert result.returncode == 0
    else:
        linked.symlink_to(real, target_is_directory=True)
    async def scenario():
        async def process(proc):
            await proc.stdin.read()
            proc.stdout.write('healthy')
            proc.exit(0)
        async with ssh_service(process_factory=process) as ssh:
            config = {'groups': [{'name': 'group', 'defaults': {'host': '127.0.0.1', 'port': ssh.port,
                'username': 'TEST_USER', 'password': {'value': FAKE_PASSWORD}}, 'nodes': [{'name': 'node'}]}]}
            async with http_service(config=config) as runtime:
                results = []
                async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + FAKE_TOKEN}, trust_env=False) as client:
                    async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            async def call(tool, args):
                                result = (await session.call_tool(tool, args)).structuredContent
                                results.append(result)
                                return result
                            assert (await call('execute_command', {'name': 'node', 'command': 'before'}))['ok']
                            manager = runtime.runner.sessions
                            handle = manager._entries['node'].handle
                            request = {'name': 'node', 'local_path': str(linked / 'source'), 'remote_path': '/out', 'protocol': protocol}
                            refused = await call('upload', request)
                            assert refused['error']['code'] == 'PATH_TYPE_CONFLICT' and not refused['data']['partial']
                            for direction in ('upload', 'download'):
                                failed = await call(direction, {**request, 'local_path': str(source)})
                                assert failed['error']['code'] == 'PROTOCOL_UNAVAILABLE'
                                assert manager._entries['node'].handle is handle and handle.usable()
                            assert (await call('execute_command', {'name': 'node', 'command': 'after'}))['ok']
                            assert len(ssh.connections) == 1 and not manager._leases
                            assert manager._global._value == runtime.snapshot.limits.max_concurrent_operations
                rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding='utf-8').splitlines()]
                for result in results:
                    events = [row for row in rows if row.get('operation_id') == result['operation_id']]
                    assert [row['event'] for row in events] == ['started', 'finished']
                    assert events[-1]['success'] == result['ok']
    try:
        asyncio.run(scenario())
    finally:
        if os.name == 'nt': os.rmdir(linked)
        else: linked.unlink()


@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
def test_http_shutdown_waits_for_local_worker_before_finished(ssh_service, http_service, tmp_path, monkeypatch, protocol):
    import threading
    from ssh_mcp_server.local_io import LocalIO
    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        (root / 'source').write_bytes(b'payload' * 30000)
        destination = tmp_path / 'download'
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        owners, streams, events = [], [], []
        original = LocalIO.open
        class Stream:
            def __init__(self, stream): self.stream = stream
            def write(self, data):
                events.append('write-entered')
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(5): raise RuntimeError('HTTP worker watchdog')
                events.append('write-returned')
                return self.stream.write(data)
            def close(self):
                assert release.is_set()
                events.append('closed')
                return self.stream.close()
        async def open(owner, *args, **kwargs):
            file = await original(owner, *args, **kwargs)
            file.stream = Stream(file.stream)
            owners.append(owner)
            streams.append(file.stream)
            return file
        monkeypatch.setattr(LocalIO, 'open', open)
        async def process(proc):
            await proc.stdin.read()
            proc.stdout.write('parallel')
            proc.exit(0)
        async with ssh_service(process_factory=process, sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode()), allow_scp=True) as ssh:
            config = {'groups': [{'name': 'group', 'defaults': {'host': '127.0.0.1', 'port': ssh.port,
                'username': 'TEST_USER', 'password': {'value': FAKE_PASSWORD}}, 'nodes': [{'name': 'node'}]}]}
            async with http_service(config=config) as runtime:
                async def client_work():
                    async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + FAKE_TOKEN}, trust_env=False, timeout=10) as client:
                        async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                            async with ClientSession(read, write) as session:
                                await session.initialize()
                                download = asyncio.create_task(session.call_tool('download', {'name': 'node', 'local_path': str(destination), 'remote_path': '/source', 'protocol': protocol}))
                                try:
                                    await asyncio.wait_for(entered.wait(), 3)
                                    result = await session.call_tool('execute_command', {'name': 'node', 'command': 'parallel'})
                                    assert result.structuredContent['ok']
                                    runtime.server.should_exit = True
                                    await download
                                finally:
                                    if not download.done(): download.cancel()
                                    await asyncio.gather(download, return_exceptions=True)
                client_task = asyncio.create_task(client_work())
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    async with asyncio.timeout(3):
                        while not owners[0].stopped.is_set(): await asyncio.sleep(0)
                    assert not runtime.task.done() and runtime.runner._active
                    assert events == ['write-entered']
                    rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding='utf-8').splitlines()]
                    transfer_rows = [row for row in rows if row.get('tool') == 'download']
                    assert [row['event'] for row in transfer_rows] == ['started']
                    release.set()
                    await asyncio.wait_for(asyncio.shield(runtime.task), 5)
                    await asyncio.wait_for(asyncio.gather(client_task, return_exceptions=True), 3)
                    assert all(owner.pending is None and not owner.handles for owner in owners)
                    assert all(stream.stream.closed for stream in streams)
                    assert events == ['write-entered', 'write-returned', 'closed']
                    assert not destination.exists() and not list(tmp_path.glob('.ssh-mcp-*'))
                    manager = runtime.runner.sessions
                    assert not runtime.runner._active and not manager._leases and not manager._handles
                    assert not manager._tasks and not manager._acquirers
                    assert manager._global._value == runtime.snapshot.limits.max_concurrent_operations
                    assert manager._entries['node'].quota._value == runtime.snapshot.limits.max_operations_per_node
                    rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding='utf-8').splitlines()]
                    transfer_rows = [row for row in rows if row.get('tool') == 'download']
                    assert [row['event'] for row in transfer_rows] == ['started', 'finished']
                    assert transfer_rows[-1]['error_code'] == 'SERVICE_STOPPING'
                    assert transfer_rows[-1]['files_transferred'] == transfer_rows[-1]['bytes_transferred'] == 0
                finally:
                    release.set()
                    if not client_task.done(): client_task.cancel()
                    await asyncio.gather(client_task, return_exceptions=True)
    asyncio.run(scenario())

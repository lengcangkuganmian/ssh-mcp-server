"""Real protocol, authentication, TOFU gating and isolated network evidence."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
import socket
import time
from pathlib import Path

import asyncssh
import pytest

from conftest import FAKE_PASSWORD, FAKE_PASSPHRASE
from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.errors import OperationError
from ssh_mcp_server.known_hosts import Endpoint, HostKeyStore, canonical_public_key
from ssh_mcp_server.models import OperationContext
from ssh_mcp_server.ssh import SessionManager
from inventory_support import install_test_bindings

pytestmark = pytest.mark.ssh_integration


def context(name="node", seconds=5):
    now = time.monotonic()
    return OperationContext("test", datetime.now(UTC), now, now + seconds,
                            name, "test", "test", AsyncExitStack())


def configuration(load, port, *, password=FAKE_PASSWORD, key=None, passphrase=None, names=("node",)):
    defaults = {"host": "127.0.0.1", "port": port, "username": "TEST_ONLY_USER"}
    if password is not None:
        defaults["password"] = {"value": password}
    if key is not None:
        defaults["private_key"] = str(key)
    if passphrase is not None:
        defaults["passphrase"] = {"value": passphrase}
    return load({"groups": [{"name": "group", "defaults": defaults,
                              "nodes": [{"name": name} for name in names]}]})


@asynccontextmanager
async def manager_for(snapshot, path=None):
    store = HostKeyStore(path or snapshot.state.known_hosts)
    manager = SessionManager(Catalog(snapshot.nodes), store, snapshot.limits)
    await store.start()
    try:
        await manager.start()
        install_test_bindings(manager)
        yield manager, store
    finally:
        await manager.aclose(time.monotonic() + 0.2)
        assert not manager._tasks and not manager._leases and not manager._handles
        await store.aclose()


@pytest.mark.parametrize("mode", ["password", "plain", "encrypted"])
def test_A1_authentication_uses_frozen_explicit_credentials(ssh_service, load, keys, mode, monkeypatch, tmp_path):
    async def scenario():
        user_key = asyncssh.read_private_key(str(keys[0]))
        async with ssh_service(user_key=user_key) as server:
            key = keys[0] if mode == "plain" else keys[1] if mode == "encrypted" else None
            snapshot = configuration(load, server.port,
                password=FAKE_PASSWORD if key is None else None, key=key,
                passphrase=FAKE_PASSPHRASE if mode == "encrypted" else None)
            if key:
                key.unlink()
            home = tmp_path / ".ssh"
            home.mkdir()
            (home / "id_ed25519").write_bytes(user_key.export_private_key())
            (home / "config").write_text("Host *\n  HostName forbidden.example.invalid\n  Port 1\n")
            (home / "known_hosts").write_text("DIAGNOSTIC_LOCAL_KNOWN_HOSTS")
            import builtins
            import io
            for module in (builtins, io):
                original_open = module.open
                def guarded_open(path, *args, _original=original_open, **kwargs):
                    if not isinstance(path, int) and home in Path(path).parents:
                        raise AssertionError("local SSH file was consulted")
                    return _original(path, *args, **kwargs)
                monkeypatch.setattr(module, "open", guarded_open)
            import asyncssh.connection as connection_module
            def forbidden(*args, **kwargs):
                raise AssertionError("implicit local identity was consulted")
            monkeypatch.setattr(connection_module, "load_default_keypairs", forbidden)
            monkeypatch.setattr(connection_module, "SSHAgentClient", forbidden)
            monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "forbidden-agent"))
            async with manager_for(snapshot) as (manager, store):
                ctx = context()
                lease = await manager.acquire("node", ctx)
                endpoint = Endpoint.from_node(snapshot.nodes[0])
                assert store.pin_for(endpoint).public_key == canonical_public_key(server.host_key)
                assert not lease.connection.is_closed()
                if key is None:
                    assert server.methods == ["password"]
                else:
                    assert server.methods and "password" not in server.methods
                assert server.users == ["TEST_ONLY_USER"]
                await ctx.cleanup.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("accept_key,password,code", [
    (True, FAKE_PASSWORD, None), (False, FAKE_PASSWORD, None),
    (False, None, "SSH_AUTH_FAILED"), (False, "TEST_ONLY_BAD_PASSWORD", "SSH_AUTH_FAILED"),
])
def test_A2_explicit_authentication_order_and_failure(ssh_service, load, keys, accept_key, password, code):
    async def scenario():
        key = asyncssh.read_private_key(str(keys[0]))
        async with ssh_service(user_key=key, accept_key=accept_key) as server:
            snapshot = configuration(load, server.port, key=keys[0], password=password)
            async with manager_for(snapshot) as (manager, store):
                ctx = context()
                if code:
                    with pytest.raises(OperationError, match=code):
                        await manager.acquire("node", ctx)
                    assert store.pin_for(Endpoint.from_node(snapshot.nodes[0])) is None
                    assert manager._entries["node"].handle is None
                else:
                    await manager.acquire("node", ctx)
                    assert server.methods[0] == "publickey"
                    assert ("password" in server.methods) is (not accept_key)
                    await ctx.cleanup.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("attack", ["none", "signature"])
def test_A4_none_and_invalid_exchange_signature_never_pin(ssh_service, load, monkeypatch, attack):
    async def scenario():
        from ssh_mcp_server.ssh import _Observer
        observed = []
        original_validation = _Observer.validate_host_public_key
        def validation(observer, host, addr, port, key):
            observed.append(canonical_public_key(key))
            return original_validation(observer, host, addr, port, key)
        monkeypatch.setattr(_Observer, "validate_host_public_key", validation)
        key = asyncssh.generate_private_key("ssh-ed25519")
        if attack == "signature":
            other = asyncssh.generate_private_key("ssh-ed25519")
            monkeypatch.setattr(key, "sign", other.sign)
        async with ssh_service(host_key=key, none_auth=attack == "none") as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, store):
                with pytest.raises(OperationError) as error:
                    await manager.acquire("node", context())
                assert error.value.code == ("SSH_AUTH_FAILED" if attack == "none" else "SSH_CONNECT_FAILED")
                assert store.pin_for(Endpoint.from_node(snapshot.nodes[0])) is None
                assert not server.methods
                assert observed == [canonical_public_key(key)]
    asyncio.run(scenario())


def test_T1_real_authentication_and_commit_gate_publication(ssh_service, load, monkeypatch):
    async def scenario():
        auth_gate, commit_gate, committing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async with ssh_service(auth_gate=auth_gate) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, store):
                original = store.commit
                async def gated(*args, **kwargs):
                    committing.set()
                    await commit_gate.wait()
                    await original(*args, **kwargs)
                monkeypatch.setattr(store, "commit", gated)
                ctx = context()
                task = asyncio.create_task(manager.acquire("node", ctx))
                await server.auth_entered.wait()
                endpoint = Endpoint.from_node(snapshot.nodes[0])
                assert not task.done() and store.pin_for(endpoint) is None
                auth_gate.set()
                await committing.wait()
                assert not task.done() and manager._entries["node"].handle is None
                commit_gate.set()
                assert (await task).connection.get_server_host_key() is not None
                assert store.pin_for(endpoint) is not None
                await ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_T1_storage_failure_after_real_auth_does_not_publish(ssh_service, load, monkeypatch):
    async def scenario():
        async with ssh_service() as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, store):
                from ssh_mcp_server import known_hosts
                original_replace = known_hosts.os.replace
                def fail(source, destination):
                    if Path(destination) == store.path:
                        raise OSError("HOST_PORT_USER_PASSWORD_PASSPHRASE_KEYPATH_DIAGNOSTIC")
                    return original_replace(source, destination)
                monkeypatch.setattr(known_hosts.os, "replace", fail)
                with pytest.raises(OperationError, match="HOST_KEY_STORE_FAILED"):
                    await manager.acquire("node", context())
                assert server.methods == ["password"]
                assert manager._entries["node"].handle is None
                assert store.pin_for(Endpoint.from_node(snapshot.nodes[0])) is None
                assert not store.path.exists()
    asyncio.run(scenario())


@pytest.mark.parametrize("algorithm", ["ssh-ed25519", "ecdsa-sha2-nistp256"])
def test_T2_restart_and_changed_keys_rejected_for_alias(ssh_service, load, algorithm):
    async def scenario():
        async with ssh_service() as server:
            snapshot = configuration(load, server.port, names=("node", "alias"))
            endpoint = Endpoint.from_node(snapshot.nodes[0])
            async with manager_for(snapshot) as (manager, store):
                ctx = context()
                await manager.acquire("node", ctx)
                await ctx.cleanup.aclose()
            async with manager_for(snapshot) as (manager, store):
                ctx = context("alias")
                await manager.acquire("alias", ctx)
                await ctx.cleanup.aclose()
            old = snapshot.state.known_hosts.read_bytes()
            changed = asyncssh.generate_private_key(algorithm)
            # Preserve configuration identity while routing to a second fixture-owned server.
            async with ssh_service(host_key=changed) as replacement:
                original_connect = asyncssh.connect
                async def routed(host, port, **kwargs):
                    return await original_connect(host, replacement.port, **kwargs)
                from unittest.mock import patch
                with patch.object(asyncssh, "connect", routed):
                    async with manager_for(snapshot) as (manager, store):
                        with pytest.raises(OperationError, match="HOST_KEY_CHANGED"):
                            await manager.acquire("alias", context("alias"))
                        assert store.pin_for(endpoint).public_key == canonical_public_key(server.host_key)
                assert not replacement.methods and not replacement.users
            assert snapshot.state.known_hosts.read_bytes() == old
    asyncio.run(scenario())


def test_T3_aliases_serialize_auth_and_failed_auth_does_not_pin(ssh_service, load, monkeypatch):
    async def scenario():
        gate = asyncio.Event()
        async with ssh_service(auth_gate=gate) as server:
            snapshot = configuration(load, server.port, names=("node", "alias"))
            bad = replace(snapshot.nodes[0], password="TEST_ONLY_BAD_PASSWORD")
            snapshot = replace(snapshot, nodes=(bad, snapshot.nodes[1]))
            async with manager_for(snapshot) as (manager, store):
                failed = asyncio.create_task(manager.acquire("node", context()))
                await server.auth_entered.wait()
                alias_entered = asyncio.Event()
                original_lock = store.endpoint_lock
                def lock(endpoint):
                    alias_entered.set()
                    return original_lock(endpoint)
                monkeypatch.setattr(store, "endpoint_lock", lock)
                good_ctx = context("alias")
                good = asyncio.create_task(manager.acquire("alias", good_ctx))
                await alias_entered.wait()
                # The lock is already held by authenticated transaction A.
                assert store.endpoint_lock(Endpoint.from_node(bad)).locked()
                assert len(server.connections) == 1
                gate.set()
                with pytest.raises(OperationError, match="SSH_AUTH_FAILED"):
                    await failed
                await good
                assert len(server.connections) == 2
                assert store.pin_for(Endpoint.from_node(bad)) is not None
                await good_ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_A5_blackhole_timeout_and_disconnect_new_generation(ssh_service, load):
    async def scenario():
        async with ssh_service(blackhole=True) as server:
            snapshot = configuration(load, server.port)
            snapshot = replace(snapshot, limits=replace(snapshot.limits, connect_timeout_s=0.1))
            async with manager_for(snapshot) as (manager, store):
                with pytest.raises(OperationError, match="OPERATION_TIMEOUT"):
                    await manager.acquire("node", context())
                assert store.pin_for(Endpoint.from_node(snapshot.nodes[0])) is None
        async with ssh_service() as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, store):
                old_ctx, new_ctx = context(), context()
                old = await manager.acquire("node", old_ctx)
                server.connections[0].abort()
                await old.connection.wait_closed()
                new = await manager.acquire("node", new_ctx)
                assert old.connection is not new.connection
                await old_ctx.cleanup.aclose()
                assert not new.connection.is_closed() and new._handle.lease_count == 1
                await new_ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_F1_fixture_guards_all_network_entry_points(ssh_service):
    async def scenario():
        loop = asyncio.get_running_loop()
        for host, port in [("example.invalid", 22), ("192.0.2.1", 22), ("127.0.0.1", 1)]:
            with pytest.raises(AssertionError):
                await asyncssh.connect(host, port, config=None)
            with pytest.raises(AssertionError):
                await loop.create_connection(asyncio.Protocol, host, port)
            with socket.socket() as sock:
                with pytest.raises(AssertionError):
                    await loop.sock_connect(sock, (host, port))
        for host in ["0.0.0.0", "localhost", "127.0.0.1"]:
            with pytest.raises(AssertionError):
                await asyncssh.listen(host, 0, config=None)
            with pytest.raises(AssertionError):
                await loop.create_server(asyncio.Protocol, host, 0)
        async with ssh_service() as server:
            for kwargs in [{"sock": object()}, {"tunnel": object()}, {"options": object()}, {"proxy_command": "forbidden"}]:
                with pytest.raises(AssertionError):
                    await asyncssh.connect("127.0.0.1", server.port, config=None, **kwargs)
            port = server.port
        with pytest.raises(AssertionError):
            await asyncssh.connect("127.0.0.1", port, config=None)
    asyncio.run(scenario())


def test_T3_failed_authentication_with_K1_allows_alias_first_trust_K2(ssh_service, load, monkeypatch):
    async def scenario():
        async with ssh_service() as bad_server, ssh_service() as good_server:
            snapshot = configuration(load, bad_server.port, names=("node", "alias"))
            snapshot = replace(snapshot, nodes=(
                replace(snapshot.nodes[0], username="TEST_ONLY_BAD_USER", password="TEST_ONLY_BAD_PASSWORD"),
                replace(snapshot.nodes[1], username="TEST_ONLY_GOOD_USER"),
            ))
            original_connect = asyncssh.connect
            async def routed(host, port, **kwargs):
                actual = bad_server.port if kwargs["username"] == "TEST_ONLY_BAD_USER" else good_server.port
                return await original_connect(host, actual, **kwargs)
            monkeypatch.setattr(asyncssh, "connect", routed)
            async with manager_for(snapshot) as (manager, store):
                endpoint = Endpoint.from_node(snapshot.nodes[0])
                with pytest.raises(OperationError, match="SSH_AUTH_FAILED"):
                    await manager.acquire("node", context())
                assert store.pin_for(endpoint) is None
                assert bad_server.methods == ["password"]
                ctx = context("alias")
                await manager.acquire("alias", ctx)
                assert store.pin_for(endpoint).public_key == canonical_public_key(good_server.host_key)
                assert good_server.methods == ["password"]
                await ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_A5_delayed_real_auth_timeout_closes_both_ends(ssh_service, load):
    async def scenario():
        gate = asyncio.Event()
        async with ssh_service(auth_gate=gate) as server:
            snapshot = configuration(load, server.port)
            snapshot = replace(snapshot, limits=replace(snapshot.limits, connect_timeout_s=0.1))
            async with manager_for(snapshot) as (manager, store):
                task = asyncio.create_task(manager.acquire("node", context()))
                await server.auth_entered.wait()
                with pytest.raises(OperationError, match="OPERATION_TIMEOUT"):
                    await task
                await server.connections[0].wait_closed()
                assert server.connections[0].is_closed()
                assert store.pin_for(Endpoint.from_node(snapshot.nodes[0])) is None
    asyncio.run(scenario())


def test_T3_different_endpoints_handshake_independently_and_preserve_both_pins(ssh_service, load):
    async def scenario():
        gate = asyncio.Event()
        async with ssh_service(auth_gate=gate) as first, ssh_service() as second:
            snapshot = configuration(load, first.port, names=("node", "other"))
            snapshot = replace(snapshot, nodes=(snapshot.nodes[0],
                replace(snapshot.nodes[1], port=second.port)))
            async with manager_for(snapshot) as (manager, store):
                first_ctx, second_ctx = context(), context("other")
                waiting = asyncio.create_task(manager.acquire("node", first_ctx))
                await first.auth_entered.wait()
                await manager.acquire("other", second_ctx)
                assert not waiting.done()
                assert store.pin_for(Endpoint.from_node(snapshot.nodes[0])) is None
                assert store.pin_for(Endpoint.from_node(snapshot.nodes[1])) is not None
                gate.set()
                await waiting
                import json
                assert len(json.loads(store.path.read_text(encoding="utf-8"))["pins"]) == 2
                await first_ctx.cleanup.aclose()
                await second_ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_E1_real_runner_auth_failure_has_safe_result_audit_and_logs(ssh_service, load, capsys):
    async def scenario():
        from ssh_mcp_server.app import _safe_logging
        from ssh_mcp_server.audit import JsonlAuditSink, Redactor
        from ssh_mcp_server.operations import OperationOutcome
        from inventory_support import BindingRunner as OperationRunner
        import logging
        async with ssh_service() as server:
            snapshot = configuration(load, server.port, password="TEST_ONLY_BAD_PASSWORD")
            with _safe_logging():
                async with manager_for(snapshot) as (manager, store):
                    sink = JsonlAuditSink(snapshot.logging.path, 100000, 1, Redactor((), ()))
                    await sink.start()
                    try:
                        runner = OperationRunner(sink, sessions=manager)
                        async def invoke(ctx):
                            await runner.sessions.acquire("node", ctx)
                            return OperationOutcome()
                        result = await runner.run("test", "test", {}, invoke, node_name="node", timeout_s=1)
                        assert result.error.code == "SSH_AUTH_FAILED"
                        logging.getLogger("asyncssh.child").warning("TEST_ONLY_USER TEST_ONLY_BAD_PASSWORD DIAGNOSTIC_SENTINEL")
                    finally:
                        await sink.aclose()
                    output = result.model_dump_json() + sink.path.read_text(encoding="utf-8")
                    for secret in ("127.0.0.1", "TEST_ONLY_USER", "TEST_ONLY_BAD_PASSWORD", "DIAGNOSTIC_SENTINEL"):
                        assert secret not in output
    asyncio.run(scenario())
    stderr = capsys.readouterr().err
    for secret in ("127.0.0.1", "TEST_ONLY_USER", "TEST_ONLY_BAD_PASSWORD", "DIAGNOSTIC_SENTINEL"):
        assert secret not in stderr


def test_L2_cancel_during_real_commit_keeps_transaction_and_cleanup_owned(ssh_service, load, monkeypatch):
    async def scenario():
        import threading
        from ssh_mcp_server import known_hosts
        async with ssh_service() as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, store):
                entered, release = asyncio.Event(), threading.Event()
                loop = asyncio.get_running_loop()
                original_replace = known_hosts.os.replace
                def blocked_replace(source, destination):
                    if Path(destination) == store.path:
                        loop.call_soon_threadsafe(entered.set)
                        if not release.wait(5):
                            raise AssertionError("commit barrier watchdog")
                    return original_replace(source, destination)
                monkeypatch.setattr(known_hosts.os, "replace", blocked_replace)
                task = asyncio.create_task(manager.acquire("node", context()))
                try:
                    await entered.wait()
                    task.cancel()
                    # An explicit event-loop barrier lets the first cancellation
                    # enter its protected finalizer before the second arrives.
                    checkpoint = asyncio.Event()
                    loop.call_soon(checkpoint.set)
                    await checkpoint.wait()
                    task.cancel()
                    assert not task.done() and manager._entries["node"].handle is None
                    endpoint = Endpoint.from_node(snapshot.nodes[0])
                    assert store.pin_for(endpoint) is None
                    assert store.endpoint_lock(endpoint).locked()
                finally:
                    release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert store.pin_for(endpoint).public_key == canonical_public_key(server.host_key)
                assert not manager._leases and manager._entries["node"].handle is None
                assert manager._entries["node"].flight is None
                assert server.methods == ["password"]
    asyncio.run(scenario())


def test_command_real_exec_raw_eof_dual_stream_and_reuse(ssh_service, load):
    from ssh_mcp_server.commands import CommandService, CommandState
    from inventory_support import BindingRunner as OperationRunner
    from ssh_mcp_server.policy import CompiledCommandPolicy
    from test_commands import Sink

    async def scenario():
        seen = []
        async def process(proc):
            seen.append((proc.command, proc.term_type, await proc.stdin.read()))
            proc.stdout.write("A" * 2200000)
            proc.stderr.write("B" * 2200000)
            proc.exit(0)
        async with ssh_service(process_factory=process) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, store):
                runner = OperationRunner(Sink(), sessions=manager)
                service = CommandService(Catalog(snapshot.nodes), manager, snapshot.limits,
                                         CompiledCommandPolicy.from_config(snapshot.filter), runner)
                command = "  first | second > file;\nthird  "
                async def call():
                    state = CommandState(4500000)
                    async def invoke(ctx):
                        return await service.execute("node", command, ctx, state)
                    return await runner.run("execute_command", "execute", {}, invoke,
                        node_name="node", timeout_s=10,
                        on_timeout=lambda ctx: state.result(ctx, code="OPERATION_TIMEOUT"))
                first = await call()
                second = await call()
                assert first.ok and second.ok
                assert len(first.data.stdout) == len(first.data.stderr) == 2200000
                assert seen == [(command, None, ""), (command, None, "")]
                assert len(server.connections) == 1
    asyncio.run(scenario())


@pytest.mark.http_integration
def test_command_real_http_to_ssh_and_audit(ssh_service, http_service):
    import httpx
    import json
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from conftest import FAKE_TOKEN

    async def scenario():
        seen = []
        async def process(proc):
            seen.append((proc.command, proc.term_type, await proc.stdin.read()))
            proc.stdout.write("RESULT_PRIVATE_STDOUT")
            proc.stderr.write("RESULT_PRIVATE_STDERR")
            proc.exit(7 if "fail" in proc.command else 0)
        async with ssh_service(process_factory=process) as ssh_server:
            config = {"groups": [{"name": "group", "defaults": {
                "host": "127.0.0.1", "port": ssh_server.port, "username": "TEST_USER",
                "password": {"value": FAKE_PASSWORD}}, "nodes": [{"name": "node"}]}]}
            async with http_service(config=config) as runtime:
                async with httpx.AsyncClient(headers={"Authorization": "Bearer " + FAKE_TOKEN},
                                             trust_env=False, timeout=5) as client:
                    async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            for command, code in [("  echo " + FAKE_PASSWORD + " | x;\n next ", 0), ("fail", 7)]:
                                result = await session.call_tool("execute_command", {"name": "node", "command": command})
                                data = result.structuredContent
                                assert result.isError == (code != 0)
                                assert data["data"]["exit_code"] == code
                                assert data["data"]["stdout"] == "RESULT_PRIVATE_STDOUT"
                                assert data["data"]["stderr"] == "RESULT_PRIVATE_STDERR"
                                assert json.loads(result.content[0].text) == data
                log = runtime.snapshot.logging.path.read_text(encoding="utf-8")
                assert "RESULT_PRIVATE_STDOUT" not in log and "RESULT_PRIVATE_STDERR" not in log
                assert FAKE_PASSWORD not in log and "[REDACTED]" in log
                assert seen == [("  echo " + FAKE_PASSWORD + " | x;\n next ", None, ""), ("fail", None, "")]
                assert len(ssh_server.connections) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["limit", "timeout", "cancel", "read_error", "disconnect"])
def test_command_real_failure_reuse_or_rebuild(ssh_service, load, monkeypatch, mode):
    from ssh_mcp_server.commands import CommandService, CommandState
    from inventory_support import BindingRunner as OperationRunner
    from ssh_mcp_server.policy import CompiledCommandPolicy
    from test_commands import Sink

    async def scenario():
        entered, release, reading = asyncio.Event(), asyncio.Event(), asyncio.Event()
        seen = []
        async def process(proc):
            seen.append(proc.command)
            if proc.command == "failure":
                proc.stdout.write("prefix" + "x" * 1000 if mode == "limit" else "prefix")
                entered.set()
                if mode in {"timeout", "cancel", "disconnect", "read_error"}:
                    await release.wait()
            else:
                proc.stdout.write("next")
            proc.exit(0)
        async with ssh_service(process_factory=process) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, store):
                held_context = context()
                held = await manager.acquire("node", held_context)
                runner = OperationRunner(Sink(), sessions=manager)
                service = CommandService(Catalog(snapshot.nodes), manager, snapshot.limits,
                                         CompiledCommandPolicy.from_config(snapshot.filter), runner)
                async def call(command, timeout=1, limit=100):
                    state = CommandState(limit)
                    async def invoke(ctx):
                        return await service.execute("node", command, ctx, state)
                    return await runner.run("execute_command", "execute", {}, invoke,
                        node_name="node", timeout_s=timeout,
                        on_timeout=lambda ctx: state.result(ctx, code="OPERATION_TIMEOUT"))
                original = CommandState.read
                if mode == "read_error":
                    async def broken(self, stream, index):
                        await entered.wait()
                        raise OSError("private diagnostic")
                    monkeypatch.setattr(CommandState, "read", broken)
                elif mode == "cancel":
                    async def observed(self, stream, index):
                        reading.set()
                        return await original(self, stream, index)
                    monkeypatch.setattr(CommandState, "read", observed)
                task = asyncio.create_task(call("failure", timeout=0.1 if mode == "timeout" else 2))
                await asyncio.wait_for(entered.wait(), 3)
                if mode == "cancel":
                    await reading.wait()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                elif mode == "disconnect":
                    server.connections[0].abort()
                    result = await task
                    assert result.error.code == "EXECUTION_FAILED"
                else:
                    result = await task
                    expected = {"limit": "OUTPUT_LIMIT_EXCEEDED", "timeout": "OPERATION_TIMEOUT",
                                "read_error": "EXECUTION_FAILED"}[mode]
                    assert result.error.code == expected
                    if mode in {"limit", "timeout"}:
                        assert result.data.stdout.startswith("prefix")
                if mode != "disconnect":
                    assert not held.connection.is_closed()
                    assert manager._entries["node"].handle is held._handle
                monkeypatch.setattr(CommandState, "read", original)
                release.set()
                result = await call("next")
                assert result.ok and result.data.stdout == "next"
                assert seen.count("failure") == 1 and seen.count("next") == 1
                assert len(server.connections) == (2 if mode == "disconnect" else 1)
                await held_context.cleanup.aclose()
                assert manager._global._value == snapshot.limits.max_concurrent_operations
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['cancel', 'timeout'])
@pytest.mark.parametrize('opening', ['channel', 'accepted'])
def test_real_exec_pending_open_converges_without_replay(ssh_service, load, monkeypatch, failure, opening):
    """Normal opener cancellation closes the old transport, then explicit calls rebuild."""
    from ssh_mcp_server.commands import CommandService, CommandState
    from inventory_support import BindingRunner
    from ssh_mcp_server.policy import CompiledCommandPolicy
    from test_operations import Sink
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        calls, executed, openers, active = [], [], [], set()
        hold = False
        original = asyncssh.SSHClientConnection.create_process
        confirmation = asyncssh.SSHServerConnection.send_channel_open_confirmation
        def confirm(connection, *args):
            if hold:
                entered.set()
                return
            return confirmation(connection, *args)
        monkeypatch.setattr(asyncssh.SSHServerConnection, 'send_channel_open_confirmation', confirm)
        async def create(connection, command, **kwargs):
            nonlocal hold
            calls.append(command)
            if command != 'uncertain': return await original(connection, command, **kwargs)
            openers.append(asyncio.current_task())
            hold = opening == 'channel'
            process = await original(connection, command, **kwargs)
            entered.set()
            await release.wait()  # cancellation deliberately propagates normally
            return process
        monkeypatch.setattr(asyncssh.SSHClientConnection, 'create_process', create)
        async def process(proc):
            current = asyncio.current_task()
            active.add(current)
            try:
                executed.append(proc.command)
                await proc.stdin.read()
                proc.stdout.write('ok')
                proc.exit(0)
            finally:
                active.discard(current)
        async with ssh_service(process_factory=process) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                held_ctx = context()
                held = await manager.acquire('node', held_ctx)
                old = held._handle
                await held_ctx.cleanup.aclose()
                sink = Sink()
                runner = BindingRunner(sink, sessions=manager)
                service = CommandService(Catalog(snapshot.nodes), manager, snapshot.limits,
                                         CompiledCommandPolicy.from_config(snapshot.filter), runner)
                async def call(command, timeout):
                    state = CommandState(100)
                    return await runner.run('execute_command', 'execute', {},
                        lambda ctx: service.execute('node', command, ctx, state),
                        node_name='node', timeout_s=timeout,
                        on_timeout=lambda ctx: state.result(ctx, code='OPERATION_TIMEOUT'))
                task = asyncio.create_task(call('uncertain', 0.5 if failure == 'timeout' else 5))
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    hold = False
                    if failure == 'cancel':
                        task.cancel()
                        with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(task, 3)
                    else:
                        assert (await asyncio.wait_for(task, 3)).error.code == 'OPERATION_TIMEOUT'
                    await asyncio.wait_for(old.connection.wait_closed(), 3)
                    await asyncio.wait_for(server.connections[0].wait_closed(), 3)
                    assert old.connection.is_closed() and not old.connection._channels
                    assert not server.connections[0]._channels
                    assert len(openers) == 1 and all(t.done() for t in openers)
                    assert calls == ['uncertain'] and executed.count('uncertain') <= 1
                    assert not manager._leases and not runner._active
                    assert manager._global._value == snapshot.limits.max_concurrent_operations
                    release.set()
                    assert (await call('explicit-after', 3)).ok
                    assert calls == ['uncertain', 'explicit-after'] and executed.count('explicit-after') == 1
                    assert len(server.connections) == 2
                    assert [r.event for r in sink.events] == ['started', 'finished', 'started', 'finished']
                    assert not active and not manager._leases
                finally:
                    hold = False
                    release.set()
                    if not task.done(): task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())

"""Isolated temporary inputs, fake credentials and runtime-generated keys."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from types import SimpleNamespace
import json
import os
from pathlib import Path
import socket

import asyncssh
import pytest
from mcp.server import Server

from ssh_mcp_server.config import load_config

ROOT = Path(__file__).resolve().parents[1]
FAKE_TOKEN = "TEST_ONLY_TOKEN_SENTINEL_001"
FAKE_PASSWORD = "TEST_ONLY_PASSWORD_SENTINEL_002"
FAKE_PASSPHRASE = "TEST_ONLY_PASSPHRASE_SENTINEL_003"
SUBPROCESS_ENV = {
    "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
    "PATH": str(
        Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32",
    ),
    "PYTHONUTF8": "1",
}


def forbidden(*args, **kwargs):
    """Fail immediately if startup attempts to use a network adapter."""
    raise AssertionError("network or service runner must not be used")


class _SSHNetworkPolicy:
    """Only this fixture may bind, and clients may use only its live ports."""

    def __init__(self, connect, listen):
        self.original_connect, self.original_listen = connect, listen
        self.endpoints = set()
        self.listener = ContextVar("fixture_listener", default=False)

    def check(self, host, port, *, bind=False):
        if host != "127.0.0.1" or type(port) is not int:
            raise AssertionError("numeric fixture loopback required")
        if bind:
            if not self.listener.get() or (port != 0 and (host, port) not in self.endpoints):
                raise AssertionError("only fixture may bind an ephemeral listener")
        elif (host, port) not in self.endpoints:
            raise AssertionError("endpoint is not owned by this fixture")

    @staticmethod
    def options(kwargs):
        if (kwargs.get("config", ()) is not None or any(
                kwargs.get(name) is not None
                for name in ("sock", "tunnel", "proxy_command", "options"))):
            raise AssertionError("out of band network options forbidden")

    async def connect(self, host, port=22, **kwargs):
        self.check(host, port)
        self.options(kwargs)
        return await self.original_connect(host, port, **kwargs)

    async def listen(self, host, port, **kwargs):
        self.check(host, port, bind=True)
        self.options(kwargs)
        return await self.original_listen(host, port, **kwargs)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch, request):
    """Keep SSH and HTTP permissions independent and guard ConnectEx paths."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
        "USERNAME": "TEST_ONLY_LOCAL_USER", "USER": "TEST_ONLY_LOCAL_USER",
    })
    original_socket, original_pair = socket.socket, socket.socketpair
    original_connect, original_listen = asyncssh.connect, asyncssh.listen
    monkeypatch.setattr(asyncssh, "connect", forbidden)
    monkeypatch.setattr(asyncssh, "listen", forbidden)
    http = request.node.get_closest_marker("http_integration")
    ssh = request.node.get_closest_marker("ssh_integration")
    runtime = request.node.get_closest_marker("async_runtime")
    if http and not ssh:
        class LoopbackSocket(original_socket):
            def _local(self, address):
                if not isinstance(address, tuple) or address[0] not in {"127.0.0.1", "::1", "localhost"}:
                    raise AssertionError("only loopback HTTP is allowed")

            def bind(self, address):
                self._local(address)
                return super().bind(address)

            def connect(self, address):
                self._local(address)
                return super().connect(address)

            def connect_ex(self, address):
                self._local(address)
                return super().connect_ex(address)
        monkeypatch.setattr(socket, "socket", LoopbackSocket)
        return
    if not http:
        monkeypatch.setattr(Server, "run", forbidden)
    policy = _SSHNetworkPolicy(original_connect, original_listen) if ssh else None
    original_bind = original_socket.bind
    original_sock_connect = original_socket.connect
    original_connect_ex = original_socket.connect_ex

    def wakeup_pair(*args, **kwargs):
        # Synchronous runtime-only exception: no application callback runs here.
        with monkeypatch.context() as local:
            local.setattr(socket, "socket", original_socket)
            local.setattr(original_socket, "bind", original_bind)
            local.setattr(original_socket, "connect", original_sock_connect)
            local.setattr(original_socket, "connect_ex", original_connect_ex)
            return original_pair(*args, **kwargs)

    if ssh:
        class FixtureSocket(original_socket):
            def bind(self, address):
                policy.check(*address[:2], bind=True)
                return super().bind(address)

            def connect(self, address):
                policy.check(*address[:2])
                return super().connect(address)

            def connect_ex(self, address):
                policy.check(*address[:2])
                return super().connect_ex(address)

            sendto = sendmsg = forbidden
        monkeypatch.setattr(socket, "socket", FixtureSocket)
        monkeypatch.setattr(asyncssh, "connect", policy.connect)
        monkeypatch.setattr(asyncssh, "listen", policy.listen)
    elif runtime:
        monkeypatch.setattr(original_socket, "bind", forbidden)
        monkeypatch.setattr(original_socket, "connect", forbidden)
        monkeypatch.setattr(original_socket, "connect_ex", forbidden)
    else:
        monkeypatch.setattr(socket, "socket", forbidden)
    if runtime or ssh:
        monkeypatch.setattr(socket, "socketpair", wakeup_pair)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "create_server", forbidden)
    # Include platform overrides: Proactor sock_connect bypasses socket.connect.
    classes = {asyncio.BaseEventLoop, asyncio.SelectorEventLoop}
    if hasattr(asyncio, "ProactorEventLoop"):
        classes.add(asyncio.ProactorEventLoop)
    originals = {(cls, name): getattr(cls, name) for cls in classes
                 for name in ("create_connection", "create_server", "sock_connect")}
    for (cls, name), original in originals.items():
        def wrapped(original=original, name=name):
            async def guarded(loop, *args, **kwargs):
                if policy is None:
                    forbidden()
                if name == "sock_connect":
                    sock = args[0] if args else kwargs["sock"]
                    address = args[1] if len(args) > 1 else kwargs["address"]
                    policy.check(*address[:2])
                    try:
                        sock.getpeername()
                    except OSError:
                        pass
                    else:
                        raise AssertionError("already connected sockets forbidden")
                else:
                    if kwargs.get("sock") is not None:
                        forbidden()
                    host = args[1] if len(args) > 1 else kwargs.get("host")
                    port = args[2] if len(args) > 2 else kwargs.get("port")
                    policy.check(host, port, bind=name == "create_server")
                return await original(loop, *args, **kwargs)
            return guarded
        monkeypatch.setattr(cls, name, wrapped())
    return policy


@pytest.fixture
def ssh_service(isolated):
    """Create fresh real servers and close accepted connections on every exit."""
    policy = isolated
    if not isinstance(policy, _SSHNetworkPolicy):
        raise AssertionError("ssh_service requires ssh_integration")

    @asynccontextmanager
    async def running(*, host_key=None, user_key=None, password=FAKE_PASSWORD,
                      accept_key=True, none_auth=False, auth_gate=None, blackhole=False,
                      process_factory=None, password_source=None,
                      encoding="utf-8", line_editor=True, connection_hook=None,
                      kex_algs=(), encryption_algs=(), mac_algs=(), host_key_algorithms=None):
        host_key = host_key or asyncssh.generate_private_key("ssh-ed25519")
        server_key = host_key
        if host_key_algorithms is not None:
            server_key = asyncssh.load_keypairs([host_key])[0]
            server_key.host_key_algorithms = host_key_algorithms
        connections, methods, users, handlers = [], [], [], set()
        auth_entered = asyncio.Event()
        accepted = asyncio.Event()

        class TestServer(asyncssh.SSHServer):
            def connection_made(self, conn):
                connections.append(conn)
                if connection_hook is not None:
                    connection_hook(conn)
                accepted.set()

            def begin_auth(self, username):
                users.append(username)
                return not none_auth

            def password_auth_supported(self):
                return True

            async def validate_password(self, username, supplied):
                methods.append("password")
                auth_entered.set()
                if auth_gate is not None:
                    await auth_gate.wait()
                return supplied == (password_source() if password_source else password)

            def public_key_auth_supported(self):
                return True

            def validate_public_key(self, username, key):
                methods.append("publickey")
                return (accept_key and user_key is not None
                        and key.export_public_key() == user_key.export_public_key())

        async def swallow(reader, writer):
            task = asyncio.current_task()
            handlers.add(task)
            connections.append(writer)
            accepted.set()
            try:
                await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()
                handlers.discard(task)

        token = policy.listener.set(True)
        try:
            if blackhole:
                listener = await asyncio.start_server(swallow, "127.0.0.1", 0)
                port = listener.sockets[0].getsockname()[1]
            else:
                listener = await asyncssh.listen(
                    "127.0.0.1", 0, config=None, server_factory=TestServer,
                    server_host_keys=[server_key], process_factory=process_factory,
                    encoding=encoding, line_editor=line_editor,
                    kex_algs=kex_algs, encryption_algs=encryption_algs, mac_algs=mac_algs,
                )
                port = listener.get_port()
        finally:
            policy.listener.reset(token)
        policy.endpoints.add(("127.0.0.1", port))
        try:
            yield SimpleNamespace(
                port=port, host_key=host_key, connections=connections,
                methods=methods, users=users, auth_entered=auth_entered,
                accepted=accepted, policy=policy,
            )
        finally:
            listener.close()
            await listener.wait_closed()
            for conn in connections:
                if blackhole:
                    conn.close()
                else:
                    conn.abort()
            await asyncio.gather(*(conn.wait_closed() for conn in connections), return_exceptions=True)
            if handlers:
                await asyncio.gather(*handlers, return_exceptions=True)
            policy.endpoints.remove(("127.0.0.1", port))
    return running


@pytest.fixture
def environment():
    """A fresh mapping containing a clearly fake service token."""
    return {"SSH_MCP_BEARER_TOKEN": FAKE_TOKEN}


@pytest.fixture
def document():
    """One password-only node with a non-routable example hostname."""
    return {"groups": [{
        "name": "测试组", "defaults": {
            "host": "test.example.invalid", "username": "TEST_ONLY_USER",
            "password": {"value": FAKE_PASSWORD},
        }, "nodes": [{"name": "测试节点"}],
    }]}


@pytest.fixture
def write_config(tmp_path):
    """Write only JSON inside this test's temporary directory."""
    def write(data, relative="config.json"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path
    return write


@pytest.fixture
def load(write_config, environment):
    """Exercise the actual public loader for an isolated document."""
    def loader(data, env=None):
        return load_config(
            write_config(data), environment if env is None else env,
        )
    return loader


@pytest.fixture
def keys(tmp_path):
    """Generate fresh plain/encrypted Ed25519 keys; never use user keys."""
    key = asyncssh.generate_private_key("ssh-ed25519")
    plain = tmp_path / "密钥 with spaces"
    encrypted = tmp_path / "encrypted test key"
    public = tmp_path / "public only"
    plain.write_bytes(key.export_private_key("openssh"))
    encrypted.write_bytes(key.export_private_key(
        "openssh", passphrase=FAKE_PASSPHRASE, rounds=4,
        ignore_few_rounds=True,
    ))
    public.write_bytes(key.export_public_key("openssh"))
    return plain, encrypted, public


@pytest.fixture
def http_service(load, document, tmp_path, monkeypatch, isolated, environment):
    """Run the production lifecycle on loopback; no health or shutdown route."""
    import asyncio
    from contextlib import asynccontextmanager
    from dataclasses import replace
    from types import SimpleNamespace
    from ssh_mcp_server import app
    run_number = 0

    @asynccontextmanager
    async def running(*, origins=(), config=None, config_path=None, env_file=None,
                      environ=None, preserve_runtime_paths=False, listener_port=0):
        nonlocal run_number
        run_number += 1
        if config_path is not None:
            if config is not None or env_file is None:
                raise ValueError("config_path requires env_file and excludes config")
            snapshot = app.prepare(config_path, env_file, env_file_explicit=True,
                                   environ=environment if environ is None else environ)
        else:
            snapshot = load(document if config is None else config, env=environ)
        policy = isolated if isinstance(isolated, _SSHNetworkPolicy) else None
        token = policy.listener.set(True) if policy else None
        try:
            if policy and listener_port:
                policy.endpoints.add(("127.0.0.1", listener_port))
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", listener_port))
                port = probe.getsockname()[1]
            if policy:
                policy.endpoints.add(("127.0.0.1", port))
        finally:
            if policy:
                policy.listener.reset(token)
        snapshot = replace(
            snapshot,
            http=replace(snapshot.http, host="127.0.0.1", port=port, allowed_origins=origins),
            logging=snapshot.logging if preserve_runtime_paths else replace(snapshot.logging, path=tmp_path / "http-operations.jsonl"),
            state=snapshot.state if preserve_runtime_paths else replace(snapshot.state, known_hosts=tmp_path / f"http-state-{run_number}"),
            limits=replace(snapshot.limits, shutdown_grace_s=0.2),
        )
        ready = asyncio.Event()
        servers = []
        original = app._Server

        class ObservedServer(original):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                servers.append(self)

            async def startup(self, sockets=None):
                await super().startup(sockets=sockets)
                ready.set()

        with monkeypatch.context() as patch:
            patch.setattr(app, "_Server", ObservedServer)
            token = policy.listener.set(True) if policy else None
            try:
                task = asyncio.create_task(app.serve(snapshot))
            finally:
                if policy:
                    policy.listener.reset(token)
            waiter = asyncio.create_task(ready.wait())
            try:
                done, _ = await asyncio.wait((task, waiter), timeout=5, return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    await task
                assert waiter in done and servers[0].started, "HTTP startup did not complete"
                server = servers[0]
                yield SimpleNamespace(
                    snapshot=snapshot, server=server, task=task,
                    runner=server.runner, sink=server.runner.sink,
                    url=f"http://127.0.0.1:{port}/mcp",
                )
            finally:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
                if servers:
                    servers[0].should_exit = True
                await asyncio.wait_for(task, timeout=5)
                assert not servers or not servers[0].runner._active
                assert not servers or not servers[0].runner.sessions._tasks
                if policy:
                    policy.endpoints.remove(("127.0.0.1", port))
    return running

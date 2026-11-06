"""Isolated temporary inputs, fake credentials and runtime-generated keys."""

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


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch, request):
    """Isolate cwd and secrets; permit sockets only in named HTTP tests."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(asyncssh, "connect", forbidden)
    monkeypatch.setattr(asyncssh, "listen", forbidden)
    http = request.node.get_closest_marker("http_integration")
    runtime = request.node.get_closest_marker("async_runtime")
    if http:
        original_socket = socket.socket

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
    monkeypatch.setattr(Server, "run", forbidden)
    original_socket = socket.socket
    original_pair = socket.socketpair
    if runtime:
        original_bind = original_socket.bind
        original_connect = original_socket.connect
        original_connect_ex = original_socket.connect_ex

        def wakeup_pair(*args, **kwargs):
            with monkeypatch.context() as local:
                local.setattr(original_socket, "bind", original_bind)
                local.setattr(original_socket, "connect", original_connect)
                local.setattr(original_socket, "connect_ex", original_connect_ex)
                return original_pair(*args, **kwargs)

        monkeypatch.setattr(socket, "socketpair", wakeup_pair)
        monkeypatch.setattr(original_socket, "bind", forbidden)
        monkeypatch.setattr(original_socket, "connect", forbidden)
        monkeypatch.setattr(original_socket, "connect_ex", forbidden)
    else:
        monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "create_server", forbidden)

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
def http_service(load, document, tmp_path, monkeypatch):
    """Run the production lifecycle on loopback; no health or shutdown route."""
    import asyncio
    from contextlib import asynccontextmanager
    from dataclasses import replace
    from types import SimpleNamespace
    from ssh_mcp_server import app

    @asynccontextmanager
    async def running(*, origins=(), config=None):
        snapshot = load(document if config is None else config)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        snapshot = replace(
            snapshot,
            http=replace(snapshot.http, host="127.0.0.1", port=port, allowed_origins=origins),
            logging=replace(snapshot.logging, path=tmp_path / "http-operations.jsonl"),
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
            task = asyncio.create_task(app.serve(snapshot))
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
    return running

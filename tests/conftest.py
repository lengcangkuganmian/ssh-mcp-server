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
    """Every test starts in a new cwd and sees no developer environment."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(asyncssh, "connect", forbidden)
    monkeypatch.setattr(asyncssh, "listen", forbidden)
    monkeypatch.setattr(Server, "run", forbidden)
    # asyncio's own Windows wakeup sockets are allowed only in its API smoke.
    if request.node.module.__name__ != "test_dependency_smoke":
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

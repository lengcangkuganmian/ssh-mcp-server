"""Real installed SDK APIs and Windows asyncio, without HTTP or SSH traffic."""

import asyncio
from contextlib import asynccontextmanager
from importlib.metadata import version
import io
import sys

import asyncssh
from dotenv import dotenv_values
from dotenv.parser import parse_stream
from mcp.server import Server
from pydantic import BaseModel, ConfigDict, ValidationError
import pytest


def test_real_dependencies_and_apis(tmp_path):
    assert sys.version_info[:2] == (3, 14)
    for package in ("mcp", "asyncssh", "pydantic", "python-dotenv"):
        assert version(package)
    assert Server("task-001-offline-smoke").name == "task-001-offline-smoke"
    key = asyncssh.generate_private_key("ssh-ed25519")
    path = tmp_path / "runtime-generated-key"
    path.write_bytes(key.export_private_key("openssh"))
    imported = asyncssh.import_private_key(path.read_bytes())
    assert imported.get_algorithm() == "ssh-ed25519"

    class Strict(BaseModel):
        model_config = ConfigDict(strict=True, extra="forbid")
        port: int = 22
    assert Strict.model_validate({}).model_fields_set == set()
    assert Strict.model_validate({"port": 22}).model_fields_set == {"port"}
    for data in ({"port": "22"}, {"port": True}, {"unknown": 1}):
        with pytest.raises(ValidationError):
            Strict.model_validate(data)

    bindings = list(parse_stream(io.StringIO("BAD='unterminated\n")))
    assert any(binding.error for binding in bindings)
    assert dotenv_values(
        stream=io.StringIO("NAME=${OTHER}\n"), interpolate=False,
    ) == {"NAME": "${OTHER}"}


@pytest.mark.async_runtime
def test_real_asyncio_resource_exit_without_pending_tasks():
    events = []

    @asynccontextmanager
    async def resource():
        events.append("enter")
        try:
            yield
        finally:
            await asyncio.sleep(0)
            events.append("exit")

    async def smoke():
        async with resource():
            await asyncio.sleep(0)
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(smoke())
    assert events == ["enter", "exit"]


def test_F1_unmarked_tests_forbid_ssh_and_network_sockets():
    import socket
    with pytest.raises(AssertionError):
        asyncssh.connect("127.0.0.1", 22, config=None)
    with pytest.raises(AssertionError):
        asyncssh.listen("127.0.0.1", 0, config=None)
    with pytest.raises(AssertionError):
        socket.socket()

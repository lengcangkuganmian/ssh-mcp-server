"""Command policy, bounded byte streams, status and deadline behavior."""

import asyncio
from dataclasses import replace

import pytest

from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.commands import CommandState
from ssh_mcp_server.commands import CommandService
from ssh_mcp_server.sessions import SessionManager
from ssh_mcp_server.mcp_server import McpAdapter
from inventory_support import connect_session, settle_manager
from test_sessions import context
from mcp import types
from ssh_mcp_server.errors import StartupError
from ssh_mcp_server.models import FilterPolicy
from ssh_mcp_server.operations import OperationRunner
from ssh_mcp_server.policy import CompiledCommandPolicy

pytestmark = pytest.mark.async_runtime


class Sink:
    available = True

    def __init__(self):
        self.records = []

    async def append(self, record):
        self.records.append(record)


class Stream:
    def __init__(self, chunks, wait=False):
        self.chunks, self.wait = list(chunks), wait

    async def read(self, size):
        await asyncio.sleep(0)
        if self.chunks:
            return self.chunks.pop(0)
        if self.wait:
            await asyncio.Event().wait()
        return b""


class Channel:
    def __init__(self, out=(), err=(), status=0, wait=False):
        self.stdout, self.stderr = Stream(out, wait), Stream(err, wait)
        self.exit_status, self.exit_signal = status, None
        self.closed = False
        self.terminated = False

    def close(self):
        self.closed = True

    def terminate(self):
        self.terminated = True

    def abort(self):
        self.close()
    async def wait_closed(self):
        pass


class Sessions:
    """Fake transport factory; the production manager still owns every ID."""

    def __init__(self, channel, stage=None):
        self.channel, self.stage = channel, stage
        self.sent = []
        self.invalidated = False
        self.closed = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    def prepare(self, node):
        return node

    async def connect(self, prepared, deadline, on_lost):
        return self

    def is_healthy(self):
        return not self.closed

    def begin_exec(self, command, control):
        self.sent.append(command)
        self.entered.set()
        owner, channel = self, self.channel
        class Attempt:
            def __init__(self):
                self.stopped = False
            async def wait_started(self):
                if owner.stage == "open":
                    await owner.release.wait()
                return channel
            def request_stop(self, reason):
                self.stopped = True
                channel.terminate()
                channel.close()
                owner.release.set()
            async def wait_settled(self):
                await channel.wait_closed()
        return Attempt()

    def close(self):
        self.closed = True

    def abort(self):
        self.closed = True

    async def wait_closed(self):
        pass

    def begin_stopping(self, deadline=None):
        pass


async def tool(adapter, name, arguments=None):
    result = (await adapter._call_tool(types.CallToolRequest(
        method="tools/call", params=types.CallToolRequestParams(name=name, arguments=arguments)))).root
    import json
    assert json.loads(result.content[0].text) == result.structuredContent
    return result.structuredContent


async def command_runtime(snapshot, factory, sink=None):
    manager = SessionManager(Catalog(snapshot.nodes), factory, snapshot.limits)
    await manager.start()
    sink = sink or Sink()
    runner = OperationRunner(sink, sessions=manager)
    adapter = McpAdapter(snapshot, Catalog(snapshot.nodes), runner)
    connected = await tool(adapter, "connect_node", {"name": snapshot.nodes[0].name})
    assert connected["ok"]
    return manager, runner, adapter, connected["data"]["session_id"], sink


async def run_command(snapshot, sessions, *, limit=20, timeout=1, command="cmd"):
    snapshot = replace(snapshot, limits=replace(snapshot.limits, max_output_bytes=limit,
        command_timeout_s=timeout, shutdown_grace_s=0.05))
    manager, runner, adapter, session_id, sink = await command_runtime(snapshot, sessions)
    try:
        result = await tool(adapter, "execute_command", {"session_id": session_id, "command": command})
        from ssh_mcp_server.models import ToolResult, CommandData
        return ToolResult[CommandData].model_validate(result), sink
    finally:
        await manager.aclose(__import__('time').monotonic() + 1)
        await settle_manager(manager)


def test_policy_search_fullmatch_flags_multiline_and_invalid():
    assert CompiledCommandPolicy.from_config(FilterPolicy("blacklist", (), ())).allows(" anything\n")
    assert not CompiledCommandPolicy.from_config(FilterPolicy("whitelist", (), ())).allows("x")
    assert not CompiledCommandPolicy.from_config(FilterPolicy("blacklist", ("(?i)bad",), ())).allows("a BAD\nb")
    policy = CompiledCommandPolicy.from_config(FilterPolicy("whitelist", (), ("(?s)a.*b",)))
    assert policy.allows("a\nb") and not policy.allows(" a\nb")
    for mode in ("blacklist", "whitelist"):
        with pytest.raises(StartupError, match="REGEX_INVALID"):
            CompiledCommandPolicy.from_config(FilterPolicy(mode, (), ("[",)))


@pytest.mark.parametrize("total", [5, 6, 7])
def test_byte_boundary_combined_streams(load, document, total):
    async def scenario():
        snapshot = load(document)
        channel = Channel([b"abc"], [b"d" * (total - 3)])
        result, sink = await run_command(snapshot, Sessions(channel), limit=6)
        assert result.ok == (total <= 6)
        assert len(result.data.stdout.encode()) + len(result.data.stderr.encode()) == min(total, 6)
        assert result.data.output_limited == (total > 6)
        assert result.data.remote_process_may_continue
        assert sink.records[-1].partial == (total > 6)
    asyncio.run(scenario())


def test_incremental_decode_and_exit_status(load, document):
    async def scenario():
        snapshot = load(document)
        for status, error in [(0, None), (7, "REMOTE_EXIT_NONZERO"), (-1, "EXECUTION_FAILED")]:
            channel = Channel([b"\xe4", b"\xb8\xad"], [b"\xff"], status)
            result, _ = await run_command(snapshot, Sessions(channel))
            assert result.data.stdout == "中" and result.data.stderr == "�"
            assert (result.error.code if result.error else None) == error
            assert result.data.exit_code == (None if status == -1 else status)
    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["open", "output"])
def test_deadline_partial_output_and_no_retry(load, document, stage):
    async def scenario():
        channel = Channel([b"prefix"], wait=stage == "output")
        sessions = Sessions(channel, stage)
        result, sink = await run_command(load(document), sessions, timeout=0.05, command="  raw;\ncommand")
        assert result.error.code == "OPERATION_TIMEOUT" and result.data.timed_out
        assert result.data.stdout == ("prefix" if stage == "output" else "")
        assert len(sessions.sent) == 1
        assert sink.records[-1].partial
        if stage == "output":
            assert channel.closed and channel.terminated
    asyncio.run(scenario())


def test_command_audit_redaction_and_finished_failure(load, document, tmp_path, monkeypatch):
    from ssh_mcp_server.audit import JsonlAuditSink, Redactor
    async def scenario():
        snapshot = load(document)
        sessions = Sessions(Channel([b"STDOUT_PRIVATE"], [b"STDERR_PRIVATE"]))
        sink = JsonlAuditSink(tmp_path / "audit.jsonl", 100000, 1, Redactor(("SECRET_VALUE",), ()))
        await sink.start()
        manager, runner, adapter, session_id, _ = await command_runtime(snapshot, sessions, sink)
        command = "echo SECRET_VALUE"
        async def call():
            return await tool(adapter, "execute_command", {"session_id": session_id, "command": command})
        try:
            result = await call()
            assert result["ok"] and result["data"]["stdout"] == "STDOUT_PRIVATE"
            text = sink.path.read_text(encoding="utf-8")
            assert "SECRET_VALUE" not in text and "STDOUT_PRIVATE" not in text and "STDERR_PRIVATE" not in text
            assert session_id not in text and "[REDACTED]" in text
            original = sink._sanitize
            def fail_finished(record):
                if record.event == "finished":
                    raise OSError("secret diagnostic")
                return original(record)
            monkeypatch.setattr(sink, "_sanitize", fail_finished)
            sessions.channel = Channel([b"partial result"])
            result = await call()
            assert result["ok"] and result["audit_warning"] and result["data"]["stdout"] == "partial result"
            assert (await call())["error"]["code"] == "AUDIT_UNAVAILABLE"
            assert sessions.sent == [command, command]
        finally:
            await manager.aclose(__import__('time').monotonic() + 1)
            await sink.aclose()
    asyncio.run(scenario())


def test_command_cancel_closes_channel_and_finishes_once(load, document):
    async def scenario():
        sessions = Sessions(Channel([b"prefix"], wait=True))
        manager, runner, adapter, session_id, sink = await command_runtime(load(document), sessions)
        task = asyncio.create_task(tool(adapter, "execute_command", {"session_id": session_id, "command": "cmd"}))
        try:
            await sessions.entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await settle_manager(manager)
            while runner._active:
                await asyncio.sleep(0)
            assert sessions.channel.closed and sessions.channel.terminated
            assert [r.event for r in sink.records] == ["started", "finished"] * 2
            assert sink.records[-1].error_code == "OPERATION_CANCELLED"
            assert sessions.sent == ["cmd"]
        finally:
            await manager.aclose(__import__('time').monotonic() + 1)
    asyncio.run(scenario())


def test_started_audit_failure_prevents_command(load, document):
    async def scenario():
        factory = Sessions(Channel())
        manager, runner, adapter, session_id, sink = await command_runtime(load(document), factory)
        async def fail(record):
            sink.available = False
            raise OSError("sensitive")
        sink.append = fail
        result = await tool(adapter, "execute_command", {"session_id": session_id, "command": "cmd"})
        assert result["error"]["code"] == "AUDIT_UNAVAILABLE" and factory.sent == []
        assert manager._sessions[session_id].state == "IDLE"
        await manager.aclose(__import__('time').monotonic() + 1)
    asyncio.run(scenario())


def test_signal_and_read_exception_return_safe_failure(load, document):
    async def scenario():
        snapshot = load(document)
        signal_channel = Channel([b"kept"], status=0)
        signal_channel.exit_signal = ("TERM", False, "private diagnostic", "")
        result, _ = await run_command(snapshot, Sessions(signal_channel))
        assert result.error.code == "EXECUTION_FAILED" and result.data.exit_code is None
        assert result.data.stdout == "kept" and "private diagnostic" not in result.model_dump_json()
        class BrokenStream:
            async def read(self, size):
                raise OSError("private diagnostic")
        channel = Channel()
        channel.stdout = BrokenStream()
        result, _ = await run_command(snapshot, Sessions(channel))
        assert result.error.code == "EXECUTION_FAILED" and channel.closed
        assert "private diagnostic" not in result.model_dump_json()
    asyncio.run(scenario())


@pytest.mark.parametrize("mode,blacklist,whitelist,command,allowed", [
    ("blacklist", ("bad",), (), "ok\nbad", False),
    ("blacklist", ("^bad$",), (), " bad ", True),
    ("whitelist", (), ("(?s)echo.*",), "echo x\nnext", True),
    ("whitelist", (), ("echo",), " echo", False),
    ("whitelist", (), (), " ", False),
])
def test_policy_applies_to_original_before_session(load, document, mode, blacklist, whitelist, command, allowed):
    async def scenario():
        snapshot = load(document)
        snapshot = replace(snapshot, filter=FilterPolicy(mode, blacklist, whitelist))
        sessions = Sessions(Channel())
        result, _ = await run_command(snapshot, sessions, command=command)
        assert result.ok == allowed
        assert sessions.sent == ([command] if allowed else [])
        if not allowed:
            assert result.error.code == "COMMAND_REJECTED"
    asyncio.run(scenario())


@pytest.mark.parametrize("chunks,limit,expected,limited", [
    ([b"a", b"b"], 10, "\ufffd\ufffd", False),
    ([b"a"], 10, "\ufffd", False),
    ([b"\xff", b"\xfeA", b"\x00B", b"\x00"], 10, "AB", False),
    ([b"\xff\xfeA\x00B"], 10, "A\ufffd", False),
    ([b"\xff\xfeA\x00B\x00"], 5, "A\ufffd", True),
])
def test_utf16_bom_and_malformed_output_replacement(load, document, chunks, limit, expected, limited):
    async def scenario():
        snapshot = load(document)
        snapshot = replace(snapshot, nodes=(replace(snapshot.nodes[0], encoding="utf-16"),))
        result, _ = await run_command(snapshot, Sessions(Channel(chunks)), limit=limit)
        assert result.data.stdout == expected
        assert result.data.stderr == ""
        assert result.data.output_limited is limited
        assert result.ok is not limited
    asyncio.run(scenario())


@pytest.mark.parametrize("encoding,chunks,expected", [
    ("utf-32", [b"a", b"bc", b"d"], "\ufffd" * 4),
    ("utf-32", [b"\xff\xfe", b"\x00\x00A", b"\x00\x00\x00"], "A"),
    ("utf-32", [b"\xff\xfe\x00\x00A\x00\x00"], "\ufffd"),
    ("utf-16-be", [b"\x00A", b"\x00"], "A\ufffd"),
])
def test_bom_codec_replacement_is_per_stream(load, document, encoding, chunks, expected):
    async def scenario():
        snapshot = load(document)
        snapshot = replace(snapshot, nodes=(replace(snapshot.nodes[0], encoding=encoding),))
        result, _ = await run_command(snapshot, Sessions(Channel(chunks, [b"\x00"])), limit=30)
        assert result.ok and result.data.stdout == expected and result.data.stderr == "\ufffd"
    asyncio.run(scenario())

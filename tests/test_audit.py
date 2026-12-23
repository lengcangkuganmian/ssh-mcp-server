"""Audit redaction, JSONL rotation and fail-closed operation behavior."""

import asyncio
import json
from pathlib import Path

import pytest

from ssh_mcp_server.audit import AuditUnavailable, JsonlAuditSink, Redactor
from ssh_mcp_server.models import OperationRecord

pytestmark = pytest.mark.async_runtime


def record(event, inputs=None, *, success=None):
    return OperationRecord(
        event=event, operation_id="00000000-0000-0000-0000-000000000001",
        started_at="2026-01-01T00:00:00+00:00",
        recorded_at="2026-01-01T00:00:01+00:00", node_name=None,
        tool="list_nodes", operation="list", inputs=inputs or {},
        duration_ms=1 if event == "finished" else None,
        success=success,
    )


def test_redactor_preserves_marker_and_replaces_literal_and_patterns():
    redactor = Redactor(("abc", "bc"), (r"pass=[^ ]+",))
    assert redactor.redact("abc bc pass=secret") == "[REDACTED] [REDACTED] [REDACTED]"


def test_started_finished_jsonl_rotation_and_secret_redaction(tmp_path):
    async def scenario():
        path = tmp_path / "ops.jsonl"
        sink = JsonlAuditSink(path, 5000, 2, Redactor(("topsecret",), ()))
        await sink.start()
        await sink.append(record("started", {"name": "topsecret\nrow"}))
        await sink.append(record("finished", success=True))
        lines = path.read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["event"] for line in lines] == ["service_started", "started", "finished"]
        assert "topsecret" not in path.read_text(encoding="utf-8")
        await sink.aclose()
    asyncio.run(scenario())


def test_started_failure_trips_sink(tmp_path, monkeypatch):
    async def scenario():
        sink = JsonlAuditSink(tmp_path / "x.jsonl", 100, 1, Redactor((), ()))
        monkeypatch.setattr(sink, "_sanitize", lambda event: (_ for _ in ()).throw(OSError("secret")))
        with pytest.raises(AuditUnavailable):
            await sink.start()
        assert not sink.available
        with pytest.raises(AuditUnavailable):
            await sink.append(record("started"))
    asyncio.run(scenario())


def test_invalid_tail_is_rejected(tmp_path):
    async def scenario():
        path = tmp_path / "ops.jsonl"
        path.write_bytes(b"partial")
        sink = JsonlAuditSink(path, 100, 1, Redactor((), ()))
        with pytest.raises(AuditUnavailable):
            await sink.start()
    asyncio.run(scenario())


@pytest.mark.parametrize("secrets,patterns,text,expected", [
    (("abc", "bc"), (), "abcbc", "[REDACTED][REDACTED]"),
    (("REDACTED", "AUDIT", "0"), (), "REDACTED AUDIT 0", "[REDACTED] [REDACTED] [REDACTED]"),
    (("SECRET", "RET"), (r"pass=(\w+)", r"REDACTED"), "SECRET pass=abc", "[REDACTED] [REDACTED]"),
    ((), (r"(?i)password=\w+", r"path=[^ ]+"), r"PASSWORD=abc path=C:\secret", "[REDACTED] [REDACTED]"),
    ((), (r"a", r"b"), "ab", "[REDACTED][REDACTED]"),
])
def test_redaction_overlap_protected_markers_and_regex_order(secrets, patterns, text, expected):
    assert Redactor(secrets, patterns).redact(text) == expected


@pytest.mark.parametrize("backups", [0, 1, 2])
def test_utf8_byte_rotation_boundary_oversized_record_and_backup_order(tmp_path, backups):
    from dataclasses import replace
    async def scenario():
        path = tmp_path / "rotate.jsonl"
        sink = JsonlAuditSink(path, 100000, backups, Redactor((), ()))
        first = record("started", {"name": "中文\\path\nnext"})
        await sink.append(first)
        size = path.stat().st_size
        assert len(path.read_bytes().splitlines()) == 1
        sink.max_bytes = size * 2
        await sink.append(first)
        assert path.stat().st_size == size * 2
        assert not path.with_name(path.name + ".1").exists()
        await sink.append(first)
        assert path.stat().st_size == size
        if backups:
            assert path.with_name(path.name + ".1").stat().st_size == size * 2
        # Each oversized entry stays intact; newest backups retain exact order.
        sink.max_bytes = 1
        for name in ("one", "two", "three", "four"):
            await sink.append(replace(first, inputs={"name": name}))
        assert json.loads(path.read_text(encoding="utf-8"))["inputs"]["name"] == "four"
        for index in range(1, backups + 1):
            value = json.loads(path.with_name(path.name + f".{index}").read_text(encoding="utf-8"))
            assert value["inputs"]["name"] == ("three", "two")[index - 1]
        assert not path.with_name(path.name + f".{backups + 1}").exists()
        await sink.aclose()
    asyncio.run(scenario())


def test_concurrent_jsonl_rows_never_interleave(tmp_path):
    from dataclasses import replace
    async def scenario():
        path = tmp_path / "concurrent.jsonl"
        sink = JsonlAuditSink(path, 1000000, 2, Redactor(("secret",), (r"pass=\w+",)))
        await sink.start()
        await asyncio.gather(*(sink.append(replace(
            record("started", {"name": f"中文 {index} secret pass=hidden\nrow"}),
            operation_id=str(index),
        )) for index in range(50)))
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 51
        assert {row["operation_id"] for row in rows[1:]} == {str(index) for index in range(50)}
        assert "secret" not in path.read_text(encoding="utf-8")
        assert "hidden" not in path.read_text(encoding="utf-8")
        await sink.aclose()
        await sink.aclose()
        with pytest.raises(AuditUnavailable):
            await sink.append(record("finished"))
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["mkdir", "open", "write", "short_write", "flush", "replace", "unlink", "reopen"])
def test_io_failure_trips_until_new_instance(tmp_path, monkeypatch, capsys, phase):
    async def scenario():
        path = tmp_path / "fault.jsonl"
        sink = JsonlAuditSink(path, 100000, 1, Redactor((), ()))
        await sink.start()
        original_open = Path.open
        original_mkdir = Path.mkdir
        original_replace = Path.replace
        original_unlink = Path.unlink
        def failure(*args, **kwargs):
            raise OSError("IO_DIAGNOSTIC_SENTINEL")

        class BrokenFile:
            def __init__(self, wrapped):
                self.wrapped = wrapped
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.wrapped.close()
            def write(self, data):
                if phase == "short_write":
                    return 0
                if phase == "write":
                    failure()
                return self.wrapped.write(data)
            def flush(self):
                failure()

        with monkeypatch.context() as patch:
            if phase == "mkdir":
                patch.setattr(Path, "mkdir", failure)
            elif phase in {"replace", "unlink"}:
                sink.max_bytes = 1
                if phase == "unlink":
                    path.with_name(path.name + ".1").write_bytes(b"old\n")
                patch.setattr(Path, phase, failure)
            else:
                if phase == "reopen":
                    sink.max_bytes = 1
                def opened(self, mode="r", *args, **kwargs):
                    if self == path and mode == "ab":
                        if phase in {"open", "reopen"}:
                            failure()
                        return BrokenFile(original_open(self, mode, *args, **kwargs))
                    return original_open(self, mode, *args, **kwargs)
                patch.setattr(Path, "open", opened)
            with pytest.raises(AuditUnavailable):
                await sink.append(record("started"))
        assert not sink.available
        with pytest.raises(AuditUnavailable):
            await sink.append(record("started"))
        # Already admitted work can finish after the storage fault clears.
        await sink.append(record("finished", success=True))
        assert not sink.available
        await sink.aclose()
        fresh = JsonlAuditSink(path, 100000, 1, Redactor((), ()))
        await fresh.start()
        assert fresh.available
        await fresh.aclose()
    asyncio.run(scenario())
    assert "IO_DIAGNOSTIC_SENTINEL" not in capsys.readouterr().err


def test_cancellation_waits_for_thread_before_close(tmp_path, monkeypatch):
    import threading
    async def scenario():
        sink = JsonlAuditSink(tmp_path / "cancel.jsonl", 100000, 1, Redactor((), ()))
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        original = sink._append_sync
        def blocked(event):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(3)
            original(event)
        monkeypatch.setattr(sink, "_append_sync", blocked)
        task = asyncio.create_task(sink.start())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        closing = asyncio.create_task(sink.aclose())
        await asyncio.sleep(0)
        assert not task.done() and not closing.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await closing
        assert not sink.available
        sink.path.rename(tmp_path / "closed.jsonl")
    asyncio.run(scenario())


def test_audit_only_accepts_fixed_records_and_input_projection(tmp_path):
    async def scenario():
        sink = JsonlAuditSink(tmp_path / "strict.jsonl", 10000, 1, Redactor((), ()))
        with pytest.raises(AuditUnavailable):
            await sink.append({"event": "started", "password": "SENTINEL"})
        assert not sink.path.exists()
        sink = JsonlAuditSink(sink.path, 10000, 1, Redactor((), ()))
        with pytest.raises(AuditUnavailable):
            await sink.append(record("started", {"stdout": "SENTINEL"}))
        assert not sink.path.exists()
    asyncio.run(scenario())


@pytest.mark.parametrize('inputs', [{}, {'enabled': True}, {'enabled': False}])
def test_privilege_audit_allows_only_boolean_direction(tmp_path, inputs):
    from dataclasses import replace
    sink = JsonlAuditSink(tmp_path / 'privilege.jsonl', 10000, 1, Redactor((), ()))
    safe = sink._sanitize(replace(record('started', inputs), tool='set_switch_privilege', operation='privilege'))
    assert safe['inputs'] == inputs


@pytest.mark.parametrize('inputs', [
    {'enabled': 1}, {'enabled': 'true'}, {'enabled': None}, {'enabled': []},
    {'command': 'PRIVATE_INPUT'}, {'password': 'PRIVATE_INPUT'}, {'name': 'PRIVATE_INPUT'},
    {'session_id': 'PRIVATE_INPUT'}, {'enabled': True, 'force': False},
])
def test_privilege_audit_rejects_dialogue_ID_and_nonboolean_direction(tmp_path, inputs):
    from dataclasses import replace
    sink = JsonlAuditSink(tmp_path / 'privilege.jsonl', 10000, 1, Redactor((), ()))
    with pytest.raises(ValueError) as failure:
        sink._sanitize(replace(record('started', inputs), tool='set_switch_privilege', operation='privilege'))
    assert 'PRIVATE_INPUT' not in str(failure.value)

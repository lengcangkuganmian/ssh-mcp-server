"""C1/A1-A4/F2: real coordinator with controlled output failure boundaries."""

import asyncio
from dataclasses import replace
import io
import json
from pathlib import Path
import threading

import anyio
import pytest

from ssh_mcp_server.audit import AuditUnavailable, JsonlAuditSink, Redactor
from ssh_mcp_server.models import SecurityRecord
from test_audit import record

pytestmark = pytest.mark.async_runtime


class Stream(io.StringIO):
    """Text stream recording write/flush order and optional actual failures."""

    def __init__(self, fault=None, encoding=None):
        super().__init__()
        self.fault = fault
        self.calls = []
        self.declared_encoding = encoding

    @property
    def encoding(self):
        return self.declared_encoding

    @property
    def errors(self):
        return "replace"

    def write(self, text):
        self.calls.append("write")
        if self.fault in {"none", "zero", "short"}:
            super().write(text[:3])
            return {"none": None, "zero": 0, "short": 3}[self.fault]
        if isinstance(self.fault, BaseException):
            raise self.fault
        return super().write(text)

    def flush(self):
        self.calls.append("flush")
        if type(self.fault) is tuple:
            raise self.fault[1]
        if self.fault == "flush":
            raise BrokenPipeError("SECRET_DIAGNOSTIC")
        super().flush()


def sink_for(tmp_path, stream, destination="console", redactor=None):
    return JsonlAuditSink(tmp_path / "audit-only" / "ops.jsonl", 10**7, 2,
                          redactor or Redactor(("SECRET",), (r"pass=\w+",)),
                          destination=destination, console_stream=stream)


@pytest.mark.parametrize("destination", ["file", "console", "both"])
def test_A1_one_projection_serialization_same_events(tmp_path, monkeypatch, destination):
    async def scenario():
        stream = Stream()
        sink = sink_for(tmp_path, stream, destination)
        counts = {"sanitize": 0, "serialize": 0}
        for name in counts:
            original = getattr(sink, "_" + name)
            def observe(value, name=name, original=original):
                counts[name] += 1
                return original(value)
            monkeypatch.setattr(sink, "_" + name, observe)
        if destination == "console":
            def forbidden(*args, **kwargs):
                pytest.fail("console accessed audit filesystem")
            monkeypatch.setattr(sink, "_write_file", forbidden)
            monkeypatch.setattr(sink, "_rotate", forbidden)
            for name in ("mkdir", "open", "stat"):
                monkeypatch.setattr(Path, name, forbidden)
        try:
            await sink.start()
            await sink.append(record("started", {"command": '中文 😀 SECRET pass=hidden\r\n"\\\ud800'}))
            await sink.append(record("finished", success=True))
            for event in ("http_auth_rejected", "http_origin_rejected"):
                await sink.append(SecurityRecord(event, "2026-01-01"))
            assert counts == {"sanitize": 5, "serialize": 5}
            if destination != "file":
                assert stream.calls == ["write", "flush"] * 5
                rows = [json.loads(line) for line in stream.getvalue().splitlines()]
            if destination != "console":
                file_rows = [json.loads(line) for line in sink.path.read_text(encoding="utf-8").splitlines()]
                if destination == "both":
                    assert file_rows == rows
                rows = file_rows
            assert [row["event"] for row in rows] == ["service_started", "started", "finished",
                                                      "http_auth_rejected", "http_origin_rejected"]
            assert "SECRET" not in repr(rows) and "hidden" not in repr(rows)
            assert rows[1]["inputs"]["command"].endswith('"\\\ud800')
        finally:
            await sink.aclose()
        assert not stream.closed
    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["none", "zero", "short", "flush",
    OSError("SECRET_DIAGNOSTIC"), BrokenPipeError("SECRET_DIAGNOSTIC"),
    UnicodeEncodeError("ascii", "中", 0, 1, "SECRET_DIAGNOSTIC"), ValueError("SECRET_DIAGNOSTIC"),
    ("flush", OSError("SECRET_DIAGNOSTIC")), ("flush", BrokenPipeError("SECRET_DIAGNOSTIC")),
    ("flush", UnicodeEncodeError("ascii", "中", 0, 1, "SECRET_DIAGNOSTIC")),
    ("flush", ValueError("SECRET_DIAGNOSTIC"))])
def test_A3_F2_console_failure_never_retries_or_appends_finished(tmp_path, fault, capsys):
    async def scenario():
        stream = Stream()
        sink = sink_for(tmp_path, stream, "both")
        try:
            await sink.start()
            stream.fault = fault
            with pytest.raises(AuditUnavailable) as error:
                await sink.append(record("started"))
            assert not str(error.value) and not sink.available
            before = (sink.path.read_bytes(), stream.getvalue(), stream.calls[:])
            assert len(before[0].splitlines()) == 2  # file accepted before console failed
            assert sink._console_uncertain
            stream.fault = None
            with pytest.raises(AuditUnavailable):
                await sink.append(record("finished", success=True))
            assert before == (sink.path.read_bytes(), stream.getvalue(), stream.calls[:])
        finally:
            await sink.aclose()
    asyncio.run(scenario())
    assert "SECRET_DIAGNOSTIC" not in capsys.readouterr().err


@pytest.mark.parametrize("stream", [None, object(), io.StringIO()])
def test_A3_missing_closed_or_unwritable_console(tmp_path, stream):
    if isinstance(stream, io.StringIO):
        stream.close()
    async def scenario():
        sink = sink_for(tmp_path, stream)
        try:
            with pytest.raises(AuditUnavailable):
                await sink.start()
            assert not sink.available and not sink._console_uncertain
        finally:
            await sink.aclose()
    asyncio.run(scenario())


def test_A3_writable_false(tmp_path):
    class Unwritable(Stream):
        def writable(self):
            return False
    async def scenario():
        sink = sink_for(tmp_path, Unwritable())
        try:
            with pytest.raises(AuditUnavailable):
                await sink.start()
        finally:
            await sink.aclose()
    asyncio.run(scenario())


def test_A3_F2_encoding_preflight_before_file_and_clean_finish_after_trip(tmp_path):
    async def scenario():
        stream = Stream(encoding="ascii")
        sink = sink_for(tmp_path, stream, "both")
        try:
            await sink.start()
            before = sink.path.read_bytes(), stream.getvalue(), stream.calls[:]
            with pytest.raises(AuditUnavailable):
                await sink.append(record("started", {"command": "中文"}))
            assert before == (sink.path.read_bytes(), stream.getvalue(), stream.calls[:])
            assert not sink._console_uncertain and not sink.available
            await sink.append(record("finished", success=True))
            assert not sink.available
            assert len(stream.getvalue().splitlines()) == 2
        finally:
            await sink.aclose()
    asyncio.run(scenario())


def test_F2_file_failure_stops_before_console_and_finish_does_not_reopen_gate(tmp_path, monkeypatch):
    async def scenario():
        stream = Stream()
        sink = sink_for(tmp_path, stream, "both")
        try:
            await sink.start()
            before = stream.getvalue(), stream.calls[:]
            with monkeypatch.context() as patch:
                def fail(data):
                    raise OSError("SECRET")
                patch.setattr(sink, "_write_file", fail)
                with pytest.raises(AuditUnavailable):
                    await sink.append(record("started"))
            assert before == (stream.getvalue(), stream.calls[:])
            await sink.append(record("finished", success=True))
            assert not sink.available
        finally:
            await sink.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("destination", ["console", "both"])
def test_A4_concurrent_large_rows_and_same_order(tmp_path, destination):
    async def scenario():
        stream = Stream()
        sink = sink_for(tmp_path, stream, destination)
        try:
            await sink.start()
            await asyncio.gather(*(sink.append(replace(record("started", {
                "command": '中文 😀 "\r\n' + "x" * 4000 + " SECRET",
            }), operation_id=str(index))) for index in range(60)))
            rows = [json.loads(line) for line in stream.getvalue().splitlines()]
            assert len(rows) == 61
            assert {row["operation_id"] for row in rows[1:]} == {str(i) for i in range(60)}
            assert "SECRET" not in repr(rows)
            if destination == "both":
                assert rows == [json.loads(line) for line in sink.path.read_text(encoding="utf-8").splitlines()]
        finally:
            await sink.aclose()
            await sink.aclose()
        assert not stream.closed
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["write", "flush"])
@pytest.mark.parametrize("cancel_kind", ["asyncio", "anyio"])
def test_A4_cancel_close_and_heartbeat_wait_for_actual_io(tmp_path, phase, cancel_kind):
    async def scenario():
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        scopes = []
        returned = []
        class Slow(Stream):
            def block(self):
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(5):
                    raise TimeoutError("watchdog")
            def write(self, text):
                if phase == "write":
                    self.block()
                return super().write(text)
            def flush(self):
                if phase == "flush":
                    self.block()
                return super().flush()
        stream = Slow()
        sink = sink_for(tmp_path, stream)
        async def append():
            with anyio.CancelScope() as scope:
                scopes.append(scope)
                await sink.start()
                returned.append(True)
        task = asyncio.create_task(append())
        closing = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            # Event-loop progress while the real worker is waiting.
            beats = []
            async def heartbeat():
                for _ in range(10):
                    beats.append(True)
                    await asyncio.sleep(0)
            await heartbeat()
            assert len(beats) == 10
            if cancel_kind == "asyncio":
                task.cancel()
            else:
                scopes[0].cancel()
            closing = asyncio.create_task(sink.aclose())
            for _ in range(5):
                await asyncio.sleep(0)
            assert not task.done() and not closing.done()
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
            if closing is not None:
                await asyncio.wait_for(closing, 3)
            await sink.aclose()
        assert not sink.available and not stream.closed
        assert len(stream.getvalue().splitlines()) == 1
        assert not returned
        if cancel_kind == "anyio":
            assert scopes[0].cancelled_caught
        stream.write("host still owns stdout")
    asyncio.run(scenario())


@pytest.mark.parametrize("destination", ["file", "console", "both"])
def test_A2_startup_key_text_paths_and_overridden_secrets_redacted(
        tmp_path, document, write_config, environment, keys, destination, capsys):
    from conftest import FAKE_TOKEN, FAKE_PASSWORD, FAKE_PASSPHRASE
    document["groups"][0]["defaults"].update({
        "private_key": "OVERRIDDEN_KEY_PATH", "passphrase": {"value": FAKE_PASSPHRASE}})
    document["groups"][0]["nodes"][0].update({
        "private_key": "./" + keys[0].name, "passphrase": None,
        "password": {"value": "OVERRIDING_PASSWORD"}})
    from ssh_mcp_server.config import load_config
    write_config(document)
    snapshot = load_config(Path("config.json"), environment)
    secrets = snapshot.known_secrets
    assert all(value in secrets for value in (FAKE_TOKEN, FAKE_PASSWORD, FAKE_PASSPHRASE,
                                               "OVERRIDDEN_KEY_PATH", "OVERRIDING_PASSWORD"))
    async def scenario():
        stream = Stream()
        sink = sink_for(tmp_path, stream, destination, Redactor(secrets, ("REGEX_SENTINEL",)))
        try:
            for index, secret in enumerate(secrets):
                await sink.append(replace(record("started", {
                    "command": secret, "group": "REGEX_SENTINEL",
                    "name": secret, "tags": [secret],
                }), operation_id=str(index), node_name=secret, tool=secret, operation=secret))
            outputs = []
            if destination != "console":
                outputs.append(sink.path.read_text(encoding="utf-8"))
            if destination != "file":
                outputs.append(stream.getvalue())
            for output in outputs:
                rows = [json.loads(line) for line in output.splitlines()]
                for row in rows:
                    assert all(row[key] == "[REDACTED]" for key in ("node_name", "tool", "operation"))
                    assert row["inputs"] == {"command": "[REDACTED]", "group": "[REDACTED]",
                                             "name": "[REDACTED]", "tags": ["[REDACTED]"]}
        finally:
            await sink.aclose()
    asyncio.run(scenario())
    assert not capsys.readouterr().err


@pytest.mark.parametrize("invalid", [
    {"stdout": "OUTPUT_SENTINEL"}, {"command": object()}, {"name": {"host": "SECRET"}},
    *({key: "RETIRED_SECRET"} for key in ("local_path", "remote_path", "protocol", "recursive", "overwrite")),
])
def test_A2_invalid_values_never_reach_either_output(tmp_path, invalid):
    async def scenario():
        stream = Stream()
        sink = sink_for(tmp_path, stream, "both")
        try:
            with pytest.raises(AuditUnavailable):
                await sink.append(record("started", invalid))
            assert stream.getvalue() == "" and not sink.path.exists()
        finally:
            await sink.aclose()
    asyncio.run(scenario())

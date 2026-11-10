"""OperationRunner audits once and preserves side-effect results."""

import asyncio
import pytest

pytestmark = pytest.mark.async_runtime

from ssh_mcp_server.operations import OperationOutcome, OperationRunner


class Sink:
    def __init__(self):
        self.available = True
        self.events = []
        self.fail_event = None

    async def append(self, event):
        if getattr(event, "event", None) == self.fail_event:
            self.available = False
            raise OSError("secret")
        self.events.append(event)

    async def aclose(self):
        self.available = False


def test_started_failure_skips_callback_and_finish_failure_preserves_result():
    async def scenario():
        sink = Sink()
        runner = OperationRunner(sink)
        calls = []
        sink.fail_event = "started"
        result = await runner.run("list_nodes", "list", {}, lambda ctx: calls.append(ctx))
        assert result.error.code == "AUDIT_UNAVAILABLE"
        assert not calls

        sink.available = True
        sink.fail_event = "finished"
        async def callback(ctx):
            calls.append(ctx.operation_id)
            return OperationOutcome(data={"count": 3})
        result = await runner.run("list_nodes", "list", {}, callback)
        assert result.ok and result.data == {"count": 3}
        assert result.audit_warning
        assert len(calls) == 1
        refused = await runner.run("list_nodes", "list", {}, callback)
        assert refused.error.code == "AUDIT_UNAVAILABLE"
        assert len(calls) == 1
    asyncio.run(scenario())


def test_invalid_argument_is_finished_and_fixed():
    async def scenario():
        sink = Sink()
        runner = OperationRunner(sink)
        async def callback(ctx):
            from ssh_mcp_server.errors import OperationError
            raise OperationError("INVALID_ARGUMENT")
        result = await runner.run("list_nodes", "list", {}, callback)
        assert not result.ok and result.error.code == "INVALID_ARGUMENT"
        assert [event.event for event in sink.events] == ["started", "finished"]
    asyncio.run(scenario())


@pytest.mark.parametrize("code", [None, "REMOTE_IO_FAILED"])
def test_finished_failure_retains_actual_partial_data_without_retry(tmp_path, monkeypatch, capsys, code):
    import json
    from ssh_mcp_server.audit import JsonlAuditSink, Redactor
    async def scenario():
        sink = JsonlAuditSink(tmp_path / "results.jsonl", 100000, 1, Redactor(("SECRET",), (r"pass=\w+",)))
        await sink.start()
        runner = OperationRunner(sink)
        calls = []
        original = sink._sanitize
        def sanitize(event):
            if event.event == "finished":
                raise OSError("SECRET DIAGNOSTIC_SENTINEL")
            return original(event)
        monkeypatch.setattr(sink, "_sanitize", sanitize)
        async def callback(ctx):
            calls.append("raw SECRET pass=abc")
            return OperationOutcome(data={"stdout": "SECRET", "stderr": "file content", "partial": True}, error_code=code)
        result = await runner.run("test", "synthetic", {"command": "raw SECRET pass=abc"}, callback, node_name="SECRET")
        assert result.ok == (code is None)
        assert result.audit_warning
        assert result.data == {"stdout": "SECRET", "stderr": "file content", "partial": True}
        if code:
            assert result.error.code == code
        refused = await runner.run("test", "synthetic", {}, callback)
        assert refused.error.code == "AUDIT_UNAVAILABLE"
        assert calls == ["raw SECRET pass=abc"]
        assert not runner._active
        log = sink.path.read_text(encoding="utf-8")
        assert "SECRET" not in log and "file content" not in log and "stdout" not in log
        row = json.loads(log.splitlines()[-1])
        assert row["inputs"]["command"] == "raw [REDACTED] [REDACTED]"
        await sink.aclose()
    asyncio.run(scenario())
    assert "DIAGNOSTIC_SENTINEL" not in capsys.readouterr().err


def test_concurrent_started_calls_finish_but_new_calls_are_refused(tmp_path, monkeypatch):
    import json
    from ssh_mcp_server.audit import JsonlAuditSink, Redactor
    async def scenario():
        sink = JsonlAuditSink(tmp_path / "race.jsonl", 100000, 1, Redactor((), ()))
        await sink.start()
        runner = OperationRunner(sink)
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []
        async def first(ctx):
            calls.append("A")
            entered.set()
            await release.wait()
            return OperationOutcome(data="A actual")
        task = asyncio.create_task(runner.run("A", "synthetic", {}, first))
        await entered.wait()
        original = sink._sanitize
        def fail_b(event):
            if event.event == "finished" and event.tool == "B":
                raise OSError("diagnostic")
            return original(event)
        monkeypatch.setattr(sink, "_sanitize", fail_b)
        async def second(ctx):
            calls.append("B")
            return OperationOutcome(data="B actual")
        result_b = await runner.run("B", "synthetic", {}, second)
        assert result_b.ok and result_b.audit_warning
        result_c = await runner.run("C", "synthetic", {}, second)
        assert result_c.error.code == "AUDIT_UNAVAILABLE"
        release.set()
        result_a = await task
        assert result_a.ok and result_a.data == "A actual" and not result_a.audit_warning
        assert calls == ["A", "B"] and not sink.available and not runner._active
        rows = [json.loads(line) for line in sink.path.read_text(encoding="utf-8").splitlines()]
        assert [row["event"] for row in rows if row.get("tool") == "A"] == ["started", "finished"]
        await sink.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("mode,code", [("client", "EXECUTION_FAILED"), ("shutdown", "SERVICE_STOPPING"), ("timeout", "OPERATION_TIMEOUT")])
def test_cancellation_timeout_cleanup_and_finished_once(mode, code):
    import time
    async def scenario():
        sink = Sink()
        runner = OperationRunner(sink)
        entered = asyncio.Event()
        cleaned = []
        contexts = []
        async def cleanup():
            await asyncio.sleep(0)
            cleaned.append(True)
        async def callback(ctx):
            contexts.append(ctx)
            ctx.cleanup.push_async_callback(cleanup)
            entered.set()
            await asyncio.Event().wait()
        task = asyncio.create_task(runner.run("test", "synthetic", {}, callback, timeout_s=0.01 if mode == "timeout" else None))
        await entered.wait()
        if mode == "client":
            task.cancel()
        elif mode == "shutdown":
            await runner.aclose(time.monotonic())
        if mode == "timeout":
            result = await task
            assert result.error.code == code
            assert contexts[0].remaining_s() == 0
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
        assert cleaned == [True] and contexts[0].terminal
        assert [event.event for event in sink.events] == ["started", "finished"]
        assert sink.events[-1].error_code == code
        assert not runner._active
        if mode == "shutdown":
            refused = await runner.run("test", "synthetic", {}, callback)
            assert refused.error.code == "SERVICE_STOPPING"
    asyncio.run(scenario())


def test_cleanup_failure_preserves_actual_outcome(capsys):
    async def scenario():
        sink = Sink()
        runner = OperationRunner(sink)
        async def callback(ctx):
            def broken():
                raise OSError("DIAGNOSTIC_SENTINEL")
            ctx.cleanup.callback(broken)
            return OperationOutcome(data="actual")
        result = await runner.run("test", "synthetic", {}, callback)
        assert result.ok and result.data == "actual"
        assert sink.events[-1].success
    asyncio.run(scenario())
    assert "DIAGNOSTIC_SENTINEL" not in capsys.readouterr().err


def test_session_provider_injection_and_first_shared_shutdown_deadline():
    class Sessions:
        def __init__(self):
            self.deadlines = []
        def begin_stopping(self, deadline=None):
            self.deadlines.append(deadline)
    sessions = Sessions()
    runner = OperationRunner(Sink(), sessions=sessions)
    assert runner.sessions is sessions
    runner.begin_stopping()
    runner.begin_stopping(100.0)
    runner.begin_stopping(200.0)
    assert runner.shutdown_deadline == 100.0
    assert sessions.deadlines == [None, 100.0, 100.0]


@pytest.mark.parametrize("code", [None, "REMOTE_IO_FAILED"])
def test_transfer_counts_are_written_to_finished_audit(code):
    from ssh_mcp_server.operations import TransferCounts

    async def scenario():
        sink = Sink()
        runner = OperationRunner(sink)
        async def callback(ctx):
            return OperationOutcome(data={"actual": True}, error_code=code,
                                    partial=bool(code),
                                    transfer_counts=TransferCounts(2, 3, 41, 1))
        result = await runner.run("upload", "upload", {}, callback)
        assert result.ok == (code is None)
        started, finished = sink.events
        assert started.files_transferred is None
        assert (finished.files_transferred, finished.directories_created,
                finished.bytes_transferred, finished.skipped_links) == (2, 3, 41, 1)
        assert finished.partial == bool(code)
    asyncio.run(scenario())


@pytest.mark.parametrize("destination,endpoint", [
    ("file", "file"), ("console", "console"), ("both", "file"), ("both", "console"),
])
@pytest.mark.parametrize("phase", ["started", "finished"])
@pytest.mark.parametrize("code", [None, "REMOTE_IO_FAILED"])
@pytest.mark.parametrize("diagnostic_fault", ["closed", "encoding", "flush"])
def test_F1_real_destinations_preserve_outcome_and_stop_admission(
        tmp_path, monkeypatch, destination, endpoint, phase, code, diagnostic_fault):
    import io
    import sys
    from ssh_mcp_server.audit import JsonlAuditSink, Redactor
    from test_audit_console import Stream
    class BadDiagnostic(Stream):
        def write(self, text):
            if diagnostic_fault == "encoding":
                raise UnicodeEncodeError("ascii", text, 0, 1, "diagnostic")
            return super().write(text)
    broken = BadDiagnostic("flush" if diagnostic_fault == "flush" else None)
    if diagnostic_fault == "closed":
        broken.close()
    monkeypatch.setattr(sys, "stderr", broken)
    async def scenario():
        stream = Stream()
        sink = JsonlAuditSink(tmp_path / "ops.jsonl", 100000, 1, Redactor((), ()),
                              destination=destination, console_stream=stream)
        await sink.start()
        runner = OperationRunner(sink)
        calls = []
        original = getattr(sink, "_write_" + endpoint)
        def fail(line):
            raise BrokenPipeError("PRIVATE_DIAGNOSTIC")
        async def invoke(ctx):
            calls.append(ctx.operation_id)
            if phase == "finished":
                monkeypatch.setattr(sink, "_write_" + endpoint, fail)
            return OperationOutcome(data={"partial": True, "stdout": "ACTUAL_OUTPUT"}, error_code=code)
        try:
            if phase == "started":
                monkeypatch.setattr(sink, "_write_" + endpoint, fail)
            result = await runner.run("test", "synthetic", {}, invoke)
            if phase == "started":
                assert result.error.code == "AUDIT_UNAVAILABLE" and not calls
            else:
                assert result.ok == (code is None) and result.audit_warning
                assert result.data == {"partial": True, "stdout": "ACTUAL_OUTPUT"}
                assert len(calls) == 1
                if code:
                    assert result.error.code == code
            monkeypatch.setattr(sink, "_write_" + endpoint, original)
            refused = await runner.run("test", "synthetic", {}, invoke)
            assert refused.error.code == "AUDIT_UNAVAILABLE"
            assert len(calls) == (phase == "finished")
            assert not runner._active
        finally:
            await sink.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["file", "console"])
def test_F1_inflight_A_failed_B_queued_C(tmp_path, monkeypatch, fault):
    from ssh_mcp_server.audit import JsonlAuditSink, Redactor
    from test_audit_console import Stream
    import threading
    async def scenario():
        sink = JsonlAuditSink(tmp_path / "race.jsonl", 100000, 1, Redactor((), ()),
                              destination="both", console_stream=Stream())
        await sink.start()
        runner = OperationRunner(sink)
        a_entered, b_entered = asyncio.Event(), asyncio.Event()
        release_a, release_b = asyncio.Event(), threading.Event()
        calls = []
        loop = asyncio.get_running_loop()
        async def a(ctx):
            calls.append("A")
            a_entered.set()
            await release_a.wait()
            return OperationOutcome(data="A actual")
        async def b(ctx):
            calls.append("B")
            return OperationOutcome(data="B actual")
        task_a = asyncio.create_task(runner.run("A", "synthetic", {}, a))
        task_b = task_c = None
        original = getattr(sink, "_write_" + fault)
        def failed(line):
            if '"tool":"B"' in (line.decode() if isinstance(line, bytes) else line):
                loop.call_soon_threadsafe(b_entered.set)
                if not release_b.wait(5):
                    raise TimeoutError("watchdog")
                raise OSError("PRIVATE_DIAGNOSTIC")
            return original(line)
        try:
            await asyncio.wait_for(a_entered.wait(), 2)
            monkeypatch.setattr(sink, "_write_" + fault, failed)
            task_b = asyncio.create_task(runner.run("B", "synthetic", {}, b))
            await asyncio.wait_for(b_entered.wait(), 2)
            task_c = asyncio.create_task(runner.run("C", "synthetic", {}, b))
            await asyncio.sleep(0)
            release_b.set()
            result_b, result_c = await asyncio.wait_for(asyncio.gather(task_b, task_c), 3)
            assert result_b.error.code == result_c.error.code == "AUDIT_UNAVAILABLE"
            release_a.set()
            result_a = await asyncio.wait_for(task_a, 3)
            assert result_a.ok and result_a.data == "A actual"
            assert calls == ["A"] and not sink.available
        finally:
            release_b.set()
            release_a.set()
            await asyncio.wait_for(asyncio.gather(*(task for task in (task_a, task_b, task_c)
                                                  if task is not None), return_exceptions=True), 3)
            await sink.aclose()
    asyncio.run(scenario())


def test_F1_cancel_during_started_never_invokes_after_io_settles(tmp_path):
    import threading
    from ssh_mcp_server.audit import JsonlAuditSink, Redactor
    from test_audit_console import Stream
    async def scenario():
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        class Slow(Stream):
            def write(self, text):
                if '"event":"started"' in text:
                    loop.call_soon_threadsafe(entered.set)
                    if not release.wait(5):
                        raise TimeoutError("watchdog")
                return super().write(text)
        stream = Slow()
        sink = JsonlAuditSink(tmp_path / "audit.jsonl", 100000, 1, Redactor((), ()),
                              destination="console", console_stream=stream)
        await sink.start()
        runner = OperationRunner(sink)
        calls = []
        async def invoke(ctx):
            calls.append(True)
            return OperationOutcome(data="must not execute")
        task = asyncio.create_task(runner.run("test", "synthetic", {}, invoke))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and not calls
        finally:
            release.set()
            results = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
            await sink.aclose()
        assert isinstance(results[0], asyncio.CancelledError)
        assert not calls and not runner._active
        import json
        rows = [json.loads(line) for line in stream.getvalue().splitlines()]
        assert [row["event"] for row in rows] == ["service_started", "started", "finished"]
        assert rows[-1]["error_code"] == "EXECUTION_FAILED"
    asyncio.run(scenario())

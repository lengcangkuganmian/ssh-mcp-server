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

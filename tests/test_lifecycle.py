"""Startup rejection and normal/abnormal lifecycle resource ownership."""

import asyncio
from dataclasses import replace
import logging
from pathlib import Path
import socket

import pytest

from ssh_mcp_server import app
from ssh_mcp_server.errors import StartupError

pytestmark = pytest.mark.async_runtime


@pytest.mark.parametrize("token", ["", "has space", "中文", "abc\tdef", "a=b", " token", "token "])
def test_invalid_token_prevents_audit_and_listener(load, monkeypatch, token):
    snapshot = replace(load({"groups": []}), bearer_token=token)
    def fail(*args, **kwargs):
        raise AssertionError("resources must not be constructed")
    monkeypatch.setattr(app, "_Server", fail)
    monkeypatch.setattr(app, "JsonlAuditSink", fail)
    async def scenario():
        with pytest.raises(StartupError) as error:
            await app.serve(snapshot)
        assert error.value.code == "TOKEN_INVALID"
    asyncio.run(scenario())


def test_bad_redaction_regex_prevents_audit_and_listener(load, monkeypatch):
    snapshot = load({"groups": []})
    snapshot = replace(snapshot, logging=replace(snapshot.logging, redact_patterns=("DIAGNOSTIC_SENTINEL[",)))
    monkeypatch.setattr(app, "_Server", lambda *args: pytest.fail("listener constructed"))
    async def scenario():
        with pytest.raises(StartupError) as error:
            await app.serve(snapshot)
        assert error.value.code == "REGEX_INVALID"
        assert "DIAGNOSTIC_SENTINEL" not in str(error.value)
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["mkdir", "open", "write", "flush"])
def test_audit_startup_io_failure_rejects_before_listener(load, monkeypatch, capsys, phase):
    snapshot = load({"groups": []})
    original_open = Path.open
    sinks = []
    original_sink = app.JsonlAuditSink
    class ObservedSink(original_sink):
        def __init__(self, *args):
            super().__init__(*args)
            sinks.append(self)
    monkeypatch.setattr(app, "JsonlAuditSink", ObservedSink)
    monkeypatch.setattr(app, "_Server", lambda *args: pytest.fail("listener constructed"))
    def failure(*args, **kwargs):
        raise OSError("DIAGNOSTIC_SENTINEL")
    class Broken:
        def __init__(self, wrapped):
            self.wrapped = wrapped
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.wrapped.close()
        def write(self, data):
            if phase == "write":
                failure()
            return self.wrapped.write(data)
        def flush(self):
            failure()
    if phase == "mkdir":
        monkeypatch.setattr(Path, "mkdir", failure)
    else:
        def opened(self, mode="r", *args, **kwargs):
            if self == snapshot.logging.path and mode == "ab":
                if phase == "open":
                    failure()
                return Broken(original_open(self, mode, *args, **kwargs))
            return original_open(self, mode, *args, **kwargs)
        monkeypatch.setattr(Path, "open", opened)
    async def scenario():
        with pytest.raises(StartupError) as error:
            await app.serve(snapshot)
        assert error.value.code == "AUDIT_STARTUP_FAILED"
        assert sinks[0]._closed and not sinks[0].available
    asyncio.run(scenario())
    assert "DIAGNOSTIC_SENTINEL" not in capsys.readouterr().err


@pytest.mark.parametrize("exception", [RuntimeError("DIAGNOSTIC_SENTINEL"), SystemExit(1)])
def test_service_finally_closes_audit_on_server_failure(load, monkeypatch, exception):
    snapshots = []
    class FailedServer:
        def __init__(self, config, runner):
            self.runner = runner
            self.started = False
            snapshots.append(runner.sink)
        async def serve(self):
            raise exception
    monkeypatch.setattr(app, "_Server", FailedServer)
    async def scenario():
        with pytest.raises(StartupError if isinstance(exception, SystemExit) else RuntimeError):
            await app.serve(load({"groups": []}))
        assert snapshots[0]._closed
        snapshots[0].path.rename(snapshots[0].path.with_suffix(".closed"))
    asyncio.run(scenario())


def test_safe_logging_discards_payload_exception_and_restores_handlers(capsys):
    root = logging.getLogger()
    child = logging.getLogger("mcp.shared.session")
    old = (root.handlers[:], root.level, child.handlers[:], child.level, child.propagate)
    class Explosive:
        def __str__(self):
            raise AssertionError("getMessage must never be called")
    handler = logging.StreamHandler()
    child.addHandler(handler)
    with app._safe_logging():
        logging.warning(Explosive())
        try:
            raise ValueError("DIAGNOSTIC_SENTINEL")
        except ValueError:
            child.exception("DIAGNOSTIC_SENTINEL", extra={"secret": "DIAGNOSTIC_SENTINEL"})
        assert child.handlers == []
    assert root.handlers == old[0] and root.level == old[1]
    assert child.handlers == old[2] + [handler]
    assert (child.level, child.propagate) == old[3:]
    child.removeHandler(handler)
    assert "DIAGNOSTIC_SENTINEL" not in capsys.readouterr().err


@pytest.mark.http_integration
def test_cancelled_serve_releases_listener_audit_and_sdk(http_service):
    async def scenario():
        async with http_service() as runtime:
            runtime.task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await runtime.task
            assert not runtime.sink.available and not runtime.runner._active
            runtime.sink.path.rename(runtime.sink.path.with_suffix(".closed"))
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", runtime.snapshot.http.port))
    # Context finalizer observes the intentional cancellation too.
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scenario())


@pytest.mark.http_integration
def test_bind_failure_closes_manager_and_audit(load, monkeypatch):
    sinks = []
    original = app.JsonlAuditSink
    class ObservedSink(original):
        def __init__(self, *args):
            super().__init__(*args)
            sinks.append(self)
    monkeypatch.setattr(app, "JsonlAuditSink", ObservedSink)
    async def scenario():
        snapshot = load({"groups": []})
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            snapshot = replace(snapshot, http=replace(snapshot.http, port=busy.getsockname()[1]))
            with pytest.raises(StartupError) as error:
                await app.serve(snapshot)
            assert error.value.code == "HTTP_STARTUP_FAILED"
        assert sinks[0]._closed
        assert asyncio.all_tasks() == {asyncio.current_task()}
        sinks[0].path.rename(sinks[0].path.with_suffix(".closed"))
    asyncio.run(scenario())


@pytest.mark.http_integration
def test_cancel_during_bind_closes_started_sdk_lifespan(load, monkeypatch):
    async def scenario():
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()
        async def blocked_bind(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(loop, "create_server", blocked_bind)
        task = asyncio.create_task(app.serve(load({"groups": []})))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert asyncio.all_tasks() == {asyncio.current_task()}
    asyncio.run(scenario())


@pytest.mark.http_integration
def test_sdk_manager_startup_failure_closes_audit_before_listen(load, monkeypatch):
    from contextlib import asynccontextmanager
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    @asynccontextmanager
    async def fail(self):
        raise OSError("DIAGNOSTIC_SENTINEL")
        yield
    # Keep SDK assembly real; only inject its lifespan entry failure.
    monkeypatch.setattr(StreamableHTTPSessionManager, "run", fail)
    async def scenario():
        snapshot = load({"groups": []})
        with pytest.raises(StartupError) as error:
            await app.serve(snapshot)
        assert error.value.code == "HTTP_STARTUP_FAILED"
        assert asyncio.all_tasks() == {asyncio.current_task()}
        snapshot.logging.path.rename(snapshot.logging.path.with_suffix(".closed"))
    asyncio.run(scenario())


@pytest.mark.http_integration
def test_shutdown_finishes_admitted_calls_before_audit_close(http_service):
    import json
    async def scenario():
        async with http_service() as runtime:
            entered = asyncio.Event()
            cleaned = []
            async def callback(ctx):
                ctx.cleanup.callback(lambda: cleaned.append(True))
                entered.set()
                await asyncio.Event().wait()
            task = asyncio.create_task(runtime.runner.run("test", "synthetic", {}, callback))
            await entered.wait()
            runtime.server.should_exit = True
            await asyncio.wait_for(asyncio.shield(runtime.task), 3)
            with pytest.raises(asyncio.CancelledError):
                await task
            assert cleaned == [True]
            rows = [json.loads(line) for line in runtime.sink.path.read_text(encoding="utf-8").splitlines()]
            assert rows[-1]["event"] == "finished"
            assert rows[-1]["error_code"] == "SERVICE_STOPPING"
            assert not runtime.sink.available and not runtime.runner._active
    asyncio.run(scenario())

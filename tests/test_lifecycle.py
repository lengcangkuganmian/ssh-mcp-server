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
    snapshot = load({"groups": [], "logging": {"path": "audit/operations.jsonl"}})
    original_open = Path.open
    original_mkdir = Path.mkdir
    sinks = []
    original_sink = app.JsonlAuditSink
    class ObservedSink(original_sink):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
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
        def mkdir(self, *args, **kwargs):
            if self == snapshot.logging.path.parent:
                failure()
            return original_mkdir(self, *args, **kwargs)
        monkeypatch.setattr(Path, "mkdir", mkdir)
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
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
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


@pytest.mark.parametrize("target", ["state", "lock", "backup"])
def test_L1_state_and_log_path_conflicts_prevent_all_resources(load, monkeypatch, target):
    snapshot = load({"groups": []})
    state = snapshot.state.known_hosts
    path = state if target == "state" else state.with_name(state.name + ".lock")
    if target == "backup":
        snapshot = replace(snapshot, state=replace(snapshot.state,
            known_hosts=snapshot.logging.path.with_name(snapshot.logging.path.name + ".1")))
    else:
        snapshot = replace(snapshot, logging=replace(snapshot.logging, path=path))
    monkeypatch.setattr(app, "JsonlAuditSink", lambda *args: pytest.fail("audit constructed"))
    async def scenario():
        with pytest.raises(StartupError) as error:
            await app.serve(snapshot)
        assert error.value.code == "HOST_KEY_STATE_STARTUP_FAILED"
    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["locked", "malformed"])
def test_L1_state_failure_precedes_audit_and_releases_lock(load, monkeypatch, fault):
    from ssh_mcp_server.known_hosts import HostKeyStore
    snapshot = load({"groups": []})
    monkeypatch.setattr(app, "JsonlAuditSink", lambda *args: pytest.fail("audit constructed"))
    async def scenario():
        first = HostKeyStore(snapshot.state.known_hosts)
        if fault == "locked":
            await first.start()
        else:
            snapshot.state.known_hosts.parent.mkdir(parents=True, exist_ok=True)
            snapshot.state.known_hosts.write_bytes(b"{DIAGNOSTIC_SENTINEL")
        try:
            with pytest.raises(StartupError) as error:
                await app.serve(snapshot)
            assert error.value.code == ("HOST_KEY_STATE_LOCKED" if fault == "locked" else "HOST_KEY_STATE_STARTUP_FAILED")
            assert "DIAGNOSTIC_SENTINEL" not in str(error.value)
        finally:
            await first.aclose()
        if fault == "malformed":
            snapshot.state.known_hosts.unlink()
        reopened = HostKeyStore(snapshot.state.known_hosts)
        await reopened.start()
        await reopened.aclose()
    asyncio.run(scenario())


def test_L1_key_import_failure_closes_audit_then_unlocks_state(load, keys, monkeypatch):
    from ssh_mcp_server import ssh
    from ssh_mcp_server.known_hosts import HostKeyStore
    snapshot = load({"groups": [{"name": "group", "nodes": [{
        "name": "node", "host": "test.example.invalid", "username": "TEST_ONLY_USER",
        "private_key": str(keys[0]),
    }]}]})
    sinks = []
    original = app.JsonlAuditSink
    class ObservedSink(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            sinks.append(self)
    def fail(*args, **kwargs):
        raise OSError("DIAGNOSTIC_SENTINEL")
    monkeypatch.setattr(app, "JsonlAuditSink", ObservedSink)
    monkeypatch.setattr(ssh.asyncssh, "import_private_key", fail)
    monkeypatch.setattr(app, "_Server", lambda *args: pytest.fail("listener constructed"))
    async def scenario():
        with pytest.raises(StartupError) as error:
            await app.serve(snapshot)
        assert error.value.code == "KEY_LOAD_FAILED"
        assert sinks[0]._closed
        store = HostKeyStore(snapshot.state.known_hosts)
        await store.start()
        await store.aclose()
        assert asyncio.all_tasks() == {asyncio.current_task()}
    asyncio.run(scenario())


def test_L2_E2_reverse_cleanup_keeps_safe_logging_until_state_unlock(load, monkeypatch, capsys):
    events = []
    root_handlers = logging.getLogger().handlers[:]
    class Store:
        def __init__(self, path):
            pass
        async def start(self):
            events.append("state.start")
        async def aclose(self):
            logging.getLogger("asyncssh.child").warning("DIAGNOSTIC_SENTINEL")
            events.append("state.close")
            assert logging.getLogger().handlers != root_handlers
    class Sink:
        available = True
        def __init__(self, *args, **kwargs):
            pass
        async def start(self):
            events.append("audit.start")
        async def aclose(self):
            events.append("audit.close")
    class Sessions:
        revisions = {}
        def __init__(self, *args):
            pass
        async def start(self):
            events.append("sessions.start")
        def begin_stopping(self, deadline=None):
            self.deadline = deadline
        async def aclose(self, deadline):
            assert deadline == self.deadline
            events.append("sessions.close")
            logging.getLogger("asyncssh.child").error("DIAGNOSTIC_SENTINEL")
    class Server:
        started = True
        def __init__(self, config, runner):
            assert isinstance(runner.sessions, Sessions)
        async def serve(self):
            events.append("http")
    monkeypatch.setattr(app, "HostKeyStore", Store)
    monkeypatch.setattr(app, "JsonlAuditSink", Sink)
    monkeypatch.setattr(app, "SessionManager", Sessions)
    monkeypatch.setattr(app, "_Server", Server)
    asyncio.run(app.serve(load({"groups": []})))
    assert events == ["state.start", "audit.start", "sessions.start", "http",
                      "sessions.close", "audit.close", "state.close"]
    assert logging.getLogger().handlers == root_handlers
    assert "DIAGNOSTIC_SENTINEL" not in capsys.readouterr().err


@pytest.mark.http_integration
def test_F1_http_only_still_forbids_ssh():
    import asyncssh
    with pytest.raises(AssertionError):
        asyncssh.connect("127.0.0.1", 22, config=None)
    with pytest.raises(AssertionError):
        asyncssh.listen("127.0.0.1", 0, config=None)


def test_F1_async_runtime_forbids_ssh_and_loop_bypasses():
    import asyncssh
    with pytest.raises(AssertionError):
        asyncssh.connect("127.0.0.1", 22, config=None)
    async def scenario():
        loop = asyncio.get_running_loop()
        with pytest.raises(AssertionError):
            await loop.create_connection(asyncio.Protocol, "127.0.0.1", 22)
        with pytest.raises(AssertionError):
            await loop.create_server(asyncio.Protocol, "127.0.0.1", 0)
    asyncio.run(scenario())


@pytest.mark.parametrize("destination,endpoint", [
    ("file", "file"), ("console", "console"), ("both", "file"), ("both", "console"),
])
@pytest.mark.parametrize("phase", ["write", "flush"])
def test_L1_selected_startup_failure_closes_sink_unlocks_state(
        load, monkeypatch, destination, endpoint, phase):
    import io
    import sys
    from ssh_mcp_server.known_hosts import HostKeyStore
    from test_audit_console import Stream
    snapshot = load({"groups": [], "logging": {"destination": destination}})
    stream = Stream()
    monkeypatch.setattr(sys, "stdout", stream)
    diagnostic = io.StringIO()
    diagnostic.close()
    monkeypatch.setattr(sys, "stderr", diagnostic)
    sinks = []
    original = app.JsonlAuditSink
    class Observed(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            sinks.append(self)
    monkeypatch.setattr(app, "JsonlAuditSink", Observed)
    def failure(*args):
        raise OSError("PRIVATE_DIAGNOSTIC")
    if endpoint == "console":
        stream.fault = OSError("PRIVATE_DIAGNOSTIC") if phase == "write" else "flush"
    else:
        # File write/flush faults are already exercised at actual file handles
        # above; here the real coordinator/lifecycle checks every selected end.
        monkeypatch.setattr(Observed, "_write_file", failure)
    monkeypatch.setattr(app, "_Server", lambda *args: pytest.fail("listener constructed"))
    async def scenario():
        with pytest.raises(StartupError) as error:
            await app.serve(snapshot)
        assert error.value.code == "AUDIT_STARTUP_FAILED"
        assert sinks[0]._closed and not sinks[0].available
        assert not stream.closed
        store = HostKeyStore(snapshot.state.known_hosts)
        try:
            await store.start()
        finally:
            await store.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("destination", ["file", "console", "both"])
@pytest.mark.parametrize("target", ["state", "lock", "backup"])
def test_C1_L1_path_collision_only_selected_files(load, monkeypatch, destination, target):
    import io
    import sys
    snapshot = load({"groups": [], "logging": {"destination": destination}})
    state = snapshot.state.known_hosts
    if target == "backup":
        snapshot = replace(snapshot, state=replace(snapshot.state,
            known_hosts=snapshot.logging.path.with_name(snapshot.logging.path.name + ".1")))
    else:
        snapshot = replace(snapshot, logging=replace(snapshot.logging,
            path=state if target == "state" else state.with_name(state.name + ".lock")))
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    class Server:
        started = True
        def __init__(self, config, runner):
            self.runner = runner
        async def serve(self):
            assert self.runner.sink.available
    monkeypatch.setattr(app, "_Server", Server)
    async def scenario():
        if destination == "console":
            await app.serve(snapshot)
            assert '"service_started"' in stream.getvalue() and not stream.closed
        else:
            with pytest.raises(StartupError) as error:
                await app.serve(snapshot)
            assert error.value.code == "HOST_KEY_STATE_STARTUP_FAILED"
    asyncio.run(scenario())


def test_L1_file_does_not_depend_on_stdout(load, monkeypatch):
    import sys
    monkeypatch.setattr(sys, "stdout", None)
    class Server:
        started = True
        def __init__(self, config, runner):
            assert runner.sink.available
        async def serve(self):
            pass
    monkeypatch.setattr(app, "_Server", Server)
    asyncio.run(app.serve(load({"groups": []})))


@pytest.mark.http_integration
@pytest.mark.parametrize("destination", ["console", "both"])
@pytest.mark.parametrize("phase", ["write", "flush"])
def test_L1_shutdown_waits_slow_console_before_unlock(http_service, monkeypatch, destination, phase):
    import json
    import sys
    import threading
    from ssh_mcp_server.known_hosts import HostKeyStore
    from ssh_mcp_server.operations import OperationOutcome
    from test_audit_console import Stream
    async def scenario():
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        class Slow(Stream):
            block = False
            def barrier(self):
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(5):
                    raise TimeoutError("watchdog")
            def write(self, text):
                if self.block and phase == "write":
                    self.barrier()
                return super().write(text)
            def flush(self):
                if self.block and phase == "flush":
                    self.barrier()
                return super().flush()
        stream = Slow()
        monkeypatch.setattr(sys, "stdout", stream)
        async with http_service(config={"groups": [], "logging": {"destination": destination}}) as runtime:
            async def invoke(ctx):
                stream.block = True  # block finished, after started and real result
                return OperationOutcome(data="actual")
            task = asyncio.create_task(runtime.runner.run("test", "synthetic", {}, invoke))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                runtime.server.should_exit = True
                # The existing shutdown budget expires while write/flush waits.
                await asyncio.sleep(0.35)
                assert not runtime.task.done() and not runtime.sink._closed
                store = HostKeyStore(runtime.snapshot.state.known_hosts)
                with pytest.raises(StartupError, match="HOST_KEY_STATE_LOCKED"):
                    await store.start()
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
                await asyncio.wait_for(asyncio.shield(runtime.task), 3)
            assert not runtime.runner._active and runtime.sink._closed and not stream.closed
            assert json.loads(stream.getvalue().splitlines()[-1])["event"] == "finished"
            store = HostKeyStore(runtime.snapshot.state.known_hosts)
            try:
                await store.start()
            finally:
                await store.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("destination", ["console", "both"])
def test_H1_logging_payload_never_enters_stdout_and_handlers_restore(tmp_path, monkeypatch, capsys, destination):
    import io
    import json
    import sys
    from ssh_mcp_server.audit import JsonlAuditSink, Redactor
    root = logging.getLogger()
    child = logging.getLogger("task009.existing.child")
    handler = logging.StreamHandler()
    child.addHandler(handler)
    previous = (root.handlers[:], root.level, child.handlers[:], child.level, child.propagate)
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    async def scenario():
        with app._safe_logging():
            sink = JsonlAuditSink(tmp_path / "audit.jsonl", 100000, 1, Redactor((), ()),
                                  destination=destination)
            try:
                await sink.start()
                logging.warning("SECRET_MESSAGE %s", "SECRET_ARG", extra={"key": "SECRET_EXTRA"})
                try:
                    raise ValueError("SECRET_EXCEPTION")
                except ValueError:
                    child.exception("SECRET_MESSAGE %s", "SECRET_ARG", extra={"key": "SECRET_EXTRA"})
            finally:
                await sink.aclose()
    try:
        asyncio.run(scenario())
        assert previous == (root.handlers[:], root.level, child.handlers[:], child.level, child.propagate)
        rows = [json.loads(line) for line in stream.getvalue().splitlines()]
        assert len(rows) == 1 and rows[0]["event"] == "service_started"
        diagnostics = capsys.readouterr().err
        assert diagnostics == "服务运行期间发生内部事件。\n" * 2
        assert "SECRET" not in diagnostics and "SECRET" not in stream.getvalue()
    finally:
        child.removeHandler(handler)
        handler.close()

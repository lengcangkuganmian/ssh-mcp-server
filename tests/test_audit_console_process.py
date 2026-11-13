"""P1: actual Popen PIPE, private Win32 console, and Linux PTY boundaries.

Helpers use production sink/runner, never network or user configuration. Their
control/status files are test-only and stdout contains exclusively audit JSONL.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

import pytest

from conftest import ROOT, SUBPROCESS_ENV

_HELPER = r'''
import asyncio
import json
import os
from pathlib import Path
import sys
from ssh_mcp_server.audit import JsonlAuditSink, Redactor
from ssh_mcp_server.operations import OperationOutcome, OperationRunner

mode, directory, destination = sys.argv[1:]
root = Path(directory)
def status(name, value):
    target = root / (name + ".json")
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(target)
def gate():
    if not sys.stdin.readline():
        raise RuntimeError("test control closed")

async def main():
    stream = sys.stdout
    console_handle = None
    if mode == "winconsole":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
            wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
            wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        console_handle = kernel.CreateFileW("CONOUT$", 0xC0000000, 3, None, 3, 0, None)
        if console_handle == wintypes.HANDLE(-1).value:
            status("skip", {"reason": "CONOUT$ unavailable", "error": ctypes.get_last_error()})
            return
        try:
            stream = open("CONOUT$", "w", encoding="utf-8", errors="strict")
        except OSError:
            kernel.CloseHandle(console_handle)
            status("skip", {"reason": "private console text stream unavailable"})
            return
    sink = JsonlAuditSink(root / "audit.jsonl", 10**8, 1, Redactor(("SECRET",), ()),
                          destination=destination, console_stream=stream)
    runner = OperationRunner(sink)
    calls = []
    try:
        await sink.start()
        status("ready", {"encoding": stream.encoding, "isatty": stream.isatty(),
                         "line_buffering": stream.line_buffering})
        gate()
        async def invoke(ctx):
            calls.append(ctx.operation_id)
            if mode == "finished":
                status("invoked", True)
                gate()
            return OperationOutcome(data={"stdout": "ACTUAL_OUTPUT", "partial": True})
        command = "中文 😀 SECRET" if mode in ("encoding", "utf8") else "ASCII SECRET"
        if mode == "winconsole":
            command = "控制台"
        if mode == "bulk":
            command = "中文 SECRET " + "x" * (4 * 1024 * 1024)
            status("writing", True)
        if mode == "concurrent":
            results = await asyncio.gather(*(runner.run("execute_command", "execute", {
                "command": '中文 😀 SECRET "\r\n' + "x" * 16000}, invoke) for _ in range(50)))
            status("result", {"ok": all(item.ok for item in results),
                              "ids": [item.operation_id for item in results], "calls": len(calls)})
            return
        result = await runner.run("execute_command", "execute", {"command": command}, invoke)
        next_result = await runner.run("list_nodes", "list", {}, invoke)
        report = {"result": result.model_dump(), "next": next_result.model_dump(),
                  "calls": len(calls), "healthy": sink.available}
        if mode == "winconsole":
            import ctypes
            from ctypes import wintypes
            class Coord(ctypes.Structure):
                _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]
            class Rect(ctypes.Structure):
                _fields_ = [("Left", wintypes.SHORT), ("Top", wintypes.SHORT),
                            ("Right", wintypes.SHORT), ("Bottom", wintypes.SHORT)]
            class Info(ctypes.Structure):
                _fields_ = [("size", Coord), ("cursor", Coord), ("attributes", wintypes.WORD),
                            ("window", Rect), ("maximum", Coord)]
            kernel.GetConsoleScreenBufferInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Info)]
            kernel.ReadConsoleOutputCharacterW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR,
                wintypes.DWORD, Coord, ctypes.POINTER(wintypes.DWORD)]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            info = Info()
            if not kernel.GetConsoleScreenBufferInfo(console_handle, ctypes.byref(info)):
                status("skip", {"reason": "GetConsoleScreenBufferInfo unavailable",
                                "error": ctypes.get_last_error()})
                return
            count = min(info.size.X * info.size.Y, 16000)
            buffer = ctypes.create_unicode_buffer(count + 1)
            read = wintypes.DWORD()
            if not kernel.ReadConsoleOutputCharacterW(console_handle, buffer, count, Coord(0, 0), ctypes.byref(read)):
                status("skip", {"reason": "ReadConsoleOutputCharacterW unavailable",
                                "error": ctypes.get_last_error()})
                return
            report["visible_unicode"] = '"command":"控制台"' in buffer.value
            stream.close()
            refused = await runner.run("list_nodes", "list", {}, invoke)
            report["closed_rejected"] = refused.error.code == "AUDIT_UNAVAILABLE"
        status("result", report)
    finally:
        await sink.aclose()
        status("closed", {"closed": sink._closed, "active": len(runner._active),
                          "borrowed_closed": stream.closed})
        if mode == "winconsole":
            if not stream.closed:
                stream.close()
            kernel.CloseHandle(console_handle)

try:
    asyncio.run(main())
except BaseException as error:
    import traceback
    status("helper_error", {"type": type(error).__name__, "traceback": traceback.format_exc()})
    os._exit(3)
# Avoid an interpreter-level retry of a deliberately broken borrowed stdout.
# Production I/O and aclose have already settled; this is only test harness exit.
os._exit(0)
'''


def await_status(directory, name, process, timeout=12):
    deadline = time.monotonic() + timeout
    path = directory / (name + ".json")
    while time.monotonic() < deadline:
        try:
            if path.exists():
                return json.loads(path.read_text(encoding="utf-8"))
            skip = directory / "skip.json"
            if skip.exists():
                pytest.skip(json.loads(skip.read_text(encoding="utf-8"))["reason"])
        except (OSError, json.JSONDecodeError):
            # Windows can briefly deny reads while the helper publishes status.
            # Keep the original finite watchdog and do not mistake a partial
            # status record for a product audit failure.
            time.sleep(0.01)
            continue
        if process.poll() is not None:
            pytest.fail(f"helper exited {process.returncode} before {name}")
        time.sleep(0.01)
    pytest.fail(f"watchdog waiting for {name}")


def allow(process):
    process.stdin.write(b"continue\n")
    process.stdin.flush()


@contextmanager
def child(tmp_path, mode, *, destination="console", encoding="utf-8:strict", stdout=subprocess.PIPE, flags=0):
    helper = tmp_path / "audit_helper.py"
    helper.write_text(_HELPER, encoding="utf-8")
    environment = {**SUBPROCESS_ENV, "PYTHONIOENCODING": encoding,
                   "PYTHONPATH": str(ROOT / "src")}
    process = subprocess.Popen([sys.executable, str(helper), mode, str(tmp_path), destination],
        stdin=subprocess.PIPE, stdout=stdout, stderr=subprocess.PIPE, cwd=tmp_path,
        env=environment, creationflags=flags)
    errors = []
    def consume_errors():
        errors.append(process.stderr.read())
    reader = threading.Thread(target=consume_errors, daemon=True)
    reader.start()
    watchdog = threading.Timer(25, lambda: process.kill() if process.poll() is None else None)
    watchdog.start()
    try:
        yield process
    finally:
        watchdog.cancel()
        watchdog.join(timeout=5)
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        process.stdin.close()
        if process.stdout is not None:
            process.stdout.close()
        reader.join(timeout=5)
        process.stderr.close()
        assert not reader.is_alive(), "stderr reader did not settle"
        assert b"Traceback" not in b"".join(errors)
        assert b"SECRET" not in b"".join(errors)


def read_line(process, timeout=10):
    values = queue.Queue()
    reader = threading.Thread(target=lambda: values.put(process.stdout.readline()), daemon=True)
    reader.start()
    try:
        value = values.get(timeout=timeout)
        assert value.endswith(b"\n"), (value, process.poll(), process.args)
        return json.loads(value.decode("utf-8"))
    finally:
        # Queue.put wakes the parent before the reader thread necessarily exits.
        # Observe that finite return before treating a live reader as blocked.
        reader.join(timeout=1)
        if reader.is_alive():
            process.kill()
            process.wait(timeout=5)
        reader.join(timeout=5)
        assert not reader.is_alive()


@pytest.mark.parametrize("destination", ["console", "both"])
def test_P1_pipe_utf8_flush_before_exit(tmp_path, destination):
    with child(tmp_path, "utf8", destination=destination) as process:
        ready = await_status(tmp_path, "ready", process)
        assert ready["encoding"].lower().replace("_", "-") == "utf-8"
        assert not ready["isatty"] and not ready["line_buffering"]
        assert read_line(process)["event"] == "service_started"
        assert process.poll() is None  # line reached parent while helper awaits stdin
        allow(process)
        rows = [read_line(process) for _ in range(4)]
        assert [row["event"] for row in rows] == ["started", "finished"] * 2
        assert rows[0]["inputs"]["command"] == "中文 😀 [REDACTED]"
        report = await_status(tmp_path, "result", process)
        assert report["result"]["ok"] and not report["result"]["audit_warning"]
        assert process.wait(timeout=10) == 0
        assert not await_status(tmp_path, "closed", process)["borrowed_closed"]
        if destination == "both":
            stored = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
            assert stored[1:] == rows
        else:
            assert not (tmp_path / "audit.jsonl").exists()


@pytest.mark.parametrize("phase", ["started", "finished"])
@pytest.mark.parametrize("destination", ["console", "both"])
def test_P1_real_pipe_disconnect_gates_operation(tmp_path, phase, destination):
    with child(tmp_path, phase, destination=destination) as process:
        await_status(tmp_path, "ready", process)
        assert read_line(process)["event"] == "service_started"
        if phase == "finished":
            allow(process)
            assert read_line(process)["event"] == "started"
            await_status(tmp_path, "invoked", process)
        process.stdout.close()  # close the sole read end; no reader remains
        allow(process)
        report = await_status(tmp_path, "result", process)
        assert not report["healthy"] and report["next"]["error"]["code"] == "AUDIT_UNAVAILABLE"
        if phase == "started":
            assert report["calls"] == 0 and report["result"]["error"]["code"] == "AUDIT_UNAVAILABLE"
        else:
            assert report["calls"] == 1 and report["result"]["ok"]
            assert report["result"]["audit_warning"]
            assert report["result"]["data"] == {"stdout": "ACTUAL_OUTPUT", "partial": True}
        assert process.wait(timeout=10) == 0
        if destination == "both":
            rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
            assert rows[-1]["event"] == phase


@pytest.mark.parametrize("encoding", ["ascii:strict", "ascii:replace"])
def test_P1_real_pipe_encoding_fails_without_replacement(tmp_path, encoding):
    with child(tmp_path, "encoding", encoding=encoding, destination="both") as process:
        assert await_status(tmp_path, "ready", process)["encoding"] == "ascii"
        assert read_line(process)["event"] == "service_started"
        allow(process)
        report = await_status(tmp_path, "result", process)
        assert report["calls"] == 0 and not report["healthy"]
        assert report["result"]["error"]["code"] == "AUDIT_UNAVAILABLE"
        assert process.wait(timeout=10) == 0
        assert process.stdout.read() == b""
        assert len((tmp_path / "audit.jsonl").read_bytes().splitlines()) == 1


def test_P1_real_pipe_finite_backpressure_settles_when_consumed(tmp_path):
    with child(tmp_path, "bulk") as process:
        await_status(tmp_path, "ready", process)
        read_line(process)
        allow(process)
        await_status(tmp_path, "writing", process)
        # A 4 MiB record exceeds the anonymous pipe buffer on supported systems.
        # Prove the finite observation window, then actively release backpressure.
        assert not (tmp_path / "result.json").exists()
        rows = [read_line(process) for _ in range(4)]
        report = await_status(tmp_path, "result", process)
        assert report["result"]["ok"] and report["calls"] == 2
        assert len(rows[0]["inputs"]["command"]) > 4 * 1024 * 1024
        assert "SECRET" not in rows[0]["inputs"]["command"]
        assert process.wait(timeout=10) == 0
        assert await_status(tmp_path, "closed", process)["active"] == 0


@pytest.mark.skipif(sys.platform != "win32", reason="requires private Win32 console")
def test_P1_private_windows_console_unicode_and_closed_handle(tmp_path):
    with child(tmp_path, "winconsole", stdout=subprocess.DEVNULL,
               flags=subprocess.CREATE_NEW_CONSOLE) as process:
        ready = await_status(tmp_path, "ready", process)
        assert ready["isatty"]
        allow(process)
        report = await_status(tmp_path, "result", process)
        assert report["result"]["ok"] and report["visible_unicode"]
        assert report["closed_rejected"]
        assert process.wait(timeout=10) == 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires actual Linux PTY; no Linux runner here")
def test_P1_linux_pty_unicode_flush_and_hangup(tmp_path):
    import pty
    import select
    master, slave = pty.openpty()
    try:
        with child(tmp_path, "started", stdout=slave) as process:
            os.close(slave)
            slave = None
            await_status(tmp_path, "ready", process)
            assert select.select([master], [], [], 10)[0], "PTY flush watchdog"
            line = b""
            while not line.endswith(b"\n"):
                assert select.select([master], [], [], 10)[0], "PTY read watchdog"
                line += os.read(master, 8192)
            assert json.loads(line.decode("utf-8"))["event"] == "service_started"
            os.close(master)
            master = None
            allow(process)
            report = await_status(tmp_path, "result", process)
            assert report["calls"] == 0 and report["result"]["error"]["code"] == "AUDIT_UNAVAILABLE"
            assert process.wait(timeout=10) == 0
    finally:
        if slave is not None:
            os.close(slave)
        if master is not None:
            os.close(master)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires actual Linux PTY; no Linux runner here")
def test_P1_linux_pty_utf8_real_output(tmp_path):
    import pty
    import select
    master, slave = pty.openpty()
    try:
        with child(tmp_path, "utf8", stdout=slave) as process:
            os.close(slave)
            slave = None
            ready = await_status(tmp_path, "ready", process)
            assert ready["isatty"]
            allow(process)
            data = b""
            while data.count(b"\n") < 5:
                assert select.select([master], [], [], 10)[0], "PTY read watchdog"
                data += os.read(master, 8192)
            rows = [json.loads(line.decode("utf-8")) for line in data.splitlines()]
            assert rows[1]["inputs"]["command"] == "中文 😀 [REDACTED]"
            assert await_status(tmp_path, "result", process)["result"]["ok"]
            assert process.wait(timeout=10) == 0
    finally:
        if slave is not None:
            os.close(slave)
        os.close(master)


@pytest.mark.parametrize("destination", ["console", "both"])
def test_P1_real_pipe_concurrent_long_rows(tmp_path, destination):
    with child(tmp_path, "concurrent", destination=destination) as process:
        await_status(tmp_path, "ready", process)
        first = read_line(process)
        allow(process)
        rows = [read_line(process) for _ in range(100)]
        report = await_status(tmp_path, "result", process)
        assert report["ok"] and report["calls"] == 50
        assert len(set(report["ids"])) == 50
        for identity in report["ids"]:
            pair = [row["event"] for row in rows if row["operation_id"] == identity]
            assert pair == ["started", "finished"]
        assert all("SECRET" not in row["inputs"]["command"] for row in rows)
        assert process.wait(timeout=10) == 0
        if destination == "both":
            stored = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
            assert stored == [first, *rows]


def test_pipe_reader_queue_publication_does_not_kill_live_helper(monkeypatch):
    """A delivered row may precede reader-thread termination by one schedule."""
    import io
    from types import SimpleNamespace
    gate = threading.Event()
    original_thread = threading.Thread
    killed = []
    class PublishingThread(original_thread):
        def run(self):
            super().run()
            assert gate.wait(3)
        def join(self, timeout=None):
            gate.set()
            return super().join(timeout)
    monkeypatch.setattr(threading, 'Thread', PublishingThread)
    process = SimpleNamespace(stdout=io.BytesIO(b'{"event":"started"}\n'),
        kill=lambda: killed.append(True), wait=lambda **kwargs: 0,
        poll=lambda: None, args=['TEST_ONLY_HELPER'])
    try:
        assert read_line(process) == {'event': 'started'}
        assert not killed
    finally:
        gate.set()

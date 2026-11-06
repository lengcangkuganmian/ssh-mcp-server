"""H1-H7: strict pins, real local IO, cancellation and OS writer exclusion."""

import asyncio
from dataclasses import FrozenInstanceError
import errno
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import anyio
import asyncssh
import pytest

from conftest import ROOT, SUBPROCESS_ENV
from ssh_mcp_server import known_hosts as kh
from ssh_mcp_server.errors import OperationError, StartupError
from ssh_mcp_server.known_hosts import (
    Endpoint, HostKeyPin, HostKeyStore, canonical_public_key,
)

pytestmark = pytest.mark.async_runtime


@pytest.fixture
def public_key(tmp_path):
    """Generate a test key and persist only its public half in the sandbox."""
    key = asyncssh.generate_private_key("ssh-ed25519")
    key.set_comment("TEST_ONLY_COMMENT")
    (tmp_path / "generated.pub").write_bytes(key.export_public_key("openssh"))
    return canonical_public_key(key)


def node(host, port=22, **extra):
    return SimpleNamespace(host=host, port=port, **extra)


def document(public_key, host="example.invalid", port=22):
    return {"version": 1, "pins": [{
        "host": host, "port": port, "public_key": public_key,
    }]}


def disk_pins(path):
    value = json.loads(path.read_bytes())
    assert value["version"] == 1
    return {
        Endpoint(record["host"], record["port"]): record["public_key"]
        for record in value["pins"]
    }


async def put(store, endpoint, key, *, deadline=None):
    async with store.endpoint_lock(endpoint):
        await store.commit(
            endpoint, key,
            deadline=time.monotonic() + 20 if deadline is None else deadline,
        )


class ThreadGate:
    """Coordinate an IO worker without timing guesses or sleeping threads."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.release = threading.Event()

    def wait(self):
        self.loop.call_soon_threadsafe(self.entered.set)
        if not self.release.wait(10):
            raise AssertionError("worker watchdog expired")

    async def reached(self):
        await asyncio.wait_for(self.entered.wait(), 10)


@pytest.mark.parametrize("host,expected", [
    ("192.0.2.1", "192.0.2.1"),
    ("2001:0DB8:0000:0000::0001", "2001:db8::1"),
    ("[2001:0DB8::0001]", "2001:db8::1"),
    ("[::FFFF:192.0.2.1]", "::ffff:192.0.2.1"),
    ("[fe80::0001%ETH0]", "fe80::1%ETH0"),
    ("LOCALHOST", "localhost"),
    ("EXAMPLE.Invalid.", "example.invalid."),
    ("BÜCHER.Example", "xn--bcher-kva.example"),
    ("EXAMPLE。INVALID。", "example.invalid."),
])
def test_h1_endpoint_normalization(host, expected):
    endpoint = Endpoint.from_node(node(host, 22022))
    assert endpoint.host == expected
    assert endpoint.port == 22022
    with pytest.raises(FrozenInstanceError):
        endpoint.port = 22
    assert expected not in repr(endpoint)


@pytest.mark.parametrize("host", [
    "", " example.invalid", "example.invalid ", "example\n.invalid",
    "[::1", "::1]", "[192.0.2.1]", "[no-ip]", "bad:host", "fe80::1%",
    "bad/name", "bad\\name", "bad\0name", ".", "example..invalid",
    "-example.invalid", "a" * 64 + ".invalid", "a." * 127 + "a",
])
def test_h1_invalid_host_is_not_silently_repaired(host):
    with pytest.raises((ValueError, UnicodeError)):
        Endpoint.from_node(node(host))


@pytest.mark.parametrize("port", [True, False, "22", 22.0, 0, -1, 65536])
def test_h1_strict_port(port):
    with pytest.raises(ValueError):
        Endpoint.from_node(node("example.invalid", port))


def test_h1_identity_aliases_ports_roots_and_scopes(monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("DNS lookup"))
    first = Endpoint.from_node(node("EXAMPLE.INVALID", name="a", username="one"))
    alias = Endpoint.from_node(node("example.invalid", name="b", username="two"))
    assert first == alias
    assert len({
        first, Endpoint.from_node(node("example.invalid", 2222)),
        Endpoint.from_node(node("example.invalid.")),
        Endpoint.from_node(node("127.0.0.1")),
        Endpoint.from_node(node("localhost")),
        Endpoint.from_node(node("fe80::1%one")),
        Endpoint.from_node(node("fe80::1%two")),
    }) == 7
    store = HostKeyStore(Path("unused"))
    assert store.endpoint_lock(first) is store.endpoint_lock(alias)
    assert store.endpoint_lock(first) is not store.endpoint_lock(Endpoint(first.host, 2222))


def test_h1_canonical_public_key_drops_comment_and_newline(public_key):
    assert len(public_key.split(" ")) == 2
    assert "TEST_ONLY_COMMENT" not in public_key
    assert "\n" not in public_key
    imported = asyncssh.import_public_key(public_key)
    assert canonical_public_key(imported) == public_key
    pin = HostKeyPin(Endpoint("example.invalid", 22), public_key)
    assert pin.public_key == public_key
    assert public_key not in repr(pin)
    with pytest.raises(FrozenInstanceError):
        pin.public_key = "changed"


@pytest.mark.parametrize("initial", [None, b"", b'{"version":1,"pins":[]}'])
def test_h2_empty_storage_and_parent_creation(tmp_path, initial):
    async def scenario():
        path = tmp_path / "new" / "known_hosts"
        if initial is not None:
            path.parent.mkdir()
            path.write_bytes(initial)
        store = HostKeyStore(path)
        await store.start()
        try:
            assert store.pin_for(Endpoint("example.invalid", 22)) is None
            assert path.exists() == (initial is not None)
            if initial is not None:
                assert path.read_bytes() == initial
            await store.start()
        finally:
            await store.aclose()
            await store.aclose()
        assert path.with_name(path.name + ".lock").read_bytes() == b"\0"
    asyncio.run(scenario())


def test_h2_load_valid_snapshot_and_different_ports(tmp_path, public_key):
    async def scenario():
        path = tmp_path / "known_hosts"
        value = document(public_key, "2001:db8::1", 22)
        value["pins"].append({"host": "2001:db8::1", "port": 2222, "public_key": public_key})
        data = json.dumps(value).encode()
        path.write_bytes(data)
        store = HostKeyStore(path)
        await store.start()
        try:
            for port in (22, 2222):
                endpoint = Endpoint("2001:db8::1", port)
                assert store.pin_for(endpoint) == HostKeyPin(endpoint, public_key)
            assert path.read_bytes() == data
        finally:
            await store.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("data", [
    b" ", b"\n\t", b"\xef\xbb\xbf{}", b"\xff", b'{"version":1,"pins":[',
    b"[]", b"null", b"1", b'{}',
    b'{"version":1,"version":1,"pins":[]}',
    b'{"version":true,"pins":[]}', b'{"version":1.0,"pins":[]}',
    b'{"version":"1","pins":[]}', b'{"version":2,"pins":[]}',
    b'{"version":1,"pins":{},"extra":null}',
    b'{"version":1,"pins":{}}', b'{"version":1,"pins":[null]}',
    b'{"version":1,"pins":[{"host":"a","host":"a","port":22,"public_key":"bad"}]}',
    b'{"version":1,"pins":[],"extra":0}',
    b'{"version":NaN,"pins":[]}',
])
def test_h2_bad_document_fails_closed_preserving_bytes(tmp_path, data):
    async def scenario():
        path = tmp_path / "known_hosts"
        path.write_bytes(data)
        store = HostKeyStore(path)
        with pytest.raises(StartupError) as caught:
            await store.start()
        assert caught.value.code == "HOST_KEY_STATE_STARTUP_FAILED"
        assert caught.value.location == ("state", "known_hosts")
        assert caught.value.__cause__ is None
        assert path.read_bytes() == data
        assert store._handle is None
        await store.aclose()
        # Rejection released the actual OS lock as well.
        path.write_bytes(b"")
        replacement = HostKeyStore(path)
        await replacement.start()
        await replacement.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("field,value", [
    ("host", "EXAMPLE.INVALID"), ("host", "bücher.example"),
    ("host", "[::1]"), ("host", "2001:0db8::1"),
    ("host", " example.invalid"), ("host", 1), ("host", None),
    ("port", True), ("port", 22.0), ("port", "22"), ("port", 0),
    ("port", 65536), ("public_key", None), ("public_key", ""),
    ("public_key", "ssh-ed25519 !!!!"),
])
def test_h2_bad_record_rejects_entire_snapshot(tmp_path, public_key, field, value):
    async def scenario():
        path = tmp_path / "known_hosts"
        doc = document(public_key)
        record = dict(doc["pins"][0])
        record[field] = value
        doc["pins"].append(record)
        original = json.dumps(doc).encode("utf-8")
        path.write_bytes(original)
        store = HostKeyStore(path)
        with pytest.raises(StartupError) as caught:
            await store.start()
        assert caught.value.code == "HOST_KEY_STATE_STARTUP_FAILED"
        assert store.pin_for(Endpoint("example.invalid", 22)) is None
        assert path.read_bytes() == original
        await store.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("damage", [
    "duplicate", "extra_field", "missing_field", "comment", "newline", "tab",
    "double_space", "leading_space", "trailing_space", "multi_key", "private", "certificate",
    "algorithm_mismatch", "noncanonical_base64",
])
def test_h2_bad_keys_and_record_shape(tmp_path, public_key, damage):
    async def scenario():
        path = tmp_path / "known_hosts"
        doc = document(public_key)
        record = doc["pins"][0]
        if damage == "duplicate":
            doc["pins"].append(dict(record))
        elif damage == "extra_field":
            record["name"] = "TEST_ONLY"
        elif damage == "missing_field":
            del record["port"]
        elif damage == "private":
            record["public_key"] = asyncssh.generate_private_key("ssh-ed25519").export_private_key().decode()
        elif damage == "certificate":
            issuer = asyncssh.generate_private_key("ssh-ed25519")
            subject = asyncssh.generate_private_key("ssh-ed25519")
            cert = issuer.generate_host_certificate(subject, "TEST_ONLY")
            record["public_key"] = cert.export_certificate("openssh").decode().strip()
        else:
            record["public_key"] = {
                "comment": public_key + " TEST_ONLY", "newline": public_key + "\n",
                "tab": public_key.replace(" ", "\t"),
                "double_space": public_key.replace(" ", "  "),
                "leading_space": " " + public_key, "trailing_space": public_key + " ",
                "multi_key": public_key + "\n" + public_key,
                "algorithm_mismatch": public_key.replace("ssh-ed25519 ", "ssh-rsa "),
                "noncanonical_base64": public_key + "=",
            }[damage]
        original = json.dumps(doc).encode()
        path.write_bytes(original)
        store = HostKeyStore(path)
        with pytest.raises(StartupError) as caught:
            await store.start()
        assert caught.value.code == "HOST_KEY_STATE_STARTUP_FAILED"
        assert path.read_bytes() == original
        await store.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("reverse", [False, True])
def test_h3_concurrent_endpoints_merge_latest_snapshot(tmp_path, public_key, monkeypatch, reverse):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        await store.start()
        endpoints = [Endpoint("a.invalid", 22), Endpoint("z.invalid", 2222)]
        if reverse:
            endpoints.reverse()
        gate = ThreadGate()
        original = store._commit_sync
        calls = []

        def commit(candidate):
            calls.append(set(candidate))
            if len(calls) == 1:
                gate.wait()
            original(candidate)

        monkeypatch.setattr(store, "_commit_sync", commit)
        first = asyncio.create_task(put(store, endpoints[0], public_key))
        second = None
        try:
            await gate.reached()
            second_started = asyncio.Event()

            async def other():
                second_started.set()
                await put(store, endpoints[1], public_key)

            second = asyncio.create_task(other())
            await second_started.wait()
            assert len(calls) == 1
            assert store.pin_for(endpoints[0]) is None
            assert not path.exists()
            gate.release.set()
            await asyncio.gather(first, second)
            assert calls == [{endpoints[0]}, set(endpoints)]
            assert disk_pins(path) == dict.fromkeys(endpoints, public_key)
            for endpoint in endpoints:
                assert store.pin_for(endpoint).public_key == public_key
            rows = json.loads(path.read_bytes())["pins"]
            assert [(r["host"], r["port"]) for r in rows] == sorted((e.host, e.port) for e in endpoints)
        finally:
            gate.release.set()
            await asyncio.gather(*(t for t in (first, second) if t), return_exceptions=True)
            await store.aclose()
    asyncio.run(scenario())


def test_h3_identical_pin_is_noop_and_conflict_never_replaces(tmp_path, public_key, monkeypatch):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        await store.start()
        endpoint = Endpoint("example.invalid", 22)
        try:
            await put(store, endpoint, public_key)
            original = path.read_bytes()
            monkeypatch.setattr(kh.os, "replace", lambda *a: pytest.fail("unexpected replace"))
            await put(store, endpoint, public_key)
            different = canonical_public_key(asyncssh.generate_private_key("ssh-ed25519"))
            with pytest.raises(OperationError) as caught:
                await put(store, endpoint, different)
            assert caught.value.code == "HOST_KEY_CHANGED"
            assert path.read_bytes() == original
            assert store.pin_for(endpoint).public_key == public_key
        finally:
            await store.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", [
    "mkstemp", "fdopen", "write", "short_write", "flush", "fsync", "close", "replace",
])
def test_h4_each_write_failure_keeps_old_disk_and_memory(tmp_path, public_key, monkeypatch, phase):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        await store.start()
        old, new = Endpoint("old.invalid", 22), Endpoint("new.invalid", 22)
        await put(store, old, public_key)
        original_bytes = path.read_bytes()
        opened = []
        fds = []
        original_fdopen = kh.os.fdopen
        original_mkstemp = kh.tempfile.mkstemp

        def fail(*args, **kwargs):
            raise OSError("TEST_ONLY_IO_SENTINEL")

        class FaultyFile:
            def __init__(self, wrapped):
                self.wrapped = wrapped
                self.close_attempts = 0
                opened.append(wrapped)

            def write(self, data):
                if phase == "write":
                    fail()
                if phase == "short_write":
                    self.wrapped.write(data[:1])
                    return 1
                return self.wrapped.write(data)

            def flush(self):
                if phase == "flush":
                    fail()
                return self.wrapped.flush()

            def fileno(self):
                return self.wrapped.fileno()

            def close(self):
                self.close_attempts += 1
                self.wrapped.close()
                if phase == "close" and self.close_attempts == 1:
                    fail()

        def fdopen(fd, *args, **kwargs):
            if phase == "fdopen":
                fds.append(fd)
                fail()
            return FaultyFile(original_fdopen(fd, *args, **kwargs))

        def mkstemp(*args, **kwargs):
            if phase == "mkstemp":
                fail()
            return original_mkstemp(*args, **kwargs)

        try:
            with monkeypatch.context() as patch:
                patch.setattr(kh.tempfile, "mkstemp", mkstemp)
                patch.setattr(kh.os, "fdopen", fdopen)
                if phase == "fsync":
                    patch.setattr(kh.os, "fsync", fail)
                if phase == "replace":
                    patch.setattr(kh.os, "replace", fail)
                with pytest.raises(OperationError) as caught:
                    await put(store, new, public_key)
                assert caught.value.code == "HOST_KEY_STORE_FAILED"
                assert "TEST_ONLY_IO_SENTINEL" not in str(caught.value)
                assert caught.value.__cause__ is None
            assert path.read_bytes() == original_bytes
            assert store.pin_for(new) is None
            assert store.pin_for(old).public_key == public_key
            assert all(stream.closed for stream in opened)
            for fd in fds:
                with pytest.raises(OSError):
                    os.fstat(fd)
            assert list(path.parent.glob(".known_hosts.*.tmp")) == []
            # Failures do not poison a future authenticated retry.
            await put(store, new, public_key)
            assert disk_pins(path) == {old: public_key, new: public_key}
        finally:
            await store.aclose()
    asyncio.run(scenario())


def test_h4_temp_cleanup_failure_emits_only_fixed_warning(tmp_path, public_key, monkeypatch, caplog):
    async def scenario():
        store = HostKeyStore(tmp_path / "known_hosts")
        await store.start()
        try:
            def fail(*args, **kwargs):
                raise OSError("TEST_ONLY_PRIVATE_PATH_SENTINEL")

            with monkeypatch.context() as patch:
                patch.setattr(kh.os, "replace", fail)
                patch.setattr(Path, "unlink", fail)
                with pytest.raises(OperationError) as caught:
                    await put(store, Endpoint("example.invalid", 22), public_key)
                assert caught.value.code == "HOST_KEY_STORE_FAILED"
            assert not store.path.exists()
            assert store.pin_for(Endpoint("example.invalid", 22)) is None
            assert "Host key state temporary cleanup failed." in caplog.text
            assert "TEST_ONLY_PRIVATE_PATH_SENTINEL" not in caplog.text
            for temp in tmp_path.glob(".known_hosts.*.tmp"):
                temp.unlink()
        finally:
            await store.aclose()
    asyncio.run(scenario())


def test_h5_fsync_close_replace_order_and_atomic_visibility(tmp_path, public_key, monkeypatch):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        await store.start()
        old, new = Endpoint("old.invalid", 22), Endpoint("new.invalid", 22)
        await put(store, old, public_key)
        old_bytes = path.read_bytes()
        calls = []
        wrapped = []
        gate = ThreadGate()
        original_fdopen, original_fsync, original_replace = kh.os.fdopen, kh.os.fsync, kh.os.replace

        class ObservedFile:
            def __init__(self, stream):
                self.stream = stream
                wrapped.append(stream)

            def write(self, data):
                calls.append("write")
                return self.stream.write(data)

            def flush(self):
                calls.append("flush")
                self.stream.flush()

            def fileno(self):
                return self.stream.fileno()

            def close(self):
                self.stream.close()
                calls.append("close")

        def fsync(fd):
            calls.append("fsync")
            original_fsync(fd)

        def replace(source, destination):
            assert Path(source).parent == path.parent
            assert Path(source) != path
            assert wrapped[0].closed
            assert disk_pins(Path(source)) == {old: public_key, new: public_key}
            calls.append("replace")
            gate.wait()
            original_replace(source, destination)

        with monkeypatch.context() as patch:
            patch.setattr(kh.os, "fdopen", lambda fd, *a, **k: ObservedFile(original_fdopen(fd, *a, **k)))
            patch.setattr(kh.os, "fsync", fsync)
            patch.setattr(kh.os, "replace", replace)
            task = asyncio.create_task(put(store, new, public_key))
            try:
                await gate.reached()
                assert path.read_bytes() == old_bytes
                assert store.pin_for(new) is None
                assert not task.done()
                gate.release.set()
                await task
                assert calls == ["write", "flush", "fsync", "close", "replace"]
                assert disk_pins(path) == {old: public_key, new: public_key}
                assert store.pin_for(new).public_key == public_key
                assert not list(tmp_path.glob(".known_hosts.*.tmp"))
            finally:
                gate.release.set()
                await asyncio.gather(task, return_exceptions=True)
                await store.aclose()
    asyncio.run(scenario())


def test_h6_cancel_waiting_for_write_lock_does_not_start_io(tmp_path, public_key, monkeypatch):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        await store.start()
        endpoint = Endpoint("example.invalid", 22)
        await store._write_lock.acquire()
        entered = asyncio.Event()

        async def waiting():
            entered.set()
            await put(store, endpoint, public_key)

        task = asyncio.create_task(waiting())
        try:
            monkeypatch.setattr(store, "_commit_sync", lambda *a: pytest.fail("cancelled waiter wrote"))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not store.endpoint_lock(endpoint).locked()
            assert not path.exists()
            assert store.pin_for(endpoint) is None
        finally:
            store._write_lock.release()
            await store.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("fail_write", [False, True])
@pytest.mark.parametrize("cancel_mode", ["raw", "anyio"])
def test_h6_cancelled_io_settles_then_next_writer_merges(tmp_path, public_key, monkeypatch, fail_write, cancel_mode):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        await store.start()
        old, first, second = (Endpoint(name + ".invalid", 22) for name in ("old", "first", "second"))
        await put(store, old, public_key)
        original_bytes = path.read_bytes()
        gate = ThreadGate()
        original_replace = kh.os.replace
        replacements = []
        scope = anyio.CancelScope()
        cancellation_seen = asyncio.Event()

        def replace(source, destination):
            replacements.append(Path(source))
            if len(replacements) == 1:
                gate.wait()
                if fail_write:
                    raise OSError("TEST_ONLY_REPLACE_FAILURE")
            original_replace(source, destination)

        async def first_writer():
            if cancel_mode == "raw":
                await put(store, first, public_key)
            else:
                with scope:
                    try:
                        await put(store, first, public_key)
                    except asyncio.CancelledError:
                        cancellation_seen.set()
                        raise

        monkeypatch.setattr(kh.os, "replace", replace)
        first_task = asyncio.create_task(first_writer())
        second_task = None
        try:
            await gate.reached()
            second_started = asyncio.Event()

            async def other():
                second_started.set()
                await put(store, second, public_key)

            second_task = asyncio.create_task(other())
            await second_started.wait()
            if cancel_mode == "raw":
                first_task.cancel()
                await asyncio.sleep(0)
                first_task.cancel()
                await asyncio.sleep(0)
            else:
                scope.cancel()
                await asyncio.sleep(0)
            assert not first_task.done()
            assert not second_task.done()
            assert store.endpoint_lock(first).locked()
            assert store._write_lock.locked()
            assert len(replacements) == 1
            assert path.read_bytes() == original_bytes
            assert store.pin_for(first) is None
            # The actual OS writer lock remains held while cancelled IO runs.
            contender = HostKeyStore(path)
            with pytest.raises(StartupError) as caught:
                await contender.start()
            assert caught.value.code == "HOST_KEY_STATE_LOCKED"
            await contender.aclose()
            gate.release.set()
            if cancel_mode == "raw":
                with pytest.raises(asyncio.CancelledError):
                    await first_task
            else:
                await first_task
                assert cancellation_seen.is_set()
                assert scope.cancelled_caught
            await second_task
            expected = {old: public_key, second: public_key}
            if not fail_write:
                expected[first] = public_key
            assert disk_pins(path) == expected
            for endpoint in (old, first, second):
                pin = store.pin_for(endpoint)
                assert (pin.public_key if pin else None) == expected.get(endpoint)
            assert not store._write_lock.locked()
            assert not store.endpoint_lock(first).locked()
            assert not list(tmp_path.glob(".known_hosts.*.tmp"))
        finally:
            gate.release.set()
            await asyncio.gather(*(t for t in (first_task, second_task) if t), return_exceptions=True)
            await store.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_mode", ["raw", "anyio"])
def test_start_cancellation_adopts_and_closes_acquired_worker_handle(tmp_path, monkeypatch, cancel_mode):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        gate = ThreadGate()
        original_start = store._start_sync
        handles = []
        scope = anyio.CancelScope()
        cancellation_seen = asyncio.Event()

        def start():
            result = original_start()
            handles.append(result[2])
            gate.wait()
            return result

        async def starting():
            if cancel_mode == "raw":
                await store.start()
            else:
                with scope:
                    try:
                        await store.start()
                    except asyncio.CancelledError:
                        cancellation_seen.set()
                        raise

        monkeypatch.setattr(store, "_start_sync", start)
        task = asyncio.create_task(starting())
        try:
            await gate.reached()
            assert not handles[0].closed
            if cancel_mode == "raw":
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
            else:
                scope.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            gate.release.set()
            if cancel_mode == "raw":
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await task
                assert cancellation_seen.is_set()
            assert handles[0].closed
            assert store._handle is None
            reopened = HostKeyStore(path)
            await reopened.start()
            await reopened.aclose()
        finally:
            gate.release.set()
            await asyncio.gather(task, return_exceptions=True)
            await store.aclose()
    asyncio.run(scenario())


def test_h6_close_waits_for_io_despite_repeated_cancellation(tmp_path, public_key, monkeypatch):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        await store.start()
        handle = store._handle
        gate = ThreadGate()
        original_replace = kh.os.replace

        def replace(*args):
            gate.wait()
            original_replace(*args)

        monkeypatch.setattr(kh.os, "replace", replace)
        endpoint = Endpoint("example.invalid", 22)
        writer = asyncio.create_task(put(store, endpoint, public_key))
        closer = None
        try:
            await gate.reached()
            close_entered = asyncio.Event()

            async def close():
                close_entered.set()
                await store.aclose()

            closer = asyncio.create_task(close())
            await close_entered.wait()
            closer.cancel()
            await asyncio.sleep(0)
            closer.cancel()
            await asyncio.sleep(0)
            assert not closer.done()
            assert not handle.closed
            contender = HostKeyStore(path)
            with pytest.raises(StartupError) as caught:
                await contender.start()
            assert caught.value.code == "HOST_KEY_STATE_LOCKED"
            await contender.aclose()
            gate.release.set()
            await writer
            with pytest.raises(asyncio.CancelledError):
                await closer
            assert handle.closed
            assert disk_pins(path) == {endpoint: public_key}
            assert store.pin_for(endpoint).public_key == public_key
            await store.aclose()
            reopened = HostKeyStore(path)
            await reopened.start()
            await reopened.aclose()
        finally:
            gate.release.set()
            await asyncio.gather(*(t for t in (writer, closer) if t), return_exceptions=True)
            await store.aclose()
    asyncio.run(scenario())


def test_deadlines_before_io_waiting_lock_and_after_replace(tmp_path, public_key, monkeypatch):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        await store.start()
        endpoint = Endpoint("example.invalid", 22)
        try:
            with pytest.raises(OperationError) as caught:
                await put(store, endpoint, public_key, deadline=time.monotonic() - 1)
            assert caught.value.code == "OPERATION_TIMEOUT"
            assert not path.exists()
            await store._write_lock.acquire()
            try:
                with pytest.raises(OperationError) as caught:
                    await put(store, endpoint, public_key, deadline=time.monotonic() + 0.01)
                assert caught.value.code == "OPERATION_TIMEOUT"
                assert not path.exists()
            finally:
                store._write_lock.release()
            clock = [1.0]
            gate = ThreadGate()
            original_replace = kh.os.replace

            def replace(*args):
                gate.wait()
                original_replace(*args)

            with monkeypatch.context() as patch:
                patch.setattr(kh, "time", SimpleNamespace(monotonic=lambda: clock[0]))
                patch.setattr(kh.os, "replace", replace)
                task = asyncio.create_task(put(store, endpoint, public_key, deadline=2.0))
                try:
                    await gate.reached()
                    clock[0] = 3.0
                    gate.release.set()
                    with pytest.raises(OperationError) as caught:
                        await task
                    assert caught.value.code == "OPERATION_TIMEOUT"
                    assert store.pin_for(endpoint).public_key == public_key
                    assert disk_pins(path) == {endpoint: public_key}
                finally:
                    gate.release.set()
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            await store.aclose()
    asyncio.run(scenario())


def test_cancelled_anyio_scope_before_io_creates_no_worker(tmp_path, public_key, monkeypatch):
    async def scenario():
        store = HostKeyStore(tmp_path / "known_hosts")
        await store.start()
        endpoint = Endpoint("example.invalid", 22)
        try:
            monkeypatch.setattr(store, "_commit_sync", lambda *a: pytest.fail("unexpected IO"))
            with anyio.CancelScope() as scope:
                scope.cancel()
                await put(store, endpoint, public_key)
            assert scope.cancelled_caught
            assert store.pin_for(endpoint) is None
            assert not store.path.exists()
            assert not store._write_lock.locked()
            assert not store.endpoint_lock(endpoint).locked()
        finally:
            await store.aclose()
    asyncio.run(scenario())


# Only this fixed minimal worker is executed; it never imports app or uses SSH.
_LOCK_WORKER = '''
import asyncio
import os
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from ssh_mcp_server.known_hosts import HostKeyStore
from ssh_mcp_server.errors import StartupError
async def run():
    store = HostKeyStore(Path(sys.argv[2]))
    try:
        try:
            await store.start()
        except StartupError as error:
            sys.stdout.buffer.write(b"L" if error.code == "HOST_KEY_STATE_LOCKED" else b"F")
            sys.stdout.buffer.flush()
            return
        sys.stdout.buffer.write(b"R" + os.getpid().to_bytes(8, "little"))
        sys.stdout.buffer.flush()
        await asyncio.to_thread(sys.stdin.buffer.read, 1)
    finally:
        await store.aclose()
    sys.stdout.buffer.write(b"C")
    sys.stdout.buffer.flush()
asyncio.run(run())
'''


def worker_arguments(path):
    return [sys.executable, "-B", "-I", "-u", "-c", _LOCK_WORKER, str(ROOT / "src"), str(path)]


def worker_environment(tmp_path):
    return {
        **SUBPROCESS_ENV,
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "USERNAME": "TEST_ONLY_USER",
        "TEMP": str(tmp_path), "TMP": str(tmp_path),
    }


def probe_worker(path, tmp_path):
    result = subprocess.run(
        worker_arguments(path), input=b"Q", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=tmp_path, env=worker_environment(tmp_path), timeout=15, check=False,
    )
    assert result.returncode == 0
    assert result.stderr == b""
    if result.stdout.startswith(b"R"):
        assert len(result.stdout) == 10
        assert int.from_bytes(result.stdout[1:9], "little") > 0
        return result.stdout[:1] + result.stdout[9:]
    return result.stdout


def test_h7_same_process_locks_independent_paths_stale_file_and_closed_handles(tmp_path, public_key):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        await store.start()
        handle = store._handle
        lock_path = path.with_name(path.name + ".lock")
        contender, independent = HostKeyStore(path), HostKeyStore(tmp_path / "other")
        try:
            await independent.start()
            with pytest.raises(StartupError) as caught:
                await contender.start()
            assert caught.value.code == "HOST_KEY_STATE_LOCKED"
            await contender.aclose()
            await put(store, Endpoint("example.invalid", 22), public_key)
            # Replacing the main file did not replace the locked inode.
            after_replace = HostKeyStore(path)
            with pytest.raises(StartupError) as caught:
                await after_replace.start()
            assert caught.value.code == "HOST_KEY_STATE_LOCKED"
            await after_replace.aclose()
        finally:
            await independent.aclose()
            await store.aclose()
        assert handle.closed
        assert lock_path.exists()
        reopened = HostKeyStore(path)
        await reopened.start()
        await reopened.aclose()
        # Windows permits this only after the underlying lock handle closes.
        renamed = lock_path.with_suffix(".renamed")
        lock_path.rename(renamed)
        renamed.rename(lock_path)
    asyncio.run(scenario())


def test_h7_real_child_rejects_parent_lock_and_acquires_after_parent_close(tmp_path):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        await store.start()
        try:
            assert await asyncio.to_thread(probe_worker, path, tmp_path) == b"L"
        finally:
            await store.aclose()
        assert await asyncio.to_thread(probe_worker, path, tmp_path) == b"RC"
    asyncio.run(scenario())


@pytest.mark.parametrize("force_termination", [False, True])
def test_h7_real_child_holds_lock_and_os_releases_on_exit(tmp_path, force_termination):
    async def scenario():
        path = tmp_path / "known_hosts"
        child = subprocess.Popen(
            worker_arguments(path), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, cwd=tmp_path, env=worker_environment(tmp_path),
        )
        worker_pid = None
        try:
            ready = await asyncio.wait_for(asyncio.to_thread(child.stdout.read, 9), 15)
            assert len(ready) == 9 and ready[:1] == b"R"
            worker_pid = int.from_bytes(ready[1:], "little")
            contender = HostKeyStore(path)
            with pytest.raises(StartupError) as caught:
                await contender.start()
            assert caught.value.code == "HOST_KEY_STATE_LOCKED"
            await contender.aclose()
            lock_path = path.with_name(path.name + ".lock")
            inode = lock_path.stat().st_ino
            if force_termination:
                # The Windows venv launcher may have a different PID.
                os.kill(worker_pid, signal.SIGTERM)
                await asyncio.to_thread(child.wait, 10)
            else:
                child.stdin.write(b"Q")
                child.stdin.flush()
                output, error = await asyncio.to_thread(child.communicate, timeout=10)
                assert output == b"C"
                assert error == b""
                assert child.returncode == 0
            assert lock_path.exists()
            assert lock_path.stat().st_ino == inode
            reopened = HostKeyStore(path)
            await reopened.start()
            await reopened.aclose()
            assert lock_path.stat().st_ino == inode
        finally:
            if child.poll() is None:
                if worker_pid is not None:
                    try:
                        os.kill(worker_pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                child.terminate()
            await asyncio.to_thread(child.wait, 10)
            for stream in (child.stdin, child.stdout, child.stderr):
                if stream is not None:
                    stream.close()
    asyncio.run(scenario())


@pytest.mark.skipif(os.name == "nt", reason="POSIX flock and permissions require a POSIX host")
def test_h7_posix_real_flock_and_private_file_permissions(tmp_path, public_key):
    async def scenario():
        path = tmp_path / "known_hosts"
        store = HostKeyStore(path)
        await store.start()
        try:
            await put(store, Endpoint("example.invalid", 22), public_key)
            assert path.stat().st_mode & 0o777 == 0o600
            assert path.with_name(path.name + ".lock").stat().st_mode & 0o777 == 0o600
            assert await asyncio.to_thread(probe_worker, path, tmp_path) == b"L"
        finally:
            await store.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["mkdir", "open", "lock", "read", "fdopen"])
def test_start_io_errors_are_safe_and_release_ownership(tmp_path, monkeypatch, phase):
    async def scenario():
        path = tmp_path / "known_hosts"
        path.write_bytes(b"")
        store = HostKeyStore(path)
        handles = []
        original_fdopen = kh.os.fdopen

        def fail(*args, **kwargs):
            raise OSError(errno.EIO, "TEST_ONLY_STARTUP_SENTINEL")

        def fdopen(fd, *args, **kwargs):
            if phase == "fdopen":
                fail()
            handle = original_fdopen(fd, *args, **kwargs)
            handles.append(handle)
            return handle

        with monkeypatch.context() as patch:
            patch.setattr(kh.os, "fdopen", fdopen)
            if phase == "mkdir":
                patch.setattr(Path, "mkdir", fail)
            elif phase == "open":
                patch.setattr(kh.os, "open", fail)
            elif phase == "lock":
                if os.name == "nt":
                    patch.setattr(kh.msvcrt, "locking", fail)
                else:
                    patch.setattr(kh.fcntl, "flock", fail)
            elif phase == "read":
                patch.setattr(Path, "read_bytes", fail)
            with pytest.raises(StartupError) as caught:
                await store.start()
            assert caught.value.code == "HOST_KEY_STATE_STARTUP_FAILED"
            assert "TEST_ONLY_STARTUP_SENTINEL" not in str(caught.value)
            assert caught.value.__cause__ is None
        assert all(handle.closed for handle in handles)
        await store.aclose()
        reopened = HostKeyStore(path)
        await reopened.start()
        await reopened.aclose()
    asyncio.run(scenario())

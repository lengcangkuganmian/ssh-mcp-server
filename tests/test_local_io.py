"""Finite worker barriers verify cancellation, adoption and handle ownership."""

import asyncio
from contextlib import aclosing
import io
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import anyio
import pytest

from ssh_mcp_server.errors import OperationError
from ssh_mcp_server.local_io import LocalFile, LocalIO
from ssh_mcp_server.operations import _settle

pytestmark = pytest.mark.async_runtime


@pytest.mark.parametrize('mode', ['cancel', 'timeout', 'anyio'])
@pytest.mark.parametrize('action_name', ['lstat', 'scandir', 'open', 'fstat', 'read', 'write', 'close', 'mkdir', 'link', 'replace', 'unlink'])
def test_finite_worker_is_joined_before_cleanup(tmp_path, mode, action_name):
    """Real filesystem actions, with return held after their actual side effect."""
    async def scenario():
        source = tmp_path / 'source'
        source.write_bytes(b'payload')
        output = tmp_path / 'out'
        stream = source.open('r+b')
        release = threading.Event()
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()
        events = []
        io_owner = LocalIO()
        scope = None
        resource = None

        def action():
            if action_name in ('replace', 'unlink'):
                stream.close()
            nonlocal resource
            if action_name == 'lstat': result = os.lstat(source)
            elif action_name == 'scandir': result = resource = os.scandir(tmp_path)
            elif action_name == 'open': result = resource = source.open('rb')
            elif action_name == 'fstat': result = os.fstat(stream.fileno())
            elif action_name == 'read': result = stream.read(128)
            elif action_name == 'write': result = stream.write(b'changed')
            elif action_name == 'close': result = stream.close()
            elif action_name == 'mkdir': result = output.mkdir()
            elif action_name == 'link': result = os.link(source, output)
            elif action_name == 'replace': result = os.replace(source, output)
            else: result = os.unlink(source)
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5): raise RuntimeError('worker watchdog')
            events.append('worker-return')
            return result

        def adopt(result):
            events.append('adopt')
            if action_name in ('open', 'scandir'):
                io_owner.handles.append(result)

        async def operation():
            nonlocal scope
            try:
                with anyio.CancelScope() as scope:
                    async with asyncio.timeout(0.04 if mode == 'timeout' else 4):
                        await io_owner.call(action, adopt=adopt)
            finally:
                events.append('cleanup')
                await _settle(asyncio.create_task(io_owner.drain()))
                events.append('finished')

        task = asyncio.create_task(operation())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if mode == 'anyio': scope.cancel()
            elif mode == 'cancel': task.cancel()
            async with asyncio.timeout(2):
                while not io_owner.stopped.is_set():
                    await asyncio.sleep(0)
            for _ in range(3):
                if mode == 'cancel': task.cancel()
                await asyncio.sleep(0)
            assert not task.done() and events == []
            assert io_owner.pending is not None and not io_owner.pending.done()
            release.set()
            if mode == 'cancel':
                with pytest.raises(asyncio.CancelledError): await task
            elif mode == 'timeout':
                with pytest.raises(TimeoutError): await task
            else:
                await task
            assert events == ['worker-return', 'adopt', 'cleanup', 'finished']
            assert io_owner.pending is None and not io_owner.handles
            if resource is not None and action_name == 'open': assert resource.closed
            # Windows rename catches leaked directory/file handles as well.
            if output.exists() and output.is_dir(): output.rename(tmp_path / 'renamed')
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            if resource is not None: resource.close()
            stream.close()
    asyncio.run(scenario())


def test_cancelled_scope_and_expired_deadline_start_no_worker():
    async def scenario():
        called = []
        owner = LocalIO()
        with anyio.CancelScope() as scope:
            scope.cancel()
            await owner.call(lambda: called.append(True))
        assert not called and owner.pending is None
        expired = LocalIO(SimpleNamespace(deadline_monotonic=time.monotonic() - 1))
        with pytest.raises(OperationError, match='OPERATION_TIMEOUT'):
            await expired.call(lambda: called.append(True))
        assert not called and expired.pending is None
    asyncio.run(scenario())


@pytest.mark.parametrize('invalid', [None, 0, -1])
def test_write_all_rejects_invalid_progress(invalid):
    async def scenario():
        owner = LocalIO()
        file = LocalFile(owner, SimpleNamespace(write=lambda value: invalid), 0)
        with pytest.raises(OSError): await file.write_all(b'payload')
        assert owner.pending is None
    asyncio.run(scenario())


def test_short_writes_and_bounded_reads():
    class Stream(io.BytesIO):
        def write(self, data): return super().write(data[:3])
    async def scenario():
        owner = LocalIO()
        stream = Stream()
        file = LocalFile(owner, stream, 0)
        owner.handles.append(file)
        payload = bytes(range(256)) * 1000
        await file.write_all(payload)
        assert stream.getvalue() == payload
        stream.seek(0)
        assert len(await file.read(1000000)) == 131072
        await owner.drain()
        assert stream.closed and not owner.handles
    asyncio.run(scenario())


def test_open_validation_failure_closes_fd(tmp_path, monkeypatch):
    import ssh_mcp_server.local_io as local
    path = tmp_path / 'source'
    path.write_bytes(b'payload')
    original = local.os.fdopen
    opened = []
    def fdopen(*args, **kwargs):
        file = original(*args, **kwargs)
        opened.append(file)
        return file
    monkeypatch.setattr(local.os, 'fdopen', fdopen)
    async def scenario():
        owner = LocalIO()
        def invalid(): raise OSError('validation')
        with pytest.raises(OSError, match='validation'):
            await owner.open(path, validate=invalid)
        assert opened[0].closed and not owner.handles and owner.pending is None
    asyncio.run(scenario())


def test_directory_batches_and_cursor_close(tmp_path, monkeypatch):
    import ssh_mcp_server.local_io as local
    for i in range(270): (tmp_path / str(i)).touch()
    original = local.os.scandir
    cursors = []
    class Cursor:
        def __init__(self, path): self.inner = original(path); self.closed = False; self.count = 0
        def __next__(self): self.count += 1; return next(self.inner)
        def close(self): self.closed = True; self.inner.close()
    def scandir(path):
        cursor = Cursor(path)
        cursors.append(cursor)
        return cursor
    monkeypatch.setattr(local.os, 'scandir', scandir)
    async def scenario():
        owner = LocalIO()
        async with aclosing(owner.names(tmp_path)) as names:
            assert await anext(names)
            assert cursors[0].count == 128
        assert cursors[0].closed and not owner.handles and owner.pending is None
    asyncio.run(scenario())


def test_drain_continues_after_close_error():
    async def scenario():
        owner = LocalIO()
        closed = []
        good = SimpleNamespace(close=lambda: closed.append('good'))
        def fail(): raise OSError('close failed')
        bad = SimpleNamespace(close=fail)
        owner.handles.extend([good, bad])
        with pytest.raises(OSError): await owner.drain()
        assert closed == ['good'] and owner.handles == [bad]
        assert owner.pending is None
    asyncio.run(scenario())


@pytest.mark.parametrize('mode', ['cancel', 'timeout', 'anyio'])
def test_queued_worker_checks_stop_before_start(mode):
    from concurrent.futures import ThreadPoolExecutor
    async def scenario():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        entered, release = asyncio.Event(), threading.Event()
        def occupy():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        occupying = asyncio.create_task(asyncio.to_thread(occupy))
        await entered.wait()
        owner = LocalIO()
        called = []
        scope = None
        async def run():
            nonlocal scope
            with anyio.CancelScope() as scope:
                async with asyncio.timeout(0.03 if mode == 'timeout' else 4):
                    await owner.call(lambda: called.append(True))
        task = asyncio.create_task(run())
        try:
            async with asyncio.timeout(2):
                while owner.pending is None: await asyncio.sleep(0)
            if mode == 'cancel': task.cancel()
            elif mode == 'anyio': scope.cancel()
            async with asyncio.timeout(2):
                while not owner.stopped.is_set(): await asyncio.sleep(0)
            assert not task.done() and not called
            release.set()
            if mode == 'cancel':
                with pytest.raises(asyncio.CancelledError): await task
            elif mode == 'timeout':
                with pytest.raises(TimeoutError): await task
            else: await task
            assert not called and owner.pending is None
        finally:
            release.set()
            await asyncio.gather(occupying, task, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize('mode', ['cancel', 'timeout', 'anyio'])
def test_real_local_open_adopts_fd_after_cancel_during_fstat(tmp_path, monkeypatch, mode):
    import ssh_mcp_server.local_io as local
    async def scenario():
        source = tmp_path / 'source'
        source.write_bytes(b'payload')
        entered, release = asyncio.Event(), threading.Event()
        original = local.os.fstat
        loop = asyncio.get_running_loop()
        def fstat(fd):
            result = original(fd)
            if release.is_set(): return result
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return result
        monkeypatch.setattr(local.os, 'fstat', fstat)
        owner = LocalIO()
        adopted = []
        scope = None
        async def run():
            nonlocal scope
            try:
                with anyio.CancelScope() as scope:
                    async with asyncio.timeout(0.04 if mode == 'timeout' else 4):
                        await owner.open(source, adopt=adopted.append)
            finally:
                await _settle(asyncio.create_task(owner.drain()))
        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if mode == 'cancel': task.cancel()
            elif mode == 'anyio': scope.cancel()
            async with asyncio.timeout(2):
                while not owner.stopped.is_set(): await asyncio.sleep(0)
            assert not adopted and not task.done()
            release.set()
            if mode == 'cancel':
                with pytest.raises(asyncio.CancelledError): await task
            elif mode == 'timeout':
                with pytest.raises(TimeoutError): await task
            else: await task
            assert len(adopted) == 1 and adopted[0].stream.closed
            assert not owner.handles and owner.pending is None
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            monkeypatch.setattr(local.os, 'fstat', original)
    asyncio.run(scenario())


def test_timeout_wins_over_late_worker_exception():
    async def scenario():
        release = threading.Event()
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()
        owner = LocalIO()
        def failed():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            raise OSError('late failure')
        async def run():
            async with asyncio.timeout(0.03):
                await owner.call(failed)
        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            async with asyncio.timeout(2):
                while not owner.stopped.is_set(): await asyncio.sleep(0)
            release.set()
            with pytest.raises(TimeoutError): await task
            assert owner.pending is None
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['validation-close', 'fdopen-close'])
def test_failed_open_cleanup_retains_handle_for_final_drain(tmp_path, monkeypatch, failure):
    import ssh_mcp_server.local_io as local
    source = tmp_path / 'source'
    source.write_bytes(b'payload')
    original_fdopen, original_close = local.os.fdopen, local.os.close
    streams, fds = [], []
    class Stream:
        def __init__(self, stream): self.stream = stream; self.calls = 0
        def fileno(self): return self.stream.fileno()
        def close(self):
            self.calls += 1
            if self.calls == 1: raise OSError('first close failed')
            self.stream.close()
    def fdopen(fd, *args):
        if failure == 'fdopen-close':
            fds.append(fd)
            raise OSError('wrapping failed')
        stream = Stream(original_fdopen(fd, *args))
        streams.append(stream)
        return stream
    close_calls = []
    def close(fd):
        if fd in fds and not close_calls:
            close_calls.append(fd)
            raise OSError('first fd close failed')
        return original_close(fd)
    monkeypatch.setattr(local.os, 'fdopen', fdopen)
    monkeypatch.setattr(local.os, 'close', close)
    async def scenario():
        owner = LocalIO()
        def invalid(): raise OSError('validation failed')
        with pytest.raises(OSError, match='wrapping failed|validation failed'):
            await owner.open(source, validate=invalid)
        assert len(owner.handles) == 1 and owner.pending is None
        await owner.drain()
        assert not owner.handles
        if streams: assert streams[0].stream.closed
        for fd in fds:
            with pytest.raises(OSError): os.fstat(fd)
    asyncio.run(scenario())


@pytest.mark.parametrize('mode', ['cancel', 'timeout', 'anyio'])
@pytest.mark.parametrize('boundary', ['preflight-open', 'short-write'])
def test_stop_during_worker_blocks_next_file_action(tmp_path, monkeypatch, mode, boundary):
    """Stop between real filesystem actions while retaining the worker owner."""
    async def scenario():
        target = tmp_path / '.ssh-mcp-boundary'
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        deadline = time.monotonic() + (0.2 if mode == 'timeout' else 5)
        owner = LocalIO(SimpleNamespace(deadline_monotonic=deadline))
        actions, adopted, events = [], [], []
        scope = None
        stream = None

        def barrier():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), 'worker watchdog'

        def preflight():
            os.lstat(target.parent)
            barrier()

        original_open = os.open
        def observed_open(path, *args, **kwargs):
            if os.fspath(path) == str(target): actions.append('open')
            return original_open(path, *args, **kwargs)
        monkeypatch.setattr(os, 'open', observed_open)

        class ShortStream:
            def write(self, data):
                actions.append('write')
                count = stream.write(data[:3])
                if len(actions) == 1: barrier()
                return count

            def close(self):
                events.append('close')
                stream.close()

        if boundary == 'short-write':
            stream = target.open('wb', buffering=0)
            file = LocalFile(owner, ShortStream(), 0)
            owner.handles.append(file)

        async def operation():
            nonlocal scope
            try:
                with anyio.CancelScope() as scope:
                    async with asyncio.timeout_at(deadline):
                        if boundary == 'preflight-open':
                            await owner.open(target, writing=True, preflight=preflight,
                                             adopt=adopted.append)
                        else:
                            await file.write_all(b'abcdef')
            finally:
                events.append('cleanup')
                await _settle(asyncio.create_task(owner.drain()))
                events.append('finished')

        task = asyncio.create_task(operation())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if mode == 'cancel': task.cancel()
            elif mode == 'anyio': scope.cancel()
            async with asyncio.timeout(2):
                while not owner.stopped.is_set(): await asyncio.sleep(0)
            assert not task.done() and owner.pending is not None
            assert not events and not adopted
            assert actions == ([] if boundary == 'preflight-open' else ['write'])
            release.set()
            if mode == 'cancel':
                with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(task, 2)
            elif mode == 'timeout':
                with pytest.raises(TimeoutError): await asyncio.wait_for(task, 2)
            else:
                await asyncio.wait_for(task, 2)
            assert owner.pending is None and not owner.handles
            if boundary == 'preflight-open':
                assert actions == [], 'open started after preflight observed stop'
                assert not adopted and not target.exists()
                assert events == ['cleanup', 'finished']
            else:
                assert actions == ['write'], 'short write resumed after stop'
                assert stream.closed and target.read_bytes() == b'abc'
                assert events == ['cleanup', 'close', 'finished']
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            if stream is not None: stream.close()
            target.unlink(missing_ok=True)
    asyncio.run(scenario())

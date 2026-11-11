"""Native byte-boundary doubles are separate from real OS/resource evidence."""

import asyncio
import ctypes as C
import os
from pathlib import Path
import struct
import subprocess
import sys
import time

import pytest

from conftest import SUBPROCESS_ENV
from ssh_mcp_server import inventory_watch as native
from ssh_mcp_server.errors import StartupError
from ssh_mcp_server.models import InventorySource

pytestmark = pytest.mark.async_runtime


def source(tmp_path):
    return InventorySource(tmp_path / '中文 inventory.json', tmp_path, 'split')


def win_record(name, action=3, following=0):
    name = name.encode('utf-16-le')
    return struct.pack('<III', following, action, len(name)) + name


@pytest.mark.parametrize('action', range(1, 6))
def test_W2_windows_lone_actions_and_case(action):
    assert native._windows_batch(win_record('中文.JSON', action), '中文.json') == native.WatchHint.DIRTY
    assert native._windows_batch(win_record('temporary', action), 'target') == native.WatchHint.NONE


@pytest.mark.parametrize('bad', [b'', b'\0' * 11, struct.pack('<III', 0, 3, 1) + b'a',
    struct.pack('<III', 0, 3, 999), struct.pack('<III', 4, 3, 2) + b'a\0',
    struct.pack('<III', 0, 9, 2) + b'a\0', struct.pack('<III', 0, 3, 2) + b'\0\xd8'])
def test_W2_windows_malformed_is_rescan(bad):
    assert native._windows_batch(bad, 'x') == native.WatchHint.RESCAN


def test_W2_windows_multiple_records():
    first = win_record('temp', 4, 20)
    assert len(first) == 20
    assert native._windows_batch(first + win_record('target', 5), 'target') == native.WatchHint.DIRTY


@pytest.mark.parametrize('mask,wd,hint', [(0x4000, -1, native.WatchHint.RESCAN),
    (0x8000, 2, native.WatchHint.REBUILD), (0x400, 2, native.WatchHint.REBUILD),
    (0x800, 2, native.WatchHint.REBUILD), (0x2000, 2, native.WatchHint.REBUILD)])
def test_W2_linux_nameless_overflow_and_self(mask, wd, hint):
    result, rebuild = native._linux_batch(struct.pack('=iIII', wd, mask, 0, 0), b'target', 2)
    assert result == hint and rebuild


@pytest.mark.parametrize('mask', [2, 4, 8, 0x40, 0x80, 0x100, 0x200])
def test_W2_linux_exact_basename_and_lone_rename(mask):
    def batch(name):
        return struct.pack('=iIII', 2, mask, 100, len(name)) + name
    assert native._linux_batch(batch(b'target\0'), b'target', 2) == (native.WatchHint.DIRTY, False)
    assert native._linux_batch(batch(b'TARGET\0'), b'target', 2) == (native.WatchHint.NONE, False)
    assert native._linux_batch(batch(b'target'), b'target', 2) == (native.WatchHint.RESCAN, True)
    assert native._linux_batch(batch(b'target\0')[:-1], b'target', 2) == (native.WatchHint.RESCAN, True)


class WinAPI:
    """Only an ABI/ownership double; never counted as native Windows evidence."""
    def __init__(self, failure=None, cancel='aborted'):
        self.failure, self.cancel = failure, cancel
        self.error = 996
        self.closed = []
        self.arms = 0
        self.batch = None
        self.completion_error = None
        self.cancelled = False
        self.directory = 0x1ABCDEF012 if C.sizeof(C.c_void_p) == 8 else 123
    def CreateFileW(self, *args):
        return C.c_void_p(-1).value if self.failure == 'open' else self.directory
    def GetFileInformationByHandle(self, handle, info):
        info._obj.volume, info._obj.index_low = 1, 42
        return self.failure != 'identity'
    def CreateEventW(self, *args): return 0 if self.failure == 'event' else self.directory + 1
    def ResetEvent(self, *args): return self.failure != 'reset'
    def ReadDirectoryChangesW(self, handle, buffer, size, subtree, mask, count, overlapped, callback):
        assert not subtree and size == 32768 and mask == 0x11F
        assert overlapped._obj.hEvent == self.directory + 1
        self.buffer = buffer
        self.arms += 1
        if self.failure == 'read' or self.failure == 'rearm' and self.arms > 1:
            self.error = 5
            return False
        return True
    def GetOverlappedResult(self, handle, overlapped, count, wait):
        assert not wait
        if self.cancelled and self.cancel != 'never':
            self.error = 995
            return False
        if self.completion_error is not None:
            self.error = self.completion_error
            self.completion_error = None
            return False
        if self.batch is not None:
            C.memmove(self.buffer, self.batch, len(self.batch))
            count._obj.value = len(self.batch)
            self.batch = None
            return True
        self.error = 996
        return False
    def CancelIoEx(self, *args):
        self.cancelled = True
        if self.cancel == 'not-found': self.error = 1168
        return self.cancel != 'not-found'
    def CloseHandle(self, handle):
        assert handle
        self.closed.append(handle)
        return True


@pytest.mark.parametrize('failure,closed', [('open', 0), ('identity', 1), ('event', 1), ('reset', 2), ('read', 2)])
def test_W2_windows_start_failure_releases_reverse(tmp_path, failure, closed):
    api = WinAPI(failure)
    watcher = native.WindowsDirectoryWatcher(source(tmp_path), api=api, get_error=lambda: api.error)
    with pytest.raises(StartupError): watcher.start()
    assert len(api.closed) == closed
    assert not watcher.pending and watcher.handle is None and watcher.event is None
    if closed == 2: assert api.closed == [api.directory + 1, api.directory]


@pytest.mark.parametrize('completion', ['dirty', 'zero', 'enum-dir', 'failure', 'rearm'])
def test_W2_windows_nonblocking_completion_and_rearm(tmp_path, completion):
    async def scenario():
        api = WinAPI('rearm' if completion == 'rearm' else None)
        watcher = native.WindowsDirectoryWatcher(source(tmp_path), api=api, get_error=lambda: api.error)
        watcher.start()
        assert watcher.poll_nowait() == native.WatchHint.NONE and api.arms == 1
        if completion in {'dirty', 'rearm'}: api.batch = win_record(watcher.source.path.name)
        elif completion == 'zero': api.batch = b''
        else: api.completion_error = 1022 if completion == 'enum-dir' else 5
        expected = (native.WatchHint.DIRTY if completion == 'dirty' else native.WatchHint.RESCAN
                    if completion in {'zero', 'enum-dir'} else native.WatchHint.REBUILD)
        assert watcher.poll_nowait() == expected
        assert await watcher.aclose(time.monotonic() + 0.2)
        assert len(api.closed) == 2
        assert await watcher.aclose(time.monotonic())
        assert len(api.closed) == 2
    asyncio.run(scenario())


@pytest.mark.parametrize('cancel', ['aborted', 'not-found', 'never'])
def test_W2_windows_cancel_is_observed_before_memory_release(tmp_path, cancel):
    async def scenario():
        api = WinAPI(cancel=cancel)
        watcher = native.WindowsDirectoryWatcher(source(tmp_path), api=api, get_error=lambda: api.error)
        watcher.start()
        watcher.begin_stopping()
        assert not api.closed and watcher.pending
        complete = await watcher.aclose(time.monotonic())
        assert complete == (cancel != 'never')
        if not complete:
            assert watcher in native._PENDING_WINDOWS and not api.closed and watcher.pending
            # Double-only cleanup, not a claim that a real pending kernel IO ended.
            native._PENDING_WINDOWS.remove(watcher)
        else:
            assert api.closed == [api.directory + 1, api.directory]
        assert watcher.poll_nowait() == native.WatchHint.NONE
    asyncio.run(scenario())


@pytest.mark.parametrize('exception', [BlockingIOError(), InterruptedError(), OSError()])
def test_W2_linux_nonblocking_read_faults(tmp_path, monkeypatch, exception):
    class Function:
        def __call__(self, *args): return 2
    api = type('Libc', (), {'inotify_init1': Function(), 'inotify_add_watch': Function()})()
    watcher = native.LinuxDirectoryWatcher(source(tmp_path), api=api)
    watcher.fd, watcher.wd = 555, 2
    def read(*args): raise exception
    monkeypatch.setattr(native.os, 'read', read)
    expected = native.WatchHint.REBUILD if type(exception) is OSError else native.WatchHint.NONE
    assert watcher.poll_nowait() == expected
    watcher.begin_stopping()
    assert watcher.poll_nowait() == native.WatchHint.NONE


@pytest.mark.parametrize('platform', ['win32', 'linux'])
def test_W3_real_native_events_identity_and_idle_cancel(tmp_path, platform):
    if not (sys.platform == platform or platform == 'linux' and sys.platform.startswith('linux')):
        pytest.skip(f'requires real {platform} native directory notifications')
    async def scenario():
        directory = tmp_path / 'watched'
        directory.mkdir()
        src = source(directory)
        watcher = native.make_directory_watcher(src)
        watcher.start()
        async def dirty():
            async with asyncio.timeout(3):
                while True:
                    hint = watcher.poll_nowait()
                    if hint == native.WatchHint.DIRTY: return
                    assert hint in (native.WatchHint.NONE, native.WatchHint.RESCAN)
                    await asyncio.sleep(0.01)
        try:
            assert await watcher.check_identity()
            src.path.write_bytes(b'first')
            await dirty()
            src.path.write_bytes(b'other')
            await dirty()
            old = directory / 'renamed'
            src.path.rename(old)
            await dirty()
            old.rename(src.path)
            await dirty()
            replacement = directory / 'temporary'
            replacement.write_bytes(b'final')
            os.replace(replacement, src.path)
            await dirty()
            src.path.unlink()
            await dirty()
            moved = tmp_path / 'moved'
            directory.rename(moved)
            directory.mkdir()
            assert not await watcher.check_identity()
        finally:
            assert await watcher.aclose(time.monotonic() + 2)
        if platform == 'win32': assert watcher.handle is None and watcher.event is None and not watcher.pending
        else: assert watcher.fd is None
        directory.rmdir()
        moved.rmdir()
    asyncio.run(scenario())


@pytest.mark.parametrize('platform', ['win32', 'linux'])
def test_W4_real_subprocess_repeated_idle_shutdown_resources(tmp_path, platform):
    if not (sys.platform == platform or platform == 'linux' and sys.platform.startswith('linux')):
        pytest.skip(f'requires real {platform} native cancellation/resource evidence')
    program = r'''
import asyncio, ctypes as C, os, pathlib, sys, threading, time
from ssh_mcp_server.inventory_watch import make_directory_watcher, _PENDING_WINDOWS
from ssh_mcp_server.models import InventorySource
path = pathlib.Path(sys.argv[1]) / 'child-watch'
path.mkdir()
source = InventorySource(path / 'inventory.json', path, 'split')
if sys.platform == 'win32':
    api = C.WinDLL('kernel32', use_last_error=True)
    api.GetCurrentProcess.restype = C.c_void_p
    api.GetProcessHandleCount.argtypes = [C.c_void_p, C.POINTER(C.c_uint32)]
    api.GetProcessHandleCount.restype = C.c_int
    def count():
        number = C.c_uint32()
        assert api.GetProcessHandleCount(api.GetCurrentProcess(), C.byref(number))
        return number.value
else:
    def count(): return len(os.listdir('/proc/self/fd'))
async def main():
    baseline = None
    threads = {thread.ident for thread in threading.enumerate()}
    for index in range(30):
        watcher = make_directory_watcher(source)
        watcher.start()
        if index % 2: source.path.write_bytes(str(index).encode())
        watcher.begin_stopping()
        assert await watcher.aclose(time.monotonic() + 2)
        assert await watcher.aclose(time.monotonic() + 2)
        if sys.platform == 'win32': assert watcher.handle is None and watcher.event is None
        else: assert watcher.fd is None
        if index == 3: baseline = count()
    assert count() <= baseline
    assert threads == {thread.ident for thread in threading.enumerate()}
    assert not _PENDING_WINDOWS
    assert len(asyncio.all_tasks()) == 1
    print('native_idle_cancel=30; no_growth; no_native_threads; pending=0', flush=True)
asyncio.run(main())
source.path.unlink(missing_ok=True)
path.rmdir()
'''
    child = subprocess.Popen([sys.executable, '-c', program, str(tmp_path)],
                             env=SUBPROCESS_ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = child.communicate(timeout=20)
        assert child.returncode == 0, (out, err)
        assert b'native_idle_cancel=30; no_growth' in out
        assert not (tmp_path / 'child-watch').exists()
    finally:
        if child.poll() is None: child.kill()
        child.wait(timeout=5)
        child.stdout.close()
        child.stderr.close()

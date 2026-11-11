"""Private nonblocking native parent-directory watchers (no waiting threads)."""

import asyncio
import ctypes as C
from enum import IntEnum
import os
from pathlib import Path
import struct
import sys
import time

from .errors import StartupError
from .models import InventorySource
from .operations import _settle


class WatchHint(IntEnum):
    NONE = 0
    DIRTY = 1
    RESCAN = 2
    REBUILD = 3


# A cancelled but still pending OVERLAPPED must outlive the kernel request.
# This is an explicit shutdown failure, not successful resource reclamation.
_PENDING_WINDOWS: list[object] = []


def _windows_batch(raw: bytes, target: str) -> WatchHint:
    """Decode one bounded FILE_NOTIFY_INFORMATION batch, including lone renames."""
    offset, dirty = 0, False
    while True:
        if offset + 12 > len(raw):
            return WatchHint.RESCAN
        following, action, length = struct.unpack_from("<III", raw, offset)
        end = offset + 12 + length
        if length == 0 or length % 2 or end > len(raw) or action not in range(1, 6):
            return WatchHint.RESCAN
        try:
            name = raw[offset + 12:end].decode("utf-16-le", errors="strict")
        except UnicodeError:
            return WatchHint.RESCAN
        dirty |= name.casefold() == target.casefold()
        if not following:
            return WatchHint.DIRTY if dirty else WatchHint.NONE
        if following % 4 or following < 12 + length or offset + following >= len(raw):
            return WatchHint.RESCAN
        offset += following


def _linux_batch(raw: bytes, target: bytes, wd: int) -> tuple[WatchHint, bool]:
    """Decode inotify records; overflow/self events are never name-filtered."""
    offset, hint, rebuild = 0, WatchHint.NONE, False
    while offset < len(raw):
        if offset + 16 > len(raw):
            return WatchHint.RESCAN, True
        descriptor, mask, _, length = struct.unpack_from("=iIII", raw, offset)
        end = offset + 16 + length
        if end > len(raw):
            return WatchHint.RESCAN, True
        if mask & 0x4000:  # IN_Q_OVERFLOW, including wd=-1
            hint, rebuild = max(hint, WatchHint.RESCAN), True
        elif mask & (0x2000 | 0x8000 | 0x400 | 0x800):
            hint, rebuild = WatchHint.REBUILD, True
        elif descriptor != wd:
            hint, rebuild = max(hint, WatchHint.RESCAN), True
        elif length:
            name = raw[offset + 16:end]
            if b"\0" not in name:
                return WatchHint.RESCAN, True
            if name.split(b"\0", 1)[0] == target:
                hint = max(hint, WatchHint.DIRTY)
        offset = end
    return hint, rebuild


class _Offset(C.Structure):
    _fields_ = [("Offset", C.c_uint32), ("OffsetHigh", C.c_uint32)]


class _Position(C.Union):
    _fields_ = [("offset", _Offset), ("Pointer", C.c_void_p)]


class _Overlapped(C.Structure):
    _fields_ = [("Internal", C.c_size_t), ("InternalHigh", C.c_size_t),
                ("position", _Position), ("hEvent", C.c_void_p)]


class _FileInformation(C.Structure):
    _fields_ = [("attributes", C.c_uint32), ("creation", C.c_uint32 * 2),
                ("access", C.c_uint32 * 2), ("write", C.c_uint32 * 2),
                ("volume", C.c_uint32), ("size_high", C.c_uint32),
                ("size_low", C.c_uint32), ("links", C.c_uint32),
                ("index_high", C.c_uint32), ("index_low", C.c_uint32)]


def _kernel32():
    """Load only on native Windows and declare every ABI explicitly."""
    api = C.WinDLL("kernel32", use_last_error=True)
    handle, dword, boolean = C.c_void_p, C.c_uint32, C.c_int
    definitions = {
        "CreateFileW": ([C.c_wchar_p, dword, dword, C.c_void_p, dword, dword, handle], handle),
        "CreateEventW": ([C.c_void_p, boolean, boolean, C.c_wchar_p], handle),
        "ReadDirectoryChangesW": ([handle, C.c_void_p, dword, boolean, dword,
                                   C.POINTER(dword), C.POINTER(_Overlapped), C.c_void_p], boolean),
        "GetOverlappedResult": ([handle, C.POINTER(_Overlapped), C.POINTER(dword), boolean], boolean),
        "CancelIoEx": ([handle, C.POINTER(_Overlapped)], boolean),
        "ResetEvent": ([handle], boolean),
        "CloseHandle": ([handle], boolean),
        "GetFileInformationByHandle": ([handle, C.POINTER(_FileInformation)], boolean),
    }
    for name, (arguments, result) in definitions.items():
        function = getattr(api, name)
        function.argtypes, function.restype = arguments, result
    return api


async def _local(function, *args):
    """Finite local work retains ownership when its awaiter is cancelled."""
    result, cancelled = await _settle(asyncio.create_task(asyncio.to_thread(function, *args)))
    if cancelled:
        raise asyncio.CancelledError
    return result


class WindowsDirectoryWatcher:
    """One parent HANDLE, event, aligned buffer and OVERLAPPED at a time."""

    def __init__(self, source: InventorySource, *, api=None, get_error=None) -> None:
        self.source = source
        self.api = api if api is not None else _kernel32()
        self._error = get_error if get_error is not None else C.get_last_error
        self.handle = self.event = None
        self.overlapped = _Overlapped()
        self.buffer = (C.c_uint32 * 8192)()
        self.pending = self.stopping = self.needs_rebuild = False
        self._identity = None
        self.shutdown_deadline: float | None = None
        self._retained = False

    def _open(self):
        handle = self.api.CreateFileW(str(self.source.path.parent), 1, 7, None, 3,
                                      0x02000000 | 0x40000000, None)
        if handle is None or handle == C.c_void_p(-1).value:
            raise StartupError("WATCH_UNAVAILABLE")
        return handle

    def _identify(self, handle):
        info = _FileInformation()
        if not self.api.GetFileInformationByHandle(handle, C.byref(info)):
            raise StartupError("WATCH_UNAVAILABLE")
        return info.volume, info.index_high, info.index_low

    def _path_identity(self):
        # This short-lived handle belongs only to this finite worker.
        handle = self._open()
        try:
            return self._identify(handle)
        finally:
            self.api.CloseHandle(handle)

    def _arm(self):
        if self.stopping:
            return
        if not self.api.ResetEvent(self.event):
            raise StartupError("WATCH_UNAVAILABLE")
        count = C.c_uint32()
        result = self.api.ReadDirectoryChangesW(
            self.handle, self.buffer, C.sizeof(self.buffer), False, 0x11F,
            C.byref(count), C.byref(self.overlapped), None)
        if not result and self._error() != 997:  # ERROR_IO_PENDING
            raise StartupError("WATCH_UNAVAILABLE")
        self.pending = True

    def start(self) -> None:
        if self.handle is not None or self.stopping:
            raise StartupError("WATCH_UNAVAILABLE")
        try:
            self.handle = self._open()
            self._identity = self._identify(self.handle)
            self.event = self.api.CreateEventW(None, True, False, None)
            if not self.event:
                raise StartupError("WATCH_UNAVAILABLE")
            self.overlapped.hEvent = self.event
            self._arm()
        except BaseException:
            # _arm failure has not submitted any pending kernel request.
            self._close_handles()
            raise

    def _completion(self) -> tuple[bool, int, int]:
        count = C.c_uint32()
        if self.api.GetOverlappedResult(self.handle, C.byref(self.overlapped), C.byref(count), False):
            self.pending = False
            return True, count.value, 0
        error = self._error()
        if error == 996:  # IO_INCOMPLETE: buffer/OVERLAPPED still kernel-owned
            return False, 0, error
        self.pending = False
        return True, 0, error

    def poll_nowait(self) -> WatchHint:
        if self.stopping or not self.pending:
            return WatchHint.NONE
        complete, count, error = self._completion()
        if not complete:
            return WatchHint.NONE
        if error and error != 1022:  # NOTIFY_ENUM_DIR requests a full rescan
            return WatchHint.REBUILD
        hint = (WatchHint.RESCAN if error or not count or count > C.sizeof(self.buffer)
                else _windows_batch(C.string_at(self.buffer, count), self.source.path.name))
        try:
            self._arm()
        except Exception:
            return WatchHint.REBUILD
        return hint

    async def check_identity(self) -> bool:
        try:
            return await _local(self._path_identity) == self._identity
        except Exception:
            return False

    def begin_stopping(self) -> None:
        if self.stopping:
            return
        self.stopping = True
        if self.pending:
            # NOT_FOUND is a completion race, not evidence the request is finished.
            self.api.CancelIoEx(self.handle, C.byref(self.overlapped))

    def _close_handles(self):
        if self.event:
            self.api.CloseHandle(self.event)
        self.event = None
        if self.handle is not None:
            self.api.CloseHandle(self.handle)
            self.handle = None

    async def aclose(self, deadline: float) -> bool:
        self.begin_stopping()
        if self._retained:
            return False
        while self.pending:
            if self.shutdown_deadline is not None:
                deadline = min(deadline, self.shutdown_deadline)
            complete, _, _ = self._completion()
            if complete:
                break
            if time.monotonic() >= deadline:
                self._retained = True
                _PENDING_WINDOWS.append(self)
                return False
            await asyncio.sleep(min(0.05, max(0, deadline - time.monotonic())))
        self._close_handles()
        return True


class LinuxDirectoryWatcher:
    """A nonblocking CLOEXEC inotify instance watching the fixed parent path."""

    def __init__(self, source: InventorySource, *, api=None) -> None:
        self.source = source
        self.api = api if api is not None else C.CDLL(None, use_errno=True)
        self.api.inotify_init1.argtypes = [C.c_int]
        self.api.inotify_init1.restype = C.c_int
        self.api.inotify_add_watch.argtypes = [C.c_int, C.c_char_p, C.c_uint32]
        self.api.inotify_add_watch.restype = C.c_int
        self.fd = None
        self.wd = -1
        self.stopping = self.needs_rebuild = False
        self._identity = None

    def _path_identity(self):
        info = self.source.path.parent.stat()
        return info.st_dev, info.st_ino

    def start(self) -> None:
        if self.fd is not None or self.stopping:
            raise StartupError("WATCH_UNAVAILABLE")
        try:
            before = self._path_identity()
            fd = self.api.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if fd < 0:
                raise StartupError("WATCH_UNAVAILABLE")
            self.fd = fd
            self.wd = self.api.inotify_add_watch(fd, os.fsencode(self.source.path.parent),
                                               0x01000FCE)
            if self.wd < 0 or self._path_identity() != before:
                raise StartupError("WATCH_UNAVAILABLE")
            self._identity = before
        except BaseException:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
            raise

    def poll_nowait(self) -> WatchHint:
        if self.stopping or self.fd is None:
            return WatchHint.NONE
        try:
            raw = os.read(self.fd, 65536)
        except (BlockingIOError, InterruptedError):
            return WatchHint.NONE
        except OSError:
            return WatchHint.REBUILD
        if not raw:
            return WatchHint.REBUILD
        hint, rebuild = _linux_batch(raw, os.fsencode(self.source.path.name), self.wd)
        self.needs_rebuild |= rebuild
        return hint

    async def check_identity(self) -> bool:
        try:
            return await _local(self._path_identity) == self._identity
        except Exception:
            return False

    def begin_stopping(self) -> None:
        self.stopping = True

    async def aclose(self, deadline: float) -> bool:
        self.begin_stopping()
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        return True


def make_directory_watcher(source: InventorySource):
    """Unknown/unavailable platforms fail closed; there is no polling fallback."""
    try:
        if sys.platform == "win32":
            return WindowsDirectoryWatcher(source)
        if sys.platform.startswith("linux"):
            return LinuxDirectoryWatcher(source)
    except Exception:
        pass
    raise StartupError("WATCH_UNAVAILABLE")

"""Owned, sequential local workers which settle before cancellation escapes."""

import asyncio
import os
import stat
import threading
import time

import anyio

from .errors import OperationError


class _Descriptor:
    """Retain an fd if wrapping it and its first close both fail."""

    def __init__(self, fd):
        self.fd = fd

    def close(self):
        os.close(self.fd)


class LocalIO:
    """Own every worker result and handle until asynchronous cleanup completes."""

    def __init__(self, context=None):
        self.deadline = getattr(context, 'deadline_monotonic', None)
        self.pending = None
        self.handles = []
        self.stopped = threading.Event()

    def check(self):
        """Stop business actions at the original absolute deadline."""
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise OperationError('OPERATION_TIMEOUT')
        if self.stopped.is_set():
            raise asyncio.CancelledError

    async def checkpoint(self):
        try:
            await anyio.lowlevel.checkpoint()
            self.check()
        except BaseException:
            self.stopped.set()
            raise

    async def call(self, action, *, adopt=None, cleanup=False):
        """Join the actual thread, adopt its result, then restore cancellation."""
        if not cleanup:
            await self.checkpoint()
        if self.pending is not None:
            raise RuntimeError('Concurrent local workers')

        def work():
            if not cleanup:
                self.check()
            return action()

        task = self.pending = asyncio.create_task(asyncio.to_thread(work))
        cancelled = None
        error = None
        result = None
        try:
            # Observe level cancellation before shielding the join itself.
            with anyio.CancelScope(shield=cleanup):
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError as exc:
                    cancelled = exc
                    self.stopped.set()
                except BaseException:
                    pass
            with anyio.CancelScope(shield=True):
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError as exc:
                        cancelled = cancelled or exc
                        self.stopped.set()
                    except BaseException:
                        break
                try:
                    result = task.result()
                except BaseException as exc:
                    error = exc
                else:
                    if adopt is not None:
                        adopt(result)
        finally:
            self.pending = None
        if cancelled is not None:
            raise cancelled
        if not cleanup:
            await self.checkpoint()
        if error is not None:
            raise error
        return result

    async def open(self, path, *, writing=False, validate=None, preflight=None, adopt=None):
        """Open and validate in one worker; close on every validation failure."""
        def action():
            if preflight is not None:
                preflight()
            flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL if writing else
                     os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            self.check()
            fd = os.open(path, flags | getattr(os, 'O_BINARY', 0), 0o600)
            stream = None
            try:
                stream = os.fdopen(fd, 'wb' if writing else 'rb')
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise OperationError('UNSUPPORTED_FILE_TYPE')
                if validate is not None:
                    validate()
                return LocalFile(self, stream, info.st_size), None
            except BaseException as error:
                try:
                    if stream is not None:
                        stream.close()
                    else:
                        os.close(fd)
                except BaseException:
                    handle = LocalFile(self, stream, 0) if stream is not None else _Descriptor(fd)
                    return handle, error
                # Preserve exclusive creation evidence even when validation fails.
                return None, error

        def own(result):
            handle, error = result
            if handle is not None:
                self.handles.append(handle)
            if adopt is not None:
                adopt(handle)
        handle, error = await self.call(action, adopt=own)
        if error is not None:
            raise error
        return handle

    async def names(self, path):
        """Enumerate at most 128 names per worker with an owned cursor."""
        cursor = None
        def own(value):
            nonlocal cursor
            cursor = value
            self.handles.append(value)
        try:
            await self.call(lambda: os.scandir(path), adopt=own)
            while True:
                def batch():
                    names = []
                    for _ in range(128):
                        entry = next(cursor, None)
                        if entry is None:
                            break
                        names.append(entry.name)
                    return names
                names = await self.call(batch)
                if not names:
                    break
                for name in names:
                    yield name
        finally:
            if cursor is not None:
                await self.call(cursor.close, cleanup=True)
                self.handles.remove(cursor)

    async def drain(self):
        """Close all adopted handles, continuing after an individual failure."""
        first = None
        for handle in tuple(reversed(self.handles)):
            try:
                if isinstance(handle, LocalFile):
                    await handle.close()
                else:
                    await self.call(handle.close, cleanup=True)
                    self.handles.remove(handle)
            except Exception as exc:
                first = first or exc
        if first is not None:
            raise first


class LocalFile:
    """A binary stream exclusively operated through its LocalIO owner."""

    def __init__(self, owner, stream, size):
        self.owner, self.stream, self.size = owner, stream, size

    async def read(self, size):
        return await self.owner.call(lambda: self.stream.read(min(size, 131072)))

    async def write_all(self, data):
        def action():
            remaining = memoryview(data)
            while remaining:
                chunk = remaining[:131072]
                self.owner.check()
                count = self.stream.write(chunk)
                if count is None or count <= 0 or count > len(chunk):
                    raise OSError('Invalid short write')
                remaining = remaining[count:]
        await self.owner.call(action)

    async def close(self):
        if self in self.owner.handles:
            await self.owner.call(self.stream.close, cleanup=True)
            self.owner.handles.remove(self)

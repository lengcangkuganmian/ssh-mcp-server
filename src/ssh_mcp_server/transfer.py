"""Sequential SFTP and native SCP transfers with per-file staged publication."""

import asyncio
from contextlib import asynccontextmanager
import ntpath
import os
from pathlib import Path
import posixpath
import re
import stat
import sys
import time
from uuid import uuid4

import asyncssh

from .errors import OperationError
from .models import TransferData
from .operations import OperationOutcome, TransferCounts, _settle
from .ssh import validate_scp_path


class TransferState:
    def __init__(self, direction, protocol):
        self.direction, self.protocol = direction, protocol
        self.files = self.dirs = self.bytes = self.links = 0
        self.uncertain = False

    def result(self, context, code=None):
        partial = bool(code and (self.files or self.dirs or self.links or self.uncertain))
        data = TransferData(direction=self.direction, protocol=self.protocol,
                            files_transferred=self.files, directories_created=self.dirs,
                            bytes_transferred=self.bytes, skipped_links=self.links,
                            partial=partial, duration_ms=max(0, int((time.monotonic() - context.started_monotonic) * 1000)))
        return OperationOutcome(data=data, error_code=code, partial=partial,
                                transfer_counts=TransferCounts(self.files, self.dirs, self.bytes, self.links))


def _local_kind(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
        return 'link'
    if stat.S_ISDIR(info.st_mode):
        return 'dir'
    if stat.S_ISREG(info.st_mode):
        return 'file'
    return 'other'


def _component(name):
    if (not name or name in {'.', '..'} or any(c in name for c in '/\\:\x00')
            or name[-1] in ' . ' or any(ord(c) < 32 or c in '<>"|?*' for c in name)
            or ntpath.splitdrive(name)[0]
            or re.fullmatch(r'(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?', name)):
        raise OperationError('PATH_TYPE_CONFLICT')
    return name


def _remote_path(path):
    if '\\' in path:
        raise OperationError('INVALID_ARGUMENT')
    return path.rstrip('/') or '/'


async def _remote_kind(sftp, path):
    try:
        info = await sftp.lstat(path)
    except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath):
        return None
    mode = info.permissions
    if mode is not None:
        if stat.S_ISLNK(mode): return 'link'
        if stat.S_ISDIR(mode): return 'dir'
        if stat.S_ISREG(mode): return 'file'
        if stat.S_IFMT(mode): return 'other'
    if info.type == asyncssh.FILEXFER_TYPE_SYMLINK: return 'link'
    if info.type == asyncssh.FILEXFER_TYPE_DIRECTORY: return 'dir'
    if info.type == asyncssh.FILEXFER_TYPE_REGULAR: return 'file'
    return 'other'


def _local_parents(path):
    path = Path(path).absolute()
    for parent in reversed(path.parents):
        kind = _local_kind(parent)
        if kind is None: raise OperationError('PATH_NOT_FOUND')
        if kind != 'dir': raise OperationError('PATH_TYPE_CONFLICT')


async def _remote_parents(sftp, path):
    parent = posixpath.dirname(path) or '.'
    parents = []
    while parent not in ('', '.', '/'):
        parents.append(parent)
        next_parent = posixpath.dirname(parent)
        if next_parent == parent: break
        parent = next_parent
    parents.append(parent or '.')
    for item in reversed(parents):
        kind = await _remote_kind(sftp, item)
        if kind is None: raise OperationError('PATH_NOT_FOUND')
        if kind != 'dir': raise OperationError('PATH_TYPE_CONFLICT')


async def _ack(process):
    data = await process.stdout.readexactly(1)
    if data != b'\0':
        raise OperationError('REMOTE_IO_FAILED')


async def _finish_process(process, lease):
    process.close()
    try:
        async with asyncio.timeout(1):
            await process.wait_closed()
    except Exception:
        await lease.invalidate()


async def _probe(lease):
    try:
        process = await lease.open_scp('f', '/.ssh-mcp-probe-' + uuid4().hex)
    except asyncssh.ChannelOpenError:
        raise OperationError('PROTOCOL_UNAVAILABLE') from None
    try:
        try:
            process.stdin.write(b'\0')
            first = await process.stdout.read(1)
        except (OSError, asyncssh.Error):
            first = b''
        if first in (b'\1', b'\2'):
            return
        stderr_task = asyncio.create_task(process.stderr.read(4096))
        try:
            await process.wait_closed()
            diagnostic = (await stderr_task).lower()
        finally:
            if not stderr_task.done():
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)
        missing = (b'scp' in diagnostic and (
            b'command not found' in diagnostic or b'not recognized as an internal' in diagnostic
            or b'is not recognized as the name of a cmdlet' in diagnostic
            or b'not found' in diagnostic and b'scp:' in diagnostic))
        if process.exit_status in (127, 9009) or (process.exit_status == 1 and missing):
            raise OperationError('PROTOCOL_UNAVAILABLE')
        raise OperationError('REMOTE_IO_FAILED')
    finally:
        _, cancelled = await _settle(asyncio.create_task(_finish_process(process, lease)))
        if cancelled: raise asyncio.CancelledError


async def _scp_send(lease, remote, file, size, name):
    process = await lease.open_scp('t', remote)
    try:
        await _ack(process)
        process.stdin.write(f'C0600 {size} {name}\n'.encode('utf-8'))
        await _ack(process)
        remaining = size
        while remaining:
            chunk = file.read(min(131072, remaining))
            if not chunk: raise OperationError('LOCAL_IO_FAILED')
            process.stdin.write(chunk)
            await process.stdin.drain()
            remaining -= len(chunk)
        process.stdin.write(b'\0')
        await _ack(process)
        process.stdin.write_eof()
        await process.wait_closed()
        if process.exit_status != 0: raise OperationError('REMOTE_IO_FAILED')
    finally:
        _, cancelled = await _settle(asyncio.create_task(_finish_process(process, lease)))
        if cancelled: raise asyncio.CancelledError


async def _scp_receive(lease, remote, file, expected):
    process = await lease.open_scp('f', remote)
    try:
        process.stdin.write(b'\0')
        header = bytearray()
        while len(header) <= 4096:
            byte = await process.stdout.readexactly(1)
            header.extend(byte)
            if byte == b'\n': break
        header = bytes(header)
        if len(header) > 4096 or not header.endswith(b'\n'):
            raise OperationError('REMOTE_IO_FAILED')
        match = re.fullmatch(rb'C[0-7]{4} ([0-9]{1,20}) ([^\r\n]+)\n', header)
        if not match or match.group(2) != expected.encode('utf-8'):
            raise OperationError('REMOTE_IO_FAILED')
        size = int(match.group(1))
        process.stdin.write(b'\0')
        remaining = size
        while remaining:
            chunk = await process.stdout.read(min(131072, remaining))
            if not chunk: raise OperationError('REMOTE_IO_FAILED')
            file.write(chunk)
            remaining -= len(chunk)
        await _ack(process)
        process.stdin.write(b'\0')
        process.stdin.write_eof()
        await process.wait_closed()
        if process.exit_status != 0: raise OperationError('REMOTE_IO_FAILED')
        return size
    finally:
        _, cancelled = await _settle(asyncio.create_task(_finish_process(process, lease)))
        if cancelled: raise asyncio.CancelledError


class TransferService:
    def __init__(self, catalog, sessions, runner):
        self.catalog, self.sessions, self.runner = catalog, sessions, runner
        self.lock = asyncio.Lock()

    def _budget(self):
        deadline = self.runner.shutdown_deadline if self.runner else None
        return min(1.0, max(0.0, deadline - time.monotonic())) if deadline is not None else 1.0

    @asynccontextmanager
    async def _file(self, sftp, lease, *args, **kwargs):
        remote = await sftp.open(*args, **kwargs)
        try:
            yield remote
        finally:
            active_error = sys.exc_info()[0] is not None
            async def close():
                try:
                    async with asyncio.timeout(self._budget()):
                        await remote.close()
                except Exception:
                    await lease.invalidate()
                    if not active_error:
                        raise OperationError('REMOTE_IO_FAILED') from None
            _, cancelled = await _settle(asyncio.create_task(close()))
            if cancelled:
                raise asyncio.CancelledError

    async def _publish(self, sftp, lease, temp, target, overwrite, state, size):
        async def commit():
            try:
                async with asyncio.timeout(self._budget()):
                    if overwrite:
                        await sftp.posix_rename(temp, target)
                    else:
                        await sftp.rename(temp, target)
                state.files += 1
                state.bytes += size
            except TimeoutError:
                state.uncertain = True
                await lease.invalidate()
                raise OperationError('REMOTE_IO_FAILED') from None
            except asyncssh.SFTPFileAlreadyExists:
                raise OperationError('TARGET_EXISTS') from None
            except (asyncssh.SFTPConnectionLost, asyncssh.ConnectionLost, OSError):
                state.uncertain = True
                await lease.invalidate()
                raise OperationError('REMOTE_IO_FAILED') from None
        _, cancelled = await _settle(asyncio.create_task(commit()))
        if cancelled:
            raise asyncio.CancelledError

    async def execute(self, request, context, state):
        self.catalog.require_node(request.name)
        try:
            if request.protocol == 'scp':
                validate_scp_path(request.remote_path)
            remote_path = _remote_path(request.remote_path)
            async with self.lock:
                lease = await self.sessions.acquire(request.name, context)
                sftp = await lease.open_sftp()
                try:
                    if request.protocol == 'scp':
                        await _probe(lease)
                    if state.direction == 'upload':
                        await self._upload(sftp, lease, Path(request.local_path), remote_path, request, state)
                    else:
                        await self._download(sftp, lease, remote_path, Path(request.local_path), request, state)
                finally:
                    sftp.exit()
                    async def close():
                        try:
                            async with asyncio.timeout(self._budget()):
                                await sftp.wait_closed()
                        except Exception:
                            await lease.invalidate()
                    _, cancelled = await _settle(asyncio.create_task(close()))
                    if cancelled: raise asyncio.CancelledError
        except OperationError as error:
            return state.result(context, error.code)
        except asyncio.CancelledError:
            raise
        except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath, FileNotFoundError):
            return state.result(context, 'PATH_NOT_FOUND')
        except (asyncssh.Error, asyncio.IncompleteReadError, BrokenPipeError, ConnectionError):
            return state.result(context, 'REMOTE_IO_FAILED')
        except OSError:
            return state.result(context, 'LOCAL_IO_FAILED')
        return state.result(context)

    async def _upload(self, sftp, lease, source, target, req, state):
        kind = _local_kind(source)
        if kind is None: raise OperationError('PATH_NOT_FOUND')
        if kind == 'link':
            state.links += 1
            return
        if kind == 'other': raise OperationError('UNSUPPORTED_FILE_TYPE')
        if kind == 'dir' and not req.recursive: raise OperationError('RECURSIVE_REQUIRED')
        await _remote_parents(sftp, target)
        existing = await _remote_kind(sftp, target)
        if kind == 'dir':
            if existing is None:
                await sftp.mkdir(target)
                state.dirs += 1
            elif existing != 'dir': raise OperationError('PATH_TYPE_CONFLICT')
            for entry in os.scandir(source):
                _component(entry.name)
                await self._upload(sftp, lease, source / entry.name, posixpath.join(target, entry.name), req, state)
            return
        if existing not in (None, 'file'): raise OperationError('PATH_TYPE_CONFLICT')
        if existing == 'file' and not req.overwrite: raise OperationError('TARGET_EXISTS')
        temp = posixpath.join(posixpath.dirname(target), '.ssh-mcp-' + uuid4().hex)
        owned = False
        try:
            async with self._file(sftp, lease, temp, 'xb', attrs=asyncssh.SFTPAttrs(permissions=0o600), encoding=None) as remote:
                owned = True
                flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
                fd = os.open(source, flags)
                with os.fdopen(fd, 'rb') as local:
                    info = os.fstat(local.fileno())
                    if not stat.S_ISREG(info.st_mode) or _local_kind(source) != 'file':
                        raise OperationError('UNSUPPORTED_FILE_TYPE')
                    size = info.st_size
                    if req.protocol == 'sftp':
                        size = 0
                        while chunk := local.read(131072):
                            await remote.write(chunk)
                            size += len(chunk)
                    else:
                        async with asyncio.timeout(self._budget()):
                            await remote.close()
                        await _scp_send(lease, temp, local, size, _component(source.name))
            await _remote_parents(sftp, target)
            existing = await _remote_kind(sftp, target)
            if existing not in (None, 'file'): raise OperationError('PATH_TYPE_CONFLICT')
            if existing and not req.overwrite: raise OperationError('TARGET_EXISTS')
            await self._publish(sftp, lease, temp, target, req.overwrite, state, size)
            owned = False
        finally:
            if owned and not state.uncertain:
                async def cleanup():
                    try:
                        async with asyncio.timeout(self._budget()): await sftp.remove(temp)
                    except Exception: pass
                _, cancelled = await _settle(asyncio.create_task(cleanup()))
                if cancelled: raise asyncio.CancelledError

    async def _download(self, sftp, lease, source, target, req, state):
        kind = await _remote_kind(sftp, source)
        if kind is None: raise OperationError('PATH_NOT_FOUND')
        if kind == 'link':
            state.links += 1
            return
        if kind == 'other': raise OperationError('UNSUPPORTED_FILE_TYPE')
        if kind == 'dir' and not req.recursive: raise OperationError('RECURSIVE_REQUIRED')
        _local_parents(target)
        existing = _local_kind(target)
        if kind == 'dir':
            if existing is None:
                target.mkdir()
                state.dirs += 1
            elif existing != 'dir': raise OperationError('PATH_TYPE_CONFLICT')
            async for entry in sftp.scandir(source):
                name = entry.filename
                if isinstance(name, bytes): name = name.decode('utf-8')
                if name in ('.', '..'): continue
                _component(name)
                await self._download(sftp, lease, posixpath.join(source, name), target / name, req, state)
            return
        if existing not in (None, 'file'): raise OperationError('PATH_TYPE_CONFLICT')
        if existing and not req.overwrite: raise OperationError('TARGET_EXISTS')
        temp = target.parent / ('.ssh-mcp-' + uuid4().hex)
        owned = False
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
            owned = True
            with os.fdopen(fd, 'wb') as local:
                if await _remote_kind(sftp, source) != 'file': raise OperationError('UNSUPPORTED_FILE_TYPE')
                if req.protocol == 'sftp':
                    size = 0
                    async with self._file(sftp, lease, source, 'rb', encoding=None) as remote:
                        while chunk := await remote.read(131072):
                            local.write(chunk)
                            size += len(chunk)
                else:
                    size = await _scp_receive(lease, source, local, _component(posixpath.basename(source)))
            _local_parents(target)
            existing = _local_kind(target)
            if existing not in (None, 'file'): raise OperationError('PATH_TYPE_CONFLICT')
            if existing and not req.overwrite: raise OperationError('TARGET_EXISTS')
            if req.overwrite:
                os.replace(temp, target)
                owned = False
            else:
                try: os.link(temp, target)
                except FileExistsError: raise OperationError('TARGET_EXISTS') from None
            state.files += 1
            state.bytes += size
        finally:
            if owned:
                try: os.unlink(temp)
                except OSError: pass

"""Sequential SFTP and native SCP transfers with per-file staged publication."""

import asyncio
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import replace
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
import anyio

from .errors import OperationError
from .local_io import LocalIO
from .models import TransferData
from .operations import OperationOutcome, TransferCounts, _settle
from .ssh import validate_scp_path


async def _owned(action):
    """Observe cleanup errors as values so cancellation keeps its priority."""
    async def capture():
        try:
            return await action, None
        except BaseException as error:
            return None, error
    (result, error), cancelled = await _settle(asyncio.create_task(capture()))
    if cancelled:
        raise asyncio.CancelledError
    await anyio.lowlevel.checkpoint_if_cancelled()
    if error is not None:
        raise error
    return result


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
    # Keep every traversed component, including links preceding '..'.
    raw = os.fspath(path)
    if not os.path.isabs(raw):
        raw = os.path.join(os.getcwd(), raw)
    drive, tail = os.path.splitdrive(raw)
    separators = '/\\' if os.name == 'nt' else '/'
    tail = tail.rstrip(separators) or (os.sep if tail else '')
    parts = re.split(r'[/\\]+', tail) if os.name == 'nt' else tail.split('/')
    current = drive + os.sep if tail.startswith(('/', '\\')) else drive
    parents = [current]
    for part in parts[:-1]:
        if part:
            current = os.path.join(current, part)
            parents.append(current)
    for parent in parents:
        kind = _local_kind(Path(parent))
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


async def _finish_process(process, lease, failed=False):
    deadline = time.monotonic() + 1
    manager = getattr(lease, '_manager', None)
    shutdown = getattr(manager, 'shutdown_deadline', None)
    if shutdown is not None:
        deadline = min(deadline, shutdown)
    try:
        if failed:
            try:
                process.terminate()
            except Exception:
                pass
        process.close()
        async with asyncio.timeout_at(deadline):
            await process.wait_closed()
    except Exception:
        retire = getattr(lease, '_retire_and_wait', lease.invalidate)
        await retire()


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
        await _owned(_finish_process(process, lease, sys.exc_info()[0] is not None))


async def _scp_send(lease, remote, file, size, name):
    process = await lease.open_scp('t', remote)
    try:
        await _ack(process)
        process.stdin.write(f'C0600 {size} {name}\n'.encode('utf-8'))
        await _ack(process)
        remaining = size
        while remaining:
            chunk = await file.read(min(131072, remaining))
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
        await _owned(_finish_process(process, lease, sys.exc_info()[0] is not None))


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
            await file.write_all(chunk)
            remaining -= len(chunk)
        await _ack(process)
        process.stdin.write(b'\0')
        process.stdin.write_eof()
        await process.wait_closed()
        if process.exit_status != 0: raise OperationError('REMOTE_IO_FAILED')
        return size
    finally:
        await _owned(_finish_process(process, lease, sys.exc_info()[0] is not None))


class TransferService:
    def __init__(self, catalog, sessions, runner):
        self.sessions, self.runner = sessions, runner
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
                    await getattr(lease, '_retire_and_wait', lease.invalidate)()
                    if not active_error:
                        raise OperationError('REMOTE_IO_FAILED') from None
            await _owned(close())

    async def _publish(self, sftp, lease, temp, target, overwrite, state, size, item=None, deadline=None):
        async def commit():
            try:
                if deadline is not None and time.monotonic() >= deadline:
                    raise OperationError('OPERATION_TIMEOUT')
                async with asyncio.timeout(self._budget()):
                    if overwrite:
                        await sftp.posix_rename(temp, target)
                    else:
                        await sftp.rename(temp, target)
                if item is not None:
                    item['owned'] = False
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
        await _owned(commit())

    async def _close_sftp(self, sftp, lease):
        try:
            sftp.exit()
            async with asyncio.timeout(self._budget()):
                await sftp.wait_closed()
        except Exception:
            await lease._retire_and_wait()

    async def _cleanup(self, io, ledger, sftp, lease, context, state, active_error):
        """Settle local handles, then clean only confirmed owned staging names."""
        failed = False
        try:
            await io.drain()
        except Exception:
            failed = True
        for item in ledger:
            if item['owned'] and 'local' in item:
                try:
                    await io.call(lambda: os.unlink(item['local']), cleanup=True)
                    item['owned'] = False
                except FileNotFoundError:
                    item['owned'] = False
                except Exception:
                    failed = True
        remote = [item for item in ledger if item['owned'] and 'remote' in item]
        stack = AsyncExitStack()
        cleanup_sftp = None
        try:
            if remote:
                deadline = time.monotonic() + self._budget()
                async with asyncio.timeout_at(deadline):
                    client = sftp
                    if not lease._handle.usable():
                        await self._close_sftp(sftp, lease)
                        sftp = None
                        await lease.aclose()
                        cleanup_context = replace(context, deadline_monotonic=deadline,
                                                  cleanup=stack, terminal=False)
                        cleanup_lease = await self.sessions.acquire(context.binding, cleanup_context)
                        client = cleanup_sftp = await cleanup_lease.open_sftp()
                    for item in remote:
                        path = item['remote']
                        await _remote_parents(client, path)
                        kind = await _remote_kind(client, path)
                        if kind is not None:
                            if kind != 'file':
                                raise OperationError('PATH_TYPE_CONFLICT')
                            if time.monotonic() >= deadline:
                                raise TimeoutError
                            await client.remove(path)
                        item['owned'] = False
        except Exception:
            failed = True
        finally:
            if cleanup_sftp is not None:
                await self._close_sftp(cleanup_sftp, cleanup_lease)
            await stack.aclose()
            if sftp is not None:
                await self._close_sftp(sftp, lease)
        if failed:
            state.uncertain = True
            if not active_error:
                raise OperationError('LOCAL_IO_FAILED' if not remote else 'REMOTE_IO_FAILED')

    async def execute(self, request, context, state):
        if context.binding is None:
            raise OperationError('INTERNAL_ERROR')
        context.binding.require_node(request.name)
        try:
            if request.protocol == 'scp':
                validate_scp_path(request.remote_path)
            remote_path = _remote_path(request.remote_path)
            async with self.lock:
                io = LocalIO(context)
                ledger = []
                lease = sftp = None
                try:
                    if state.direction == 'upload':
                        await io.call(lambda: _local_parents(request.local_path))
                    await io.checkpoint()
                    lease = await self.sessions.acquire(context.binding, context)
                    sftp = await lease.open_sftp()
                    if state.direction == 'download':
                        await _remote_parents(sftp, remote_path)
                    await io.checkpoint()
                    if request.protocol == 'scp':
                        await _probe(lease)
                    if state.direction == 'upload':
                        await self._upload(sftp, lease, Path(request.local_path), remote_path,
                                           request, state, io, ledger)
                    else:
                        await self._download(sftp, lease, remote_path, Path(request.local_path),
                                             request, state, io, ledger)
                finally:
                    active_error = sys.exc_info()[0] is not None
                    await _owned(self._cleanup(io, ledger, sftp, lease, context, state, active_error))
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

    async def _close_local(self, local, state, active_error):
        async def close():
            try:
                await local.close()
            except Exception:
                state.uncertain = True
                if not active_error:
                    raise OperationError('LOCAL_IO_FAILED') from None
        await _owned(close())

    async def _upload(self, sftp, lease, source, target, req, state, io=None, ledger=None):
        if io is None:
            io = LocalIO()
            try:
                return await self._upload(sftp, lease, source, target, req, state, io, [])
            finally:
                await _owned(io.drain())
        await io.call(lambda: _local_parents(source))
        kind = await io.call(lambda: _local_kind(source))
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
                await io.call(lambda: _local_parents(source))
                if await io.call(lambda: _local_kind(source)) != 'dir':
                    raise OperationError('PATH_TYPE_CONFLICT')
                await _remote_parents(sftp, target)
                await io.checkpoint()
                try:
                    await sftp.mkdir(target)
                except (asyncio.CancelledError, asyncssh.ConnectionLost,
                        asyncssh.SFTPConnectionLost, OSError):
                    state.uncertain = True
                    raise
                state.dirs += 1
            elif existing != 'dir': raise OperationError('PATH_TYPE_CONFLICT')
            async with aclosing(io.names(source)) as names:
                async for name in names:
                    _component(name)
                    await self._upload(sftp, lease, source / name, posixpath.join(target, name),
                                       req, state, io, ledger)
            return
        if existing not in (None, 'file'): raise OperationError('PATH_TYPE_CONFLICT')
        if existing == 'file' and not req.overwrite: raise OperationError('TARGET_EXISTS')
        def validate():
            _local_parents(source)
            if _local_kind(source) != 'file':
                raise OperationError('UNSUPPORTED_FILE_TYPE')
        local = await io.open(source, validate=validate)
        try:
            temp = posixpath.join(posixpath.dirname(target), '.ssh-mcp-' + uuid4().hex)
            item = {'remote': temp, 'owned': False}
            ledger.append(item)
            await _remote_parents(sftp, target)
            existing = await _remote_kind(sftp, target)
            if existing not in (None, 'file'): raise OperationError('PATH_TYPE_CONFLICT')
            if existing and not req.overwrite: raise OperationError('TARGET_EXISTS')
            await io.checkpoint()
            try:
                async with self._file(sftp, lease, temp, 'xb', attrs=asyncssh.SFTPAttrs(permissions=0o600), encoding=None) as remote:
                    item['owned'] = True
                    size = local.size
                    if req.protocol == 'sftp':
                        size = 0
                        while chunk := await local.read(131072):
                            await io.checkpoint()
                            await remote.write(chunk)
                            size += len(chunk)
                    else:
                        async with asyncio.timeout(self._budget()):
                            await remote.close()
                        await io.checkpoint()
                        await _scp_send(lease, temp, local, size, _component(source.name))
            except BaseException:
                if not item['owned'] and isinstance(sys.exception(), (asyncio.CancelledError, asyncssh.ConnectionLost, asyncssh.SFTPConnectionLost)):
                    state.uncertain = True
                raise
            await io.call(validate)
            await _remote_parents(sftp, target)
            existing = await _remote_kind(sftp, target)
            if existing not in (None, 'file'): raise OperationError('PATH_TYPE_CONFLICT')
            if existing and not req.overwrite: raise OperationError('TARGET_EXISTS')
            await io.checkpoint()
            await self._publish(sftp, lease, temp, target, req.overwrite, state, size, item, io.deadline)
            if not item['owned']:
                ledger.remove(item)
        finally:
            await self._close_local(local, state, sys.exc_info()[0] is not None)

    async def _download(self, sftp, lease, source, target, req, state, io=None, ledger=None):
        if io is None:
            io = LocalIO()
            try:
                return await self._download(sftp, lease, source, target, req, state, io, [])
            finally:
                await _owned(io.drain())
        await io.checkpoint()
        await _remote_parents(sftp, source)
        kind = await _remote_kind(sftp, source)
        if kind is None: raise OperationError('PATH_NOT_FOUND')
        if kind == 'link':
            state.links += 1
            return
        if kind == 'other': raise OperationError('UNSUPPORTED_FILE_TYPE')
        if kind == 'dir' and not req.recursive: raise OperationError('RECURSIVE_REQUIRED')
        await io.call(lambda: _local_parents(target))
        existing = await io.call(lambda: _local_kind(target))
        if kind == 'dir':
            if existing is None:
                await _remote_parents(sftp, source)
                if await _remote_kind(sftp, source) != 'dir':
                    raise OperationError('PATH_TYPE_CONFLICT')
                def created(_): state.dirs += 1
                def mkdir():
                    _local_parents(target)
                    target.mkdir()
                await io.call(mkdir, adopt=created)
            elif existing != 'dir': raise OperationError('PATH_TYPE_CONFLICT')
            async for entry in sftp.scandir(source):
                await io.checkpoint()
                name = entry.filename
                if isinstance(name, bytes): name = name.decode('utf-8')
                if name in ('.', '..'): continue
                _component(name)
                await self._download(sftp, lease, posixpath.join(source, name), target / name,
                                     req, state, io, ledger)
            return
        if existing not in (None, 'file'): raise OperationError('PATH_TYPE_CONFLICT')
        if existing and not req.overwrite: raise OperationError('TARGET_EXISTS')
        await _remote_parents(sftp, source)
        if await _remote_kind(sftp, source) != 'file':
            raise OperationError('UNSUPPORTED_FILE_TYPE')
        temp = target.parent / ('.ssh-mcp-' + uuid4().hex)
        item = {'local': temp, 'owned': False}
        ledger.append(item)
        def own(_): item['owned'] = True
        def validate_target():
            _local_parents(target)
            existing = _local_kind(target)
            if existing not in (None, 'file'): raise OperationError('PATH_TYPE_CONFLICT')
            if existing and not req.overwrite: raise OperationError('TARGET_EXISTS')
        local = await io.open(temp, writing=True, preflight=validate_target, adopt=own)
        try:
            if req.protocol == 'sftp':
                size = 0
                async with self._file(sftp, lease, source, 'rb', encoding=None) as remote:
                    while chunk := await remote.read(131072):
                        await local.write_all(chunk)
                        size += len(chunk)
            else:
                await io.checkpoint()
                size = await _scp_receive(lease, source, local, _component(posixpath.basename(source)))
        finally:
            await self._close_local(local, state, sys.exc_info()[0] is not None)
        await _remote_parents(sftp, source)
        if await _remote_kind(sftp, source) != 'file':
            raise OperationError('UNSUPPORTED_FILE_TYPE')
        await io.call(validate_target)
        def publish():
            try:
                if req.overwrite: os.replace(temp, target)
                else: os.link(temp, target)
            except FileExistsError:
                raise OperationError('TARGET_EXISTS') from None
        def published(_):
            if req.overwrite: item['owned'] = False
            state.files += 1
            state.bytes += size
        await io.call(publish, adopt=published)
        if item['owned']:
            def removed(_): item['owned'] = False
            await io.call(lambda: os.unlink(temp), adopt=removed)
        ledger.remove(item)

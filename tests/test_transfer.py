"""Transfer boundary and protocol regression tests."""
import asyncio
import io
from types import SimpleNamespace

import pytest

from ssh_mcp_server.errors import OperationError
from ssh_mcp_server.ssh import validate_scp_path
from ssh_mcp_server.transfer import _component, _local_kind, _scp_receive

pytestmark = pytest.mark.async_runtime


@pytest.mark.parametrize('name', ['', '..', '.', '../x', '/etc/passwd', 'C:bad', 'a\\b', 'NUL.txt', 'a.', 'a '])
def test_malicious_remote_component_rejected(name):
    with pytest.raises(OperationError):
        _component(name)


@pytest.mark.parametrize('path', ['-option', '/x;id', '/x$(id)', '/x`id`', '/x%PATH%', '/a\\b', '/x\nnext', '/x"bad'])
def test_unsafe_scp_path_rejected(path):
    with pytest.raises(OperationError, match='SCP_PATH_UNSUPPORTED'):
        validate_scp_path(path)


def test_scp_header_cannot_choose_destination():
    class Writer:
        def write(self, value): pass
        def write_eof(self): pass
    class Process:
        def __init__(self):
            self.stdout = asyncio.StreamReader()
            self.stdout.feed_data(b'C0644 3 ../outside\nabc\0')
            self.stdout.feed_eof()
            self.stdin = Writer()
        def close(self): pass
        async def wait_closed(self): pass
    class Lease:
        async def open_scp(self, *args): return Process()
        async def invalidate(self): pass
    async def scenario():
        output = io.BytesIO()
        with pytest.raises(OperationError, match='REMOTE_IO_FAILED'):
            await _scp_receive(Lease(), '/safe', output, 'safe')
        assert output.getvalue() == b''
    asyncio.run(scenario())


def test_windows_reparse_point_is_link(monkeypatch):
    import ssh_mcp_server.transfer as transfer
    monkeypatch.setattr(transfer.os, 'lstat', lambda p: SimpleNamespace(st_mode=0o100644, st_file_attributes=0x400))
    assert _local_kind('anything') == 'link'


def test_source_link_skipped_without_touching_target(monkeypatch, tmp_path):
    import ssh_mcp_server.transfer as transfer
    monkeypatch.setattr(transfer, '_local_kind', lambda path: 'link')
    service = transfer.TransferService(None, None, None)
    state = transfer.TransferState('upload', 'sftp')
    async def scenario():
        await service._upload(None, None, tmp_path / 'link', '/target', SimpleNamespace(recursive=True), state)
        assert state.links == 1 and state.files == state.dirs == 0
    asyncio.run(scenario())


def test_target_parent_link_rejected(monkeypatch, tmp_path):
    import ssh_mcp_server.transfer as transfer
    parent = tmp_path / 'link'
    monkeypatch.setattr(transfer, '_local_kind', lambda path: 'link' if path == parent else 'dir')
    with pytest.raises(OperationError, match='PATH_TYPE_CONFLICT'):
        transfer._local_parents(parent / 'file')


def test_malicious_enumeration_stops_before_path_join(tmp_path, monkeypatch):
    import ssh_mcp_server.transfer as transfer
    class SFTP:
        async def scandir(self, path):
            yield SimpleNamespace(filename='../../escape')
    async def remote_kind(sftp, path): return 'dir'
    monkeypatch.setattr(transfer, '_remote_kind', remote_kind)
    service = transfer.TransferService(None, None, None)
    state = transfer.TransferState('download', 'sftp')
    async def scenario():
        with pytest.raises(OperationError, match='PATH_TYPE_CONFLICT'):
            await service._download(SFTP(), None, '/source', tmp_path / 'target', SimpleNamespace(recursive=True), state)
        assert state.dirs == 1 and not (tmp_path.parent / 'escape').exists()
    asyncio.run(scenario())


def test_remote_source_and_target_links(monkeypatch, tmp_path):
    import ssh_mcp_server.transfer as transfer
    source = tmp_path / 'source'
    source.write_bytes(b'unchanged')
    async def link(sftp, path): return 'link'
    async def parents(sftp, path): pass
    monkeypatch.setattr(transfer, '_remote_kind', link)
    monkeypatch.setattr(transfer, '_remote_parents', parents)
    service = transfer.TransferService(None, None, None)
    async def scenario():
        state = transfer.TransferState('download', 'sftp')
        await service._download(None, None, '/source-link', tmp_path / 'out', SimpleNamespace(recursive=False), state)
        assert state.links == 1 and not (tmp_path / 'out').exists()
        with pytest.raises(OperationError, match='PATH_TYPE_CONFLICT'):
            await service._upload(None, None, source, '/target-link', SimpleNamespace(recursive=False, overwrite=True), state)
        assert source.read_bytes() == b'unchanged'
    asyncio.run(scenario())


@pytest.mark.parametrize('status,diagnostic,code', [
    (127, b'', 'PROTOCOL_UNAVAILABLE'), (9009, b'', 'PROTOCOL_UNAVAILABLE'),
    (1, b'scp: command not found', 'PROTOCOL_UNAVAILABLE'),
    (1, b"scp is not recognized as the name of a cmdlet", 'PROTOCOL_UNAVAILABLE'),
    (1, b'permission denied', 'REMOTE_IO_FAILED'),
])
def test_probe_missing_classification(status, diagnostic, code):
    from ssh_mcp_server.transfer import _probe
    class Stream:
        async def read(self, size): return diagnostic if size > 1 else b''
    class Process:
        stdout = Stream()
        stderr = Stream()
        stdin = SimpleNamespace(write=lambda data: None)
        exit_status = status
        def close(self): pass
        async def wait_closed(self): pass
    class Lease:
        async def open_scp(self, *args): return Process()
        async def invalidate(self): pass
    async def scenario():
        with pytest.raises(OperationError, match=code): await _probe(Lease())
    asyncio.run(scenario())


@pytest.mark.parametrize('action', ['read', 'write'])
def test_stalled_sftp_io_and_close_bounded(action):
    from ssh_mcp_server.transfer import TransferService
    class Remote:
        async def read(self, size): await asyncio.Event().wait()
        async def write(self, data): await asyncio.Event().wait()
        async def close(self): await asyncio.Event().wait()
    class SFTP:
        async def open(self, *args, **kwargs): return Remote()
    class Lease:
        invalidated = False
        async def invalidate(self): self.invalidated = True
    async def scenario():
        service = TransferService(None, None, None)
        service._budget = lambda: 0.02
        lease = Lease()
        async def operation():
            async with service._file(SFTP(), lease, 'path') as f:
                if action == 'read': await f.read(10)
                else: await f.write(b'data')
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.02): await operation()
        assert lease.invalidated
        async with service.lock: pass
    asyncio.run(scenario())


@pytest.mark.parametrize('mode', ['timeout', 'cancel'])
def test_commit_reply_delayed_preserves_counts(mode):
    from ssh_mcp_server.transfer import TransferService, TransferState
    from ssh_mcp_server.operations import OperationRunner
    from test_operations import Sink
    class Lease:
        async def invalidate(self): pass
    class SFTP:
        calls = 0
        async def rename(self, temp, target):
            self.calls += 1
            entered.set()
            await release.wait()
    async def scenario():
        nonlocal entered, release
        entered, release = asyncio.Event(), asyncio.Event()
        sink = Sink()
        runner = OperationRunner(sink)
        service = TransferService(None, None, runner)
        sftp = SFTP()
        state = TransferState('upload', 'sftp')
        async def invoke(ctx):
            await service._publish(sftp, Lease(), 'tmp', 'target', False, state, 13)
            return state.result(ctx)
        task = asyncio.create_task(runner.run('upload', 'upload', {}, invoke,
            timeout_s=0.03 if mode == 'timeout' else 5,
            on_timeout=lambda ctx: state.result(ctx, 'OPERATION_TIMEOUT'),
            on_cancel=lambda ctx, code: state.result(ctx, code)))
        await entered.wait()
        if mode == 'cancel': task.cancel()
        else: await asyncio.sleep(0.05)
        release.set()
        if mode == 'cancel':
            with pytest.raises(asyncio.CancelledError): await task
        else:
            result = await task
            assert result.error.code == 'OPERATION_TIMEOUT' and result.data.files_transferred == 1
        assert sink.events[-1].files_transferred == 1 and sink.events[-1].bytes_transferred == 13
        assert sink.events[-1].partial and sftp.calls == 1
    entered = release = None
    asyncio.run(scenario())


def test_remote_path_normalization_and_backslash_rejection():
    from ssh_mcp_server.transfer import _remote_path
    assert _remote_path('/link/') == '/link'
    assert _remote_path('///') == '/'
    with pytest.raises(OperationError, match='INVALID_ARGUMENT'):
        _remote_path(r'C:\linked\out.bin')


def test_sftp_handshake_cancellation_invalidates_lease():
    from ssh_mcp_server.ssh import AsyncSSHSessionLease
    class Connection:
        async def start_sftp_client(self, **kwargs):
            entered.set()
            await asyncio.Event().wait()
    class Manager:
        def __init__(self): self._lock = asyncio.Lock(); self.retired = []
        def _retire(self, entry, handle, **kwargs): self.retired.append(handle)
    async def scenario():
        nonlocal entered
        entered = asyncio.Event()
        manager = Manager()
        handle = SimpleNamespace(connection=Connection())
        for _ in range(3):
            lease = AsyncSSHSessionLease(manager, None, handle)
            task = asyncio.create_task(lease.open_sftp())
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError): await task
            entered.clear()
        assert manager.retired == [handle] * 3
    entered = None
    asyncio.run(scenario())


def test_commit_timeout_reports_uncertain_and_invalidates():
    from ssh_mcp_server.transfer import TransferService, TransferState
    class Lease:
        invalidated = False
        async def invalidate(self): self.invalidated = True
    class SFTP:
        async def rename(self, *args): await asyncio.Event().wait()
    async def scenario():
        state = TransferState('upload', 'sftp')
        lease = Lease()
        service = TransferService(None, None, None)
        service._budget = lambda: 0.01
        with pytest.raises(OperationError, match='REMOTE_IO_FAILED'):
            await service._publish(SFTP(), lease, 'temp', 'target', False, state, 1)
        assert state.uncertain and lease.invalidated and state.files == 0
    asyncio.run(scenario())

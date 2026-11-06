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

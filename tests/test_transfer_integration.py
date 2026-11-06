"""Real isolated SFTP and SCP payload tests."""
import asyncio
import hashlib
from types import SimpleNamespace

import asyncssh
import pytest

from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.operations import OperationRunner
from ssh_mcp_server.transfer import TransferService, TransferState
from test_operations import Sink
from test_ssh_integration import configuration, manager_for

pytestmark = pytest.mark.ssh_integration


@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
def test_real_bidirectional_directory_and_binary(ssh_service, load, tmp_path, protocol, monkeypatch):
    async def scenario():
        root = tmp_path / 'remote'
        if protocol == 'scp':
            async def forbidden_payload(*args, **kwargs):
                raise AssertionError('SFTP payload used in SCP mode')
            monkeypatch.setattr(asyncssh.SFTPClientFile, 'read', forbidden_payload)
            monkeypatch.setattr(asyncssh.SFTPClientFile, 'write', forbidden_payload)
        root.mkdir()
        source = tmp_path / '中文 source'
        source.mkdir()
        (source / 'empty').mkdir()
        payload = bytes(range(256)) * 1500
        (source / '中文 file.bin').write_bytes(payload)
        async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode()), allow_scp=True) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                sink = Sink()
                runner = OperationRunner(sink, sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                async def run(direction, local, remote, **options):
                    req = SimpleNamespace(name='node', local_path=str(local), remote_path=remote,
                                          protocol=protocol, recursive=options.get('recursive', True),
                                          overwrite=options.get('overwrite', False))
                    state = TransferState(direction, protocol)
                    return await runner.run(direction, direction, {},
                        lambda ctx: service.execute(req, ctx, state), node_name='node', timeout_s=10,
                        on_timeout=lambda ctx: state.result(ctx, 'OPERATION_TIMEOUT'))
                uploaded = await run('upload', source, '/目标 dir')
                assert uploaded.ok, uploaded.error
                assert uploaded.data.files_transferred == 1
                assert (root / '目标 dir' / 'empty').is_dir()
                assert hashlib.sha256((root / '目标 dir' / '中文 file.bin').read_bytes()).digest() == hashlib.sha256(payload).digest()
                destination = tmp_path / 'download'
                downloaded = await run('download', destination, '/目标 dir')
                assert downloaded.ok, downloaded.error
                assert (destination / 'empty').is_dir()
                assert hashlib.sha256((destination / '中文 file.bin').read_bytes()).digest() == hashlib.sha256(payload).digest()
                conflict = await run('upload', source, '/目标 dir')
                assert conflict.error.code == 'TARGET_EXISTS'
                assert not conflict.data.partial
                replacement = await run('upload', source, '/目标 dir', overwrite=True)
                assert replacement.ok and replacement.data.files_transferred == 1
                assert sink.events[-1].files_transferred == 1
                assert sink.events[-1].bytes_transferred == len(payload)
                single = tmp_path / 'single.bin'
                single.write_bytes(b'new bytes')
                collision = await run('upload', single, '/目标 dir')
                assert collision.error.code == 'PATH_TYPE_CONFLICT'
                one = await run('upload', single, '/single file')
                assert one.ok and (root / 'single file').read_bytes() == b'new bytes'
                one_local = tmp_path / 'one-local'
                one_down = await run('download', one_local, '/single file')
                assert one_down.ok and one_local.read_bytes() == b'new bytes'
                from mcp import types
                from ssh_mcp_server.mcp_server import McpAdapter
                adapter = McpAdapter(snapshot, Catalog(snapshot.nodes), runner)
                response = await adapter._call_tool(types.CallToolRequest(params=types.CallToolRequestParams(
                    name='upload', arguments={'name': 'node', 'local_path': str(single), 'remote_path': '/mcp-file', 'protocol': protocol})))
                assert response.root.structuredContent['ok'] and not response.root.isError
                assert (root / 'mcp-file').read_bytes() == b'new bytes'
                response = await adapter._call_tool(types.CallToolRequest(params=types.CallToolRequestParams(
                    name='download', arguments={'name': 'node', 'local_path': str(tmp_path / 'mcp-download'), 'remote_path': '/mcp-file', 'protocol': protocol})))
                assert response.root.structuredContent['ok']
                assert (tmp_path / 'mcp-download').read_bytes() == b'new bytes'
                results = await asyncio.gather(run('upload', single, '/race'), run('upload', single, '/race'))
                assert sorted(x.ok for x in results) == [False, True]
                assert next(x for x in results if not x.ok).error.code == 'TARGET_EXISTS'
                assert (root / 'race').read_bytes() == b'new bytes'
                no_recursive = await run('upload', source, '/not-created', recursive=False)
                assert no_recursive.error.code == 'RECURSIVE_REQUIRED'
                assert not (root / 'not-created').exists()
    asyncio.run(scenario())


@pytest.mark.parametrize('missing', ['sftp', 'scp'])
def test_protocol_missing_is_not_a_fallback(ssh_service, load, tmp_path, missing):
    async def missing_scp(process):
        process.exit(127)

    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        source = tmp_path / 'source'
        source.write_bytes(b'payload')
        factory = None if missing == 'sftp' else lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode())
        async with ssh_service(sftp_factory=factory, process_factory=missing_scp) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                runner = OperationRunner(Sink(), sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                req = SimpleNamespace(name='node', local_path=str(source), remote_path='/out',
                                      protocol='scp', recursive=False, overwrite=False)
                state = TransferState('upload', 'scp')
                result = await runner.run('upload', 'upload', {}, lambda ctx: service.execute(req, ctx, state),
                                          node_name='node', timeout_s=5)
                assert result.error.code == 'PROTOCOL_UNAVAILABLE'
                assert not (root / 'out').exists()
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['error', 'timeout', 'cancel'])
def test_partial_counts_and_temp_cleanup(ssh_service, load, tmp_path, monkeypatch, failure):
    import ssh_mcp_server.transfer as transfer

    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        source = tmp_path / 'source'
        source.mkdir()
        (source / 'a').write_bytes(b'first')
        (source / 'b').write_bytes(b'second')
        entered = asyncio.Event()
        original = transfer._scp_send
        calls = 0
        async def fail_second(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
                if failure == 'error':
                    raise transfer.OperationError('REMOTE_IO_FAILED')
                await asyncio.Event().wait()
            return await original(*args)
        monkeypatch.setattr(transfer, '_scp_send', fail_second)
        async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode()), allow_scp=True) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                sink = Sink()
                runner = OperationRunner(sink, sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                req = SimpleNamespace(name='node', local_path=str(source), remote_path='/out', protocol='scp', recursive=True, overwrite=False)
                state = TransferState('upload', 'scp')
                task = asyncio.create_task(runner.run('upload', 'upload', {}, lambda ctx: service.execute(req, ctx, state),
                    node_name='node', timeout_s=0.3 if failure == 'timeout' else 5,
                    on_timeout=lambda ctx: state.result(ctx, 'OPERATION_TIMEOUT'),
                    on_cancel=lambda ctx, code: state.result(ctx, code)))
                await entered.wait()
                if failure == 'cancel':
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError): await task
                else:
                    result = await task
                    assert result.error.code == ('OPERATION_TIMEOUT' if failure == 'timeout' else 'REMOTE_IO_FAILED')
                    assert result.data.partial and result.data.files_transferred == 1
                record = sink.events[-1]
                assert record.files_transferred == 1 and record.directories_created == 1 and record.partial
                assert record.bytes_transferred in (5, 6)
                assert not list((root / 'out').glob('.ssh-mcp-*'))
                assert len(list((root / 'out').iterdir())) == 1
                assert calls == 2
    asyncio.run(scenario())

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
                sub = tmp_path / 'sub-source'
                sub.write_bytes(b'child')
                concurrent = await asyncio.gather(run('upload', source, '/ancestor'), run('upload', sub, '/ancestor/child'))
                assert concurrent[0].ok and concurrent[1].ok
                assert (root / 'ancestor' / 'child').read_bytes() == b'child'
                assert (root / 'race').read_bytes() == b'new bytes'
                no_recursive = await run('upload', source, '/not-created', recursive=False)
                assert no_recursive.error.code == 'RECURSIVE_REQUIRED'
                assert not (root / 'not-created').exists()
                trailing = await run('upload', source, '/trailing/')
                assert trailing.ok and (root / 'trailing' / 'empty').is_dir()
                trailing_down = await run('download', tmp_path / 'trailing-down', '/trailing/')
                assert trailing_down.ok and (tmp_path / 'trailing-down' / 'empty').is_dir()
                invalid = await run('upload', single, r'C:\linked\out.bin')
                assert invalid.error.code == ('INVALID_ARGUMENT' if protocol == 'sftp' else 'SCP_PATH_UNSUPPORTED')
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


def test_windows_junction_source_and_target(ssh_service, load, tmp_path):
    import os
    import subprocess
    if os.name != 'nt': pytest.skip('Windows junction required')
    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        source = tmp_path / 'source'
        source.mkdir()
        real = tmp_path / 'real'
        real.mkdir()
        (real / 'secret').write_bytes(b'secret')
        link = source / 'junction'
        cmd = os.path.join(os.environ.get('SYSTEMROOT', r'C:\Windows'), 'System32', 'cmd.exe')
        result = subprocess.run([cmd, '/c', 'mklink', '/J', str(link), str(real)], capture_output=True)
        assert result.returncode == 0
        try:
            async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode())) as server:
                snapshot = configuration(load, server.port)
                async with manager_for(snapshot) as (manager, _):
                    runner = OperationRunner(Sink(), sessions=manager)
                    service = TransferService(Catalog(snapshot.nodes), manager, runner)
                    async def run(direction, local, remote):
                        request = SimpleNamespace(name='node', local_path=str(local), remote_path=remote, protocol='sftp', recursive=True, overwrite=False)
                        state = TransferState(direction, 'sftp')
                        return await runner.run(direction, direction, {}, lambda ctx: service.execute(request, ctx, state), node_name='node', timeout_s=5)
                    root_link = await run('upload', link, '/ignored')
                    assert root_link.ok and root_link.data.skipped_links == 1
                    nested = await run('upload', source, '/copy')
                    assert nested.ok and nested.data.skipped_links == 1 and not (root / 'copy' / 'junction').exists()
                    (root / 'file').write_bytes(b'payload')
                    target = await run('download', link / 'out', '/file')
                    assert target.error.code == 'PATH_TYPE_CONFLICT' and not (real / 'out').exists()
        finally:
            os.rmdir(link)
    asyncio.run(scenario())


def test_unsupported_no_overwrite_publish_cleans_temp(ssh_service, load, tmp_path, monkeypatch):
    async def unsupported(self, *args, **kwargs):
        raise asyncssh.SFTPOpUnsupported('unsupported')
    monkeypatch.setattr(asyncssh.SFTPClient, 'rename', unsupported)
    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        (root / 'existing').write_bytes(b'old')
        source = tmp_path / 'file'
        source.write_bytes(b'new')
        async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode())) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                runner = OperationRunner(Sink(), sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                req = SimpleNamespace(name='node', local_path=str(source), remote_path='/out', protocol='sftp', recursive=False, overwrite=False)
                state = TransferState('upload', 'sftp')
                result = await runner.run('upload', 'upload', {}, lambda ctx: service.execute(req, ctx, state), node_name='node', timeout_s=5)
                assert result.error.code == 'REMOTE_IO_FAILED'
                assert not (root / 'out').exists() and not list(root.glob('.ssh-mcp-*'))
                assert (root / 'existing').read_bytes() == b'old'
    asyncio.run(scenario())


@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
def test_disconnect_during_payload(ssh_service, load, tmp_path, monkeypatch, protocol):
    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        source = tmp_path / 'file'
        source.write_bytes(b'a' * 1000000)
        async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode()), allow_scp=True) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                runner = OperationRunner(Sink(), sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                interrupted = []
                if protocol == 'sftp':
                    original = asyncssh.SFTPClientFile.write
                    async def drop(self, data, *args, **kwargs):
                        result = await original(self, data, *args, **kwargs)
                        interrupted.append(True)
                        server.connections[0].abort()
                        return result
                    monkeypatch.setattr(asyncssh.SFTPClientFile, 'write', drop)
                else:
                    original = asyncssh.SSHWriter.write
                    def drop(self, data):
                        result = original(self, data)
                        if isinstance(data, bytes) and len(data) >= 65536:
                            interrupted.append(True)
                            server.connections[0].abort()
                        return result
                    monkeypatch.setattr(asyncssh.SSHWriter, 'write', drop)
                req = SimpleNamespace(name='node', local_path=str(source), remote_path='/out', protocol=protocol, recursive=False, overwrite=False)
                state = TransferState('upload', protocol)
                result = await runner.run('upload', 'upload', {}, lambda ctx: service.execute(req, ctx, state), node_name='node', timeout_s=5, on_timeout=lambda ctx: state.result(ctx, 'OPERATION_TIMEOUT'))
                assert interrupted and not result.ok and result.data.files_transferred == 0
                assert not (root / 'out').exists()
    asyncio.run(scenario())


def test_sftp_version_stall_retires_generations_and_recovers(ssh_service, load, tmp_path, monkeypatch):
    from asyncssh.constants import FXP_VERSION
    from asyncssh.sftp import SFTPServerHandler
    from test_ssh_integration import context

    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        entered = asyncio.Event()
        original = SFTPServerHandler.send_packet
        stalled = True
        def send(handler, packet_type, *args):
            if packet_type == FXP_VERSION and stalled:
                entered.set()
                return
            return original(handler, packet_type, *args)
        monkeypatch.setattr(SFTPServerHandler, 'send_packet', send)
        async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode())) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                connections = []
                for _ in range(3):
                    ctx = context(seconds=5)
                    lease = await manager.acquire('node', ctx)
                    connections.append(lease.connection)
                    task = asyncio.create_task(lease.open_sftp())
                    await asyncio.wait_for(entered.wait(), 2)
                    entered.clear()
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(task, 0.05)
                    await ctx.cleanup.aclose()
                    await asyncio.wait_for(lease.connection.wait_closed(), 2)
                    assert manager._entries['node'].handle is None
                    assert not manager._leases
                assert len({id(conn) for conn in connections}) == 3
                stalled = False
                ctx = context(seconds=5)
                lease = await manager.acquire('node', ctx)
                assert lease.connection not in connections
                sftp = await lease.open_sftp()
                assert (await sftp.stat('/')).permissions is not None
                sftp.exit()
                await sftp.wait_closed()
                await ctx.cleanup.aclose()
                assert not manager._leases
    asyncio.run(scenario())


def test_stalled_close_recovers_real_manager_and_transfer(ssh_service, load, tmp_path, monkeypatch):
    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        source = tmp_path / 'source'
        source.write_bytes(b'payload')
        original = asyncssh.SFTPClientFile.close
        stalled = True
        closed = asyncio.Event()
        async def close(file):
            nonlocal stalled
            if stalled:
                stalled = False
                closed.set()
                await asyncio.Event().wait()
            await original(file)
        monkeypatch.setattr(asyncssh.SFTPClientFile, 'close', close)
        async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode())) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                runner = OperationRunner(Sink(), sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                service._budget = lambda: 0.05
                async def run(remote):
                    req = SimpleNamespace(name='node', local_path=str(source), remote_path=remote, protocol='sftp', recursive=False, overwrite=False)
                    state = TransferState('upload', 'sftp')
                    return await runner.run('upload', 'upload', {}, lambda ctx: service.execute(req, ctx, state), node_name='node', timeout_s=5)
                first = await asyncio.wait_for(run('/first'), 3)
                assert closed.is_set() and first.error.code == 'REMOTE_IO_FAILED'
                assert not service.lock.locked() and not manager._leases
                old = server.connections[0]
                await asyncio.wait_for(old.wait_closed(), 2)
                second = await asyncio.wait_for(run('/second'), 3)
                assert second.ok and (root / 'second').read_bytes() == b'payload'
                assert len(server.connections) >= 2 and not manager._leases
    asyncio.run(scenario())


@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
def test_remote_symlink_metadata_full_transfers(ssh_service, load, tmp_path, protocol):
    """Simulate Linux symlink lstat on Windows; all SSH payloads are real."""
    import os
    import stat

    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        (root / 'tree').mkdir()
        (root / 'tree' / 'plain').write_bytes(b'visible')
        (root / 'tree' / 'nested-link').mkdir()
        (root / 'tree' / 'nested-link' / 'secret').write_bytes(b'secret')
        (root / 'link').mkdir()
        (root / 'parent-link').mkdir()
        (root / 'root-link').mkdir()
        (root / 'leaf-link').write_bytes(b'protected')
        link_paths = {b'/link', b'/tree/nested-link', b'/parent-link', b'/root-link', b'/leaf-link'}
        used_real = True
        try:
            (root / 'leaf-link').unlink()
            os.symlink(root / 'tree' / 'plain', root / 'leaf-link')
        except OSError:
            used_real = False
            (root / 'leaf-link').write_bytes(b'protected')

        class LinkMetadata(asyncssh.SFTPServer):
            def lstat(self, path):
                if path in link_paths:
                    return asyncssh.SFTPAttrs(permissions=stat.S_IFLNK | 0o777)
                return super().lstat(path)

        async with ssh_service(sftp_factory=lambda chan: LinkMetadata(chan, chroot=str(root).encode()), allow_scp=True) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                runner = OperationRunner(Sink(), sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                source = tmp_path / 'upload'
                source.write_bytes(b'replacement')
                async def run(direction, local, remote):
                    req = SimpleNamespace(name='node', local_path=str(local), remote_path=remote, protocol=protocol, recursive=True, overwrite=True)
                    state = TransferState(direction, protocol)
                    return await runner.run(direction, direction, {}, lambda ctx: service.execute(req, ctx, state), node_name='node', timeout_s=5)
                skipped = await run('download', tmp_path / 'skipped', '/link/')
                assert skipped.ok and skipped.data.skipped_links == 1 and not (tmp_path / 'skipped').exists()
                tree = await run('download', tmp_path / 'out', '/tree/')
                assert tree.ok and tree.data.skipped_links == 1 and tree.data.files_transferred == 1
                assert (tmp_path / 'out' / 'plain').read_bytes() == b'visible'
                assert not (tmp_path / 'out' / 'nested-link').exists()
                for path in ('/parent-link/file', '/root-link/', '/leaf-link'):
                    result = await run('upload', source, path)
                    assert result.error.code == 'PATH_TYPE_CONFLICT'
                assert (root / 'tree' / 'plain').read_bytes() == b'visible'
                assert (root / 'leaf-link').read_bytes() == (b'visible' if used_real else b'protected')
                assert not (root / 'parent-link' / 'file').exists()
    asyncio.run(scenario())

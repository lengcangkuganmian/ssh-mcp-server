"""Real isolated SFTP and SCP payload tests."""
import asyncio
import hashlib
from types import SimpleNamespace

import asyncssh
import pytest

from ssh_mcp_server.catalog import Catalog
from inventory_support import BindingRunner as OperationRunner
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


@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
def test_windows_junction_source_and_target(ssh_service, load, tmp_path, protocol):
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
        (real / 'directory').mkdir()
        (real / 'directory' / 'child').write_bytes(b'child')
        link = source / 'junction'
        cmd = os.path.join(os.environ.get('SYSTEMROOT', r'C:\Windows'), 'System32', 'cmd.exe')
        result = subprocess.run([cmd, '/c', 'mklink', '/J', str(link), str(real)], capture_output=True)
        assert result.returncode == 0
        try:
            async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode()), allow_scp=True) as server:
                snapshot = configuration(load, server.port)
                async with manager_for(snapshot) as (manager, _):
                    runner = OperationRunner(Sink(), sessions=manager)
                    service = TransferService(Catalog(snapshot.nodes), manager, runner)
                    async def run(direction, local, remote):
                        request = SimpleNamespace(name='node', local_path=str(local), remote_path=remote, protocol=protocol, recursive=True, overwrite=False)
                        state = TransferState(direction, protocol)
                        return await runner.run(direction, direction, {}, lambda ctx: service.execute(request, ctx, state), node_name='node', timeout_s=5)
                    for leaf in ('secret', 'directory'):
                        refused = await run('upload', link / leaf, '/refused')
                        assert refused.error.code == 'PATH_TYPE_CONFLICT'
                        assert not refused.data.partial and refused.data.skipped_links == 0
                        assert not (root / 'refused').exists() and not manager._leases
                        normal = await run('upload', real / leaf, '/normal-' + leaf)
                        assert normal.ok
                    assert hashlib.sha256((root / 'normal-secret').read_bytes()).digest() == hashlib.sha256((real / 'secret').read_bytes()).digest()
                    root_link = await run('upload', link, '/ignored')
                    assert root_link.ok and root_link.data.skipped_links == 1
                    trailing_link = await run('upload', str(link) + os.sep, '/ignored-trailing')
                    assert trailing_link.ok and trailing_link.data.skipped_links == 1
                    dot_parent = await run('upload', str(link) + '/../junction/secret', '/dot-refused')
                    assert dot_parent.error.code == 'PATH_TYPE_CONFLICT' and not dot_parent.data.partial
                    assert not (root / 'ignored-trailing').exists() and not (root / 'dot-refused').exists()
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
                for path in ('/parent-link/file', '/parent-link/directory', '/parent-link/../tree/plain', '/tree/nested-link/secret'):
                    destination = tmp_path / 'refused'
                    result = await run('download', destination, path)
                    assert result.error.code == 'PATH_TYPE_CONFLICT'
                    assert not result.data.partial and result.data.skipped_links == 0
                    assert not destination.exists()
    asyncio.run(scenario())


@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
def test_real_missing_sftp_preserves_parallel_exec_generation(ssh_service, load, tmp_path, protocol):
    from test_ssh_integration import context
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def process(proc):
            await proc.stdin.read()
            if proc.command == 'long':
                entered.set()
                await release.wait()
            proc.stdout.write('healthy')
            proc.exit(0)
        source = tmp_path / 'source'
        source.write_bytes(b'payload')
        async with ssh_service(process_factory=process) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                ctx = context()
                lease = await manager.acquire('node', ctx)
                handle, connection = lease._handle, lease.connection
                long = await lease.open_exec('long')
                await asyncio.wait_for(entered.wait(), 2)
                runner = OperationRunner(Sink(), sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                try:
                    for _ in range(2):
                        for direction in ('upload', 'download'):
                            state = TransferState(direction, protocol)
                            req = SimpleNamespace(name='node', local_path=str(source), remote_path='/out',
                                                  protocol=protocol, recursive=False, overwrite=True)
                            result = await runner.run(direction, direction, {}, lambda context: service.execute(req, context, state),
                                                      node_name='node', timeout_s=3)
                            assert result.error.code == 'PROTOCOL_UNAVAILABLE' and not result.data.partial
                            assert manager._entries['node'].handle is handle
                            assert lease.connection is connection and handle.usable()
                            assert len(server.connections) == 1 and len(manager._leases) == 1
                    release.set()
                    assert await long.stdout.read() == b'healthy'
                    await long.wait_closed()
                    follow = await lease.open_exec('after')
                    assert await follow.stdout.read() == b'healthy'
                    await follow.wait_closed()
                finally:
                    release.set()
                    long.close()
                    await long.wait_closed()
                    await ctx.cleanup.aclose()
                assert not manager._leases and manager._global._value == snapshot.limits.max_concurrent_operations
                assert manager._entries['node'].quota._value == snapshot.limits.max_operations_per_node
                assert len(server.connections) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize('stage', ['probe', 'upload', 'download'])
@pytest.mark.parametrize('failure', ['cancel', 'timeout'])
@pytest.mark.parametrize('opening', ['channel', 'accepted'])
def test_real_scp_pending_open_converges_and_recovers(ssh_service, load, tmp_path, monkeypatch, stage, failure, opening):
    """Delay actual channel confirmation or return a real accepted process late."""
    from dataclasses import replace
    import importlib
    scp_module = importlib.import_module('asyncssh.scp')
    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        (root / 'source').write_bytes(b'download payload')
        local = tmp_path / 'local'
        if stage != 'download': local.write_bytes(b'upload payload')
        entered, release = asyncio.Event(), asyncio.Event()
        active_handlers, ended_handlers, openers, calls = set(), [], [], []
        enabled = True
        hold_confirmation = False
        original = asyncssh.SSHClientConnection.create_process
        confirm = asyncssh.SSHServerConnection.send_channel_open_confirmation
        for cls in (scp_module._SCPSource, scp_module._SCPSink):
            run = cls.run
            async def observed(handler, path, original_run=run):
                current = asyncio.current_task()
                active_handlers.add(current)
                try: return await original_run(handler, path)
                finally:
                    active_handlers.discard(current)
                    ended_handlers.append(current)
            monkeypatch.setattr(cls, 'run', observed)

        def delayed_confirmation(conn, *args):
            if hold_confirmation:
                entered.set()
                return
            return confirm(conn, *args)
        monkeypatch.setattr(asyncssh.SSHServerConnection, 'send_channel_open_confirmation', delayed_confirmation)

        async def create(conn, command, **kwargs):
            nonlocal hold_confirmation
            calls.append(command)
            selected = enabled and ((stage == 'probe' and '.ssh-mcp-probe-' in command)
                or (stage == 'upload' and command.startswith('scp -t '))
                or (stage == 'download' and command == 'scp -f "/source"'))
            if not selected: return await original(conn, command, **kwargs)
            openers.append(asyncio.current_task())
            hold_confirmation = opening == 'channel'
            process = await original(conn, command, **kwargs)
            entered.set()
            try: await release.wait()
            except asyncio.CancelledError: pass
            return process
        monkeypatch.setattr(asyncssh.SSHClientConnection, 'create_process', create)
        async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode()), allow_scp=True) as server:
            snapshot = configuration(load, server.port)
            snapshot = replace(snapshot, limits=replace(snapshot.limits, max_concurrent_operations=1, max_operations_per_node=1))
            async with manager_for(snapshot) as (manager, _):
                sink = Sink()
                runner = OperationRunner(sink, sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                direction = 'download' if stage == 'download' else 'upload'
                state = TransferState(direction, 'scp')
                req = SimpleNamespace(name='node', local_path=str(local), remote_path='/source' if direction == 'download' else '/out',
                                      protocol='scp', recursive=False, overwrite=False)
                task = asyncio.create_task(runner.run(direction, direction, {}, lambda ctx: service.execute(req, ctx, state),
                    node_name='node', timeout_s=0.2 if failure == 'timeout' else 5,
                    on_timeout=lambda ctx: state.result(ctx, 'OPERATION_TIMEOUT'),
                    on_cancel=lambda ctx, code: state.result(ctx, code)))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    old = manager._entries['node'].handle
                    hold_confirmation = False
                    if failure == 'cancel':
                        task.cancel()
                        await asyncio.sleep(0)
                        task.cancel()
                        with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(task, 3)
                    else:
                        result = await asyncio.wait_for(task, 3)
                        assert result.error.code == 'OPERATION_TIMEOUT'
                    assert len(openers) == 1 and all(t.done() for t in openers)
                    assert old.connection.is_closed() and not old.connection._channels
                    await asyncio.wait_for(server.connections[0].wait_closed(), 2)
                    assert not server.connections[0]._channels
                    async with asyncio.timeout(2):
                        while active_handlers: await asyncio.sleep(0)
                    if opening == 'accepted': assert ended_handlers
                    assert not (root / 'out').exists() and not list(root.glob('.ssh-mcp-*'))
                    if direction == 'download': assert not local.exists()
                    assert not list(tmp_path.glob('.ssh-mcp-*'))
                    assert not manager._leases and not service.lock.locked()
                    assert manager._global._value == manager._entries['node'].quota._value == 1
                    assert state.files == state.bytes == 0 and not state.uncertain
                    assert [event.event for event in sink.events] == ['started', 'finished']
                    assert len(calls) == (1 if stage == 'probe' else 2)
                    enabled = False
                    release.set()
                    recovery = TransferState(direction, 'scp')
                    result = await runner.run(direction, direction, {}, lambda ctx: service.execute(req, ctx, recovery), node_name='node', timeout_s=3)
                    assert result.ok, result.error
                    assert not manager._leases
                finally:
                    enabled = hold_confirmation = False
                    release.set()
                    if not task.done(): task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
@pytest.mark.parametrize('failure', ['cancel', 'timeout'])
@pytest.mark.parametrize('action', ['read', 'write', 'close', 'link', 'replace', 'mkdir', 'unlink'])
def test_slow_local_io_keeps_loop_live_and_adopts_results(ssh_service, load, tmp_path, monkeypatch, protocol, failure, action):
    import os
    from pathlib import Path
    # The in-process fixture owns its SCP handlers. Catch TERM at their boundary
    # like an isolated scp process exit, rather than AsyncSSH aborting all SSH.
    import importlib
    scp_module = importlib.import_module('asyncssh.scp')
    for handler_class in (scp_module._SCPSource, scp_module._SCPSink):
        original_run = handler_class.run
        async def run(handler, path, original=original_run):
            try:
                return await original(handler, path)
            except asyncssh.SignalReceived:
                pass
        monkeypatch.setattr(handler_class, 'run', run)
    import threading
    from ssh_mcp_server.local_io import LocalIO
    from test_ssh_integration import context
    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        remote_source = root / 'source'
        if action == 'mkdir':
            remote_source.mkdir()
            (remote_source / 'child').write_bytes(b'child')
        else: remote_source.write_bytes(b'payload' * 30000)
        local = tmp_path / 'local'
        direction = 'upload' if action == 'read' else 'download'
        if direction == 'upload': local.write_bytes(b'payload' * 30000)
        if action == 'replace': local.write_bytes(b'old')
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        events, owners, handles = [], [], []
        blocked = False
        working = False
        def barrier():
            nonlocal blocked, working
            if blocked: return
            blocked = working = True
            events.append('blocked')
            loop.call_soon_threadsafe(entered.set)
            try:
                if not release.wait(5): raise RuntimeError('local worker watchdog')
            finally:
                working = False
                events.append('released')
        original_open = LocalIO.open
        class Stream:
            def __init__(self, stream): self.stream = stream
            def read(self, size):
                if action == 'read': barrier()
                events.append('read')
                return self.stream.read(size)
            def write(self, data):
                if action == 'write': barrier()
                events.append('write')
                return self.stream.write(data)
            def close(self):
                assert not working
                if action == 'close': barrier()
                events.append('close')
                return self.stream.close()
        async def opened(owner, path, **kwargs):
            handle = await original_open(owner, path, **kwargs)
            handle.stream = Stream(handle.stream)
            owners.append(owner)
            handles.append(handle)
            return handle
        monkeypatch.setattr(LocalIO, 'open', opened)
        for name in ('link', 'replace', 'unlink'):
            original_action = getattr(os, name)
            def changed(*args, _name=name, _original=original_action, **kwargs):
                relevant = (str(args[-1]) == str(local) if _name != 'unlink' else
                            Path(args[0]).parent == local.parent and Path(args[0]).name.startswith('.ssh-mcp-'))
                if relevant:
                    assert not working
                    result = _original(*args, **kwargs)
                    events.append(_name)
                    if action == _name: barrier()
                    return result
                return _original(*args, **kwargs)
            monkeypatch.setattr(os, name, changed)
        original_mkdir = Path.mkdir
        def mkdir(path, *args, **kwargs):
            result = original_mkdir(path, *args, **kwargs)
            if path == local and action == 'mkdir': barrier()
            return result
        monkeypatch.setattr(Path, 'mkdir', mkdir)
        async def process(proc):
            await proc.stdin.read()
            proc.stdout.write('parallel')
            proc.exit(0)
        async with ssh_service(process_factory=process, sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode()), allow_scp=True) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                sink = Sink()
                runner = OperationRunner(sink, sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                state = TransferState(direction, protocol)
                req = SimpleNamespace(name='node', local_path=str(local), remote_path='/source' if direction == 'download' else '/out',
                                      protocol=protocol, recursive=True, overwrite=action == 'replace')
                task = asyncio.create_task(runner.run(direction, direction, {}, lambda ctx: service.execute(req, ctx, state),
                    node_name='node', timeout_s=0.2 if failure == 'timeout' else 5,
                    on_timeout=lambda ctx: state.result(ctx, 'OPERATION_TIMEOUT'),
                    on_cancel=lambda ctx, code: state.result(ctx, code)))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    handle = manager._entries['node'].handle
                    if failure == 'cancel': task.cancel()
                    async with asyncio.timeout(2):
                        while not task.cancelling(): await asyncio.sleep(0)
                    before = list(events)
                    for _ in range(3):
                        if failure == 'cancel': task.cancel()
                        await asyncio.sleep(0)
                    ctx = context()
                    lease = await manager.acquire('node', ctx)
                    proc = await lease.open_exec('parallel')
                    assert await asyncio.wait_for(proc.stdout.read(), 1) == b'parallel'
                    await proc.wait_closed()
                    await ctx.cleanup.aclose()
                    assert events == before and not task.done()
                    assert service.lock.locked() and len(manager._leases) == 1
                    assert [event.event for event in sink.events] == ['started']
                    release.set()
                    if failure == 'cancel':
                        with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(task, 3)
                    else:
                        result = await asyncio.wait_for(task, 3)
                        assert result.error.code == 'OPERATION_TIMEOUT'
                    assert all(owner.pending is None and not owner.handles for owner in owners)
                    assert all(file.stream.stream.closed for file in handles)
                    assert not manager._leases and not service.lock.locked()
                    assert manager._entries['node'].handle is handle and handle.usable()
                    assert len(server.connections) == 1
                    assert not list(root.glob('.ssh-mcp-*')) and not list(tmp_path.glob('.ssh-mcp-*'))
                    assert not (root / 'out').exists()
                    committed = action in ('link', 'replace', 'unlink')
                    assert state.files == int(committed) and state.dirs == int(action == 'mkdir')
                    assert sink.events[-1].files_transferred == state.files
                    assert sink.events[-1].directories_created == state.dirs
                    assert sink.events[-1].partial == (committed or action == 'mkdir')
                    assert [event.event for event in sink.events] == ['started', 'finished']
                    assert not state.uncertain
                    assert manager._global._value == snapshot.limits.max_concurrent_operations
                    assert manager._entries['node'].quota._value == snapshot.limits.max_operations_per_node
                    if committed: assert local.read_bytes() == remote_source.read_bytes()
                    elif action == 'mkdir': assert list(local.iterdir()) == []
                    elif direction == 'upload': assert local.read_bytes() == b'payload' * 30000
                    else: assert not local.exists()
                finally:
                    release.set()
                    if not task.done(): task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize('fault', ['reconnect', 'remove-reply', 'stopping'])
def test_pending_scp_cleanup_failure_is_uncertain_without_payload_retry(ssh_service, load, tmp_path, monkeypatch, fault):
    from dataclasses import replace
    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        local = tmp_path / 'local'
        local.write_bytes(b'payload')
        entered, release = asyncio.Event(), asyncio.Event()
        original_create = asyncssh.SSHClientConnection.create_process
        original_connect = asyncssh.connect
        original_remove = asyncssh.SFTPClient.remove
        calls, removes, openers = [], [], []
        async def create(connection, command, **kwargs):
            calls.append(command)
            process = await original_create(connection, command, **kwargs)
            if command.startswith('scp -t '):
                openers.append(asyncio.current_task())
                entered.set()
                try: await release.wait()
                except asyncio.CancelledError: pass
            return process
        async def remove(client, path):
            removes.append(path)
            await original_remove(client, path)
            raise asyncssh.SFTPConnectionLost('confirmation lost')
        async def disconnected(*args, **kwargs): raise OSError('cleanup unavailable')
        monkeypatch.setattr(asyncssh.SSHClientConnection, 'create_process', create)
        async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode()), allow_scp=True) as server:
            snapshot = configuration(load, server.port)
            snapshot = replace(snapshot, limits=replace(snapshot.limits, max_concurrent_operations=1, max_operations_per_node=1))
            async with manager_for(snapshot) as (manager, _):
                sink = Sink()
                runner = OperationRunner(sink, sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                state = TransferState('upload', 'scp')
                req = SimpleNamespace(name='node', local_path=str(local), remote_path='/out', protocol='scp', recursive=False, overwrite=False)
                task = asyncio.create_task(runner.run('upload', 'upload', {}, lambda ctx: service.execute(req, ctx, state),
                    node_name='node', timeout_s=5, on_cancel=lambda ctx, code: state.result(ctx, code)))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    assert len(list(root.glob('.ssh-mcp-*'))) == 1
                    if fault == 'reconnect': monkeypatch.setattr(asyncssh, 'connect', disconnected)
                    elif fault == 'remove-reply': monkeypatch.setattr(asyncssh.SFTPClient, 'remove', remove)
                    else: manager.begin_stopping()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(task, 3)
                    assert state.uncertain and state.files == state.bytes == 0
                    assert sink.events[-1].partial and sink.events[-1].error_code == 'EXECUTION_FAILED'
                    assert not (root / 'out').exists() and len(calls) == 2
                    assert len(removes) == int(fault == 'remove-reply')
                    assert len(list(root.glob('.ssh-mcp-*'))) == int(fault != 'remove-reply')
                    assert all(opener.done() for opener in openers)
                    assert not manager._leases and not service.lock.locked()
                    assert manager._global._value == manager._entries['node'].quota._value == 1
                finally:
                    release.set()
                    if not task.done(): task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    monkeypatch.setattr(asyncssh, 'connect', original_connect)
                    monkeypatch.setattr(asyncssh.SFTPClient, 'remove', original_remove)
                # Fixture cleanup after asserting the product's residual evidence.
                for temp in root.glob('.ssh-mcp-*'): temp.unlink()
    asyncio.run(scenario())


def test_download_fstat_failure_cleans_exclusively_created_temp(ssh_service, load, tmp_path, monkeypatch):
    import ssh_mcp_server.local_io as local_io
    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        (root / 'source').write_bytes(b'payload')
        original = local_io.os.fstat
        def fail(fd): raise OSError('injected local fstat error')
        async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode())) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                runner = OperationRunner(Sink(), sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                # Scope fault to the LocalIO worker's file, leaving server metadata real.
                original_open = local_io.LocalIO.open
                async def open(owner, *args, **kwargs):
                    with monkeypatch.context() as patch:
                        patch.setattr(local_io.os, 'fstat', fail)
                        return await original_open(owner, *args, **kwargs)
                monkeypatch.setattr(local_io.LocalIO, 'open', open)
                state = TransferState('download', 'sftp')
                req = SimpleNamespace(name='node', local_path=str(tmp_path / 'out'), remote_path='/source', protocol='sftp', recursive=False, overwrite=False)
                result = await runner.run('download', 'download', {}, lambda ctx: service.execute(req, ctx, state), node_name='node', timeout_s=3)
                assert result.error.code == 'LOCAL_IO_FAILED'
                assert not list(tmp_path.glob('.ssh-mcp-*')) and not (tmp_path / 'out').exists()
                assert not manager._leases and not service.lock.locked()
    asyncio.run(scenario())


@pytest.mark.parametrize('protocol', ['sftp', 'scp'])
@pytest.mark.parametrize('direction', ['upload', 'download'])
def test_changed_source_parent_stops_remaining_children(ssh_service, load, tmp_path, monkeypatch, protocol, direction):
    """Deterministic metadata mutation after the first real file publication."""
    import os
    import ssh_mcp_server.transfer as transfer
    async def scenario():
        root = tmp_path / 'remote'
        root.mkdir()
        local = tmp_path / 'local'
        if direction == 'upload':
            local.mkdir()
            tree = local
        else:
            tree = root / 'source'
            tree.mkdir()
        for name in ('a', 'b'): (tree / name).write_bytes(b'child')
        changed = False
        original_local = transfer._local_kind
        original_remote = transfer._remote_kind
        def local_kind(path):
            if changed and direction == 'upload' and path == local: return 'link'
            return original_local(path)
        async def remote_kind(client, path):
            if changed and direction == 'download' and path == '/source': return 'link'
            return await original_remote(client, path)
        monkeypatch.setattr(transfer, '_local_kind', local_kind)
        monkeypatch.setattr(transfer, '_remote_kind', remote_kind)
        original_publish = TransferService._publish
        async def publish(*args, **kwargs):
            nonlocal changed
            await original_publish(*args, **kwargs)
            changed = True
        monkeypatch.setattr(TransferService, '_publish', publish)
        original_link = os.link
        def link(source, target):
            nonlocal changed
            result = original_link(source, target)
            changed = True
            return result
        if direction == 'download': monkeypatch.setattr(os, 'link', link)
        async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode()), allow_scp=True) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                runner = OperationRunner(Sink(), sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                state = TransferState(direction, protocol)
                req = SimpleNamespace(name='node', local_path=str(local), remote_path='/source' if direction == 'download' else '/out', protocol=protocol, recursive=True, overwrite=False)
                result = await runner.run(direction, direction, {}, lambda ctx: service.execute(req, ctx, state), node_name='node', timeout_s=3)
                assert result.error.code == 'PATH_TYPE_CONFLICT' and result.data.partial
                assert state.files == state.dirs == 1 and state.bytes == 5 and state.links == 0
                destination = local if direction == 'download' else root / 'out'
                assert len(list(destination.iterdir())) == 1
                assert next(destination.iterdir()).read_bytes() == b'child'
                assert not list(destination.glob('.ssh-mcp-*')) and not manager._leases
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['cancel', 'timeout'])
def test_remote_mkdir_confirmation_unknown_is_partial(ssh_service, load, tmp_path, monkeypatch, failure):
    async def scenario():
        root, source = tmp_path / 'remote', tmp_path / 'source'
        root.mkdir()
        source.mkdir()
        (source / 'child').write_bytes(b'payload')
        entered = asyncio.Event()
        original = asyncssh.SFTPClient.mkdir
        calls = []
        async def mkdir(client, path, *args, **kwargs):
            calls.append(path)
            await original(client, path, *args, **kwargs)
            entered.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(asyncssh.SFTPClient, 'mkdir', mkdir)
        async with ssh_service(sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root).encode())) as server:
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, _):
                sink = Sink()
                runner = OperationRunner(sink, sessions=manager)
                service = TransferService(Catalog(snapshot.nodes), manager, runner)
                state = TransferState('upload', 'sftp')
                req = SimpleNamespace(name='node', local_path=str(source), remote_path='/out', protocol='sftp', recursive=True, overwrite=False)
                task = asyncio.create_task(runner.run('upload', 'upload', {}, lambda ctx: service.execute(req, ctx, state),
                    node_name='node', timeout_s=0.2 if failure == 'timeout' else 3,
                    on_timeout=lambda ctx: state.result(ctx, 'OPERATION_TIMEOUT'),
                    on_cancel=lambda ctx, code: state.result(ctx, code)))
                await asyncio.wait_for(entered.wait(), 2)
                if failure == 'cancel':
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(task, 2)
                else:
                    result = await asyncio.wait_for(task, 2)
                    assert result.error.code == 'OPERATION_TIMEOUT'
                assert calls == ['/out'] and (root / 'out').is_dir()
                assert not list((root / 'out').iterdir()) and state.files == state.dirs == state.bytes == 0
                assert state.uncertain and sink.events[-1].partial
                assert not manager._leases and not service.lock.locked()
    asyncio.run(scenario())

"""Controller state machine with injected hints plus separately marked native runs."""

import asyncio
from dataclasses import replace
import hashlib
import json
import os
import sys
import threading
import time

import pytest

from ssh_mcp_server import reload as reload_module
from ssh_mcp_server.config import parse_inventory
from ssh_mcp_server.errors import StartupError
from ssh_mcp_server.inventory_watch import WatchHint
from ssh_mcp_server.models import InventorySource
from ssh_mcp_server.reload import InventoryReloader
from test_inventory_reload import runtime, inventory, raw
from test_inventory_sessions import until
from test_sessions import checkpoint

pytestmark = pytest.mark.async_runtime


class Hints:
    """Finite native-adapter double; does not claim OS notification evidence."""
    def __init__(self, source):
        self.source = source
        self.hints = []
        self.needs_rebuild = self.closed = self.stopping = False
        self.identity = True
        self.polls = 0
    def start(self): pass
    def poll_nowait(self):
        assert not self.closed
        self.polls += 1
        return self.hints.pop(0) if self.hints else WatchHint.NONE
    async def check_identity(self): return self.identity
    def begin_stopping(self): self.stopping = True
    async def aclose(self, deadline):
        self.stopping = self.closed = True
        return True


def fast(monkeypatch):
    for name, value in {"NATIVE_TICK_S": .005, "RESCAN_INTERVAL_S": .08,
            "DEBOUNCE_S": .01, "MAX_DEBOUNCE_S": .04, "STABLE_SAMPLE_GAP_S": .03,
            "RESOURCE_RETRY_S": .1, "REBUILD_RETRY_S": .01, "REBUILD_WINDOW_S": .1}.items():
        monkeypatch.setattr(reload_module, name, value)


async def shutdown(controller):
    assert await controller.aclose(time.monotonic() + 1)
    assert controller._closed and controller._pump_task.done() and controller._worker_task.done()


@pytest.mark.parametrize('mode', ['single-hint', 'lost-hint', 'storm', 'same-mtime-size', 'replace', 'prepare-gap'])
def test_W1_stable_content_hints_and_rescan(load, tmp_path, monkeypatch, mode):
    fast(monkeypatch)
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            controller = InventoryReloader(s.bootstrap, s.registry, watcher_factory=Hints)
            path = s.bootstrap.source.path
            old = path.stat()
            changed = inventory(host='b.example.invalid')
            if mode == 'prepare-gap': path.write_bytes(raw(changed))
            await controller.start()
            storm = None
            try:
                if mode != 'prepare-gap':
                    if mode == 'replace':
                        temporary = path.with_name('temporary')
                        temporary.write_bytes(raw(changed))
                        os.replace(temporary, path)
                    else:
                        path.write_bytes(raw(changed))
                    if mode == 'same-mtime-size': os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
                    if mode != 'lost-hint': controller.watcher.hints.append(WatchHint.DIRTY)
                if mode == 'storm':
                    async def noise():
                        while not controller._stopping:
                            controller.watcher.hints.append(WatchHint.DIRTY)
                            await asyncio.sleep(.005)
                    storm = asyncio.create_task(noise())
                await until(lambda: s.registry.current.number == 2)
                assert s.registry.current.catalog.require_node('node').host == 'b.example.invalid'
                assert not s.connector.calls
                # A further explicit rescan plus a known worker checkpoint is a noop.
                controller.watcher.hints.append(WatchHint.RESCAN)
                await until(lambda: controller.hint_seq >= 2)
                assert s.registry.current.number == 2
            finally:
                await shutdown(controller)
                if storm:
                    storm.cancel()
                    await asyncio.gather(storm, return_exceptions=True)
    asyncio.run(scenario())


def test_W1_invalid_halfwrite_missing_and_retryable_key(load, tmp_path, monkeypatch, keys):
    fast(monkeypatch)
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            controller = InventoryReloader(s.bootstrap, s.registry, watcher_factory=Hints)
            await controller.start()
            path = s.bootstrap.source.path
            try:
                path.write_bytes(b'{"groups":[')
                controller._hint()
                await until(lambda: controller._checked_digest is not None)
                digest = controller._checked_digest
                assert s.registry.current.number == 1
                path.unlink()
                controller._hint()
                await until(lambda: controller._last_error[1] == 'CONFIG_READ_FAILED')
                changed = inventory()
                missing = tmp_path / 'late-key'
                changed['groups'][0]['defaults']['private_key'] = str(missing)
                path.write_bytes(raw(changed))
                controller._hint()
                await until(lambda: controller._last_error[1] == 'KEY_LOAD_FAILED')
                assert s.registry.current.number == 1
                missing.write_bytes(keys[0].read_bytes())
                await until(lambda: s.registry.current.number == 2)
                text = s.sink.path.read_text(encoding='utf-8')
                assert str(missing) not in text and 'a.example.invalid' not in text
                rows = [json.loads(line) for line in text.splitlines()]
                assert len([r for r in rows if r.get('error_code') == 'CONFIG_JSON_INVALID']) == 1
            finally:
                await shutdown(controller)
    asyncio.run(scenario())


def test_W1_validation_A_B_C_only_final_stable_publish(load, tmp_path, monkeypatch):
    fast(monkeypatch)
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            entered, gate = threading.Event(), threading.Event()
            parse = reload_module.parse_inventory
            def blocked(*args):
                entered.set()
                assert gate.wait(5)
                return parse(*args)
            monkeypatch.setattr(reload_module, 'parse_inventory', blocked)
            controller = InventoryReloader(s.bootstrap, s.registry, watcher_factory=Hints)
            await controller.start()
            path = s.bootstrap.source.path
            try:
                path.write_bytes(raw(inventory(host='b.example.invalid')))
                controller._hint()
                await until(entered.is_set)
                path.write_bytes(raw(inventory(host='c.example.invalid')))
                controller.watcher.hints.extend([WatchHint.DIRTY] * 3)
                await until(lambda: controller.hint_seq >= 2)
                gate.set()
                await until(lambda: s.registry.current.number == 2)
                assert s.registry.current.catalog.require_node('node').host == 'c.example.invalid'
                rows = [json.loads(line) for line in s.sink.path.read_text(encoding='utf-8').splitlines()]
                assert len([r for r in rows if r.get('result') == 'published']) == 1
            finally:
                gate.set()
                await shutdown(controller)
    asyncio.run(scenario())


@pytest.mark.parametrize('fault', ['overflow', 'identity', 'poll-exception', 'worker-exception', 'rebuild-timeout'])
def test_W1_rebuild_or_static_degrade_no_polling_fallback(load, tmp_path, monkeypatch, fault):
    fast(monkeypatch)
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            adapters = []
            def factory(source):
                if adapters and fault == 'rebuild-timeout': raise StartupError('WATCH_UNAVAILABLE')
                adapter = Hints(source)
                adapters.append(adapter)
                return adapter
            controller = InventoryReloader(s.bootstrap, s.registry, watcher_factory=factory)
            await controller.start()
            first = controller.watcher
            try:
                if fault == 'overflow': first.needs_rebuild = True
                elif fault in {'identity', 'rebuild-timeout'}: first.identity = False
                elif fault == 'poll-exception':
                    def explode(): raise RuntimeError('PRIVATE_WATCH_PATH')
                    first.poll_nowait = explode
                else:
                    async def explode(*args): raise RuntimeError('PRIVATE_CANDIDATE_PATH')
                    monkeypatch.setattr(reload_module, '_local', explode)
                    controller._hint()
                if fault in {'overflow', 'identity'}:
                    await until(lambda: len(adapters) == 2 and controller.state == 'active')
                    assert first.closed and controller.watch_epoch >= 3
                else:
                    await until(lambda: controller.state == 'degraded' and controller._closed)
                    s.bootstrap.source.path.write_bytes(raw(inventory(host='new.example.invalid')))
                    controller._hint()
                    assert s.registry.current.number == 1
                    assert first.closed
            finally:
                assert await controller.aclose(time.monotonic() + 1)
                assert controller._pump_task.done() and controller._worker_task.done()
    asyncio.run(scenario())


def test_L1_shutdown_joins_owned_local_validation_and_no_late_commit(load, tmp_path, monkeypatch):
    fast(monkeypatch)
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            entered, gate, finished = threading.Event(), threading.Event(), threading.Event()
            parse = reload_module.parse_inventory
            def blocked(*args):
                entered.set()
                try:
                    assert gate.wait(5)
                    return parse(*args)
                finally: finished.set()
            monkeypatch.setattr(reload_module, 'parse_inventory', blocked)
            controller = InventoryReloader(s.bootstrap, s.registry, watcher_factory=Hints)
            await controller.start()
            closing = None
            try:
                s.bootstrap.source.path.write_bytes(raw(inventory(host='b.example.invalid')))
                controller._hint()
                await until(entered.is_set)
                closing = asyncio.create_task(controller.aclose(time.monotonic() + .1))
                await checkpoint()
                assert not closing.done() and not finished.is_set()
                gate.set()
                assert await closing
                assert finished.is_set() and s.registry.current.number == 1
                assert controller.watcher.closed
            finally:
                gate.set()
                if closing: await asyncio.gather(closing, return_exceptions=True)
                await controller.aclose(time.monotonic() + 1)
    asyncio.run(scenario())


@pytest.mark.parametrize('platform', ['win32', 'linux'])
def test_W3_real_native_trigger_without_periodic_and_parent_rebuild(load, tmp_path, monkeypatch, platform):
    if not (sys.platform == platform or platform == 'linux' and sys.platform.startswith('linux')):
        pytest.skip(f'requires real {platform} native controller/rebuild evidence')
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            parent = tmp_path / 'native-parent'
            parent.mkdir()
            path = parent / '中文 inventory.json'
            path.write_bytes(raw(inventory()))
            bootstrap = replace(s.bootstrap, source=InventorySource(path, parent, 'split'),
                                source_digest=hashlib.sha256(path.read_bytes()).digest())
            baseline = asyncio.Event()
            local = reload_module._local
            async def observed(function, *args):
                result = await local(function, *args)
                baseline.set()
                return result
            monkeypatch.setattr(reload_module, '_local', observed)
            controller = InventoryReloader(bootstrap, s.registry)
            await controller.start()
            old = controller.watcher
            try:
                await asyncio.wait_for(baseline.wait(), 2)
                # No periodic reads/identity checks can explain this publication.
                monkeypatch.setattr(reload_module, 'RESCAN_INTERVAL_S', 10000)
                temporary = parent / 'editor-tmp'
                temporary.write_bytes(raw(inventory(host='b.example.invalid')))
                os.replace(temporary, path)
                await until(lambda: s.registry.current.number == 2, 1.9)
                assert controller.hint_seq > 1
                # Restore bounded identity verification, then perform actual rename/recreate.
                monkeypatch.setattr(reload_module, 'RESCAN_INTERVAL_S', .1)
                moved = tmp_path / 'native-moved'
                parent.rename(moved)
                parent.mkdir()
                path.write_bytes(raw(inventory(host='c.example.invalid')))
                # Windows may not signal its own directory replacement; identity timer
                # captured before the test override is 2s, not the 10000s override.
                await until(lambda: controller.watcher is not old and s.registry.current.number == 3, 5)
                assert s.registry.current.catalog.require_node('node').host == 'c.example.invalid'
            finally:
                await shutdown(controller)
                if platform == 'win32': assert old.handle is None and old.event is None
                else: assert old.fd is None
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['factory', 'start', 'identity'])
def test_L1_unavailable_native_is_static_not_polling(load, tmp_path, monkeypatch, failure):
    fast(monkeypatch)
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            adapters = []
            def factory(source):
                if failure == 'factory': raise StartupError('WATCH_UNAVAILABLE')
                adapter = Hints(source)
                adapters.append(adapter)
                if failure == 'start':
                    def unavailable(): raise StartupError('WATCH_UNAVAILABLE')
                    adapter.start = unavailable
                if failure == 'identity': adapter.identity = False
                return adapter
            controller = InventoryReloader(s.bootstrap, s.registry, watcher_factory=factory)
            try:
                assert await controller.start() == 'degraded'
                assert controller._pump_task is None and controller._worker_task is None
                assert not adapters or adapters[0].closed
                s.bootstrap.source.path.write_bytes(raw(inventory(host='b.example.invalid')))
                assert s.registry.current.number == 1
            finally:
                assert await controller.aclose(time.monotonic() + 1)
    asyncio.run(scenario())


def test_W1_queued_local_work_is_sealed_by_stop(load, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    fast(monkeypatch)
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            entered, gate = threading.Event(), threading.Event()
            controller = InventoryReloader(s.bootstrap, s.registry, watcher_factory=Hints)
            controller.state, controller.watch_epoch = 'active', 1
            calls = []
            executor = ThreadPoolExecutor(max_workers=1)
            asyncio.get_running_loop().set_default_executor(executor)
            def blocker():
                entered.set()
                assert gate.wait(5)
            owned = asyncio.create_task(asyncio.to_thread(blocker))
            work = None
            try:
                await until(entered.is_set)
                work = asyncio.create_task(controller._work(1, lambda: calls.append('forbidden')))
                await checkpoint()
                controller.begin_stopping(time.monotonic() + .1)
                gate.set()
                await owned
                assert await work is None
                assert not calls
                assert await controller.aclose(time.monotonic() + 1)
            finally:
                gate.set()
                await asyncio.gather(owned, *([work] if work else []), return_exceptions=True)
                executor.shutdown(wait=True)
    asyncio.run(scenario())

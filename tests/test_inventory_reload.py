"""TASK-010 complete candidates, atomic publication, binding and audit barriers."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
import hashlib
import io
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import asyncssh
import pytest

from ssh_mcp_server.audit import JsonlAuditSink, Redactor
from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.config import load_config, parse_inventory
from ssh_mcp_server.errors import OperationError, StartupError
from ssh_mcp_server.inventory import InventoryRegistry
from ssh_mcp_server.models import InventoryCandidate, InventorySource, ListNodesInput
from ssh_mcp_server.operations import OperationOutcome, OperationRunner
from ssh_mcp_server.sessions import SessionManager
from ssh_mcp_server.ssh import AsyncSSHConnectionFactory
from inventory_support import connect_session, settle_manager
from test_sessions import Connector, Store, context, checkpoint

pytestmark = pytest.mark.async_runtime


def inventory(*names, host="a.example.invalid", password="TEST_ONLY_OLD_SECRET"):
    return {"groups": [{"name": "group", "defaults": {
        "host": host, "username": "TEST_ONLY_USER", "password": {"value": password}},
        "nodes": [{"name": name} for name in (names or ("node",))]}]}


def raw(document):
    return json.dumps(document, ensure_ascii=False).encode("utf-8")


@asynccontextmanager
async def runtime(load, tmp_path, monkeypatch, *, document=None, slots=1, destination="file"):
    snapshot = load(document or inventory())
    connector, store = Connector(), Store()
    monkeypatch.setattr(asyncssh, "connect", connector)
    limits = replace(snapshot.limits, max_connections_per_node=slots,
                     shutdown_grace_s=0.2)
    manager = SessionManager(Catalog(snapshot.nodes), AsyncSSHConnectionFactory(store, limits), limits)
    stream = io.StringIO()
    sink = JsonlAuditSink(tmp_path / "reload-audit.jsonl", 1000000, 2,
                          Redactor(snapshot.known_secrets, ()),
                          destination=destination, console_stream=stream)
    await sink.start()
    await manager.start()
    bootstrap = snapshot.inventory_bootstrap
    initial = InventoryCandidate(snapshot.nodes, bootstrap.group_names, bootstrap.known_secrets)
    registry = InventoryRegistry(initial, manager, sink)
    s = SimpleNamespace(snapshot=snapshot, bootstrap=bootstrap, manager=manager, store=store,
                        connector=connector, sink=sink, registry=registry, stream=stream)
    try:
        yield s
    finally:
        for conn in connector.connections:
            if conn.close_gate is not None:
                conn.close_gate.set()
        registry.begin_stopping()
        await manager.aclose(time.monotonic() + 0.3)
        await sink.aclose()
        await settle_manager(manager)
        assert not manager._sessions and not manager._tasks
        assert all(not pool.physicals for pool in manager._pools.values())


async def publish(s, document, **kwargs):
    candidate = parse_inventory(raw(document), s.bootstrap.source, s.bootstrap.environment)
    prepared = await s.manager.prepare_inventory(candidate)
    return await s.registry.publish(candidate, prepared, **kwargs)


@pytest.mark.parametrize("selection", [{}, {"groups": None}, {"inventory_file": None},
    {"groups": [], "inventory_file": "inventory.json"}, {"inventory_file": ""},
    {"inventory_file": True}])
def test_C1_source_is_exactly_one(load, selection):
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load(selection)


@pytest.mark.parametrize("mode", ["split", "legacy"])
@pytest.mark.parametrize("payload,code", [
    (b'{"groups":[],"groups":[]}', "CONFIG_DUPLICATE_KEY"),
    (b'\xef\xbb\xbf{"groups":[]}', "CONFIG_JSON_INVALID"),
    (b'{"groups":NaN}', "CONFIG_JSON_INVALID"),
    (b'{"groups":1e999}', "CONFIG_JSON_INVALID"),
    (b'{"groups":null}', "CONFIG_SCHEMA_INVALID"),
    (b'{"groups":{}}', "CONFIG_SCHEMA_INVALID"),
    (b'{"groups":[],"nodes":[]}', "CONFIG_SCHEMA_INVALID"),
    (b'{"groups":[{"name":"g","nodes":[],"defaults":{"port":true}}]}', "CONFIG_SCHEMA_INVALID"),
    (b'{"groups":[{"name":"g","nodes":[]},{"name":"g","nodes":[]}]}', "CONFIG_NAME_DUPLICATE"),
])
def test_C1_strict_both_inventory_modes(tmp_path, mode, payload, code):
    with pytest.raises(StartupError, match=code):
        parse_inventory(payload, InventorySource(tmp_path / 'i.json', tmp_path, mode), {})


def test_C1_split_paths_snapshot_and_legacy_projection(write_config, environment, tmp_path, keys, monkeypatch):
    data = inventory()
    node = data["groups"][0]["nodes"][0]
    key_dir = tmp_path / "service" / "inventory"
    key_dir.mkdir(parents=True)
    (key_dir / "key").write_bytes(keys[0].read_bytes())
    node.update(private_key="key", password={"env": "FROZEN"})
    write_config(data, "service/inventory/nodes.json")
    path = write_config({"inventory_file": "inventory/nodes.json",
                         "state": {"known_hosts": "trust"}}, "service/server.json")
    environment["FROZEN"] = "TEST_ONLY_SNAPSHOT_VALUE"
    snapshot = load_config(path, environment)
    bootstrap = snapshot.inventory_bootstrap
    assert bootstrap.source.path == key_dir / "nodes.json"
    assert snapshot.nodes[0].private_key == key_dir / "key"
    assert snapshot.state.known_hosts == path.parent / "trust"
    assert bootstrap.source_digest == hashlib.sha256(raw(data)).digest()
    environment["FROZEN"] = "TEST_ONLY_CHANGED_VALUE"
    monkeypatch.setenv("FROZEN", "TEST_ONLY_CHANGED_GLOBAL")
    with pytest.raises(TypeError):
        bootstrap.environment["FROZEN"] = "forbidden"
    again = parse_inventory(raw(data), bootstrap.source, bootstrap.environment)
    assert again.nodes[0].password == "TEST_ONLY_SNAPSHOT_VALUE"
    assert snapshot.inventory_bootstrap.known_secrets != snapshot.known_secrets
    legacy = InventorySource(path, path.parent, "legacy")
    assert parse_inventory(raw({"groups": [], "http": None, "limits": False}), legacy, {}).nodes == ()
    with pytest.raises(StartupError):
        parse_inventory(raw({"groups": [], "http": {}}), bootstrap.source, {})
    with pytest.raises(StartupError):
        parse_inventory(raw({"groups": [], "inventory_file": "new"}), legacy, {})


@pytest.mark.skipif(os.name == "nt", reason="POSIX native configuration paths require real POSIX")
def test_C1_posix_paths(tmp_path):
    from ssh_mcp_server.config import resolve_path
    assert resolve_path('/tmp/inventory', tmp_path, ()) == Path('/tmp/inventory')
    with pytest.raises(StartupError):
        resolve_path('C:/inventory', tmp_path, ())


@pytest.mark.parametrize("change", ["empty", "add", "delete", "rename", "group", "order", "defaults"])
def test_C2_atomic_complete_catalog_and_semantic_noop(load, tmp_path, monkeypatch, change):
    async def scenario():
        original = inventory("node", "second")
        async with runtime(load, tmp_path, monkeypatch, document=original) as s:
            old = s.registry.current
            before = dict(s.store.pins)
            assert not await publish(s, deepcopy(original))
            assert s.registry.current is old
            with pytest.raises(TypeError): old.revisions["node"] = 999
            with pytest.raises(TypeError): old.catalog._by_name["new"] = old.catalog._nodes[0]
            with pytest.raises(FrozenInstanceError): old.catalog._nodes = ()
            new = deepcopy(original)
            group = new["groups"][0]
            if change == "empty": new["groups"] = [{"name": "empty", "nodes": []}]
            if change == "add": group["nodes"].append({"name": "third"})
            if change == "delete": group["nodes"].pop(0)
            if change == "rename": group["nodes"][0]["name"] = "renamed"
            if change == "group": group["name"] = "new-group"
            if change == "order": group["nodes"].reverse()
            if change == "defaults": group["defaults"]["tags"] = ["new-tag"]
            assert await publish(s, new)
            assert s.registry.current.number == 2
            assert old.catalog.list_nodes(ListNodesInput()).nodes[0].name == "node"
            assert s.registry.current.group_names == tuple(g["name"] for g in new["groups"])
            assert not s.connector.calls and s.store.pins == before
            assert not await publish(s, new)
            assert s.registry.current.number == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("bad", ["duplicate", "secret", "key", "encoding", "endpoint", "cross-group"])
def test_C2_invalid_candidate_changes_nothing(load, tmp_path, monkeypatch, bad):
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            old, entries, secrets = s.registry.current, s.manager._current, s.sink.redactor._secrets
            data = inventory()
            group = data["groups"][0]
            if bad == "duplicate": group["nodes"].append({"name": "node"})
            if bad == "secret": group["defaults"]["password"] = {"env": "NOT_CAPTURED"}
            if bad == "key": group["defaults"]["private_key"] = "NOT_A_REAL_KEY_SENTINEL"
            if bad == "encoding": group["defaults"]["encoding"] = "base64_codec"
            if bad == "endpoint": group["defaults"]["host"] = "host with spaces"
            if bad == "cross-group": data["groups"].append({**deepcopy(group), "name": "other"})
            with pytest.raises(StartupError):
                await publish(s, data)
            assert s.registry.current is old and s.manager._current is entries
            assert s.sink.redactor._secrets is secrets
            assert not s.connector.calls and not s.store.pins
    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["started-fails", "finished-fails", "invoke-fails", "success", "timeout", "cancel"])
def test_G1_execute_admission_precedes_started_and_frozen_target_drains(load, tmp_path, monkeypatch, stage):
    from ssh_mcp_server.mcp_server import McpAdapter
    from test_commands import tool
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch, slots=2) as s:
            runner = OperationRunner(s.sink, sessions=s.manager, registry=s.registry)
            adapter = McpAdapter(s.snapshot, Catalog(s.snapshot.nodes), runner)
            sid = (await tool(adapter, 'connect_node', {'name': 'node'}))['data']['session_id']
            session = s.manager._sessions[sid]
            entered, gate = asyncio.Event(), asyncio.Event()
            append = s.sink.append
            async def blocked(record):
                if record.event == 'started' and record.tool == 'execute_command':
                    entered.set()
                    await gate.wait()
                    if stage == 'started-fails':
                        raise OSError('TEST_ONLY_PRIVATE')
                if record.event == 'finished' and record.tool == 'execute_command' and stage == 'finished-fails':
                    raise OSError('TEST_ONLY_PRIVATE')
                await append(record)
            monkeypatch.setattr(s.sink, 'append', blocked)
            seen = []
            async def execute(operation, command):
                seen.append(operation.context.binding)
                assert operation.node.host == 'a.example.invalid'
                if stage == 'invoke-fails':
                    raise ValueError('private')
                if stage == 'timeout':
                    raise OperationError('OPERATION_TIMEOUT')
                return OperationOutcome()
            monkeypatch.setattr(adapter.commands, 'execute', execute)
            task = asyncio.create_task(tool(adapter, 'execute_command', {'session_id': sid, 'command': 'cmd'}))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                assert session.state == 'BUSY' and session.operation is not None
                old = session.physical.revision
                assert await publish(s, inventory(host='b.example.invalid'))
                assert not old.accepting and session.retiring
                if stage == 'cancel':
                    task.cancel()
                gate.set()
                if stage == 'cancel':
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    result = await task
                    if stage == 'started-fails':
                        assert result['error']['code'] == 'AUDIT_UNAVAILABLE'
                    if stage == 'finished-fails':
                        assert result['audit_warning']
                await settle_manager(s.manager)
                assert sid not in s.manager._sessions and not runner._active
                assert not seen if stage in {'started-fails', 'cancel'} else seen
            finally:
                gate.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


def test_G1_unknown_connect_does_not_discover_later_addition(load, tmp_path, monkeypatch):
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            old = s.registry.current
            await publish(s, inventory('node', 'later'))
            with pytest.raises(OperationError, match='NODE_NOT_FOUND'):
                await s.manager.reserve_connect(old, 'later', context('later'))
            assert not s.connector.calls
    asyncio.run(scenario())


@pytest.mark.parametrize("destination", ["file", "console", "both"])
def test_S1_monotonic_secret_union_and_safe_reload_projection(load, tmp_path, monkeypatch, destination):
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch, destination=destination) as s:
            old = s.bootstrap.known_secrets[0]
            new = "TEST_ONLY_NEW_SECRET_LONG"
            await publish(s, inventory(password=new))
            await publish(s, {"groups": []})
            runner = OperationRunner(s.sink, registry=s.registry)
            await runner.run("list_nodes", "list", {"command": old + " " + new},
                             lambda ctx: asyncio.sleep(0, result=OperationOutcome()))
            text = s.stream.getvalue()
            if destination != "console": text += s.sink.path.read_text(encoding="utf-8")
            assert old not in text and new not in text and "[REDACTED]" in text
            rows = [json.loads(line) for line in text.splitlines()]
            assert all(not ({"path", "host", "digest", "username", "revision"} & row.keys())
                       for row in rows if row["event"] == "inventory_reload")
    asyncio.run(scenario())


def test_S1_slow_append_barrier_and_epoch_guard(load, tmp_path, monkeypatch):
    async def scenario():
        async with runtime(load, tmp_path, monkeypatch) as s:
            entered, gate = threading.Event(), threading.Event()
            append = s.sink._append_sync
            def slow(record):
                if record.event == "service_started":
                    entered.set()
                    assert gate.wait(5)
                return append(record)
            monkeypatch.setattr(s.sink, "_append_sync", slow)
            from ssh_mcp_server.models import ServiceRecord
            writing = asyncio.create_task(s.sink.append(ServiceRecord("test")))
            publishing = None
            active = True
            try:
                await asyncio.to_thread(entered.wait, 2)
                assert entered.is_set()
                publishing = asyncio.create_task(publish(s, inventory(password="TEST_ONLY_BARRIER_SECRET"),
                                                         publication_guard=lambda: active))
                await checkpoint()
                assert s.registry.current.number == 1
                active = False
                gate.set()
                await writing
                assert not await publishing
                assert s.registry.current.number == 1
                assert "TEST_ONLY_BARRIER_SECRET" not in s.sink.redactor._secrets
                active = True
                assert await publish(s, inventory(password="TEST_ONLY_BARRIER_SECRET"))
                assert s.sink.redactor.redact("TEST_ONLY_BARRIER_SECRET") == "[REDACTED]"
            finally:
                gate.set()
                await asyncio.gather(writing, *([publishing] if publishing else []), return_exceptions=True)
    asyncio.run(scenario())

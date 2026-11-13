"""Controlled protocol barriers prove generation, quota and cleanup ownership."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
import json
import time
from types import SimpleNamespace

import asyncssh
import pytest

from ssh_mcp_server import ssh
from ssh_mcp_server.audit import JsonlAuditSink, Redactor
from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.errors import OperationError
from ssh_mcp_server.known_hosts import Endpoint, HostKeyPin, canonical_public_key
from ssh_mcp_server.models import OperationContext
from ssh_mcp_server.operations import OperationOutcome
from inventory_support import connect_session, settle_manager
from ssh_mcp_server.sessions import SessionManager
from ssh_mcp_server.ssh import AsyncSSHConnectionFactory

pytestmark = pytest.mark.async_runtime


def context(name="node", seconds=5):
    now = time.monotonic()
    return OperationContext("test", datetime.now(UTC), now, now + seconds,
                            name, "test", "test", AsyncExitStack())


async def checkpoint():
    """An explicit scheduler barrier, without using elapsed sleep as evidence."""
    event = asyncio.Event()
    asyncio.get_running_loop().call_soon(event.set)
    await event.wait()


class Store:
    def __init__(self):
        self.locks, self.pins, self.commits = {}, {}, []
        self.entered, self.gate = asyncio.Event(), None
        self.failure = None

    def endpoint_lock(self, endpoint):
        return self.locks.setdefault(endpoint, asyncio.Lock())

    def pin_for(self, endpoint):
        return self.pins.get(endpoint)

    async def commit(self, endpoint, key, *, deadline):
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.failure:
            raise OperationError(self.failure)
        self.commits.append(endpoint)
        self.pins[endpoint] = HostKeyPin(endpoint, key)


class Connection:
    def __init__(self, observer, key):
        self.observer, self.key = observer, key
        self.closed = asyncio.Event()
        self.wait_entered = asyncio.Event()
        self.abort_entered = asyncio.Event()
        self.abort_count = self.close_count = 0
        self.close_gate = None

    def is_closed(self):
        return self.closed.is_set()

    def get_server_host_key(self):
        return self.key

    def close(self):
        self.close_count += 1
        if self.close_gate is None:
            self.abort()

    def abort(self):
        self.abort_count += 1
        self.abort_entered.set()
        self.observer.connection_lost(None)
        if self.close_gate is None or self.close_gate.is_set():
            self.closed.set()

    async def wait_closed(self):
        self.wait_entered.set()
        if self.close_gate is not None:
            await self.close_gate.wait()
            self.closed.set()
        await self.closed.wait()


class Connector:
    def __init__(self):
        self.key = asyncssh.generate_private_key("ssh-ed25519")
        self.calls, self.connections = [], []
        self.entered = asyncio.Queue()
        self.gate, self.failure = None, None
        self.on_auth = None

    async def __call__(self, host, port, **kwargs):
        observer = kwargs["client_factory"]()
        conn = Connection(observer, self.key)
        self.calls.append(kwargs)
        self.connections.append(conn)
        observer.connection_made(conn)
        assert observer.validate_host_public_key(host, host, port, self.key)
        await self.entered.put(conn)
        if self.gate is not None:
            await self.gate.wait()
        if self.failure:
            raise self.failure
        observer.auth_completed()
        if self.on_auth:
            self.on_auth()
        return conn


@asynccontextmanager
async def setup(load, monkeypatch, *, names=("node",), aliases=False,
                connections=5, slots=10, clock=time.monotonic):
    snapshot = load({"groups": [{"name": "group", "defaults": {
        "host": "test.example.invalid", "username": "TEST_ONLY_USER",
        "password": {"value": "TEST_ONLY_PASSWORD"}}, "nodes": [
            {"name": name, "host": "test.example.invalid" if aliases else f"node{index}.example.invalid"}
            for index, name in enumerate(names)]}]})
    limits = replace(snapshot.limits, max_connections_per_node=connections,
                     max_sessions_per_connection=slots, shutdown_grace_s=0.05)
    snapshot = replace(snapshot, limits=limits)
    store, connector = Store(), Connector()
    monkeypatch.setattr(asyncssh, "connect", connector)
    manager = SessionManager(Catalog(snapshot.nodes), AsyncSSHConnectionFactory(store, limits), limits, clock=clock)
    await manager.start()
    try:
        yield SimpleNamespace(manager=manager, store=store, connector=connector, snapshot=snapshot)
    finally:
        if connector.gate is not None:
            connector.gate.set()
        if store.gate is not None:
            store.gate.set()
        for conn in connector.connections:
            if conn.close_gate is not None:
                conn.close_gate.set()
        await manager.aclose(time.monotonic() + 1)
        await settle_manager(manager)
        assert not manager._sessions and not manager._tasks
        assert all(not pool.physicals for pool in manager._pools.values())


def invariants(manager):
    for pool in manager._pools.values():
        assert len(pool.physicals) <= manager._limits.max_connections_per_node
        for physical in pool.physicals:
            assert len(physical.ids) + len(physical.reservations) <= manager._limits.max_sessions_per_connection


@pytest.mark.parametrize("slots,connections", [(10, 5), (2, 3)])
def test_M2_capacity_random_ids_healthy_first_and_no_fixed_50(load, monkeypatch, slots, connections):
    async def scenario():
        async with setup(load, monkeypatch, slots=slots, connections=connections) as s:
            sessions = []
            for index in range(slots * connections):
                sessions.append(await connect_session(s.manager, "node", context()))
                invariants(s.manager)
                assert len(s.connector.calls) == index // slots + 1
            assert len({x.session_id for x in sessions}) == slots * connections
            assert all(40 <= len(x.session_id) <= 128 for x in sessions)
            with pytest.raises(OperationError, match="NODE_CAPACITY_EXCEEDED"):
                await connect_session(s.manager, "node", context())
            assert not hasattr(s.manager, "acquire") and not hasattr(s.manager, "_global")
    asyncio.run(scenario())


def test_M2_id_collision_regenerates_and_aliases_do_not_pool(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch, names=("node", "alias"), aliases=True) as s:
            a = await connect_session(s.manager, "node", context())
            values = iter([a.session_id, "TEST_ONLY_NEW_RANDOM_ID"])
            with monkeypatch.context() as patch:
                patch.setattr("ssh_mcp_server.sessions.secrets.token_urlsafe", lambda _: next(values))
                b = await connect_session(s.manager, "node", context())
            assert a.physical is b.physical and b.session_id != a.session_id
            alias = await connect_session(s.manager, "alias", context("alias"))
            assert alias.physical is not a.physical
    asyncio.run(scenario())


def test_M3_concurrent_reservations_and_second_approved_starts_shared_flight(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            reservations = []
            for _ in range(50):
                reservations.append(await s.manager.reserve_connect(s.manager.generation(), "node", context()))
                invariants(s.manager)
            with pytest.raises(OperationError, match="NODE_CAPACITY_EXCEEDED"):
                await s.manager.reserve_connect(s.manager.generation(), "node", context())
            assert not s.connector.calls
            s.connector.gate = asyncio.Event()
            second = asyncio.create_task(s.manager.activate_connect(reservations[1]))
            await s.connector.entered.get()
            assert reservations[0].state == "RESERVED"
            assert reservations[1].state == "APPROVED"
            invariants(s.manager)
            s.connector.gate.set()
            result = await second
            assert result.session_id in s.manager._sessions
            assert len(s.connector.calls) == 1
            for reservation in reservations:
                await s.manager.rollback(reservation)
            assert not s.manager._sessions[result.session_id].physical.transport.connection.is_closed()
    asyncio.run(scenario())


@pytest.mark.parametrize("index", [0, 1, 2])
def test_M3_one_cancel_does_not_cancel_shared_flight_or_committed_id(load, monkeypatch, index):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            s.connector.gate = asyncio.Event()
            tasks = [asyncio.create_task(connect_session(s.manager, "node", context())) for _ in range(3)]
            await s.connector.entered.get()
            await checkpoint()
            physical = s.manager._pools["node"].physicals[0]
            deadline = physical.flight.deadline
            tasks[index].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[index]
            assert len(physical.reservations) == 2 and not physical.flight.task.done()
            s.connector.gate.set()
            ids = await asyncio.gather(*(t for i, t in enumerate(tasks) if i != index))
            assert ids[0].physical is ids[1].physical and physical.flight.deadline == deadline
            reservation = await s.manager.reserve_connect(s.manager.generation(), "node", context())
            await s.manager.rollback(reservation)
            assert physical.healthy() and len(physical.ids) == 2
    asyncio.run(scenario())


def test_M3_short_waiter_deadline_and_half_connection_capacity(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch, connections=1) as s:
            s.connector.gate = asyncio.Event()
            first = asyncio.create_task(connect_session(s.manager, "node", context()))
            half = await s.connector.entered.get()
            with pytest.raises(OperationError, match="OPERATION_TIMEOUT"):
                await connect_session(s.manager, "node", context(seconds=0.01))
            assert not first.done()
            half.close_gate = asyncio.Event()
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            await half.wait_entered.wait()
            invariants(s.manager)
            with pytest.raises(OperationError, match="NODE_CAPACITY_EXCEEDED"):
                await connect_session(s.manager, "node", context())
            half.close_gate.set()
            await settle_manager(s.manager)
            assert not s.manager._pools["node"].physicals
    asyncio.run(scenario())


@pytest.mark.parametrize("failure,code", [
    (asyncssh.PermissionDenied("DIAGNOSTIC_SENTINEL"), "SSH_AUTH_FAILED"),
    (OSError("DIAGNOSTIC_SENTINEL"), "SSH_CONNECT_FAILED"),
    (TimeoutError("DIAGNOSTIC_SENTINEL"), "OPERATION_TIMEOUT")])
def test_S3_safe_shared_auth_failure_not_cached(load, monkeypatch, failure, code):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            s.connector.gate, s.connector.failure = asyncio.Event(), failure
            tasks = [asyncio.create_task(connect_session(s.manager, "node", context())) for _ in range(3)]
            half = await s.connector.entered.get()
            await checkpoint()
            s.connector.gate.set()
            errors = await asyncio.gather(*tasks, return_exceptions=True)
            assert all(isinstance(e, OperationError) and e.code == code for e in errors)
            assert all("DIAGNOSTIC_SENTINEL" not in str(e) for e in errors)
            assert half.closed.is_set() and half.abort_count >= 1
            s.connector.failure = None
            await connect_session(s.manager, "node", context())
            assert len(s.connector.calls) == 2
    asyncio.run(scenario())


def test_S3_explicit_parameters_commit_gate_and_alias_lock(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch, names=("node", "alias"), aliases=True) as s:
            s.store.gate = asyncio.Event()
            first = asyncio.create_task(connect_session(s.manager, "node", context()))
            await s.store.entered.wait()
            second = asyncio.create_task(connect_session(s.manager, "alias", context("alias")))
            await checkpoint()
            assert len(s.connector.calls) == 1 and not first.done() and not s.manager._sessions
            s.store.gate.set()
            a, b = await asyncio.gather(first, second)
            assert a.physical is not b.physical and len(s.store.pins) == 1
            flags = s.connector.calls[0]
            assert flags["client_keys"] is None and flags["known_hosts"] == ((), (), ())
            assert flags["config"] is None and flags["preferred_auth"] == ["password"]
            assert flags["keepalive_interval"] == 15 and flags["keepalive_count_max"] == 3
            for name in ("kbdint_auth", "host_based_auth", "gss_auth", "gss_kex",
                         "agent_forwarding", "client_host_keysign", "public_key_auth"):
                assert flags[name] is False
            for name in ("agent_path", "pkcs11_provider", "client_host_keys", "tunnel", "proxy_command"):
                assert flags[name] is None
            assert flags["disable_trivial_auth"] is True
    asyncio.run(scenario())


def test_M5_independent_idle_exact_expiry_and_last_close_capacity(load, monkeypatch):
    async def scenario():
        clock = [0.0]
        async with setup(load, monkeypatch, clock=lambda: clock[0], connections=1) as s:
            a = await connect_session(s.manager, "node", context())
            clock[0] = 100
            b = await connect_session(s.manager, "node", context())
            assert a.physical is b.physical
            clock[0] = 1800
            with pytest.raises(OperationError, match="SESSION_UNAVAILABLE"):
                await s.manager.reserve_execute(a.session_id, context())
            operation = await s.manager.reserve_execute(b.session_id, context())
            clock[0] = 9999
            await s.manager.reap_once()
            assert b.state == "BUSY"
            operation.exec_attempted = True
            await s.manager.complete_operation(operation)
            assert b.idle_since == 9999 and b.state == "IDLE"
            conn = b.physical.transport.connection
            conn.close_gate = asyncio.Event()
            clock[0] += 1800
            await s.manager.reap_once()
            await conn.wait_entered.wait()
            assert b.session_id not in s.manager._sessions
            assert len(s.manager._pools["node"].physicals) == 1
            with pytest.raises(OperationError, match="NODE_CAPACITY_EXCEEDED"):
                await connect_session(s.manager, "node", context())
            conn.close_gate.set()
            await settle_manager(s.manager)
            assert not s.manager._pools["node"].physicals
    asyncio.run(scenario())


def test_M6_single_id_busy_close_rollback_and_joiner_owner_failure(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            session = await connect_session(s.manager, "node", context())
            operation = await s.manager.reserve_execute(session.session_id, context())
            with pytest.raises(OperationError, match="SESSION_BUSY"):
                await s.manager.reserve_execute(session.session_id, context())
            with pytest.raises(OperationError, match="SESSION_BUSY"):
                await s.manager.reserve_close(session.session_id, False, context())
            assert operation.cancel_reason is None
            owner = await s.manager.reserve_close(session.session_id, True, context())
            joiner = await s.manager.reserve_close(session.session_id, True, context())
            waiting = asyncio.create_task(s.manager.activate_close(joiner))
            await checkpoint()
            assert operation.cancel_reason is None
            await s.manager.rollback(owner)
            await checkpoint()
            assert operation.cancel_reason == "OPERATION_CANCELLED"
            await s.manager.complete_operation(operation)
            assert (await waiting).closed
            assert session.session_id not in s.manager._sessions
    asyncio.run(scenario())


def test_M10_dead_observer_before_notification_and_old_callback_isolation(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            a = await connect_session(s.manager, "node", context())
            b = await connect_session(s.manager, "node", context())
            old = a.physical
            old.transport.observer.connection_lost(None)
            for session in (a, b):
                with pytest.raises(OperationError, match="SESSION_UNAVAILABLE"):
                    await s.manager.reserve_execute(session.session_id, context())
            fresh = await connect_session(s.manager, "node", context())
            await s.manager.on_disconnect(old)
            await settle_manager(s.manager)
            assert fresh.physical is not old and fresh.physical.healthy()
            assert s.manager._sessions[fresh.session_id] is fresh
    asyncio.run(scenario())


def test_M2_M3_sixty_concurrent_calls_hold_fifty_reservations_at_auth_barrier(load, monkeypatch):
    from ssh_mcp_server.mcp_server import McpAdapter
    from ssh_mcp_server.operations import OperationRunner
    from test_commands import Sink, tool
    async def scenario():
        async with setup(load, monkeypatch) as s:
            s.connector.gate = asyncio.Event()
            adapter = McpAdapter(s.snapshot, Catalog(s.snapshot.nodes), OperationRunner(Sink(), sessions=s.manager))
            tasks = [asyncio.create_task(tool(adapter, 'connect_node', {'name': 'node'})) for _ in range(60)]
            await s.connector.entered.get()
            async with asyncio.timeout(2):
                while sum(t.done() for t in tasks) < 10:
                    invariants(s.manager)
                    await checkpoint()
            physicals = s.manager._pools['node'].physicals
            assert len(physicals) == 5
            assert all(len(p.reservations) == 10 and not p.ids for p in physicals)
            assert len(s.connector.calls) == 1  # Same endpoint TOFU transaction lock.
            s.connector.gate.set()
            results = await asyncio.gather(*tasks)
            assert sum(r['ok'] for r in results) == 50
            assert [r['error']['code'] for r in results if not r['ok']] == ['NODE_CAPACITY_EXCEEDED'] * 10
            invariants(s.manager)
            assert len(s.manager._sessions) == 50 and len(s.connector.calls) == 5
    asyncio.run(scenario())


def test_M3_cancel_build_before_first_schedule_keeps_cleanup_owner(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch, connections=1) as s:
            original = s.manager._track
            def cancel_before_first_run(coroutine):
                task = original(coroutine)
                if coroutine.__qualname__.endswith('SessionManager._build'):
                    task.cancel()
                return task
            monkeypatch.setattr(s.manager, '_track', cancel_before_first_run)
            with pytest.raises(OperationError, match='SSH_CONNECT_FAILED'):
                await connect_session(s.manager, 'node', context())
            await settle_manager(s.manager)
            assert not s.connector.calls and not s.manager._pools['node'].physicals
    asyncio.run(scenario())

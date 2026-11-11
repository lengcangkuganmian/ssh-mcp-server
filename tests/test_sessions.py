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
from inventory_support import BindingRunner as OperationRunner, install_test_bindings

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
async def setup(load, monkeypatch, *, names=("node",), aliases=False, global_slots=16, node_slots=8):
    snapshot = load({"groups": [{"name": "group", "defaults": {
        "host": "test.example.invalid", "username": "TEST_ONLY_USER",
        "password": {"value": "TEST_ONLY_PASSWORD"}}, "nodes": [
            {"name": name, "host": "test.example.invalid" if aliases else f"node{index}.example.invalid"}
            for index, name in enumerate(names)]}]})
    limits = replace(snapshot.limits, max_concurrent_operations=global_slots,
                     max_operations_per_node=node_slots, shutdown_grace_s=0.1)
    store, connector = Store(), Connector()
    monkeypatch.setattr(asyncssh, "connect", connector)
    manager = ssh.SessionManager(Catalog(snapshot.nodes), store, limits)
    await manager.start()
    install_test_bindings(manager)
    try:
        yield SimpleNamespace(manager=manager, store=store, connector=connector, snapshot=snapshot)
    finally:
        for conn in connector.connections:
            if conn.close_gate is not None:
                conn.close_gate.set()
        await manager.aclose(time.monotonic() + 0.1)
        assert not manager._tasks and not manager._handles and not manager._leases
        assert manager._global._value == global_slots
        assert all(entry.quota._value == node_slots for entry in manager._entries.values())


def test_S1_singleflight_and_A3_explicit_parameters(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            s.connector.gate = asyncio.Event()
            contexts = [context() for _ in range(6)]
            tasks = [asyncio.create_task(s.manager.acquire("node", ctx)) for ctx in contexts]
            await s.connector.entered.get()
            await checkpoint()
            assert len(s.connector.calls) == 1
            assert s.manager._entries["node"].flight.waiters == 6
            s.connector.gate.set()
            leases = await asyncio.gather(*tasks)
            assert len({id(lease.connection) for lease in leases}) == 1
            assert leases[0]._handle.lease_count == 6
            assert leases[0]._handle.pending_claims == 0
            flags = s.connector.calls[0]
            assert flags["client_keys"] is None
            assert flags["known_hosts"] == ((), (), ()) and flags["config"] is None
            assert flags["preferred_auth"] == ["password"]
            for name in ("kbdint_auth", "host_based_auth", "gss_auth", "gss_kex",
                         "agent_forwarding", "client_host_keysign", "public_key_auth"):
                assert flags[name] is False
            for name in ("agent_path", "pkcs11_provider", "client_host_keys", "tunnel", "proxy_command"):
                assert flags[name] is None
            assert flags["disable_trivial_auth"] is True
            await asyncio.gather(*(ctx.cleanup.aclose() for ctx in contexts))
            assert leases[0]._handle.lease_count == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("index", [0, 1])
def test_S2_one_waiter_cancel_does_not_cancel_shared_flight(load, monkeypatch, index):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            s.connector.gate = asyncio.Event()
            contexts = [context() for _ in range(3)]
            tasks = [asyncio.create_task(s.manager.acquire("node", ctx)) for ctx in contexts]
            await s.connector.entered.get()
            await checkpoint()
            flight = s.manager._entries["node"].flight
            tasks[index].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[index]
            assert not flight.task.cancelled() and flight.waiters == 2
            s.connector.gate.set()
            leases = await asyncio.gather(*(task for i, task in enumerate(tasks) if i != index))
            assert leases[0].connection is leases[1].connection
            assert len(s.connector.calls) == 1
            await asyncio.gather(*(ctx.cleanup.aclose() for ctx in contexts))
    asyncio.run(scenario())


def test_S2_short_waiter_times_out_without_extending_or_cancelling_build(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            s.connector.gate = asyncio.Event()
            long_ctx, short_ctx = context(), context(seconds=0.05)
            first = asyncio.create_task(s.manager.acquire("node", long_ctx))
            await s.connector.entered.get()
            flight = s.manager._entries["node"].flight
            deadline = flight.deadline
            with pytest.raises(OperationError, match="OPERATION_TIMEOUT"):
                await s.manager.acquire("node", short_ctx)
            assert flight.deadline == deadline and not flight.task.done()
            s.connector.gate.set()
            await first
            await long_ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_S2_S4_last_cancel_waits_for_half_connection_and_blocks_new_generation(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            s.connector.gate = asyncio.Event()
            first = asyncio.create_task(s.manager.acquire("node", context()))
            half = await s.connector.entered.get()
            half.close_gate = asyncio.Event()
            first.cancel()
            await half.wait_entered.wait()
            first.cancel()
            new_ctx = context()
            second = asyncio.create_task(s.manager.acquire("node", new_ctx))
            await checkpoint()
            assert len(s.connector.calls) == 1 and not first.done()
            assert s.manager._entries["node"].flight.abandoned
            half.close_gate.set()
            with pytest.raises(asyncio.CancelledError):
                await first
            new = await s.connector.entered.get()
            assert new is not half and half.closed.is_set()
            s.connector.gate.set()
            await second
            await new_ctx.cleanup.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("failure,code", [
    (asyncssh.PermissionDenied("DIAGNOSTIC_SENTINEL"), "SSH_AUTH_FAILED"),
    (OSError("DIAGNOSTIC_SENTINEL"), "SSH_CONNECT_FAILED"),
    (TimeoutError("DIAGNOSTIC_SENTINEL"), "OPERATION_TIMEOUT"),
])
def test_S3_shared_failure_is_safe_not_cached_and_retry_succeeds(load, monkeypatch, failure, code):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            s.connector.gate, s.connector.failure = asyncio.Event(), failure
            tasks = [asyncio.create_task(s.manager.acquire("node", context())) for _ in range(3)]
            half = await s.connector.entered.get()
            await checkpoint()
            s.connector.gate.set()
            errors = await asyncio.gather(*tasks, return_exceptions=True)
            assert all(isinstance(error, OperationError) and error.code == code for error in errors)
            assert all("DIAGNOSTIC_SENTINEL" not in str(error) for error in errors)
            assert half.closed.is_set() and half.abort_count >= 1
            assert s.manager._entries["node"].flight is None
            s.connector.failure = None
            ctx = context()
            await s.manager.acquire("node", ctx)
            assert len(s.connector.calls) == 2
            await ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_S3_commit_failure_retry_and_endpoint_lock_budget(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            entry = s.manager._entries["node"]
            lock = s.store.endpoint_lock(entry.endpoint)
            await lock.acquire()
            try:
                with pytest.raises(OperationError, match="OPERATION_TIMEOUT"):
                    await s.manager.acquire("node", context(seconds=0.03))
                assert not s.connector.calls
            finally:
                lock.release()
            s.store.failure = "HOST_KEY_STORE_FAILED"
            with pytest.raises(OperationError, match="HOST_KEY_STORE_FAILED"):
                await s.manager.acquire("node", context())
            assert s.connector.connections[0].closed.is_set()
            s.store.failure = None
            ctx = context()
            await s.manager.acquire("node", ctx)
            await ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_S4_cancel_at_auth_return_and_publication_does_not_orphan(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            ctx = context()
            task = asyncio.create_task(s.manager.acquire("node", ctx))
            s.connector.on_auth = task.cancel
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not s.manager._leases
            assert all(conn.closed.is_set() for conn in s.connector.connections)
            assert s.manager._entries["node"].handle is None
            assert s.manager._entries["node"].flight is None
    asyncio.run(scenario())


def test_S5_dead_observer_window_and_old_lease_do_not_touch_new_handle(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            old_ctx, new_ctx = context(), context()
            old = await s.manager.acquire("node", old_ctx)
            old.connection.observer.connection_lost(OSError("DIAGNOSTIC_SENTINEL"))
            assert not old.connection.is_closed()
            new = await s.manager.acquire("node", new_ctx)
            assert old.connection is not new.connection
            await old_ctx.cleanup.aclose()
            await old.aclose()
            assert new._handle.lease_count == 1
            assert s.manager._entries["node"].handle is new._handle
            assert not new.connection.is_closed()
            await new_ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_T3_alias_endpoint_lock_covers_auth_through_commit(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch, names=("node", "alias"), aliases=True) as s:
            s.store.gate = asyncio.Event()
            first_ctx, second_ctx = context(), context("alias")
            first = asyncio.create_task(s.manager.acquire("node", first_ctx))
            await s.store.entered.wait()
            second = asyncio.create_task(s.manager.acquire("alias", second_ctx))
            await checkpoint()
            assert len(s.connector.calls) == 1
            assert s.manager._entries["alias"].flight is not None
            s.store.gate.set()
            await asyncio.gather(first, second)
            assert len(s.connector.calls) == 2 and len(s.store.pins) == 1
            assert len(s.manager._handles) == 2
            await first_ctx.cleanup.aclose()
            await second_ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_Q1_hot_node_waits_before_global_and_cancel_returns_each_token(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch, names=("node", "other", "third"), global_slots=2, node_slots=1) as s:
            a, b, c = context(), context("other"), context("third")
            lease = await s.manager.acquire("node", a)
            hot = asyncio.create_task(s.manager.acquire("node", context()))
            other = await s.manager.acquire("other", b)
            global_waiter = asyncio.create_task(s.manager.acquire("third", c))
            await checkpoint()
            assert s.manager._global._value == 0
            assert s.manager._entries["third"].quota._value == 0
            assert not hot.done() and not global_waiter.done()
            hot.cancel()
            global_waiter.cancel()
            await asyncio.gather(hot, global_waiter, return_exceptions=True)
            assert s.manager._entries["third"].quota._value == 1
            await lease.aclose()
            await other.aclose()
            assert s.manager._global._value == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["node", "global", "zero", "build"])
def test_Q2_absolute_deadline_covers_every_queue_and_connect(load, monkeypatch, phase):
    async def scenario():
        async with setup(load, monkeypatch, names=("node", "other"), global_slots=1, node_slots=1) as s:
            held_ctx = context()
            if phase in {"node", "global"}:
                await s.manager.acquire("node", held_ctx)
            if phase == "build":
                s.connector.gate = asyncio.Event()
                s.manager._limits = replace(s.manager._limits, connect_timeout_s=0.03)
            ctx = context("other" if phase == "global" else "node", seconds=0 if phase == "zero" else 0.05)
            with pytest.raises(OperationError, match="OPERATION_TIMEOUT"):
                await s.manager.acquire(ctx.node_name, ctx)
            if phase == "zero":
                assert not s.connector.calls
            if phase == "build":
                assert 0 < s.connector.calls[0]["connect_timeout"] <= 0.03
                assert s.connector.connections[0].closed.is_set()
            await held_ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_R1_idle_threshold_and_acquire_reaper_races(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            ctx = context()
            lease = await s.manager.acquire("node", ctx)
            await s.manager._reap_once(time.monotonic() + 10000)
            assert not lease.connection.is_closed()
            await ctx.cleanup.aclose()
            idle = lease._handle.idle_since
            await s.manager._reap_once(idle + s.manager._limits.idle_connection_s - 0.01)
            assert not lease.connection.is_closed()
            winner_ctx = context()
            winner = await s.manager.acquire("node", winner_ctx)
            await s.manager._reap_once(idle + s.manager._limits.idle_connection_s)
            assert not winner.connection.is_closed()
            await winner_ctx.cleanup.aclose()
            handle = winner._handle
            handle.connection.close_gate = asyncio.Event()
            await s.manager._reap_once(handle.idle_since + s.manager._limits.idle_connection_s)
            await handle.connection.wait_entered.wait()
            next_ctx = context()
            pending = asyncio.create_task(s.manager.acquire("node", next_ctx))
            await checkpoint()
            assert len(s.connector.calls) == 1 and not pending.done()
            handle.connection.close_gate.set()
            next_lease = await pending
            assert next_lease.connection is not winner.connection
            await next_ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_L2_L3_shutdown_owns_retiring_connections_and_releases_quotas(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            ctx = context()
            lease = await s.manager.acquire("node", ctx)
            lease.connection.close_gate = asyncio.Event()
            await ctx.cleanup.aclose()
            await s.manager._reap_once(lease._handle.idle_since + s.manager._limits.idle_connection_s)
            await lease.connection.wait_entered.wait()
            before = lease.connection.abort_count
            closing = asyncio.create_task(s.manager.aclose(time.monotonic()))
            await lease.connection.abort_entered.wait()
            assert lease.connection.abort_count > before
            assert not closing.done()
            lease.connection.close_gate.set()
            await closing
            await s.manager.aclose(time.monotonic())
            await lease.aclose()
            assert s.manager._global._value == 16
            with pytest.raises(OperationError, match="SERVICE_STOPPING"):
                await s.manager.acquire("node", context())
    asyncio.run(scenario())


def test_L3_drain_allows_admitted_waiter_and_direct_close_releases_active_lease(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            s.connector.gate = asyncio.Event()
            ctx = context()
            task = asyncio.create_task(s.manager.acquire("node", ctx))
            await s.connector.entered.get()
            deadline = time.monotonic() + 1
            s.manager.begin_stopping(deadline)
            s.manager.begin_stopping(deadline + 10)
            assert s.manager.shutdown_deadline == deadline
            with pytest.raises(OperationError, match="SERVICE_STOPPING"):
                await s.manager.acquire("node", context())
            s.connector.gate.set()
            lease = await task
            await s.manager.aclose(deadline)
            assert lease._released and lease.connection.is_closed()
            await ctx.cleanup.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("failure,code", [
    (OSError("HOST_PORT_USER_PASSWORD_PASSPHRASE_KEYPATH_DIAGNOSTIC"), "SSH_CONNECT_FAILED"),
    (asyncssh.PermissionDenied("HOST_PORT_USER_PASSWORD_PASSPHRASE_KEYPATH_DIAGNOSTIC"), "SSH_AUTH_FAILED"),
    (TimeoutError("HOST_PORT_USER_PASSWORD_PASSPHRASE_KEYPATH_DIAGNOSTIC"), "OPERATION_TIMEOUT"),
])
def test_E1_runner_audit_and_public_result_discard_library_payload(load, monkeypatch, tmp_path, capsys, failure, code):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            sink = JsonlAuditSink(tmp_path / "audit.jsonl", 100000, 1, Redactor((), ()))
            await sink.start()
            runner = OperationRunner(sink, sessions=s.manager)
            s.connector.failure = failure
            async def invoke(ctx):
                await runner.sessions.acquire("node", ctx)
                return OperationOutcome(data={"unexpected": True})
            result = await runner.run("test", "test", {}, invoke, node_name="node", timeout_s=1)
            assert not result.ok and result.error.code == code
            await sink.aclose()
            output = result.model_dump_json() + sink.path.read_text(encoding="utf-8")
            assert "HOST_PORT_USER_PASSWORD_PASSPHRASE_KEYPATH_DIAGNOSTIC" not in output
            assert "test.example.invalid" not in output and "TEST_ONLY_USER" not in output
            rows = [json.loads(row) for row in sink.path.read_text(encoding="utf-8").splitlines()]
            assert [row["event"] for row in rows[-2:]] == ["started", "finished"]
    asyncio.run(scenario())
    assert "DIAGNOSTIC" not in capsys.readouterr().err


def test_context_contract_precedence_and_unknown_name(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            with pytest.raises(OperationError, match="NODE_NOT_FOUND"):
                await s.manager.acquire("missing", context("missing"))
            for ctx in [context("other"), replace(context(), terminal=True),
                        replace(context(), deadline_monotonic=None)]:
                with pytest.raises(OperationError, match="INTERNAL_ERROR"):
                    await s.manager.acquire("node", ctx)
            assert not s.connector.calls
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["node", "global", "connect", "commit"])
def test_L2_direct_close_settles_admitted_acquires_before_return(load, monkeypatch, phase):
    async def scenario():
        async with setup(load, monkeypatch, names=("node", "other"), global_slots=1, node_slots=1) as s:
            if phase in {"node", "global"}:
                await s.manager.acquire("node", context())
            elif phase == "connect":
                s.connector.gate = asyncio.Event()
            else:
                s.store.gate = asyncio.Event()
            name = "other" if phase == "global" else "node"
            task = asyncio.create_task(s.manager.acquire(name, context(name)))
            if phase == "connect":
                await s.connector.entered.get()
            elif phase == "commit":
                await s.store.entered.wait()
            else:
                await checkpoint()
            await s.manager.aclose(time.monotonic() + 0.1)
            assert task.done()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not s.manager._acquirers and not s.manager._tasks
            assert s.manager._global._value == 1
            assert all(entry.quota._value == 1 for entry in s.manager._entries.values())
    asyncio.run(scenario())


def test_S4_cancel_during_claim_finalization_retires_unreturned_lease(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            entered, gate = asyncio.Event(), asyncio.Event()
            original = s.manager._leave_flight
            async def leave(entry, flight):
                await original(entry, flight)
                entered.set()
                await gate.wait()
            monkeypatch.setattr(s.manager, "_leave_flight", leave)
            ctx = context()
            task = asyncio.create_task(s.manager.acquire("node", ctx))
            await entered.wait()
            assert len(s.manager._leases) == 1
            task.cancel()
            await checkpoint()
            assert not task.done()
            gate.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not s.manager._leases and s.manager._entries["node"].handle is None
            assert s.connector.connections[0].closed.is_set()
            await ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_Q2_cached_claim_rechecks_deadline_inside_state_lock(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            original_ctx = context()
            lease = await s.manager.acquire("node", original_ctx)
            clock = [time.monotonic()]
            monkeypatch.setattr(ssh, "time", SimpleNamespace(monotonic=lambda: clock[0]))
            pending_ctx = context()
            await s.manager._lock.acquire()
            pending = asyncio.create_task(s.manager.acquire("node", pending_ctx))
            await checkpoint()
            assert not pending.done()
            clock[0] = pending_ctx.deadline_monotonic
            s.manager._lock.release()
            with pytest.raises(OperationError, match="OPERATION_TIMEOUT"):
                await pending
            assert lease._handle.lease_count == 1
            await original_ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_S5_disconnect_before_old_waiter_leaves_flight_reconnects(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch, global_slots=2, node_slots=2) as s:
            entered, gate = asyncio.Event(), asyncio.Event()
            original = s.manager._leave_flight
            old_flight = None

            async def leave(entry, flight):
                nonlocal old_flight
                if old_flight is None:
                    old_flight = flight
                    entered.set()
                    await gate.wait()
                await original(entry, flight)

            monkeypatch.setattr(s.manager, "_leave_flight", leave)
            old_ctx, new_ctx = context(), context()
            first = asyncio.create_task(s.manager.acquire("node", old_ctx))
            try:
                await entered.wait()
                entry = s.manager._entries["node"]
                old_handle = old_flight.handle
                assert entry.flight is old_flight and old_flight.task.done()
                assert old_flight.waiters == old_handle.pending_claims == 1
                assert old_handle.lease_count == 1 and not first.done()
                old_handle.observer.connection_lost(None)
                assert not old_handle.connection.is_closed()

                new = await s.manager.acquire("node", new_ctx)
                assert len(s.connector.calls) == 2
                assert new._handle is not old_handle
                assert entry.handle is new._handle and not new.connection.is_closed()
                assert s.manager._global._value == entry.quota._value == 0
            finally:
                gate.set()
                old = await first
                await old_ctx.cleanup.aclose()

            assert old._handle is old_handle
            assert old_flight.waiters == old_handle.pending_claims == 0
            assert old_handle.lease_count == 0
            assert entry.handle is new._handle and entry.flight is None
            assert new._handle.lease_count == 1 and not new.connection.is_closed()
            assert s.manager._global._value == entry.quota._value == 1
            await new_ctx.cleanup.aclose()
            assert s.manager._global._value == entry.quota._value == 2
    asyncio.run(scenario())


async def command_call(s, command="command", timeout=0.1, limit=100, runner=None):
    from ssh_mcp_server.commands import CommandService, CommandState
    from ssh_mcp_server.policy import CompiledCommandPolicy
    from test_commands import Sink
    runner = runner or OperationRunner(Sink(), sessions=s.manager)
    state = CommandState(limit)
    service = CommandService(Catalog(s.snapshot.nodes), s.manager, s.snapshot.limits,
                             CompiledCommandPolicy.from_config(s.snapshot.filter), runner)
    async def invoke(ctx):
        return await service.execute("node", command, ctx, state)
    return await runner.run("execute_command", "execute", {}, invoke, node_name="node",
                            timeout_s=timeout,
                            on_timeout=lambda ctx: state.result(ctx, code="OPERATION_TIMEOUT"))


def test_command_real_manager_queue_and_shared_connect_deadlines(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch, global_slots=2, node_slots=2) as s:
            s.connector.gate = asyncio.Event()
            long_ctx = context()
            first = asyncio.create_task(s.manager.acquire("node", long_ctx))
            await s.connector.entered.get()
            result = await command_call(s, timeout=0.05)
            assert result.error.code == "OPERATION_TIMEOUT" and result.data.stdout == ""
            assert len(s.connector.calls) == 1 and not first.done()
            assert s.manager._global._value == s.manager._entries["node"].quota._value == 1
            s.connector.gate.set()
            lease = await first
            held_ctx = context()
            await s.manager.acquire("node", held_ctx)
            result = await command_call(s, timeout=0.05)
            assert result.error.code == "OPERATION_TIMEOUT" and result.data.stdout == ""
            assert len(s.connector.calls) == 1
            await held_ctx.cleanup.aclose()
            await long_ctx.cleanup.aclose()
            assert s.manager._global._value == s.manager._entries["node"].quota._value == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_command_half_open_exec_invalidates_and_reconnects(load, monkeypatch, cancel):
    async def scenario():
        async with setup(load, monkeypatch, global_slots=1, node_slots=1) as s:
            ctx = context()
            lease = await s.manager.acquire("node", ctx)
            connection = lease.connection
            await ctx.cleanup.aclose()
            entered = asyncio.Event()
            sent = []
            async def half_open(command, **kwargs):
                sent.append(command)
                entered.set()
                await asyncio.Event().wait()
            connection.create_process = half_open
            task = asyncio.create_task(command_call(s, command="raw exec", timeout=2 if cancel else 0.05))
            await entered.wait()
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                result = await task
                assert result.error.code == "OPERATION_TIMEOUT" and result.data.stdout == ""
            assert sent == ["raw exec"]
            assert s.manager._entries["node"].handle is None
            assert s.manager._global._value == s.manager._entries["node"].quota._value == 1
            new_ctx = context()
            new = await s.manager.acquire("node", new_ctx)
            assert new.connection is not connection and len(s.connector.calls) == 2
            await new_ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_invalidate_old_generation_does_not_retire_new_generation(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            old_ctx, new_ctx = context(), context()
            old = await s.manager.acquire("node", old_ctx)
            old.connection.observer.connection_lost(None)
            new = await s.manager.acquire("node", new_ctx)
            await asyncio.gather(old.invalidate(), old.invalidate())
            assert s.manager._entries["node"].handle is new._handle
            assert not new.connection.is_closed() and len(s.connector.calls) == 2
            await old_ctx.cleanup.aclose()
            await new_ctx.cleanup.aclose()
    asyncio.run(scenario())


def test_command_stubborn_reader_released_by_connection_abort(load, monkeypatch):
    from test_commands import Channel, Stream
    async def scenario():
        async with setup(load, monkeypatch, global_slots=1, node_slots=1) as s:
            ctx = context()
            lease = await s.manager.acquire("node", ctx)
            conn = lease.connection
            await ctx.cleanup.aclose()
            entered, aborted, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
            class Reader:
                async def read(self, size):
                    entered.set()
                    try:
                        try:
                            await aborted.wait()
                        except asyncio.CancelledError:
                            await aborted.wait()
                        return b""
                    finally:
                        exited.set()
            original_abort = conn.abort
            def abort():
                original_abort()
                aborted.set()
            conn.abort = abort
            channel = Channel()
            channel.stdout, channel.stderr = Reader(), Stream(())
            channel.stdin = SimpleNamespace(write_eof=lambda: None)
            async def open_exec(command, **kwargs):
                return channel
            conn.create_process = open_exec
            from test_commands import Sink
            runner = OperationRunner(Sink(), sessions=s.manager)
            start = time.monotonic()
            task = asyncio.create_task(command_call(s, timeout=0.05, runner=runner))
            await entered.wait()
            await asyncio.sleep(0.1)
            assert not task.done() and task in runner._active
            closing = asyncio.create_task(runner.aclose(time.monotonic() + 3))
            await checkpoint()
            assert not closing.done()
            result = await task
            await closing
            assert not runner._active
            assert result.error.code == "OPERATION_TIMEOUT"
            assert time.monotonic() - start >= 1
            assert aborted.is_set() and exited.is_set() and channel.closed
            assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()
                        and not t.done() and getattr(t.get_coro(), "__qualname__", "").startswith("CommandState.read")]
            assert s.manager._global._value == s.manager._entries["node"].quota._value == 1
    asyncio.run(scenario())


def test_open_exec_repeated_cancel_while_invalidate_locked(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch, global_slots=1, node_slots=1) as s:
            ctx = context()
            lease = await s.manager.acquire("node", ctx)
            conn = lease.connection
            entered = asyncio.Event()
            sent = []
            async def half_open(command, **kwargs):
                sent.append(command)
                entered.set()
                await asyncio.Event().wait()
            conn.create_process = half_open
            task = asyncio.create_task(lease.open_exec("one command"))
            await entered.wait()
            await s.manager._lock.acquire()
            try:
                task.cancel()
                await checkpoint()
                assert s.manager._lock._waiters
                task.cancel()
                task.cancel()
                await checkpoint()
                assert not task.done()
            finally:
                s.manager._lock.release()
            with pytest.raises(asyncio.CancelledError):
                await task
            await conn.abort_entered.wait()
            assert conn.closed.is_set() and s.manager._entries["node"].handle is None
            await ctx.cleanup.aclose()
            assert s.manager._global._value == s.manager._entries["node"].quota._value == 1
            fresh_ctx = context()
            fresh = await s.manager.acquire("node", fresh_ctx)
            assert fresh.connection is not conn and len(s.connector.calls) == 2
            assert sent == ["one command"]
            await fresh_ctx.cleanup.aclose()
            await checkpoint()
            assert not [t for t in s.manager._tasks if t is not s.manager._reaper and not t.done()]
    asyncio.run(scenario())


@pytest.mark.parametrize('race', ['pending', 'late', 'done'])
@pytest.mark.parametrize('locked', [False, True])
def test_scp_opener_owns_late_process_and_exact_generation(load, monkeypatch, race, locked):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            ctx = context()
            lease = await s.manager.acquire('node', ctx)
            entered, release = asyncio.Event(), asyncio.Event()
            calls, openers, processes = [], [], []
            requester = None
            class Process:
                closed = False
                def close(self): self.closed = True
                async def wait_closed(self): assert self.closed
            async def create(*args, **kwargs):
                calls.append((args, kwargs))
                openers.append(asyncio.current_task())
                entered.set()
                process = Process()
                processes.append(process)
                if race == 'done':
                    requester.cancel()
                    return process
                try: await release.wait()
                except asyncio.CancelledError:
                    if race == 'pending': raise
                return process
            lease.connection.create_process = create
            requester = asyncio.create_task(lease.open_scp('t', '/safe'))
            await entered.wait()
            if locked: await s.manager._lock.acquire()
            try:
                requester.cancel()
                await checkpoint()
                requester.cancel()
                await checkpoint()
                if locked: assert not requester.done()
            finally:
                if locked: s.manager._lock.release()
                release.set()
            with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(requester, 2)
            assert len(calls) == 1 and all(task.done() for task in openers)
            if race != 'pending': assert all(process.closed for process in processes)
            assert lease._handle.close_task.done() and lease.connection.is_closed()
            newer_context = context()
            newer = await s.manager.acquire('node', newer_context)
            assert newer.connection is not lease.connection
            await lease._retire_and_wait()
            assert s.manager._entries['node'].handle is newer._handle and newer._handle.usable()
            await ctx.cleanup.aclose()
            await newer_context.cleanup.aclose()
            assert not s.manager._leases
    asyncio.run(scenario())


def test_scp_validation_does_not_retire_healthy_generation(load, monkeypatch):
    async def scenario():
        async with setup(load, monkeypatch) as s:
            ctx = context()
            lease = await s.manager.acquire('node', ctx)
            with pytest.raises(OperationError, match='SCP_PATH_UNSUPPORTED'):
                await lease.open_scp('t', '/bad;command')
            assert lease._handle.usable() and lease._handle.close_task is None
            await ctx.cleanup.aclose()
    asyncio.run(scenario())

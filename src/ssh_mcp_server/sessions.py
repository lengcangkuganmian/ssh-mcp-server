"""One coordinator for logical IDs, reservations and physical resource ownership.

All index and accounting changes use state_lock. I/O is owned by supervised tasks
outside the lock; a response future never substitutes for resource termination.
"""

import asyncio
from dataclasses import dataclass, field
import hashlib
import secrets
import time
from types import MappingProxyType
from typing import Any, Callable

from .catalog import Catalog
from .errors import OperationError
from .models import (Limits, ResolvedNode, InventoryCandidate, InventoryGeneration,
                     InvocationBinding, OperationContext, ConnectNodeData, CloseSessionData)
from .operations import _settle
from .ports import ConnectionFactory
from .switch_cli import require_supported


def _identity(node):
    template = node.template
    switch = node.os_type if node.os_type in {"ios", "vrp"} else None
    return (node.host, node.port, node.username, node.password, node.private_key,
            node.private_key_bytes, node.passphrase, node.encoding, switch,
            template.name if template else None, template.cli_profile if template else None,
            node.ssh_profile, node.host_key_sha256, node.enable_password)


def _future():
    return asyncio.get_running_loop().create_future()


@dataclass(eq=False, repr=False)
class NodeRevision:
    revision: int
    node: ResolvedNode
    prepared: Any
    accepting: bool = True


@dataclass(eq=False, repr=False)
class NodePool:
    name: str
    physicals: list = field(default_factory=list)


@dataclass(eq=False, repr=False)
class PhysicalConnection:
    pool: NodePool
    revision: NodeRevision
    sequence: int
    state: str = "CONNECTING"
    transport: Any = None
    flight: Any = None
    ids: set = field(default_factory=set)
    reservations: set = field(default_factory=set)
    close_task: Any = None
    dead: bool = False

    def healthy(self):
        return not self.dead and self.transport is not None and self.transport.is_healthy()


@dataclass(eq=False, repr=False)
class Flight:
    deadline: float
    result: Any = field(default_factory=_future)
    task: Any = None
    abandoned: bool = False


@dataclass(eq=False, repr=False)
class ConnectionReservation:
    physical: PhysicalConnection
    binding: InvocationBinding
    context: OperationContext
    state: str = "RESERVED"
    changed: Any = field(default_factory=asyncio.Event)


@dataclass(eq=False, repr=False)
class LogicalSession:
    session_id: str
    physical: PhysicalConnection
    idle_since: float
    state: str = "IDLE"
    operation: Any = None
    close_reservation: Any = None
    close_task: Any = None
    retiring: bool = False


@dataclass(eq=False, repr=False)
class SessionOperation:
    session: LogicalSession
    context: OperationContext
    previous_idle_since: float
    cancel_reason: str | None = None
    exec_attempted: bool = False
    worker: Any = None
    attempt: Any = None
    readers: list = field(default_factory=list)
    resources: Any = None
    state: Any = None
    result: Any = field(default_factory=_future)
    terminal: Any = field(default_factory=_future)
    finalizer: Any = None
    finished: bool = False

    @property
    def physical(self):
        return self.session.physical

    @property
    def node(self):
        return self.context.binding.node

    def request_stop(self, reason):
        # A completed outcome is immutable even if force arrives before finished.
        if self.result.done() or self.cancel_reason is not None:
            return
        self.cancel_reason = reason
        if self.attempt is not None:
            self.attempt.request_stop(self.cancel_reason)
        if self.worker is not None and not self.worker.done():
            self.worker.cancel()


@dataclass(eq=False, repr=False)
class CloseReservation:
    session: LogicalSession
    context: OperationContext
    force: bool
    parent: Any = None
    decision: Any = field(default_factory=_future)
    activated: bool = False


@dataclass(frozen=True, repr=False)
class PreparedInventory:
    nodes: tuple


@dataclass(frozen=True, repr=False)
class PoolInstallPlan:
    current: dict
    all_revisions: dict
    revisions: Any
    next_revision: int


class SessionManager:
    """The only capacity ledger, spanning every revision of each node name."""

    def __init__(self, catalog: Catalog, factory: ConnectionFactory, limits: Limits,
                 *, clock: Callable[[], float] = time.monotonic):
        self._catalog, self.factory, self._limits, self.clock = catalog, factory, limits, clock
        self.state_lock = self._lock = asyncio.Lock()
        self._current = {}
        self._all_revisions = {}
        self._pools = {}
        self._sessions = {}
        self._tasks = set()
        self._next_revision = self._sequence = 1
        self._started = self._stopping = False
        self._reaper = self._close_task = None
        self.shutdown_deadline = None

    def _track(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        def done(completed):
            self._tasks.discard(completed)
            if not completed.cancelled():
                completed.exception()
        task.add_done_callback(done)
        return task

    async def prepare_inventory(self, candidate):
        def prepare():
            return PreparedInventory(tuple((node, self.factory.prepare(node), None)
                                           for node in candidate.nodes))
        prepared, cancelled = await _settle(asyncio.create_task(asyncio.to_thread(prepare)))
        if cancelled:
            raise asyncio.CancelledError
        return prepared

    def plan_inventory(self, prepared):
        current, all_revisions, next_revision = {}, dict(self._all_revisions), self._next_revision
        for node, target, _ in prepared.nodes:
            revision = self._current.get(node.name)
            if revision is None or _identity(revision.node) != _identity(node):
                revision = NodeRevision(next_revision, node, target)
                next_revision += 1
                all_revisions[revision.revision] = revision
            current[node.name] = revision
        return PoolInstallPlan(current, all_revisions, MappingProxyType(
            {name: rev.revision for name, rev in current.items()}), next_revision)

    def install_inventory(self, plan):
        """Synchronous publication only; cleanup coroutines cannot run in this transaction."""
        for name, revision in self._current.items():
            if plan.current.get(name) is not revision:
                revision.accepting = False
        self._current, self._all_revisions = plan.current, plan.all_revisions
        self._next_revision = plan.next_revision
        for pool in self._pools.values():
            for physical in pool.physicals:
                if not physical.revision.accepting:
                    if physical.state == "READY":
                        physical.state = "DRAINING"
                    for reservation in physical.reservations:
                        reservation.changed.set()
                    for session in physical.ids:
                        session.retiring = True

    def drain_inventory(self):
        for pool in tuple(self._pools.values()):
            for physical in tuple(pool.physicals):
                for session in tuple(physical.ids):
                    if session.retiring and session.operation is None:
                        self._start_close(session)
                if not physical.revision.accepting:
                    self._maybe_close_physical(physical)
        self._collect()

    @property
    def revisions(self):
        return MappingProxyType({name: rev.revision for name, rev in self._current.items()})

    def generation(self):
        return InventoryGeneration(1, self._catalog, self.revisions, ())

    async def start(self):
        if self._started:
            return
        prepared = await self.prepare_inventory(InventoryCandidate(self._catalog._nodes, (), ()))
        async with self.state_lock:
            self.install_inventory(self.plan_inventory(prepared))
            self._started = True
        self._reaper = self._track(self._reap())

    def _check_service(self):
        if self._stopping:
            raise OperationError("SERVICE_STOPPING")
        if not self._started:
            raise OperationError("INTERNAL_ERROR")

    def _check_deadline(self, context):
        if context.deadline_monotonic is not None and time.monotonic() >= context.deadline_monotonic:
            raise OperationError("OPERATION_TIMEOUT")

    async def reserve_connect(self, generation, name, context):
        async with self.state_lock:
            self._check_service()
            generation = generation() if callable(generation) else generation
            node = generation.catalog.require_node(name)
            require_supported(node)
            revision = self._current.get(name)
            if revision is None or generation.revisions.get(name) != revision.revision:
                raise OperationError("NODE_CHANGED")
            binding = context.binding = InvocationBinding(generation, node, revision.revision)
            context.node_name = name
            pool = self._pools.get(name)
            if pool is None:
                pool = self._pools[name] = NodePool(name)
            physical = None
            for state in (() if node.os_type in {"ios", "vrp"} else ("READY", "CONNECTING")):
                for item in pool.physicals:
                    if (item.revision is revision and item.state == state
                            and (state != "READY" or item.healthy())
                            and len(item.ids) + len(item.reservations) < self._limits.max_sessions_per_connection):
                        physical = item
                        break
                if physical is not None:
                    break
            if physical is None:
                if len(pool.physicals) >= self._limits.max_connections_per_node:
                    raise OperationError("NODE_CAPACITY_EXCEEDED")
                physical = PhysicalConnection(pool, revision, self._sequence)
                self._sequence += 1
                pool.physicals.append(physical)
            reservation = ConnectionReservation(physical, binding, context)
            physical.reservations.add(reservation)
            return reservation

    async def activate_connect(self, reservation):
        physical, context = reservation.physical, reservation.context
        async with self.state_lock:
            self._check_deadline(context)
            if not physical.revision.accepting:
                raise OperationError("NODE_CHANGED")
            if reservation.state != "RESERVED":
                raise OperationError("INTERNAL_ERROR")
            reservation.state = "APPROVED"
            if physical.state == "CONNECTING" and physical.flight is None:
                flight = physical.flight = Flight(context.deadline_monotonic)
                # Observe failure even when all waiters leave.
                flight.result.add_done_callback(lambda f: None if f.cancelled() else f.exception())
                flight.task = self._track(self._build(physical, flight))
                flight.task.add_done_callback(lambda task: self._track(
                    self._cancelled_build(physical, flight)) if task.cancelled() else None)
            flight = physical.flight
        if physical.state != "READY":
            if flight is None:
                raise OperationError("SSH_CONNECT_FAILED")
            changed = asyncio.create_task(reservation.changed.wait())
            try:
                async with asyncio.timeout_at(min(context.deadline_monotonic, flight.deadline)):
                    await asyncio.wait((flight.result, changed), return_when=asyncio.FIRST_COMPLETED)
                    if reservation.changed.is_set():
                        raise OperationError("NODE_CHANGED")
                    await asyncio.shield(flight.result)
            except TimeoutError:
                raise OperationError("OPERATION_TIMEOUT") from None
            finally:
                changed.cancel()
                await asyncio.gather(changed, return_exceptions=True)
        return await self.commit_session(reservation)

    async def _cancelled_build(self, physical, flight):
        """A task cancelled before first execution still owns its ledger item."""
        async with self.state_lock:
            if not flight.result.done():
                flight.result.set_exception(OperationError("SSH_CONNECT_FAILED"))
            if physical.transport is None:
                self._remove_physical(physical)
            else:
                self._ensure_physical_close(physical)

    async def _build(self, physical, flight):
        transport = None
        try:
            transport = await self.factory.connect(physical.revision.prepared, flight.deadline,
                                                   lambda: self._lost(physical))
            async with self.state_lock:
                physical.transport = transport
                if (flight.abandoned or self._stopping or not physical.revision.accepting
                        or not physical.reservations or not physical.healthy()):
                    physical.state = "CLOSING"
                    self._ensure_physical_close(physical)
                    if not flight.result.done():
                        flight.result.set_exception(OperationError(
                            "NODE_CHANGED" if not physical.revision.accepting else "SSH_CONNECT_FAILED"))
                else:
                    physical.state = "READY"
                    flight.result.set_result(transport)
        except BaseException as error:
            async with self.state_lock:
                physical.state = "CLOSING"
                if physical.transport is None and transport is not None:
                    physical.transport = transport
                if not flight.result.done():
                    flight.result.set_exception(error if isinstance(error, OperationError)
                                                else OperationError("SSH_CONNECT_FAILED"))
                # The factory returns/errors only after its partial resource settles.
                if physical.transport is None:
                    self._remove_physical(physical)
                else:
                    self._ensure_physical_close(physical)

    async def commit_session(self, reservation):
        async with self.state_lock:
            physical, context = reservation.physical, reservation.context
            if not physical.revision.accepting:
                raise OperationError("NODE_CHANGED")
            self._check_service()
            self._check_deadline(context)
            if reservation.state != "APPROVED" or physical.state != "READY" or not physical.healthy():
                raise OperationError("SSH_CONNECT_FAILED")
            session_id = secrets.token_urlsafe(32)
            while session_id in self._sessions:
                session_id = secrets.token_urlsafe(32)
            session = LogicalSession(session_id, physical, self.clock())
            physical.reservations.remove(reservation)
            reservation.state = "COMMITTED"
            physical.ids.add(session)
            self._sessions[session_id] = session
            context.session_ref = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
            cli = getattr(physical.transport, "switch_cli", None)
            return ConnectNodeData(session_id=session_id, name=context.node_name,
                                   idle_timeout_s=self._limits.session_idle_timeout_s,
                                   mode=cli.mode if cli else None,
                                   query_mode="whitelist" if cli else None)

    def _resolve(self, session_id, context, generation):
        self._check_service()
        generation = generation() if callable(generation) else generation
        session = self._sessions.get(session_id)
        if session is None or session.retiring or not session.physical.revision.accepting or not session.physical.healthy():
            raise OperationError("SESSION_UNAVAILABLE")
        context.binding = InvocationBinding(generation,
            generation.catalog.require_node(session.physical.pool.name), session.physical.revision.revision)
        context.node_name = context.binding.node.name
        context.session_ref = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        if (session.state == "IDLE" and session.close_reservation is None
                and self.clock() >= session.idle_since + self._limits.session_idle_timeout_s):
            self._start_close(session)
            raise OperationError("SESSION_UNAVAILABLE")
        return session

    async def reserve_execute(self, session_id, context, generation=None):
        async with self.state_lock:
            session = self._resolve(session_id, context, generation or self.generation())
            require_supported(session.physical.revision.node)
            if session.close_reservation is not None or session.state == "CLOSING":
                raise OperationError("SESSION_CLOSING")
            if session.state != "IDLE":
                raise OperationError("SESSION_BUSY")
            operation = SessionOperation(session, context, session.idle_since)
            session.state, session.operation = "BUSY", operation
            return operation

    async def reserve_close(self, session_id, force, context, generation=None):
        async with self.state_lock:
            session = self._resolve(session_id, context, generation or self.generation())
            context.force = force
            if session.state == "CLOSING" or session.close_reservation is not None:
                if not force:
                    raise OperationError("SESSION_CLOSING")
                return CloseReservation(session, context, force, parent=session.close_reservation)
            if session.operation is not None and not force:
                raise OperationError("SESSION_BUSY")
            reservation = CloseReservation(session, context, force)
            session.close_reservation = reservation
            return reservation

    async def activate_close(self, reservation):
        session, context = reservation.session, reservation.context
        try:
            async with asyncio.timeout_at(context.deadline_monotonic):
                while True:
                    async with self.state_lock:
                        self._check_deadline(context)
                        if session.close_task is not None:
                            closing = session.close_task
                            break
                        parent = session.close_reservation
                        if parent is None or parent is reservation:
                            if session.retiring or not session.physical.healthy():
                                raise OperationError("SESSION_UNAVAILABLE")
                            session.close_reservation = reservation
                            reservation.activated = True
                            closing = self._start_close(session, stop=True)
                            if not reservation.decision.done():
                                reservation.decision.set_result(True)
                            break
                    # An unapproved owner may not be cancelled by a joiner.
                    await asyncio.shield(parent.decision)
                await asyncio.shield(closing)
        except TimeoutError:
            raise OperationError("SESSION_CLOSE_FAILED") from None
        return CloseSessionData(session_id=session.session_id, closed=True)

    async def rollback(self, admission):
        async with self.state_lock:
            if isinstance(admission, ConnectionReservation):
                if admission.state in {"RESERVED", "APPROVED"}:
                    admission.state = "RELEASED"
                    physical = admission.physical
                    physical.reservations.discard(admission)
                    self._maybe_close_physical(physical)
            elif isinstance(admission, SessionOperation):
                if admission.worker is None:
                    self._complete_locked(admission)
            elif isinstance(admission, CloseReservation):
                session = admission.session
                if session.close_reservation is admission and not admission.activated:
                    session.close_reservation = None
                    if not admission.decision.done():
                        admission.decision.set_result(False)
                    if session.retiring and session.operation is None:
                        self._start_close(session)
            self._collect()

    async def complete_operation(self, operation):
        operation.finished = True
        if operation.finalizer is None:
            operation.finalizer = self._track(self._complete(operation))
        # Settle immediately when finite resources already ended, otherwise retain owner.
        if operation.resources is None or operation.resources.done():
            await asyncio.shield(operation.finalizer)

    async def _complete(self, operation):
        if operation.worker is not None:
            await asyncio.gather(operation.worker, return_exceptions=True)
        if operation.resources is not None:
            await asyncio.shield(operation.resources)
        async with self.state_lock:
            self._complete_locked(operation)

    def _complete_locked(self, operation):
        session = operation.session
        if session.operation is not operation:
            return
        session.operation = None
        session.idle_since = self.clock() if operation.exec_attempted else operation.previous_idle_since
        if (session.state == "CLOSING" or session.retiring or not session.physical.healthy()
                or self._stopping or self.clock() >= session.idle_since + self._limits.session_idle_timeout_s):
            self._start_close(session)
        else:
            session.state = "IDLE"
        if not operation.terminal.done():
            operation.terminal.set_result(None)

    async def mark_unsettled(self, operation):
        async with self.state_lock:
            self._start_close(operation.session)

    def _start_close(self, session, *, stop=False):
        session.state = "CLOSING"
        if stop and session.operation is not None:
            session.operation.request_stop("OPERATION_CANCELLED")
        if session.close_task is None:
            session.close_task = self._track(self._close_session(session))
        return session.close_task

    async def _close_session(self, session):
        operation = session.operation
        if operation is not None:
            await asyncio.shield(operation.terminal)
        async with self.state_lock:
            if self._sessions.get(session.session_id) is session:
                del self._sessions[session.session_id]
            physical = session.physical
            physical.ids.discard(session)
            closing = self._maybe_close_physical(physical)
        if closing is not None:
            await asyncio.shield(closing)

    def _maybe_close_physical(self, physical):
        if physical.ids or physical.reservations:
            return None
        physical.state = "CLOSING"
        if physical.flight is not None and not physical.flight.task.done() and physical.transport is None:
            if not physical.flight.abandoned:
                physical.flight.abandoned = True
                # The factory retains partial connections until actual closure.
                physical.flight.task.cancel()
            return physical.flight.task
        if physical.transport is None:
            self._remove_physical(physical)
            return None
        return self._ensure_physical_close(physical)

    def _ensure_physical_close(self, physical):
        if physical.close_task is None:
            physical.close_task = self._track(self._close_physical(physical))
        return physical.close_task

    async def _close_physical(self, physical):
        try:
            cli = getattr(physical.transport, "switch_cli", None)
            if cli is not None:
                deadline = time.monotonic() + self._limits.shutdown_grace_s
                if self.shutdown_deadline is not None:
                    deadline = min(deadline, self.shutdown_deadline)
                await cli.logout(deadline)
            physical.transport.close()
        except Exception:
            physical.transport.abort()
        await physical.transport.wait_closed()
        async with self.state_lock:
            self._remove_physical(physical)

    def _remove_physical(self, physical):
        if physical in physical.pool.physicals:
            physical.pool.physicals.remove(physical)
        self._collect()

    def _collect(self):
        live = {p.revision.revision for pool in self._pools.values() for p in pool.physicals}
        for number, revision in tuple(self._all_revisions.items()):
            if not revision.accepting and number not in live:
                del self._all_revisions[number]
        for name, pool in tuple(self._pools.items()):
            if not pool.physicals and name not in self._current:
                del self._pools[name]

    def _lost(self, physical):
        physical.dead = True
        self._track(self.on_disconnect(physical))

    async def on_disconnect(self, physical):
        async with self.state_lock:
            physical.dead = True
            physical.state = "DRAINING"
            for session in tuple(physical.ids):
                session.retiring = True
                if session.operation is not None:
                    session.operation.request_stop("EXECUTION_FAILED")
                self._start_close(session)
            self._maybe_close_physical(physical)

    async def reap_once(self, now=None):
        now = self.clock() if now is None else now
        async with self.state_lock:
            for session in tuple(self._sessions.values()):
                if (session.state == "IDLE" and session.close_reservation is None
                        and now >= session.idle_since + self._limits.session_idle_timeout_s):
                    self._start_close(session)

    async def _reap(self):
        while True:
            await asyncio.sleep(min(1.0, self._limits.session_idle_timeout_s))
            await self.reap_once()

    def begin_stopping(self, deadline=None):
        self._stopping = True
        if self.shutdown_deadline is None and deadline is not None:
            self.shutdown_deadline = deadline

    async def aclose(self, deadline):
        self.begin_stopping(deadline)
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        _, cancelled = await _settle(self._close_task)
        if cancelled:
            raise asyncio.CancelledError

    async def _close(self):
        if self._reaper is not None:
            self._reaper.cancel()
        async with self.state_lock:
            for session in tuple(self._sessions.values()):
                self._start_close(session, stop=True)
            for pool in tuple(self._pools.values()):
                for physical in tuple(pool.physicals):
                    for reservation in tuple(physical.reservations):
                        reservation.state = "RELEASED"
                        physical.reservations.discard(reservation)
                    self._maybe_close_physical(physical)
        tasks = tuple(self._tasks)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=max(0, self.shutdown_deadline - time.monotonic()))
            if pending:
                for pool in self._pools.values():
                    for physical in pool.physicals:
                        if physical.transport is not None:
                            physical.transport.abort()
                # Network owners remain registered beyond the service deadline.
                # Finite loopback closures settle here; pathological peers remain owned.
                await asyncio.wait(pending, timeout=0)
        await asyncio.sleep(0)

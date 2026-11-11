"""Configured AsyncSSH connections, shared flights, leases and bounded cleanup."""

import asyncio
from dataclasses import dataclass, field
import math
import time
from typing import Coroutine, Any
from types import MappingProxyType

import asyncssh

from .catalog import Catalog
from .errors import OperationError, StartupError
from .known_hosts import Endpoint, HostKeyStore, canonical_public_key
from .models import (Limits, OperationContext, ResolvedNode, InventoryCandidate,
                     InventoryGeneration, OperationBinding)
from .operations import _settle


def _check_deadline(deadline: float) -> None:
    """Check at action boundaries as well as asynchronous timeout points."""
    if time.monotonic() >= deadline:
        raise OperationError("OPERATION_TIMEOUT")


async def _joined(task: asyncio.Task) -> None:
    """Observe termination, including cancellation, without losing ownership."""
    await asyncio.gather(task, return_exceptions=True)


class _Observer(asyncssh.SSHClient):
    """Capture protocol events without trusting callback data before auth."""

    def __init__(self, expected: str | None, key: asyncssh.SSHKey | None = None) -> None:
        self._key = key
        self.expected = expected
        self.candidate: str | None = None
        self.connection: asyncssh.SSHClientConnection | None = None
        self.authenticated = False
        self.dead = False
        self.key_mismatch = False

    def connection_made(self, conn: asyncssh.SSHClientConnection) -> None:
        self.connection = conn

    def connection_lost(self, exc: Exception | None) -> None:
        self.dead = True

    def auth_completed(self) -> None:
        self.authenticated = True

    def public_key_auth_requested(self) -> list[asyncssh.SSHKey] | None:
        """Offer one frozen key through the public API with all agents disabled.

        AsyncSSH 2.24 normalizes agent_path=None to '' when client_keys is
        non-None. client_keys=None avoids that fallback; this callback supplies
        the already imported key without any file/certificate discovery.
        """
        key, self._key = self._key, None
        return [key] if key is not None else None

    def validate_host_public_key(self, host, addr, port, key) -> bool:
        try:
            candidate = canonical_public_key(key)
        except Exception:
            return False
        expected = self.expected or self.candidate
        if expected is not None and candidate != expected:
            self.key_mismatch = True
            self.dead = True
            return False
        self.candidate = candidate
        return True


@dataclass(eq=False, repr=False)
class _Handle:
    connection: asyncssh.SSHClientConnection
    observer: _Observer
    lease_count: int = 0
    pending_claims: int = 0
    idle_since: float | None = None
    retiring: bool = False
    close_task: asyncio.Task | None = None

    def usable(self) -> bool:
        return not (self.retiring or self.observer.dead or self.connection.is_closed())


@dataclass(eq=False, repr=False)
class _Flight:
    deadline: float
    task: asyncio.Task | None = None
    waiters: int = 0
    abandoned: bool = False
    observer: _Observer | None = None
    handle: _Handle | None = None


@dataclass(eq=False, repr=False)
class _Entry:
    node: ResolvedNode
    endpoint: Endpoint
    quota: asyncio.BoundedSemaphore
    key: asyncssh.SSHKey | None = None
    flight: _Flight | None = None
    handle: _Handle | None = None
    retiring: asyncio.Task | None = None
    revision: int = 0
    admissions: int = 0
    draining: bool = False
    handles: set[_Handle] = field(default_factory=set)


@dataclass(frozen=True, repr=False)
class PreparedInventory:
    nodes: tuple[tuple[ResolvedNode, Endpoint, Any], ...]


@dataclass(frozen=True, repr=False)
class PoolInstallPlan:
    entries: dict[str, _Entry]
    all_entries: dict[int, _Entry]
    quotas: dict[str, asyncio.BoundedSemaphore]
    revisions: Any
    next_revision: int


def _connection_identity(node: ResolvedNode) -> tuple:
    """Compare effective private values without producing/logging signatures."""
    return (node.host, node.port, node.username, node.password, node.private_key,
            node.private_key_bytes, node.passphrase, node.encoding)


def validate_scp_path(path: str) -> None:
    """Restrict quoted shell arguments to unambiguous path characters."""
    if (not path or path.startswith('-') or any(
            not (c.isalnum() or c in '/._-: ') for c in path)):
        raise OperationError("SCP_PATH_UNSUPPORTED")


class AsyncSSHSessionLease:
    """A generation-specific connection reference and two operation tokens."""

    def __init__(self, manager: "SessionManager", entry: _Entry, handle: _Handle) -> None:
        self._manager, self._entry, self._handle = manager, entry, handle
        self._released = False

    @property
    def node_name(self) -> str:
        return self._entry.node.name

    @property
    def connection(self) -> asyncssh.SSHClientConnection:
        return self._handle.connection

    async def open_exec(self, command: str):
        """Open one exec channel; uncertain ownership retires its generation."""
        try:
            process = await self._handle.connection.create_process(
                command, encoding=None, request_pty=False,
            )
            process.stdin.write_eof()
            return process
        except BaseException:
            _, cancelled = await _settle(asyncio.create_task(self.invalidate()))
            if cancelled:
                raise asyncio.CancelledError
            raise

    async def open_sftp(self):
        """Open metadata or SFTP data channel on this lease."""
        try:
            return await self.connection.start_sftp_client(sftp_version=3)
        except BaseException as error:
            if isinstance(error, asyncssh.ChannelOpenError) and self._handle.usable():
                raise OperationError("PROTOCOL_UNAVAILABLE") from None
            _, cancelled = await _settle(asyncio.create_task(self._retire_and_wait()))
            if cancelled:
                raise asyncio.CancelledError
            raise

    async def open_scp(self, direction: str, path: str):
        """Open native SCP without shell metacharacters in its quoted argument."""
        if direction not in {"f", "t"}:
            raise OperationError("SCP_PATH_UNSUPPORTED")
        validate_scp_path(path)
        async def open_process():
            return await self.connection.create_process(
                f'scp -{direction} "{path}"', encoding=None, request_pty=False,
            )
        opener = asyncio.create_task(open_process())
        try:
            return await asyncio.shield(opener)
        except BaseException as error:
            if isinstance(error, asyncssh.ChannelOpenError) and self._handle.usable():
                raise

            async def converge():
                deadline = time.monotonic() + 1
                if self._manager.shutdown_deadline is not None:
                    deadline = min(deadline, self._manager.shutdown_deadline)
                # Remove this generation before joining a possibly late opener.
                async with self._manager._lock:
                    closing = self._manager._retire(
                        self._entry, self._handle, block=False, abort=True,
                    )
                if not opener.done():
                    opener.cancel()
                await asyncio.gather(opener, return_exceptions=True)
                if not opener.cancelled() and opener.exception() is None:
                    process = opener.result()
                    try:
                        process.close()
                        async with asyncio.timeout_at(deadline):
                            await process.wait_closed()
                    except Exception:
                        pass
                if closing is not None:
                    await _joined(closing)
            _, cancelled = await _settle(asyncio.create_task(converge()))
            if cancelled:
                raise asyncio.CancelledError
            raise

    async def _retire_and_wait(self) -> None:
        """Retire exactly this lease generation and observe its close task."""
        async def retire():
            async with self._manager._lock:
                closing = self._manager._retire(
                    self._entry, self._handle, block=False, abort=True,
                )
            if closing is not None:
                await _joined(closing)
        _, cancelled = await _settle(asyncio.create_task(retire()))
        if cancelled:
            raise asyncio.CancelledError

    async def invalidate(self) -> None:
        async with self._manager._lock:
            self._manager._retire(self._entry, self._handle, block=False, abort=True)

    async def aclose(self) -> None:
        """Release once, even when cleanup is called after forced shutdown."""
        _, cancelled = await _settle(asyncio.create_task(self._manager._release(self)))
        if cancelled:
            raise asyncio.CancelledError


class SessionManager:
    """Own all SSH generations, operation quotas and asynchronous finalizers."""

    def __init__(self, catalog: Catalog, store: HostKeyStore, limits: Limits) -> None:
        self._catalog, self._store, self._limits = catalog, store, limits
        self._lock = asyncio.Lock()
        self._global = asyncio.BoundedSemaphore(limits.max_concurrent_operations)
        self._entries: dict[str, _Entry] = {}
        self._all_entries: dict[int, _Entry] = {}
        self._quotas: dict[str, asyncio.BoundedSemaphore] = {}
        self._next_revision = 1
        self._bindings: dict[OperationBinding, tuple[_Entry | None, str | None]] = {}
        self._handles: set[_Handle] = set()
        self._leases: set[AsyncSSHSessionLease] = set()
        self._tasks: set[asyncio.Task] = set()
        self._acquirers: set[asyncio.Task] = set()
        self._reaper: asyncio.Task | None = None
        self._close_task: asyncio.Task | None = None
        self._stopping = False
        self._closing = False
        self._started = False
        self.shutdown_deadline: float | None = None

    def _track(self, coroutine: Coroutine[Any, Any, Any]) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        def done(completed: asyncio.Task) -> None:
            self._tasks.discard(completed)
            if not completed.cancelled():
                completed.exception()
        task.add_done_callback(done)
        return task

    async def prepare_inventory(self, candidate: InventoryCandidate) -> PreparedInventory:
        """Perform finite endpoint/key work off-loop, retaining thread ownership."""
        def prepare() -> PreparedInventory:
            nodes = []
            for node in candidate.nodes:
                try:
                    endpoint = Endpoint.from_node(node)
                except Exception:
                    raise StartupError("CREDENTIALS_INVALID") from None
                try:
                    key = (asyncssh.import_private_key(node.private_key_bytes, node.passphrase)
                           if node.private_key_bytes is not None else None)
                except Exception:
                    raise StartupError("KEY_LOAD_FAILED") from None
                nodes.append((node, endpoint, key))
            return PreparedInventory(tuple(nodes))
        result, cancelled = await _settle(asyncio.create_task(asyncio.to_thread(prepare)))
        if cancelled:
            raise asyncio.CancelledError
        return result

    def plan_inventory(self, prepared: PreparedInventory) -> PoolInstallPlan:
        """Allocate a complete install plan under _lock, without visible mutation."""
        entries, all_entries, quotas = {}, dict(self._all_entries), dict(self._quotas)
        next_revision = self._next_revision
        for node, endpoint, key in prepared.nodes:
            entry = self._entries.get(node.name)
            if entry is None or _connection_identity(entry.node) != _connection_identity(node):
                quota = quotas.get(node.name)
                if quota is None:
                    quota = quotas[node.name] = asyncio.BoundedSemaphore(
                        self._limits.max_operations_per_node)
                entry = _Entry(node, endpoint, quota, key, revision=next_revision)
                next_revision += 1
                all_entries[entry.revision] = entry
            entries[node.name] = entry
        return PoolInstallPlan(entries, all_entries, quotas, MappingProxyType(
            {name: entry.revision for name, entry in entries.items()}), next_revision)

    def install_inventory(self, plan: PoolInstallPlan) -> None:
        """Install preallocated state synchronously at the publication boundary."""
        for name, entry in self._entries.items():
            if plan.entries.get(name) is not entry:
                entry.draining = True
        self._entries, self._all_entries = plan.entries, plan.all_entries
        self._quotas, self._next_revision = plan.quotas, plan.next_revision

    @property
    def revisions(self):
        return MappingProxyType({name: entry.revision for name, entry in self._entries.items()})

    def hold_binding(self, generation: InventoryGeneration, name: str | None) -> OperationBinding:
        """Reserve a revision before any audit/business await; caller holds _lock."""
        revision = generation.revisions.get(name)
        entry = self._all_entries.get(revision)
        node = generation.catalog.require_node(name) if revision is not None else None
        binding = OperationBinding(generation, node, revision)
        self._bindings[binding] = (entry, name)
        if entry is not None:
            entry.admissions += 1
        return binding

    async def release_binding(self, binding: OperationBinding) -> None:
        """Idempotently release admission after all business/audit finalizers."""
        async with self._lock:
            owned = self._bindings.pop(binding, None)
            if owned is not None and owned[0] is not None:
                owned[0].admissions -= 1
                self._drain_entry(owned[0])

    def _drain_entry(self, entry: _Entry) -> None:
        """Called only under _lock; never interrupt a reserved old operation."""
        if not entry.draining or entry.admissions or entry.flight is not None:
            return
        for handle in tuple(entry.handles):
            if handle.lease_count or handle.pending_claims:
                return
        if entry.handle is not None:
            self._retire(entry, entry.handle, block=True)
        if not entry.handles and entry.retiring is None:
            self._all_entries.pop(entry.revision, None)
            if not any(e.node.name == entry.node.name for e in self._all_entries.values()):
                self._quotas.pop(entry.node.name, None)

    def drain_inventory(self) -> None:
        """Schedule owned idle retirement after a complete synchronous commit."""
        for entry in tuple(self._all_entries.values()):
            self._drain_entry(entry)

    async def start(self) -> None:
        """Normalize endpoints and import only the frozen configuration bytes."""
        if self._started:
            return
        prepared = await self.prepare_inventory(InventoryCandidate(self._catalog._nodes, (), ()))
        async with self._lock:
            self.install_inventory(self.plan_inventory(prepared))
            self._started = True
        self._reaper = self._track(self._reap())

    def begin_stopping(self, deadline: float | None = None) -> None:
        """Drain existing admissions under the first shared shutdown budget."""
        self._stopping = True
        if self.shutdown_deadline is None and deadline is not None:
            self.shutdown_deadline = deadline

    async def acquire(self, binding: OperationBinding, context: OperationContext) -> AsyncSSHSessionLease:
        """Redeem the original reservation; never resolve a mutable current name."""
        if self._stopping:
            raise OperationError("SERVICE_STOPPING")
        owned = self._bindings.get(binding)
        deadline = context.deadline_monotonic
        if (not self._started or context.terminal or owned is None
                or context.binding is not binding or owned[1] != context.node_name
                or deadline is None or not math.isfinite(deadline)):
            raise OperationError("INTERNAL_ERROR")
        if owned[0] is None:
            raise OperationError("NODE_NOT_FOUND")
        _check_deadline(deadline)
        entry = owned[0]
        node_token = global_token = False
        flight: _Flight | None = None
        lease: AsyncSSHSessionLease | None = None
        current = asyncio.current_task()
        self._acquirers.add(current)
        try:
            async with asyncio.timeout_at(deadline):
                await entry.quota.acquire()
                node_token = True
                _check_deadline(deadline)
                await self._global.acquire()
                global_token = True
                while True:
                    _check_deadline(deadline)
                    async with self._lock:
                        if self._closing:
                            raise OperationError("SERVICE_STOPPING")
                        handle = entry.handle
                        if handle is not None and handle.usable():
                            lease = self._claim(entry, handle, context)
                            return lease
                        if handle is not None:
                            entry.handle = None
                            self._retire(entry, handle, block=False, abort=True)
                        retiring = entry.retiring
                        old = entry.flight
                        if old is not None and old.abandoned:
                            if old.task.done():
                                entry.flight = old = None
                            else:
                                retiring = old.task
                        elif (old is not None and old.task.done()
                              and old.handle is not None
                              and (old.handle is not entry.handle or not old.handle.usable())):
                            # Existing waiters retain their own generation reference.
                            entry.flight = old = None
                        if retiring is None:
                            flight = old
                            if flight is None:
                                flight = _Flight(min(
                                    deadline, time.monotonic() + self._limits.connect_timeout_s,
                                ))
                                entry.flight = flight
                                flight.task = self._track(self._build(entry, flight))
                            flight.waiters += 1
                            if flight.handle is not None:
                                flight.handle.pending_claims += 1
                    if retiring is not None:
                        try:
                            await asyncio.shield(retiring)
                        except asyncio.CancelledError:
                            if asyncio.current_task().cancelling():
                                raise
                        except Exception:
                            pass
                        continue
                    handle = await asyncio.shield(flight.task)
                    async with self._lock:
                        _check_deadline(deadline)
                        if self._closing:
                            raise OperationError("SERVICE_STOPPING")
                        if not handle.usable() or entry.handle is not handle:
                            raise OperationError("SSH_CONNECT_FAILED")
                        lease = self._claim(entry, handle, context)
                        return lease
        except TimeoutError:
            raise OperationError("OPERATION_TIMEOUT") from None
        finally:
            cancelled = False
            if flight is not None:
                _, cancelled = await _settle(asyncio.create_task(self._leave_flight(entry, flight)))
                if cancelled and lease is not None:
                    await _settle(asyncio.create_task(self._release(lease, abandon=True)))
            if lease is None:
                if global_token:
                    self._global.release()
                if node_token:
                    entry.quota.release()
            self._acquirers.discard(current)
            if cancelled:
                raise asyncio.CancelledError

    def _claim(self, entry: _Entry, handle: _Handle, context: OperationContext) -> AsyncSSHSessionLease:
        """Called under the state lock; registration has no cancellation gap."""
        _check_deadline(context.deadline_monotonic)
        handle.lease_count += 1
        handle.idle_since = None
        lease = AsyncSSHSessionLease(self, entry, handle)
        self._leases.add(lease)
        context.cleanup.push_async_callback(lease.aclose)
        return lease

    async def _leave_flight(self, entry: _Entry, flight: _Flight) -> None:
        cleanup = None
        async with self._lock:
            flight.waiters -= 1
            if flight.handle is not None:
                flight.handle.pending_claims -= 1
            if flight.waiters == 0:
                if not flight.task.done():
                    if not flight.abandoned:
                        flight.abandoned = True
                        flight.task.cancel()
                    cleanup = flight.task
                else:
                    if entry.flight is flight:
                        entry.flight = None
                    handle = flight.handle
                    if handle is not None and handle.lease_count == 0:
                        cleanup = self._retire(entry, handle, block=True, abort=True)
            self._drain_entry(entry)
        if cleanup is not None:
            await _joined(cleanup)
            async with self._lock:
                if entry.flight is flight:
                    entry.flight = None
                self._drain_entry(entry)

    async def _build(self, entry: _Entry, flight: _Flight) -> _Handle:
        observer = None
        connection = None
        published = False
        try:
            async with asyncio.timeout_at(flight.deadline):
                async with self._store.endpoint_lock(entry.endpoint):
                    _check_deadline(flight.deadline)
                    pin = self._store.pin_for(entry.endpoint)
                    observer = flight.observer = _Observer(pin.public_key if pin else None, entry.key)
                    remaining = flight.deadline - time.monotonic()
                    _check_deadline(flight.deadline)
                    connection = await asyncssh.connect(
                        entry.endpoint.host, entry.endpoint.port,
                        username=entry.node.username,
                        config=None, client_factory=lambda: observer,
                        known_hosts=((), (), ()),
                        client_keys=None,
                        client_certs=[], password=entry.node.password,
                        public_key_auth=entry.key is not None,
                        password_auth=entry.node.password is not None,
                        preferred_auth=(["publickey"] if entry.key is not None else [])
                        + (["password"] if entry.node.password is not None else []),
                        kbdint_auth=False, host_based_auth=False,
                        gss_auth=False, gss_kex=False, agent_path=None,
                        pkcs11_provider=None, agent_forwarding=False,
                        client_host_keysign=False, client_host_keys=None,
                        x509_trusted_certs=None, x509_trusted_cert_paths=[],
                        server_host_key_algs="-*-cert-v01@openssh.com",
                        server_host_keys_handler=None, disable_trivial_auth=True,
                        connect_timeout=remaining, login_timeout=remaining,
                        canonicalize_hostname=False, tunnel=None, proxy_command=None,
                    )
                    if (not observer.authenticated or observer.dead or connection.is_closed()
                            or not observer.candidate or connection.get_server_host_key() is None
                            or canonical_public_key(connection.get_server_host_key()) != observer.candidate):
                        raise OperationError("SSH_CONNECT_FAILED")
                    _check_deadline(flight.deadline)
                    await self._store.commit(
                        entry.endpoint, observer.candidate, deadline=flight.deadline,
                    )
                    observer.expected = observer.candidate
                    async with self._lock:
                        _check_deadline(flight.deadline)
                        if self._closing or flight.abandoned:
                            raise asyncio.CancelledError
                        if observer.dead or connection.is_closed():
                            raise OperationError("SSH_CONNECT_FAILED")
                        handle = _Handle(connection, observer, pending_claims=flight.waiters)
                        self._handles.add(handle)
                        entry.handles.add(handle)
                        flight.handle = entry.handle = handle
                        published = True
                        return handle
        except OperationError:
            raise
        except TimeoutError:
            raise OperationError("OPERATION_TIMEOUT") from None
        except asyncio.CancelledError:
            raise
        except Exception as error:
            code = ("HOST_KEY_CHANGED" if observer and observer.key_mismatch else
                    "SSH_AUTH_FAILED" if isinstance(error, asyncssh.PermissionDenied) else
                    "SSH_CONNECT_FAILED")
            raise OperationError(code) from None
        finally:
            if not published:
                partial = connection or (observer.connection if observer else None)
                if partial is not None:
                    await _settle(self._track(self._close_connection(partial, abort=True)))
                async with self._lock:
                    if entry.flight is flight and not flight.abandoned:
                        entry.flight = None
                    self._drain_entry(entry)

    async def _release(self, lease: AsyncSSHSessionLease, *, abandon: bool = False) -> None:
        closing = None
        async with self._lock:
            if lease._released:
                return
            lease._released = True
            self._leases.discard(lease)
            handle = lease._handle
            handle.lease_count -= 1
            if handle.lease_count == 0 and handle.pending_claims == 0:
                handle.idle_since = time.monotonic()
                if abandon:
                    closing = self._retire(lease._entry, handle, block=True, abort=True)
            self._global.release()
            lease._entry.quota.release()
            self._drain_entry(lease._entry)
        if closing is not None:
            await _joined(closing)

    def _retire(self, entry: _Entry, handle: _Handle, *, block: bool, abort: bool = False) -> asyncio.Task:
        """Remove only this generation and retain its closing task ownership."""
        if entry.handle is handle:
            entry.handle = None
        if handle.close_task is not None:
            return handle.close_task
        handle.retiring = True
        async def close() -> None:
            try:
                await self._close_connection(handle.connection, abort=abort)
            finally:
                async with self._lock:
                    self._handles.discard(handle)
                    if entry.retiring is asyncio.current_task():
                        entry.retiring = None
                    entry.handles.discard(handle)
                    self._drain_entry(entry)
        handle.close_task = self._track(close())
        if block:
            entry.retiring = handle.close_task
        return handle.close_task

    async def _close_connection(self, connection, *, abort: bool) -> None:
        """Close within the cleanup budget, then force and observe termination."""
        deadline = time.monotonic() + self._limits.shutdown_grace_s
        if self.shutdown_deadline is not None:
            deadline = min(deadline, self.shutdown_deadline)
        try:
            if abort:
                connection.abort()
            else:
                connection.close()
        except Exception:
            connection.abort()
        waiter = asyncio.create_task(connection.wait_closed())
        try:
            done, _ = await asyncio.wait((waiter,), timeout=max(0.0, deadline - time.monotonic()))
            if not done:
                connection.abort()
            await _settle(waiter)
        except Exception:
            # Closure diagnostics never carry a third-party payload outside here.
            connection.abort()
        finally:
            if not waiter.done():
                connection.abort()
                await _settle(asyncio.create_task(_joined(waiter)))

    async def _reap_once(self, now: float) -> None:
        """Choose idle generations atomically with lease acquisition."""
        async with self._lock:
            if self._closing:
                return
            for entry in tuple(self._all_entries.values()):
                handle = entry.handle
                if (handle is not None and entry.flight is None
                        and not (entry.draining and entry.admissions)
                        and handle.lease_count == 0 and handle.pending_claims == 0
                        and handle.idle_since is not None
                        and now - handle.idle_since >= self._limits.idle_connection_s):
                    self._retire(entry, handle, block=True)

    async def _reap(self) -> None:
        while True:
            await asyncio.sleep(min(1.0, self._limits.idle_connection_s))
            await self._reap_once(time.monotonic())

    async def aclose(self, deadline: float) -> None:
        """Cancel flights and close all generations before releasing quotas."""
        self.begin_stopping(deadline)
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        _, cancelled = await _settle(self._close_task)
        if cancelled:
            raise asyncio.CancelledError

    async def _close(self) -> None:
        self._closing = True
        for task in tuple(self._acquirers):
            task.cancel()
        if self._reaper is not None:
            self._reaper.cancel()
        async with self._lock:
            for entry in tuple(self._all_entries.values()):
                if (entry.flight is not None and not entry.flight.task.done()
                        and not entry.flight.abandoned):
                    entry.flight.abandoned = True
                    entry.flight.task.cancel()
                if entry.handle is not None:
                    self._retire(entry, entry.handle, block=False)
        # Include handles already removed by the reaper and half connections.
        while self._tasks or self._acquirers:
            tasks = tuple(self._tasks | self._acquirers)
            _, pending = await asyncio.wait(
                tasks, timeout=max(0.0, self.shutdown_deadline - time.monotonic()),
            )
            if pending:
                for handle in tuple(self._handles):
                    handle.connection.abort()
                for entry in tuple(self._all_entries.values()):
                    flight = entry.flight
                    if flight and flight.observer and flight.observer.connection:
                        flight.observer.connection.abort()
                await asyncio.gather(*pending, return_exceptions=True)
            self._tasks.difference_update(task for task in tasks if task.done())
        for lease in tuple(self._leases):
            await self._release(lease)
        self._handles.clear()
        for entry in self._all_entries.values():
            entry.flight = entry.handle = entry.retiring = None
            entry.handles.clear()
            entry.admissions = 0
        self._bindings.clear()
        self._all_entries.clear()
        self._quotas.clear()

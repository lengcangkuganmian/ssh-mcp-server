"""Private endpoint pins, exclusive state ownership and atomic local storage."""

import asyncio
from dataclasses import dataclass
import errno
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import BinaryIO

import anyio
import asyncssh

from ssh_mcp_server.errors import OperationError, StartupError
from ssh_mcp_server.models import ResolvedNode

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_LOG = logging.getLogger(__name__)


def _normalize_host(host: str) -> str:
    """Normalize a configured literal or DNS name without resolving it."""
    if type(host) is not str or not host or any(c.isspace() for c in host):
        raise ValueError("invalid endpoint")
    bracketed = host.startswith("[") or host.endswith("]")
    literal = host
    if bracketed:
        if not (host.startswith("[") and host.endswith("]")):
            raise ValueError("invalid endpoint")
        literal = host[1:-1]
    try:
        address = ipaddress.ip_address(literal)
    except ValueError:
        if bracketed or ":" in host or "%" in host:
            raise ValueError("invalid endpoint") from None
    else:
        if bracketed and address.version != 6:
            raise ValueError("invalid endpoint")
        return address.compressed
    ascii_host = host.encode("idna").decode("ascii").lower()
    labels = ascii_host.removesuffix(".").split(".")
    if len(ascii_host.removesuffix(".")) > 253 or any(
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in labels
    ):
        raise ValueError("invalid endpoint")
    return ascii_host


@dataclass(frozen=True, slots=True, repr=False)
class Endpoint:
    """Configured host/port identity; aliases share trust without DNS lookup."""

    host: str
    port: int

    @classmethod
    def from_node(cls, node: ResolvedNode) -> "Endpoint":
        """Use only the frozen node's host and strict integer port."""
        if type(node.port) is not int or not 1 <= node.port <= 65535:
            raise ValueError("invalid endpoint")
        return cls(_normalize_host(node.host), node.port)


@dataclass(frozen=True, slots=True, repr=False)
class HostKeyPin:
    """One committed native public key for one configured endpoint."""

    endpoint: Endpoint
    public_key: str


def canonical_public_key(key: asyncssh.SSHKey) -> str:
    """Export the native OpenSSH algorithm/base64 pair without comments."""
    fields = key.export_public_key("openssh").decode("ascii").split()
    if len(fields) < 2 or "-cert-" in fields[0]:
        raise ValueError("invalid public key")
    return " ".join(fields[:2])


def _validate_public_key(value: str) -> None:
    """Reject anything except an exactly canonical single native key."""
    if type(value) is not str or not re.fullmatch(
        r"[!-~]+ [A-Za-z0-9+/]+={0,2}", value,
    ):
        raise ValueError("invalid public key")
    key = asyncssh.import_public_key(value.encode("ascii"))
    if not isinstance(key, asyncssh.SSHKey) or canonical_public_key(key) != value:
        raise ValueError("invalid public key")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate keys at every JSON object level."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _load_pins(data: bytes) -> dict[Endpoint, HostKeyPin]:
    """Parse the whole version-one snapshot, rejecting any damaged record."""
    if not data:
        return {}
    document = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    if (
        type(document) is not dict or set(document) != {"version", "pins"}
        or type(document["version"]) is not int or document["version"] != 1
        or type(document["pins"]) is not list
    ):
        raise ValueError("invalid state")
    pins = {}
    for record in document["pins"]:
        if type(record) is not dict or set(record) != {"host", "port", "public_key"}:
            raise ValueError("invalid state")
        host, port = record["host"], record["port"]
        if (
            type(port) is not int or not 1 <= port <= 65535
            or _normalize_host(host) != host
        ):
            raise ValueError("invalid endpoint")
        endpoint = Endpoint(host, port)
        if endpoint in pins:
            raise ValueError("duplicate endpoint")
        _validate_public_key(record["public_key"])
        pins[endpoint] = HostKeyPin(endpoint, record["public_key"])
    return pins


async def _settle(task: asyncio.Task) -> bool:
    """Join owned work through raw and AnyIO cancellation; observe it separately."""
    cancelled = False
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                # The owner retrieves the exception and maps it after settling.
                break
    return cancelled or anyio.current_effective_deadline() == -math.inf


async def _propagate_cancellation() -> None:
    """Let AnyIO deliver its own scoped exception after resources are safe."""
    await anyio.lowlevel.checkpoint_if_cancelled()
    raise asyncio.CancelledError from None


class HostKeyStore:
    """Own the OS writer lock, committed snapshot and serialized file workers."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock_path: Path | None = None
        self._handle: BinaryIO | None = None
        self._pins: dict[Endpoint, HostKeyPin] = {}
        self._endpoint_locks: dict[Endpoint, asyncio.Lock] = {}
        self._write_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._started = False
        self._closing = False
        self._closed = False
        self._close_task: asyncio.Task | None = None

    async def start(self) -> None:
        """Acquire exclusive ownership and load before the service listens."""
        async with self._lifecycle_lock:
            if self._closing or self._closed:
                raise StartupError(
                    "HOST_KEY_STATE_STARTUP_FAILED", ("state", "known_hosts"),
                )
            if self._started:
                return
            await anyio.lowlevel.checkpoint()
            worker = asyncio.create_task(asyncio.to_thread(self._start_sync))
            cancelled = await _settle(worker)
            try:
                path, lock_path, handle, pins = worker.result()
            except Exception as error:
                if cancelled:
                    await _propagate_cancellation()
                code = (
                    error.code if isinstance(error, StartupError)
                    else "HOST_KEY_STATE_STARTUP_FAILED"
                )
                raise StartupError(code, ("state", "known_hosts")) from None
            # Adoption is synchronous even when the waiter was cancelled.
            self.path, self._lock_path = path, lock_path
            self._handle, self._pins = handle, pins
            self._started = True
        if cancelled:
            try:
                await self.aclose()
            finally:
                await _propagate_cancellation()

    def endpoint_lock(self, endpoint: Endpoint) -> asyncio.Lock:
        """Return a stable lock shared by all aliases of an endpoint."""
        return self._endpoint_locks.setdefault(endpoint, asyncio.Lock())

    def pin_for(self, endpoint: Endpoint) -> HostKeyPin | None:
        """Read only the latest successfully committed in-memory snapshot."""
        return self._pins.get(endpoint)

    async def commit(
        self, endpoint: Endpoint, canonical_key: str, *, deadline: float,
    ) -> None:
        """Merge and persist while the caller holds the endpoint lock."""
        if not math.isfinite(deadline):
            raise OperationError("INTERNAL_ERROR")
        if time.monotonic() >= deadline:
            raise OperationError("OPERATION_TIMEOUT")
        if not self.endpoint_lock(endpoint).locked():
            raise OperationError("INTERNAL_ERROR")
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                await self._write_lock.acquire()
        except TimeoutError:
            raise OperationError("OPERATION_TIMEOUT") from None
        try:
            if not self._started or self._closing or self._closed:
                raise OperationError("HOST_KEY_STORE_FAILED")
            if time.monotonic() >= deadline:
                raise OperationError("OPERATION_TIMEOUT")
            try:
                if (
                    type(endpoint.port) is not int or not 1 <= endpoint.port <= 65535
                    or _normalize_host(endpoint.host) != endpoint.host
                ):
                    raise ValueError("invalid endpoint")
                _validate_public_key(canonical_key)
            except Exception:
                raise OperationError("HOST_KEY_STORE_FAILED") from None
            existing = self._pins.get(endpoint)
            if existing is not None:
                if existing.public_key != canonical_key:
                    raise OperationError("HOST_KEY_CHANGED")
                return
            candidate = dict(self._pins)
            candidate[endpoint] = HostKeyPin(endpoint, canonical_key)
            await anyio.lowlevel.checkpoint()
            if time.monotonic() >= deadline:
                raise OperationError("OPERATION_TIMEOUT")
            worker = asyncio.create_task(asyncio.to_thread(
                self._commit_sync, candidate,
            ))
            cancelled = await _settle(worker)
            try:
                worker.result()
            except Exception:
                if cancelled:
                    await _propagate_cancellation()
                raise OperationError("HOST_KEY_STORE_FAILED") from None
            # No await between the successful replace result and publication.
            self._pins = candidate
            if cancelled:
                await _propagate_cancellation()
            if time.monotonic() >= deadline:
                raise OperationError("OPERATION_TIMEOUT")
        finally:
            self._write_lock.release()

    async def aclose(self) -> None:
        """Settle all owned IO before releasing the process lock; idempotent."""
        self._closing = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        cancelled = await _settle(self._close_task)
        try:
            self._close_task.result()
        except Exception:
            if cancelled:
                await _propagate_cancellation()
            raise OperationError("HOST_KEY_STORE_FAILED") from None
        if cancelled:
            await _propagate_cancellation()

    async def _close(self) -> None:
        """Serialize with startup and commits, releasing OS ownership last."""
        async with self._lifecycle_lock:
            async with self._write_lock:
                try:
                    if self._handle is not None:
                        worker = asyncio.create_task(asyncio.to_thread(
                            self._unlock_close_sync, self._handle,
                        ))
                        await _settle(worker)
                        worker.result()
                finally:
                    self._handle = None
                    self._closed = True

    def _start_sync(self) -> tuple[Path, Path, BinaryIO, dict[Endpoint, HostKeyPin]]:
        """Open and lock the permanent sibling lock file, then load the state."""
        handle = None
        acquired = False
        try:
            path = self.path.resolve()
            path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = path.with_name(path.name + ".lock")
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                handle = os.fdopen(fd, "r+b")
            except BaseException:
                os.close(fd)
                raise
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            try:
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise StartupError(
                        "HOST_KEY_STATE_LOCKED", ("state", "known_hosts"),
                    ) from None
                raise
            acquired = True
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                data = b""
            return path, lock_path, handle, _load_pins(data)
        except BaseException:
            if handle is not None:
                if acquired:
                    self._unlock_close_sync(handle)
                else:
                    handle.close()
            raise

    @staticmethod
    def _unlock_close_sync(handle: BinaryIO) -> None:
        """Release exactly this owned handle; never remove the lock inode."""
        try:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def _commit_sync(self, candidate: dict[Endpoint, HostKeyPin]) -> None:
        """Write, sync and close a unique sibling before atomic replacement."""
        payload = (json.dumps({
            "version": 1,
            "pins": [
                {
                    "host": endpoint.host, "port": endpoint.port,
                    "public_key": pin.public_key,
                }
                for endpoint, pin in sorted(
                    candidate.items(), key=lambda item: (item[0].host, item[0].port),
                )
            ],
        }, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
        temp_path = None
        fd = None
        stream = None
        try:
            fd, name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp",
                dir=self.path.parent,
            )
            temp_path = Path(name)
            stream = os.fdopen(fd, "wb")
            fd = None
            if stream.write(payload) != len(payload):
                raise OSError("short state write")
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            stream = None
            os.replace(temp_path, self.path)
            temp_path = None
        finally:
            try:
                if stream is not None:
                    stream.close()
            finally:
                try:
                    if fd is not None:
                        os.close(fd)
                finally:
                    if temp_path is not None:
                        try:
                            temp_path.unlink(missing_ok=True)
                        except OSError:
                            _LOG.warning("Host key state temporary cleanup failed.")

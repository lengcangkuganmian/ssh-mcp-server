"""Explicit AsyncSSH authentication, TOFU and operation-owned exec channels."""

import asyncio
from dataclasses import dataclass
import time
from typing import Any, Callable

import asyncssh

from .errors import OperationError, StartupError
from .known_hosts import Endpoint, HostKeyStore, canonical_public_key
from .models import Limits, ResolvedNode
from .operations import _settle
from .switch_cli import SwitchCLI, require_supported


def _check_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise OperationError("OPERATION_TIMEOUT")


def _connection_identity(node: ResolvedNode) -> tuple:
    """Compare effective connection values without rendering credentials."""
    return (node.host, node.port, node.username, node.password, node.private_key,
            node.private_key_bytes, node.passphrase, node.encoding)


class _Observer(asyncssh.SSHClient):
    """Mark this transport dead synchronously, then notify its exact owner."""

    def __init__(self, expected: str | None, key=None, on_lost=lambda: None,
                 host_key_sha256: str | None = None):
        self._key, self.expected, self.on_lost = key, expected, on_lost
        self.host_key_sha256 = host_key_sha256
        self.candidate = None
        self.connection = None
        self.authenticated = self.dead = self.key_mismatch = False

    def connection_made(self, conn):
        self.connection = conn

    def connection_lost(self, exc):
        self.dead = True
        self.on_lost()

    def auth_completed(self):
        self.authenticated = True

    def public_key_auth_requested(self):
        # client_keys=None prevents agent/default key discovery in AsyncSSH.
        key, self._key = self._key, None
        return [key] if key is not None else None

    def validate_host_public_key(self, host, addr, port, key):
        try:
            candidate = canonical_public_key(key)
        except Exception:
            return False
        if (self.host_key_sha256 is not None
                and key.get_fingerprint('sha256') != self.host_key_sha256):
            self.key_mismatch = self.dead = True
            return False
        expected = self.expected or self.candidate
        if expected is not None and candidate != expected:
            self.key_mismatch = self.dead = True
            return False
        self.candidate = candidate
        return True


@dataclass(frozen=True, repr=False)
class PreparedNode:
    node: ResolvedNode
    endpoint: Endpoint
    key: Any


class AsyncSSHConnectionFactory:
    """Own partial connections until authenticated TOFU publication or closure."""

    def __init__(self, store: HostKeyStore, limits: Limits):
        self.store, self.limits = store, limits

    def prepare(self, node: ResolvedNode) -> PreparedNode:
        try:
            endpoint = Endpoint.from_node(node)
        except Exception:
            raise StartupError("CREDENTIALS_INVALID") from None
        try:
            key = (asyncssh.import_private_key(node.private_key_bytes, node.passphrase)
                   if node.private_key_bytes is not None else None)
        except Exception:
            raise StartupError("KEY_LOAD_FAILED") from None
        return PreparedNode(node, endpoint, key)

    async def connect(self, prepared: PreparedNode, deadline: float,
                      on_lost: Callable[[], None]):
        node, endpoint, key = prepared.node, prepared.endpoint, prepared.key
        require_supported(node)
        observer = connection = None
        # Apply only this switch's explicit profile; all other defaults stay intact.
        profile_options = {}
        if node.os_type in {"ios", "vrp"}:
            if node.ssh_profile == "legacy-ctr":
                profile_options["encryption_algs"] = ("aes256-ctr", "aes192-ctr", "aes128-ctr")
            elif node.ssh_profile == "legacy-cbc":
                profile_options["encryption_algs"] = ("aes256-cbc", "aes128-cbc")
            elif node.ssh_profile == "legacy-kex":
                profile_options.update(
                    kex_algs=("diffie-hellman-group1-sha1",),
                    encryption_algs=("aes256-cbc",), mac_algs=("hmac-sha1",))
        published = False
        try:
            async with asyncio.timeout_at(deadline):
                async with self.store.endpoint_lock(endpoint):
                    _check_deadline(deadline)
                    pin = self.store.pin_for(endpoint)
                    observer = _Observer(pin.public_key if pin else None, key, on_lost,
                                         node.host_key_sha256)
                    remaining = deadline - time.monotonic()
                    _check_deadline(deadline)
                    connection = await asyncssh.connect(
                        endpoint.host, endpoint.port, username=node.username,
                        config=None, client_factory=lambda: observer,
                        known_hosts=((), (), ()), client_keys=None, client_certs=[],
                        password=node.password, public_key_auth=key is not None,
                        password_auth=node.password is not None,
                        preferred_auth=(["publickey"] if key is not None else [])
                        + (["password"] if node.password is not None else []),
                        kbdint_auth=False, host_based_auth=False, gss_auth=False,
                        gss_kex=False, agent_path=None, pkcs11_provider=None,
                        agent_forwarding=False, client_host_keysign=False,
                        client_host_keys=None, x509_trusted_certs=None,
                        x509_trusted_cert_paths=[],
                        server_host_key_algs="-*-cert-v01@openssh.com",
                        server_host_keys_handler=None, disable_trivial_auth=True,
                        connect_timeout=remaining, login_timeout=remaining,
                        canonicalize_hostname=False, tunnel=None, proxy_command=None,
                        keepalive_interval=self.limits.ssh_keepalive_interval_s,
                        keepalive_count_max=3,
                        **profile_options,
                    )
                    if (not observer.authenticated or observer.dead or connection.is_closed()
                            or not observer.candidate or connection.get_server_host_key() is None
                            or canonical_public_key(connection.get_server_host_key()) != observer.candidate):
                        raise OperationError("SSH_CONNECT_FAILED")
                    _check_deadline(deadline)
                    await self.store.commit(endpoint, observer.candidate, deadline=deadline)
                    observer.expected = observer.candidate
                    _check_deadline(deadline)
                    if observer.dead or connection.is_closed():
                        raise OperationError("SSH_CONNECT_FAILED")
                    transport = AsyncSSHPhysicalTransport(connection, observer)
                    if node.os_type in {"ios", "vrp"}:
                        terminal = await connection.create_process(
                            encoding=None, request_pty=True, term_type="vt100",
                            term_size=(120, 40), env={}, send_env=[],
                            stderr=asyncssh.STDOUT,
                        )
                        transport.switch_cli = SwitchCLI(
                            AsyncSSHTerminal(terminal), node.os_type, node.encoding,
                            self.limits.max_output_bytes, connection.abort,
                            cli_profile=node.template.cli_profile,
                        )
                        await transport.switch_cli.initialize(deadline)
                    _check_deadline(deadline)
                    published = True
                    return transport
        except OperationError:
            raise
        except TimeoutError:
            raise OperationError("OPERATION_TIMEOUT") from None
        except asyncio.CancelledError:
            raise
        except Exception as error:
            code = ("HOST_KEY_CHANGED" if observer and observer.key_mismatch else
                    "SSH_PROFILE_INCOMPATIBLE" if node.os_type in {"ios", "vrp"}
                    and isinstance(error, asyncssh.KeyExchangeFailed) else
                    "SSH_AUTH_FAILED" if isinstance(error, asyncssh.PermissionDenied) else
                    "SSH_CONNECT_FAILED")
            raise OperationError(code) from None
        finally:
            if not published:
                partial = connection or (observer.connection if observer else None)
                if partial is not None:
                    partial.abort()
                    await _settle(asyncio.create_task(partial.wait_closed()))


class AsyncSSHTerminal:
    """Adapt a client process to the deliberately small terminal port."""

    def __init__(self, process):
        self.process = process
        self.stdin, self.stdout = process.stdin, process.stdout

    def abort(self):
        self.process.channel.abort()

    async def wait_closed(self):
        await self.process.wait_closed()


class OwnedClientProcess(asyncssh.SSHClientProcess[bytes]):
    """Capture the public channel before AsyncSSH sends the exec request."""

    def __init__(self, attempt):
        super().__init__()
        self.attempt = attempt

    def connection_made(self, channel):
        self.attempt.channel = channel
        self.attempt.process = self
        super().connection_made(channel)
        if self.attempt.stopped:
            channel.abort()

    def session_started(self):
        super().session_started()
        self.attempt.accepted = True
        if self.attempt.stopped:
            self.attempt.request_stop("OPERATION_CANCELLED")
        else:
            self.stdin.write_eof()

    def connection_lost(self, exc):
        super().connection_lost(exc)
        self.attempt.channel_lost = True


class AsyncSSHExecAttempt:
    """Never cancel an opener: observe its late channel and local closure."""

    def __init__(self, connection, command: str, control):
        self.connection, self.command, self.control = connection, command, control
        self.channel = self.process = None
        self.accepted = self.channel_lost = False
        self.stop_reason = None
        # Registration is synchronous; no opener executes before its owner has it.
        self.opener = asyncio.create_task(self._open())
        self.settled = asyncio.create_task(self._settle_resources())

    @property
    def stopped(self):
        deadline = self.control.context.deadline_monotonic
        return bool(self.stop_reason or self.control.cancel_reason
                    or (deadline is not None and time.monotonic() >= deadline))

    async def _open(self):
        if self.stopped:
            raise OperationError(self.stop_reason or self.control.cancel_reason or "OPERATION_TIMEOUT")
        try:
            channel, process = await self.connection.create_session(
                lambda: OwnedClientProcess(self), command=self.command, encoding=None,
                request_pty=False, env={}, send_env=[],
            )
            if self.stopped:
                self.request_stop(self.stop_reason or "OPERATION_CANCELLED")
                raise OperationError(self.stop_reason or "OPERATION_CANCELLED")
            return process
        except BaseException:
            if self.channel is not None:
                self.channel.abort()
            raise

    async def wait_started(self):
        return await asyncio.shield(self.opener)

    def request_stop(self, reason: str):
        self.stop_reason = self.stop_reason or reason
        if self.channel is not None:
            if self.accepted and self.process is not None:
                try:
                    self.process.terminate()
                except Exception:
                    pass
            # abort is channel-local, including before exec acknowledgement.
            self.channel.abort()

    async def _settle_resources(self):
        await asyncio.gather(self.opener, return_exceptions=True)
        if self.channel is not None:
            await self.channel.wait_closed()
        if self.process is not None:
            await self.process.wait_closed()

    async def wait_settled(self):
        await asyncio.shield(self.settled)


class AsyncSSHPhysicalTransport:
    def __init__(self, connection, observer):
        self.connection, self.observer = connection, observer
        self.switch_cli = None

    def is_healthy(self):
        return (not self.observer.dead and not self.connection.is_closed()
                and (self.switch_cli is None or not self.switch_cli.discarded))

    def begin_exec(self, command: str, control):
        return AsyncSSHExecAttempt(self.connection, command, control)

    def close(self):
        self.connection.close()

    def abort(self):
        self.connection.abort()

    async def wait_closed(self):
        await self.connection.wait_closed()

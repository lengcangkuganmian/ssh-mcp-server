"""Application preparation and owned HTTP/audit service lifecycle."""

import asyncio
from contextlib import contextmanager
import logging
import os
import re
import time
from collections.abc import Iterator, Mapping
from pathlib import Path

import uvicorn

from .audit import AuditUnavailable, JsonlAuditSink, Redactor
from .catalog import Catalog
from .config import load_config, load_environment
from .errors import StartupError, safe_diagnostic
from .mcp_server import McpAdapter
from .models import ConfigSnapshot, InventoryCandidate
from .inventory import InventoryRegistry
from .reload import InventoryReloader
from .operations import OperationRunner, _settle
from .known_hosts import HostKeyStore
from .sessions import SessionManager
from .ssh import AsyncSSHConnectionFactory
from .policy import CompiledCommandPolicy

_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")


def prepare(
    config_path: Path, env_file: Path, *, env_file_explicit: bool,
    environ: Mapping[str, str],
) -> ConfigSnapshot:
    """Merge selected environment and return a validated snapshot."""
    environment = load_environment(
        env_file, explicit=env_file_explicit, environ=dict(environ),
    )
    return load_config(config_path, environment)


class _FixedHandler(logging.Handler):
    """Discard third-party message/args/exception data before formatting."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.WARNING:
            safe_diagnostic("服务运行期间发生内部事件。")


@contextmanager
def _safe_logging() -> Iterator[None]:
    """Temporarily own root and existing logger handlers, including children."""
    root = logging.getLogger()
    loggers = [root] + [
        item for item in list(root.manager.loggerDict.values())
        if isinstance(item, logging.Logger)
    ]
    states = [(logger, logger.handlers[:], logger.level, logger.propagate)
              for logger in loggers]
    handler = _FixedHandler()
    root.handlers = [handler]
    root.setLevel(logging.WARNING)
    for logger in loggers[1:]:
        logger.handlers = []
        logger.setLevel(logging.NOTSET)
        logger.propagate = True
    try:
        yield
    finally:
        for logger, handlers, level, propagate in states:
            logger.handlers = handlers
            logger.level, logger.propagate = level, propagate
        handler.close()


class _Server(uvicorn.Server):
    """Close admission and share a single deadline with the app finalizer."""

    def __init__(self, config: uvicorn.Config, runner: OperationRunner) -> None:
        super().__init__(config)
        self.runner = runner
        self.shutdown_complete = False

    async def shutdown(self, sockets: list[object] | None = None) -> None:
        if self.shutdown_complete:
            return
        grace = self.config.timeout_graceful_shutdown or 0.0
        self.runner.begin_stopping(time.monotonic() + grace)
        self.config.timeout_graceful_shutdown = max(
            0.0, self.runner.shutdown_deadline - time.monotonic(),
        )
        if self.started:
            await super().shutdown(sockets=sockets)
        elif not self.lifespan.shutdown_event.is_set():
            await self.lifespan.shutdown()
        self.shutdown_complete = True


def _check_state_paths(snapshot: ConfigSnapshot) -> None:
    """Reject trust/lock collisions with the active log or rotated backups."""
    if snapshot.logging.destination == "console":
        return
    try:
        state = snapshot.state.known_hosts.resolve()
        lock = state.with_name(state.name + ".lock")
        log = snapshot.logging.path.resolve()
        log_name = os.path.normcase(str(log))
        for path in (state, lock):
            candidate = os.path.normcase(str(path))
            if candidate == log_name:
                raise ValueError
            prefix = log_name + "."
            if candidate.startswith(prefix):
                suffix = candidate[len(prefix):]
                if suffix.isascii() and suffix.isdecimal():
                    index = int(suffix)
                    if str(index) == suffix and 1 <= index <= snapshot.logging.backup_count:
                        raise ValueError
    except Exception:
        raise StartupError("HOST_KEY_STATE_STARTUP_FAILED", ("state", "known_hosts")) from None


async def serve(snapshot: ConfigSnapshot) -> None:
    """Lock trust state before audit; close HTTP, calls, SSH, audit, then state."""
    if (not snapshot.bearer_token.isascii()
            or not _TOKEN.fullmatch(snapshot.bearer_token)):
        raise StartupError("TOKEN_INVALID")
    CompiledCommandPolicy.from_config(snapshot.filter)
    try:
        redactor = Redactor(snapshot.known_secrets, snapshot.logging.redact_patterns)
    except Exception:
        raise StartupError("REGEX_INVALID") from None
    store: HostKeyStore | None = None
    sink: JsonlAuditSink | None = None
    sessions: SessionManager | None = None
    runner: OperationRunner | None = None
    server: _Server | None = None
    reloader: InventoryReloader | None = None
    with _safe_logging():
        try:
            _check_state_paths(snapshot)
            store = HostKeyStore(snapshot.state.known_hosts)
            await store.start()
            sink = JsonlAuditSink(
                snapshot.logging.path, snapshot.logging.max_bytes,
                snapshot.logging.backup_count, redactor,
                destination=snapshot.logging.destination,
            )
            try:
                await sink.start()
            except AuditUnavailable:
                raise StartupError("AUDIT_STARTUP_FAILED") from None
            catalog = Catalog(snapshot.nodes)
            sessions = SessionManager(catalog, AsyncSSHConnectionFactory(store, snapshot.limits), snapshot.limits)
            await sessions.start()
            bootstrap = snapshot.inventory_bootstrap
            initial = InventoryCandidate(
                snapshot.nodes,
                bootstrap.group_names if bootstrap else tuple(dict.fromkeys(n.group for n in snapshot.nodes)),
                bootstrap.known_secrets if bootstrap else snapshot.known_secrets,
            )
            registry = InventoryRegistry(initial, sessions, sink)
            reloader = InventoryReloader(bootstrap, registry) if bootstrap else None
            runner = OperationRunner(sink, sessions=sessions, registry=registry, reloader=reloader)
            if reloader is not None:
                await reloader.start()
            adapter = McpAdapter(snapshot, catalog, runner)
            config = uvicorn.Config(
                adapter.asgi(snapshot, sink),
                host=snapshot.http.host, port=snapshot.http.port,
                workers=1, reload=False, lifespan="on", access_log=False,
                log_config=None, proxy_headers=False,
                timeout_graceful_shutdown=snapshot.limits.shutdown_grace_s,
            )
            server = _Server(config, runner)
            try:
                await server.serve()
            except SystemExit:
                raise StartupError("HTTP_STARTUP_FAILED") from None
            if not server.started:
                raise StartupError("HTTP_STARTUP_FAILED")
        finally:
            deadline = time.monotonic() + snapshot.limits.shutdown_grace_s
            if runner is not None:
                runner.begin_stopping(deadline)
                deadline = runner.shutdown_deadline

            async def close() -> None:
                try:
                    if (server is not None and hasattr(server, "lifespan")
                            and not server.shutdown_complete):
                        await server.shutdown()
                finally:
                    try:
                        if reloader is not None:
                            await reloader.aclose(deadline)
                        if runner is not None:
                            await runner.aclose(deadline)
                    finally:
                        try:
                            if sessions is not None:
                                await sessions.aclose(deadline)
                        finally:
                            try:
                                if sink is not None:
                                    await sink.aclose()
                            finally:
                                if store is not None:
                                    await store.aclose()

            await _settle(asyncio.create_task(close()))

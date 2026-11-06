"""Application preparation and owned HTTP/audit service lifecycle."""

import asyncio
from contextlib import contextmanager
import logging
import re
import sys
import time
from collections.abc import Iterator, Mapping
from pathlib import Path

import uvicorn

from .audit import AuditUnavailable, JsonlAuditSink, Redactor
from .catalog import Catalog
from .config import load_config, load_environment
from .errors import StartupError
from .mcp_server import McpAdapter
from .models import ConfigSnapshot
from .operations import OperationRunner, _settle

_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")


def prepare(
    config_path: Path, env_file: Path, *, env_file_explicit: bool,
    environ: Mapping[str, str],
) -> ConfigSnapshot:
    """Merge selected environment and return a validated snapshot."""
    environment = load_environment(
        env_file, explicit=env_file_explicit, environ=environ,
    )
    return load_config(config_path, environment)


class _FixedHandler(logging.Handler):
    """Discard third-party message/args/exception data before formatting."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.levelno >= logging.WARNING:
                sys.stderr.write("服务运行期间发生内部事件。\n")
        except Exception:
            pass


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


async def serve(snapshot: ConfigSnapshot) -> None:
    """Initialize audit before listen; close HTTP, calls, then audit on exit."""
    if (not snapshot.bearer_token.isascii()
            or not _TOKEN.fullmatch(snapshot.bearer_token)):
        raise StartupError("TOKEN_INVALID")
    try:
        redactor = Redactor(snapshot.known_secrets, snapshot.logging.redact_patterns)
    except Exception:
        raise StartupError("REGEX_INVALID") from None
    sink = JsonlAuditSink(
        snapshot.logging.path, snapshot.logging.max_bytes,
        snapshot.logging.backup_count, redactor,
    )
    runner = OperationRunner(sink)
    server: _Server | None = None
    with _safe_logging():
        try:
            try:
                await sink.start()
            except AuditUnavailable:
                raise StartupError("AUDIT_STARTUP_FAILED") from None
            adapter = McpAdapter(snapshot, Catalog(snapshot.nodes), runner)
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
            runner.begin_stopping(time.monotonic() + snapshot.limits.shutdown_grace_s)

            async def close() -> None:
                try:
                    if (server is not None and hasattr(server, "lifespan")
                            and not server.shutdown_complete):
                        await server.shutdown()
                finally:
                    try:
                        await runner.aclose(runner.shutdown_deadline)
                    finally:
                        await sink.aclose()

            await _settle(asyncio.create_task(close()))

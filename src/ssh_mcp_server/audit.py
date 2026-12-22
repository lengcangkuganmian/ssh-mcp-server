"""One safe JSONL projection, serialized delivery and fail-closed health."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import sys
import threading
from typing import Literal, TextIO

import anyio

from ssh_mcp_server.errors import PUBLIC_CODES, safe_diagnostic
from ssh_mcp_server.models import (
    AuditRecord, OperationRecord, SecurityRecord, ServiceRecord, ReloadRecord,
)

_INPUT_KEYS = frozenset({"name", "group", "tags", "command"})
_WARNING = "操作日志写入失败；后续操作已停止，请修复后重启。"
_DEFAULT_STREAM = object()


class AuditUnavailable(Exception):
    """A selected audit output failed, without exposing its diagnostic."""


class Redactor:
    """Replace literals and regex matches in unprotected text fragments."""

    def __init__(self, known_secrets: tuple[str, ...], patterns: tuple[str, ...]):
        self._secrets = tuple(sorted(
            {value for value in known_secrets if value},
            key=lambda value: (-len(value), value),
        ))
        self._patterns = tuple(re.compile(pattern) for pattern in patterns)

    def prepare_extension(self, secrets: tuple[str, ...]) -> tuple[str, ...]:
        """Build a monotonic state before entering the publication barrier."""
        return tuple(sorted(set(self._secrets) | {s for s in secrets if s},
                            key=lambda value: (-len(value), value)))

    def install_extension(self, state: tuple[str, ...]) -> None:
        """Install only under the sink's complete-record publication barrier."""
        self._secrets = state

    def redact(self, text: str) -> str:
        """Never expose generated markers to subsequent replacement rules."""
        fragments: list[str | None] = [text]
        rules = [re.compile(re.escape(secret)) for secret in self._secrets]
        rules.extend(self._patterns)
        for rule in rules:
            replaced: list[str | None] = []
            for fragment in fragments:
                if fragment is None:
                    replaced.append(None)
                    continue
                start = 0
                for match in rule.finditer(fragment):
                    replaced.extend((fragment[start:match.start()], None))
                    start = match.end()
                replaced.append(fragment[start:])
            fragments = replaced
        return "".join("[REDACTED]" if part is None else part for part in fragments)

    def value(self, value: object) -> object:
        """Accept only scalar audit values and arrays of strings."""
        if type(value) is str:
            return self.redact(value)
        if type(value) in (list, tuple) and all(type(item) is str for item in value):
            return [self.redact(item) for item in value]
        if value is None or type(value) in (bool, int):
            return value
        raise ValueError("invalid audit value")


class JsonlAuditSink:
    """Own projection, serialization and every selected output's health."""

    def __init__(
        self, path: Path, max_bytes: int, backup_count: int, redactor: Redactor,
        *, destination: Literal["file", "console", "both"] = "file",
        console_stream: TextIO | None | object = _DEFAULT_STREAM,
    ) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.redactor = redactor
        self.destination = destination
        self._console = (
            sys.stdout if console_stream is _DEFAULT_STREAM else console_stream
        ) if destination in ("console", "both") else None
        self._io_lock = threading.Lock()
        self._async_lock = asyncio.Lock()
        self._healthy = True
        self._closed = False
        self._console_uncertain = False

    @property
    def available(self) -> bool:
        """Whether new operations can be admitted."""
        return self._healthy and not self._closed

    async def start(self) -> None:
        """Flush a startup record before the HTTP listener is created."""
        await self.append(ServiceRecord(datetime.now(UTC).isoformat()))

    async def append(self, record: AuditRecord) -> None:
        """Settle actual I/O before propagating asyncio or AnyIO cancellation."""
        async with self._async_lock:
            task = asyncio.create_task(asyncio.to_thread(self._append_sync, record))
            cancelled = False
            with anyio.CancelScope(shield=True):
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        cancelled = True
                    except Exception:
                        break
                try:
                    task.result()
                except Exception:
                    raise AuditUnavailable from None
            if cancelled:
                raise asyncio.CancelledError
            await anyio.lowlevel.checkpoint_if_cancelled()

    @asynccontextmanager
    async def redaction_barrier(self):
        """Serialize publication with whole-record projection and delivery."""
        async with self._async_lock:
            yield

    async def aclose(self) -> None:
        """Wait for writes; never close or flush borrowed stdout on shutdown."""
        async with self._async_lock:
            self._closed = True

    def _sanitize(self, record: AuditRecord) -> dict[str, object]:
        """Construct an explicit projection; never copy arbitrary dataclass data."""
        if type(record) not in (OperationRecord, ServiceRecord, SecurityRecord, ReloadRecord):
            raise ValueError("invalid audit record")
        if type(record.recorded_at) is not str:
            raise ValueError("invalid audit timestamp")
        raw: dict[str, object] = {
            "event": record.event, "recorded_at": record.recorded_at,
        }
        if type(record) is OperationRecord:
            if record.event not in {"started", "finished"}:
                raise ValueError("invalid audit event")
            keys = {"enabled"} if record.tool == "set_switch_privilege" else _INPUT_KEYS
            if type(record.inputs) is not dict or set(record.inputs) - keys:
                raise ValueError("invalid audit projection")
            if "enabled" in record.inputs and type(record.inputs["enabled"]) is not bool:
                raise ValueError("invalid privilege direction")
            if type(record.operation_id) is not str or type(record.started_at) is not str:
                raise ValueError("invalid audit identity")
            if record.error_code is not None and record.error_code not in PUBLIC_CODES:
                raise ValueError("invalid audit category")
            if record.session_ref is not None and (type(record.session_ref) is not str
                    or not re.fullmatch(r"[0-9a-f]{64}", record.session_ref)):
                raise ValueError("invalid session reference")
            if record.force is not None and type(record.force) is not bool:
                raise ValueError("invalid force flag")
            raw.update({
                "operation_id": record.operation_id, "started_at": record.started_at,
                "node_name": self.redactor.value(record.node_name),
                "tool": self.redactor.value(record.tool),
                "operation": self.redactor.value(record.operation),
                "inputs": {key: self.redactor.value(value)
                           for key, value in record.inputs.items()},
                "error_code": record.error_code,
                "session_ref": record.session_ref, "force": record.force,
            })
            for key in ("duration_ms", "exit_code"):
                value = getattr(record, key)
                if value is not None and type(value) is not int:
                    raise ValueError("invalid audit count")
                raw[key] = value
            for key in ("success", "partial"):
                value = getattr(record, key)
                if value is not None and type(value) is not bool:
                    raise ValueError("invalid audit flag")
                raw[key] = value
        elif type(record) is ReloadRecord:
            from .errors import StartupError
            if (record.event != "inventory_reload" or record.result not in {
                    "published", "rejected", "watch_degraded", "watch_recovered"}):
                raise ValueError("invalid reload event")
            for key in ("old_generation", "new_generation", "node_count", "group_count"):
                value = getattr(record, key)
                if type(value) is not int or value < 0:
                    raise ValueError("invalid reload count")
                raw[key] = value
            error = StartupError(record.error_code, record.location) if record.error_code else None
            raw.update(result=record.result, error_code=error.code if error else None,
                       location=list(error.location) if error else [])
        elif type(record) is SecurityRecord:
            if record.event not in {"http_auth_rejected", "http_origin_rejected"}:
                raise ValueError("invalid security event")
        elif record.event != "service_started":
            raise ValueError("invalid service event")
        return raw

    def _serialize(self, safe: dict[str, object]) -> tuple[bytes, str]:
        """Canonical UTF-8 bytes also supply surrogate-safe console text."""
        data = (json.dumps(
            safe, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        ) + "\n").encode("utf-8", errors="backslashreplace")
        return data, data.decode("utf-8")

    def _append_sync(self, record: AuditRecord) -> None:
        with self._io_lock:
            finishing = type(record) is OperationRecord and record.event == "finished"
            if (self._closed or self._console_uncertain
                    or (not self._healthy and not finishing)):
                raise AuditUnavailable
            try:
                if self.destination not in ("file", "console", "both"):
                    raise ValueError("invalid audit destination")
                data, text = self._serialize(self._sanitize(record))
                # Reject known encoding/closed-stream failures before file delivery.
                if self.destination in ("console", "both"):
                    self._check_console(text)
                if self.destination in ("file", "both"):
                    self._write_file(data)
                if self.destination in ("console", "both"):
                    self._write_console(text)
            except Exception:
                self._trip()
                raise AuditUnavailable from None

    def _check_console(self, line: str) -> None:
        """Validate the borrowed stream and strictly preflight its encoding."""
        stream = self._console
        if (stream is None or getattr(stream, "closed", False)
                or not callable(getattr(stream, "write", None))
                or not callable(getattr(stream, "flush", None))):
            raise ValueError("unavailable console")
        writable = getattr(stream, "writable", None)
        if writable is not None and not writable():
            raise ValueError("unwritable console")
        encoding = getattr(stream, "encoding", None)
        if encoding is not None:
            line.encode(encoding, errors="strict")

    def _write_console(self, line: str) -> None:
        """One checked write followed by flush; an uncertain tail is terminal."""
        try:
            written = self._console.write(line)
            if type(written) is not int or written != len(line):
                raise OSError("short audit write")
            self._console.flush()
        except Exception:
            self._console_uncertain = True
            raise

    def _write_file(self, line: bytes) -> None:
        """Append a complete byte-counted record, rotate only between records."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            with self.path.open("rb") as current:
                current.seek(0, os.SEEK_END)
                size = current.tell()
                if size:
                    current.seek(-1, os.SEEK_END)
                    if current.read(1) != b"\n":
                        raise OSError("incomplete audit tail")
        else:
            size = 0
        if size and size + len(line) > self.max_bytes:
            self._rotate()
        with self.path.open("ab") as output:
            if output.write(line) != len(line):
                raise OSError("short audit write")
            output.flush()

    def _rotate(self) -> None:
        """Rotate only between complete UTF-8 records."""
        if self.backup_count == 0:
            with self.path.open("wb"):
                return
        oldest = self.path.with_name(f"{self.path.name}.{self.backup_count}")
        if oldest.exists():
            oldest.unlink()
        for index in range(self.backup_count - 1, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            if source.exists():
                source.replace(self.path.with_name(f"{self.path.name}.{index + 1}"))
        self.path.replace(self.path.with_name(f"{self.path.name}.1"))

    def _trip(self) -> None:
        if self._healthy:
            self._healthy = False
            safe_diagnostic(_WARNING)

"""Redacted JSONL audit with byte rotation and fail-closed health state."""

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import sys
import threading

from ssh_mcp_server.models import (
    AuditRecord, OperationRecord, SecurityRecord, ServiceRecord,
)

_INPUT_KEYS = frozenset({
    "name", "group", "tags", "command", "local_path", "remote_path",
    "protocol", "recursive", "overwrite",
})
_WARNING = "操作日志写入失败；后续操作已停止，请修复后重启。"


class AuditUnavailable(Exception):
    """Audit storage is unavailable without exposing an OS diagnostic."""


class Redactor:
    """Replace literals and regex matches in unprotected text fragments."""

    def __init__(self, known_secrets: tuple[str, ...], patterns: tuple[str, ...]):
        self._secrets = tuple(sorted(
            {value for value in known_secrets if value},
            key=lambda value: (-len(value), value),
        ))
        self._patterns = tuple(re.compile(pattern) for pattern in patterns)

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
        if isinstance(value, str):
            return self.redact(value)
        if type(value) in (list, tuple) and all(type(item) is str for item in value):
            return [self.redact(item) for item in value]
        if value is None or type(value) in (bool, int):
            return value
        raise ValueError("invalid audit value")


class JsonlAuditSink:
    """Serialize file actions and permanently reject new starts after failure."""

    def __init__(
        self, path: Path, max_bytes: int, backup_count: int, redactor: Redactor,
    ) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.redactor = redactor
        self._io_lock = threading.Lock()
        self._async_lock = asyncio.Lock()
        self._healthy = True
        self._closed = False

    @property
    def available(self) -> bool:
        """Whether new operations can be admitted."""
        return self._healthy and not self._closed

    async def start(self) -> None:
        """Persist a startup record before the HTTP listener is created."""
        await self.append(ServiceRecord(datetime.now(UTC).isoformat()))

    async def append(self, record: AuditRecord) -> None:
        """Wait for the actual file action even when its caller is cancelled."""
        async with self._async_lock:
            task = asyncio.create_task(asyncio.to_thread(self._append_sync, record))
            cancelled = False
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

    async def aclose(self) -> None:
        """Wait for writes to settle; each action already closes its file."""
        async with self._async_lock:
            self._closed = True

    def _sanitize(self, record: AuditRecord) -> dict[str, object]:
        if type(record) not in (OperationRecord, ServiceRecord, SecurityRecord):
            raise ValueError("invalid audit record")
        raw = asdict(record)
        if isinstance(record, OperationRecord):
            if record.event not in {"started", "finished"}:
                raise ValueError("invalid audit event")
            if set(record.inputs) - _INPUT_KEYS:
                raise ValueError("invalid audit projection")
            raw["inputs"] = {
                key: self.redactor.value(value) for key, value in record.inputs.items()
            }
            for key in ("node_name", "tool", "operation"):
                raw[key] = self.redactor.value(raw[key])
        elif isinstance(record, SecurityRecord):
            if record.event not in {"http_auth_rejected", "http_origin_rejected"}:
                raise ValueError("invalid security event")
        return raw

    def _append_sync(self, record: AuditRecord) -> None:
        with self._io_lock:
            # Finishes for calls already admitted remain best effort after a trip.
            finishing = (
                isinstance(record, OperationRecord) and record.event == "finished"
            )
            if self._closed or (not self._healthy and not finishing):
                raise AuditUnavailable
            try:
                safe = self._sanitize(record)
                line = (json.dumps(
                    safe, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                ) + "\n").encode("utf-8", errors="backslashreplace")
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
            except Exception:
                self._trip()
                raise AuditUnavailable from None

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
            print(_WARNING, file=sys.stderr)

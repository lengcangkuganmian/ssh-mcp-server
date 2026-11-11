"""Immutable configuration and strict public operation models."""

from contextlib import AsyncExitStack
import ntpath
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from collections.abc import Mapping
from typing import Generic, Literal, TypeVar, TYPE_CHECKING

if TYPE_CHECKING:
    from .catalog import Catalog
from uuid import UUID

from pydantic import (
    BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator,
)

from ssh_mcp_server.errors import ErrorCode, public_message


@dataclass(frozen=True, slots=True)
class HTTPConfig:
    """Validated listener configuration."""

    host: str
    port: int
    allowed_origins: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StateConfig:
    """Resolved state location."""

    known_hosts: Path


@dataclass(frozen=True, slots=True)
class Limits:
    """Validated operation budgets."""

    connect_timeout_s: float
    command_timeout_s: float
    transfer_timeout_s: float
    idle_connection_s: float
    shutdown_grace_s: float
    max_output_bytes: int
    max_concurrent_operations: int
    max_operations_per_node: int


@dataclass(frozen=True, slots=True)
class FilterPolicy:
    """Validated regex sources."""

    mode: Literal["blacklist", "whitelist"]
    blacklist: tuple[str, ...]
    whitelist: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    """Resolved log settings."""

    path: Path
    max_bytes: int
    backup_count: int
    redact_patterns: tuple[str, ...]
    destination: Literal["file", "console", "both"] = "file"


@dataclass(frozen=True, slots=True, repr=False)
class ResolvedNode:
    """Complete private connection configuration."""

    name: str
    group: str
    host: str
    port: int
    username: str
    tags: tuple[str, ...]
    description: str
    os_type: Literal["linux", "windows"] | None
    encoding: str
    password: str | None = field(repr=False)
    private_key: Path | None = field(repr=False)
    passphrase: str | None = field(repr=False)
    private_key_bytes: bytes | None = field(repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class InventorySource:
    """Startup-fixed lexical source and private-key path base."""

    path: Path
    base_dir: Path
    mode: Literal["split", "legacy"]


@dataclass(frozen=True, slots=True, repr=False)
class InventoryBootstrap:
    """Independent environment snapshot and digest of the parsed bytes."""

    source: InventorySource
    environment: Mapping[str, str]
    group_names: tuple[str, ...]
    known_secrets: tuple[str, ...]
    source_digest: bytes


@dataclass(frozen=True, slots=True, repr=False)
class InventoryCandidate:
    """Fully validated inventory, without mutable input models."""

    nodes: tuple[ResolvedNode, ...]
    group_names: tuple[str, ...]
    known_secrets: tuple[str, ...]


@dataclass(frozen=True, slots=True, repr=False)
class InventoryGeneration:
    """One immutable ordered catalog and its opaque connection revisions."""

    number: int
    catalog: "Catalog"
    revisions: Mapping[str, int]
    group_names: tuple[str, ...]


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class OperationBinding:
    """Identity token; release/ownership state belongs to SessionManager."""

    generation: InventoryGeneration
    node: ResolvedNode | None
    revision: int | None

    def require_node(self, name: str) -> ResolvedNode:
        """Resolve only within the admitted generation, including not-found."""
        from .errors import OperationError
        node = self.generation.catalog.require_node(name)
        if self.node is not node:
            raise OperationError("INTERNAL_ERROR")
        return node


@dataclass(frozen=True, slots=True, repr=False)
class ConfigSnapshot:
    """Atomic startup result."""

    http: HTTPConfig
    state: StateConfig
    limits: Limits
    filter: FilterPolicy
    logging: LoggingConfig
    nodes: tuple[ResolvedNode, ...]
    bearer_token: str = field(repr=False)
    known_secrets: tuple[str, ...] = field(repr=False)
    inventory_bootstrap: InventoryBootstrap | None = field(default=None, repr=False)


class StrictModel(BaseModel):
    """Base for immutable public DTOs."""

    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, hide_input_in_errors=True,
    )


def _label(value: str) -> str:
    if not 1 <= len(value) <= 128 or value != value.strip():
        raise ValueError("invalid label")
    return value


class PublicNode(StrictModel):
    """Safe allowlisted projection of a configured node."""

    name: str
    group: str
    tags: tuple[str, ...]
    description: str
    os_type: Literal["linux", "windows"] | None = None

    @field_validator("name", "group")
    @classmethod
    def valid_label(cls, value: str) -> str:
        return _label(value)

    @field_validator("tags")
    @classmethod
    def valid_tags(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_label(item) for item in value)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        """Omit only an unset OS hint, retaining all envelope null fields."""
        value = handler(self)
        if self.os_type is None:
            value.pop("os_type", None)
        return value


class ListNodesInput(StrictModel):
    """Strict filters accepted by the sole public tool."""

    name: str | None = None
    group: str | None = None
    tags: tuple[str, ...] | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_explicit_null(cls, value: object) -> object:
        if isinstance(value, dict) and any(
            key in value and value[key] is None for key in ("name", "group", "tags")
        ):
            raise ValueError("null not allowed")
        return value

    @field_validator("tags", mode="before")
    @classmethod
    def json_tags(cls, value: object) -> object:
        """Freeze JSON arrays while rejecting other implicit conversions."""
        return tuple(value) if type(value) is list else value

    @field_validator("name", "group")
    @classmethod
    def valid_label(cls, value: str | None) -> str | None:
        return _label(value) if value is not None else None

    @field_validator("tags")
    @classmethod
    def valid_tags(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        return tuple(_label(item) for item in value) if value is not None else None


class ExecuteCommandInput(StrictModel):
    """Strict command invocation without modifying the command string."""

    name: str
    command: str

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        return _label(value)

    @field_validator("command")
    @classmethod
    def nonempty_command(cls, value: str) -> str:
        if not value:
            raise ValueError("empty command")
        return value


class TransferInput(StrictModel):
    """Strict transfer request; local paths refer to the server machine."""

    name: str = Field(min_length=1, max_length=128)
    local_path: str = Field(min_length=1)
    remote_path: str = Field(min_length=1)
    protocol: Literal["sftp", "scp"] = "sftp"
    recursive: bool = False
    overwrite: bool = False

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        return _label(value)

    @field_validator("local_path")
    @classmethod
    def valid_local_path(cls, value: str) -> str:
        drive, tail = ntpath.splitdrive(value)
        if not value or "\x00" in value or not drive:
            raise ValueError("absolute Windows path required")
        if drive.startswith(("\\\\?\\", "\\\\.\\", "//?/", "//./")):
            raise ValueError("device path not allowed")
        if drive.startswith(("\\\\", "//")):
            parts = drive[2:].replace("/", "\\").split("\\")
            if len(parts) != 2 or not all(parts) or (tail and not tail.startswith(("\\", "/"))):
                raise ValueError("invalid UNC path")
        elif (len(drive) != 2 or not drive[0].isascii() or not drive[0].isalpha()
              or drive[1] != ":" or not tail.startswith(("\\", "/"))):
            raise ValueError("invalid drive")
        return value

    @field_validator("remote_path")
    @classmethod
    def valid_remote_path(cls, value: str) -> str:
        if not value or "\x00" in value:
            raise ValueError("invalid remote path")
        return value


class TransferData(StrictModel):
    """Committed transfer statistics without file content."""

    direction: Literal["upload", "download"]
    protocol: Literal["sftp", "scp"]
    files_transferred: int
    directories_created: int
    bytes_transferred: int
    skipped_links: int
    partial: bool
    duration_ms: int

    @field_validator("files_transferred", "directories_created", "bytes_transferred", "skipped_links", "duration_ms")
    @classmethod
    def nonnegative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("negative count")
        return value


class CommandData(StrictModel):
    """Bounded command output and conservative remote-process warning."""

    stdout: str
    stderr: str
    exit_code: int | None
    duration_ms: int
    timed_out: bool
    output_limited: bool
    remote_process_may_continue: bool = True


class ListNodesData(StrictModel):
    """List response payload."""

    nodes: tuple[PublicNode, ...]


class PublicError(StrictModel):
    """Fixed public error envelope member."""

    code: ErrorCode
    message: str

    @model_validator(mode="after")
    def fixed_message(self) -> "PublicError":
        if self.message != public_message(self.code):
            raise ValueError("invalid public message")
        return self


T = TypeVar("T")


class ToolResult(StrictModel, Generic[T]):
    """Stable result envelope shared by all tools."""

    ok: bool
    operation_id: str
    data: T | None
    error: PublicError | None
    audit_warning: bool

    @model_validator(mode="after")
    def consistent(self) -> "ToolResult[T]":
        if self.ok != (self.error is None):
            raise ValueError("inconsistent result")
        UUID(self.operation_id)
        return self


@dataclass(slots=True)
class OperationContext:
    """Per-call timing and cleanup state, never shared between calls."""

    operation_id: str
    started_at: datetime
    started_monotonic: float
    deadline_monotonic: float | None
    node_name: str | None
    tool: str
    operation: str
    cleanup: AsyncExitStack
    terminal: bool = False
    binding: OperationBinding | None = field(default=None, repr=False)

    def remaining_s(self, now: float | None = None) -> float | None:
        """Return remaining budget, or None for an unbounded operation."""
        if self.deadline_monotonic is None:
            return None
        current = time.monotonic() if now is None else now
        return max(0.0, self.deadline_monotonic - current)


@dataclass(frozen=True, slots=True)
class OperationRecord:
    """Typed audit record payload; serialization is owned by AuditSink."""

    event: Literal["started", "finished"]
    operation_id: str
    started_at: str
    recorded_at: str
    node_name: str | None
    tool: str
    operation: str
    inputs: dict[str, object]
    duration_ms: int | None = None
    success: bool | None = None
    error_code: str | None = None
    exit_code: int | None = None
    partial: bool | None = None
    files_transferred: int | None = None
    directories_created: int | None = None
    bytes_transferred: int | None = None
    skipped_links: int | None = None


@dataclass(frozen=True, slots=True)
class ServiceRecord:
    """Fixed startup audit event."""

    recorded_at: str
    event: Literal["service_started"] = "service_started"


@dataclass(frozen=True, slots=True)
class SecurityRecord:
    """Fixed rejection category, without headers or request data."""

    event: Literal["http_auth_rejected", "http_origin_rejected"]
    recorded_at: str


@dataclass(frozen=True, slots=True)
class ReloadRecord:
    """Inventory diagnostics contain counts and safe categories only."""

    recorded_at: str
    result: Literal["published", "rejected", "watch_degraded", "watch_recovered"]
    old_generation: int
    new_generation: int
    node_count: int
    group_count: int
    error_code: str | None = None
    location: tuple[str | int, ...] = ()
    event: Literal["inventory_reload"] = "inventory_reload"


AuditRecord = OperationRecord | ServiceRecord | SecurityRecord | ReloadRecord

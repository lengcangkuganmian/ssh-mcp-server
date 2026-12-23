"""Immutable configuration and strict public operation models."""

from contextlib import AsyncExitStack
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
    shutdown_grace_s: float
    max_output_bytes: int
    max_sessions_per_connection: int = 10
    max_connections_per_node: int = 5
    session_idle_timeout_s: float = 1800
    ssh_keepalive_interval_s: float = 15


@dataclass(frozen=True, slots=True)
class FilterPolicy:
    """Validated regex sources."""

    mode: Literal["blacklist", "whitelist"]
    blacklist: tuple[str, ...]
    whitelist: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SwitchTemplate:
    """Startup-frozen switch CLI template."""

    name: str
    os_type: Literal["ios", "vrp"]
    cli_profile: Literal["ios", "vrp", "comware"]
    whitelist: tuple[str, ...]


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
    os_type: Literal["linux", "windows", "ios", "vrp"] | None
    encoding: str
    password: str | None = field(repr=False)
    private_key: Path | None = field(repr=False)
    passphrase: str | None = field(repr=False)
    private_key_bytes: bytes | None = field(repr=False)
    template: SwitchTemplate | None = None
    ssh_profile: Literal["standard", "legacy-ctr", "legacy-cbc", "legacy-kex"] = "standard"
    host_key_sha256: str | None = field(default=None, repr=False)
    enable_password: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class InventorySource:
    """Startup-fixed lexical source and private-key path base."""

    path: Path
    base_dir: Path
    mode: Literal["split", "legacy"]


@dataclass(frozen=True, slots=True, repr=False)
class InventoryBootstrap:
    """Independent environment, template snapshot and source digest."""

    source: InventorySource
    environment: Mapping[str, str]
    group_names: tuple[str, ...]
    known_secrets: tuple[str, ...]
    source_digest: bytes
    switch_templates: Mapping[str, SwitchTemplate] = field(default_factory=dict, repr=False)

@dataclass(frozen=True, slots=True)
class LoggingConfig:
    """Resolved log settings."""

    path: Path
    max_bytes: int
    backup_count: int
    redact_patterns: tuple[str, ...]
    destination: Literal["file", "console", "both"] = "file"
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
class InvocationBinding:
    """Frozen inventory and target captured by one admitted invocation."""

    generation: InventoryGeneration
    node: ResolvedNode | None
    revision: int | None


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
    os_type: Literal["linux", "windows", "ios", "vrp"] | None = None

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


class ConnectNodeInput(StrictModel):
    """Connect only to an inventory name."""

    name: str

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        return _label(value)


class ListSwitchCommandInput(ConnectNodeInput):
    """Read a switch template using the same exact global name as connect."""


class ListSwitchCommandData(StrictModel):
    """Only the node name and unchanged, ordered template entries are public."""

    name: str
    whitelist: tuple[str, ...]


class ConnectNodeData(StrictModel):
    session_id: str = Field(min_length=1, max_length=128)
    name: str
    idle_timeout_s: float
    mode: Literal["user", "privileged"] | None = None
    query_mode: Literal["whitelist"] | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.mode is None:
            value.pop("mode", None)
            value.pop("query_mode", None)
        return value


class CloseSessionInput(StrictModel):
    """Opaque IDs are never normalized or interpreted as node names."""

    session_id: str = Field(min_length=1, max_length=128)
    force: bool = False


class CloseSessionData(StrictModel):
    session_id: str = Field(min_length=1, max_length=128)
    closed: bool


class SetSwitchPrivilegeInput(StrictModel):
    """Only an opaque ID and an explicit direction may cross the MCP boundary."""

    session_id: str = Field(min_length=1, max_length=128)
    enabled: bool


class SetSwitchPrivilegeData(StrictModel):
    mode: Literal["user", "privileged"]
    changed: bool
    reason: Literal["already_in_mode", "not_configured", "not_applicable"] | None

    @model_validator(mode="after")
    def consistent(self):
        if self.changed != (self.reason is None):
            raise ValueError("inconsistent privilege result")
        return self


class ExecuteCommandInput(StrictModel):
    """One independent exec using an explicitly connected logical ID."""

    session_id: str = Field(min_length=1, max_length=128)
    command: str

    @field_validator("command")
    @classmethod
    def nonempty_command(cls, value: str) -> str:
        if not value:
            raise ValueError("empty command")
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
    binding: InvocationBinding | None = field(default=None, repr=False)
    session_ref: str | None = None
    force: bool | None = None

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
    session_ref: str | None = None
    force: bool | None = None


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

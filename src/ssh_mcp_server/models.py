"""Deeply immutable startup settings without transport dependencies."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal


@dataclass(frozen=True, slots=True)
class HTTPConfig:
    """Future HTTP listener settings; no listener is created here."""

    host: str
    port: int
    allowed_origins: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StateConfig:
    """Resolved state location; the path is not opened at this stage."""

    known_hosts: Path


@dataclass(frozen=True, slots=True)
class Limits:
    """Validated operation budgets reserved for later adapters."""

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
    """Validated regex source strings, without executing a policy."""

    mode: Literal["blacklist", "whitelist"]
    blacklist: tuple[str, ...]
    whitelist: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    """Resolved future log settings; no file is created."""

    path: Path
    max_bytes: int
    backup_count: int
    redact_patterns: tuple[str, ...]


@dataclass(frozen=True, slots=True, repr=False)
class ResolvedNode:
    """One complete node, including the exact offline-validated key bytes."""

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
class ConfigSnapshot:
    """Atomic startup result; contains no raw input or mutable containers."""

    http: HTTPConfig
    state: StateConfig
    limits: Limits
    filter: FilterPolicy
    logging: LoggingConfig
    nodes: tuple[ResolvedNode, ...]
    bearer_token: str = field(repr=False)
    known_secrets: tuple[str, ...] = field(repr=False)

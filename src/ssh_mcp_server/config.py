"""Strict static inputs, environment resolution and offline validation."""

import base64
import codecs
from collections.abc import Mapping
import io
import ipaddress
import json
import hashlib
import os
import math
from pathlib import Path, PureWindowsPath
import re
from types import MappingProxyType
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import asyncssh
from dotenv.parser import parse_stream
from pydantic import (
    AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, SecretStr,
    ValidationError, field_validator, model_validator,
)

from .errors import StartupError
from .models import (
    ConfigSnapshot, FilterPolicy, HTTPConfig, Limits, LoggingConfig,
    ResolvedNode, StateConfig, InventorySource, InventoryBootstrap, InventoryCandidate,
    SwitchTemplate,
)


def _nonblank(value: str) -> str:
    """Check significant text while preserving its original spelling."""
    if not value or not value.strip():
        raise ValueError("nonblank text required")
    return value


def _label(value: str) -> str:
    """Validate a name/tag without normalization."""
    if not 1 <= len(value) <= 128 or value != value.strip():
        raise ValueError("invalid label")
    return value


def _duration(value: object) -> object:
    """Accept only finite, positive JSON numbers, excluding booleans."""
    if type(value) not in (int, float) or value <= 0:
        raise ValueError("positive number required")
    try:
        if not math.isfinite(value):
            raise ValueError("finite number required")
    except OverflowError:
        raise ValueError("finite number required") from None
    return value


Nonblank = Annotated[str, AfterValidator(_nonblank)]
Label = Annotated[str, AfterValidator(_label)]
Port = Annotated[int, Field(ge=1, le=65535)]
PositiveInt = Annotated[int, Field(gt=0)]
Duration = Annotated[float, BeforeValidator(_duration)]


class InputModel(BaseModel):
    """Shared strict settings apply at every input nesting level."""

    model_config = ConfigDict(
        strict=True, extra="forbid", hide_input_in_errors=True,
        validate_default=True,
    )


class SecretSpec(InputModel):
    """A whole secret source; exactly one non-null source must appear."""

    value: SecretStr | None = Field(default=None, repr=False)
    env: str | None = Field(default=None, repr=False)

    @model_validator(mode="before")
    @classmethod
    def source(cls, data: Any) -> Any:
        """Require one actual source, independently of internal defaults."""
        if isinstance(data, dict):
            sources = set(data) & {"value", "env"}
            if len(sources) != 1:
                raise ValueError("one source required")
            source = next(iter(sources))
            value = data[source]
            if type(value) is not str or not value:
                raise ValueError("nonempty source required")
            if source == "env" and (
                value != value.strip() or "\x00" in value or "=" in value
            ):
                raise ValueError("invalid environment name")
        return data


class Defaults(InputModel):
    """Only explicitly present fields participate in inheritance."""

    host: Nonblank | None = None
    port: Port | None = None
    username: Nonblank | None = None
    password: SecretSpec | None = Field(default=None, repr=False)
    private_key: Nonblank | None = Field(default=None, repr=False)
    passphrase: SecretSpec | None = Field(default=None, repr=False)
    tags: list[Label] | None = None
    description: str | None = None
    os_type: Literal["linux", "windows", "ios", "vrp"] | None = None
    template: Nonblank | None = None
    ssh_profile: Literal["standard", "legacy-ctr", "legacy-cbc", "legacy-kex"] | None = None
    host_key_sha256: Nonblank | None = None
    enable_password: SecretSpec | None = Field(default=None, repr=False)
    encoding: Nonblank | None = None

    @model_validator(mode="after")
    def presence(self) -> "Defaults":
        """Reject nulls without conflating them with omitted fields."""
        for name in self.model_fields_set - {
            "password", "private_key", "passphrase", "os_type", "template",
            "ssh_profile", "host_key_sha256", "enable_password",
        }:
            if getattr(self, name) is None:
                raise ValueError("field cannot be null")
        return self

    @field_validator("tags")
    @classmethod
    def unique_tags(cls, value: list[str] | None) -> list[str] | None:
        """Reject duplicate tags even in overridden templates."""
        if value is not None and len(value) != len(set(value)):
            raise ValueError("duplicate tags")
        return value



class Node(Defaults):
    """A named leaf; group membership comes only from its container."""

    name: Label


class Group(InputModel):
    """A single, non-nesting group with its own independent defaults."""

    name: Label
    defaults: Defaults = Field(default_factory=Defaults)
    nodes: list[Node]


class HTTPInput(InputModel):
    """Validate future listener inputs without opening sockets."""

    host: Nonblank = "127.0.0.1"
    port: Port = 8765
    allowed_origins: list[str] = Field(default_factory=list)

    @field_validator("allowed_origins")
    @classmethod
    def origins(cls, values: list[str]) -> list[str]:
        """Accept exact absolute HTTP(S) origins with no other URL parts."""
        for value in values:
            try:
                if any(c.isspace() or ord(c) < 32 for c in value):
                    raise ValueError("invalid origin")
                url = urlsplit(value)
                if (
                    url.scheme not in ("http", "https") or not url.hostname
                    or url.username is not None or url.password is not None
                    or url.path or url.query or url.fragment
                    or any(c in value for c in "*?#\\")
                    or url.netloc.endswith(":")
                    or (url.port is not None and not 1 <= url.port <= 65535)
                ):
                    raise ValueError("invalid origin")
                if ":" in url.hostname:
                    ipaddress.IPv6Address(url.hostname)
                else:
                    host = url.hostname.encode("idna").decode("ascii")
                    if not all(
                        re.fullmatch(
                            r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?",
                            label,
                        )
                        for label in host.rstrip(".").split(".")
                    ):
                        raise ValueError("invalid origin")
            except (ValueError, UnicodeError):
                raise ValueError("invalid origin") from None
        return values


class StateInput(InputModel):
    """State path is interpreted relative to the configuration file."""

    known_hosts: Nonblank = "./runtime/known_hosts"


class LimitsInput(InputModel):
    """Strict integer capacities and finite positive durations."""

    connect_timeout_s: Duration = 15
    command_timeout_s: Duration = 60
    shutdown_grace_s: Duration = 5
    max_output_bytes: PositiveInt = 1048576
    max_sessions_per_connection: PositiveInt = 10
    max_connections_per_node: PositiveInt = 5
    session_idle_timeout_s: Duration = 1800
    ssh_keepalive_interval_s: Duration = 15


class FilterInput(InputModel):
    """Regex syntax is checked after structural validation."""

    mode: Literal["blacklist", "whitelist"] = "blacklist"
    blacklist: list[str] = Field(default_factory=list)
    whitelist: list[str] = Field(default_factory=list)


class LoggingInput(InputModel):
    """Audit destinations, file rotation settings and redaction sources."""

    path: Nonblank = "./runtime/operations.jsonl"
    max_bytes: PositiveInt = 10485760
    backup_count: Annotated[int, Field(ge=0)] = 5
    redact_patterns: list[str] = Field(default_factory=list)
    destination: Literal["file", "console", "both"] = "file"


class SwitchTemplateInput(InputModel):
    os_type: Literal["ios", "vrp"]
    cli_profile: Literal["ios", "vrp", "comware"] | None = None
    whitelist: list[Nonblank]

    @model_validator(mode="after")
    def profile_matches(self):
        if self.cli_profile and self.cli_profile != self.os_type and not (self.os_type == "vrp" and self.cli_profile == "comware"):
            raise ValueError("profile mismatch")
        if not self.whitelist or len(self.whitelist) != len(set(self.whitelist)):
            raise ValueError("nonempty unique whitelist required")
        return self


class ConfigInput(InputModel):
    """Full static configuration schema, including unused defaults."""

    http: HTTPInput = Field(default_factory=HTTPInput)
    state: StateInput = Field(default_factory=StateInput)
    limits: LimitsInput = Field(default_factory=LimitsInput)
    filter: FilterInput = Field(default_factory=FilterInput)
    logging: LoggingInput = Field(default_factory=LoggingInput)
    groups: list[Group] | None = None
    inventory_file: Nonblank | None = None
    switch_templates: dict[Label, SwitchTemplateInput] = Field(default_factory=dict)

    @model_validator(mode="after")
    def inventory_source(self) -> "ConfigInput":
        """Select exactly one source; explicit null is never omission."""
        present = self.model_fields_set & {"groups", "inventory_file"}
        if len(present) != 1 or getattr(self, next(iter(present))) is None:
            raise ValueError("one inventory source required")
        return self


class InventoryInput(InputModel):
    """Only groups are accepted in the split inventory."""

    groups: list[Group]


def resolve_path(
    value: str | Path, base: Path, location: tuple[str | int, ...],
    code: str = "CONFIG_SCHEMA_INVALID", *, follow_symlinks: bool = True,
) -> Path:
    """Anchor paths; optionally preserve a link for file-presence checks."""
    try:
        text = str(value)
        windows = PureWindowsPath(text)
        if (
            not text or "\x00" in text
            or (os.name == "nt" and (
                (windows.drive and not windows.is_absolute())
                or (windows.root and not windows.drive)))
            or (os.name != "nt" and windows.drive)
        ):
            raise ValueError("ambiguous path")
        path = Path(text)
        path = path if path.is_absolute() else base / path
        return path.resolve() if follow_symlinks else path
    except (OSError, ValueError, RuntimeError):
        raise StartupError(code, location) from None


def _read_file(path: Path, code: str, location: tuple = ()) -> bytes:
    """Read a regular file, suppressing all filesystem exception details."""
    try:
        if not path.is_file():
            raise OSError("regular file required")
        return path.read_bytes()
    except (OSError, ValueError):
        raise StartupError(code, location) from None


def _environment(environ: Mapping[str, str]) -> dict[str, str]:
    """Copy Windows environment names case-insensitively, never values."""
    return {key.upper(): value for key, value in environ.items()}


def load_environment(
    env_file: Path, *, explicit: bool, environ: Mapping[str, str],
) -> Mapping[str, str]:
    """Read only the selected dotenv; do not interpolate or change globals."""
    environment: dict[str, str] = {}
    try:
        try:
            env_file.stat()
        except FileNotFoundError:
            if explicit or env_file.is_symlink():
                raise StartupError("ENV_FILE_INVALID") from None
            return _environment(environ)
        text = _read_file(env_file, "ENV_FILE_INVALID").decode("utf-8")
        for binding in parse_stream(io.StringIO(text)):
            if binding.error or (
                binding.key is not None and binding.value is None
            ):
                raise StartupError("ENV_FILE_INVALID")
            if binding.key is not None:
                if (
                    not binding.key or "\x00" in binding.key
                    or "=" in binding.key
                ):
                    raise StartupError("ENV_FILE_INVALID")
                environment[binding.key.upper()] = binding.value
    except (OSError, UnicodeError, ValueError):
        raise StartupError("ENV_FILE_INVALID") from None
    environment.update(_environment(environ))
    return environment


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate object keys before a dict can discard them."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise StartupError("CONFIG_DUPLICATE_KEY")
        result[key] = value
    return result


def _bad_constant(value: str) -> Any:
    """Reject nonstandard JSON numeric constants."""
    raise StartupError("CONFIG_JSON_INVALID")


def _finite_float(value: str) -> float:
    """Reject JSON exponent overflow as well as explicit Infinity."""
    result = float(value)
    if not math.isfinite(result):
        raise StartupError("CONFIG_JSON_INVALID")
    return result


def _decode_input(raw: bytes) -> Any:
    """Decode strict JSON once, preserving duplicate-key rejection."""
    try:
        data = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_pairs,
            parse_constant=_bad_constant, parse_float=_finite_float,
        )
    except (UnicodeError, ValueError, RecursionError):
        raise StartupError("CONFIG_JSON_INVALID") from None
    return data


def _reject_removed_fields(data: object) -> None:
    """Reject retired keys by presence, without inspecting their values."""
    if type(data) is dict and type(data.get("limits")) is dict:
        for field in ("transfer_timeout_s", "idle_connection_s",
                      "max_concurrent_operations", "max_operations_per_node"):
            if field in data["limits"]:
                raise StartupError("CONFIG_FIELD_REMOVED", ("limits", field))


def _validate_input(model: type[InputModel], data: Any) -> Any:
    """Convert strict validation failures to restricted field locations."""
    try:
        return model.model_validate(data)
    except ValidationError as error:
        first = error.errors(
            include_input=False, include_context=False, include_url=False,
        )[0]
        location = first["loc"]
        code = (
            "SECRET_SOURCE_INVALID"
            if "password" in location or "passphrase" in location
            else "CONFIG_SCHEMA_INVALID"
        )
        raise StartupError(code, location) from None


def _secret(
    spec: SecretSpec | None, environment: Mapping[str, str], location: tuple,
) -> str | None:
    """Resolve a validated whole secret source against one environment copy."""
    if spec is None:
        return None
    if spec.value is not None:
        return spec.value.get_secret_value()
    value = environment.get(spec.env.upper())
    if value is None or value == "":
        raise StartupError("SECRET_REFERENCE_MISSING", location)
    return value


def _explicit(model, environment, location, secrets):
    """Resolve declared secrets and retain source class for switch checks."""
    result = {}
    for name in model.model_fields_set - {"name"}:
        value = getattr(model, name)
        if name in ("password", "passphrase", "enable_password"):
            source = value.env is not None if value is not None else False
            value = _secret(value, environment, (*location, name))
            if value is not None: secrets.add(value)
            result[f"_{name}_env"] = source
        elif name == "private_key" and value:
            secrets.add(value)
        result[name] = value
    return result


def _encoding(value: str, location: tuple) -> None:
    """Check a registered bytes-to-text incremental codec without IO."""
    try:
        codec = codecs.lookup(value)
        if not codec._is_text_encoding or codec.incrementaldecoder is None:
            raise ValueError("text decoder required")
        decoder = codec.incrementaldecoder(errors="replace")
        if not isinstance(decoder.decode(b"", final=False), str):
            raise ValueError("text decoder required")
    except (LookupError, ValueError, TypeError, AttributeError):
        raise StartupError("ENCODING_INVALID", location) from None


def _patterns(patterns: list[str], location: tuple) -> None:
    """Validate all regex sources, including an inactive filter list."""
    for index, pattern in enumerate(patterns):
        try:
            re.compile(pattern)
        except (re.error, OverflowError, RecursionError):
            raise StartupError("REGEX_INVALID", (*location, index)) from None



def _node(name, group, values, base, location, template):
    switch = values["os_type"] in {"ios", "vrp"}
    if switch:
        profile = values["ssh_profile"] or "standard"
        if values["password"] is None or values["template"] not in template or template[values["template"]].os_type != values["os_type"]:
            raise StartupError("CREDENTIALS_INVALID" if values["password"] is None else "CONFIG_SCHEMA_INVALID", location)
        if values["enable_password"] is not None and values["os_type"] != "ios": raise StartupError("CONFIG_SCHEMA_INVALID", (*location, "enable_password"))
        if profile != "standard" and not values["host_key_sha256"]: raise StartupError("CONFIG_SCHEMA_INVALID", (*location, "host_key_sha256"))
        if values["host_key_sha256"] is not None:
            try:
                encoded = values["host_key_sha256"].removeprefix("SHA256:")
                decoded = base64.b64decode(encoded + "=" * (-len(encoded) % 4), validate=True)
                if not values["host_key_sha256"].startswith("SHA256:") or "=" in encoded or len(decoded) != 32 or base64.b64encode(decoded).decode().rstrip("=") != encoded: raise ValueError
            except (ValueError, TypeError): raise StartupError("CONFIG_SCHEMA_INVALID", (*location, "host_key_sha256")) from None
        _encoding(values["encoding"], (*location, "encoding"))
        return ResolvedNode(name, group, values["host"], values["port"], values["username"], tuple(values["tags"]), values["description"], values["os_type"], values["encoding"], values["password"], None, None, None, template[values["template"]], profile, values["host_key_sha256"], values["enable_password"])
    if any(values.get(key) is not None for key in ("template", "ssh_profile", "host_key_sha256", "enable_password")): raise StartupError("CONFIG_SCHEMA_INVALID", location)
    if not values.get("host") or not values.get("username") or (values["password"] is None and values["private_key"] is None): raise StartupError("CREDENTIALS_INVALID", location)
    if values["passphrase"] is not None and values["private_key"] is None: raise StartupError("CREDENTIALS_INVALID", location)
    key_path = key_bytes = None
    if values["private_key"] is not None:
        key_path = resolve_path(values["private_key"], base, (*location, "private_key"), "KEY_LOAD_FAILED")
        key_bytes = _read_file(key_path, "KEY_LOAD_FAILED", (*location, "private_key"))
        try: asyncssh.import_private_key(key_bytes, values["passphrase"])
        except (ValueError, TypeError, asyncssh.KeyImportError): raise StartupError("KEY_LOAD_FAILED", (*location, "private_key")) from None
    _encoding(values["encoding"], (*location, "encoding"))
    return ResolvedNode(name, group, values["host"], values["port"], values["username"], tuple(values["tags"]), values["description"], values["os_type"], values["encoding"], values["password"], key_path, values["passphrase"], key_bytes)


def _compile_templates(inputs):
    table = {}
    for name, spec in inputs.items():
        profile = spec.cli_profile or spec.os_type
        if spec.cli_profile and spec.cli_profile != spec.os_type and not (spec.os_type == "vrp" and spec.cli_profile == "comware"):
            raise StartupError("CONFIG_SCHEMA_INVALID", ("switch_templates", name, "cli_profile"))
        for index, rule in enumerate(spec.whitelist):
            try:
                from .policy import validate_switch_rule
                validate_switch_rule(spec.os_type, rule)
            except ValueError:
                raise StartupError("CONFIG_SCHEMA_INVALID", ("switch_templates", name, "whitelist", index)) from None
        table[name] = SwitchTemplate(name, spec.os_type, profile, tuple(spec.whitelist))
    return MappingProxyType(table)


def parse_inventory(raw, source, environment, switch_templates=None):
    """Validate an inventory against startup-frozen switch templates."""
    data = _decode_input(raw)
    if source.mode == "legacy":
        _reject_removed_fields(data)
        allowed = {"http", "state", "limits", "filter", "logging", "groups", "switch_templates"}
        if type(data) is not dict or set(data) - allowed: raise StartupError("CONFIG_SCHEMA_INVALID")
        data = {"groups": data["groups"]} if "groups" in data else {}
    config = _validate_input(InventoryInput, data)
    environment = _environment(environment)
    template = switch_templates or {}
    nodes, group_names, secrets = [], [], set()
    groups_seen, nodes_seen = set(), set()
    for gi, group in enumerate(config.groups):
        group_names.append(group.name)
        if group.name in groups_seen: raise StartupError("CONFIG_NAME_DUPLICATE", ("groups", gi, "name"))
        groups_seen.add(group.name)
        if {"ssh_profile", "host_key_sha256"} & group.defaults.model_fields_set:
            raise StartupError("CONFIG_SCHEMA_INVALID", ("groups", gi, "defaults"))
        defaults = _explicit(group.defaults, environment, ("groups", gi, "defaults"), secrets)
        for ni, node in enumerate(group.nodes):
            loc = ("groups", gi, "nodes", ni)
            if node.name in nodes_seen: raise StartupError("CONFIG_NAME_DUPLICATE", (*loc, "name"))
            nodes_seen.add(node.name)
            values = dict(port=22, password=None, private_key=None, passphrase=None, tags=(), description="", os_type=None, encoding="utf-8", template=None, ssh_profile=None, host_key_sha256=None, enable_password=None, _password_env=False, _enable_password_env=False)
            values.update(defaults)
            values.update(_explicit(node, environment, loc, secrets))
            if values["os_type"] in {"ios", "vrp"} and not values["_password_env"]:
                raise StartupError("SECRET_SOURCE_INVALID", (*loc, "password"))
            if values["enable_password"] is not None and not values["_enable_password_env"]:
                raise StartupError("SECRET_SOURCE_INVALID", (*loc, "enable_password"))
            resolved = _node(node.name, group.name, values, source.base_dir, loc, template)
            nodes.append(resolved)
            if resolved.private_key is not None:
                secrets.update((str(resolved.private_key), resolved.private_key.as_posix()))
            if resolved.private_key_bytes is not None:
                try: text = resolved.private_key_bytes.decode("utf-8")
                except UnicodeError: text = None
                if text is not None:
                    secrets.add(text)
                    secrets.update(line for line in text.splitlines() if line and not line.startswith("-----"))
            if resolved.host_key_sha256: secrets.add(resolved.host_key_sha256)
    return InventoryCandidate(tuple(nodes), tuple(group_names), tuple(sorted(secrets, key=lambda s: (-len(s), s))))


def load_config(config_path, environ):
    """Return a startup envelope and an independent inventory bootstrap."""
    environment = MappingProxyType(_environment(environ))
    token = environment.get("SSH_MCP_BEARER_TOKEN")
    if token is None or not token.strip(): raise StartupError("TOKEN_MISSING", ("token",))
    path = resolve_path(config_path, Path.cwd(), ("config",))
    raw = _read_file(path, "CONFIG_READ_FAILED")
    data = _decode_input(raw)
    _reject_removed_fields(data)
    config = _validate_input(ConfigInput, data)
    base = path.parent
    if config.inventory_file is not None:
        inventory_path = resolve_path(config.inventory_file, base, ("inventory_file",), follow_symlinks=False)
        source = InventorySource(inventory_path, inventory_path.parent, "split")
        raw = _read_file(inventory_path, "CONFIG_READ_FAILED", ("inventory_file",))
    else:
        source = InventorySource(path, base, "legacy")
    templates = _compile_templates(config.switch_templates)
    candidate = parse_inventory(raw, source, environment, templates)
    secrets = set(candidate.known_secrets) | {token}
    _patterns(config.filter.blacklist, ("filter", "blacklist"))
    _patterns(config.filter.whitelist, ("filter", "whitelist"))
    _patterns(config.logging.redact_patterns, ("logging", "redact_patterns"))
    return ConfigSnapshot(
        HTTPConfig(config.http.host, config.http.port, tuple(config.http.allowed_origins)),
        StateConfig(resolve_path(config.state.known_hosts, base, ("state", "known_hosts"))),
        Limits(**config.limits.model_dump()),
        FilterPolicy(config.filter.mode, tuple(config.filter.blacklist), tuple(config.filter.whitelist)),
        LoggingConfig(resolve_path(config.logging.path, base, ("logging", "path"), follow_symlinks=config.logging.destination != "console"), config.logging.max_bytes, config.logging.backup_count, tuple(config.logging.redact_patterns), destination=config.logging.destination),
        candidate.nodes, token, tuple(sorted(secrets, key=lambda s: (-len(s), s))),
        InventoryBootstrap(source, environment, candidate.group_names, candidate.known_secrets, hashlib.sha256(raw).digest(), templates),
    )

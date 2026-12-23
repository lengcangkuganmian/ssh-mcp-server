"""Compiled command policy operating on unmodified command strings."""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .errors import StartupError
from .models import FilterPolicy

if TYPE_CHECKING:
    from .models import SwitchTemplate


_SWITCH_PREFIX = {"ios": "show", "vrp": "display"}
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9*][A-Za-z0-9._:/*-]*\Z", re.ASCII)
_INTERFACE_SUFFIX = re.compile(r"[0-9]+(?:/[0-9]+){0,3}\Z", re.ASCII)


def _invalid_switch_rule() -> ValueError:
    """Return a stable error that never discloses the rejected rule."""
    return ValueError("invalid switch rule")


def _tokens(value: object) -> list[str] | None:
    if type(value) is not str or not value or value != value.strip():
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F or ord(char) > 0x7F for char in value):
        return None
    parts = value.split(" ")
    if any(not part or _SAFE_TOKEN.fullmatch(part) is None for part in parts):
        return None
    return parts


def _is_interface_token(token: str) -> bool:
    return token.startswith("GigabitEthernet") and bool(
        _INTERFACE_SUFFIX.fullmatch(token[len("GigabitEthernet"):])
    )


def _valid_query_tokens(parts: list[str]) -> bool:
    """Keep query words lowercase, except the documented interface spelling."""
    return all(
        _is_interface_token(token)
        if token.lower().startswith("gigabitethernet")
        else token == token.lower()
        for token in parts[1:]
    )


def validate_switch_rule(os_type: str, rule: str) -> None:
    """Validate a literal query or a safe, case-sensitive wildcard rule."""
    if type(os_type) is not str or os_type not in _SWITCH_PREFIX:
        raise _invalid_switch_rule()
    parts = _tokens(rule)
    if parts is None or len(parts) < 2 or parts[0] != _SWITCH_PREFIX[os_type]:
        raise _invalid_switch_rule()
    if "*" not in rule and not _valid_query_tokens(parts):
        raise _invalid_switch_rule()


def _valid_switch_command(os_type: str, command: object) -> bool:
    if type(os_type) is not str or os_type not in _SWITCH_PREFIX:
        return False
    parts = _tokens(command)
    if parts is None or len(parts) < 2 or parts[0] != _SWITCH_PREFIX[os_type]:
        return False
    return "*" not in command


def _matches_token(token: str, pattern: str) -> bool:
    """Match literal chunks in order, without regex or wildcard backtracking."""
    if "*" not in pattern:
        return token == pattern
    head, *middle, tail = pattern.split("*")
    if not token.startswith(head) or not token.endswith(tail):
        return False
    start, end = len(head), len(token) - len(tail)
    if start > end:
        return False
    for chunk in middle:
        position = token.find(chunk, start, end)
        if position < 0:
            return False
        start = position + len(chunk)
    return True


def _matches_switch_rule(os_type: str, command: str, rule: str) -> bool:
    if "*" not in rule:
        return command == rule
    command_parts = command.split(" ")
    prefix = _SWITCH_PREFIX[os_type]
    if rule == f"{prefix} vlan id *":
        if len(command_parts) != 4 or command_parts[:3] != [prefix, "vlan", "id"]:
            return False
        try:
            vlan = int(command_parts[3], 10)
        except ValueError:
            return False
        return 1 <= vlan <= 4094 and command_parts[3].isascii() and command_parts[3].isdigit()
    if rule == f"{prefix} interfaces GigabitEthernet*":
        if (len(command_parts) != 3 or command_parts[:2] != [prefix, "interfaces"]
                or not command_parts[2].startswith("GigabitEthernet")):
            return False
        suffix = command_parts[2][len("GigabitEthernet"):]
        if not _INTERFACE_SUFFIX.fullmatch(suffix):
            return False
        return all(int(part) <= 9999 for part in suffix.split("/"))
    rule_parts = rule.split(" ")
    if rule_parts[-1] == "*":
        # Only a final standalone star may consume zero or more whole tokens.
        rule_parts = rule_parts[:-1]
        if len(command_parts) < len(rule_parts):
            return False
    elif len(command_parts) != len(rule_parts):
        return False
    return all(_matches_token(token, pattern)
               for token, pattern in zip(command_parts, rule_parts))


@dataclass(frozen=True, slots=True)
class CompiledCommandPolicy:
    mode: str
    blacklist: tuple[re.Pattern[str], ...]
    whitelist: tuple[re.Pattern[str], ...]

    @classmethod
    def from_config(cls, policy: FilterPolicy) -> "CompiledCommandPolicy":
        try:
            return cls(policy.mode, tuple(map(re.compile, policy.blacklist)),
                       tuple(map(re.compile, policy.whitelist)))
        except (re.error, OverflowError, RecursionError):
            raise StartupError("REGEX_INVALID") from None

    def allows(self, command: str) -> bool:
        if self.mode == "blacklist":
            return not any(rule.search(command) for rule in self.blacklist)
        return any(rule.fullmatch(command) for rule in self.whitelist)

    def allows_switch(self, command: str, template: "SwitchTemplate") -> bool:
        """Apply the original policy and a fixed, safe switch template intersection."""
        try:
            os_type = template.os_type
            rules = template.whitelist
        except AttributeError:
            return False
        if not _valid_switch_command(os_type, command) or not self.allows(command):
            return False
        try:
            if type(rules) is not tuple:
                return False
            for rule in rules:
                validate_switch_rule(os_type, rule)
        except (TypeError, ValueError):
            return False
        return any(_matches_switch_rule(os_type, command, rule) for rule in rules)

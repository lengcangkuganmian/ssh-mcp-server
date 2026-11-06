"""Compiled command policy operating on unmodified command strings."""

import re
from dataclasses import dataclass

from .errors import StartupError
from .models import FilterPolicy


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

"""Switch command policy boundaries and the legacy policy contract."""

from dataclasses import dataclass

import pytest

from ssh_mcp_server.models import FilterPolicy
from ssh_mcp_server.policy import CompiledCommandPolicy, validate_switch_rule


@dataclass(frozen=True, slots=True)
class TemplateFixture:
    name: str
    os_type: str
    cli_profile: str
    whitelist: tuple[str, ...]


def template(os_type: str = "ios", *rules: str) -> TemplateFixture:
    return TemplateFixture("test", os_type, os_type, rules)


def policy(mode: str = "blacklist", blacklist: tuple[str, ...] = (),
           whitelist: tuple[str, ...] = ()) -> CompiledCommandPolicy:
    return CompiledCommandPolicy.from_config(FilterPolicy(mode, blacklist, whitelist))


@pytest.mark.parametrize("os_type,rule", [
    ("ios", "show version"),
    ("ios", "show running-config"),
    ("ios", "show vlan id *"),
    ("ios", "show interfaces GigabitEthernet*"),
    ("vrp", "display version"),
    ("vrp", "display vlan id *"),
    ("vrp", "display interfaces GigabitEthernet*"),
])
def test_validate_switch_rule_accepts_literals_and_documented_patterns(os_type, rule):
    assert validate_switch_rule(os_type, rule) is None


@pytest.mark.parametrize("os_type,rule", [
    ("linux", "show version"),
    ("ios", "SHOW version"),
    ("ios", "show"),
    ("ios", "show  version"),
    ("ios", "show version\nshow vlan"),
    ("ios", "show vlan * id"),
    ("ios", "show foo*"),
    ("ios", "show interfaces GigabitEthernet*/1"),
    ("ios", "show interfaces gigabitethernet1/0/24"),
    ("ios", "show version | include x"),
    ("ios", "show running-config > file"),
    ("ios", "configure terminal"),
    ("ios", "show version; reboot"),
    ("ios", "show Version"),
])
def test_validate_switch_rule_rejects_unsafe_or_transformed_rules(os_type, rule):
    with pytest.raises(ValueError) as error:
        validate_switch_rule(os_type, rule)
    assert rule not in str(error.value)


@pytest.mark.parametrize("command,allowed", [
    ("show version", True),
    ("show running-config", True),
    ("show vlan id 1", True),
    ("show vlan id 4094", True),
    ("show vlan id 0", False),
    ("show vlan id 4095", False),
    ("show vlan id 1.0", False),
    ("show vlan id *", False),
    ("show interfaces GigabitEthernet1", True),
    ("show interfaces GigabitEthernet1/0/24", True),
    ("show interfaces GigabitEthernet1/0/24/3/2", False),
    ("show interfaces GigabitEthernet1/x/24", False),
    ("show interfaces gigabitethernet1/0/24", False),
    ("show interfaces GigabitEthernet*", False),
    ("show version | include x", False),
    ("show  version", False),
    ("show version\n", False),
])
def test_allows_switch_matches_safe_literals_and_numeric_patterns(command, allowed):
    command_policy = policy()
    assert command_policy.allows_switch(
        command, template("ios", "show version", "show running-config", "show vlan id *",
                          "show interfaces GigabitEthernet*")
    ) is allowed


def test_allows_switch_requires_global_and_template_intersection():
    command_policy = policy("whitelist", whitelist=("show version", "show vlan id 10"))
    assert command_policy.allows_switch("show version", template("ios", "show version"))
    assert not command_policy.allows_switch("show vlan id 10", template("ios", "show version"))
    assert not command_policy.allows_switch("show running-config", template("ios", "show running-config"))

    blocked = policy("blacklist", blacklist=("vlan",))
    assert not blocked.allows_switch("show vlan id 10", template("ios", "show vlan id *"))
    assert blocked.allows_switch("show version", template("ios", "show version"))


def test_allows_switch_rejects_invalid_template_rules_and_dangerous_literals():
    command_policy = policy()
    assert not command_policy.allows_switch("show version", template("ios", "show version | include x"))
    assert not command_policy.allows_switch("show version", template("ios", "show *"))
    assert not command_policy.allows_switch("show version", template("vrp", "show version"))
    assert not command_policy.allows_switch("show version", template("ios", "show version", "bad"))


def test_allows_preserves_server_regex_semantics():
    assert policy("blacklist", ("bad",)).allows("ok\nbad") is False
    assert policy("blacklist", ("^bad$",)).allows(" bad ") is True
    assert policy("whitelist", whitelist=(r"(?s)echo.*",)).allows("echo x\nnext") is True
    assert policy("whitelist", whitelist=("echo",)).allows(" echo") is False

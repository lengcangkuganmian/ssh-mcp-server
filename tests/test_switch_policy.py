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
    ("ios", "show interfaces GigabitEthernet*/1"),
    ("ios", "show *"),
    ("ios", "show vlan * id"),
    ("ios", "show foo*"),
    ("ios", "show a**b*c* * end*"),
    ("ios", "show interface Eth-Trunk*"),
    ("vrp", "display version"),
    ("vrp", "display vlan id *"),
    ("vrp", "display interfaces GigabitEthernet*"),
    ("vrp", "display *"),
    *[("vrp", f"display {word} *")
      for word in ("vlan", "interface", "ip", "arp", "mac-address", "stp", "eth-trunk")],
])
def test_validate_switch_rule_accepts_literals_and_wildcards(os_type, rule):
    assert validate_switch_rule(os_type, rule) is None


@pytest.mark.parametrize("os_type,rule", [
    ("linux", "show version"),
    ("ios", "SHOW version"),
    ("ios", "show"),
    ("ios", "sho* version"),
    ("ios", "*show version"),
    ("ios", "display *"),
    ("vrp", "show *"),
    ("vrp", "Display *"),
    ("vrp", "dis* vlan *"),
    ("ios", "show  version"),
    ("ios", "show version\nshow vlan"),
    ("ios", "show interfaces gigabitethernet1/0/24"),
    ("ios", "show interface Eth-Trunk1"),
    ("ios", "show version | include x"),
    ("ios", "show running-config > file"),
    ("ios", "configure terminal"),
    ("ios", "show version; reboot"),
    ("ios", "show Version"),
    ("ios", "show .*?"),
    ("ios", "show [a-z]*"),
    ("ios", "show (version)*"),
    ("ios", "show version* $"),
    ("ios", "show *\t"),
    ("vrp", "display 接口*"),
])
def test_validate_switch_rule_rejects_unsafe_or_transformed_rules(os_type, rule):
    with pytest.raises(ValueError) as error:
        validate_switch_rule(os_type, rule)
    assert rule not in str(error.value)


@pytest.mark.parametrize("os_type,prefix", [("ios", "show"), ("vrp", "display")])
@pytest.mark.parametrize("query,allowed", [
    ("version", True),
    ("running-config", True),
    ("vlan id 1", True),
    ("vlan id 4094", True),
    ("vlan id 0001", True),
    ("vlan id", False),
    ("vlan id 1 extra", False),
    ("vlan id 0", False),
    ("vlan id 4095", False),
    ("vlan id 1.0", False),
    ("vlan id *", False),
    ("interfaces GigabitEthernet1", True),
    ("interfaces GigabitEthernet1/0/24", True),
    ("interfaces GigabitEthernet9999/0/24/3", True),
    ("interfaces GigabitEthernet10000", False),
    ("interfaces GigabitEthernet", False),
    ("interfaces GigabitEthernet1/0/24 extra", False),
    ("interfaces GigabitEthernet1/0/24/3/2", False),
    ("interfaces GigabitEthernet1/x/24", False),
    ("interfaces gigabitethernet1/0/24", False),
    ("interfaces XXXXXXXXXXXXXXX1/0/24", False),
    ("interfaces GigabitEthernet*", False),
    ("version | include x", False),
    (" version", False),
    ("Version", False),
    ("version\n", False),
])
def test_allows_switch_preserves_literals_and_numeric_patterns(os_type, prefix, query, allowed):
    assert policy().allows_switch(
        f"{prefix} {query}", template(os_type, f"{prefix} version", f"{prefix} running-config",
                                    f"{prefix} vlan id *", f"{prefix} interfaces GigabitEthernet*")
    ) is allowed


@pytest.mark.parametrize("rule,command,allowed", [
    ("show *", "show version", True),
    ("show *", "show arbitrary SubCommand Eth-Trunk1", True),
    ("show *", "show", False),
    ("show *", "Show version", False),
    ("show *", "display version", False),
    ("show interface *", "show interface", True),
    ("show interface *", "show interface Eth-Trunk1", True),
    ("show interface *", "show interface GigabitEthernet0/0/1 detail", True),
    ("show interface *", "show interface TenGigabitEthernet1/0/1", True),
    ("show interface *", "show interface Vlanif100", True),
    ("show interface *", "show interfaces", False),
    ("show interface *", "show interfaceXYZ", False),
    ("show interface *", "show Interface Eth-Trunk1", False),
    ("show interface * brief", "show interface Eth-Trunk1 brief", True),
    ("show interface * brief", "show interface brief", False),
    ("show interface * brief", "show interface Eth-Trunk1 detail brief", False),
    ("show interface * brief", "show interface Eth-Trunk1 brief extra", False),
    ("show interface ** brief", "show interface Eth-Trunk1 brief", True),
    ("show interface ** brief", "show interface brief", False),
    ("show interface **", "show interface", False),
    ("show interface **", "show interface Eth-Trunk1", True),
    ("show interface **", "show interface Eth-Trunk1 detail", False),
    ("show interface Eth*1", "show interface Eth1", True),
    ("show interface Eth*1", "show interface Eth-Trunk1", True),
    ("show interface Eth*1", "show interface Eth-Trunk11", True),
    ("show interface Eth*1", "show interface eth-Trunk1", False),
    ("show interface Eth*1", "show interface Eth-Trunk1 extra", False),
    ("show interface Eth*1", "show interface Eth Trunk1", False),
    ("show interface *0/0/*", "show interface GigabitEthernet0/0/1", True),
    ("show ab*bc", "show abc", False),
    ("show ab*bc", "show abbc", True),
    ("show a*b*c", "show abbbc", True),
    ("show a*b*c", "show acb", False),
    ("show a**b***c*", "show abc", True),
    ("show a**b***c*", "show a1b2c3", True),
    ("show a**b***c*", "show a1b2c3 extra", False),
    ("show v* * brief", "show vlan 10 brief", True),
    ("show v* * brief", "show vlan brief", False),
    ("show v* * *", "show vlan 10", True),
    ("show v* * *", "show vlan", False),
    ("show v* * *", "show vlan 10 20 30", True),
    ("show vlan.*", "show vlan.10", True),
    ("show vlan.*", "show vlanX10", False),
    ("show Version*", "show Version", True),
    ("show Version*", "show version", False),
])
def test_generic_wildcard_token_and_line_boundaries(rule, command, allowed):
    assert policy().allows_switch(command, template("ios", rule)) is allowed


@pytest.mark.parametrize("word,arguments", [
    ("vlan", "100"),
    ("interface", "Eth-Trunk1"),
    ("interface", "GigabitEthernet0/0/1"),
    ("ip", "interface brief"),
    ("arp", "all"),
    ("mac-address", "dynamic"),
    ("stp", "brief"),
    ("eth-trunk", "1"),
])
def test_display_screenshot_rules_match_with_and_without_arguments(word, arguments):
    switch = template("vrp", f"display {word} *")
    assert policy().allows_switch(f"display {word}", switch)
    assert policy().allows_switch(f"display {word} {arguments}", switch)
    assert not policy().allows_switch(f"display {word}XYZ", switch)


@pytest.mark.parametrize("suffix", [
    "version | include x", "version||reboot", "version;reboot", "version && reboot",
    "version & reboot", "version > file", "version >> file", "version < file",
    "$(reboot)", "`reboot`", "version\\nreboot", "version#comment", '"version"',
    "version\nreboot", "version\rreboot", "version\x00", "version\x1b[0m", "version\x7f",
    "version\tbrief", "version\u0085brief", "版本", "version *", "inter*face",
    " version", "version ", "version  brief", "_private", "/file", "-option",
])
@pytest.mark.parametrize("os_type,prefix", [("ios", "show"), ("vrp", "display")])
def test_broad_wildcard_still_rejects_dangerous_commands(os_type, prefix, suffix):
    assert not policy().allows_switch(f"{prefix} {suffix}", template(os_type, f"{prefix} *"))


def test_many_stars_and_repeated_chunks_do_not_require_backtracking():
    command_policy = policy()
    command = "show " + "a" * 256 + "bc"
    assert command_policy.allows_switch(command, template("ios", "show " + "*a" * 64 + "*bc"))
    assert not command_policy.allows_switch(command, template("ios", "show " + "*a" * 64 + "*b*c*d*"))


def test_allows_switch_requires_global_and_template_intersection():
    command_policy = policy("whitelist", whitelist=(r"show (version|interface Eth-Trunk[0-9]+)",))
    assert command_policy.allows_switch("show version", template("ios", "show *"))
    assert command_policy.allows_switch("show interface Eth-Trunk1", template("ios", "show interface *"))
    assert not command_policy.allows_switch("show interface Eth-Trunk1", template("ios", "show version"))
    assert not command_policy.allows_switch("show interface GigabitEthernet0/0/1", template("ios", "show *"))
    assert not command_policy.allows_switch("show version extra", template("ios", "show *"))

    blocked = policy("blacklist", blacklist=("vlan", "Eth-Trunk1$"))
    assert not blocked.allows_switch("show vlan id 10", template("ios", "show *"))
    assert not blocked.allows_switch("show interface Eth-Trunk1", template("ios", "show interface *"))
    assert blocked.allows_switch("show version", template("ios", "show *"))


def test_allows_switch_rejects_invalid_template_rules_and_dangerous_literals():
    command_policy = policy()
    assert not command_policy.allows_switch("show version", template("ios", "show version | include x"))
    assert not command_policy.allows_switch("show version", template("ios", "sho* *"))
    assert not command_policy.allows_switch("show version", template("vrp", "show version"))
    assert not command_policy.allows_switch("show version", template("ios", "show *", "bad"))
    assert not command_policy.allows_switch("show interface Eth-Trunk1", template("ios", "show interface Eth-Trunk1"))


def test_allows_preserves_server_regex_semantics():
    assert policy("blacklist", ("bad",)).allows("ok\nbad") is False
    assert policy("blacklist", ("^bad$",)).allows(" bad ") is True
    assert policy("whitelist", whitelist=(r"(?s)echo.*",)).allows("echo x\nnext") is True
    assert policy("whitelist", whitelist=("echo",)).allows(" echo") is False

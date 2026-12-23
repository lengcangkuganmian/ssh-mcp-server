"""Task 1 switch configuration contracts."""

import base64

import pytest

from ssh_mcp_server.errors import StartupError
from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.models import ListNodesInput



def switch_document(*, password=None, os_type="ios", template="ios-basic"):
    return {
        "switch_templates": {
            "ios-basic": {"os_type": "ios", "whitelist": ["show version"]},
            "vrp-basic": {"os_type": "vrp", "whitelist": ["display version"]},
            "h3c": {"os_type": "vrp", "cli_profile": "comware", "whitelist": ["display version"]},
        },
        "groups": [{
            "name": "switches",
            "defaults": {
                "host": "switch.example.invalid", "username": "TEST_ONLY_SWITCH_USER",
                "password": password or {"env": "TEST_ONLY_SWITCH_PASSWORD"},
                "os_type": os_type, "template": template,
            },
            "nodes": [{"name": "edge"}],
        }],
    }


def test_switch_template_inheritance_and_profiles(load, environment):
    environment["TEST_ONLY_SWITCH_PASSWORD"] = "TEST_ONLY_SWITCH_SECRET"
    snapshot = load(switch_document(), environment)
    node = snapshot.nodes[0]
    assert node.os_type == "ios"
    assert node.template.name == "ios-basic"
    assert node.template.cli_profile == "ios"
    assert "TEST_ONLY_SWITCH_SECRET" in snapshot.known_secrets
    assert "TEST_ONLY_SWITCH_SECRET" not in repr(node)

    changed = switch_document(os_type="vrp", template="h3c")
    node = load(changed, environment).nodes[0]
    assert node.template.cli_profile == "comware"


def test_switch_password_must_be_environment_reference(load):
    with pytest.raises(StartupError, match="SECRET_SOURCE_INVALID"):
        load(switch_document(password={"value": "TEST_ONLY_SWITCH_VALUE"}))


@pytest.mark.parametrize("os_type,template,profile", [
    (os_type, template, profile)
    for os_type, template in (("ios", "ios-basic"), ("vrp", "vrp-basic"), ("vrp", "h3c"))
    for profile in (("standard", "legacy-ctr", "legacy-cbc", "legacy-kex")
                    if os_type == "ios" else ("standard", "legacy-ctr", "legacy-cbc"))
])
def test_switch_ssh_profile_allows_first_use_and_validates_explicit_fingerprint(
    load, environment, os_type, template, profile,
):
    environment["TEST_ONLY_SWITCH_PASSWORD"] = "TEST_ONLY_SWITCH_SECRET"
    document = switch_document(os_type=os_type, template=template)
    entry = document["groups"][0]["nodes"][0]
    entry["ssh_profile"] = profile
    node = load(document, environment).nodes[0]
    assert node.ssh_profile == profile and node.host_key_sha256 is None

    fingerprint = "SHA256:" + base64.b64encode(b"x" * 32).decode().rstrip("=")
    entry["host_key_sha256"] = fingerprint
    assert load(document, environment).nodes[0].host_key_sha256 == fingerprint

    for invalid in (fingerprint + "=", fingerprint.removeprefix("SHA256:"),
                    "SHA256:" + "A" * 42, "SHA256:" + "A" * 42 + "B", ""):
        entry["host_key_sha256"] = invalid
        with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
            load(document, environment)


def test_switch_enable_password_is_ios_env_only_and_null_cancels(load, environment):
    environment.update({
        "TEST_ONLY_SWITCH_PASSWORD": "TEST_ONLY_SWITCH_SECRET",
        "TEST_ONLY_ENABLE": "TEST_ONLY_ENABLE_SECRET",
    })
    document = switch_document()
    document["groups"][0]["defaults"]["enable_password"] = {"env": "TEST_ONLY_ENABLE"}
    snapshot = load(document, environment)
    assert snapshot.nodes[0].enable_password == "TEST_ONLY_ENABLE_SECRET"
    assert "TEST_ONLY_ENABLE_SECRET" in snapshot.known_secrets

    document["groups"][0]["nodes"][0]["enable_password"] = None
    assert load(document, environment).nodes[0].enable_password is None

    document["groups"][0]["defaults"]["os_type"] = "vrp"
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load(document, environment)

def test_catalog_public_projection_exposes_switch_os_without_secrets(load, environment):
    environment["TEST_ONLY_SWITCH_PASSWORD"] = "TEST_ONLY_SWITCH_SECRET"
    ios = load(switch_document(), environment).nodes[0]
    vrp_document = switch_document(os_type="vrp", template="vrp-basic")
    vrp_document["groups"][0]["nodes"][0]["name"] = "edge-vrp"
    vrp = load(vrp_document, environment).nodes[0]

    result = Catalog((ios, vrp)).list_nodes(ListNodesInput())
    rows = {node.name: node.model_dump() for node in result.nodes}
    assert {row["os_type"] for row in rows.values()} == {"ios", "vrp"}
    assert all(set(row) == {"name", "group", "tags", "description", "os_type"} for row in rows.values())
    assert all("TEST_ONLY_SWITCH_SECRET" not in repr(row) for row in rows.values())
    assert all("ios-basic" not in repr(row) and "vrp-basic" not in repr(row) for row in rows.values())


@pytest.mark.parametrize("os_type,name,profile,prefix", [
    ("ios", "ios-basic", "ios", "show"),
    ("vrp", "vrp-basic", "vrp", "display"),
    ("vrp", "h3c", "comware", "display"),
])
def test_switch_config_loads_generic_wildcards(load, environment, os_type, name, profile, prefix):
    environment["TEST_ONLY_SWITCH_PASSWORD"] = "TEST_ONLY_SWITCH_SECRET"
    document = switch_document(os_type=os_type, template=name)
    rules = [f"{prefix} *", f"{prefix} interface *", f"{prefix} arbitrary* * detail**",
             f"{prefix} interface Eth*-Trunk*", f"{prefix} vlan.*"]
    if os_type == "vrp":
        rules += [f"display {word} *"
                  for word in ("vlan", "ip", "arp", "mac-address", "stp", "eth-trunk")]
    document["switch_templates"][name]["whitelist"] = rules
    switch = load(document, environment).nodes[0].template
    assert switch.os_type == os_type and switch.cli_profile == profile
    assert switch.whitelist == tuple(rules)


@pytest.mark.parametrize("rule", [
    "sho* version", "SHOW *", "display *", "show", "show *; reboot", "show * | include x",
    "show * > file", "show [a-z]*", "show *\nversion", "show  *", "show Version",
])
def test_switch_config_rejects_invalid_wildcards_at_rule_location(load, environment, rule):
    environment["TEST_ONLY_SWITCH_PASSWORD"] = "TEST_ONLY_SWITCH_SECRET"
    document = switch_document()
    document["switch_templates"]["ios-basic"]["whitelist"] = ["show version", rule]
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID") as error:
        load(document, environment)
    assert error.value.location == ("switch_templates", "<unknown>", "whitelist", 1)
    assert rule not in str(error.value)

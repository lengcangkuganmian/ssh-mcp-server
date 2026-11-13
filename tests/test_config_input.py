"""Public-loader tests for strict structure, names and field presence."""

from copy import deepcopy

import pytest

from ssh_mcp_server.config import load_config
from ssh_mcp_server.errors import StartupError


def put(data, path, value):
    """Set a test document leaf addressed by known fields/array indices."""
    target = data
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value


@pytest.mark.parametrize("path", [
    (), ("http",), ("state",), ("limits",), ("filter",), ("logging",),
    ("groups", 0), ("groups", 0, "defaults"), ("groups", 0, "nodes", 0),
    ("groups", 0, "defaults", "password"),
])
def test_unknown_fields_every_layer(document, load, path):
    for section in ("http", "state", "limits", "filter", "logging"):
        document[section] = {}
    target = document
    for part in path:
        target = target[part]
    target["TEST_ONLY_UNKNOWN_SECRET_SENTINEL"] = "hidden"
    with pytest.raises(StartupError) as error:
        load(document)
    assert error.value.code in {
        "CONFIG_SCHEMA_INVALID", "SECRET_SOURCE_INVALID",
    }
    assert "TEST_ONLY_UNKNOWN_SECRET_SENTINEL" not in str(error.value)
    assert "<unknown>" in str(error.value)


@pytest.mark.parametrize("data", [None, [], 1, "text", True, {}])
def test_root_requires_object_and_groups(load, data):
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load(data)


@pytest.mark.parametrize(
    "section", ["http", "state", "limits", "filter", "logging"],
)
@pytest.mark.parametrize("value", [None, [], "wrong", 1, True])
def test_sections_strict(load, section, value):
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load({"groups": [], section: value})


@pytest.mark.parametrize("path,value", [
    (("groups",), None), (("groups",), {}), (("groups",), "group"),
    (("groups",), [None]), (("groups", 0, "nodes"), {}),
    (("groups", 0, "nodes"), [None]),
    (("groups", 0, "defaults"), None),
    (("groups", 0, "name"), None), (("groups", 0, "name"), 1),
    (("groups", 0, "name"), " group"),
    (("groups", 0, "name"), ""),
    (("groups", 0, "name"), "a" * 129),
    (("groups", 0, "nodes", 0, "name"), None),
    (("groups", 0, "nodes", 0, "name"), "node "),
])
def test_group_node_shapes(document, load, path, value):
    put(document, path, value)
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load(document)


@pytest.mark.parametrize("field,value", [
    ("port", True), ("port", "22"), ("port", 22.0),
    ("port", 0), ("port", 65536), ("host", 1), ("host", ""),
    ("host", " \t"), ("username", False), ("username", ""),
    ("tags", "tag"), ("tags", [1]), ("tags", [None]),
    ("tags", ["a", "a"]), ("tags", [" a"]), ("tags", [""]),
    ("description", 2), ("encoding", ""), ("encoding", False),
    ("private_key", ""), ("os_type", "Linux"), ("os_type", 0),
])
@pytest.mark.parametrize("place", ["defaults", "node"])
def test_inheritable_fields_strict_even_if_overridden(
    document, load, field, value, place,
):
    group = document["groups"][0]
    target = group["defaults"] if place == "defaults" else group["nodes"][0]
    target[field] = value
    if place == "defaults":
        replacement = {
            "port": 22, "host": "other.example.invalid",
            "username": "TEST_USER",
            "tags": [], "description": "", "encoding": "utf-8",
            "private_key": None, "os_type": None,
        }
        group["nodes"][0][field] = replacement[field]
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load(document)


@pytest.mark.parametrize("field", [
    "host", "username", "port", "encoding", "tags", "description",
])
@pytest.mark.parametrize("place", ["defaults", "node"])
def test_only_four_fields_can_clear_with_null(document, load, field, place):
    group = document["groups"][0]
    target = group["defaults"] if place == "defaults" else group["nodes"][0]
    target[field] = None
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load(document)


@pytest.mark.parametrize("field", ["password", "passphrase"])
@pytest.mark.parametrize("source", [
    {}, {"value": "x", "env": "X"}, {"value": None}, {"env": None},
    {"value": ""}, {"env": ""}, {"value": 1}, {"env": 1},
    {"env": " X"}, {"env": "X "}, {"env": "X=Y"}, {"env": "X\x00Y"},
    "direct string", [], True,
])
def test_secret_source_exactly_one(document, load, field, source):
    document["groups"][0]["defaults"][field] = source
    with pytest.raises(StartupError, match="SECRET_SOURCE_INVALID"):
        load(document)


@pytest.mark.parametrize("section,field", [
    ("http", "port"), ("limits", "max_output_bytes"),
    ("limits", "max_sessions_per_connection"),
    ("limits", "max_connections_per_node"), ("logging", "max_bytes"),
])
@pytest.mark.parametrize("value", [True, "1", 1.0, 0, -1, None])
def test_positive_integers(load, section, field, value):
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load({"groups": [], section: {field: value}})


@pytest.mark.parametrize("field", [
    "connect_timeout_s", "command_timeout_s",
    "session_idle_timeout_s", "shutdown_grace_s", "ssh_keepalive_interval_s",
])
@pytest.mark.parametrize("value", [True, "15", 0, -0.1, None])
def test_durations_strict(load, field, value):
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load({"groups": [], "limits": {field: value}})


@pytest.mark.parametrize("value", [15, 15.5])
def test_duration_int_and_float(load, value):
    assert load({"groups": [], "limits": {
        "connect_timeout_s": value,
    }}).limits.connect_timeout_s == value


@pytest.mark.parametrize("section,field,value", [
    ("http", "host", " "),
    ("http", "allowed_origins", "https://example.invalid"),
    ("http", "allowed_origins", [True]), ("state", "known_hosts", ""),
    ("filter", "mode", "BLACKLIST"), ("filter", "blacklist", "pattern"),
    ("filter", "whitelist", [1]), ("logging", "path", None),
    ("logging", "backup_count", -1), ("logging", "backup_count", False),
    ("logging", "backup_count", 1.0), ("logging", "redact_patterns", [None]),
])
def test_other_global_fields(load, section, field, value):
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load({"groups": [], section: {field: value}})


@pytest.mark.parametrize("origin", [
    "*", "null", "https://*.example.invalid", "file://example.invalid",
    "//example.invalid", "https://example.invalid/",
    "https://u:p@example.invalid", "https://example.invalid?q",
    "https://example.invalid#f", "https://example.invalid?",
    "https://example.invalid#", "https://example.invalid:65536",
    "https://example.invalid:0", "https://example.invalid:", "https://",
    "https://exa mple.invalid", "https://example.invalid\n",
    "https://example.invalid\\other", "https://%41.invalid",
])
def test_invalid_origins(load, origin):
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load({"groups": [], "http": {"allowed_origins": [origin]}})


def test_valid_origins_preserve_spelling(load):
    origins = [
        "https://Example.invalid:443", "http://localhost", "http://[::1]:8765",
    ]
    assert load({"groups": [], "http": {
        "allowed_origins": origins,
    }}).http.allowed_origins == tuple(origins)


@pytest.mark.parametrize("raw,code", [
    ('{"groups": [], "groups": []}', "CONFIG_DUPLICATE_KEY"),
    ('{"groups": [], "http": {"port": 1, "port": 2}}', "CONFIG_DUPLICATE_KEY"),
    ('{"groups": [{"defaults": {"password": {"value": "a", "value": "b"}}}]}',
     "CONFIG_DUPLICATE_KEY"),
    ('{"groups": [], "limits": {"connect_timeout_s": NaN}}',
     "CONFIG_JSON_INVALID"),
    ('{"groups": [], "limits": {"connect_timeout_s": Infinity}}',
     "CONFIG_JSON_INVALID"),
    ('{"groups": [], "limits": {"connect_timeout_s": -Infinity}}',
     "CONFIG_JSON_INVALID"),
    ('{"groups": [], "limits": {"connect_timeout_s": 1e999}}',
     "CONFIG_JSON_INVALID"),
    ('{"groups": []} trailing', "CONFIG_JSON_INVALID"),
    ('\ufeff{"groups": []}', "CONFIG_JSON_INVALID"),
    ('{"groups": [}', "CONFIG_JSON_INVALID"),
])
def test_json_rejects_before_loss(tmp_path, environment, raw, code):
    path = tmp_path / "test.json"
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(StartupError, match=code):
        load_config(path, environment)


def test_invalid_utf8(tmp_path, environment):
    path = tmp_path / "test.json"
    path.write_bytes(b"\xff")
    with pytest.raises(StartupError, match="CONFIG_JSON_INVALID"):
        load_config(path, environment)


@pytest.mark.parametrize("kind", ["group", "node_same", "node_cross"])
def test_names_unique(document, load, kind):
    group = document["groups"][0]
    if kind == "node_same":
        group["nodes"].append(deepcopy(group["nodes"][0]))
    else:
        other = deepcopy(group)
        if kind == "group":
            other["nodes"] = []
        else:
            other["name"] = "another"
        document["groups"].append(other)
    with pytest.raises(StartupError, match="CONFIG_NAME_DUPLICATE"):
        load(document)


def test_empty_directories_and_case_sensitive_chinese_names(document, load):
    assert load({"groups": []}).nodes == ()
    assert load({"groups": [{"name": "空组", "nodes": []}]}).nodes == ()
    group = document["groups"][0]
    group["nodes"] = [{"name": "节点A"}, {"name": "节点a"}]
    other = deepcopy(group)
    other["name"] = "测试组A"
    other["nodes"] = [{"name": "节点B"}]
    document["groups"].append(other)
    assert [n.name for n in load(document).nodes] == ["节点A", "节点a", "节点B"]


@pytest.mark.parametrize("path,key", [
    ((), "token"), (("groups", 0), "groups"),
    (("groups", 0, "defaults"), "name"),
    (("groups", 0, "nodes", 0), "group"),
    (("groups", 0, "defaults", "password"), "host"),
])
def test_forbidden_domain_fields(document, load, path, key):
    target = document
    for part in path:
        target = target[part]
    target[key] = "TEST_ONLY_SECRET"
    with pytest.raises(StartupError):
        load(document)


@pytest.mark.parametrize("value", [None, "", "FILE", "other", 1, True, [], {}])
def test_C1_destination_rejected_with_safe_location(load, value):
    with pytest.raises(StartupError) as error:
        load({"groups": [], "logging": {"destination": value}})
    assert error.value.code == "CONFIG_SCHEMA_INVALID"
    assert error.value.location == ("logging", "destination")


@pytest.mark.parametrize("logging,expected", [
    (None, "file"), ({}, "file"), ({"path": "old.jsonl"}, "file"),
    ({"destination": "file"}, "file"),
    ({"destination": "console"}, "console"),
    ({"destination": "both"}, "both"),
])
def test_C1_destination_defaults_and_modes(load, logging, expected):
    data = {"groups": []}
    if logging is not None:
        data["logging"] = logging
    assert load(data).logging.destination == expected


@pytest.mark.parametrize("field,value", [("path", ""), ("max_bytes", 0),
                                        ("backup_count", -1), ("redact_patterns", [1])])
def test_C1_console_still_validates_unused_file_settings(load, field, value):
    with pytest.raises(StartupError):
        load({"groups": [], "logging": {"destination": "console", field: value}})


@pytest.mark.parametrize('value', [300, 0, False, None, 'REMOVED_SECRET', {'REMOVED_SECRET': []}, ['REMOVED_SECRET']])
@pytest.mark.parametrize('mode', ['legacy', 'split'])
@pytest.mark.parametrize('future', [False, True])
def test_removed_field_is_rejected_by_presence_before_inventory_io(write_config, environment, value, mode, future):
    data = {'groups': []} if mode == 'legacy' else {'inventory_file': './does-not-exist.json'}
    data['limits'] = {'command_timeout_s': 30, 'transfer_timeout_s': value}
    if future: data['limits']['future_limit'] = 'REMOVED_SECRET'
    path = write_config(data)
    with pytest.raises(StartupError) as caught:
        load_config(path, environment)
    error = caught.value
    assert error.code == 'CONFIG_FIELD_REMOVED'
    assert error.location == ('limits', 'transfer_timeout_s')
    assert str(error) == 'limits.transfer_timeout_s: CONFIG_FIELD_REMOVED: limits.transfer_timeout_s 已移除；请删除该键。'
    assert 'REMOVED_SECRET' not in repr(error)


@pytest.mark.parametrize('value', [300, 0, False, None, 'REMOVED_SECRET', {}, []])
def test_legacy_candidate_rejects_removed_field_but_split_remains_strict(tmp_path, value):
    import json
    from ssh_mcp_server.config import parse_inventory
    from ssh_mcp_server.models import InventorySource
    data = json.dumps({'groups': [], 'limits': {'transfer_timeout_s': value}}).encode()
    for mode, code in [('legacy', 'CONFIG_FIELD_REMOVED'), ('split', 'CONFIG_SCHEMA_INVALID')]:
        source = InventorySource(tmp_path / 'candidate.json', tmp_path, mode)
        with pytest.raises(StartupError) as caught:
            parse_inventory(data, source, {})
        assert caught.value.code == code and 'REMOVED_SECRET' not in str(caught.value)
    source = InventorySource(tmp_path / 'candidate.json', tmp_path, 'legacy')
    assert parse_inventory(b'{"groups": [], "limits": false}', source, {}).nodes == ()


def test_removed_limit_absent_from_runtime_and_strict_input(load):
    from ssh_mcp_server.config import LimitsInput
    from pydantic import ValidationError
    assert not hasattr(load({'groups': []}).limits, 'transfer_timeout_s')
    assert 'transfer_timeout_s' not in LimitsInput.model_json_schema()['properties']
    with pytest.raises(ValidationError): LimitsInput.model_validate({'transfer_timeout_s': 300})

@pytest.mark.parametrize('field', ['transfer_timeout_s', 'idle_connection_s',
    'max_concurrent_operations', 'max_operations_per_node'])
@pytest.mark.parametrize('value', [None, False, 0, 'REMOVED_SECRET', {}, []])
@pytest.mark.parametrize('new', [False, True])
def test_M1_all_removed_fields_startup_and_legacy(load, tmp_path, field, value, new):
    import json
    from ssh_mcp_server.config import parse_inventory
    from ssh_mcp_server.models import InventorySource
    data = {'groups': [], 'limits': {field: value}}
    if new:
        data['limits'].update(max_sessions_per_connection=2, max_connections_per_node=3,
                              session_idle_timeout_s=1800, ssh_keepalive_interval_s=15)
    with pytest.raises(StartupError) as caught:
        load(data)
    assert caught.value.code == 'CONFIG_FIELD_REMOVED'
    assert caught.value.location == ('limits', field)
    assert 'REMOVED_SECRET' not in str(caught.value)
    with pytest.raises(StartupError) as caught:
        parse_inventory(json.dumps(data).encode(), InventorySource(tmp_path / 'i', tmp_path, 'legacy'), {})
    assert caught.value.code == 'CONFIG_FIELD_REMOVED'


def test_M1_new_defaults_and_nonfinite_duration():
    from ssh_mcp_server.config import LimitsInput
    from pydantic import ValidationError
    limits = LimitsInput()
    assert (limits.max_sessions_per_connection, limits.max_connections_per_node,
            limits.session_idle_timeout_s, limits.ssh_keepalive_interval_s) == (10, 5, 1800, 15)
    for name in ('session_idle_timeout_s', 'ssh_keepalive_interval_s'):
        for value in (float('nan'), float('inf'), -float('inf')):
            with pytest.raises(ValidationError):
                LimitsInput.model_validate({name: value})

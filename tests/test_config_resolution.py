"""Inheritance, environment, offline validation and immutable snapshots."""

from copy import deepcopy
from dataclasses import FrozenInstanceError, fields, is_dataclass
import json
import os
from pathlib import Path

import pytest

from conftest import FAKE_PASSWORD, FAKE_PASSPHRASE, FAKE_TOKEN, ROOT
from ssh_mcp_server.app import prepare
from ssh_mcp_server.config import ConfigInput, load_config, load_environment
from ssh_mcp_server.errors import StartupError


def test_group_and_node_independence(document, load):
    first = document["groups"][0]
    first["defaults"].update({
        "tags": ["base", "中文"], "description": "inherited", "port": 2201,
        "os_type": "linux",
    })
    first["nodes"] = [
        {"name": "one"},
        {"name": "two", "tags": [], "description": "", "os_type": None},
        {"name": "three", "tags": ["only"], "port": 2222},
    ]
    second = deepcopy(first)
    second["name"] = "independent"
    second["defaults"] = {
        "host": "second.example.invalid", "username": "TEST_SECOND_USER",
        "password": {"value": "TEST_ONLY_SECOND_PASSWORD"},
    }
    second["nodes"] = [{"name": "four"}]
    document["groups"].append(second)
    one, two, three, four = load(document).nodes
    assert (one.tags, one.description, one.port, one.os_type) == (
        ("base", "中文"), "inherited", 2201, "linux",
    )
    assert (two.tags, two.description, two.os_type) == ((), "", None)
    assert (three.tags, three.port) == (("only",), 2222)
    assert (
        four.host, four.port, four.tags, four.description, four.os_type,
    ) == (
        "second.example.invalid", 22, (), "", None,
    )


@pytest.mark.parametrize("missing", ["host", "username", "password"])
def test_inheritance_never_crosses_groups(document, load, missing):
    second = deepcopy(document["groups"][0])
    second["name"] = "second"
    second["nodes"][0]["name"] = "second-node"
    del second["defaults"][missing]
    document["groups"].append(second)
    with pytest.raises(StartupError, match="CREDENTIALS_INVALID"):
        load(document)


def test_partial_templates_allowed(load):
    snapshot = load({"groups": [{
        "name": "template",
        "defaults": {"passphrase": {"value": FAKE_PASSPHRASE}},
        "nodes": [],
    }]})
    assert snapshot.nodes == ()
    assert FAKE_PASSPHRASE in snapshot.known_secrets


@pytest.mark.parametrize("missing_value", [None, ""])
@pytest.mark.parametrize("field", ["password", "passphrase"])
@pytest.mark.parametrize("used", [True, False])
def test_all_declared_references_required(
    document, load, environment, missing_value, field, used,
):
    defaults = document["groups"][0]["defaults"]
    defaults[field] = {"env": "TEST_ONLY_MISSING_REFERENCE"}
    if missing_value is not None:
        environment["TEST_ONLY_MISSING_REFERENCE"] = missing_value
    if used:
        document["groups"][0]["nodes"][0][field] = {"value": FAKE_PASSWORD}
    else:
        document["groups"][0]["nodes"] = []
    with pytest.raises(StartupError, match="SECRET_REFERENCE_MISSING"):
        load(document, environment)


def test_secret_replacement_spaces_and_known_literals(
    document, load, environment,
):
    group = document["groups"][0]
    group["nodes"][0]["password"] = {"env": "test_only_password"}
    environment["Test_Only_Password"] = "  TEST_ONLY_SPACE_SECRET  "
    snapshot = load(document, environment)
    assert snapshot.nodes[0].password == "  TEST_ONLY_SPACE_SECRET  "
    assert FAKE_PASSWORD in snapshot.known_secrets  # Overridden source too.
    assert tuple(map(len, snapshot.known_secrets)) == tuple(
        sorted(map(len, snapshot.known_secrets), reverse=True)
    )
    assert len(set(snapshot.known_secrets)) == len(snapshot.known_secrets)
    group["nodes"][0]["password"] = {"value": " "}
    assert load(document).nodes[0].password == " "


@pytest.mark.parametrize("token", [None, "", " \t\r\n"])
def test_token_required_before_configuration(tmp_path, token):
    environment = {} if token is None else {"SSH_MCP_BEARER_TOKEN": token}
    with pytest.raises(StartupError, match="TOKEN_MISSING"):
        load_config(tmp_path / "does-not-exist", environment)


def test_dotenv_case_priority_no_interpolation(tmp_path, environment):
    path = tmp_path / ".env"
    path.write_text(
        '# comment\nexport ssh_mcp_bearer_token="TEST_ONLY_FILE_TOKEN"\n'
        'test_only_secret=first\nTEST_ONLY_SECRET="${OTHER}"\nEMPTY=\n',
        encoding="utf-8",
    )
    original = dict(environment)
    process_before = dict(os.environ)
    environment["Test_Only_Secret"] = "TEST_ONLY_PROCESS_SECRET"
    merged = load_environment(path, explicit=True, environ=environment)
    assert merged["SSH_MCP_BEARER_TOKEN"] == FAKE_TOKEN
    assert merged["TEST_ONLY_SECRET"] == "TEST_ONLY_PROCESS_SECRET"
    assert merged["EMPTY"] == ""
    assert dict(os.environ) == process_before
    merged = load_environment(path, explicit=False, environ={})
    assert merged["TEST_ONLY_SECRET"] == "${OTHER}"
    environment["TEST_ONLY_SECRET"] = ""
    merged = load_environment(path, explicit=True, environ=environment)
    assert merged["TEST_ONLY_SECRET"] == ""
    assert original == {"SSH_MCP_BEARER_TOKEN": FAKE_TOKEN}


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("content", [
    b"BROKEN='unterminated", b"BARE_KEY\n", b"\xff",
])
def test_bad_dotenv_fails_safely(tmp_path, explicit, content, capsys):
    path = tmp_path / ".env"
    path.write_bytes(content)
    with pytest.raises(StartupError, match="ENV_FILE_INVALID"):
        load_environment(path, explicit=explicit, environ={})
    assert capsys.readouterr().err == ""


def test_dotenv_missing_directory_and_read_failure(
    tmp_path, environment, monkeypatch,
):
    path = tmp_path / ".env"
    merged = load_environment(path, explicit=False, environ=environment)
    assert merged == environment
    with pytest.raises(StartupError, match="ENV_FILE_INVALID"):
        load_environment(path, explicit=True, environ=environment)
    path.mkdir()
    with pytest.raises(StartupError, match="ENV_FILE_INVALID"):
        load_environment(path, explicit=False, environ=environment)
    path.rmdir()
    path.write_text("X=TEST_ONLY_X", encoding="utf-8")
    def denied(self):
        raise PermissionError("TEST_ONLY_DENIED_SECRET_PATH")
    monkeypatch.setattr(Path, "read_bytes", denied)
    with pytest.raises(StartupError, match="ENV_FILE_INVALID") as error:
        load_environment(path, explicit=False, environ=environment)
    assert "TEST_ONLY_DENIED" not in str(error.value)


@pytest.mark.parametrize("field", [
    "password", "private_key", "passphrase", "os_type",
])
def test_four_null_clears(document, load, keys, field):
    plain, _, _ = keys
    defaults = document["groups"][0]["defaults"]
    defaults.update({
        "private_key": str(plain), "passphrase": {"value": FAKE_PASSPHRASE},
        "os_type": "linux",
    })
    node = document["groups"][0]["nodes"][0]
    node[field] = None
    if field == "private_key":
        node["passphrase"] = None
    snapshot = load(document)
    assert getattr(snapshot.nodes[0], field) is None
    if field == "private_key":
        assert snapshot.nodes[0].private_key_bytes is None


@pytest.mark.parametrize("password,key,passphrase,valid", [
    (True, False, False, True), (False, True, False, True),
    (True, True, False, True), (False, False, False, False),
    (True, False, True, False), (False, False, True, False),
])
def test_credential_combinations(
    document, load, keys, password, key, passphrase, valid,
):
    defaults = document["groups"][0]["defaults"]
    defaults["password"] = {"value": FAKE_PASSWORD} if password else None
    defaults["private_key"] = str(keys[0]) if key else None
    defaults["passphrase"] = {"value": FAKE_PASSPHRASE} if passphrase else None
    if valid:
        assert len(load(document).nodes) == 1
    else:
        with pytest.raises(StartupError, match="CREDENTIALS_INVALID"):
            load(document)


def test_key_clear_requires_passphrase_clear(document, load, keys):
    defaults = document["groups"][0]["defaults"]
    defaults.update({
        "private_key": str(keys[1]), "passphrase": {"value": FAKE_PASSPHRASE},
    })
    node = document["groups"][0]["nodes"][0]
    node["private_key"] = None
    with pytest.raises(StartupError, match="CREDENTIALS_INVALID"):
        load(document)
    node["passphrase"] = None
    assert load(document).nodes[0].private_key is None


@pytest.mark.parametrize("passphrase,valid", [
    (FAKE_PASSPHRASE, True), (None, False), ("TEST_ONLY_WRONG", False),
])
def test_encrypted_key(document, load, keys, passphrase, valid):
    defaults = document["groups"][0]["defaults"]
    defaults["password"] = None
    defaults["private_key"] = str(keys[1])
    defaults["passphrase"] = (
        None if passphrase is None else {"value": passphrase}
    )
    if valid:
        snapshot = load(document)
        assert snapshot.nodes[0].private_key_bytes == keys[1].read_bytes()
    else:
        with pytest.raises(StartupError, match="KEY_LOAD_FAILED"):
            load(document)


@pytest.mark.parametrize("kind", [
    "missing", "directory", "corrupt", "public", "denied",
])
def test_bad_key_files(
    document, write_config, environment, keys, tmp_path, monkeypatch, kind,
):
    path = tmp_path / "TEST_ONLY_KEY_PATH_SENTINEL"
    if kind == "directory":
        path.mkdir()
    elif kind == "public":
        path.write_bytes(keys[2].read_bytes())
    elif kind in ("corrupt", "denied"):
        path.write_bytes(b"TEST_ONLY_CORRUPT_KEY")
    document["groups"][0]["defaults"]["private_key"] = str(path)
    config = write_config(document)
    real_read = Path.read_bytes
    if kind == "denied":
        def read(self):
            if self == path:
                raise PermissionError("TEST_ONLY_LOWER_EXCEPTION")
            return real_read(self)
        monkeypatch.setattr(Path, "read_bytes", read)
    with pytest.raises(StartupError, match="KEY_LOAD_FAILED") as error:
        load_config(config, environment)
    assert "SENTINEL" not in str(error.value)
    assert "LOWER_EXCEPTION" not in str(error.value)


def test_same_key_each_passphrase_checked(document, load, keys):
    group = document["groups"][0]
    group["defaults"].update({
        "private_key": str(keys[1]), "passphrase": {"value": FAKE_PASSPHRASE},
    })
    group["nodes"].append({
        "name": "wrong", "passphrase": {"value": "TEST_ONLY_WRONG"},
    })
    with pytest.raises(StartupError, match="KEY_LOAD_FAILED"):
        load(document)


def test_path_anchors_and_key_bytes_snapshot(
    document, write_config, environment, keys, tmp_path,
):
    plain, _, _ = keys
    nested = tmp_path / "配置 with spaces"
    nested.mkdir()
    key = nested / "key"
    key.write_bytes(plain.read_bytes())
    document["groups"][0]["defaults"]["private_key"] = "./key"
    document["state"] = {"known_hosts": "./state/hosts"}
    document["logging"] = {"path": "./logs/a.jsonl"}
    path = write_config(document, "配置 with spaces/config.json")
    snapshot = load_config(path, environment)
    assert snapshot.nodes[0].private_key == key.resolve()
    assert snapshot.state.known_hosts == nested / "state/hosts"
    assert snapshot.logging.path == nested / "logs/a.jsonl"
    assert not (nested / "state").exists()
    assert not (nested / "logs").exists()
    saved = snapshot.nodes[0].private_key_bytes
    key.write_bytes(b"TEST_ONLY_MODIFIED_KEY")
    assert snapshot.nodes[0].private_key_bytes == saved
    with pytest.raises(StartupError, match="KEY_LOAD_FAILED"):
        load_config(path, environment)


@pytest.mark.parametrize("value", ["C:key", "\\key", "/key", "C:"])
@pytest.mark.parametrize("section,field", [
    ("state", "known_hosts"), ("logging", "path"),
])
def test_ambiguous_windows_paths(load, value, section, field):
    with pytest.raises(StartupError, match="CONFIG_SCHEMA_INVALID"):
        load({"groups": [], section: {field: value}})


def test_paths_no_expansion(load, tmp_path):
    snapshot = load({
        "groups": [], "state": {"known_hosts": "~/$TEST_ONLY/hosts"},
    })
    assert snapshot.state.known_hosts == tmp_path / "~/$TEST_ONLY/hosts"
    absolute = tmp_path / "absolute state"
    assert load({"groups": [], "state": {
        "known_hosts": str(absolute),
    }}).state.known_hosts == absolute


@pytest.mark.parametrize("encoding,valid", [
    ("utf-8", True), ("gbk", True), ("UTF_16_LE", True),
    ("TEST_ONLY_UNKNOWN_ENCODING", False), ("base64_codec", False),
    ("hex_codec", False), ("rot_13", False),
])
def test_text_encoding(document, load, encoding, valid):
    document["groups"][0]["defaults"]["encoding"] = encoding
    if valid:
        assert load(document).nodes[0].encoding == encoding
    else:
        with pytest.raises(StartupError, match="ENCODING_INVALID"):
            load(document)


@pytest.mark.parametrize("section,field", [
    ("filter", "blacklist"), ("filter", "whitelist"),
    ("logging", "redact_patterns"),
])
def test_every_regex_validated(load, section, field):
    with pytest.raises(StartupError, match="REGEX_INVALID") as error:
        load({"groups": [], section: {field: ["TEST_ONLY_REGEX_SENTINEL["]}})
    assert "SENTINEL" not in str(error.value)
    assert load({"groups": [], section: {field: [""]}})


def test_deep_immutable_and_no_input_retention(document, load, environment):
    document["groups"][0]["defaults"]["tags"] = ["original"]
    snapshot = load(document, environment)
    def check(value):
        assert not isinstance(value, (list, dict, set))
        if is_dataclass(value):
            for field in fields(value):
                with pytest.raises((
                    FrozenInstanceError, AttributeError, TypeError,
                )):
                    setattr(value, field.name, None)
                check(getattr(value, field.name))
        elif isinstance(value, tuple):
            assert not hasattr(value, "append")
            for item in value:
                check(item)
    check(snapshot)
    environment["SSH_MCP_BEARER_TOKEN"] = "TEST_ONLY_CHANGED_TOKEN"
    document["groups"][0]["defaults"]["tags"].append("new")
    assert snapshot.bearer_token == FAKE_TOKEN
    assert snapshot.nodes[0].tags == ("original",)
    assert FAKE_TOKEN not in repr(snapshot)
    assert FAKE_PASSWORD not in repr(snapshot.nodes[0])
    assert not hasattr(snapshot, "model_dump")


def test_prepare_reloads_only_on_next_call(document, write_config, tmp_path):
    path = write_config(document)
    env = tmp_path / ".env"
    env.write_text("SSH_MCP_BEARER_TOKEN=TEST_ONLY_FIRST", encoding="utf-8")
    first = prepare(path, env, env_file_explicit=False, environ={})
    env.write_text("SSH_MCP_BEARER_TOKEN=TEST_ONLY_SECOND", encoding="utf-8")
    document["groups"][0]["defaults"]["host"] = "changed.example.invalid"
    write_config(document)
    second = prepare(path, env, env_file_explicit=False, environ={})
    assert first.bearer_token == "TEST_ONLY_FIRST"
    assert second.bearer_token == "TEST_ONLY_SECOND"
    assert first.nodes[0].host == "test.example.invalid"
    assert second.nodes[0].host == "changed.example.invalid"


def test_example_schema_and_temporary_replacements(
    write_config, keys, environment, tmp_path,
):
    data = json.loads(
        (ROOT / "config.example.json").read_text(encoding="utf-8"),
    )
    ConfigInput.model_validate(data)
    inventory = json.loads((ROOT / "config.inventory.example.json").read_text(encoding="utf-8"))
    for group in inventory["groups"]:
        for entry in [group.get("defaults", {}), *group["nodes"]]:
            if entry.get("private_key"):
                entry["private_key"] = str(keys[0])
            for field in ("password", "passphrase", "enable_password"):
                source = entry.get(field)
                if source and "env" in source:
                    environment[source["env"]] = "TEST_ONLY_REPLACEMENT"
    write_config(inventory, "config.inventory.json")
    nodes = load_config(write_config(data), environment).nodes
    assert len(nodes) == 9
    assert nodes[3].enable_password == 'TEST_ONLY_REPLACEMENT'
    assert [node.template.name for node in nodes[3:]] == [
        'ios-basic', 'ios-basic', 'ios-basic', 'vrp-basic', 'h3c-basic', 'h3c-basic']
    assert [node.template.cli_profile for node in nodes[3:]] == ['ios', 'ios', 'ios', 'vrp', 'comware', 'comware']
    by_name = {node.name: node for node in nodes}
    for name, profile, group, query in (
            ('example-ios-cbc', 'legacy-cbc', 'example-ios', 'show version'),
            ('example-ios-kex', 'legacy-kex', 'example-ios', 'show version'),
            ('example-h3c-cbc', 'legacy-cbc', 'example-vrp', 'display version')):
        node = by_name[name]
        assert node.ssh_profile == profile and node.host_key_sha256 == 'SHA256:' + 'A' * 43
        assert node.host == name.removeprefix('example-') + '.example.invalid'
        assert node.group == group and node.username == 'EXAMPLE_USER'
        assert node.password == 'TEST_ONLY_REPLACEMENT' and node.enable_password is None
        assert node.template.whitelist == (query,)
    assert all(by_name[name].ssh_profile == 'standard' for name in (
        'example-key-node', 'example-password-node', 'example-windows-node',
        'example-ios-node', 'example-vrp-node', 'example-h3c-node'))
    env_copy = tmp_path / ".env"
    env_copy.write_bytes((ROOT / ".env.example").read_bytes())
    merged = load_environment(env_copy, explicit=True, environ={})
    assert merged["SSH_MCP_BEARER_TOKEN"].startswith("REPLACE_ME_")


def test_default_dotenv_stat_permission_fails(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    original_stat = Path.stat

    def stat(self, *args, **kwargs):
        if self == path:
            raise PermissionError("TEST_ONLY_UNREADABLE_DIRECTORY")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    with pytest.raises(StartupError, match="ENV_FILE_INVALID") as error:
        load_environment(path, explicit=False, environ={})
    assert "UNREADABLE" not in str(error.value)


@pytest.mark.parametrize("empty_name,code", [
    ("ssh_mcp_bearer_token", "TOKEN_MISSING"),
    ("test_only_password", "SECRET_REFERENCE_MISSING"),
])
def test_prepare_empty_process_values_mask_file(
    document, write_config, tmp_path, empty_name, code,
):
    document["groups"][0]["defaults"]["password"] = {
        "env": "TEST_ONLY_PASSWORD",
    }
    path = write_config(document)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"SSH_MCP_BEARER_TOKEN={FAKE_TOKEN}\n"
        f"TEST_ONLY_PASSWORD={FAKE_PASSWORD}\n", encoding="utf-8",
    )
    with pytest.raises(StartupError, match=code):
        prepare(
            path, env_file, env_file_explicit=False,
            environ={empty_name: ""},
        )


def test_encrypted_key_with_environment_passphrase(
    document, load, keys, environment,
):
    defaults = document["groups"][0]["defaults"]
    defaults.update({
        "password": None, "private_key": str(keys[1]),
        "passphrase": {"env": "test_only_passphrase"},
    })
    environment["TEST_ONLY_PASSPHRASE"] = FAKE_PASSPHRASE
    snapshot = load(document, environment)
    assert snapshot.nodes[0].passphrase == FAKE_PASSPHRASE
    assert snapshot.nodes[0].private_key_bytes == keys[1].read_bytes()
    assert snapshot.nodes[0].private_key_bytes.decode("utf-8") in snapshot.known_secrets


def test_config_unreadable_and_directory(
    document, write_config, tmp_path, environment, monkeypatch,
):
    with pytest.raises(StartupError, match="CONFIG_READ_FAILED"):
        load_config(tmp_path, environment)
    config = write_config(document)

    def denied(self):
        raise PermissionError("TEST_ONLY_CONFIG_READ_SECRET")

    monkeypatch.setattr(Path, "read_bytes", denied)
    with pytest.raises(StartupError, match="CONFIG_READ_FAILED") as error:
        load_config(config, environment)
    assert "TEST_ONLY" not in str(error.value)


def test_direct_value_replaces_env_source_whole(document, load, environment):
    group = document["groups"][0]
    group["defaults"]["password"] = {"env": "TEST_ONLY_PASSWORD"}
    environment["TEST_ONLY_PASSWORD"] = FAKE_PASSWORD
    group["nodes"][0]["password"] = {"value": "TEST_ONLY_OVERRIDE"}
    snapshot = load(document, environment)
    assert snapshot.nodes[0].password == "TEST_ONLY_OVERRIDE"


@pytest.mark.parametrize("value", ["C:key", "\\key", "C:"])
def test_ambiguous_private_key_paths(document, load, value):
    document["groups"][0]["defaults"]["private_key"] = value
    with pytest.raises(StartupError, match="KEY_LOAD_FAILED"):
        load(document)


def test_windows_unc_path_shape_without_remote_io(tmp_path, monkeypatch):
    from ssh_mcp_server.config import resolve_path

    monkeypatch.setattr(Path, "resolve", lambda self: self)
    unc = r"\\example.invalid\TEST_ONLY_SHARE\state"
    assert resolve_path(unc, tmp_path, ("state", "known_hosts")) == Path(unc)


def test_C1_console_path_never_resolves_unused_audit_path(load, monkeypatch, tmp_path):
    original = Path.resolve
    def resolve(self, *args, **kwargs):
        assert "unused-audit" not in self.parts
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Path, "resolve", resolve)
    snapshot = load({"groups": [], "logging": {
        "destination": "console", "path": "unused-audit/../audit.jsonl"}})
    assert snapshot.logging.path == tmp_path / "unused-audit/../audit.jsonl"
    assert not (tmp_path / "unused-audit").exists()


def test_A2_private_key_literals_collected_without_reread(document, load, keys, monkeypatch):
    key = keys[0]
    document["groups"][0]["defaults"]["private_key"] = "overridden-key-path"
    document["groups"][0]["nodes"][0]["private_key"] = "./" + key.name
    original = Path.read_bytes
    reads = []
    def read(self):
        if self == key:
            reads.append(self)
        return original(self)
    monkeypatch.setattr(Path, "read_bytes", read)
    snapshot = load(document)
    assert reads == [key]
    text = snapshot.nodes[0].private_key_bytes.decode("utf-8")
    for secret in ("overridden-key-path", "./" + key.name, str(key), key.as_posix(), text):
        assert secret in snapshot.known_secrets
    assert all(line in snapshot.known_secrets for line in text.splitlines()
               if line and not line.startswith("-----"))

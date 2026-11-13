"""CLI contracts: service delegation, safe failures, metadata and cwd paths."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

from conftest import (
    FAKE_PASSWORD, FAKE_PASSPHRASE, FAKE_TOKEN, ROOT, SUBPROCESS_ENV,
)
from ssh_mcp_server import app, cli
from ssh_mcp_server.errors import StartupError

pytestmark = pytest.mark.async_runtime

@pytest.fixture(autouse=True)
def fake_server(monkeypatch):
    snapshots = []
    async def serve(snapshot):
        snapshots.append(snapshot)
    monkeypatch.setattr(app, "serve", serve)
    return snapshots



@pytest.mark.parametrize("argument", ["--help", "--version"])
def test_help_version_without_config_or_secret_io(
    argument, monkeypatch, capsys,
):
    def fail(*args, **kwargs):
        raise AssertionError("configuration IO is forbidden")
    monkeypatch.setattr(app, "prepare", fail)
    monkeypatch.setattr(Path, "read_bytes", fail)
    assert cli.run([argument]) == 0
    captured = capsys.readouterr()
    if argument == "--version":
        assert captured.out == "ssh-mcp-server 0.1.0\n"
        assert captured.err == ""
    else:
        assert "--config" in captured.out
        assert "--env-file" in captured.out
        assert "logging.destination" in captured.out
        assert all(mode in captured.out for mode in ("file", "console", "both"))


@pytest.mark.parametrize("args", [
    ["--bad", "TEST_ONLY_ARGUMENT_SECRET"], ["TEST_ONLY_ARGUMENT_SECRET"],
    ["--config"], ["--env-file"], ["--config=TEST_ONLY_SECRET", "extra"],
    ["--con", "TEST_ONLY_ARGUMENT_SECRET"],
])
def test_argparse_never_echoes_inputs(args, capsys):
    assert cli.run(args) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "CLI_INVALID" in output.err
    assert "TEST_ONLY" not in output.err


def test_success_delegates_snapshot_without_preparation_side_effects(
    document, write_config, tmp_path, capsys, fake_server,
):
    write_config(document)
    (tmp_path / ".env").write_text(
        f"SSH_MCP_BEARER_TOKEN={FAKE_TOKEN}", encoding="utf-8",
    )
    before = set(tmp_path.rglob("*"))
    assert cli.run([]) == 0
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == ""
    assert set(tmp_path.rglob("*")) == before
    assert not (tmp_path / "runtime").exists()
    assert len(fake_server) == 1
    assert fake_server[0].nodes[0].name == document["groups"][0]["nodes"][0]["name"]


def test_config_and_env_paths_both_relative_to_cwd(
    document, write_config, tmp_path, capsys,
):
    write_config(document, "nested/config.json")
    (tmp_path / ".env").write_text(
        f"SSH_MCP_BEARER_TOKEN={FAKE_TOKEN}", encoding="utf-8",
    )
    # This unrelated .env must never be read.
    (tmp_path / "nested/.env").write_text("BROKEN='", encoding="utf-8")
    assert cli.run(["--config", "nested/config.json"]) == 0
    (tmp_path / "chosen.env").write_text(
        f"SSH_MCP_BEARER_TOKEN={FAKE_TOKEN}", encoding="utf-8",
    )
    (tmp_path / ".env").write_text("BROKEN='", encoding="utf-8")
    assert cli.run([
        "--config", "nested/config.json", "--env-file", "chosen.env",
    ]) == 0
    assert not capsys.readouterr().err


def test_no_parent_dotenv_search(tmp_path, monkeypatch, write_config, capsys):
    (tmp_path / ".env").write_text(
        f"SSH_MCP_BEARER_TOKEN={FAKE_TOKEN}", encoding="utf-8",
    )
    write_config({"groups": []}, "child/config.json")
    monkeypatch.chdir(tmp_path / "child")
    assert cli.run([]) == 2
    assert "TOKEN_MISSING" in capsys.readouterr().err


@pytest.mark.parametrize("code", [
    "ENV_FILE_INVALID", "TOKEN_MISSING", "CONFIG_READ_FAILED",
    "CONFIG_JSON_INVALID",
    "CONFIG_DUPLICATE_KEY", "CONFIG_SCHEMA_INVALID", "CONFIG_NAME_DUPLICATE",
    "SECRET_SOURCE_INVALID", "SECRET_REFERENCE_MISSING", "CREDENTIALS_INVALID",
    "KEY_LOAD_FAILED", "ENCODING_INVALID", "REGEX_INVALID",
])
def test_all_startup_errors_safe_and_without_network(
    document, write_config, tmp_path, monkeypatch, capsys, code,
):
    monkeypatch.setenv("SSH_MCP_BEARER_TOKEN", FAKE_TOKEN)
    sentinel = "TEST_ONLY_UNIQUE_SECRET_SENTINEL"
    defaults = document["groups"][0]["defaults"]
    defaults["password"] = {"value": sentinel}
    path = write_config(document)
    args = []
    if code == "ENV_FILE_INVALID":
        (tmp_path / ".env").write_text(f"X='{sentinel}", encoding="utf-8")
    elif code == "TOKEN_MISSING":
        monkeypatch.setenv("SSH_MCP_BEARER_TOKEN", "")
    elif code == "CONFIG_READ_FAILED":
        args = ["--config", sentinel]
    elif code == "CONFIG_JSON_INVALID":
        path.write_text(f'{{"{sentinel}": ', encoding="utf-8")
    elif code == "CONFIG_DUPLICATE_KEY":
        path.write_text(
            f'{{"{sentinel}": 1, "{sentinel}": 2}}', encoding="utf-8",
        )
    else:
        if code == "CONFIG_SCHEMA_INVALID":
            document[sentinel] = sentinel
        elif code == "CONFIG_NAME_DUPLICATE":
            document["groups"][0]["nodes"] = [
                {"name": sentinel}, {"name": sentinel},
            ]
        elif code == "SECRET_SOURCE_INVALID":
            defaults["password"] = {"value": sentinel, "env": sentinel}
        elif code == "SECRET_REFERENCE_MISSING":
            defaults["password"] = {"env": sentinel}
        elif code == "CREDENTIALS_INVALID":
            defaults["password"] = None
        elif code == "KEY_LOAD_FAILED":
            defaults["private_key"] = sentinel
        elif code == "ENCODING_INVALID":
            defaults["encoding"] = sentinel
        elif code == "REGEX_INVALID":
            document["filter"] = {"blacklist": [sentinel + "["]}
        write_config(document)
    before = set(tmp_path.rglob("*"))
    assert cli.run(args) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert code in captured.err
    for secret in (
        sentinel, FAKE_PASSWORD, FAKE_PASSPHRASE, FAKE_TOKEN, str(tmp_path),
    ):
        assert secret not in captured.err
    assert "Traceback" not in captured.err
    assert "During handling" not in captured.err
    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("exception", [
    RuntimeError("TEST_ONLY_INTERNAL_SECRET"), KeyboardInterrupt(),
])
def test_unclassified_errors_have_status_one(exception, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise exception
    monkeypatch.setattr(app, "prepare", fail)
    assert cli.run([]) == 1
    captured = capsys.readouterr()
    assert "STARTUP_INTERNAL" in captured.err
    assert "TEST_ONLY" not in captured.err
    assert not captured.out


def test_safe_schema_locations():
    error = StartupError("CONFIG_SCHEMA_INVALID", (
        "groups", 0, "nodes", 1, "TEST_ONLY_UNKNOWN_SECRET", -1, True,
    ))
    assert error.location == (
        "groups", 0, "nodes", 1, "<unknown>", "<unknown>", "<unknown>",
    )
    assert "TEST_ONLY" not in repr(error)
    assert "groups[0].nodes[1].<unknown>" in str(error)


def test_import_does_not_start_or_load_configuration(tmp_path):
    # A fresh interpreter proves import does not load the startup modules.
    code = (
        "import pathlib, socket, builtins, sys; "
        "from unittest.mock import patch; "
        "deny=lambda *a, **k: "
        "(_ for _ in ()).throw(AssertionError('unexpected IO')); "
        "a=patch.object(pathlib.Path, 'read_bytes', deny); a.start(); "
        "b=patch.object(builtins, 'open', deny); b.start(); "
        "c=patch.object(socket, 'socket', deny); c.start(); "
        "import ssh_mcp_server; "
        "assert callable(ssh_mcp_server.main); "
        "assert 'ssh_mcp_server.cli' not in sys.modules; "
        "assert 'ssh_mcp_server.config' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=SUBPROCESS_ENV,
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == ""


def test_entrypoint_delegates_and_exit_code(monkeypatch):
    import ssh_mcp_server
    monkeypatch.setattr(cli, "run", lambda: 2)
    with pytest.raises(SystemExit) as error:
        ssh_mcp_server.main()
    assert error.value.code == 2


def test_ignore_rules_in_disposable_repository(tmp_path):
    # Do not consult or mutate the real index and exclude files.
    (tmp_path / ".gitignore").write_bytes((ROOT / ".gitignore").read_bytes())
    result = subprocess.run(
        ["git", "init", "--quiet", str(tmp_path)],
        capture_output=True, timeout=20,
    )
    assert result.returncode == 0
    paths = [
        "config.json", "config.local.json", "config.prod.json", ".env",
        ".env.local", "secrets/a", "runtime/known_hosts", "id_rsa",
        "id_ed25519", "a.pem", "a.key", "a.ppk", "a.log", "a.jsonl",
        ".venv/a", ".pytest_cache/a", "dist/a", "config.example.json",
        "config.dev.example.json", ".env.example", "uv.lock",
    ]
    result = subprocess.run(
        ["git", "-C", str(tmp_path), "check-ignore", "--no-index",
         "--stdin", "-z"],
        input="\x00".join(paths).encode() + b"\x00", capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0
    ignored = result.stdout.decode().rstrip("\x00").split("\x00")
    assert set(ignored) == set(paths[:-4])


@pytest.fixture
def env_link(monkeypatch, record_property):
    """Use real symlinks, or emulate only that path when Windows denies it."""
    def create(link, target):
        try:
            link.symlink_to(target)
        except OSError as error:
            if os.name != "nt" or not (
                isinstance(error, PermissionError)
                or error.winerror == 1314
            ):
                raise
            record_property("env_link_backend", "targeted Windows substitute")
            record_property("env_link_creation_winerror", error.winerror)
            original_stat = Path.stat
            original_resolve = Path.resolve
            original_is_symlink = Path.is_symlink
            original_is_file = Path.is_file
            original_read_bytes = Path.read_bytes

            def stat(self, *args, **kwargs):
                return original_stat(
                    target if self == link else self, *args, **kwargs,
                )

            def resolve(self, *args, **kwargs):
                return original_resolve(
                    target if self == link else self, *args, **kwargs,
                )

            def is_symlink(self):
                return self == link or original_is_symlink(self)

            def is_file(self, *args, **kwargs):
                return original_is_file(
                    target if self == link else self, *args, **kwargs,
                )

            def read_bytes(self):
                return original_read_bytes(target if self == link else self)

            monkeypatch.setattr(Path, "stat", stat)
            monkeypatch.setattr(Path, "resolve", resolve)
            monkeypatch.setattr(Path, "is_symlink", is_symlink)
            monkeypatch.setattr(Path, "is_file", is_file)
            monkeypatch.setattr(Path, "read_bytes", read_bytes)
        else:
            record_property("env_link_backend", "real Windows symlink")
            assert link.is_symlink()
        return link

    return create


@pytest.mark.parametrize("explicit", [False, True])
def test_cli_dangling_env_link_rejected(
    explicit, document, write_config, tmp_path, monkeypatch, capsys, env_link,
):
    write_config(document)
    monkeypatch.setenv("SSH_MCP_BEARER_TOKEN", FAKE_TOKEN)
    link = env_link(tmp_path / ".env", tmp_path / "TEST_ONLY_MISSING_TARGET")
    args = ["--env-file", str(link)] if explicit else []
    before = set(tmp_path.rglob("*"))

    status = cli.run(args)

    output = capsys.readouterr()
    assert status == 2, (status, output.out, output.err)
    assert output.out == ""
    assert "ENV_FILE_INVALID" in output.err
    assert "TEST_ONLY" not in output.err
    assert str(tmp_path) not in output.err
    assert "Traceback" not in output.err
    assert set(tmp_path.rglob("*")) == before
    assert not (tmp_path / "runtime").exists()


@pytest.mark.parametrize("explicit", [False, True])
def test_cli_missing_env_path_semantics(
    explicit, document, write_config, tmp_path, monkeypatch, capsys,
):
    write_config(document)
    monkeypatch.setenv("SSH_MCP_BEARER_TOKEN", FAKE_TOKEN)
    args = ["--env-file", ".env"] if explicit else []
    before = set(tmp_path.rglob("*"))

    assert cli.run(args) == (2 if explicit else 0)

    output = capsys.readouterr()
    if explicit:
        assert output.out == ""
        assert "ENV_FILE_INVALID" in output.err
    else:
        assert output.out == ""
        assert output.err == ""
    assert "TEST_ONLY" not in output.out + output.err
    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("process_token", [None, FAKE_TOKEN])
def test_cli_valid_env_link_and_environment_priority(
    explicit, process_token, document, write_config, tmp_path,
    monkeypatch, capsys, env_link,
):
    write_config(document)
    target = tmp_path / "TEST_ONLY_ENV_TARGET"
    target.write_text(
        "SSH_MCP_BEARER_TOKEN=TEST_ONLY_FILE_TOKEN\n", encoding="utf-8",
    )
    link = env_link(tmp_path / ".env", target)
    if process_token is not None:
        monkeypatch.setenv("SSH_MCP_BEARER_TOKEN", process_token)
    original_prepare = app.prepare
    snapshots = []

    def prepare(*args, **kwargs):
        snapshot = original_prepare(*args, **kwargs)
        snapshots.append(snapshot)
        return snapshot

    monkeypatch.setattr(app, "prepare", prepare)
    args = ["--env-file", str(link)] if explicit else []
    before = set(tmp_path.rglob("*"))

    assert cli.run(args) == 0

    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == ""
    expected = process_token or "TEST_ONLY_FILE_TOKEN"
    assert snapshots[0].bearer_token == expected
    assert "TEST_ONLY" not in output.out
    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("code", ["AUDIT_STARTUP_FAILED", "HTTP_STARTUP_FAILED"])
def test_L1_broken_stderr_preserves_cli_status(monkeypatch, code):
    import io
    broken = io.StringIO()
    broken.close()
    monkeypatch.setattr(sys, "stderr", broken)
    def fail(*args, **kwargs):
        raise StartupError(code)
    monkeypatch.setattr(app, "prepare", fail)
    assert cli.run([]) == 2


@pytest.mark.parametrize('value', [300, 0, False, None, 'REMOVED_SECRET', {'REMOVED_SECRET': []}, ['REMOVED_SECRET']])
def test_removed_field_cli_refuses_before_runtime(write_config, monkeypatch, capsys, fake_server, tmp_path, value):
    monkeypatch.setenv('SSH_MCP_BEARER_TOKEN', FAKE_TOKEN)
    write_config({'groups': [], 'limits': {'transfer_timeout_s': value}})
    before = set(tmp_path.rglob('*'))
    assert cli.run([]) == 2
    output = capsys.readouterr()
    assert not fake_server and not output.out
    assert output.err.strip() == 'limits.transfer_timeout_s: CONFIG_FIELD_REMOVED: limits.transfer_timeout_s 已移除；请删除该键。'
    assert 'REMOVED_SECRET' not in output.err
    assert set(tmp_path.rglob('*')) == before


@pytest.mark.parametrize('field', ['idle_connection_s', 'max_concurrent_operations', 'max_operations_per_node'])
def test_M1_removed_pool_limits_cli_safe_migration(write_config, monkeypatch, capsys, fake_server, field):
    monkeypatch.setenv('SSH_MCP_BEARER_TOKEN', FAKE_TOKEN)
    write_config({'groups': [], 'limits': {field: {'REMOVED_SECRET': []},
        'max_connections_per_node': 5}})
    assert cli.run([]) == 2
    output = capsys.readouterr()
    assert not fake_server and not output.out and 'CONFIG_FIELD_REMOVED' in output.err
    assert field in output.err and 'REMOVED_SECRET' not in output.err
    assert ('session_idle_timeout_s' in output.err) if field == 'idle_connection_s' else ('不映射为连接数' in output.err)

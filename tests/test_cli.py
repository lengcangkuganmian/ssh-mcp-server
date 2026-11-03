"""CLI contracts: no service, safe failures, metadata and cwd paths."""

from pathlib import Path
import subprocess
import sys

import pytest

from conftest import (
    FAKE_PASSWORD, FAKE_PASSPHRASE, FAKE_TOKEN, ROOT, SUBPROCESS_ENV,
)
from ssh_mcp_server import app, cli
from ssh_mcp_server.errors import StartupError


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


def test_success_only_fixed_message_no_files(
    document, write_config, tmp_path, capsys,
):
    write_config(document)
    (tmp_path / ".env").write_text(
        f"SSH_MCP_BEARER_TOKEN={FAKE_TOKEN}", encoding="utf-8",
    )
    before = set(tmp_path.rglob("*"))
    assert cli.run([]) == 0
    output = capsys.readouterr()
    assert output.out == cli.SUCCESS + "\n"
    assert output.err == ""
    assert set(tmp_path.rglob("*")) == before
    assert not (tmp_path / "runtime").exists()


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

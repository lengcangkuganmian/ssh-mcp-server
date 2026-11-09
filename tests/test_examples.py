"""Validate shipped examples with generated credentials only."""
import json
import shutil

import pytest

from conftest import FAKE_PASSPHRASE, ROOT
from ssh_mcp_server.app import prepare


def test_example_config_inheritance(tmp_path, keys):
    config = tmp_path / "config.example.json"
    shutil.copyfile(ROOT / "config.example.json", config)
    key_dir = tmp_path / "secrets"
    key_dir.mkdir()
    shutil.copyfile(keys[1], key_dir / "EXAMPLE_KEY")
    env = tmp_path / ".env"
    env.write_text("SSH_MCP_BEARER_TOKEN=TEST_TOKEN\nEXAMPLE_NODE_PASSWORD=TEST_PASSWORD\n"
                   f"EXAMPLE_KEY_PASSPHRASE={FAKE_PASSPHRASE}\n", encoding="utf-8")
    snapshot = prepare(config, env, env_file_explicit=True, environ={})
    key, password, windows = snapshot.nodes
    assert key.tags == ("example", "linux") and key.private_key is not None
    assert password.tags == () and password.private_key is None and password.passphrase is None
    assert password.password == "TEST_PASSWORD"
    assert windows.group == "example-windows" and windows.private_key is None
    raw = json.loads(config.read_text(encoding="utf-8"))
    assert raw["groups"][1]["defaults"]["password"]["value"].startswith("REPLACE_ME_")
    assert all(line.split("=", 1)[1].startswith("REPLACE_ME_") for line in
               (ROOT / ".env.example").read_text(encoding="utf-8").splitlines() if line and not line.startswith("#"))


@pytest.mark.http_integration
def test_example_client_real_http(http_service, monkeypatch, capsys):
    import asyncio
    import importlib.util
    from conftest import FAKE_TOKEN

    spec = importlib.util.spec_from_file_location("example_http_client", ROOT / "examples" / "http_client.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    async def scenario():
        async with http_service(config={"groups": []}) as runtime:
            monkeypatch.setenv("SSH_MCP_BEARER_TOKEN", FAKE_TOKEN)
            monkeypatch.setenv("SSH_MCP_URL", runtime.url)
            await module.main()
            rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding="utf-8").splitlines()]
            assert {row.get("tool") for row in rows if row.get("tool")} == {"list_nodes"}
    asyncio.run(scenario())
    assert "nodes" in capsys.readouterr().out

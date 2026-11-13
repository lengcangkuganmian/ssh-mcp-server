"""Verify built Windows distributions in two isolated environments."""
import argparse
import configparser
from datetime import datetime, timezone
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tarfile
import tomllib
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
HELPER = r'''import asyncio, json, socket, sys
from pathlib import Path
from importlib.metadata import distribution, version
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import ssh_mcp_server
from ssh_mcp_server import app
from ssh_mcp_server.known_hosts import HostKeyStore

async def main():
    root = Path.cwd()
    package = Path(ssh_mcp_server.__file__).resolve()
    dist = Path(distribution("ssh-mcp-server").locate_file("")).resolve()
    prefix = Path(sys.prefix).resolve()
    assert package.is_relative_to(prefix) and dist.is_relative_to(prefix)
    assert "site-packages" in package.parts and version("ssh-mcp-server") == "0.1.0"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    (root / "config.json").write_text(json.dumps({"groups": [], "http": {"port": port}}), encoding="utf-8")
    (root / "env").write_text("SSH_MCP_BEARER_TOKEN=TEST_ONLY_SMOKE_TOKEN\n", encoding="utf-8")
    snapshot = app.prepare(root / "config.json", root / "env", env_file_explicit=True, environ={})
    ready = asyncio.Event()
    servers = []
    original = app._Server
    class Server(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            ready.set()
    app._Server = Server
    task = asyncio.create_task(app.serve(snapshot))
    try:
        done, _ = await asyncio.wait((task, asyncio.create_task(ready.wait())), timeout=10, return_when=asyncio.FIRST_COMPLETED)
        assert servers and servers[0].started and not task.done()
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient(trust_env=False) as raw:
            assert (await raw.post(url)).status_code == 401
        async def no_session_header(message):
            assert "mcp-session-id" not in message.headers
        async with httpx.AsyncClient(headers={"Authorization": "Bearer TEST_ONLY_SMOKE_TOKEN"}, trust_env=False,
                event_hooks={"request": [no_session_header], "response": [no_session_header]}) as client:
            async with streamable_http_client(url, http_client=client) as (read, write, get_mcp_session_id):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    assert init.serverInfo.version == "0.1.0"
                    assert get_mcp_session_id() is None
                    tools = (await session.list_tools()).tools
                    assert [x.name for x in tools] == ["list_nodes", "execute_command"]
                    schemas = {x.name: x.inputSchema for x in tools}
                    assert all(s.get("type") == "object" and s.get("additionalProperties") is False for s in schemas.values())
                    assert set(schemas["list_nodes"]["properties"]) == {"name", "group", "tags"}
                    assert set(schemas["execute_command"]["required"]) == {"name", "command"}
                    result = await session.call_tool("list_nodes", {})
                    assert not result.isError and result.structuredContent["data"]["nodes"] == []
                    assert json.loads(result.content[0].text) == result.structuredContent
                    await session.send_ping()
    finally:
        if servers:
            servers[0].should_exit = True
        await asyncio.wait_for(task, 15)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
    store = HostKeyStore(snapshot.state.known_hosts)
    await store.start()
    await store.aclose()
    rows = [json.loads(line) for line in snapshot.logging.path.read_text(encoding="utf-8").splitlines()]
    assert [r["event"] for r in rows if r.get("tool") == "list_nodes"] == ["started", "finished"]
    (root / "env").unlink()
    print(json.dumps({"package": str(package), "distribution": str(dist), "http": True, "cleanup": True}))
asyncio.run(main())
'''


def digest(path):
    return {"path": str(path), "size": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def safe_names(names):
    for name in names:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name:
            raise ValueError("unsafe archive path")
        lowered = [part.lower() for part in path.parts]
        if any(part in {".env", "config.json", "secrets", "runtime", ".ssh"} or
               part.endswith((".pem", ".key", ".jsonl")) for part in lowered):
            raise ValueError("sensitive archive member")
        for index, part in enumerate(lowered[:-1]):
            if part == "ssh_mcp_server":
                module = lowered[index + 1]
                if module == '__pycache__' and index + 2 < len(lowered):
                    module = lowered[index + 2]
                if module.split('.')[0] in {'transfer', 'local_io'}:
                    raise ValueError("retired runtime module in archive")


def metadata(raw):
    data = BytesParser().parsebytes(raw)
    assert data["Name"].lower().replace("_", "-") == "ssh-mcp-server"
    assert data["Version"] == "0.1.0" and data["Requires-Python"] == ">=3.14"
    return {"name": data["Name"], "version": data["Version"], "requires_python": data["Requires-Python"]}


def inspect_wheel(path):
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        safe_names(names)
        info = metadata(archive.read(next(x for x in names if x.endswith(".dist-info/METADATA"))))
        parser = configparser.ConfigParser()
        parser.read_string(archive.read(next(x for x in names if x.endswith(".dist-info/entry_points.txt"))).decode())
        assert parser["console_scripts"]["ssh-mcp-server"] == "ssh_mcp_server:main"
        return info


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--sdist", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    if os.name != "nt" or sys.version_info[:2] != (3, 14):
        parser.error("Windows and Python 3.14 required")
    output = args.output_dir.resolve()
    if output == ROOT or output.is_relative_to(ROOT):
        parser.error("output directory must be outside source tree")
    wheel, sdist = args.wheel.resolve(strict=True), args.sdist.resolve(strict=True)
    uv = shutil.which("uv")
    if not uv:
        parser.error("uv not found")
    uv = str(Path(uv).resolve())
    output.mkdir(parents=True, exist_ok=True)
    run = output / ("run-" + uuid.uuid4().hex)
    run.mkdir()
    work = run / "work"
    work.mkdir()
    home = run / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "COMSPEC", "PATHEXT"}}
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONUTF8="1")
    result = {"status": "running", "stages": [], "python": sys.version, "uv": uv,
              "lock_sha256": digest(ROOT / "uv.lock")["sha256"], "artifacts": {}, "environments": {}}
    stage = "initial"
    def command(name, args, cwd=work, timeout=300):
        nonlocal stage
        stage = name
        start = datetime.now(timezone.utc).isoformat()
        log = run / (name + ".log")
        with log.open("wb") as out:
            completed = subprocess.run([str(x) for x in args], cwd=cwd, env=env, stdout=out,
                                       stderr=subprocess.STDOUT, timeout=timeout, check=False)
        result["stages"].append({"name": name, "command": [str(x) for x in args], "cwd": str(cwd),
                                 "start": start, "end": datetime.now(timezone.utc).isoformat(),
                                 "exit_code": completed.returncode, "log": log.name})
        if completed.returncode:
            raise RuntimeError(name + " failed")
        return log.read_text(encoding="utf-8", errors="replace")
    try:
        result["uv_version"] = command("uv-version", [uv, "--version"]).strip()
        result["commit"] = command("git-commit", ["git", "rev-parse", "HEAD"], cwd=ROOT).strip()
        stage = "inspect-inputs"
        result["artifacts"]["wheel"] = {**digest(wheel), "metadata": inspect_wheel(wheel)}
        with tarfile.open(sdist, "r:gz") as archive:
            members = archive.getmembers()
            safe_names([m.name for m in members])
            if any(not (m.isfile() or m.isdir()) for m in members):
                raise ValueError("archive links and special files forbidden")
            tops = {PurePosixPath(m.name).parts[0] for m in members}
            if len(tops) != 1:
                raise ValueError("expected one archive root")
            top = next(iter(tops))
            info = metadata(archive.extractfile(top + "/PKG-INFO").read())
            project = tomllib.loads(archive.extractfile(top + "/pyproject.toml").read().decode())
            assert project["project"]["scripts"]["ssh-mcp-server"] == "ssh_mcp_server:main"
            source = run / "sdist-source"
            source.mkdir()
            archive.extractall(source, filter="data")
        result["artifacts"]["sdist"] = {**digest(sdist), "metadata": info}
        requirements = run / "runtime-requirements.txt"
        command("export", [uv, "export", "--locked", "--no-dev", "--no-emit-project", "--format", "requirements.txt", "--output-file", requirements], cwd=ROOT)
        rebuilt_dir = run / "sdist-wheel"
        command("rebuild", [uv, "build", "--wheel", "--python", sys.executable, "--out-dir", rebuilt_dir], cwd=source / top)
        rebuilt = next(rebuilt_dir.glob("*.whl"))
        result["artifacts"]["rebuilt"] = {**digest(rebuilt), "metadata": inspect_wheel(rebuilt)}
        helper = run / "smoke.py"
        helper.write_text(HELPER, encoding="utf-8")
        for name, artifact in (("wheel", wheel), ("sdist", rebuilt)):
            venv = run / (name + "-env")
            python = venv / "Scripts" / "python.exe"
            exe = venv / "Scripts" / "ssh-mcp-server.exe"
            cwd = run / (name + "-work")
            cwd.mkdir()
            command(name + "-venv", [uv, "venv", "--python", sys.executable, venv])
            command(name + "-sync", [uv, "pip", "sync", "--python", python, requirements])
            command(name + "-install", [uv, "pip", "install", "--python", python, "--no-deps", artifact])
            command(name + "-help", [exe, "--help"], cwd=cwd)
            version = command(name + "-version", [exe, "--version"], cwd=cwd).strip()
            assert version.endswith("0.1.0")
            smoke = command(name + "-http", [python, "-I", helper], cwd=cwd, timeout=60)
            result["environments"][name] = {"help": True, "version": version, **json.loads(smoke.strip().splitlines()[-1])}
        result["status"] = "passed"
    except Exception as exc:
        result["status"] = "failed"
        result["failed_stage"] = stage
        result["error"] = type(exc).__name__ + ": " + str(exc)
    finally:
        for workdir in (run / "wheel-work", run / "sdist-work"):
            (workdir / "env").unlink(missing_ok=True)
        (run / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(run / "result.json")
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())

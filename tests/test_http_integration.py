"""Authentication and official SDK behavior over real loopback TCP."""

import asyncio
from datetime import datetime
import json
import socket

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
import pytest

from conftest import FAKE_PASSWORD, FAKE_TOKEN
from ssh_mcp_server.catalog import Catalog

pytestmark = pytest.mark.http_integration


def auth():
    return {"Authorization": "Bearer " + FAKE_TOKEN}


def protocol_headers(session_id):
    return {
        **auth(), "Mcp-Session-Id": session_id,
        "MCP-Protocol-Version": types.LATEST_PROTOCOL_VERSION,
        "Accept": "application/json, text/event-stream",
    }


def no_leaks(text):
    for value in (FAKE_TOKEN, FAKE_PASSWORD, "test.example.invalid", "TEST_ONLY_USER", "DIAGNOSTIC_SENTINEL"):
        assert value not in text


@pytest.mark.parametrize("origin", [None, "https://agent.example"])
def test_official_sdk_real_http_auth_origin_and_lifecycle(http_service, origin):
    async def scenario():
        async with http_service(origins=(() if origin is None else (origin,))) as runtime:
            headers = auth()
            if origin:
                headers["Origin"] = origin
            async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=3) as client:
                async with streamable_http_client(runtime.url, http_client=client) as (read, write, session_id):
                    async with ClientSession(read, write) as session:
                        initialized = await session.initialize()
                        assert initialized.serverInfo.version == "0.1.0"
                        tools = await session.list_tools()
                        assert [tool.name for tool in tools.tools] == ["list_nodes", "execute_command", "upload", "download"]
                        for tool in tools.tools[2:]:
                            assert tool.inputSchema["additionalProperties"] is False
                            assert set(tool.inputSchema["required"]) == {"name", "local_path", "remote_path"}
                            invalid = await session.call_tool(tool.name, {"name": "node", "local_path": "relative", "remote_path": "/x"})
                            assert invalid.isError and invalid.structuredContent["error"]["code"] == "INVALID_ARGUMENT"
                        schema = tools.tools[0].inputSchema
                        assert set(schema["properties"]) == {"name", "group", "tags"}
                        assert schema["additionalProperties"] is False
                        for filters, count in (({}, 1), ({"name": "missing"}, 0), ({"tags": []}, 1)):
                            result = await session.call_tool("list_nodes", filters)
                            data = result.structuredContent
                            assert data["ok"] and data["error"] is None
                            assert len(data["data"]["nodes"]) == count
                            assert json.loads(result.content[0].text) == data
                            if count:
                                assert set(data["data"]["nodes"][0]) == {"name", "group", "tags", "description"}
                            no_leaks(json.dumps(data))
                        await session.send_ping()
                        sid = session_id()
                # Official client closes its real session with DELETE.
                expired = await client.get(runtime.url, headers={**protocol_headers(sid), "Accept": "text/event-stream"})
                assert expired.status_code == 404
            path = runtime.snapshot.logging.path
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        operations = [row for row in rows if row.get("tool") == "list_nodes"]
        assert [row["event"] for row in operations] == ["started", "finished"] * 3
        for start, finish in zip(operations[::2], operations[1::2]):
            assert start["operation_id"] == finish["operation_id"]
            assert finish["success"] and finish["duration_ms"] >= 0
            assert start["node_name"] is None
            assert datetime.fromisoformat(start["started_at"]).utcoffset().total_seconds() == 0
        no_leaks(path.read_text(encoding="utf-8"))
        moved = path.with_suffix(".closed")
        path.rename(moved)
        moved.unlink()
        assert not runtime.sink.available
        with socket.socket() as replacement:
            replacement.bind(("127.0.0.1", runtime.snapshot.http.port))
    asyncio.run(scenario())


@pytest.mark.parametrize("method", ["POST", "GET", "DELETE", "OPTIONS", "HEAD", "PUT", "PATCH"])
def test_all_methods_require_auth_even_for_unknown_paths(http_service, method):
    async def scenario():
        async with http_service() as runtime:
            async with httpx.AsyncClient(trust_env=False, timeout=3) as client:
                bad_headers = [[], [("Authorization", "")], [("Authorization", "Basic abc")],
                               [("Authorization", "Bearer wrong")], [("Authorization", "Bearer")],
                               [("Authorization", "Bearer " + FAKE_TOKEN), ("Authorization", "Bearer " + FAKE_TOKEN)],
                               [("Authorization", "Bearer " + FAKE_TOKEN + ", other")]]
                for path in (runtime.url, runtime.url + "/", runtime.url.replace("/mcp", "/upload")):
                    for headers in bad_headers:
                        response = await client.request(method, path, headers=headers, content=b"DIAGNOSTIC_SENTINEL")
                        assert response.status_code == 401
                        assert response.headers["www-authenticate"] == "Bearer"
                        if method != "HEAD":
                            assert response.text == "Unauthorized."
                        assert "access-control-allow-origin" not in response.headers
                response = await client.request(method, runtime.url + "/", headers=auth())
                assert response.status_code == 404
                if method not in {"GET", "POST", "DELETE"}:
                    response = await client.request(method, runtime.url, headers=auth())
                    assert response.status_code == 405
                    assert response.headers["allow"] == "POST, GET, DELETE"
    asyncio.run(scenario())


def test_session_never_replaces_token_for_each_protocol_request(http_service):
    async def scenario():
        async with http_service() as runtime:
            async with httpx.AsyncClient(headers=auth(), trust_env=False, timeout=3) as client:
                async with streamable_http_client(runtime.url, http_client=client) as (read, write, session_id):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        sid = session_id()
                        async with httpx.AsyncClient(trust_env=False, timeout=3) as raw:
                            requests = [
                                ("POST", types.InitializeRequest(params=types.InitializeRequestParams(
                                    protocolVersion=types.LATEST_PROTOCOL_VERSION,
                                    capabilities=types.ClientCapabilities(),
                                    clientInfo=types.Implementation(name="test", version="1"),
                                )).model_dump(mode="json", by_alias=True, exclude_none=True)),
                                ("POST", {"method": "notifications/initialized"}),
                                ("POST", {"method": "tools/list"}),
                                ("POST", {"method": "tools/call", "params": {"name": "list_nodes", "arguments": {}}}),
                                ("POST", {"method": "ping"}), ("GET", None), ("DELETE", None),
                            ]
                            for method, payload in requests:
                                for token in (None, "wrong"):
                                    headers = {"Mcp-Session-Id": sid, "Last-Event-ID": "test-event", "Origin": "null"}
                                    if token:
                                        headers["Authorization"] = "Bearer " + token
                                    response = await raw.request(method, runtime.url, headers=headers, json=payload)
                                    assert response.status_code == 401
                            # A live SDK session remains usable after all denied attempts.
                            assert (await session.call_tool("list_nodes", {})).structuredContent["ok"]
                            # GET/SSE has real transport headers, then closes on client disconnect.
                            async with raw.stream("GET", runtime.url, headers={
                                **protocol_headers(sid), "Accept": "text/event-stream",
                            }) as response:
                                assert response.status_code == 409  # SDK client owns this session's GET.
                                assert await response.aread() == b"Request failed."
                            async with raw.stream("GET", runtime.url, headers={
                                **protocol_headers(sid), "Accept": "text/event-stream", "Last-Event-ID": "unknown",
                            }) as response:
                                assert response.status_code == 400
                            wrong_session = await raw.post(runtime.url, headers={
                                **protocol_headers("missing-session"),
                            }, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
                            assert wrong_session.status_code == 404
    asyncio.run(scenario())


@pytest.mark.parametrize("origin", ["", "null", "http://agent.example", "https://AGENT.example", "HTTPS://agent.example",
                                    "https://agent.example:443", "https://agent.example/", "https://other.example",
                                    "https://agent.example, https://other.example", "not a URL"])
def test_origin_is_exact_for_every_method(http_service, origin):
    async def scenario():
        async with http_service(origins=("https://agent.example",)) as runtime:
            async with httpx.AsyncClient(trust_env=False, timeout=3) as client:
                for method in ("POST", "GET", "DELETE", "OPTIONS", "HEAD"):
                    response = await client.request(method, runtime.url, headers={**auth(), "Origin": origin})
                    assert response.status_code == 403
                    assert "access-control-allow-origin" not in response.headers
                duplicate = await client.get(runtime.url, headers=[
                    *auth().items(), ("Origin", "https://agent.example"), ("Origin", "https://agent.example"),
                ])
                assert duplicate.status_code == 403
    asyncio.run(scenario())


def test_empty_origin_list_denies_present_origin(http_service):
    async def scenario():
        async with http_service() as runtime:
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.options(runtime.url, headers={**auth(), "Origin": "https://agent.example"})
                assert response.status_code == 403
                response = await client.options(runtime.url, headers=auth())
                assert response.status_code == 405
    asyncio.run(scenario())


def test_sdk_protocol_validation_and_business_errors_are_redacted(http_service, monkeypatch, capsys):
    async def scenario():
        async with http_service() as runtime:
            async with httpx.AsyncClient(headers=auth(), trust_env=False, timeout=3) as client:
                # Malformed HTTP/JSON errors never echo SDK validation text.
                for body in (b'{"DIAGNOSTIC_SENTINEL":', b'{"jsonrpc":"2.0","id":1,"method":123,"secret":"DIAGNOSTIC_SENTINEL"}'):
                    response = await client.post(runtime.url, content=body, headers={
                        "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                    })
                    assert response.status_code == 400
                    assert response.text == "Bad request."
                async with streamable_http_client(runtime.url, http_client=client) as (read, write, session_id):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        for args in ({"host": "DIAGNOSTIC_SENTINEL"}, {"name": None}, {"tags": [True]}, {"name": " DIAGNOSTIC_SENTINEL"}):
                            response = await session.call_tool("list_nodes", args)
                            assert response.isError
                            assert response.structuredContent["error"]["code"] == "INVALID_ARGUMENT"
                            no_leaks(response.content[0].text)
                        response = await session.call_tool("DIAGNOSTIC_SENTINEL", {})
                        assert response.structuredContent["error"]["code"] == "INVALID_ARGUMENT"
                        for params in ({"name": "list_nodes", "arguments": []}, {"name": 7, "arguments": {"host": "DIAGNOSTIC_SENTINEL"}}):
                            response = await client.post(runtime.url, headers=protocol_headers(session_id()), json={
                                "jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": params,
                            })
                            assert response.status_code == 200
                            assert response.json()["error"]["message"] == "Invalid request parameters"
                            no_leaks(response.text)
                        for special, status in (({"Accept": "text/plain"}, 406), ({"MCP-Protocol-Version": "DIAGNOSTIC_SENTINEL"}, 400), ({"Content-Type": "text/plain"}, 400)):
                            response = await client.post(runtime.url, headers={**protocol_headers(session_id()), "Content-Type": "application/json", **special}, content=b'{"jsonrpc":"2.0","id":100,"method":"ping"}')
                            assert response.status_code == status
                            no_leaks(response.text)
                        response = await client.get(runtime.url, headers={"Host": "DIAGNOSTIC_SENTINEL", "Accept": "text/event-stream"})
                        assert response.status_code == 421
                        no_leaks(response.text)
                        def fail(*args):
                            raise RuntimeError("test.example.invalid TEST_ONLY_USER " + FAKE_PASSWORD + " DIAGNOSTIC_SENTINEL")
                        monkeypatch.setattr(Catalog, "list_nodes", fail)
                        response = await session.call_tool("list_nodes", {})
                        assert response.structuredContent["error"]["code"] == "INTERNAL_ERROR"
                        no_leaks(response.content[0].text)
            no_leaks(runtime.snapshot.logging.path.read_text(encoding="utf-8"))
    asyncio.run(scenario())
    no_leaks(capsys.readouterr().err)


def test_default_http_address_configuration(load):
    snapshot = load({"groups": []})
    assert snapshot.http.host == "127.0.0.1"
    assert snapshot.http.port == 8765
    assert snapshot.http.allowed_origins == ()


def test_raw_session_open_get_reconnect_and_shutdown(http_service):
    async def scenario():
        async with http_service() as runtime:
            async with httpx.AsyncClient(trust_env=False, timeout=3) as client:
                initialize = types.InitializeRequest(params=types.InitializeRequestParams(
                    protocolVersion=types.LATEST_PROTOCOL_VERSION,
                    capabilities=types.ClientCapabilities(),
                    clientInfo=types.Implementation(name="test", version="1"),
                )).model_dump(mode="json", by_alias=True, exclude_none=True)
                response = await client.post(runtime.url, headers={**auth(), "Accept": "application/json, text/event-stream"}, json={
                    **initialize, "jsonrpc": "2.0", "id": 1,
                })
                assert response.status_code == 200
                sid = response.headers["mcp-session-id"]
                await client.post(runtime.url, headers=protocol_headers(sid), json={
                    "jsonrpc": "2.0", "method": "notifications/initialized",
                })
                for reconnect in (False, True):
                    headers = {**protocol_headers(sid), "Accept": "text/event-stream"}
                    if reconnect:
                        headers["Last-Event-ID"] = "unknown"
                    async with client.stream("GET", runtime.url, headers=headers) as stream:
                        assert stream.status_code == (400 if reconnect else 200)
                        if not reconnect:
                            assert stream.headers["content-type"].startswith("text/event-stream")
                async with client.stream("GET", runtime.url, headers={**protocol_headers(sid), "Accept": "text/event-stream"}) as stream:
                    runtime.server.should_exit = True
                    await asyncio.wait_for(asyncio.shield(runtime.task), 3)
                    assert not runtime.sink.available
    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["started", "finished_success", "finished_failure"])
def test_http_tool_audit_failure_uses_shared_runner_and_fuses(http_service, monkeypatch, fault, capsys):
    async def scenario():
        async with http_service() as runtime:
            calls = []
            original_query = Catalog.list_nodes
            def query(self, filters):
                calls.append(True)
                if fault == "finished_failure":
                    raise RuntimeError("DIAGNOSTIC_SENTINEL " + FAKE_PASSWORD)
                return original_query(self, filters)
            original_sanitize = runtime.sink._sanitize
            def sanitize(record):
                if record.event == ("started" if fault == "started" else "finished"):
                    raise OSError("DIAGNOSTIC_SENTINEL " + FAKE_TOKEN)
                return original_sanitize(record)
            monkeypatch.setattr(Catalog, "list_nodes", query)
            monkeypatch.setattr(runtime.sink, "_sanitize", sanitize)
            async with httpx.AsyncClient(headers=auth(), trust_env=False, timeout=3) as client:
                async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        first = (await session.call_tool("list_nodes", {})).structuredContent
                        if fault == "started":
                            assert first["error"]["code"] == "AUDIT_UNAVAILABLE"
                            assert not first["audit_warning"] and not calls
                        else:
                            assert first["audit_warning"] and len(calls) == 1
                            if fault == "finished_success":
                                assert first["ok"] and len(first["data"]["nodes"]) == 1
                            else:
                                assert not first["ok"] and first["error"]["code"] == "INTERNAL_ERROR"
                        monkeypatch.setattr(runtime.sink, "_sanitize", original_sanitize)
                        second = (await session.call_tool("list_nodes", {})).structuredContent
                        assert second["error"]["code"] == "AUDIT_UNAVAILABLE"
                        assert len(calls) == (0 if fault == "started" else 1)
                        no_leaks(json.dumps(first))
                        no_leaks(json.dumps(second))
            no_leaks(runtime.sink.path.read_text(encoding="utf-8"))
    asyncio.run(scenario())
    no_leaks(capsys.readouterr().err)


def test_command_http_schema_and_stable_invalid_arguments(http_service):
    async def scenario():
        async with http_service() as runtime:
            async with httpx.AsyncClient(headers=auth(), trust_env=False, timeout=3) as client:
                async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = (await session.list_tools()).tools
                        schema = next(t.inputSchema for t in tools if t.name == "execute_command")
                        assert set(schema["required"]) == {"name", "command"}
                        assert schema["additionalProperties"] is False
                        for args in ({"name": "x", "command": "", "host": "DIAGNOSTIC_SENTINEL"},
                                     {"name": "x", "command": 42}, {"name": "x"}):
                            result = await session.call_tool("execute_command", args)
                            assert result.isError
                            assert result.structuredContent["error"]["code"] == "INVALID_ARGUMENT"
                            assert json.loads(result.content[0].text) == result.structuredContent
                            no_leaks(result.content[0].text)
                        result = await session.call_tool("execute_command", {"name": "missing", "command": "echo"})
                        assert result.isError and result.structuredContent["error"]["code"] == "NODE_NOT_FOUND"
    asyncio.run(scenario())


def test_command_surrogate_audit_does_not_trip_http(http_service, monkeypatch):
    from ssh_mcp_server.commands import CommandService
    from ssh_mcp_server.models import CommandData
    from ssh_mcp_server.operations import OperationOutcome

    async def scenario():
        sent = []
        async def execute(self, name, command, context, state):
            sent.append(command)
            return OperationOutcome(data=CommandData(stdout="ok", stderr="", exit_code=0,
                duration_ms=0, timed_out=False, output_limited=False))
        monkeypatch.setattr(CommandService, "execute", execute)
        async with http_service() as runtime:
            async with httpx.AsyncClient(headers=auth(), trust_env=False, timeout=3) as client:
                async with streamable_http_client(runtime.url, http_client=client) as (read, write, session_id):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        for index, command in enumerate(("中" + chr(0xd800) + FAKE_PASSWORD,
                                                         "low" + chr(0xdc00) + "\\ud800", "正常命令")):
                            request = {"jsonrpc": "2.0", "id": index + 20, "method": "tools/call",
                                       "params": {"name": "execute_command", "arguments": {
                                           "name": "测试节点", "command": command}}}
                            response = await client.post(runtime.url, headers={**protocol_headers(session_id()),
                                "Content-Type": "application/json"}, content=json.dumps(request, ensure_ascii=True))
                            assert response.status_code == 200
                            assert response.json()["result"]["structuredContent"]["ok"]
                        assert sent == ["中" + chr(0xd800) + FAKE_PASSWORD,
                                        "low" + chr(0xdc00) + "\\ud800", "正常命令"]
            text = runtime.snapshot.logging.path.read_text(encoding="utf-8")
            rows = [json.loads(line) for line in text.splitlines()]
            commands = [row["inputs"]["command"] for row in rows if row.get("tool") == "execute_command"]
            assert commands == (["中" + chr(0xd800) + "[REDACTED]"] * 2
                                + ["low" + chr(0xdc00) + "\\ud800"] * 2 + ["正常命令"] * 2)
            assert FAKE_PASSWORD not in text and "中" in text and "\\ud800" in text
    asyncio.run(scenario())

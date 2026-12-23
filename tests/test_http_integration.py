"""Authentication and official SDK behavior over real loopback TCP."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import json
import socket

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
import pytest

from conftest import FAKE_PASSWORD, FAKE_PASSPHRASE, FAKE_TOKEN
from ssh_mcp_server.catalog import Catalog

pytestmark = pytest.mark.http_integration


def auth():
    return {"Authorization": "Bearer " + FAKE_TOKEN}


def protocol_headers(session_id=None):
    headers = {**auth(), "MCP-Protocol-Version": types.LATEST_PROTOCOL_VERSION,
               "Accept": "application/json, text/event-stream"}
    if session_id is not None:
        headers["Mcp-Session-Id"] = session_id
    return headers


def no_leaks(text):
    for value in (FAKE_TOKEN, FAKE_PASSWORD, "test.example.invalid", "TEST_ONLY_USER", "DIAGNOSTIC_SENTINEL"):
        assert value not in text


@pytest.mark.parametrize("origin", [None, "https://agent.example"])
def test_official_sdk_real_http_auth_origin_and_lifecycle(http_service, origin, monkeypatch):
    async def scenario():
        from ssh_mcp_server.mcp_server import McpAdapter
        ports, requests, responses = [], [], []
        original = McpAdapter.asgi
        def observed(adapter, snapshot, sink):
            application = original(adapter, snapshot, sink)
            async def wrapper(scope, receive, send):
                if scope['type'] == 'http': ports.append(scope['client'][1])
                await application(scope, receive, send)
            return wrapper
        monkeypatch.setattr(McpAdapter, 'asgi', observed)
        async def request_hook(request):
            requests.append(request.method)
            assert 'mcp-session-id' not in request.headers
        async def response_hook(response):
            responses.append(response.status_code)
            assert 'mcp-session-id' not in response.headers
            if response.status_code == 200:
                assert response.headers['content-type'].startswith('application/json')
        async with http_service(origins=(() if origin is None else (origin,))) as runtime:
            headers = auth()
            if origin:
                headers["Origin"] = origin
            async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=3,
                    limits=httpx.Limits(max_keepalive_connections=0),
                    event_hooks={'request': [request_hook], 'response': [response_hook]}) as client:
                async with streamable_http_client(runtime.url, http_client=client) as (read, write, session_id):
                    async with ClientSession(read, write) as session:
                        initialized = await session.initialize()
                        assert initialized.serverInfo.version == "0.1.0"
                        assert session_id() is None
                        tools = await session.list_tools()
                        assert [tool.name for tool in tools.tools] == ["list_nodes", "connect_node", "execute_command", "close_session", "set_switch_privilege", "list_switch_command"]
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
                        assert session_id() is None
            assert len(set(ports)) >= 6
            async with httpx.AsyncClient(headers=headers, trust_env=False,
                    event_hooks={'request': [request_hook], 'response': [response_hook]}) as fresh:
                async with streamable_http_client(runtime.url, http_client=fresh) as (read, write, get_id):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        assert get_id() is None
                        assert [t.name for t in (await session.list_tools()).tools] == ['list_nodes', 'connect_node', 'execute_command', 'close_session', 'set_switch_privilege', 'list_switch_command']
                        await session.send_ping()
            assert len(requests) == len(responses) and set(requests) == {'POST'}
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
                        assert session_id() is None
                        sid = 'retired-test-id'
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
                                assert response.status_code == 200
                                assert 'mcp-session-id' not in response.headers
                            async with raw.stream("GET", runtime.url, headers={
                                **protocol_headers(sid), "Accept": "text/event-stream", "Last-Event-ID": "unknown",
                            }) as response:
                                assert response.status_code == 400
                            wrong_session = await raw.post(runtime.url, headers={
                                **protocol_headers("missing-session"),
                            }, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
                            assert wrong_session.status_code == 200
                            assert 'mcp-session-id' not in wrong_session.headers
                            assert (await raw.delete(runtime.url, headers=protocol_headers(sid))).status_code == 405
                            assert (await session.call_tool('list_nodes', {})).structuredContent['ok']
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
                assert 'mcp-session-id' not in response.headers
                negotiated = response.json()['result']['protocolVersion']
                sid = None
                headers = {**protocol_headers(), 'MCP-Protocol-Version': negotiated}
                initialized = await client.post(runtime.url, headers=headers, json={
                    "jsonrpc": "2.0", "method": "notifications/initialized",
                })
                assert initialized.status_code == 202 and 'mcp-session-id' not in initialized.headers
                async with httpx.AsyncClient(trust_env=False) as fresh:
                    for index, payload in enumerate(({'method': 'tools/list'},
                            {'method': 'tools/call', 'params': {'name': 'list_nodes', 'arguments': {}}})):
                        reply = await fresh.post(runtime.url, headers=headers, json={
                            'jsonrpc': '2.0', 'id': index + 20, **payload})
                        assert reply.status_code == 200 and 'result' in reply.json()
                        assert 'mcp-session-id' not in reply.headers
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


@pytest.mark.parametrize("destination", ["file", "console", "both"])
@pytest.mark.parametrize("fault", ["started", "finished_success", "finished_failure"])
def test_http_tool_audit_failure_uses_shared_runner_and_fuses(http_service, monkeypatch, fault, capsys, destination):
    import io
    import sys
    async def scenario():
        console = io.StringIO()
        monkeypatch.setattr(sys, "stdout", console)
        async with http_service(config={"groups": [{"name": "g", "nodes": [{
            "name": "n", "host": "test.example.invalid", "username": "TEST_USER",
            "password": {"value": FAKE_PASSWORD}}]}],
            "logging": {"destination": destination}}) as runtime:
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
            if destination != "console":
                no_leaks(runtime.sink.path.read_text(encoding="utf-8"))
            if destination != "file":
                no_leaks(console.getvalue())
                assert all(json.loads(line)["event"] in {"service_started", "started", "finished"}
                           for line in console.getvalue().splitlines())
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
                        assert set(schema["required"]) == {"session_id", "command"}
                        assert schema["additionalProperties"] is False
                        for args in ({"name": "x", "command": "", "host": "DIAGNOSTIC_SENTINEL"},
                                     {"name": "x", "command": 42}, {"name": "x"}):
                            result = await session.call_tool("execute_command", args)
                            assert result.isError
                            assert result.structuredContent["error"]["code"] == "SESSION_ID_REQUIRED"
                            assert json.loads(result.content[0].text) == result.structuredContent
                            no_leaks(result.content[0].text)
                        result = await session.call_tool("connect_node", {"name": "missing"})
                        assert result.isError and result.structuredContent["error"]["code"] == "NODE_NOT_FOUND"
    asyncio.run(scenario())


@pytest.mark.parametrize("destination", ["file", "console", "both"])
def test_command_surrogate_audit_does_not_trip_http(http_service, monkeypatch, destination):
    from ssh_mcp_server.commands import CommandService
    from ssh_mcp_server.models import CommandData
    from ssh_mcp_server.operations import OperationOutcome

    import io
    import sys
    console = io.StringIO()
    monkeypatch.setattr(sys, "stdout", console)
    async def scenario():
        sent = []
        async def execute(self, operation, command):
            sent.append(command)
            return OperationOutcome(data=CommandData(stdout="ok", stderr="", exit_code=0,
                duration_ms=0, timed_out=False, output_limited=False))
        monkeypatch.setattr(CommandService, "execute", execute)
        from ssh_mcp_server import app
        from test_commands import Sessions, Channel
        monkeypatch.setattr(app, 'AsyncSSHConnectionFactory', lambda store, limits: Sessions(Channel()))
        async with http_service(config={"groups": [{"name": "g", "nodes": [{
            "name": "测试节点", "host": "test.example.invalid", "username": "TEST_USER",
            "password": {"value": FAKE_PASSWORD}}]}],
            "logging": {"destination": destination}}) as runtime:
            async with httpx.AsyncClient(headers=auth(), trust_env=False, timeout=3) as client:
                async with streamable_http_client(runtime.url, http_client=client) as (read, write, session_id):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        logical_id = (await session.call_tool('connect_node', {'name': '测试节点'})).structuredContent['data']['session_id']
                        for index, command in enumerate(("中" + chr(0xd800) + FAKE_PASSWORD,
                                                         "low" + chr(0xdc00) + "\\ud800", "正常命令")):
                            request = {"jsonrpc": "2.0", "id": index + 20, "method": "tools/call",
                                       "params": {"name": "execute_command", "arguments": {
                                           "session_id": logical_id, "command": command}}}
                            response = await client.post(runtime.url, headers={**protocol_headers(session_id()),
                                "Content-Type": "application/json"}, content=json.dumps(request, ensure_ascii=True))
                            assert response.status_code == 200
                            assert response.json()["result"]["structuredContent"]["ok"]
                        assert sent == ["中" + chr(0xd800) + FAKE_PASSWORD,
                                        "low" + chr(0xdc00) + "\\ud800", "正常命令"]
            text = (console.getvalue() if destination == "console" else
                    runtime.snapshot.logging.path.read_text(encoding="utf-8"))
            if destination == "both":
                assert text.splitlines() == console.getvalue().splitlines()
            rows = [json.loads(line) for line in text.splitlines()]
            commands = [row["inputs"]["command"] for row in rows if row.get("tool") == "execute_command"]
            assert commands == (["中" + chr(0xd800) + "[REDACTED]"] * 2
                                + ["low" + chr(0xdc00) + "\\ud800"] * 2 + ["正常命令"] * 2)
            assert FAKE_PASSWORD not in text and "中" in text and "\\ud800" in text
    asyncio.run(scenario())


def assert_discovery_no_leaks(text, secrets=()):
    """Scan values, not short port-number substrings; fields are allowlisted below."""
    no_leaks(text)
    for value in (FAKE_PASSPHRASE, "BEGIN OPENSSH PRIVATE KEY", "ResolvedNode", *secrets):
        assert value not in text


@asynccontextmanager
async def discovery_session(http_service, config, *, timeout=3, secrets=()):
    """Use real SDK validation and HTTP, observing without mutating requests."""
    calls = []

    async def request_hook(request):
        if request.method == "POST":
            payload = json.loads(request.content)
            if payload.get("method") == "tools/call":
                calls.append(payload["params"])

    async def response_hook(response):
        if (response.request.method == "POST"
                and response.headers.get("content-type", "").startswith("application/json")):
            body = (await response.aread()).decode("utf-8")
            assert_discovery_no_leaks(body, secrets)

    async with http_service(config=config) as runtime:
        async with httpx.AsyncClient(
            headers=auth(), trust_env=False, timeout=timeout,
            event_hooks={"request": [request_hook], "response": [response_hook]},
        ) as client:
            async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=timeout)) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    assert next(tool for tool in tools if tool.name == "list_nodes").outputSchema
                    yield session, tools, calls, runtime
    assert_discovery_no_leaks(runtime.snapshot.logging.path.read_text(encoding="utf-8"), secrets)


@pytest.fixture
def discovery_diagnostics(capsys, caplog):
    """Keep captured service diagnostics under the same secret checks as responses."""
    yield
    captured = capsys.readouterr()
    diagnostics = "\n".join(record.getMessage() for phase in ("setup", "call", "teardown")
                            for record in caplog.get_records(phase))
    assert_discovery_no_leaks(captured.out + captured.err + diagnostics)


EMPTY_LIST_GUIDANCE = (
    "本次无匹配；请移除所有过滤，调用 list_nodes({}) 查看全部节点。"
    "若无过滤仍为空，则当前清单无节点，不要继续猜测 group/name/host。"
)


def assert_discovery_envelope(result):
    """Keep the first JSON exact; only successful empty lists add a fixed hint."""
    envelope = result.structuredContent
    assert set(envelope) == {"ok", "operation_id", "data", "error", "audit_warning"}
    assert isinstance(envelope["operation_id"], str) and envelope["operation_id"]
    assert envelope["audit_warning"] is False
    empty_list = envelope["ok"] is True and envelope["data"] == {"nodes": []}
    assert len(result.content) == (2 if empty_list else 1)
    assert all(isinstance(block, types.TextContent) for block in result.content)
    if empty_list:
        assert result.isError is False
        assert result.content[1].text == EMPTY_LIST_GUIDANCE
    assert json.loads(result.content[0].text) == envelope
    for block in result.content:
        assert_discovery_no_leaks(block.text)
    assert_discovery_no_leaks(json.dumps(envelope, ensure_ascii=False))
    return envelope


def assert_discovery_success(result, expected):
    envelope = assert_discovery_envelope(result)
    assert result.isError is False and envelope["ok"] is True and envelope["error"] is None
    assert envelope["data"] == {"nodes": expected}
    for node in envelope["data"]["nodes"]:
        fields = {"name", "group", "tags", "description"}
        if "os_type" in node:
            fields.add("os_type")
            assert node["os_type"] in {"linux", "windows"}
        assert set(node) == fields
    return envelope["data"]["nodes"]


def assert_discovery_failure(result, code):
    envelope = assert_discovery_envelope(result)
    assert result.isError is True and envelope["ok"] is False and envelope["data"] is None
    from ssh_mcp_server.errors import public_message
    messages = {key: public_message(key) for key in ('INVALID_ARGUMENT', 'NODE_NOT_FOUND', 'SESSION_ID_REQUIRED')}
    assert envelope["error"] == {"code": code, "message": messages[code]}


def discovery_defaults():
    return {"host": "test.example.invalid", "port": 22408, "username": "TEST_ONLY_USER",
            "password": {"value": FAKE_PASSWORD}, "encoding": "utf-8"}


@pytest.fixture
def discovery_inventory():
    """Use deliberate nonlexical group/node order, with independently declared expected DTOs."""
    config = {"groups": [
        {"name": "Z组", "defaults": discovery_defaults(), "nodes": [
            {"name": "zulu", "tags": ["ops", "linux"], "description": "公开-zulu", "os_type": "linux"},
            {"name": "Alpha", "tags": ["ops"], "description": "公开-Alpha"},
            {"name": "alpha", "tags": ["ops", "linux"], "description": "公开-alpha", "os_type": "windows"},
        ]},
        {"name": "all", "defaults": discovery_defaults(), "nodes": [
            {"name": "all", "tags": ["linux"], "description": "公开-all"},
            {"name": "node-in-all", "tags": ["ops", "linux"], "description": "公开-node-in-all", "os_type": "linux"},
        ]},
        {"name": "*", "defaults": discovery_defaults(), "nodes": [
            {"name": "*", "tags": ["ops", "linux"], "description": "公开-*", "os_type": "windows"},
            {"name": "node-in-star", "tags": [], "description": "公开-node-in-star"},
        ]},
    ]}
    expected = [
        {"name": "zulu", "group": "Z组", "tags": ["ops", "linux"], "description": "公开-zulu", "os_type": "linux"},
        {"name": "Alpha", "group": "Z组", "tags": ["ops"], "description": "公开-Alpha"},
        {"name": "alpha", "group": "Z组", "tags": ["ops", "linux"], "description": "公开-alpha", "os_type": "windows"},
        {"name": "all", "group": "all", "tags": ["linux"], "description": "公开-all"},
        {"name": "node-in-all", "group": "all", "tags": ["ops", "linux"], "description": "公开-node-in-all", "os_type": "linux"},
        {"name": "*", "group": "*", "tags": ["ops", "linux"], "description": "公开-*", "os_type": "windows"},
        {"name": "node-in-star", "group": "*", "tags": [], "description": "公开-node-in-star"},
    ]
    return config, expected


def test_list_nodes_discovery_schema_and_filter_matrix(http_service, discovery_inventory, discovery_diagnostics):
    """H01-H08/H09: preserve all metadata and prove omission on the actual wire."""
    config, expected = discovery_inventory

    async def scenario():
        async with discovery_session(http_service, config) as (session, tools, calls, _):
            assert [tool.name for tool in tools] == ["list_nodes", "connect_node", "execute_command", "close_session", "set_switch_privilege", "list_switch_command"]
            tool = tools[0]
            assert tool.description.startswith(
                "不知道节点名或组名时，第一步仅调用 list_nodes({})（或无参数）")
            for fragment in ("无需用户提供 group/host", "不要猜参数", "仅知道精确值时才筛选",
                             "不接受 item/host", "不做参数归一化"):
                assert fragment in tool.description
            connect = tools[1]
            for fragment in ("name 必须取自 list_nodes 返回结果", "全局唯一", "不需要 group",
                             "不能用 host/item 替代 name"):
                assert fragment in connect.description
            assert connect.inputSchema["required"] == ["name"]
            assert set(connect.inputSchema["properties"]) == {"name"}
            assert connect.inputSchema["additionalProperties"] is False
            for fragment in ("省略", "无参数", "{}", "配置顺序", "全部", "公开元数据", "name", "group",
                             "精确", "区分大小写", "AND", "ALL", "空 tags", "all", "*", "字面值",
                             "空列表", "先调用 list_nodes", "name", "session_id",
                             "不验证 SSH", "不返回连接信息或凭据"):
                assert fragment in tool.description
            schema = tool.inputSchema
            assert set(schema["properties"]) == {"name", "group", "tags"}
            assert not schema.get("required") and schema["additionalProperties"] is False
            assert schema["type"] == "object"
            for field in ("name", "group"):
                prop = schema["properties"][field]
                assert {key: value for key, value in prop.items() if key != "description"} == {
                    "type": "string", "minLength": 1, "maxLength": 128,
                }
                for fragment in ("可省略", "精确", "区分大小写", "all", "*", "字面值", "不代表全部"):
                    assert fragment in prop["description"]
            assert "AND" in schema["properties"]["group"]["description"]
            tags = schema["properties"]["tags"]
            assert {key: value for key, value in tags.items() if key != "description"} == {
                "type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 128},
            }
            for fragment in ("可省略", "全部", "精确", "ALL", "[]", "AND"):
                assert fragment in tags["description"]
            for prop in schema["properties"].values():
                for fragment in ("省略整个字段", "空串", "空格", "null", "all", "*", "字面值", "区分大小写"):
                    assert fragment in prop["description"]
            public = tool.outputSchema["$defs"]["PublicNode"]
            assert set(public["properties"]) == {"name", "group", "tags", "description", "os_type"}
            assert public["additionalProperties"] is False
            assert tool.annotations.readOnlyHint is True
            assert tool.annotations.destructiveHint is False and tool.annotations.openWorldHint is False

            omitted = await session.call_tool("list_nodes")
            explicit = await session.call_tool("list_nodes", {})
            assert_discovery_success(omitted, expected)
            assert_discovery_success(explicit, expected)
            assert "arguments" not in calls[0]
            assert calls[1]["arguments"] == {}
            assert [call["name"] for call in calls] == ["list_nodes", "list_nodes"]

            cases = [
                ({"tags": []}, list(range(7))), ({"group": "Z组", "tags": []}, [0, 1, 2]),
                ({"name": "alpha"}, [2]), ({"name": "Alpha"}, [1]),
                ({"name": "ALPHA"}, []), ({"name": "alp"}, []),
                ({"group": "Z组"}, [0, 1, 2]), ({"group": "z组"}, []), ({"group": "Z"}, []),
                ({"tags": ["ops", "linux"]}, [0, 2, 4, 5]),
                ({"tags": ["linux", "ops"]}, [0, 2, 4, 5]),
                ({"tags": ["ops", "missing"]}, []), ({"tags": ["op"]}, []), ({"tags": ["OPS"]}, []),
                ({"group": "Z组", "tags": ["ops", "linux"]}, [0, 2]),
                ({"name": "alpha", "group": "Z组", "tags": ["linux", "ops"]}, [2]),
                ({"name": "alpha", "group": "all"}, []),
                ({"name": "alpha", "tags": ["ops", "missing"]}, []),
                ({"name": "all"}, [3]), ({"name": "*"}, [5]),
                ({"group": "all"}, [3, 4]), ({"group": "*"}, [5, 6]),
                ({"name": "all", "group": "*"}, []),
                ({"name": "missing"}, []), ({"group": "missing"}, []), ({"tags": ["missing"]}, []),
            ]
            for filters, indexes in cases:
                assert_discovery_success(await session.call_tool("list_nodes", filters), [expected[i] for i in indexes])
    asyncio.run(scenario())


@pytest.mark.parametrize("empty", [False, True], ids=["ordinary", "empty"])
def test_list_nodes_no_literal_matches_and_empty_catalog(http_service, empty, discovery_diagnostics, monkeypatch):
    """H09/H10: unknown literals do not trigger a full listing, nor need a group."""
    config = {"groups": [] if empty else [
        {"name": "ordinary", "defaults": discovery_defaults(), "nodes": [{"name": "ordinary"}]},
    ]}
    expected = [] if empty else [{"name": "ordinary", "group": "ordinary", "tags": [], "description": ""}]
    queries, connections = [], []
    original_query = Catalog.list_nodes

    def query(catalog, filters):
        queries.append(filters.model_dump(mode="json", exclude_unset=True))
        return original_query(catalog, filters)

    async def connect(*args, **kwargs):
        connections.append(True)
        raise AssertionError("discovery must never connect")

    monkeypatch.setattr(Catalog, "list_nodes", query)

    async def scenario():
        async with discovery_session(http_service, config) as (session, _, calls, runtime):
            monkeypatch.setattr(runtime.runner.sessions, "reserve_connect", connect)
            assert_discovery_success(await session.call_tool("list_nodes"), expected)
            assert_discovery_success(await session.call_tool("list_nodes", {}), expected)
            assert "arguments" not in calls[0] and calls[1]["arguments"] == {}
            for field in ("name", "group"):
                for value in ("all", "*"):
                    assert_discovery_success(await session.call_tool("list_nodes", {field: value}), [])
            for filters in ({"name": "UNMATCHED_FILTER_SENTINEL"}, {"group": "UNMATCHED_FILTER_SENTINEL"},
                            {"tags": ["UNMATCHED_FILTER_SENTINEL"]}):
                result = await session.call_tool("list_nodes", filters)
                assert_discovery_success(result, [])
                assert "UNMATCHED_FILTER_SENTINEL" not in result.model_dump_json()
            assert queries == [call.get("arguments", {}) for call in calls]
            assert len(calls) == 9 and all(call["name"] == "list_nodes" for call in calls)
            assert connections == []
    asyncio.run(scenario())


def test_list_nodes_invalid_filters_are_stable_and_redacted(http_service, discovery_diagnostics):
    """H11: omission is not an empty string, null, an all flag or connection override."""
    cases = [
        {"name": ""}, {"group": ""}, {"name": " DIAGNOSTIC_SENTINEL"}, {"group": "DIAGNOSTIC_SENTINEL "},
        {"name": None}, {"group": None}, {"tags": None}, {"tags": "DIAGNOSTIC_SENTINEL"},
        {"tags": [True]}, {"tags": [""]}, {"tags": [" DIAGNOSTIC_SENTINEL"]},
        {"name": True}, {"group": 7}, {"host": "DIAGNOSTIC_SENTINEL"},
        {"all": True}, {"all": False}, {"item": "DIAGNOSTIC_SENTINEL"},
        {"name": " "}, {"group": " "}, {"tags": [" "]},
    ]

    async def scenario():
        async with discovery_session(http_service, {"groups": []}) as (session, _, _, _):
            for filters in cases:
                assert_discovery_failure(await session.call_tool("list_nodes", filters), "INVALID_ARGUMENT")
            from ssh_mcp_server.errors import public_message
            assert public_message("INVALID_ARGUMENT") == (
                "工具参数无效；请先检查工具参数。发现节点时调用 list_nodes({})，不填筛选；"
                "连接时使用返回的 name 调用 connect_node；仅执行或关闭时需要先 connect_node 获取 session_id。")
            for args in ({"name": "ordinary", "group": "ordinary"},
                         {"item": "DIAGNOSTIC_SENTINEL"}, {"host": "DIAGNOSTIC_SENTINEL"}):
                assert_discovery_failure(await session.call_tool("connect_node", args), "INVALID_ARGUMENT")
    asyncio.run(scenario())


def test_list_nodes_unknown_operation_targets_remain_errors(http_service, discovery_diagnostics):
    """Unknown command targets fail before SSH; retired tools are invalid arguments."""
    config = {"groups": [{"name": "ordinary", "defaults": discovery_defaults(), "nodes": [{"name": "ordinary"}]}]}

    async def scenario():
        async with discovery_session(http_service, config) as (session, _, _, _):
            for name in ("missing", "all", "*"):
                for tool in ("execute_command", "upload", "download"):
                    args = {"name": name, "command": "echo"} if tool == "execute_command" else {
                        "name": name, "local_path": r"C:\TASK008\file.txt", "remote_path": "/task008/file.txt",
                    }
                    assert_discovery_failure(await session.call_tool(tool, args),
                                             "SESSION_ID_REQUIRED" if tool == "execute_command" else "INVALID_ARGUMENT")
    asyncio.run(scenario())


def test_list_nodes_password_and_encrypted_key_allowlist(http_service, keys, capsys, caplog):
    """H13: actual loaded password and encrypted key never enter either representation."""
    encrypted = keys[1]
    key_text = encrypted.read_text(encoding="utf-8")
    secrets = (str(encrypted), encrypted.as_posix(), key_text, *key_text.splitlines()[1:-1])
    config = {"groups": [{"name": "safe", "defaults": discovery_defaults(), "nodes": [
        {"name": "password-node", "tags": ["public"], "description": "公开密码节点", "os_type": "windows"},
        {"name": "key-node", "password": None, "private_key": str(encrypted),
         "passphrase": {"value": FAKE_PASSPHRASE}, "description": "公开密钥节点"},
    ]}]}
    expected = [
        {"name": "password-node", "group": "safe", "tags": ["public"], "description": "公开密码节点", "os_type": "windows"},
        {"name": "key-node", "group": "safe", "tags": [], "description": "公开密钥节点"},
    ]

    async def scenario():
        async with discovery_session(http_service, config, secrets=secrets) as (session, _, _, runtime):
            password, key = runtime.snapshot.nodes
            assert password.password == FAKE_PASSWORD and password.private_key is None
            assert key.password is None and key.private_key_bytes and key.passphrase == FAKE_PASSPHRASE
            for result, wanted in (
                (await session.call_tool("list_nodes"), expected),
                (await session.call_tool("list_nodes", {}), expected),
                (await session.call_tool("list_nodes", {"name": "key-node"}), expected[1:]),
            ):
                assert_discovery_success(result, wanted)
                assert_discovery_no_leaks(result.content[0].text, secrets)
                assert_discovery_no_leaks(json.dumps(result.structuredContent, ensure_ascii=False), secrets)
    asyncio.run(scenario())
    captured = capsys.readouterr()
    assert_discovery_no_leaks(captured.out + captured.err + caplog.text, secrets)


def test_list_nodes_1024_complete_dual_representation(http_service, capsys, caplog):
    """H14: >1 MiB of independent expected DTOs, despite a 4096-byte command limit."""
    groups = []
    expected = []
    prose = ("节点发现公开元数据回归验证" * 40)[:512]
    measurements = []
    for group_id in (3, 1, 4, 2):
        group = f"组-{group_id}"
        nodes = []
        for node_id in reversed(range(256)):
            name = f"node-{group_id}-{node_id:03d}"
            description = f"节点-{group_id}-{node_id:03d}:" + prose + f":LAST-{group_id}-{node_id:03d}"
            tags = ["public", f"tag-{node_id % 5}"] if node_id % 2 else []
            os_type = (None, "linux", "windows")[node_id % 3]
            entry = {"name": name, "tags": tags, "description": description}
            public = {"name": name, "group": group, "tags": list(tags), "description": description}
            if os_type is not None:
                entry["os_type"] = os_type
                public["os_type"] = os_type
            nodes.append(entry)
            expected.append(public)
        groups.append({"name": group, "defaults": discovery_defaults(), "nodes": nodes})
    config = {"groups": groups, "limits": {"max_output_bytes": 4096}}
    expected_bytes = len(json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert len(expected) == 1024 and expected_bytes > 1024 * 1024 and expected_bytes > 4096
    names = [node["name"] for node in expected]
    assert len(set(names)) == 1024 and names != sorted(names)

    async def scenario():
        async with discovery_session(http_service, config, timeout=30) as (session, _, calls, runtime):
            assert len(runtime.snapshot.nodes) == 1024 and runtime.snapshot.limits.max_output_bytes == 4096
            results = [
                await session.call_tool("list_nodes", read_timeout_seconds=timedelta(seconds=30)),
                await session.call_tool("list_nodes", {}, read_timeout_seconds=timedelta(seconds=30)),
            ]
            assert "arguments" not in calls[0] and calls[1]["arguments"] == {}
            for mode, result in zip(("omitted", "empty"), results):
                actual = assert_discovery_success(result, expected)
                assert len(actual) == 1024
                assert [node["name"] for node in actual] == names
                for index in (0, 255, 256, 511, 512, 767, 768, 1023):
                    assert actual[index] == expected[index]
                assert actual[-1]["description"].endswith(":LAST-2-000")
                text_bytes = len(result.content[0].text.encode("utf-8"))
                assert text_bytes > expected_bytes
                measurements.append(
                    f"H14 {mode}: nodes={len(actual)} expected_utf8_bytes={expected_bytes} "
                    f"TextContent_utf8_bytes={text_bytes}"
                )
    asyncio.run(scenario())
    captured = capsys.readouterr()
    assert_discovery_no_leaks(captured.out + captured.err + caplog.text)
    with capsys.disabled():
        print("\n" + "\n".join(measurements))


def test_sdk_body_limit_413_preserves_safe_protocol_boundary(http_service):
    from mcp.server.streamable_http_manager import DEFAULT_MAX_REQUEST_BODY_SIZE
    async def scenario():
        async with http_service(config={'groups': []}) as runtime:
            async with httpx.AsyncClient(headers=protocol_headers(), trust_env=False, timeout=10) as client:
                minimal = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping',
                                      'params': {'secret': 'DIAGNOSTIC_SENTINEL'}}).encode()
                for size, status in ((DEFAULT_MAX_REQUEST_BODY_SIZE, 200),
                                     (DEFAULT_MAX_REQUEST_BODY_SIZE + 1, 413)):
                    body = minimal + b' ' * (size - len(minimal))
                    response = await client.post(runtime.url, headers={'Content-Type': 'application/json'}, content=body)
                    assert response.status_code == status and 'mcp-session-id' not in response.headers
                    no_leaks(response.text)
                    if status == 413: assert response.text == 'Request too large.'
                assert (await client.post(runtime.url, json={'jsonrpc': '2.0', 'id': 2, 'method': 'ping'})).status_code == 200
    asyncio.run(scenario())

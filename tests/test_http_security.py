"""ASGI security before body access and SDK error exit sanitization."""

import asyncio
import json

from mcp import types
from mcp.shared.exceptions import McpError
import pytest

from conftest import FAKE_TOKEN
from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.mcp_server import McpAdapter, _authorized, _sanitize_errors
from ssh_mcp_server.operations import OperationRunner
from test_operations import Sink

pytestmark = pytest.mark.async_runtime


@pytest.mark.parametrize("value,accepted", [
    (b"Bearer " + FAKE_TOKEN.encode(), True),
    (b"bEaReR   " + FAKE_TOKEN.encode(), True),
    (b"Bearer " + FAKE_TOKEN.lower().encode(), False),
    (b"Bearer\t" + FAKE_TOKEN.encode(), False),
    (b" Bearer " + FAKE_TOKEN.encode(), False),
    (b"Bearer " + FAKE_TOKEN.encode() + b" ", False),
    (b"Bearer " + FAKE_TOKEN.encode() + b"\n", False),
    (b"Bearer \xff", False), (b"Bearer a=b", False),
    (b"Bearer abc,def", False), (b"Basic abc", False),
    (b"Bearer ", False), (b"", False),
])
def test_bearer_grammar_and_constant_time_input_boundary(value, accepted):
    assert _authorized(value, FAKE_TOKEN) is accepted


def test_auth_and_origin_rejection_never_read_body_even_if_audit_is_broken(load):
    async def scenario():
        snapshot = load({"groups": []})
        sink = Sink()
        async def fail(event):
            raise OSError("DIAGNOSTIC_SENTINEL")
        sink.append = fail
        adapter = McpAdapter(snapshot, Catalog(()), OperationRunner(sink))
        application = adapter.asgi(snapshot, sink)
        async def receive():
            raise AssertionError("unauthenticated body was read")
        for headers, status in (([], 401), ([(b"authorization", b"Bearer " + FAKE_TOKEN.encode()), (b"origin", b"")], 403)):
            sent = []
            async def send(message):
                sent.append(message)
            await application({"type": "http", "method": "POST", "path": "/mcp", "headers": headers}, receive, send)
            assert sent[0]["status"] == status
            assert "DIAGNOSTIC_SENTINEL" not in repr(sent)
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["before", "error_start", "success_start", "success_body", "complete"])
def test_asgi_ordinary_exceptions_never_echo_and_never_send_second_start(phase, capsys):
    async def scenario():
        async def child(scope, receive, send):
            if phase != "before":
                await send({"type": "http.response.start", "status": 400 if phase == "error_start" else 200, "headers": []})
            if phase in {"success_body", "complete"}:
                await send({"type": "http.response.body", "body": b"public", "more_body": phase != "complete"})
            raise OSError("DIAGNOSTIC_SENTINEL")
        async def receive():
            return {"type": "http.disconnect"}
        sent = []
        async def send(message):
            sent.append(message)
        await _sanitize_errors(child, {}, receive, send)
        assert sum(message["type"] == "http.response.start" for message in sent) == 1
        assert "DIAGNOSTIC_SENTINEL" not in repr(sent)
        assert sent[-1]["type"] == "http.response.body"
        assert not sent[-1].get("more_body", False)
        if phase in {"before", "error_start"}:
            assert sent[0]["status"] == 500
        if phase == "complete":
            assert len(sent) == 2
    asyncio.run(scenario())
    assert "DIAGNOSTIC_SENTINEL" not in capsys.readouterr().err


@pytest.mark.parametrize("status", [400, 401, 403, 404, 405, 406, 413, 415, 421, 500, 503])
def test_http_error_body_and_headers_are_fixed_without_buffering(status):
    async def scenario():
        sent = []
        async def send(message):
            sent.append(message)
        async def receive():
            return {"type": "http.disconnect"}
        async def child(scope, receive, send):
            await send({"type": "http.response.start", "status": status, "headers": [(b"x-error", b"DIAGNOSTIC_SENTINEL"), (b"www-authenticate", b"DIAGNOSTIC_SENTINEL")]})
            for _ in range(4):
                await send({"type": "http.response.body", "body": b"DIAGNOSTIC_SENTINEL" * 100, "more_body": True})
            await send({"type": "http.response.body", "body": b"DIAGNOSTIC_SENTINEL"})
        await _sanitize_errors(child, {}, receive, send)
        assert sent[0]["status"] == status
        assert len(sent) == 2 and "DIAGNOSTIC_SENTINEL" not in repr(sent)
    asyncio.run(scenario())


def test_sdk_non_tool_guard_and_conversion_failures_are_fixed(load, monkeypatch):
    async def scenario():
        async def broken(request):
            raise RuntimeError("DIAGNOSTIC_SENTINEL")
        with pytest.raises(McpError) as error:
            await McpAdapter._guard(broken)(None)
        assert error.value.error.code == types.INTERNAL_ERROR
        assert "DIAGNOSTIC_SENTINEL" not in str(error.value)
        sink = Sink()
        adapter = McpAdapter(load({"groups": []}), Catalog(()), OperationRunner(sink))
        # A malformed business projection must not be exposed by SDK defaults.
        monkeypatch.setattr(adapter.catalog, "list_nodes", lambda query: {"host": "DIAGNOSTIC_SENTINEL"})
        result = await adapter._call_tool(types.CallToolRequest(params=types.CallToolRequestParams(name="list_nodes")))
        payload = result.root.structuredContent
        assert payload["error"]["code"] == "INTERNAL_ERROR"
        assert payload["data"] is None
        assert json.loads(result.root.content[0].text) == payload
        assert "DIAGNOSTIC_SENTINEL" not in repr(payload)
        # SDK execution extensions are not accepted as business arguments.
        result = await adapter._call_tool(types.CallToolRequest(params=types.CallToolRequestParams(name="list_nodes", task={})))
        assert result.root.structuredContent["error"]["code"] == "INVALID_ARGUMENT"
    asyncio.run(scenario())


@pytest.mark.parametrize("destination", ["console", "both"])
@pytest.mark.parametrize("fault", [None, "write", "flush"])
def test_H1_real_sink_auth_rejection_no_body_with_broken_stderr(
        load, tmp_path, monkeypatch, destination, fault):
    import io
    import sys
    from ssh_mcp_server.audit import JsonlAuditSink, Redactor
    from test_audit_console import Stream
    async def scenario():
        snapshot = load({"groups": []})
        stream = Stream()
        sink = JsonlAuditSink(tmp_path / "audit.jsonl", 100000, 1, Redactor((FAKE_TOKEN,), ()),
                              destination=destination, console_stream=stream)
        try:
            await sink.start()
            if fault:
                stream.fault = OSError("PRIVATE_DIAGNOSTIC") if fault == "write" else "flush"
            diagnostic = io.StringIO()
            diagnostic.close()
            monkeypatch.setattr(sys, "stderr", diagnostic)
            application = McpAdapter(snapshot, Catalog(()), OperationRunner(sink)).asgi(snapshot, sink)
            async def receive():
                pytest.fail("rejected body was read")
            for headers, status in (([], 401), ([(b"authorization", b"Bearer " + FAKE_TOKEN.encode()),
                                                (b"origin", b"https://invalid.example")], 403)):
                sent = []
                async def send(message):
                    sent.append(message)
                await application({"type": "http", "method": "POST", "path": "/mcp",
                                   "headers": headers}, receive, send)
                assert sent[0]["status"] == status
            assert sink.available == (fault is None)
            if fault is None:
                rows = [json.loads(line) for line in stream.getvalue().splitlines()]
                assert [row["event"] for row in rows] == ["service_started", "http_auth_rejected", "http_origin_rejected"]
                if destination == "both":
                    assert rows == [json.loads(line) for line in sink.path.read_text(encoding="utf-8").splitlines()]
        finally:
            await sink.aclose()
    asyncio.run(scenario())

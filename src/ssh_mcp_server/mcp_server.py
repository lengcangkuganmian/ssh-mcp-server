"""Official MCP SDK adapter and strict pure-ASGI HTTP security boundary."""

import asyncio
from datetime import UTC, datetime
from importlib.metadata import version
import hmac
import json
import re
from typing import Any

from mcp import types
from mcp.shared.exceptions import McpError
from pydantic import ValidationError
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from ssh_mcp_server.ports import AuditSink
from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.commands import CommandService, CommandState
from ssh_mcp_server.policy import CompiledCommandPolicy
from ssh_mcp_server.errors import OperationError, public_message, safe_diagnostic
from ssh_mcp_server.models import (
    CommandData, ConfigSnapshot, ExecuteCommandInput, ListNodesData, ListNodesInput,
    SecurityRecord, ToolResult,
)
from ssh_mcp_server.operations import OperationOutcome, OperationRunner
from ssh_mcp_server.transfer import TransferService, TransferState
from ssh_mcp_server.models import TransferInput, TransferData


def _fixed_http(status: int) -> bytes:
    return {
        400: b"Bad request.", 401: b"Unauthorized.",
        403: b"Forbidden.", 404: b"Not found.", 405: b"Method not allowed.",
        406: b"Not acceptable.", 413: b"Request too large.",
        415: b"Unsupported media type.", 421: b"Misdirected request.",
        500: b"Internal server error.", 503: b"Service unavailable.",
    }.get(status, b"Request failed.")


def _tool_schema() -> dict[str, Any]:
    return {
        "type": "object", "additionalProperties": False,
        "properties": {
            "name": {
                "type": "string", "minLength": 1, "maxLength": 128,
                "description": "可省略；节点名精确匹配且区分大小写；all 和 * 是普通字面值，不代表全部。",
            },
            "group": {
                "type": "string", "minLength": 1, "maxLength": 128,
                "description": "可省略；组名精确匹配且区分大小写；all 和 * 是普通字面值，不代表全部；与其他筛选按 AND 组合。",
            },
            "tags": {
                "description": "可省略；数组内全部标签须精确匹配（ALL）；[] 无标签限制；与其他筛选按 AND 组合。",
                "type": "array", "items": {
                    "type": "string", "minLength": 1, "maxLength": 128,
                },
            },
        },
    }


class McpAdapter:
    """Construct an SDK server from already initialized runtime objects."""

    def __init__(
        self,
        snapshot: ConfigSnapshot,
        catalog: Catalog,
        runner: OperationRunner,
    ) -> None:
        self.server = Server("ssh-mcp-server", version=version("ssh-mcp-server"))
        self.catalog = catalog
        self.runner = runner
        self.snapshot = snapshot
        policy = CompiledCommandPolicy.from_config(snapshot.filter)
        self.commands = (CommandService(catalog, runner.sessions, snapshot.limits, policy, runner)
                         if runner.sessions is not None else None)
        self.transfers = (TransferService(catalog, runner.sessions, runner)
                          if runner.sessions is not None else None)
        self.tool = types.Tool(
            name="list_nodes",
            description=(
                "发现可操作节点：省略全部筛选参数（无参数或 {}）时，按配置顺序返回全部节点的公开元数据。"
                "name、group 精确匹配且区分大小写；多个筛选条件按 AND 组合，tags 中所有标签均须匹配（ALL），"
                "空 tags 数组不限制标签。all 和 * 在 name/group 中均为普通字面值，不是通配符；无匹配时返回空列表。"
                "客户端应先调用 list_nodes 获取节点 name，再用该 name 调用 execute_command、upload 或 download；"
                "本工具不验证 SSH 连通性，也不返回连接信息或凭据。"
            ),
            inputSchema=_tool_schema(),
            outputSchema=ToolResult[ListNodesData].model_json_schema(),
            annotations=types.ToolAnnotations(
                readOnlyHint=True, destructiveHint=False, openWorldHint=False,
            ),
        )
        self.command_tool = types.Tool(
            name="execute_command", description="同步执行节点默认 shell 命令。",
            inputSchema={"type": "object", "additionalProperties": False,
                         "required": ["name", "command"], "properties": {
                             "name": {"type": "string", "minLength": 1, "maxLength": 128},
                             "command": {"type": "string", "minLength": 1},
                         }},
            outputSchema=ToolResult[CommandData].model_json_schema(),
        )
        self.transfer_tools = [types.Tool(
            name=direction, description="在服务主机与节点间传输文件。",
            inputSchema=TransferInput.model_json_schema(),
            outputSchema=ToolResult[TransferData].model_json_schema(),
        ) for direction in ("upload", "download")]
        self.server.request_handlers[types.ListToolsRequest] = self._list_tools
        self.server.request_handlers[types.CallToolRequest] = self._call_tool
        for kind, handler in tuple(self.server.request_handlers.items()):
            self.server.request_handlers[kind] = self._guard(handler)
        self.manager = StreamableHTTPSessionManager(
            self.server, json_response=True, stateless=False,
            security_settings=self._security(snapshot),
        )

    @staticmethod
    def _guard(handler):
        """Stop ordinary handler failures before the SDK can echo str(err)."""
        async def guarded(request):
            try:
                return await handler(request)
            except Exception:
                raise McpError(types.ErrorData(
                    code=types.INTERNAL_ERROR, message=public_message("INTERNAL_ERROR"),
                )) from None
        return guarded

    @staticmethod
    def _security(snapshot: ConfigSnapshot) -> TransportSecuritySettings:
        host = snapshot.http.host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        authority = f"{host}:{snapshot.http.port}"
        allowed = [authority]
        if host in {"127.0.0.1", "localhost", "[::1]", "0.0.0.0", "::", "[::]"}:
            allowed.extend((
                f"127.0.0.1:{snapshot.http.port}",
                f"[::1]:{snapshot.http.port}",
                f"localhost:{snapshot.http.port}",
            ))
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(dict.fromkeys(allowed)),
            allowed_origins=list(snapshot.http.allowed_origins),
        )

    async def _list_tools(self, request: types.ListToolsRequest) -> types.ServerResult:
        return types.ServerResult(types.ListToolsResult(tools=[self.tool, self.command_tool, *self.transfer_tools]))

    async def _call_tool(self, request: types.CallToolRequest) -> types.ServerResult:
        params = request.params
        name = params.name
        args = params.arguments
        tool_name = name if name in {"list_nodes", "execute_command", "upload", "download"} else "unknown"
        safe_inputs: dict[str, object] = {}
        if tool_name == "list_nodes" and isinstance(args, dict):
            for key in ("name", "group", "tags"):
                if key not in args:
                    continue
                try:
                    ListNodesInput.model_validate({key: args[key]})
                except ValidationError:
                    continue
                safe_inputs[key] = args[key]
        if tool_name == "execute_command" and isinstance(args, dict):
            try:
                ListNodesInput.model_validate({"name": args.get("name")})
                safe_inputs["name"] = args["name"]
            except (ValidationError, KeyError):
                pass
            command = args.get("command")
            if type(command) is str and command:
                safe_inputs["command"] = command
        if tool_name in {"upload", "download"} and isinstance(args, dict):
            for key in ("name", "local_path", "remote_path", "protocol", "recursive", "overwrite"):
                value = args.get(key)
                if key in args and ((key in {"recursive", "overwrite"} and type(value) is bool)
                                    or (key not in {"recursive", "overwrite"} and type(value) is str)):
                    safe_inputs[key] = value
        transfer_state = TransferState(tool_name, args.get("protocol", "sftp") if isinstance(args, dict) and args.get("protocol", "sftp") in ("sftp", "scp") else "sftp") if tool_name in {"upload", "download"} else None
        state = CommandState(self.snapshot.limits.max_output_bytes)

        async def invoke(context: Any) -> OperationOutcome:
            if params.model_extra or params.task is not None:
                raise OperationError("INVALID_ARGUMENT")
            if name in {"upload", "download"}:
                try:
                    transfer_input = TransferInput.model_validate(args)
                except ValidationError:
                    raise OperationError("INVALID_ARGUMENT") from None
                if self.transfers is None:
                    raise OperationError("INTERNAL_ERROR")
                return await self.transfers.execute(transfer_input, context, transfer_state)
            if name == "execute_command":
                try:
                    command_input = ExecuteCommandInput.model_validate(args)
                except ValidationError:
                    raise OperationError("INVALID_ARGUMENT") from None
                if self.commands is None:
                    raise OperationError("INTERNAL_ERROR")
                return await self.commands.execute(command_input.name, command_input.command, context, state)
            if name != "list_nodes":
                raise OperationError("INVALID_ARGUMENT")
            try:
                filters = ListNodesInput.model_validate({} if args is None else args)
            except ValidationError:
                raise OperationError("INVALID_ARGUMENT") from None
            catalog = context.binding.generation.catalog if context.binding is not None else self.catalog
            result = catalog.list_nodes(filters)
            if not isinstance(result, ListNodesData):
                raise TypeError
            return OperationOutcome(data=result)

        envelope = await self.runner.run(
            tool_name, "execute" if tool_name == "execute_command" else tool_name if transfer_state else "list", safe_inputs, invoke,
            node_name=safe_inputs.get("name") if tool_name in {"execute_command", "upload", "download"} else None,
            timeout_s=(self.snapshot.limits.command_timeout_s if tool_name == "execute_command" else
                       self.snapshot.limits.transfer_timeout_s if transfer_state else None),
            on_timeout=((lambda context: transfer_state.result(context, "OPERATION_TIMEOUT")) if transfer_state else
                        (lambda context: state.result(context, code=("OUTPUT_LIMIT_EXCEEDED" if state.limit_confirmed else "OPERATION_TIMEOUT")))
                        if tool_name == "execute_command" else None),
            on_cancel=(lambda context, code: transfer_state.result(context, code)) if transfer_state else None,
        )
        try:
            result_type = (ToolResult[TransferData] if transfer_state else ToolResult[CommandData] if tool_name == "execute_command" else ToolResult[ListNodesData])
            envelope = result_type.model_validate(envelope.model_dump())
            payload = envelope.model_dump(mode="json", exclude_none=False)
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            result = types.CallToolResult(
                content=[types.TextContent(type="text", text=text)],
                structuredContent=payload, isError=not envelope.ok,
            )
        except Exception:
            payload = {
                "ok": False, "operation_id": envelope.operation_id,
                "data": None,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": public_message("INTERNAL_ERROR"),
                },
                "audit_warning": envelope.audit_warning,
            }
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            result = types.CallToolResult(
                content=[types.TextContent(type="text", text=text)],
                structuredContent=payload, isError=True,
            )
        return types.ServerResult(result)

    def asgi(self, snapshot: ConfigSnapshot, sink: AuditSink) -> ASGIApp:
        manager = self.manager

        async def endpoint(scope: Scope, receive: Receive, send: Send) -> None:
            await manager.handle_request(scope, receive, send)

        async def router(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                return
            if scope.get("path") != "/mcp":
                await _respond(send, 404, _fixed_http(404))
                return
            method = scope.get("method")
            if method not in {"POST", "GET", "DELETE"}:
                await _respond(
                    send, 405, _fixed_http(405),
                    [(b"allow", b"POST, GET, DELETE")],
                )
                return
            if method == "GET" and any(
                key.lower() == b"last-event-id" for key, _ in scope.get("headers", [])
            ):
                # SDK 1.30 returns without a response when replay has no store.
                await _respond(send, 400, _fixed_http(400))
                return
            await _sanitize_errors(endpoint, scope, receive, send)

        async def application(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] == "lifespan":
                await _lifespan(scope, receive, send, manager, self.runner, snapshot)
                return
            if scope["type"] != "http":
                return
            headers = scope.get("headers", [])
            auth = [value for key, value in headers if key.lower() == b"authorization"]
            if len(auth) != 1 or not _authorized(auth[0], snapshot.bearer_token):
                await _security_event(sink, "http_auth_rejected")
                await _respond(
                    send, 401, _fixed_http(401),
                    [(b"www-authenticate", b"Bearer")],
                )
                return
            origins = [value for key, value in headers if key.lower() == b"origin"]
            if origins and (
                len(origins) != 1
                or origins[0].decode("latin1") not in snapshot.http.allowed_origins
            ):
                await _security_event(sink, "http_origin_rejected")
                await _respond(send, 403, _fixed_http(403))
                return
            await router(scope, receive, send)

        return application


def _authorized(value: bytes, configured: str) -> bool:
    try:
        if any(byte < 32 or byte > 126 for byte in value):
            return False
        parts = re.fullmatch(rb"(?i:Bearer) +([A-Za-z0-9._~+/-]+=*)", value)
        expected = configured.encode("ascii")
        return bool(parts and hmac.compare_digest(parts.group(1), expected))
    except (UnicodeError, ValueError):
        return False


async def _security_event(sink: AuditSink, event: str) -> None:
    try:
        await sink.append(SecurityRecord(event, datetime.now(UTC).isoformat()))
    except Exception:
        safe_diagnostic("安全请求审计写入失败。")


async def _respond(
    send: Send, status: int, body: bytes,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    response_headers = [
        (b"content-type", b"text/plain; charset=utf-8"),
        (b"content-length", str(len(body)).encode()),
    ]
    response_headers.extend(headers or [])
    await send({
        "type": "http.response.start", "status": status,
        "headers": response_headers,
    })
    await send({"type": "http.response.body", "body": body})


async def _sanitize_errors(
    app: ASGIApp, scope: Scope, receive: Receive, send: Send,
) -> None:
    start: dict[str, Any] | None = None
    sent = False
    completed = False

    async def safe_send(message: dict[str, Any]) -> None:
        nonlocal start, sent, completed
        if message["type"] == "http.response.start":
            start = message
            if message["status"] < 400:
                await send(message)
                sent = True
            return
        if message["type"] == "http.response.body" and start:
            if start["status"] >= 400:
                if not message.get("more_body", False) and not completed:
                    await _respond(send, start["status"], _fixed_http(start["status"]))
                    sent = completed = True
                return
            await send(message)
            if not message.get("more_body", False):
                completed = True
            return
        await send(message)

    try:
        await app(scope, receive, safe_send)
    except Exception:
        if not sent:
            await _respond(send, 500, _fixed_http(500))
        elif not completed:
            await send({"type": "http.response.body", "body": b""})
            safe_diagnostic("HTTP 请求处理失败。")


async def _lifespan(
    scope: Scope, receive: Receive, send: Send, manager: Any,
    runner: OperationRunner, snapshot: ConfigSnapshot,
) -> None:
    """Keep SDK sessions alive until admitted operations have finalized."""
    message = await receive()
    if message["type"] != "lifespan.startup":
        return
    started = False
    try:
        async with manager.run():
            await send({"type": "lifespan.startup.complete"})
            started = True
            try:
                await receive()
            finally:
                deadline = (
                    asyncio.get_running_loop().time()
                    + snapshot.limits.shutdown_grace_s
                )
                runner.begin_stopping(deadline)
                await runner.aclose(runner.shutdown_deadline)
        await send({"type": "lifespan.shutdown.complete"})
    except Exception:
        runner.begin_stopping()
        phase = "shutdown" if started else "startup"
        await send({
            "type": f"lifespan.{phase}.failed",
            "message": "HTTP lifecycle failed",
        })

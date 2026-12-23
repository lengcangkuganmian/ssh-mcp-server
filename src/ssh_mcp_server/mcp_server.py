"""Official MCP SDK adapter and strict pure-ASGI HTTP security boundary."""

import asyncio
from datetime import UTC, datetime
from importlib.metadata import version
import hmac
import json
import re
from typing import Any
from uuid import uuid4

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
    SecurityRecord, ToolResult, ConnectNodeInput, ConnectNodeData,
    CloseSessionInput, CloseSessionData, InvocationBinding, InventoryGeneration,
    SetSwitchPrivilegeInput, SetSwitchPrivilegeData, ListSwitchCommandInput, ListSwitchCommandData,
)
from ssh_mcp_server.operations import OperationOutcome, OperationRunner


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
                "description": "可省略；不筛选时省略整个字段，不用空串、空格、null、all 或 * 表示全部。节点名精确匹配且区分大小写；all 和 * 是普通字面值，不代表全部；与其他筛选按 AND 组合。",
            },
            "group": {
                "type": "string", "minLength": 1, "maxLength": 128,
                "description": "可省略；不筛选时省略整个字段，不用空串、空格、null、all 或 * 表示全部。组名精确匹配且区分大小写；all 和 * 是普通字面值，不代表全部；与其他筛选按 AND 组合。",
            },
            "tags": {
                "description": "可省略；不筛选时省略整个字段，不用空串、空格、null、all 或 * 表示全部。数组内全部标签须精确匹配且区分大小写（ALL）；all 和 * 是普通标签字面值；[] 无标签限制；与其他筛选按 AND 组合。",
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
        self.tool = types.Tool(
            name="list_nodes",
            description=(
                "不知道节点名或组名时，第一步仅调用 list_nodes({})（或无参数）；无需用户提供 group/host，不要猜参数。"
                "仅知道精确值时才筛选；不筛选时省略整个字段，不用空串、空格、null、all 或 * 表示全部。"
                "发现可操作节点：省略全部筛选参数（无参数或 {}）时，按配置顺序返回全部节点的公开元数据。"
                "name、group 精确匹配且区分大小写；多个筛选条件按 AND 组合，tags 中所有标签均须匹配（ALL），"
                "空 tags 数组不限制标签。all 和 * 在 name/group 中均为普通字面值，不是通配符；无匹配时返回空列表。"
                "不接受 item/host 参数，不做参数归一化。客户端应先调用 list_nodes 获取节点 name，"
                "交换机可在连接前用 list_switch_command 只读查看模板白名单；再 connect_node 获得 session_id，使用 ID 执行和关闭；"
                "本工具不验证 SSH 连通性，也不返回连接信息或凭据。"
            ),
            inputSchema=_tool_schema(),
            outputSchema=ToolResult[ListNodesData].model_json_schema(),
            annotations=types.ToolAnnotations(
                readOnlyHint=True, destructiveHint=False, openWorldHint=False,
            ),
        )
        self.command_tool = types.Tool(
            name="execute_command", description=("使用显式 session_id 执行命令；服务器使用独立无 PTY exec。"
                "IOS/VRP 使用持续终端，仅接受全局策略和模板同时允许的单条只读查询；"
                "交换机仅返回查询正文，exit_code 为 null，失步后需显式重新连接。"
                "连接前可用 list_switch_command 查看模板白名单，执行仍受全局过滤约束。"),
            inputSchema={"type": "object", "additionalProperties": False,
                         "required": ["session_id", "command"], "properties": {
                             "session_id": {"type": "string", "minLength": 1, "maxLength": 128},
                             "command": {"type": "string", "minLength": 1},
                         }},
            outputSchema=ToolResult[CommandData].model_json_schema(),
        )
        self.connect_tool = types.Tool(
            name="connect_node", description=(
                "显式连接配置节点并创建新的逻辑 session_id。name 必须取自 list_nodes 返回结果，"
                "节点名全局唯一，不需要 group；不能用 host/item 替代 name。"
                "交换机在 PTY 分页初始化成功后发放独占 ID，另返回当前 mode 和 query_mode:whitelist。"),
            inputSchema={"type": "object", "additionalProperties": False,
                         "required": ["name"], "properties": {
                             "name": {"type": "string", "minLength": 1, "maxLength": 128,
                                      "description": "取自 list_nodes 返回结果的全局唯一节点名；不需要 group，不能用 host/item 替代。"}}},
            outputSchema=ToolResult[ConnectNodeData].model_json_schema())
        self.close_tool = types.Tool(
            name="close_session", description=("关闭逻辑 ID；交换机在同步且空闲时正常退出。"
                "force 局部取消该 ID 的在途命令，失步交换机直接废弃连接，远端结果可能未知。"),
            inputSchema={"type": "object", "additionalProperties": False,
                         "required": ["session_id"], "properties": {
                             "session_id": {"type": "string", "minLength": 1, "maxLength": 128},
                             "force": {"type": "boolean", "default": False}}},
            outputSchema=ToolResult[CloseSessionData].model_json_schema())
        self.privilege_tool = types.Tool(
            name="set_switch_privilege", description=(
                "仅使用 session_id 和严格布尔 enabled 切换本 ID 的 IOS 用户/特权视图。"
                "凭据由服务端管理，客户端不得提交密码或命令；不改变查询白名单。"
                "已在目标态、未配置提权或 VRP 不适用时不发送输入，返回实际 mode 和 reason。"
                "服务器会话拒绝调用；失败不重试，失步后需显式重新连接。"),
            inputSchema={"type": "object", "additionalProperties": False,
                         "required": ["session_id", "enabled"], "properties": {
                             "session_id": {"type": "string", "minLength": 1, "maxLength": 128},
                             "enabled": {"type": "boolean"}}},
            outputSchema=ToolResult[SetSwitchPrivilegeData].model_json_schema())
        self.switch_command_tool = types.Tool(
            name="list_switch_command", description=(
                "只读查看交换机当前有效模板的命令白名单，供连接前使用；不建立 SSH、不需要会话。"
                "仅接受取自 list_nodes 的全局唯一精确节点名 name，区分大小写；不能用 host/group/session_id 替代。"
                "按配置顺序返回原样字符串（包括 *），不展开，不与全局 filter 重算；"
                "查询结果不代表绕过全局过滤，执行仍须全局策略与模板同时允许。"),
            inputSchema={"type": "object", "additionalProperties": False,
                         "required": ["name"], "properties": self.connect_tool.inputSchema["properties"]},
            outputSchema=ToolResult[ListSwitchCommandData].model_json_schema(),
            annotations=types.ToolAnnotations(
                readOnlyHint=True, destructiveHint=False, openWorldHint=False,
            ))
        self.server.request_handlers[types.ListToolsRequest] = self._list_tools
        self.server.request_handlers[types.CallToolRequest] = self._call_tool
        for kind, handler in tuple(self.server.request_handlers.items()):
            if kind is not types.CallToolRequest:
                self.server.request_handlers[kind] = self._guard(handler)
        self.manager = StreamableHTTPSessionManager(
            self.server, json_response=True, stateless=True,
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
        return types.ServerResult(types.ListToolsResult(tools=[
            self.tool, self.connect_tool, self.command_tool, self.close_tool, self.privilege_tool,
            self.switch_command_tool]))

    async def _call_tool(self, request: types.CallToolRequest) -> types.ServerResult:
        """Every tools/call business and serialization failure stays in its envelope."""
        envelope = None
        try:
            envelope, result_type = await self._dispatch_tool(request)
            envelope = result_type.model_validate(envelope.model_dump())
            payload = envelope.model_dump(mode="json", exclude_none=False)
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            payload = {"ok": False,
                "operation_id": envelope.operation_id if envelope is not None else str(uuid4()),
                "data": None, "error": {"code": "INTERNAL_ERROR",
                    "message": public_message("INTERNAL_ERROR")},
                "audit_warning": envelope.audit_warning if envelope is not None else False}
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        content = [types.TextContent(type="text", text=text)]
        if (request.params.name == "list_nodes" and payload["ok"]
                and payload["data"]["nodes"] == []):
            content.append(types.TextContent(type="text", text=(
                "本次无匹配；请移除所有过滤，调用 list_nodes({}) 查看全部节点。"
                "若无过滤仍为空，则当前清单无节点，不要继续猜测 group/name/host。")))
        return types.ServerResult(types.CallToolResult(
            content=content,
            structuredContent=payload, isError=not payload["ok"]))

    async def _dispatch_tool(self, request):
        params, safe_inputs = request.params, {}
        name, args = params.name, request.params.arguments or {}
        known = {"list_nodes", "connect_node", "execute_command", "close_session", "set_switch_privilege", "list_switch_command"}
        tool_name = name if name in known else "unknown"
        models = {"list_nodes": ListNodesInput, "connect_node": ConnectNodeInput,
                  "execute_command": ExecuteCommandInput, "close_session": CloseSessionInput,
                  "set_switch_privilege": SetSwitchPrivilegeInput, "list_switch_command": ListSwitchCommandInput}
        data_models = {"list_nodes": ListNodesData, "connect_node": ConnectNodeData,
                       "execute_command": CommandData, "close_session": CloseSessionData,
                       "set_switch_privilege": SetSwitchPrivilegeData, "list_switch_command": ListSwitchCommandData}
        parsed = admission = None
        sessions = self.runner.sessions

        async def prepare(context):
            nonlocal parsed, admission
            # Missing ID has priority over legacy name, task extras and command shape.
            if name in {"execute_command", "close_session", "set_switch_privilege"}:
                if "session_id" not in args:
                    raise OperationError("SESSION_ID_REQUIRED")
                if type(args["session_id"]) is not str:
                    raise OperationError("INVALID_ARGUMENT")
                if not 1 <= len(args["session_id"]) <= 128:
                    raise OperationError("SESSION_UNAVAILABLE")
            if params.model_extra or params.task is not None or name not in known:
                raise OperationError("INVALID_ARGUMENT")
            try:
                parsed = models[name].model_validate(args)
            except ValidationError:
                raise OperationError("INVALID_ARGUMENT") from None
            for key in ("name", "group", "tags"):
                value = getattr(parsed, key, None)
                if value is not None:
                    safe_inputs[key] = list(value) if key == "tags" else value
            if name == "close_session":
                context.force = parsed.force
            if name == "set_switch_privilege":
                safe_inputs["enabled"] = parsed.enabled
            def generation():
                return (self.runner.registry.current if self.runner.registry is not None else
                        sessions.generation() if sessions is not None else
                        InventoryGeneration(1, self.catalog, {}, ()))
            if name in {"list_nodes", "list_switch_command"}:
                if sessions is not None:
                    async with sessions.state_lock:
                        context.binding = InvocationBinding(generation(), None, None)
                else:
                    context.binding = InvocationBinding(generation(), None, None)
            elif sessions is None:
                raise OperationError("INTERNAL_ERROR")
            elif name == "connect_node":
                admission = await sessions.reserve_connect(generation, parsed.name, context)
            elif name in {"execute_command", "set_switch_privilege"}:
                try:
                    admission = await sessions.reserve_execute(parsed.session_id, context, generation)
                finally:
                    # Unknown IDs and switch dialogue must never enter command audit.
                    binding = context.binding
                    if (name == "execute_command" and binding is not None and binding.node is not None
                            and binding.node.os_type not in {"ios", "vrp"}):
                        safe_inputs["command"] = parsed.command
            else:
                admission = await sessions.reserve_close(parsed.session_id, parsed.force, context, generation)
            return admission

        async def invoke(context):
            if name == "list_nodes":
                result = context.binding.generation.catalog.list_nodes(parsed)
                if not isinstance(result, ListNodesData):
                    raise TypeError
                return OperationOutcome(data=result)
            if name == "list_switch_command":
                result = context.binding.generation.catalog.list_switch_command(parsed.name)
                if not isinstance(result, ListSwitchCommandData):
                    raise TypeError
                return OperationOutcome(data=result)
            if name == "connect_node":
                return OperationOutcome(data=await sessions.activate_connect(admission))
            if name == "close_session":
                return OperationOutcome(data=await sessions.activate_close(admission))
            if name == "set_switch_privilege":
                return await self.commands.execute(admission, enabled=parsed.enabled)
            return await self.commands.execute(admission, parsed.command)

        async def finalize(context, token, outcome):
            if token is None or sessions is None:
                return
            from .sessions import SessionOperation
            if isinstance(token, SessionOperation) and outcome is not None:
                await sessions.complete_operation(token)
            else:
                await sessions.rollback(token)

        timeout = {"connect_node": self.snapshot.limits.connect_timeout_s,
                   "execute_command": self.snapshot.limits.command_timeout_s,
                   "set_switch_privilege": self.snapshot.limits.command_timeout_s,
                   "close_session": self.snapshot.limits.shutdown_grace_s}.get(name)
        envelope = await self.runner.run(tool_name, {
            "list_nodes": "list", "connect_node": "connect", "execute_command": "execute",
            "close_session": "close", "set_switch_privilege": "privilege",
            "list_switch_command": "list"}.get(name, "unknown"), safe_inputs, invoke,
            timeout_s=timeout, prepare=prepare, finalize=finalize)
        return envelope, ToolResult[data_models.get(name, ListNodesData)]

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
    """Keep process resources alive until admitted operations have finalized."""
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

# TASK-002：HTTP MCP、目标目录与操作日志基础实现设计

适用分支：`task/TASK-002`，基于 `master`。本文件仅为实现设计，不代表测试或验收已完成。

## 1. 任务概述

实现 `TASKS.md:59–66` 的六项标准：认证的官方 SDK Streamable HTTP、唯一工具 `list_nodes`、严格公开模型与稳定错误、可复用 OperationContext 和轮转 JSONL 审计。默认地址为 `http://127.0.0.1:8765/mcp`，实际监听沿用现有 `http.host/port` 配置。

遵循已确认的 `ARCHITECTURE.md` §4–6、§8.1、§8.6 和 ADR-01/02/03/07。单进程、单 worker、单 Token、静态快照，Token 代表全部 Node 权限。此次不实现 SSH、known_hosts/状态锁、并发额度、命令、过滤执行、文件传输，也不注册它们的占位工具。状态锁、SSH 额度和连接回收属于 TASK-003；本任务只提供其可接入的操作上下文和退出顺序。不增加配置项、CLI 模式、兼容别名、OAuth、stdio 或额外 HTTP API。无 UI。

### 1.1 核心术语与关系

沿用整体设计术语；下列内部结构仅细化其实现，不建立另外的术语表或 ADR 文件。

| 术语 | 本任务中的精确定义与关系 |
| --- | --- |
| Node / Group | Node 以全局唯一 name 标识，恰属于一个 Group；连接端点不参与公开身份。name、group、tags 区分大小写、不 trim、不模糊匹配 |
| ResolvedNode | TASK-001 产生的深不可变内部连接配置；Catalog 可持有但不能整体序列化，HTTP、审计不接收其对象 |
| PublicNode | 从一个 ResolvedNode 显式构造的白名单投影：name、group、tags、description、可选 os_type；没有反向解析连接信息的接口 |
| Catalog | 保持配置顺序的只读 Node 目录；公开查询与内部按 name 查找共用同一快照。列表查询无匹配不是错误 |
| OperationContext | 一次已进入工具分发的调用独占的 operation_id、UTC 开始时间、单调开始点/可选截止点、node_name、tool/operation、清理及终结状态。不是 MCP session，也不是后台任务 |
| OperationRecord | OperationContext 的 started/finished 审计投影；两行以 operation_id 关联，一次调用最多一次开始和一次完成尝试。没有 finished 可能表示崩溃或写入失败，不表示未执行 |
| ToolResult | 统一公开信封；实际结果、业务错误和 audit_warning 三者独立表达。审计完成失败不能改写实际成功或失败 |
| AuditSink | OperationRecord 的持久化边界；同实例的一把写入/轮转锁和不可自动复位的故障状态。它不拥有业务操作重试权 |

一个进程拥有一个 Catalog、AuditSink 和 OperationRunner；每个工具调用拥有一个 OperationContext。一个 MCP session 可发起多次调用，每次都重新认证，多个 session 共享相同目录和审计健康状态。

## 2. 现状与只读调查依据

| 文件与位置 | 已有事实 | 实施影响 |
| --- | --- | --- |
| `models.py:8–87` | frozen dataclass 配置；nodes 为 tuple；Token 与 known_secrets 隐藏 repr；未定义公开操作类型 | 保留配置结构，增加独立 DTO 和操作类型，不给配置增加 dump 方法 |
| `config.py:142–181,431–494` | Origin 保存原串；完整验证后生成快照；已验证脱敏正则；已知秘密去重并按长度降序保存 | 直接消费快照；不再次读取环境/JSON，不规范化 Origin |
| `app.py:10–18` | prepare 只做环境合并及配置准备 | 保持 prepare 无监听；另增加服务运行与资源装配 |
| `cli.py:35–77` | 成功路径打印“HTTP 尚未实现”后退出；安全启动错误返回 2，内部失败返回 1 | 改成功路径为运行服务器；help/version 继续提前退出，包 import 仍无 IO |
| `errors.py:5–63` | 仅启动错误，固定消息与受控 location | 扩展固定启动类别及独立公开错误类型，不复用原始异常信息 |
| `pyproject.toml:10–18` | mcp>=1.30,<2；现 dev 仅 pytest | 沿用 MCP v1 和 uv.lock；不用 FastMCP 同名第三方包或 v2 示例 |
| `tests/conftest.py:32–44` | autouse fixture 全局禁止 socket、Server.run 和 AsyncSSH 网络 | 精确放行显式标记的 HTTP/asyncio 测试，仍对所有测试禁止 AsyncSSH 网络 |
| `tests/test_cli.py:48–80` | 当前成功路径断言不创建任何资源并立即退出 | 调整为 prepare 单测与 runner 替身；新增实际 HTTP 生命周期测试，不遗留旧阶段断言 |

已只读核验当前分支及工作区；TASKS.md 和 dev_history 的既有修改属于主 agent，本任务不触碰。

### 2.1 本地官方 SDK 接口约束

以下均取自项目 `.venv/Lib/site-packages/`，不是未经核验的在线版本假设：

- `mcp-1.30.0.dist-info/METADATA:1–40`：安装的是官方 mcp 1.30.0，已依赖 Starlette、Uvicorn、AnyIO、HTTPX。本地同时存在 Starlette 1.10.0、Uvicorn 0.54.0、HTTPX 0.28.1、AnyIO 4.16.0 的 metadata；实施以现有 lock 为准。
- `mcp/server/lowlevel/server.py:138–160,440–469,498–592`：使用官方 `Server` 和类型；`request_handlers` 是现有分发表。默认 `call_tool` 会执行 `arguments or {}`，其验证错误及普通异常会拼接原始消息；不能直接依赖它满足严格安全契约。
- `mcp/server/streamable_http_manager.py:91–175`：`StreamableHTTPSessionManager(app, json_response, stateless, security_settings)`；用 `run()` 管理共享 transport，`handle_request(scope, receive, send)` 提供 ASGI；每个实例只能 run 一次。
- `mcp/server/streamable_http.py:531–549`：JSON/协议外壳验证失败会将异常文本写入 HTTP 400；必须在 HTTP 出口替换错误正文。`shared/session.py:380–395` 对已解析请求的无效方法参数返回固定 `Invalid request parameters`，但会向 root logger 写原始异常。
- `mcp/server/transport_security.py:74–94`：SDK 把空 Origin 当缺省并支持端口通配，且可能记录原始 header；本项目须在 SDK 外先做严格检查。
- `mcp/client/streamable_http.py:619–705`：使用 `streamable_http_client(url, http_client=..., terminate_on_close=True)`，提供带 Bearer 的 `httpx.AsyncClient`；不使用已弃用的 `streamablehttp_client` 兼容入口。
- `uvicorn/server.py:88–118,179–205`：serve 在 lifespan startup 成功后创建 listener；绑定失败有 lifespan shutdown。退出还需应用 finally 兜底，不能只依赖正常关闭路径。

这些是设计依据，不构成已执行 HTTP 集成测试的声明。禁止改 SDK、monkeypatch 其生产私有方法或自写 MCP 编解码器。

## 3. 实现方案：文件、边界与控制流

### 3.1 文件改动计划

以下是后续 fixer 的实施范围；本次仅写本设计文件。

| 文件 | 责任 |
| --- | --- |
| `src/ssh_mcp_server/models.py` | 保留配置 dataclass；增加 PublicNode、ListNodesInput/Data、PublicError、ToolResult[T]、OperationContext、OperationRecord 等本任务使用的核心类型，无 MCP/AsyncSSH import |
| `src/ssh_mcp_server/errors.py` | 固定 ErrorCode/消息映射、仅含安全类别的 OperationError；增加 TOKEN_INVALID、AUDIT_STARTUP_FAILED、HTTP_STARTUP_FAILED 等固定启动错误 |
| `src/ssh_mcp_server/catalog.py`（新） | 显式 PublicNode 投影、纯 AND/ALL 筛选、内部 require_node(name)；无 SDK/日志/网络依赖 |
| `src/ssh_mcp_server/ports.py`（新） | 仅 AuditSink 最小 Protocol；不提前声明尚未实现的 SSH/传输接口 |
| `src/ssh_mcp_server/audit.py`（新） | Redactor、严格审计记录编码、同步二进制文件写入与轮转、异步线程边界、故障熔断和关闭 |
| `src/ssh_mcp_server/operations.py`（新） | OperationRunner：调用登记、开始审计、验证/用例、异常分类、清理、完成审计、统一结果及退出门禁 |
| `src/ssh_mcp_server/mcp_server.py`（新） | 官方 Server 与 Streamable HTTP manager；唯一工具/schema、MCP 结果转换、纯 ASGI 认证/Origin/错误出口、SDK 日志安全输出 |
| `src/ssh_mcp_server/app.py` | 沿用 prepare；增加运行装配、资源栈、Uvicorn 单 worker 和统一停止 |
| `src/ssh_mcp_server/cli.py` | prepare 后进入服务；移除阶段成功常量及旧说明，保持参数/入口/版本与安全退出码 |
| `tests/conftest.py`、`tests/test_cli.py` | 保留配置阶段隔离保证，精确拆分 no-network 与真实 HTTP fixture，调整 CLI 成功路径测试 |
| `tests/test_catalog.py`、`test_public_models.py`、`test_audit.py`、`test_operations.py`、`test_http_security.py`、`test_http_integration.py`、`test_lifecycle.py`（新） | 下文矩阵的单测、真实 TCP/SDK 集成和故障注入 |
| `pyproject.toml`、`uv.lock` | 声明显式使用的 starlette、uvicorn、anyio 运行依赖和 httpx 测试依赖、注册测试 marker；只沿用已安装且已验证组合，不升级无关依赖 |
| `README.md` | 更新当前启动/接入、筛选、审计故障与边界说明；完整 SSH 文档仍属后续任务 |

直接依赖的版本范围限定现有主版本，并保留 lock 内版本；由实施者核验锁定组合，不在此要求换栈或新增异步测试插件。测试沿用同步 pytest + `asyncio.run()`。

### 3.2 启动顺序

1. CLI 按原契约解析路径/环境，help/version 提前返回；prepare 生成完整快照，失败不进入运行装配。
2. 在 HTTP 装配中校验 Token 可用于 Bearer header（§5.1），构造 Catalog、编译 Redactor；不读取秘密来源，不连接 SSH。
3. 安装可恢复的安全运行日志边界；创建日志父目录并打开审计文件，实际写入并 flush 固定 `service_started` 事件。创建目录/open/write/flush 任一失败都关闭已开资源，报 AUDIT_STARTUP_FAILED，返回 2，不创建监听。已成功完成的配置验证不能替代此写入证明。
4. 创建 OperationRunner、官方 Server、manager 和 ASGI app。app lifespan 进入唯一 `manager.run()`，成功后才允许 Uvicorn 绑定地址。管理器/HTTP 初始化失败清理审计并固定错误退出；不输出原始路径、配置或异常链。
5. Uvicorn 使用对象应用、一个 worker、无 reload、`lifespan="on"`、`access_log=False`、`log_config=None`、`proxy_headers=False`；不用 import 字符串重建第二份运行资源。服务版本从安装元数据读取 0.1.0，不把 SDK 版本当服务版本。
6. app 的最外层 async resource stack 必须覆盖 `server.serve()` 的正常返回、SystemExit、取消和异常，确保绑定失败等路径也清理。新增固定可识别启动错误返回 2，未分类内部启动/运行错误返回 1，正常停止返回 0；运行日志熔断本身不伪造进程崩溃。

日志和服务资源全部由单次运行拥有；一次新运行构造新 manager、runner、sink。prepare、包导入、help/version 不创建日志或 socket。

### 3.3 一次工具调用

HTTP 外层认证 → Origin → 路径/方法分发 → 官方 manager/SDK → tools/call 适配器 → OperationRunner → started 持久化 → 严格工具参数验证 → Catalog/用例 → 本次清理 → finished 持久化 → ToolResult → MCP CallToolResult。

所有 tools/call（包括参数错误、未知工具）都建立 operation_id；未知工具的审计 tool 固定为 `unknown`，不持久化用户构造的工具名。SDK 无法解析为 tools/call 的协议外壳错误不创建业务 OperationContext。初始化、ping、tools/list、GET、DELETE 不是业务工具调用，不制造 started/finished。

认证失败在审计可用时写固定 security 事件，禁止读取/记录请求正文。认证/Origin 检查不能被日志故障绕过。

## 4. 数据模型与迁移

### 4.1 公开模型

公开模型统一使用 Pydantic v2 `strict=True, extra="forbid", frozen=True, hide_input_in_errors=True`，嵌套序列用 tuple，输出转 JSON 数组；独立于配置模型。运行时输入由 SDK 解析出的 Python 对象经 `model_validate` 验证，不能依赖 Pydantic 自动类型转换。所有校验错误只转换固定类别，不格式化 ValidationError。

| 类型 | 字段与约束 |
| --- | --- |
| PublicNode | name、group、tags、description、os_type；name/group/tag 与配置 Label 的 1..128、首尾无空白规则一致；os_type 仅 linux/windows/None。序列化时仅省略 os_type=None，不能连带省略 ToolResult 的 null 字段 |
| ListNodesInput | 仅 name、group、tags。三字段均可省略；name/group 出现必须是合法 Label，tags 出现必须为 JSON 字符串数组且每项合法。显式 null、空字符串、错误类型一律拒绝。tags=[] 表示无约束；查询 tags 重复值合法，ALL 语义幂等 |
| ListNodesData | 仅 nodes: tuple[PublicNode, ...] |
| PublicError | code 为固定 ErrorCode；message 只能从固定表生成，不接受外部异常消息、原始输入或自定义诊断 |
| ToolResult[T] | 必有 ok: bool、operation_id: UUID 字符串、data: T或null、error: PublicError或null、audit_warning: bool。ok=true 时 error=null；ok=false 时 error 必有；失败允许实际部分 data |

`inputSchema` 明确只声明三个字段和 `additionalProperties:false`，无 required，name/group 为非 nullable string，tags 为 array。Pydantic 可内部用 None 表示“省略”，但 before validator 拒绝显式 null；生成 schema 时必须消除该内部表示与公开契约的差异，按上述固定三字段生成，并用测试核对 schema 与模型边界。不得增加 page、limit、match_mode、连接覆盖字段或 os_type 筛选。

PublicNode 只逐字段构造，禁止 `asdict(ResolvedNode)`、配置 dump 后删字段或捕获异常后输出 repr。公开元数据是管理员主动提供的信息，不扫描 host/username 的字面值来篡改 name/tags/description；管理员不得在公开元数据写连接凭据。隔离保证是字段边界与固定错误，不承诺自动识别管理员主动写出的所有秘密。

### 4.2 内部操作与错误

OperationContext 使用每次调用独立的 dataclass：operation_id=uuid4、started_at=UTC aware datetime、started_monotonic、deadline_monotonic: float|None、node_name: str|None、tool/operation（受控枚举）、独立 AsyncExitStack/清理登记、终结状态。list_nodes 的 node_name 永远为 null（name 只是查询过滤），deadline 为 None；后续命令/传输从进入 OperationRunner 时计算截止点，排队/建连不能重置预算。

提供 `remaining_s()`：无截止点返回 None，否则返回 max(0, deadline-now)。上下文不持有 Token、ResolvedNode、环境映射或 SDK request/session；不能跨调用复用。清理 callback 不进入日志；清理和 finished 各至多执行一次，使用显式状态而非异常字符串推断。

新增全部整体设计 §6.3 的 ErrorCode 与固定中文消息表，作为后续模块的共同契约：INVALID_ARGUMENT、NODE_NOT_FOUND、COMMAND_REJECTED、SSH_CONNECT_FAILED、SSH_AUTH_FAILED、HOST_KEY_CHANGED、HOST_KEY_STORE_FAILED、OPERATION_TIMEOUT、OUTPUT_LIMIT_EXCEEDED、REMOTE_EXIT_NONZERO、EXECUTION_FAILED、LOCAL_IO_FAILED、REMOTE_IO_FAILED、PATH_NOT_FOUND、TARGET_EXISTS、PATH_TYPE_CONFLICT、RECURSIVE_REQUIRED、UNSUPPORTED_FILE_TYPE、PROTOCOL_UNAVAILABLE、SCP_PATH_UNSUPPORTED、AUDIT_UNAVAILABLE、SERVICE_STOPPING、INTERNAL_ERROR。

当前公开路径主要使用 INVALID_ARGUMENT、AUDIT_UNAVAILABLE、SERVICE_STOPPING、INTERNAL_ERROR；Catalog.require_node 供后续实际操作使用 NODE_NOT_FOUND。未知工具返回 INVALID_ARGUMENT；查询无匹配返回成功空数组。OperationError 仅保存安全 code，可附已知类型的实际部分 data，不保存原始异常/输入。不增加公共 debug/details/traceback 字段。

### 4.3 审计模型

OperationRecord 为固定字段结构，不能接收任意 dict 或调用者提供的键：

- 通用：event=`started|finished`、operation_id、started_at、recorded_at（UTC ISO 8601）、node_name、tool、operation。
- 输入：inputs 为各工具明确允许的投影；list_nodes 仅 name/group/tags；未来命令仅 command，传输仅 local_path/remote_path/protocol/recursive/overwrite。不保留未知参数、完整 SDK request、配置、HTTP headers、输出或文件内容。
- 完成：duration_ms（单调差值取非负整数）、success、error_code、exit_code、partial、files_transferred、directories_created、bytes_transferred、skipped_links。未适用字段为 null；started 的完成字段为 null。

OperationRunner 向审计投影器提供明确输入字段和结果摘要，禁止直接 dump ToolResult.data。list_nodes 的结果摘要可仅记录节点数量，不记录全部 PublicNode。未来 callback 的结果 data 即使包含 stdout/stderr，也不会被通用审计遍历。

输入校验失败时，只提取可安全识别且类型正确的已声明字段；字段值不合法则省略，不保存原始对象或未知键。无有效参数可记 inputs={}；错误类别仍记 INVALID_ARGUMENT。node_name、filters 和其他用户/管理员可控字符串也必须经过审计脱敏。

另定义固定 ServiceRecord（service_started）和 SecurityRecord（http_auth_rejected/http_origin_rejected、recorded_at、固定结果类别）；均无 body/header/URL/query/session/client 信息，不冒充业务 OperationRecord。

没有数据库迁移，不改静态 JSON 形状或现有快照字段。新 JSONL 由运行时创建；备份是本地审计文件，不是新产品存储接口。

## 5. 接口定义与 HTTP 行为

### 5.1 Bearer 与 Origin

用纯 ASGI middleware 包裹整个应用，认证位于最外层，不用 BaseHTTPMiddleware 缓冲 SSE。对所有 HTTP 方法、任何路径先检查认证（包括无效路径和不支持方法），避免路由/重定向先行；lifespan 不走 HTTP 认证。

1. 读取 ASGI 原始 header 列表，Authorization 恰好一个；重复、缺失、空、Basic、逗号拼接、多凭据、控制字符等均拒绝。
2. scheme 大小写不敏感，凭据区分大小写；scheme 后按 Bearer 的一个或多个 ASCII SP 分隔，凭据必须完整符合 token68（`[A-Za-z0-9._~+/-]+` 后可跟 `=`），禁止 tab、首尾额外空白或任意 Unicode。不得对凭据 strip、大小写转换或接受 query Token。
3. 以 ASCII bytes 使用 `hmac.compare_digest` 比较配置值；格式失败与值不匹配统一 HTTP 401、固定正文、`WWW-Authenticate: Bearer`，无异常诊断或原始 Header。
4. TASK-001 仅保证非空 Token，本任务在装配、监听前检查配置 Token 符合同一凭据语法；不合法给固定 TOKEN_INVALID，不能启动一个永远无法合法认证的服务。不改变 prepare 的已有非空/环境优先规则；README 明示 Token 需使用合法 ASCII Bearer 字符，不静默清洗或扩展兼容格式。
5. 认证成功后检查 Origin。header 缺省允许；恰好一个且原始值精确等于快照 allowed_origins 中的一个条目才允许。存在但空值、字面 null、重复 header、逗号列表、无效 URL、不在名单均 403。比较前不 trim、补端口、去末尾 `/`、折叠大小写、IDNA 或 scheme 转换。
6. 认证失败优先 401，即使 Origin 也错；有正确 Token 才可能返回 Origin 403。未认证正文不被读取，安全事件写入失败不能改变 401/403 或放行请求。
7. 不安装 CORSMiddleware，不返回 Access-Control-Allow-Origin/通配允许头；OPTIONS 也先检查认证及 Origin，再固定 405，无匿名 preflight 例外。不把 MCP-Session-Id 作为 Token，也不根据 session 缓存认证结果。

SDK security_settings 使用已有 `TransportSecuritySettings`，设置 allowed_origins 为配置原串、不加入通配；外层负责空值/重复严格规则。启用其 Host 防护，allowed_hosts 仅从配置监听地址/端口构造精确 authority（IPv6 加方括号），loopback 监听允许相同端口的 loopback authority；通配绑定时仅增加本机 loopback authority，不增加 `*`。不引入新 Host 配置或远程部署能力。SDK 的 Host 错误保留状态 421，正文同样清洗。测试使用实际请求的监听 authority。

### 5.2 HTTP 路由与官方 transport

唯一精确路径 `/mcp`，关闭自动末尾斜线重定向；`/mcp/` 和其他路径为固定 404。路由绑定 ASGI callable，POST、GET、DELETE 交给 manager，其他已认证方法固定 405 并声明 Allow；HEAD 不隐式获取 GET/SSE。使用 Starlette Route/Router 的 ASGI 类端点，不能把 ASGI 函数误当 Request→Response 端点。

manager 采用 `stateless=False, json_response=True, event_store=None`。POST 工具结果采用 SDK JSON 响应；GET 仍为标准 Streamable HTTP SSE，DELETE 结束 SDK session。不提供旧版独立 `/sse`、`/messages`，不提供 session 恢复存储或重放。SDK 默认请求大小上限与 session 管理保留，不另增配置旋钮。

外层认证先于 manager 的 body limit、session 查找和协议校验，因此 initialize、notifications/initialized、tools/list、tools/call、ping、后续 POST、GET（含重新连接/Last-Event-ID）、DELETE 全都经过同一检查。正确 Token 下的 SDK 协议错误保留其 HTTP 状态，不能被映射为业务 HTTP 500。

### 5.3 SDK 工具绑定及安全错误边界

选择官方 low-level Server，注册 tools/list，只公开一个 `Tool(name="list_nodes", inputSchema=..., outputSchema=...)`；注解可声明 readOnlyHint=true、destructiveHint=false、openWorldHint=false。outputSchema 为完整 ToolResult[ListNodesData]，含失败/null 分支，不是裸 nodes。

直接通过 SDK 已有 `request_handlers[types.CallToolRequest]` 注册接收完整 typed request 的适配器，返回 `types.ServerResult(types.CallToolResult(...))`；不经过默认 `call_tool` 的 truthy 参数归一化或自动异常文本返回。只在 arguments 缺省或 None 时取空对象，空数组等错误容器由 SDK/严格模型拒绝，绝不 `arguments or {}`。SDK CallToolRequestParams 中的 task/额外执行扩展不启用；不把它们当业务参数或接受连接覆盖，业务 arguments 只按唯一 schema 处理。

OperationRunner 返回后，仅对公开 DTO 执行 JSON dump，构造 `CallToolResult(structuredContent=envelope, content=[TextContent(type="text", text=同一信封的JSON)], isError=not envelope.ok)`。两种 content 必须一致，不能遗漏失败结构、审计警告或 null 字段。返回完整 CallToolResult 后 SDK 不再替本项目验证 outputSchema，故构造和模型验证必须在返回前完成，并有契约测试。

安全边界分层处理，禁止“打印异常后脱敏”的兜底：

- 工具参数 Pydantic 错误→INVALID_ARGUMENT；普通用例/投影/结果构造异常→INTERNAL_ERROR；只使用固定消息。所有工具适配和结果转换也必须有普通 Exception 安全兜底，不让 SDK 默认 `str(err)` 生效。
- tools/list 等非工具 handler 的普通异常转换为 `McpError(ErrorData(code=INTERNAL_ERROR, message=固定描述, data=None))`；已注册 handler 统一包安全守卫，包含 SDK 默认 ping，不提供原始异常链。
- ASGI 出口拦截所有 HTTP 状态 >=400 的响应：延迟发送 start，丢弃其后原正文，输出状态对应的固定 text/plain 正文，重建 Content-Type/Length，保留必要的安全 Allow/WWW-Authenticate，不反射其他错误头值。保留 400/401/403/404/405/406/413/415/421/500/503 等状态；不解析或手写 JSON-RPC。
- ASGI 子应用普通异常若尚未发送 start，固定 HTTP 500；若响应已开始，只安全终止流并警告，不能发第二组响应或伪造成功。不缓冲/改写成功 JSON、SSE 数据和真实后续命令输出。
- 已解析的方法参数错误在 SDK shared/session 返回固定协议错误；异常注入测试必须覆盖这一层。禁止 SDK 原始 logging 输出流入 stderr/审计：§6.4 管理 root 与第三方 logger，HTTP 错误出口不是日志脱敏的替代品。

错误状态过滤仅清除 SDK HTTP 错误展示，不修改协议编解码。所有请求解析、初始化、session、JSON-RPC 方法路由与响应编码仍由官方 SDK 负责。

### 5.4 内部最小接口

| 接口 | 语义 |
| --- | --- |
| `Catalog(nodes: tuple[ResolvedNode, ...])` | 一次构造只读目录和 name 索引；`list_nodes(query: ListNodesInput) -> ListNodesData`、`require_node(name: str) -> ResolvedNode` |
| `Redactor(known_secrets: tuple[str, ...], patterns: tuple[str, ...])` | 启动编译；`redact(text: str) -> str`；不接收 ConfigSnapshot/密钥 bytes |
| `AuditSink.append(record: AuditRecord) -> None`（async Protocol） | 返回表示完整写入及 flush 成功；失败抛固定 AuditUnavailable，不携带底层错误；实现负责原子健康门禁 |
| `AuditSink.available`、`AuditSink.aclose()` | 只读健康状态；close 幂等并等待实际在途文件操作结束；关闭后拒绝 append |
| `OperationRunner.run(..., invoke: Callable[[OperationContext], Awaitable[OperationOutcome[T]]]) -> ToolResult[T]` | 传入固定 tool/operation、显式输入投影、可选 node_name/timeout；验证与具体用例在 invoke 内，started 成功后才调用 |
| `OperationOutcome[T]` | 实际 data、安全 error 或成功；只供 runner 使用，不带 operation_id/audit_warning，防止各工具各自实现审计策略 |
| `OperationRunner.begin_stopping()`、`aclose(deadline: float)` | 同步关闭新业务入口，等待/取消本实例登记的调用并完成本地清理 |
| `create_mcp_app(runtime) -> ASGIApp` | 只用成功装配的 Catalog/runner/HTTP配置和 Token，创建 SDK server/manager；不读文件或环境 |
| `app.serve(snapshot: ConfigSnapshot) -> None`（async） | 装配资源、驱动官方 HTTP server；CLI 用一次 asyncio.run 调用 |

不设通用事件总线、插件注册器、运行时服务定位器或工具自动发现。后续工具复用 runner/DTO/错误表，在 app 装配真实依赖。

## 6. 关键逻辑与精确边界

### 6.1 Catalog

按快照 tuple 顺序遍历；依次检查 `name is None or node.name == name`、`group is None or node.group == group`、`all(tag in node.tags for tag in query.tags)`，全部为真才投影。空 tags 的 all 为真；重复查询标签不改变结果。name/group 的大小写、中文及合法内部空格原样比较，不排序、不去重返回节点。

未知 name/group、互相矛盾的条件、合法但不存在的 tag 都成功返回 nodes=[]；空配置目录同样成功。`require_node` 对后续操作的未知 name 才抛 NODE_NOT_FOUND，不能把它误用于列表筛选。

### 6.2 OperationRunner 状态与审计故障

runner 负责运行状态 accepting/stopping/closed，sink 负责 available/faulted/closed。sink 任一写入/轮转失败进入 faulted，只能重建实例恢复；磁盘随后变可写也不能自动恢复。

| 场景 | 实际用例是否调用 | 公开结果与后续行为 |
| --- | --- | --- |
| 服务 stopping/closed | 否 | 新 UUID，SERVICE_STOPPING；不尝试 started |
| sink 已熔断/关闭 | 否 | AUDIT_UNAVAILABLE；audit_warning=false，表示未发生完成记录失败 |
| started 写/flush/轮转失败 | 否 | AUDIT_UNAVAILABLE；本次不调用 invoke，不伪造 finished；sink 熔断并固定 stderr 告警 |
| started 成功，参数无效/未知工具/用例异常 | 否或实际已失败 | 生成稳定失败，仍尝试 finished；参数错误不会执行 Catalog/未来远端用例 |
| finished 成功 | 保留已发生行为 | 返回真实成功/失败及 data，audit_warning=false |
| finished 写/flush/轮转失败 | 保留已发生行为 | 返回原 ok/data/error，audit_warning=true；固定 stderr 告警，sink 熔断，所有后续新工具调用拒绝到重启 |
| 另一调用已 started 后发生熔断 | 已准入调用继续 | 不撤销在途操作；仍允许其尝试 finished，记录即使后来成功也不清除熔断；当前调用的 audit_warning 取决于自己的完成记录是否失败 |

开始准入的健康检查和 started 写入共用 sink 写锁，是并发准入的线性化点。不能先检查 available、释放锁、稍后再无条件执行。runner 的 stopping 检查/登记在事件循环内无 await 地完成；stopping 后不登记新用例。完成审计允许已准入调用在 faulted 状态尽力写一次，开始/security 不再不断尝试；不能把“文件又能写”当恢复。

一次结果先固定，再完成审计。正常 invoke 异常统一分类；清理失败在未产生实际结论时为 INTERNAL_ERROR，已有真实结果则保留，另发固定清理告警；绝不能在副作用成功后返回“未执行”的语义。若 DTO 构造本身失败只能返回固定 INTERNAL_ERROR，但仍禁止重放并尽力完成失败审计。

OperationContext 的清理栈先释放本次资源，再记录 finished；完成记录包含本地清理耗时。取消也执行同一 finally：本地时限到期映射 OPERATION_TIMEOUT；服务停止取消用 SERVICE_STOPPING；客户端取消用 EXECUTION_FAILED 作为审计安全类别，然后继续传播取消，不伪造客户端已收到 ToolResult。取消清理和最终审计以受控 shield 完成一次；不吞 KeyboardInterrupt/SystemExit 为普通业务成功。

### 6.3 JSONL、轮转及线程边界

使用一个专用 sink，不使用 logging.Handler 默认吞异常的 emit/handleError，也不使用异步日志队列。同步文件内核由单一 threading.Lock 覆盖健康检查、轮转、write、flush；通过受管理的 `asyncio.to_thread` 调用，避免阻塞事件循环。

- 每条记录先转固定原始结构，对允许的字符串字段脱敏，再 `json.dumps(ensure_ascii=False, allow_nan=False, separators=(",", ":"))`，UTF-8 编码并附恰好一个 `\n`；正文换行被 JSON 转义，不能伪造新行。write 检查实际字节数，必须完整写入并 flush 才成功；不默认逐条 fsync，不宣称断电持久性。
- 使用二进制 append，轮转以 UTF-8 实际字节数计算。当前文件非空且 size+新行字节数 > max_bytes 时，在写该行前轮转；恰等于上限不轮转。单条超大记录完整写入独立活动文件，不切半或丢字段，所以下限配置小于一条记录时允许该文件临时超限。
- backup_count=N>0：关闭活动句柄，删除最老 `.N`，从大到小移动 `.i`→`.i+1`，活动文件→`.1`，重新打开活动文件，再写；备份数不超过 N。任何删除/移动/重开失败都熔断，不降级继续写旧句柄。
- backup_count=0：达到阈值时关闭并截断活动文件后写新行，不创建备份；明确这表示不保留旧轮转内容，不等同于无限追加。它是现有非负配置的实现语义，不新增开关。
- 启动若活动文件非空且末尾不是换行，安全拒绝启动，要求管理员停服保留并处理不完整尾行；不自动补换行把损坏尾部伪装为完整审计。IO 故障期间可能留下半行/部分备份，这是持久化失败边界，不能承诺事务轮转。
- 每个 append 的线程任务被 sink 追踪。调用者取消不能遗留“线程仍写、资源已关闭”的竞争：shield 等待该次文件动作落定，再传播取消；close 等待在途动作、flush/close，最后清空追踪，幂等。
- 关闭阶段 flush/close 失败只发固定警告，不覆盖已返回的业务结果；已不可用的服务仍完成其余资源清理。没有业务完成结果时启动/退出错误按固定生命周期类别报告。

### 6.4 脱敏与安全运行日志

Redactor 只使用快照 known_secrets（Token、全部已声明密码/passphrase 的实际字面值，包含被覆盖的声明）和 logging.redact_patterns；不持有整份配置。先按现有长度降序用字面替换秘密，再依配置顺序以 `re.sub` 的函数 replacement 将每个完整匹配替换为 `[REDACTED]`。函数 replacement 防止反斜杠被当回引用；不添加正则 flags，不输出规则。

替换对重叠秘密采取最长优先，匹配输入区段后将占位符作为受保护片段，避免较短秘密再次替换已生成的 `[REDACTED]` 而破坏标记。配置正则依顺序作用于待处理文本，替换产物同样作为受保护标记；测试覆盖“秘密本身等于占位符片段”和相邻/重叠秘密。目标是输入秘密匹配均被替换，不通过修改实际命令/路径或业务返回数据完成脱敏。

仅处理固定审计字段中的字符串及其数组，不接收任意键/对象，不记录 exception repr、ResolvedNode、私钥 bytes/路径、环境、HTTP Header、session、完整 ToolResult。私钥内容不在 known_secrets 字面量集合中，其隔离靠从未进入日志数据流；不把该集合描述为能识别任意私钥文本或未知秘密。

运行终端日志也需要独立边界：进入 serve 前暂存并替换 root 及 mcp/uvicorn/asyncssh 等已用第三方 logger 的 handler/propagate/level，终端仅保留受控 handler；关闭 access log。受控 handler 对第三方及 root LogRecord 仅按 severity 输出固定运行事件，丢弃 msg/args/extra/stack_info/exc_info，不调用 getMessage，不格式化原异常。项目警告也使用固定枚举消息（如“审计写入失败；后续操作已停止，请修复后重启。”），不借用任意字符串 escape 通道。退出恢复之前 logger 状态，避免重复 handler 和测试间污染；不将运行诊断混入 JSONL 操作流。

已知秘密脱敏不能证明任意未知命令秘密都安全。审计不保存输出；后续工具向 Agent 返回的真实 stdout/stderr 不应用此日志 Redactor。网关生成错误始终固定描述，不从远端/SDK异常中摘取“看起来安全”的片段。

### 6.5 停止与资源释放

app 驱动的 Uvicorn Server 使用最小子类，在 public shutdown 入口先调用 runner.begin_stopping，再调用 SDK HTTP server 原有 shutdown；不覆写 MCP 私有生命周期。启动/异常 finally 也调用 begin_stopping，保证异常退出同样关门。

由关闭触发时计算一次 `now + limits.shutdown_grace_s`，Uvicorn 的 graceful shutdown 与 runner 等待使用同一预算，避免分别等待完整宽限期。先停止接受新连接/新业务调用；等待已登记调用到该截止点，再取消尚未完成调用并执行其本地清理与审计 finally；接着退出 manager.run 关闭 sessions/GET SSE/其 task group；最后关闭 sink、恢复日志配置。

资源栈的退出顺序必须确保审计比所有操作活得更久，不能先关日志再让取消中的调用写 finished。不依赖所有客户端主动 DELETE 或关闭 GET。管理器实例不复用；重启后创建全新健康状态，不提供热恢复工具。

操作清理/线程文件 IO 在普通本地文件系统上必须落定，测试不得有遗留任务/线程写入；Windows 文件句柄关闭后能 rename/delete 日志。底层文件系统若永久阻塞，不承诺 Python 能在宽限期内强杀正在执行的同步 IO；宽限期是业务等待预算，不是任意内核故障的硬实时保证。

## 7. 测试要点与证据计划

本次未执行安装、构建或测试。后续由 fixer 编码、test-runner 执行；全部 fixture 使用 tmp_path、假 Token/凭据、运行时生成密钥，不连接生产目标或开发者环境。

### 7.1 分层自动化矩阵

| 测试族 | 场景与关键断言 |
| --- | --- |
| PublicNode/ToolResult | 公共字段集合严格等于白名单；os_type 未设时省略；信封 null 字段保留；extra/type 错误拒绝；成功/失败不变量及完整 outputSchema 一致；structuredContent 与 content JSON 相等 |
| Catalog | name/group 大小写精确；中文、内部空格；单/多 tags ALL；AND 交集；tags=[]、重复查询标签、无匹配、空目录；保持 Group/Node 配置顺序；require_node 的未知名称才为 NODE_NOT_FOUND |
| 参数约束 | 缺省参数成功；显式 null、空 Label、首尾空白、超长值、数字/布尔/list错容器拒绝；host/port/username/password/private_key 及任意未知字段拒绝；schema additionalProperties=false；注入值和未知键不能出现在错误/日志 |
| 每类认证 | initialize POST、initialized notification POST、tools/list POST、tools/call POST、ping POST、GET、GET reconnect/Last-Event-ID、DELETE、OPTIONS/HEAD/其他方法、未知路径；逐一覆盖缺失、错误scheme、空/格式错/不匹配/重复 Authorization、正确 Token。错误均401，body不被读取；大小写scheme允许、credential大小写敏感 |
| session 不是认证 | 先正确认证取得真实 session ID，再以该 ID 配缺失/错误 Token 调用POST/GET/DELETE仍401；更换/过期session仅正确认证后才到SDK404；无Token且错误Origin优先401 |
| Origin | 无 Origin 通过；配置原串通过；默认空名单拒绝任何存在的 Origin；空/null/重复/列表/非法及不在名单403；scheme/host大小写、显式默认端口、末尾斜线、空白不同均不命中；所有方法采用相同门禁，无 CORS 允许头 |
| SDK/HTTP 校验 | 畸形JSON、错误JSON-RPC外壳、无效initialize参数、tools/call方法参数类型错、错误Content-Type/Accept、非法协议版本、未知session；HTTP错误正文固定、SDK方法参数错误安全；未知method/工具不回显输入。分别捕获客户端、stderr和JSONL做泄露断言 |
| 审计字段/JSONL | service/security事件与业务记录区分；同id started→finished，UTC字段可解析，duration非负，success/error正确；参数无效、未知工具、用例异常同样审计；换行/中文/反斜杠只形成一条可JSON解析记录 |
| 脱敏 | Token/密码/passphrase、被覆盖声明秘密、重叠/相邻/短秘密与标记片段；多条正则顺序、flags、完整匹配/捕获组；无效表达式监听前失败；正文/字段未知键带secret不持久化；秘密和正则均不被打印 |
| 输出隔离 | 合成 OperationOutcome 含 stdout/stderr、文件内容及秘密；ToolResult 保留模拟真实data而JSONL只写白名单摘要；红action不改变传入callback的原命令/路径，错误从不返回底层诊断 |
| 字节轮转 | UTF-8中文跨阈值、恰等于阈值、空活动文件、单记录超限、N备份保序、backup_count=0无备份/截断；多协程并发记录不交错，每行完整；rename/unlink/open/write/短写/flush分别注入失败 |
| 故障策略 | 启动 mkdir/open/首写/flush失败不调用监听；started失败callback计数0；finished失败保留成功及失败/部分结果，warning=true，后续list_nodes/合成操作都拒绝；模拟磁盘恢复仍不解熔断，新实例才可恢复；不自动重试callback |
| 并发故障 | 用Event/Barrier让A已started、B完成失败、C随后准入；A可继续完成，B保留真实结果，C不得进入callback；started失败和轮转失败也按同一锁拒绝新准入，无竞争下绕过 |
| 生命周期 | 启动中途失败/绑定失败/正常退出/客户端断开/取消/服务宽限到期；清理与finish至多一次；在途日志线程落定后close；开放GET/SSE可关闭；退出后日志可rename/delete、端口可重新监听，无应用登记任务泄漏、重复logger或manager复用 |
| 功能范围 | SDK tools/list只含list_nodes，无额外HTTP路由、无stdio/节点维护/命令/传输占位；没有SSH connect/listen调用或known_hosts文件创建；配置与版本/入口回归通过 |

泄露断言使用唯一 host、username、秘密、私钥路径/内容、异常 sentinel；非默认端口按字段/诊断上下文核对，不能对公共 JSON 的任意数字作“端口子串完全不存在”断言（duration/count 可能合法同值）。公开元数据测试不主动填入连接秘密后再要求模型猜测删除。

### 7.2 真实本机 TCP + 官方 SDK 集成

`tests/conftest.py` 注册 `http_integration` 和必要的 `async_runtime` marker，替换当前按模块名硬编码的网络例外：默认仍禁止 socket/Server.run；显式运行时 marker 允许事件循环自身 socket；只有 http_integration 允许本机 HTTP监听和官方 Server.run。AsyncSSH connect/listen 对全部标记仍禁止。配置/秘密/cwd隔离始终保留。

同一测试场景在 `asyncio.run()` 内启动真实 Uvicorn + 实际 ASGI app，使用 loopback 动态空闲端口减少冲突（HTTPConfig测试快照/测试server socket内部注入，不让产品配置port=0通过）。用有界 Event/启动状态观察确定 readiness，不用盲目sleep，也不增加健康端点。启动失败要立即结束测试而不是等固定超时。

用真实 `httpx.AsyncClient(headers={"Authorization": "Bearer <测试Token>"}, trust_env=False)` 与官方 `streamable_http_client(..., http_client=client)`，嵌套 `ClientSession`，执行 initialize、list_tools、call_tool("list_nodes", ...)，核对schema、信封及JSONL started/finished。SDK退出时真实DELETE，主动GET/SSE建立与关闭也留证。成功集成不能用 ASGITransport/TestClient/mock Server.run 替代。

用HTTPX裸HTTP请求补齐初始化通知、GET/重连、DELETE、错误头/正文矩阵；合法请求优先用官方 mcp.types 构造后序列化。至少一组完整服务运行覆盖正确Token+白名单Origin，另一组验证默认无Origin。另单独验证未覆盖配置时host/port默认值确为127.0.0.1/8765、路径固定/mcp；动态端口集成不冒称已占用默认端口实测。

公开与日志异常注入至少包含：Catalog查询抛含host/username/secret的异常；严格模型验证错误输入含sentinel；SDK HTTP外壳校验；SDK已解析方法参数校验/root警告；schema/结果投影构造异常；ASGI子应用发送前/发送后异常；审计各IO阶段失败。故障测试使用边界替身注入但HTTP→SDK→工具实际路径保持运行；合成副作用callback只用于证明共享runner策略，不注册额外生产工具或冒充SSH集成。

测试结束有界请求服务停止并await服务任务，关闭SDK/HTTP客户端和所有fixture资源。生产停止路径不依赖测试专用关闭路由。端口冲突、不支持Windows行为等须报告实际原因，不静默skip核心HTTP验收。

### 7.3 回归与交付验证

配置回归仍证明 prepare 的无网络/无文件创建性质；CLI成功测试用serve替身核对传入同一快照，真实持续服务行为由HTTP集成证明。help/version继续不做配置/秘密IO。缺Token、无效正则、无效Bearer语法和审计启动失败均以监听入口调用计数0及安全退出码留证。

实施完成后运行本任务新增矩阵及现有测试、项目既有构建检查；若依赖声明改变，验证lock可复现且保留当前主版本。记录Windows/Python/SDK版本和实际测试结果，不能把本设计的计划写成已通过。TASK-006负责最终四工具/SSH目标/发布产物综合证据。

## 8. 六项验收标准逐项映射

| TASKS.md标准 | 设计覆盖 | 必须提交的实施证据 |
| --- | --- | --- |
| 1：默认127.0.0.1:8765/mcp；真实SDK初始化/list_nodes；所有请求Bearer；无服务Token不启动 | §3.2、§5.1–5.3、§7.1–7.3 | 真实loopback TCP官方客户端测试；默认配置断言；每类HTTP认证矩阵；缺Token/非法Token监听未调用 |
| 2：Origin缺省/精确白名单/非法；无通配CORS；session不能替代认证 | §5.1–5.2、§7.1–7.2 | 精确比较差异/重复与空header矩阵；无CORS允许头；已有session错误Token的POST/GET/DELETE401 |
| 3：公开白名单、精确AND/ALL筛选、空结果、严格schema、连接隔离 | §4.1–4.2、§5.3、§6.1、§7.1 | DTO字段/schema快照或契约断言；完整查询矩阵；额外参数拒绝；客户端/终端/日志sentinel注入证据 |
| 4：操作时间/name/工具/脱敏输入/耗时/结果；无输出/文件内容；已知秘密/正则/JSONL/轮转/成对记录；坏正则拒启动 | §4.3、§6.2–6.4、§7.1 | 实际JSONL解析及字段断言；重叠秘密与规则顺序；字节轮转含backup=0；started/finished关联；坏正则无监听 |
| 5：启动失败拒绝、开始失败不执行、完成失败保真+warning+重启前熔断、无副作用重放 | §3.2、§6.2–6.3、§7.1–7.2 | 各IO阶段异常注入；callback计数；实际成功/失败/部分data保留；并发准入边界；磁盘恢复仍拒绝、新实例恢复 |
| 6：停止释放日志/生命周期；HTTP/工具/异常脱敏；无额外HTTP/stdio/节点维护 | §3、§5.2–5.3、§6.4–6.5、§7 | 停止及失败清理、Windows句柄释放、开放GET/取消与logger恢复测试；完整泄露矩阵；tools/list及唯一HTTP路径核查 |

本任务的远端操作故障策略以共享runner合成callback证明，不实现SSH；后续工具必须复用相同runner并补真实适配器测试。

## 9. 任务内决策、代价与风险

### 9.1 官方low-level SDK +显式工具分发表

背景：SDK默认工具包装会把falsey arguments变成空对象，并返回校验/异常原文。备选：FastMCP自动注册后逐层覆盖错误；自写协议；官方low-level SDK的typed handler。决策：采用现有官方Server、typed request_handlers与manager，自有严格验证和固定错误，SDK继续负责协议。代价：手动维护唯一工具schema/输出转换与契约测试；升级SDK前必须核对这些接口。没有引入v2或同名兼容框架。

### 9.2 外层认证/Origin与HTTP错误正文出口

背景：每类请求必须认证，SDK默认Origin与错误展示不满足本任务。备选：只检查工具调用、用session代认证、解析并重写JSON-RPC、纯ASGI边界。决策：纯ASGI认证先行，精确Origin，再复用SDK；HTTP错误正文统一固定，不碰成功协议数据。代价：需要维护小型ASGI状态机、已开始响应的安全关闭及真实SSE测试；终端诊断刻意省略底层细节。

### 9.3 同步可靠审计边界与不可自动恢复熔断

背景：logging默认可能吞写入错误，完成日志失败又不能撤销副作用。备选：best effort/队列日志、自动重放、同步锁保护文件。决策：显式append+flush、单锁字节轮转、线程边界；开始失败不调用，完成失败保真并熔断。代价：每次工具调用有两次本地写入延迟；单条超大记录可超文件阈值；磁盘修复需重启；轮转不是文件系统事务。

### 9.4 精确模型与数据流脱敏

背景：通用dump/异常文本/任意递归日志容易泄露连接值。备选：整体配置排除字段、全局字符串替换所有输出、独立白名单DTO与审计投影。决策：独立模型、固定错误和有限日志输入；只改审计文本，不改未来真实命令输出。代价：各新工具需显式提供审计摘要；管理员误写公开元数据、未知秘密、恶意复杂正则不在自动识别保证内。

### 9.5 偏离与待确认事项

- 无需用户裁决的关键歧义，未偏离整体设计；不需改ARCHITECTURE、TASKS或历史，不需ui-designer。
- Token语法的监听前校验、backup_count=0不保留旧内容、单条超限记录、严格显式null/重复header等为现有契约的内部实现细化，已给出可测行为；没有新增配置或兼容入口。
- 不提前获取known_hosts锁；该资源尚不存在，其实现属于TASK-003。这是按已确认任务边界分期装配，不是取消整体单写者要求。
- 已有整体文档仍含“草案”文字，但TASKS.md:26已确认，不因此重开整体审批。主分支沿用用户明确的master。
- SDK/root logger的全局状态必须由运行实例还原；HTTP集成测试不能并行在同进程中运行多个拥有全局日志配置的服务。产品本就单进程单实例，不增加多实例全局配置协调系统。
- 已解析协议错误使用SDK固定消息，而HTTP错误正文由ASGI替换；升级后若任何路径新增输入回显，契约/异常注入测试应阻断升级，不将其降级为可接受泄露。
- 任意内核IO永久阻塞、进程崩溃及断电不能保证finished/轮转原子性；不因审计失败重放业务动作。未知秘密与正则复杂度边界遵循整体设计，不增加沙箱或额外基础设施。

## 10. 建议实施顺序

1. 增加独立DTO/固定错误、Catalog和严格schema契约测试；保持配置快照及prepare行为。
2. 实现Redactor与审计记录白名单，再实现单锁JSONL/字节轮转/线程关闭/熔断；先覆盖真实文件及每阶段故障注入。
3. 实现OperationRunner/OperationContext、结果保真、取消/清理与准入竞争测试；用合成callback证明不执行/不重放。
4. 基于本地SDK实现唯一工具、typed分发与MCP信封转换、ASGI认证/Origin/HTTP错误出口、安全运行logger；补协议校验与错误注入测试。
5. 装配app/Uvicorn生命周期和CLI持续运行，调整旧fixture/CLI阶段断言；补启动拒绝、绑定失败、取消、开放GET及资源释放测试。
6. 执行真实loopback官方SDK集成和完整HTTP认证矩阵，补README/直接依赖声明与lock一致性，由test-runner提供全量回归/构建及逐项证据，再交审查。

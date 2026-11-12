# ssh-mcp-server 整体程序设计

初始设计：2026-11-03；前次扩展：2026-11-10；本次修订：2026-11-12。

**修订状态：已于 2026-11-12 确认，待实施。** 用户已确认本次整体设计修订、实现细节及 TASK-011~013 拆分，并授权录入需求和提交文档。目标行为由后续任务实施、验证和验收；当前版本仍为 `0.1.0`，主分支为 `master`。无 UI。

生效顺序：本次目标设计取代旧文件传输、按 name 隐式执行、每节点单连接租约池与旧操作 semaphore 规则；历史 ADR 和 TASK-001~010 只保留沿革，不与目标规则并列生效。目标行为须经第 12 节任务实施、验证和验收后才成为运行事实。

## 1. 背景与目标

### 1.1 当前实现与修订目标

| 关注点 | 2026-11-12 代码现状（本次只读核对） | 本次目标 |
| --- | --- | --- |
| MCP HTTP | `mcp_server.py:116` 使用 `json_response=True, stateless=False` | 保留 JSON、Bearer、Origin，改为无状态 Streamable HTTP |
| 工具 | `mcp_server.py:98` 起注册 list_nodes、execute_command(name, command)、upload、download | 仅 list_nodes、connect_node、execute_command(session_id, command)、close_session |
| SSH 复用 | `ssh.py:250` 起按 Node/revision 管理共享连接、flight 和短期 lease | 每个逻辑 ID 固定归属一条物理连接；每节点可有多条连接 |
| 旧额度 | `ssh.py:256,313,408` 使用全局 16／每节点 4 semaphore 并等待 | 移除两类操作 semaphore；同 ID 单任务立即拒忙，不同 ID 可并发 |
| 旧空闲 | `config.py:193` 的 idle_connection_s 默认 300 | 每逻辑 ID 默认 1800 秒；最后 ID 删除即关连接 |
| exec 清理 | `ssh.py:157` 打开异常会 invalidate 物理连接；`commands.py:137` 也有连接级兜底 | 单操作拥有 opener/通道/reader，取消和 force close 不误关同连接其他 ID |
| 已有扩展 | inventory/reload/native watcher、file/console/both 审计均已有实现 | 保留，接入新的 ID、容量和 revision 原子性 |

上述路径均相对 `src/ssh_mcp_server/`。这些是代码读取结论，不是本次运行验证。本次修订前 TASKS.md 最大编号为 TASK-010，001~010 均标记已完成；本次新增 011~013 为待开发，不修改历史任务条目、任务设计或开发历史。旧整体设计中“仅占位代码、README 为空、所有配置需重启”等初始描述不再适用。

### 1.2 目标与范围

- 管理员维护 Node/Group 和凭据；客户端先发现 name，再申请逻辑连接，后续只凭 `session_id` 执行或关闭。
- MCP client → server 无状态；server → node 保有 SSH 连接和逻辑 ID 的内存状态。二者生命周期独立。
- 每次 connect_node 都产生新且不可预测的 ID；健康连接可复用，已失效 ID 不自动换绑或恢复。
- 每条命令独立 SSH exec、默认 shell、无 PTY、关闭 stdin；不同命令不保留 cd/env。
- 删除 upload/download 及其运行实现、专用模型/配置/依赖/测试和公开用法，不保留隐藏入口或传输降级。
- 保留配置隔离、TOFU、过滤、输出边界、审计、Node/Group 原生文件监视热重载。
- 单管理员、单 Bearer Token 访问全部节点；不增加 OAuth、principal、节点权限、持续 shell、交互输入、输出轮询、后台任务管理或新的管理工具。
- 继续以 Windows 本地服务为交付基线、Linux/Windows 为 SSH 目标；既有 Linux watcher 实现和验证边界见 13.4，不扩大平台兼容承诺。

`PROJECT_RULES.md:13` 的文件传输及按 name 直接操作目标表述已与本次需求不一致；该文件本次不改，由用户维护。版本变更与发布另走发布流程。

## 2. 质量属性

| 属性 | 可验证要求 |
| --- | --- |
| 协议独立 | 正常 MCP POST 不依赖、生成或续租 Mcp-Session-Id；换 HTTP 连接/客户端实例不删除 SSH ID |
| 资源上限 | 任一 Node name 的全部 revision 中，未完成关闭的物理连接及建连预留总数不超过配置值 |
| 分配上限 | 每连接的已归属 ID 与未完成分配预留总数不超过配置值；closing 资源不提前释放额度 |
| 执行并发 | 同 ID 的两个竞争请求最多一个入场，另一个不排队；同节点不同 ID 不受旧 4／全局 16 门槛限制 |
| 精确归属 | ID、Operation、通道和清理均指向冻结的连接/revision；reload、迟到回调不可改向新目标 |
| 空闲确定性 | 到期即不可再入场，即使回收 worker 尚未运行；运行/清理中的任务不被 idle 回收 |
| 错误契约 | 收到合法 tools/call 的业务失败均为 HTTP 200 CallToolResult，isError=true，结构信封完整 |
| 安全与审计 | 公开白名单和稳定安全错误；started 成功前无远端副作用；秘密不进入任一审计目的地 |
| 有界命令 | stdout/stderr 并行消费，合计最多 max_output_bytes；deadline、取消和部分结果有明确边界 |
| 验证诚实 | 隔离 HTTP/SSH fixture、替身、实际 Windows/Linux 目标和 Pi-Desktop 分别记录，不相互冒充 |

“不排队”指不等待其他任务结束或容量释放；短时状态锁与必要审计写入不构成业务队列，不承诺零毫秒响应。并发、期限和状态用确定性屏障及单调假时钟验证，不以睡眠 30 分钟作为主要测试方式。

## 3. 系统上下文

```mermaid
flowchart LR
    Admin[管理员] -->|固定 service JSON / 启动环境| Service[单进程 Python MCP 服务]
    Admin -->|原子替换 inventory JSON| Watch[原生父目录监视与候选校验]
    Watch -->|generation 原子发布| Service
    Client[MCP 客户端] -->|无状态 Streamable HTTP + Bearer| Service
    Service -->|独立 exec / SSH keepalive| Node[Linux 或 Windows SSH 目标]
    Service -->|单写与审计| State[known_hosts / file 或 console 审计]
```

HTTP 仅承载 MCP 请求与结果。删除专用文件传输能力后不再要求共享客户端工作目录。Node 连接配置仅在服务内部使用；凭据权限仍是配置 SSH 账户的权限。过滤不是 shell 沙箱，任意被允许的命令本身可能读写文件、访问网络或输出主机信息，本次不新增命令语义沙箱。

Pi-Desktop 是用户客户端，但本次没有其具体版本、源码或实际运行证据。只承诺服务端和正式测试客户端验证过的协议行为，不承诺所有第三方客户端的重连、重试或 schema 校验策略。

## 4. 容器与模块划分

保留模块化单体：一个 Python 3.14 进程、一个 asyncio 事件循环、一个 HTTP worker、现有 CLI 入口，无数据库和消息队列。

| 文件（相对 src/ssh_mcp_server/） | 目标职责与改动 |
| --- | --- |
| cli.py / app.py | 保留配置、装配、SDK 和服务退出生命周期；装配新的会话用例 |
| config.py / models.py / errors.py | 严格配置与迁移诊断、逻辑 ID/连接/Operation 类型和公开 DTO/错误 |
| catalog.py / policy.py | 保留 PublicNode 显式投影、精确查询和原始命令过滤 |
| sessions.py（新增） | LogicalSession、NodePool、容量预留、状态机、执行入场、关闭、idle 和 disconnect 归属；不导入 MCP SDK |
| ssh.py | AsyncSSH 建连、TOFU、keepalive、单操作 exec 通道适配；取代旧 name→单 handle/lease 及操作 semaphore |
| ports.py | 连接工厂、健康状态与单操作通道的最小边界；移除 open_sftp/open_scp 和旧共享配额 lease 接口 |
| commands.py | 由已入场的 SessionOperation 执行原始 command，保留双流字节上限和默认 shell |
| operations.py | 通用 OperationContext、started/finished、结果与进程级任务收敛；移除 TransferCounts |
| mcp_server.py | 四工具描述/schema/显式业务参数校验、信封映射、stateless manager 与 HTTP 安全 |
| inventory.py / reload.py / inventory_watch.py | 保留完整候选、原子 publication、原生目录事件；与 sessions 共享状态线性化边界 |
| known_hosts.py / audit.py | 保留单写 TOFU、各审计目的地和脱敏门禁；补会话关联投影 |
| transfer.py / local_io.py | 整体删除；无替代文件传输适配器 |

依赖方向为 MCP 适配 → 领域用例 → 核心类型/ports；AsyncSSH、状态文件、审计输出实现边界。`sessions.py` 负责规则，`ssh.py` 负责第三方库，避免把 MCP 请求或 transport session 存进领域对象。共享状态由同一个会话协调锁保护；没有网络或文件 I/O 的同步状态提交才可在锁内执行。

## 5. 统一领域模型

| 唯一术语 | 定义与关系 |
| --- | --- |
| Node / Group / Defaults | 唯一 name 的配置目标、单层分组和组内字段继承；不同 Node 别名不合并连接池 |
| ResolvedNode / PublicNode | 前者含内部连接配置与冻结凭据；后者仅 name/group/tags/description/可选 os_type |
| InventoryGeneration | 一次不可变全量目录发布；含 Node→NodeRevision 映射 |
| NodeRevision | 同一 Node name 的连接身份版本；身份未变时 generation 更新也可保留 revision |
| NodePool | 按 Node name 的资源账本，覆盖当前及所有排空/关闭中的旧 revision；删除后仍有资源则保留账本 |
| PhysicalConnection | 一条已预留/连接中/健康/排空/关闭中的 SSH transport，固定 Node name 与 revision |
| ConnectionReservation | 尚未完成 connect 的物理名额或 ID 槽位预留；有所有者且取消后必须结算 |
| LogicalSession | 对外 session_id、Node name、固定 revision/PhysicalConnection、状态和 idle 起点；不代表持续 shell |
| SessionOperation | 某 ID 唯一执行任务，拥有取消标志、opener、通道、reader、清理与 terminal future |
| OperationContext / OperationRecord | 每次工具调用的随机 operation_id、单调 deadline 和审计记录；operation_id 不能代替 session_id |
| HostKeyPin / ToolResult | 端点主机信任记录／既有统一工具结果信封 |

**对外统一使用 `session_id`**，不使用 ssh_session_id 别名。它是本服务的 SSH 逻辑连接句柄，与 HTTP Header `Mcp-Session-Id` 无关；schema、模型、工具说明、日志投影和样例不得混用这两种名称。

### 5.1 ID、状态与不可变归属

- ID 用 `secrets.token_urlsafe(32)` 生成，至少 256 位随机源；冲突时重新生成，不使用 name、时间戳、递增数或 MCP request ID。
- LogicalSession 状态为 `IDLE → BUSY → IDLE`，以及不可逆的 `CLOSING → 删除`。revision 退役和断线可先从可入场索引移除，所有权记录留至资源结算完成。
- BUSY 包括已原子预留执行资格、opener 尚未返回、读取和本次资源清理；最终收敛前不接受下一条命令。
- CLOSING 不接受新执行，不因清理失败恢复成 IDLE；后台收敛仍持有 ID 槽位及物理账本。
- 不持久化 ID，服务重启全部失效；已删 ID 不复用，不保存无限增长的墓碑表。过期、未知、已关和旧 revision ID 统一报 SESSION_UNAVAILABLE。
- session_id 只是不可预测句柄，不是身份隔离。单 Token 的不同 AI 上下文没有强制 principal 隔离，不宣传 ID 为真正用户授权边界。

### 5.2 连接身份、继承与秘密

保留既有精确 name/group/tags（区分大小写、不静默 trim、长度 1~128）与显式 PublicNode 构造。组内按字段继承，列表整体替换、`[]` 可清空；显式 null 清除 password/private_key/passphrase/os_type；name 不继承，defaults 不跨组。

连接身份沿用内部有效值比较：host、port、username、password、private_key 路径与冻结 bytes、passphrase、encoding。任一变化分配新 revision；tags、description、os_type、组名和排序属于 metadata，身份相同则可保留连接与 ID。比较值不序列化、输出或写日志。

SecretSpec 继续为 value/env 恰一来源；密码/私钥至少一种，passphrase 必须有私钥；同时配置时先私钥再密码，仅使用显式身份，禁用本机默认 key、SSH agent 和用户 SSH config。环境只用启动快照；私钥 bytes、encoding、重复键、未知字段、重名、无效正则均严格验证。Pydantic 异常只公开安全字段位置与类别。

## 6. 数据、工具与配置契约

### 6.1 四工具

全部工具 `additionalProperties=false`，禁止连接覆盖。以下 required 为公开调用要求；服务端的业务校验方式见 6.3。session_id 为不归一化的严格字符串，schema 长度 1~128；force 必须是真正 bool，不能接受 0/1 或字符串。command 只要求非空，不增加固定字符拒绝规则。

| 工具 | 输入 | 成功 data |
| --- | --- | --- |
| list_nodes | `name?: str, group?: str, tags?: list[str]` | `{"nodes":[PublicNode]}` |
| connect_node | `name: str` | `{"session_id":str,"name":str,"idle_timeout_s":number}` |
| execute_command | `session_id: str, command: str` | 既有 CommandData |
| close_session | `session_id: str, force: bool=false` | `{"session_id":str,"closed":true}` |

connect_node 每次申请新 ID，不以“节点已连接”为由返回旧 ID；仅在归属健康、认证与 TOFU 持久化完成后成功。健康表示当前未收到断线、transport 未关闭且身份有效，不保证未来网络可达。connect 不开 shell 或持久 exec 通道。

execute_command 不接受 name，不保留 `execute_command(name, command)` 兼容分支；未传 ID 即失败，不查节点、不隐式申请连接、不换绑。command 非空但不 trim 或改写。CommandData 保留 stdout、stderr、exit_code（int/null）、duration_ms、timed_out、output_limited、remote_process_may_continue，后者保持保守语义。

close_session 只关闭一个逻辑 ID。正常 close 的无效 ID 稳定报错；force 不保证远端进程终止。没有任务列表、输入/输出轮询、终端、组管理或其他会话管理工具。upload/download 不列出，也不能按名称直调旧运行实现。

工具 description／server instructions 明确推荐流程：list_nodes → connect_node(name) → 保存 session_id → execute_command → close_session；说明独立 exec、不保留 cd/env、同 ID 忙碌、1800 秒 idle、失效后重新 connect，以及未知远端结果不可自动重放。

### 6.2 结果和公开业务错误

保留信封与 TextContent/structuredContent 的同一 JSON：

```json
{"ok":false,"operation_id":"随机 UUID","data":null,"error":{"code":"SESSION_UNAVAILABLE","message":"逻辑连接不可用；请调用 connect_node(name) 申请新 session_id。"},"audit_warning":false}
```

| code | 触发与安全恢复说明 |
| --- | --- |
| SESSION_ID_REQUIRED | execute/close 缺少 ID；“必须提供 connect_node(name) 返回的 session_id；请先申请逻辑连接。” |
| SESSION_UNAVAILABLE | 未知、格式错误的字符串、到期、已关、断线或退役 ID；重新 connect，不自动重放旧命令 |
| SESSION_BUSY | 同 ID 正在执行；稍后使用该 ID，或另行申请 ID；不排队 |
| SESSION_CLOSING | 该 ID 正在收敛；不再执行；force close 可加入已有关闭 future |
| SESSION_CLOSE_FAILED | 关闭在有界等待内未完成；该 ID 不再接收执行，清理仍由服务持有；不承诺远端进程停止 |
| NODE_CAPACITY_EXCEEDED | 没有可分配槽位且不能预留新物理连接；等待现有资源释放或由管理员调整配置，不排队 |
| NODE_NOT_FOUND / NODE_CHANGED | 当前节点不存在／connect 完成前连接 revision 已变；重新发现或 connect |
| INVALID_ARGUMENT | 类型、空 command、额外字段等；ID 类型错误的说明也要求使用 connect 返回的 session_id |
| COMMAND_REJECTED | 原始命令被策略拒绝，不回显命令或规则 |
| SSH_CONNECT_FAILED / SSH_AUTH_FAILED | 建连、认证失败；不附 host/port/username 或底层异常 |
| HOST_KEY_CHANGED / HOST_KEY_STORE_FAILED | 信任变化或无法可靠保存；由管理员处理，不自动接受新 key |
| EXECUTION_FAILED | 通道打开/读写失败、远端通道限制或无退出状态；不自动重放，健康 transport 不因此整条关闭 |
| REMOTE_EXIT_NONZERO | exit_code 非零，保留真实有界输出及退出码 |
| OPERATION_TIMEOUT / OUTPUT_LIMIT_EXCEEDED / OPERATION_CANCELLED | 超时、输出超限、服务主动取消；可带已收集输出，未知 exit_code 为 null |
| AUDIT_UNAVAILABLE / SERVICE_STOPPING / INTERNAL_ERROR | 沿用审计门禁、退出中与固定安全异常 |

公开错误仍由 errors.py 的固定消息映射产生，含恢复指引，不插入用户输入或第三方异常。删除仅文件传输使用的错误类别及计数字段；保留通用命令、SSH、TOFU 和配置错误。已知业务异常以及工具结果组装失败的兜底也必须构造此信封，不能由 guard 改抛 McpError 绕成 JSON-RPC error。

所有上述业务失败：正常 HTTP **200**、JSON-RPC `result` 内为 MCP `CallToolResult`、`isError=true`、`ok=false`；data 可为已知部分结果，audit_warning 独立反映审计完成失败。不能用 HTTP 404/409/429 表达失效 ID、忙碌或容量不足。

鉴权、Origin、HTTP 路由/媒体类型/请求体/方法、协议版本、畸形 JSON-RPC 和 tools/call 外层非法参数仍走标准协议/HTTP 错误；不把整个 HTTP 栈强制改成 200。请求已断开时不能保证客户端收到任何结果，但仍须完成资源及审计收敛。

### 6.3 必填 ID 与 SDK 校验边界

本地安装 `mcp-1.30.0.dist-info/METADATA:3` 为 1.30.0。现有适配器直接注册 `request_handlers[CallToolRequest]`（mcp_server.py:112），自行校验工具 arguments；继续采用这一入口和安全 guard，在 OperationRunner 的业务结果路径捕获 Pydantic ValidationError。

公开 inputSchema 仍将 session_id/command 标为 required，不能为绕过 SDK 而把业务必填值伪装成可选。execute/close 收到可解析的 arguments 对象或省略 arguments 时，按顺序校验：未出现 session_id 为 SESSION_ID_REQUIRED；非字符串（含 null）为 INVALID_ARGUMENT 并提示使用 connect 返回的 ID；字符串形状无效为 SESSION_UNAVAILABLE；随后严格校验 command/force/额外字段，再查找 ID 状态。旧 name-only 调用首先得到 SESSION_ID_REQUIRED，有 ID 却额外传 name 得到 INVALID_ARGUMENT；均不触发远端操作。

不得改用默认 `Server.call_tool(validate_input=True)` 前置校验：本地 SDK lowlevel/server.py:498~590 会先生成自己的错误结果，不能保证本服务 structuredContent、脱敏和审计契约；其他 SDK/注册方式也可能在进入工具前产生 JSON-RPC 参数错误。若后续改为装饰器，必须 `validate_input=False`，仍显式做本服务校验。arguments 不是对象或缺失 tools/call.name 属于 SDK 协议类型边界，不为此重写 JSON-RPC。客户端自身可能拒绝不符合 schema 的请求，不承诺能替第三方客户端生成结果。

### 6.4 目标配置默认值

| 字段 | 默认值 | 处理 |
| --- | --- | --- |
| http.host / http.port / http.allowed_origins | `127.0.0.1` / `8765` / `[]` | 保留精确安全语义 |
| limits.connect_timeout_s | `15` | 保留，connect 从入场、审计、TOFU 锁等待至建连/认证/发布的期限 |
| limits.command_timeout_s | `60` | 保留，execute 入场至执行终态的总 deadline；不再包含等待其他任务或隐式建连 |
| limits.max_output_bytes | `1048576` | 保留，双流合计原始字节 |
| limits.shutdown_grace_s | `5` | 保留，退出总宽限；同时作为显式关闭资源等待的预算上界 |
| limits.max_sessions_per_connection | `10` | 新增，每物理连接逻辑 ID 分配槽位 |
| limits.max_connections_per_node | `5` | 新增，每 Node name 跨 revision 的物理名额 |
| limits.session_idle_timeout_s | `1800` | 新增，每 ID 独立无任务 idle；取代旧连接空闲规则 |
| limits.ssh_keepalive_interval_s | `15` | 新增，仅 SSH transport 保活，与 connect_timeout_s 无关 |
| logging.destination / max_bytes / backup_count | `file` / `10485760` / `5` | 保留 file/console/both、轮转和脱敏 |

容量为严格正整数；时限和 keepalive 为有限正数，拒绝 bool、NaN、Infinity、零和负数；端口 1~65535，backup_count 非负。工具不覆盖这些配置，运行时不热改 limits。AsyncSSH keepalive_count_max 明确使用现有库默认 3，不新增独立配置；这不是精确 45 秒断线 SLA。

默认 50 个 ID 是 10×5 且仅在无预留/旧代排空/关闭资源时可达到的派生容量，不增加每节点固定 50-ID 字段。10 是服务分配规则；OpenSSH MaxSessions 约束同一连接实际同时打开的 session 通道，远端较低时 execute 可业务失败，不改变本地 ID 数、不静默降级或自动重试。

### 6.5 配置例子与旧字段处理

以下仅为未来实现后的公开样例形状，不表示当前代码已支持：

```json
{
  "http": {"host":"127.0.0.1","port":8765,"allowed_origins":[]},
  "state": {"known_hosts":"./runtime/known_hosts"},
  "limits": {
    "connect_timeout_s":15,"command_timeout_s":60,
    "max_output_bytes":1048576,"shutdown_grace_s":5,
    "max_sessions_per_connection":10,"max_connections_per_node":5,
    "session_idle_timeout_s":1800,"ssh_keepalive_interval_s":15
  },
  "filter": {"mode":"blacklist","blacklist":[],"whitelist":[]},
  "logging": {"destination":"file","path":"./runtime/operations.jsonl","max_bytes":10485760,"backup_count":5,"redact_patterns":[]},
  "inventory_file":"./config.inventory.json"
}
```

inventory 仍为 `{"groups":[{"name":"ops","defaults":{"port":22,"username":"EXAMPLE_USER","password":{"env":"EXAMPLE_NODE_PASSWORD"}},"nodes":[{"name":"demo","host":"demo.example.invalid","tags":[]}]}]}`。实际配置与 .env、密钥不入 Git。

| 旧字段/契约 | 目标处理与迁移 |
| --- | --- |
| limits.transfer_timeout_s | TASK-011 删除，出现即拒绝启动，安全错误 CONFIG_FIELD_REMOVED 指明删除该键 |
| limits.idle_connection_s | TASK-012 删除；不是直接改名，连接 idle 与逻辑 ID idle 不等价，必须显式改为 session_idle_timeout_s 或删除以使用 1800 |
| limits.max_concurrent_operations | TASK-012 删除；不映射到物理连接数，不保留全局 16，也不加另一道全局任务门槛 |
| limits.max_operations_per_node | TASK-012 删除；不映射到 max_connections_per_node，不保留每节点 4 任务门槛 |
| 新字段全部省略 | 使用上表新默认值；README 明示这是新模型默认，不继承旧默认 300/16/4 |
| execute_command 的 name 参数 | 停止支持；先 connect_node，随后只传 ID 和 command；没有兼容别名 |
| 上传/下载参数和专用配置 | 工具及运行入口删除；本来未声明的字段继续按未知字段拒绝，不静默忽略 |
| service / inventory / Node / Group / SecretSpec / logging | 保留现有字段、继承、来源互斥和路径规则 |

CONFIG_FIELD_REMOVED 仅显示已知字段名与固定迁移说明，不能回显原值。旧新字段并存同样报错，不自动改配置、不默默忽略。没有历史 ID 数据库迁移；停止旧进程并使用新 schema 启动后重新 connect。

兼容来源仍为 `inventory_file` 与内联 `groups` 恰一，显式 null 无效。service 路径相对 service 文件、split 私钥相对 inventory 文件、legacy 私钥相对其文件目录；.env 规则不变。legacy reload 只应用 groups；若文件中出现本次已退役键，额外做静态键名检测并拒绝候选，避免它们被“固定服务配置不重载”悄悄掩盖；不重新应用其他 service 字段。

## 7. 技术选型与证据范围

| 选择 | 理由、备选与代价 |
| --- | --- |
| Python 3.14、uv、Pydantic、现有 uv_build | 延续已安装技术栈；无新增框架和数据库，变更需现有 Windows 基线验证 |
| 官方 MCP SDK 1.30 low-level manager | 本地 streamable_http_manager.py:209 起 stateless 分支使用 mcp_session_id=None、json_response 配置及逐请求 server.run(stateless=True)；仅切 stateless=True，不要求升级 SDK/协议 |
| AsyncSSH 2.24.1 | 沿用锁定 SSH/认证/TOFU；保留 asyncssh[bcrypt]，bcrypt 用于加密私钥，不能因删除传输而删除 |
| 领域会话协调器 + 最小 SSH port | 规则集中、可替身验证；代价是替换旧 lease/pool，不同时维护两套有效执行通路 |
| 每操作 create_session/session_factory | 本地 AsyncSSH connection.py:4250、channel.py:1149~1155 表明 session.connection_made 先于 exec 确认；可及早取得单操作 channel，避免连接级取消兜底 |
| 原生父目录 watcher | 保留已确认 ADR-11，不以纯内容轮询替换；平台故障和未验证能力如实降级 |

本地 AsyncSSH `create_process` 在返回前可能已开通道、发送 exec；直接取消它不等于可靠关闭该通道。使用公共 `create_session` 和 `SSHClientProcess` 子类捕获 `connection_made` 的 channel，或等价公共 session 回调；不修改安装库、不全局 monkeypatch 私有实现。具体取消边界必须随 TASK-012 用隔离协议 fixture 取证。

当前 pyproject.toml 没有独立 SFTP/SCP 包依赖；删除专用依赖按实际依赖引用核对，不把 AsyncSSH 或认证依赖误删。MCP HTTP 每请求 transport 的取消也不能承担领域资源所有权。

## 8. 生命周期、并发与横切关注点

### 8.1 无状态 HTTP、启动与退出

保留非空 Token 启动检查、逐 HTTP 请求 Bearer 常量时间比较、Origin 精确白名单、Host/DNS rebinding 安全、`/mcp` 固定路径与错误脱敏；鉴权 401、Origin 403 等保持标准响应。JSON 响应、manager.run() lifespan、单 worker 不变，仅设置 `stateless=True`；不配置 HTTP session idle、不新增 event store/续传状态。

正常 POST 不需要或返回 Mcp-Session-Id；HTTP GET/DELETE、通知等按 SDK 无状态能力处理，不承诺整个协议只返回 200。对历史任意 Mcp-Session-Id 不建立领域映射或删除 ID。使用合法初始化、后续请求与跨 HTTP 客户端实例测试，不假设第三方客户端愿意发送 schema 不完整请求。

退出顺序：关入场和 reload → 停原生 watcher/worker → 宽限内等命令 → 取消并结算每 ID Operation → 删除 ID/释放预留 → 关闭空归属物理连接与未发布半连接 → 审计 → known_hosts 单写锁。进程级取消和 SDK transport 结束均不能跳过本次任务的清理与 finished。宽限后终止属于停服边界，不被描述为远端进程已杀死。

### 8.2 原子分配与跨 revision 容量

一个会话状态锁同时保护当前 revision、NodePool 账本、连接状态、ID 索引、分配预留、BUSY/CLOSING 和回收线性化点。所有网络/审计等待在锁外，避免热节点阻塞其他节点。

connect_node 的步骤：

1. 校验输入并创建 OperationContext；在锁内解析当前 Node/revision。先从当前 revision 健康、非排空/关闭连接中选择有槽位者（按稳定创建顺序填满），原子预留一个 ID 槽位。
2. 若没有可用健康连接，可加入同 revision 尚在建连且有预留空位的 flight；每调用独立预留。否则仅在 NodePool 物理账本低于 max_connections_per_node 时新建一项物理预留。为已预留建连等待结果不属于等待容量的业务队列。
3. 无可预留名额立即报 NODE_CAPACITY_EXCEEDED，不等待其他 ID 或旧连接关闭。`CONNECTING + READY + DRAINING + CLOSING` 均计入物理上限；一条连接的已归属 ID（含 closing）与逻辑预留相加计入 10。
4. started 成功后才开始或加入已预留的建连；同一物理预留的 flight 共享认证结果，各调用只拥有自己的槽位。失败/取消只撤销本调用；最后预留撤销时取消并收敛半连接，仍计物理名额直到结束。
5. 认证、TOFU 持久化成功后锁内复查健康、当前 revision、预留与服务状态，生成新 ID 并原子转换为归属；在成功提交时开始其 idle。建连中发生身份变更/删除，不发布旧 ID，报 NODE_CHANGED 并结算原预留。
6. TOFU、认证失败、deadline、publication 失败、最后等待者取消及迟到完成均只有一个所有者结算；不重复释放，不提前扣减 closing 物理账本。

flight 在首个已通过 started 的调用实际启动时固定建连 deadline，不晚于该调用总 deadline；后加入者使用自己的更早截止点，不能延长 flight 或因自己超时取消其他预留。成功发布 ID 后若 HTTP 结果丢失，ID 仍按正常 idle 回收，不因重连换绑或重用；提交前的取消撤销预留并观察迟到连接。

NodePool 以 name 为容量边界，跨旧新 revision 共计最多 5；节点删除并以同名重加也共享尚未归零的账本。旧 revision 正在排空时新 connect 可能暂时容量不足，即使当前可见 ID 少于 50。不同 Node name 的相同端点不强制合池；仅 TOFU 端点锁和信任存储继续共用。

### 8.3 执行入场、deadline 与 idle

- execute 在锁内校验 ID 未到期、归属健康、revision 可接纳且状态为 IDLE，然后原子设 BUSY 并登记唯一 SessionOperation。锁释放后才写 started、过滤和打开 exec；先获入场的调用是“在途操作”，reload 不改其冻结目标。
- 同 ID 再执行得到 SESSION_BUSY；不同 ID 直接独立执行。删除旧 `_global`、每 Node quota 和 acquire 等待路径，既不保留 16/4，也不新增每节点任务上限。
- 参数/策略/审计拒绝等尚未尝试 exec 的调用恢复原 idle 起点，不能靠失败请求无限续租；busy/closing/无效请求、list_nodes 和 keepalive 均不刷新 idle。
- 成功 connect 起计；开始执行暂停 idle，通道、opener、reader 等本地资源结算且 finished 审计尝试结束后，才在最终结束点重新起计，非零退出或已收敛超时也适用。清理尚未完成仍不 idle 回收或接收下一条命令；业务失败已经返回不等于资源已释放。
- `now >= idle_since + session_idle_timeout_s` 即失效；入场检查与 reaper 使用同一条件/锁，不能等 worker 扫到才拒绝。worker 负责有界频率的实际删除，正常调度下默认 1 秒内发起资源回收，不把调度延迟视为延长有效期。
- A 10:00 最终结束则 10:30 到期，B 10:20 最终结束则 10:50 到期，即使二者共用 transport。某个 ID 执行中，其他 ID 仍独立到期。
- 最后一个归属 ID 删除且没有分配预留/未发布操作所有权时立即开始物理关闭；不再额外等 idle_connection_s 或 30 分钟。新 connect 不使用已经进入 closing 的物理连接。

command_timeout_s 从调用入场计时，包含审计、开通道、读输出；无隐式重连或容量排队。过 deadline 停止新的远端动作，完成必要本地清理可额外消耗有界清理等待预算；不得以截止已到为由丢弃资源所有权或宣称远端确定未执行。

过滤保持既有语义：默认 blacklist，两个列表默认空；黑名单对整段原始 command 正则 search，任一命中拒绝；白名单至少一条整段 fullmatch 才放行，空白名单拒绝全部。无效正则启动失败，不隐式加入 DOTALL，不 trim、拆行、展开变量或改写管道/重定向/分号/多行命令。

stdout/stderr 并行按字节消费，共享 max_output_bytes；恰好达到上限可成功，实际多出字节才判超限，保留两流各自前缀并增量解码跨块字符。默认 UTF-8、替换无效字节，Node encoding 覆盖仍有效。exit_code=0 为成功，非零为 REMOTE_EXIT_NONZERO，无状态/信号/断线为 null 及相应错误；超时/超限返回有界部分输出。终止/关闭通道不证明远端进程已停止，真实输出不按日志脱敏规则改写。

### 8.4 单操作通道、取消与 force close

每个 SessionOperation 在任何 await 前登记取消标志和 opener 所有权。采用 `connection.create_session(session_factory, command=原字符串, encoding=None, request_pty=False)`；session 回调登记 channel，正常完成后关闭 stdin，并复用现有有界读流/退出码逻辑。无 PTY、不自动选择或包装 bash/cmd/PowerShell，不复制上次命令的环境。

SessionOperation 的业务 worker 与 MCP 请求任务分离；force 取消业务 worker，再由 OperationRunner 将可观察的终态映射为工具结果，不能直接 cancel 外层 ASGI/request task 而使 execute 丢失原定错误信封。HTTP 连接本身已断开时仍按原所有权清理，但不承诺可交付结果。

必须覆盖三个取消窗口：channel-open 确认前、channel 已取得但 exec 确认前、exec 已接受但上层尚未拿到结果。opener 在必要窗口屏蔽调用者取消，由 Operation 持有并观察结果；关闭标志先设置，迟到的 connection_made 立即关闭自己的 channel，不能继续发送新 exec。已发送 exec 结果不明时不重发。

close_session 的原子行为：

| 状态 | force=false | force=true |
| --- | --- | --- |
| IDLE 且有效 | 预留关闭资格，started 成功后转 CLOSING、结算并删 ID | 同左 |
| BUSY | SESSION_BUSY，ID 不变、命令继续，idle 不重置 | 先预留并拒新执行，started 成功后转 CLOSING，再请求取消该 Operation，等待其 opener/通道/readers/清理及审计终态 |
| CLOSING 或已有关闭资格预留 | SESSION_CLOSING | 加入已有关闭 future，不重复取消/释放 |
| 已到期/删除/未知 | SESSION_UNAVAILABLE | SESSION_UNAVAILABLE |

关闭资格是锁内可撤销的 close_reservation 字段，覆盖 started 的锁外等待间隙；新 execute 见此字段即 SESSION_CLOSING，reaper 不抢走仍由关闭调用持有的对象。started 失败撤销资格，保留原 ID/在途任务和原 idle 起点；成功后同锁提交不可逆 CLOSING，再取消或删除。execute 与 close 的先后由同一锁决定，忙碌 normal close 不设置资格。force 导致原 execute 在可返回时得到 OPERATION_CANCELLED 和有界部分输出；若命令已先结束则保留其真实结果，不把已完成结果改写成取消。close 成功只表示本地 ID 与所拥有资源已结算。

清理优先 terminate/close 自己的 channel、取消并 join readers、观察 opener 和 channel.wait_closed；必要时只 abort 自己的 channel，不能沿用“任何异常都 abort 整条连接”的旧兜底。同 transport 其他 ID、通道、idle 均不受 force 关闭影响。只有实际物理断线/协议损坏才走 8.5 的整条失效路径。

SSH 协议可能永不确认 channel-open/close。尚无可关闭句柄的 opener 不能裸取消后丢弃，也不能为了强制收敛误关其他 ID。等待到关闭预算上界时返回 SESSION_CLOSE_FAILED，保留 CLOSING 记录、槽位和受监管 finalizer；迟到句柄仍关闭，完成后才删 ID。再次 force 可等待同一 future；无新增管理工具。不谎报“成功关闭”或提前复用该槽位。最后 ID 已结算但物理 wait_closed 尚未完成时物理账本仍占位，物理关闭失败也为 SESSION_CLOSE_FAILED，不重新激活已删 ID。

HTTP 断开/请求取消只通知其 SessionOperation 做同样的局部清理，不按 HTTP 连接批量删除 ID；健康且清理完成的 ID 可回 IDLE，清理不能证明完成则转 CLOSING。MCP stateless 下跨 POST 的 notifications/cancelled 不能依赖 SDK 的临时 request map；force close 必须通过进程级 session_id→Operation 所有权实现。客户端没收到返回结果不证明命令未执行。

### 8.5 SSH keepalive、断线与 TOFU

- 建连显式设置 `keepalive_interval=limits.ssh_keepalive_interval_s`，默认 15 秒；其作用是 SSH server→node 链路在无入站数据时发保活，不是 MCP 心跳或 connect timeout。
- keepalive 不调用逻辑 ID 的 activity/idle 更新，不为避免到期而发送用户命令。保活失败、observer.connection_lost 或明确 is_closed 进入统一断线路径。
- 实际断线原子停止该物理连接接收分配/执行，使所有关联 ID 不可入场；在途命令保留已知输出/退出状态或明确未知，清理仍由原所有者完成。随后删除归属并结算物理账本。
- 已失效 ID 不重新连到同节点或其他连接；只能由用户显式 connect 获得新 ID。任何已发送命令均不自动重放；单通道被远端 MaxSessions 拒绝不是物理断线，不应连带失效其他 ID。
- 保留 HostKeyStore 的 host+port 端点身份、真实握手验证、认证成功后原子保存、保存成功才发布连接、变化拒绝。多 Node 别名共享 TOFU 端点锁不等于共享 NodePool。
- 保留 OS 单写者锁、同目录临时写入/flush/fsync/原子替换及损坏/写入失败拒绝；known_hosts 不受 reload 更新。首次信任风险和停服核验换 key 流程不变。

### 8.6 审计、脱敏与原子顺序

所有四工具及参数/ID/忙碌/容量拒绝继续经过统一 started/finished 与固定 OperationRecord 投影。已知 ID 的 node_name 在入场时由其冻结归属解析，不重新查同名新节点。新增 `session_ref`（session_id 的 SHA-256 十六进制摘要）和 force 白名单字段；原始 session_id 不写日志，operation_id 仍关联调用。connect 成功的 finished 可带 session_ref；拒绝输入不记录完整 args。

保留原始 command 的“先秘密字面量、再正则”脱敏，不记录 Token、密码、passphrase、私钥、ResolvedNode、原始 SDK/SSH 异常、完整 stdout/stderr。删传输路径、协议、文件统计投影；file/console/both 的统一序列化和错误语义见 13.2。

先在状态锁内进行可撤销的本地预留/BUSY 判断，锁外写 started，成功后才有远端副作用或不可逆 close；started 失败撤销预留，不发命令、不关 ID。锁外写 finished，失败保留真实结果、audit_warning=true 并禁止后续新业务调用直到重启。即使审计不可用，idle、断线、已开始的 closing 和退出清理仍要继续，不能以审计门禁阻止内部资源释放。

publication 的锁序沿用“审计 redaction barrier → 会话状态锁”；普通操作不得持状态锁再等待审计。新凭据在 generation 可见前纳入脱敏；旧秘密至少覆盖旧 Operation/连接清理，允许沿用现有进程期单调秘密并集。审计故障不回滚已完成的命令、关闭或 catalog 发布，更不重放副作用。

## 9. 部署与迁移交付

- 保留 CLI、`--config`、`--env-file`、启动环境优先级、loopback 默认与单 worker；无额外 HTTP 文件/管理端点、stdio 桥接或控制服务。
- 不新增运行数据库；逻辑 ID 与连接状态为内存资源，重启后重新发现/连接。实际 config、inventory、.env、密钥、known_hosts、日志和测试临时状态不入 Git。
- 每个实现任务同步修改其 README、`config.example.json`、必要 `config.inventory.example.json`／`examples/http_client.py`、相关测试与兼容记录；样例只含占位和无副作用演示，不执行真实节点命令来验证文档。
- 文档明确旧字段拒绝、旧 execute 契约不兼容、四工具流程、独立 exec、容量、idle/keepalive 区别、TOFU、取消未知结果及审计门禁。
- 迁移由管理员按说明改旧配置并重启；不访问或自动重写真实 .env/凭据。产物 wheel/sdist 与隔离安装 smoke 随 TASK-013 验证，不能用源码可运行代替产物证据。

## 10. 架构决策记录（ADR）

### 10.1 既有决策沿革与有效范围

| ADR | 保留的决定／本次优先关系 |
| --- | --- |
| ADR-01：Windows 模块化单体 | 保留单进程、Windows 本地基线；旧“共享目录文件传输”部分由 ADR-13 删除 |
| ADR-02：AsyncSSH + 官方 MCP SDK | 保留第三方边界；HTTP 模式由 ADR-12 明确，不因本次需求升级协议/依赖 |
| ADR-03：配置继承与公开投影 | 保留组内继承和显式白名单；旧“所有配置仅重启”已由 ADR-10/11 限定为 service 固定配置 |
| ADR-04：TOFU 与单写 known_hosts | 全部保留；端点信任共享不意味着合并 NodePool |
| ADR-05：同步命令与原始正则 | 保留过滤与输出/未知结果边界；输入与资源模型改为 ADR-14/15 |
| ADR-06：SCP 用 SFTP 辅助元数据 | 历史决定，目标版本整项退役，由 ADR-13 取代；不再作为开发约束 |
| ADR-07：本地审计门禁 | 保留，目的地扩展沿用 ADR-09，补 session_ref 与自动清理边界 |
| ADR-08：list_nodes 无筛选全量 | 保留现有契约，不新增 all 或独立 group 工具 |
| ADR-09：多目的地审计 | 保留 file/console/both、统一投影与全体成功门禁 |
| ADR-10：inventory 原子代际 | 保留；旧 lease/配额表述改由 13.3 的固定 ID 与跨 revision 物理账本落实 |
| ADR-11：原生父目录监视 | 继续有效，见 13.4；不改纯轮询，不新增手动入口 |

### ADR-12：MCP HTTP 无状态，SSH 状态独立

背景：有状态 MCP session 有空闲失效与客户端重建成本，SSH 句柄不应随 HTTP 会话变化。备选：延长/禁用 HTTP idle、客户端持续重建、使用现有 SDK stateless 分支。

决策：`StreamableHTTPSessionManager(json_response=True, stateless=True)`；保留现有认证、Origin 和 JSON，不保存 Mcp-Session-Id，不升级 SDK/协议。后果/成本：无跨请求的 SDK transport session 状态；取消与 SSH 资源监督须由领域 Operation 管理，第三方客户端行为仍需各自验证。

### ADR-13：彻底移除专用文件传输

背景：最终工具范围只需发现、连接、命令和关闭。备选：仅隐藏工具、保留内部 SFTP/SCP、全面删除。

决策：删除工具和运行实现以及专用依赖/配置/模型/测试/用法；ADR-06 归历史，不加替代传输入口。后果/成本：缩小运行面，但属于不兼容功能移除，需清理分散的混合测试和公开样例；通用 SSH/认证依赖保留。

### ADR-14：显式逻辑 ID 与两级容量

背景：客户端需明确持有执行句柄、独立 idle 与单任务规则。备选：沿用 name 隐式 lease、每 ID 独占物理连接、ID 多对一连接。

决策：随机 session_id 固定绑定物理连接；默认每连接 10 ID／每 Node 5 连接；同 ID 单任务立即拒忙，移除旧全局/Node 操作 semaphore。后果/成本：提高复用并保留独立生命周期；必须原子预留并跨旧新 revision 计数，无法由 50 固定常量或 OpenSSH MaxSessions 代替本地规则；没有额外全局操作保护门槛。

### ADR-15：通道所有权先于 ID 删除

背景：force close 一个 ID 不能打断同 transport 的其他 ID，而当前错误兜底会整条 abort。备选：整条物理连接终止、提前释放后后台不管、保留单操作 opener/通道所有权。

决策：关闭先锁住 ID 入场，局部取消并结算 Operation 后删 ID；迟到 opener 由监督任务关闭。无法有界确认关闭则返回 SESSION_CLOSE_FAILED 并保留 closing 占位，不宣称成功。后果/成本：需要半开与迟到通道测试；异常远端可暂时占住容量，宁可明确失败也不误伤其他 ID，不承诺杀死远端进程。

### ADR-16：业务错误全部走工具信封，迁移显式拒旧

背景：缺 ID、容量等是工具用例失败；SDK 前置校验可能绕过现有结果与审计。旧配置字段的含义不能安全直接迁移。备选：HTTP 4xx、默认 SDK 校验、宽松 schema/静默兼容、显式领域校验与拒旧。

决策：保留 low-level 显式 dispatch，公开 required 不变，业务校验返回统一 HTTP 200 CallToolResult；协议/鉴权照标准。移除键明确 CONFIG_FIELD_REMOVED，不自动沿用 300/16/4。后果/成本：客户端必须保存新 ID、管理员须改配置；需要协议与业务错误分层测试和同步迁移文档。

## 11. 风险与实施验证事项

本次整体设计及任务拆分已于 2026-11-12 确认，没有新增产品歧义；本轮完成需求录入与文档提交，代码实施由后续开发流程推进。新增文件划分、随机 ID 格式、固定错误码、session_ref 摘要、严格拒旧和关闭预算等实现选择已纳入本次整体设计确认。

实施风险及必需证据：

- 真实 channel-open/exec 确认窗口需要隔离 SSH 协议 fixture；不能只用“替身返回 process 后取消”证明 force 隔离。
- 无响应的远端可造成 closing 占位；必须明确失败、保留所有权并验证迟到收敛，不能以连接级 abort 或提前归还容量掩盖。
- 删除两类旧 semaphore 后允许所有已分配 ID 并发；内存使用受节点数、可配置 ID 数和每命令输出限额共同影响，不另加未经要求的全局限制。
- 远端 MaxSessions、默认 shell、编码、权限和断线行为按目标分别验证；不承诺服务分配 10 ID 就一定能同时开 10 个远端通道。
- 单 Token 无上下文强隔离；随机 ID 不能解决多主体授权。list_nodes 元数据不得包含凭据，真实命令输出不保证隐藏主机信息。
- Windows/Linux watcher、实际 SSH 目标、Pi-Desktop 缺口必须分别披露；已有兼容记录中的历史实测不证明本次目标行为。
- 秘密并集、双审计目的地部分写入和不可取消的极端本地 I/O 仍有现有边界，不能为新模型重放命令或回滚实际结果。

本轮仅更新设计及需求文档，未安装/升级依赖、运行测试/构建、访问 SSH 目标或 Pi-Desktop，未读取真实 .env/节点凭据。运行行为须以后续任务的实施与验收证据为准。

## 12. 分阶段任务计划与验收映射

### 12.1 任务拆分与可工作边界

本次新增 **TASK-011 → TASK-012 → TASK-013**，整体设计与任务拆分已于 2026-11-12 确认，按此顺序开发；新任务均为待开发，主分支继续 master，既有 001~010 不改。

| 新任务 | 交付边界 | 依赖与同步证据 |
| --- | --- | --- |
| TASK-011：无状态 MCP HTTP 与文件传输能力退役 | 现有 list_nodes 和旧 name-command 暂作为迁移中间版本可运行；HTTP 已无状态，upload/download 运行面彻底删除。不宣称四工具最终模型完成 | 依赖既有 002/005/007/010；同任务清理传输字段、专用/混合测试、README 和样例，验证剩余命令/审计/reload 可用 |
| TASK-012：显式逻辑连接与有界 SSH 生命周期 | 一次接通四工具、两级容量、单 ID 执行、close/force、idle、keepalive、单通道取消、审计和 revision 原子性；删除旧 name 执行和 semaphore，没有闲置新会话子系统 | 依赖 011；保留 003/004/009/010 能力，核心边界/取消/reload 测试与迁移文档同期交付，不推迟到 013 |
| TASK-013：逻辑连接跨模块故障验证与安装产物交付 | 针对已接通功能补真实 HTTP→隔离 SSH→审计→原生 inventory 联动、故障组合与资源回归，修复发现问题，验证 wheel/sdist 和接入示例 | 依赖 012；完善兼容矩阵和产物证据，不承担延迟实现核心功能或补齐全部模块测试的责任 |

将会话核心与工具接入合为 TASK-012，是因为入场、force 与旧 revision 排空共享同一所有权模型；拆开容易留下未使用的大量代码，或让旧 name 旁路覆盖新规则。代价是 TASK-012 较大，任务内按“配置/模型 → 协调器与 SSH 边界 → 工具/审计/reload 接通 → 同期测试/文档”分步验证，但以完整纵向能力验收。无 UI，不需要 ui-designer。

### 12.2 用户最终需求的可验证映射

| 用户需求 | 设计位置 | 验收证据与任务 |
| --- | --- | --- |
| 1 无状态 HTTP、JSON/安全、SDK 不升级 | 6.3、7、8.1、ADR-12 | 011：真实 HTTP 无 Mcp-Session-Id 初始化/后续调用/换连接；认证/Origin 回归。013：跨客户端实例与 idle 边界；Pi 未测明确标注 |
| 2 仅四工具、彻底删传输 | 4、6.1、6.5、ADR-13 | 011：运行实现/专用字段/测试用法删除，无隐藏直调；012：tools/list 恰四项，旧工具不能副作用 |
| 3 每 connect 新 ID、执行只认 ID | 5.1、6.1~6.3 | 012：相同 name 多次 connect 不同随机 ID；缺/错/过期 ID 和 name-only 均工具级错误且零 SSH 执行 |
| 4 独立 exec、同 ID 拒忙、移除 16/4 | 6.1、8.3~8.4 | 012：同 ID 双入场屏障只一条执行；5 个以上同 Node、17 个以上跨 ID 可同时进入 fixture；无 PTY/cd-env 延续 |
| 5 默认 10×5 与建连/closing/revision 容量 | 6.4、8.2、13.3 | 012：第 11 ID 新连接，第 51 拒绝；改配置可改变容量；并发建连、失败回滚、旧代排空和关闭屏障均不超 5；不同 name 不合池 |
| 6 ID 独立 1800 秒与最后归属关闭 | 5.1、8.3、8.5 | 012：假时钟 A/B 不同到期、执行不回收、恰到期拒绝；最后 ID 删除即关闭、断线旧 ID 不换绑；013 跨 HTTP 复连不误删 |
| 7 SSH keepalive 默认 15 秒 | 6.4、8.5 | 012：连接参数/无入站场景保活证据；connect timeout 仍 15；保活不刷新 idle、不依赖 MCP 客户端 |
| 8 close/force 原子与资源隔离 | 8.4、ADR-15 | 012：忙碌 normal close 保留任务；force 在三个开通道窗口局部清理；同 transport B 继续执行，closing 不复用；失败结果和迟到收敛。013 故障组合 |
| 9 全部业务错误工具结果、缺 ID 校验 | 6.2~6.3、ADR-16 | 012：原始合法 tools/call 故障表均 HTTP 200 result/isError/信封，不出现业务 404/409/429；013 协议 4xx 与业务分层回归 |
| 10 保留目录/TOFU/过滤/输出/审计/原生监视 | 5.2、8、13 | 每任务回归其影响面；012 迁移旧能力测试；013 完整故障/平台矩阵与产物 smoke，缺失真实环境明确列出 |
| 一致性：metadata、身份变更、旧目标与秘密 | 5.2、8.2、8.6、13.3 | 012：metadata ID 保留，删除/身份变化禁止旧 ID 新执行，旧命令及清理不改向；跨代容量和新旧秘密安全。013 实际事件驱动联动 |
| 一致性：配置/样例/历史/master | 1、6.5、9、12.1 | 011/012 分阶段拒旧与同步公开文档；013 核对当前文档无过时调用；历史任务不改，版本/发布不擅改 |

### 12.3 历史任务拆分（不再作为新计划）

001 配置骨架、002 HTTP/审计、003 SSH/TOFU、004 命令、005 文件传输、006 集成文档产物、007 传输可靠性、008 节点发现、009 审计目的地、010 inventory 热重载均属已完成历史。其验收事实与原设计保留在 TASKS/任务设计/历史中；005/007 的功能在新目标中退役，不追溯改写过去成果。

## 13. 既有扩展能力的有效约束

本节继续保留此前已确认的能力，调整其与逻辑 ID 模型的衔接；不把 008~010 写成尚未开始的未来需求，也不把历史测试结论推广成本次验证。

### 13.1 节点发现（ADR-08 延续）

list_nodes 省略筛选或 `{}` 时返回配置顺序的全部 PublicNode；name/group 精确匹配，tags 为 ALL，各筛选 AND；`all`、`*` 是普通字面字符串，不增 all 参数。未知查询为空列表，connect 的未知节点为 NODE_NOT_FOUND。只暴露白名单，不验证 SSH 可达性，不静默截断；无独立 list_groups 或空组枚举。工具说明改为发现 name 后 connect，而非直接按 name execute/传输。

### 13.2 审计目的地（ADR-09 延续）

logging.destination 启动期选择 file、console、both，省略保持 file；纯 console 不创建日志文件，轮转只对含 file 模式生效。相同安全 JSONL 投影一次序列化发送到选定目的地；stdout 为审计，stderr 固定安全诊断，不透传第三方异常。

所有选定 sink 都参与启动及 started 门禁。both 任一失败不静默降级；finished 失败保留真实结果并 audit_warning，后续业务门禁关闭。跨文件与终端不能原子提交，可能只写到一端；不补写重放远端操作。保留并发互斥、flush、编码/管道故障与退出收敛验证，新会话字段同样脱敏。

### 13.3 Node/Group 原子热重载（ADR-10 延续）

- 只重载 groups/nodes/defaults，完整候选验证后一次发布；HTTP、Bearer、Origin、limits、filter、state/known_hosts、logging 和环境快照固定，修改需重启。相对路径和 split/legacy 兼容按 6.5；新 limits 不可通过 inventory 热改。
- 候选读取、严格 JSON/Pydantic、继承、秘密/私钥冻结、encoding、重名等任一失败保留旧 generation，不部分应用，不把候选异常或私有连接值回传给客户端。
- metadata-only 保留 NodeRevision、健康连接和已有 ID，不重置 idle；目录更新仍是不可变 generation。新命令绑定本次入场的完整配置与 ID 固定归属，不能半新半旧。
- 删除、重命名或连接身份变化在 publication 的同一线性化点停止旧 ID 新入场：空闲旧 ID 进入关闭并删除；BUSY 旧 ID 排空，已入场旧目标命令允许在原 deadline 内完成，其清理/审计仍指向旧资源，完成后删 ID。没有“同名新节点接管旧 ID”。
- 正在 connect 的旧 revision 预留在完成时复核，不发布一创建即退役的 ID；旧 flight/半连接也要结算。metadata 保留 revision 时允许原预留正常完成。
- 物理容量按 NodePool 跨旧新 revision 统计，draining/closing/connecting 全计；删除后重加同名也不绕过 5 条。旧 ID 已不可执行不等于物理名额已释放；迟到清理必须使用对象身份，不删除新 revision 映射。
- 现有“redaction barrier → 状态锁”中同步安装新 revision、目录及新秘密；旧秘密保留到旧操作/清理之后（可用现有单调并集）。reload 不建 SSH、不修改 known_hosts。
- reload 的成功/失败只记 generation、节点/组计数和固定错误位置/类别；与 shutdown 协调，停止后不得发布。不得因保留旧 ID 延长旧节点新任务入场，也不得把旧命令切到新 host/凭据。

### 13.4 原生父目录监视（ADR-11 继续有效）

- 自动触发仍来自 inventory 文件变化，启动时注册其**父目录原生操作系统监视器**。Windows 使用 ReadDirectoryChangesW，Linux 使用 inotify；不只绑定当前文件句柄，因为原子替换会换文件身份。
- 过滤目标文件名并处理 create、write/close、rename/replace、delete 后重建。发布方应同目录写临时文件、完成 flush/fsync 后原子替换目标；不读取临时文件，不把单事件当完整事务。
- 有界去抖、稳定内容采样、单 reload worker 串行校验/发布；成簇事件合并，处理中新增事件合并为后续检查，不能无限排队。短暂不可读、半写或非法候选只保留旧代，有限重试后等待稳定变化。
- 原生事件与目标重扫共同处理 overflow、丢通知、父目录身份变化/重建；既有周期重扫是兜底，不能取消原生事件后改成纯内容轮询并声称符合 ADR-11。watcher.poll_nowait 是消费原生通知，不是文件内容轮询方案。
- 不增加 CLI、IPC、HTTP/MCP 或 SSH 命令等手动 reload 入口，不放宽 ACL 或目录安全。监视不可用或重建失败时保留最后有效 generation、记录固定降级类别，修复后重启，不以未授权控制面替代。
- 退出先停止事件接收和平台通知，封存待处理候选，关闭 watcher 句柄并在预算内收敛 worker；不迟到发布。极端内核取消未完成按既有 WATCH_SHUTDOWN_INCOMPLETE 报告并保留必要所有权，不伪称资源已释放。
- 当前兼容记录仅支持已记录的 Windows 本地 NTFS 证据；Linux 原生/资源/恢复和真实 SSH 目标缺口仍须单列。本次未重跑两平台测试，不能据代码存在宣称已实测。

### 13.5 本次跨能力回归边界

TASK-011 删除传输专用测试与 fixtures，但保留和迁移混合用例中发现/命令/认证/TOFU/审计/reload 的有效断言。TASK-012 把旧 lease/quota 测试改为逻辑 ID/容量/精确所有权测试，不能为使 suite 通过而删掉半开通道、迟到返回、旧代清理或审计失败的核心覆盖。TASK-013 对上述已接通边界作真实 HTTP 与隔离 SSH 的组合验证，并分别报告原生 watcher、远端目标和实际客户端未验证项。

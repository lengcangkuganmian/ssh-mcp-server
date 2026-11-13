# TASK-012：显式逻辑连接与有界 SSH 生命周期实现设计

日期：2026-11-13。模式：任务实现设计。依据：`TASKS.md:264–280` 全部八条验收、`PROJECT_RULES.md`、`agents/roles/architect.md`、`agents/designs/ARCHITECTURE.md` 全文，尤其第 5–8、12、13 节。本设计落实已确认的总体设计，不改变架构、依赖、版本、发布流程或兼容性承诺。无 UI。

## 1. 任务概述

一次接通 `list_nodes → connect_node(name) → execute_command(session_id, command) → close_session(session_id, force=false)`。替换旧共享 lease 池，统一逻辑 ID、每 ID 单操作、物理连接/建连预留、跨 revision 容量、局部取消、idle、keepalive、审计与 inventory publication；不保留 name-command 旁路或旧 16/4 semaphore。

保持已交付的无状态 HTTP、安全层、TOFU、过滤、有界输出、file/console/both 审计和原生父目录监视。核心模块、真实 HTTP、隔离 SSH 生命周期测试及迁移文档全部在 TASK-012 交付；TASK-013 只补组合故障和安装产物证据。本文为设计，未执行构建、测试或远端调用。

核心领域名词只使用：NodeRevision（连接身份版本）、NodePool（按 name 跨 revision 账本）、PhysicalConnection（物理连接）、ConnectionReservation（单次申请的槽位预留）、LogicalSession（外部 ID）、SessionOperation（单 ID 执行资源所有者）、OperationContext（一次工具调用/审计上下文）。HTTP MCP session 与上述对象无映射关系。

## 2. 现状与查证依据

以下行号为设计时现有文件位置，均相对仓库根目录。

| 位置 | 已有行为和本任务改动 |
| --- | --- |
| `src/ssh_mcp_server/mcp_server.py:77–108,143–227` | 已为 stateless JSON；仅两工具，execute 必填 name；直接注册 CallToolRequest，保留该入口。扩展四工具、显式 ID 参数顺序校验、完整工具信封兜底；不得让 `_guard:112` 把业务失败变成 McpError。 |
| `src/ssh_mcp_server/ssh.py:76–127,175–195,313–417` | 旧 Entry 单 handle/flight、全局/节点 semaphore 和短期 lease；整体由新 sessions 协调器替换，不能叠加第二套池。 |
| `src/ssh_mcp_server/ssh.py:31–73,129–132,445–518` | 保留显式凭据、连接身份比较、真实握手主机 key 验证与认证后 commit；抽为连接适配器。observer 当前只设 dead，需主动通知精确物理对象失效。 |
| `src/ssh_mcp_server/ssh.py:150–167`、`src/ssh_mcp_server/commands.py:137–171` | create_process 异常/清理异常会失效整条连接，不符合多个 ID 共用 transport；改为逐 Operation 通道关闭及迟到 opener 监督。 |
| `src/ssh_mcp_server/commands.py:42–85,94–135` | 保留 CommandState 的两流共享原始字节预算、增量解码和真实退出结果；删除按 name acquire，将 opener、readers、清理转归 SessionOperation。 |
| `src/ssh_mcp_server/operations.py:77–187` | 当前 registry.admit 在 started 前，但 invoke 后才 acquire；取消最终重抛，资源清理一直 join。须增加可撤销 admission hooks、分离业务 worker/请求、区分结果就绪与资源结算，force 转为可返回 OPERATION_CANCELLED。 |
| `src/ssh_mcp_server/inventory.py:43–69` | 已有 redaction barrier → pool lock 的同步 generation 提交；保留顺序，接入新状态计划与退役动作。 |
| `src/ssh_mcp_server/reload.py:256–271` | 完整候选、prepare、最终 bytes 复核和 epoch guard 已存在；仅调整类型/接口引用。`inventory_watch.py` 原生实现不替换。 |
| `src/ssh_mcp_server/audit.py:110–135,142–225` | 已有完整记录 barrier、多 sink 门禁和失败熔断；扩展 session_ref/force 白名单，保持线程 I/O 所有权与不重放。 |
| `src/ssh_mcp_server/config.py:45–70,193–202,353–357,464–475`、`models.py:38–48` | Duration 已拒 bool/非有限数；新增四 limits，删除三旧键，扩展现有退役键检测，legacy reload 同检。 |
| `src/ssh_mcp_server/app.py:152–166,181–210` | 装配旧 SessionManager，并按 runner→sessions→audit→state 收尾；改装配新协调器和 SSH 工厂，保持生命周期依赖。 |
| `tests/inventory_support.py:35–67` | 存在仅用于旧测试的 name→acquire 桥接；迁移为显式 connect/ID 测试 helper，删除该旧桥接，避免测试掩盖生产旁路。 |
| `tests/test_sessions.py:346–389,669`、`tests/test_ssh_integration.py:613–699` | 旧 semaphore 排队和 pending-open 后整 transport 关闭/新建连接断言已过时；替换为新容量、同 ID 拒忙、同 transport B 不受影响和三窗口收敛证据，保留 TOFU/认证/错误安全断言。 |

本地依赖实现查证（只读，不升级）：

- `.venv/Lib/site-packages/mcp-1.30.0.dist-info/METADATA:3` 与 `asyncssh-2.24.1.dist-info/METADATA:3` 分别为 1.30.0、2.24.1。
- SDK `mcp/server/lowlevel/server.py:527–538,589–592` 的默认装饰器会自行 schema 校验并生成错误；继续直接 dispatch，不使用该默认前置校验。`streamable_http_manager.py:209–242` 的 stateless transport 使用 `mcp_session_id=None`，不改变。
- AsyncSSH `connection.py:4250–4267,4460–4470` 的公共 `create_session` 返回 `(channel, session)`；`channel.py:1149–1155` 先等待 channel-open，再调用 session_factory/connection_made，`1249–1267` 随后发送 exec、等待确认、调用 session_started、返回。
- `process.py:1240–1271` 的 `SSHClientProcess()` 可无参创建，stdin/stdout/stderr 到 session_started 才存在；`stream.py:460–490` 的 super.connection_made/connection_lost 初始化/结束流状态，子类必须调用。
- `channel.py:749–802` 提供公共 close/abort/wait_closed；本版本 abort 经 `_close_send:252–262` 撤销发送通道，后续 `_make_request:737–747` 不再发送 exec。这只是本地源码依据，必须用隔离协议测试验证“关闭标志已设后迟到回调零 exec”。生产不访问这些私有成员。
- `process.py:1228–1237` 的 process.wait_closed 还观察自身 cleanup；本方案不启用重定向，仍观察 process 与 channel，不能只等 worker 取消。

## 3. 文件实施清单与模块边界

| 文件 | 最终职责/修改 |
| --- | --- |
| 新增 `src/ssh_mcp_server/sessions.py` | SessionManager（保留该类名，迁移导入位置）、上述领域状态、单一协调锁、预留/入场/关闭/idle/断线/退役/任务监督。只依赖核心 DTO、ports 和标准库，不导入 MCP 或 AsyncSSH。 |
| `src/ssh_mcp_server/ssh.py` | AsyncSSHConnectionFactory、AsyncSSHPhysicalTransport、每次 exec 的 OwnedClientProcess/ExecAttempt；保留 observer、显式认证和 TOFU 事务，添加 keepalive。删除旧 Entry/Flight/Handle/AsyncSSHSessionLease/quotas/acquire/reaper。 |
| `src/ssh_mcp_server/ports.py` | 替换 SessionProvider/SessionLease 为 ConnectionFactory、PhysicalTransport、ExecAttempt、CommandChannel 等最小协议；见第 5 节。AuditSink 不改变语义。 |
| `src/ssh_mcp_server/models.py` | 新 limits、ConnectNodeInput/Data、CloseSessionInput/Data、execute 的 session_id、OperationContext/Record 的安全关联；删除旧 OperationBinding 的 lease admission 含义，以冻结 generation/node/revision 的 InvocationBinding 代替。可变领域对象只放 sessions.py。 |
| `src/ssh_mcp_server/config.py`、`errors.py` | 新默认/严格校验、三退役键及安全迁移消息、新业务错误。旧 transfer_timeout_s 拒绝保留。 |
| `src/ssh_mcp_server/operations.py` | 统一 begin/started/activate/invoke/finished/release；可撤销 admission、独立 worker、取消结果、进程级监督、恰一次完成审计。 |
| `src/ssh_mcp_server/commands.py` | 接受已入场 SessionOperation 与 command；保持过滤/CommandState，使用操作拥有的 ExecAttempt/readers，删除 acquire/invalidate。 |
| `src/ssh_mcp_server/mcp_server.py` | 四工具/schema/说明、strict 参数顺序校验、安全投影、业务 CallToolResult 兜底与按工具 DTO 校验。安全 ASGI/协议入口继续原逻辑。 |
| `src/ssh_mcp_server/inventory.py` | 新 SessionManager/PreparedInventory 类型；共享同一协调锁，generation 与 revision/退役计划同步发布。list_nodes 只取冻结 generation，不创建 name lease。 |
| `src/ssh_mcp_server/reload.py`、`app.py` | 引用/装配和明确退出顺序；保留原生 watcher/worker、HostKeyStore 事务和审计基础。 |
| `README.md`、`config.example.json`、`examples/http_client.py`、`docs/compatibility.md` | 最终四工具与拒旧迁移、容量/idle/keepalive/force 边界、无状态区别及实际验证范围。示例客户端默认仍只读发现，去除“两工具”表述；README 给显式四工具调用片段，不自动选首节点执行。inventory 示例结构无需变动。 |
| `tests/test_public_models.py`、`test_config_input.py`、`test_config_resolution.py`、`test_cli.py`、`test_examples.py` | DTO/schema/严格值/迁移错误和样例默认更新。 |
| `tests/test_sessions.py`、`test_commands.py`、`test_operations.py`、`test_inventory_sessions.py`、`test_inventory_reload.py` | 状态/竞态/审计/输出/发布模块覆盖；删除仅证明已退役 quota 规则的断言，以新规则对应替换。 |
| `tests/conftest.py`、`tests/inventory_support.py`、新增 `tests/ssh_protocol_support.py` | 保留 loopback 白名单，新增可释放的协议确认屏障与显式 connect/ID helpers，不读取实际配置。 |
| `tests/test_ssh_integration.py`、`test_http_integration.py`、`test_gateway_integration.py`、`test_inventory_integration.py`、`test_lifecycle.py` | 同期迁移整个有效 HTTP→SSH→审计/reload 回归；新增四工具和三取消窗口/closing 核心证据。 |

不改 `PROJECT_RULES.md`、总体设计、已完成任务设计/历史、版本、锁文件或依赖。纯 audit/known_hosts/policy/catalog/native watcher 测试保留；因旧导入/fixture 接口需要的适配只改相应测试与装配，不改变它们的业务语义。

## 4. 状态模型、数据迁移与所有权

### 4.1 内存模型

所有可变资源对象使用对象身份（`eq=False, repr=False`），不输出内部凭据。当前 revision 映射、NodePool、物理项、逻辑 ID、预留、BUSY/close_reservation、退役与所有权释放由 **SessionManager.state_lock 一把锁**保护。SDK 回调和 worker 保存不可变归属引用，不按 name 重查资源。

| 对象 | 最小字段/状态 | 所有者与释放条件 |
| --- | --- | --- |
| NodeRevision | 唯一递增 revision、冻结 node/endpoint/imported key、accepting；当前与历史分离 | Manager；无物理项/预留/Operation 引用后回收历史 revision。metadata-only 保留 revision，最新 generation 的 node 投影单独更新。 |
| NodePool | name、按稳定创建序的 physical 项集合 | Manager；仅当前 name 已删除且全部资源为零后可删除。删除再同名新增时复用尚未清空的同一账本。 |
| PhysicalConnection | pool、固定 revision、序号、`CONNECTING/READY/DRAINING/CLOSING`、transport/observer、flight、ID 集合、reservation 集合、close future | Manager；CONNECTING 预留本身就是一项物理额度，不再另加计数。只有建连未产生任何资源且 task 已结算，或已确认 transport.wait_closed 后才移除。 |
| ConnectionReservation | 唯一 token、PhysicalConnection、冻结 binding、调用 deadline、`RESERVED/APPROVED/COMMITTED/RELEASED`、owner context | 一次 connect 调用；新 ID 提交或本调用失败/取消恰一次结算。APPROVED 才可驱动/等待 flight，不能用“waiters 数”代替容量。 |
| Flight | 物理项引用、首个 approved 启动时固定 deadline、唯一 build task、build-result future、abandoned、半连接 observer | 物理项；task 及半连接最终由 Manager 监督。无有效预留则停止发布并清理，保留额度直到实际结束。 |
| LogicalSession | 随机 session_id、固定 physical/revision、`IDLE/BUSY/CLOSING`、idle_since、operation、close_reservation、close future、retiring | Manager；CLOSING 不可逆。索引可先禁止可见，归属 ID 仍留在 physical 集合直到其全部资源结算。 |
| SessionOperation | session/physical/revision/node 冻结引用、context、previous_idle_since、cancel_reason、exec_attempted、worker、ExecAttempt、readers、CommandState、结果 future、terminal future、受监管 finalizer | 每 ID 最多一个；terminal 仅在 worker/opener/channel/readers 结算且 execute 的 finished 审计尝试结束后完成；不能以请求已返回认定 terminal。 |
| CloseReservation | session、owner token、加入者引用、既有/待建 close future | 一个拥有关闭资格的调用；started 前可撤销。重复 force 只加入同一 close future，每个调用仍独立审计。 |
| InvocationBinding | 冻结 generation、node/revision、已登记 admission token（connect、execute、close 或只读） | OperationContext；list 冻结 catalog，execute/close 从 ID 精确解析，不根据用户 name 解析。不是公开可兑换 lease。 |

不持久化 ID，不建无限 tombstone 表。`secrets.token_urlsafe(32)` 生成 256 位随机源 ID，索引冲突重生；ID 不 trim、不解码、不转换大小写。外部 schema 严格 string、长度 1–128；空/超长/不匹配实际索引的字符串统一 SESSION_UNAVAILABLE，不把普通字符串猜成节点名。

### 4.2 必须始终成立的不变量

1. `len(pool.physicals) <= max_connections_per_node`，包含所有 revision 的 CONNECTING、READY、DRAINING、CLOSING 及半连接。
2. 对每 physical：`len(owned_ids) + len(uncommitted_reservations) <= max_sessions_per_connection`。BUSY、CLOSING、不可再入场的旧 ID 仍计 owned_ids；COMMITTED 预留与 ID 只计一次。
3. 一个 session 固定一条 physical；不迁移、不自动建连、不重发已发送命令。每 ID 最多一个 SessionOperation，清理也属于占用。
4. 任何尚未结算 task/channel/reader/半连接都有直接所有者及 Manager 监督链。finalizer 不能在异常 finally 中无条件减容量。
5. 只在同步状态事务内移动计数；网络、文件、审计 append、线程 join、wait_closed 均在锁外。
6. 物理项最后 ID 删除且无预留、opener 等未发布资源后立即转 CLOSING，不能再分配；不设连接空闲保留期。

### 4.3 配置迁移

limits 最终为：connect_timeout_s=15、command_timeout_s=60、max_output_bytes=1048576、shutdown_grace_s=5、max_sessions_per_connection=10、max_connections_per_node=5、session_idle_timeout_s=1800、ssh_keepalive_interval_s=15。

新增容量使用现有 strict PositiveInt，拒 bool、浮点、字符串、0、负数；新时限/keepalive 使用现有 Duration，拒 bool、字符串、NaN、Infinity、0、负数。limits 固定启动，不随 inventory 更新。

扩展 `_reject_removed_fields`，按固定字段顺序检测键存在：transfer_timeout_s、idle_connection_s、max_concurrent_operations、max_operations_per_node，原值一律不读取/回显；新旧并存也拒绝。保留 CONFIG_FIELD_REMOVED，并用受限 location 的已知字段映射固定迁移说明：transfer 删除；idle 需显式选 session_idle_timeout_s（或省略使用 1800），其余两者删除且不映射到连接数。同步扩充 errors._FIELDS，不能拼接任意输入进消息。启动和 legacy parse_inventory 同检；split inventory 仍拒未知 service 节。无 ID 数据迁移；管理员修改配置后重启并显式 connect。

## 5. 接口定义

### 5.1 公共 MCP 工具

所有 inputSchema `additionalProperties=false`；公开 required 与模型一致，不为绕校验改 optional。

| 工具 | 输入 | 成功 data | deadline |
| --- | --- | --- | --- |
| list_nodes | 既有 name?/group?/tags?，省略/{} 返回完整配置顺序目录 | nodes 白名单 | 保持现有只读语义 |
| connect_node | name: strict str，沿用 label 1–128 校验 | session_id、name、idle_timeout_s | 调用开始至提交，connect_timeout_s，含审计/TOFU 等待 |
| execute_command | session_id: strict str；command: strict 非空 str，保留原串 | 既有 CommandData 全字段 | command_timeout_s，含入场/审计/开通道/读取 |
| close_session | session_id；force: strict bool=false | session_id、closed=true | 从调用开始的 shutdown_grace_s 等待上界，另受进程 shutdown deadline 限制 |

合法 tools/call（arguments 对象或省略）业务校验顺序：

1. execute/close：arguments 省略视为 `{}`；缺 session_id → SESSION_ID_REQUIRED（旧 name-only 优先同此）；存在但非字符串含 null → INVALID_ARGUMENT，固定消息提示先 connect 获得 ID；字符串为空/超长 → SESSION_UNAVAILABLE。
2. 严格验证 command/force/额外字段，再查 ID 状态。合法形状未知 ID → SESSION_UNAVAILABLE；有 ID 又传 name/host/port/username 等 → INVALID_ARGUMENT。command 不 trim；空字符串拒，纯空格仍是非空原串。force 0/1/字符串拒。
3. params.model_extra、task 扩展按现有业务 INVALID_ARGUMENT；unknown/upload/download 名称统一安全 INVALID_ARGUMENT，无运行入口。arguments 为非对象、缺 tools/call.name 等由 SDK 协议边界处理，不重写 JSON-RPC。
4. ID 有 close_reservation/CLOSING → SESSION_CLOSING；退役/断线/恰到期/已删除 → SESSION_UNAVAILABLE。正常可入场 BUSY → SESSION_BUSY。retiring 的 BUSY ID 虽保留所有权，对新调用仍为 UNAVAILABLE。

错误码按总体设计 6.2 全部实现：SESSION_ID_REQUIRED、SESSION_UNAVAILABLE、SESSION_BUSY、SESSION_CLOSING、SESSION_CLOSE_FAILED、NODE_CAPACITY_EXCEEDED、NODE_CHANGED、OPERATION_CANCELLED，加既有错误；类型错误恢复指引使用固定 INVALID_ARGUMENT 消息，不回显参数。

每个业务结果都为 HTTP 200 / JSON-RPC result / CallToolResult，isError 与 ok 互反，TextContent JSON 与 structuredContent 深度相等，完整保留 `{ok, operation_id, data, error, audit_warning}`，null 不省略。execute 非零/超时/超限/主动取消等可保留 CommandData。tools/call 从 dispatch、业务 runner 到 DTO/序列化失败均在工具专属兜底内构造安全 INTERNAL_ERROR 信封；只有非 CallTool handler 才用原 McpError guard。保持原 operation_id、audit_warning，禁止原异常 str。身份验证、Origin、Host、路由/媒体类型/畸形协议保持既有标准 HTTP/协议错误。

### 5.2 领域用例与 runner hooks

OperationRunner.run 扩展三个明确阶段 hook：`prepare(context)`、`activate(context, admission)`、`finalize(context, admission, outcome)`；prepare 只做严格业务校验及锁内状态预留，activate 必须在本调用 started 成功后运行，finalize 负责 rollback 或最终状态结算。prepare 的 OperationError 保存为待报告 outcome，仍写统一 started/finished；门禁已关闭/started 无法写时按 AUDIT_UNAVAILABLE 返回，不产生远端动作。

Manager 对应接口：`reserve_connect(current_generation, name, context)`、`activate_connect(reservation)`、`commit_session(reservation)`、`reserve_execute(session_id, context)`、`reserve_close(session_id, force, context)`、`activate_close(reservation)`、`rollback(admission)`、`complete_operation(operation)`、`reap_once(now)`、`on_disconnect(physical)`、`plan_inventory/install_inventory`、`begin_stopping/aclose`。接口不接收连接覆盖参数；reserve/commit 的状态段只允许在同一锁内执行。command service 为 `execute(operation, command)`，不接受 name，不再调用 acquire。

### 5.3 SSH 边界（公共库 API）

以下是 ports 的契约形状，名称可按 PEP8 实现，不增加通用框架：

- `ConnectionFactory.prepare(node)`：离线生成 endpoint/冻结 key；线程工作由现有 _settle 接管，候选准备不发网络。
- `ConnectionFactory.connect(prepared_node, deadline, on_lost) -> PhysicalTransport`：真实认证+TOFU commit 后返回；部分连接从 observer.connection_made 起归该 build attempt，失败/迟到由它关闭，直到确认结算。on_lost 标记的是该实例。
- `PhysicalTransport.is_healthy() -> bool`：observer.dead/is_closed；`begin_exec(command, control) -> ExecAttempt` 是**同步工厂**：先创建并登记 attempt/取消标志，再调度 opener task。control 包含该 Operation 的停止标志/截止点，不能引用 MCP 请求 task。`close()/abort()/wait_closed()` 只由 physical 所有者调用。
- `ExecAttempt` 拥有 opener、捕获的 channel/process、资源完成 future；`wait_started()` 等待公共 create_session 正常返回并提供 CommandChannel；调用者使用 shield，不把取消传给 opener。`request_stop(reason)` 同步幂等设标志并对已捕获 channel 局部 terminate/close；`wait_settled()` 只在 opener 结束、channel/process closed 后成功。
- `CommandChannel` 保留 stdout/stderr ByteReader、exit_status/exit_signal、stdin EOF、terminate/close/abort/wait_closed。abort 必须是 channel.abort，不是 transport.abort。

生产 SSH 开 exec 只调用 `connection.create_session(factory, command=原串, encoding=None, request_pty=False, env={}, send_env=[])`，不调用 create_process、不读写安装库私有成员、不 monkeypatch。factory 返回 `OwnedClientProcess(asyncssh.SSHClientProcess[bytes])`：

1. 构造时已持有 ExecAttempt；connection_made 先把公共 channel 同步登记至 attempt，再调用 super 初始化流状态；若停止标志已设或 deadline 已过，立即公共 channel.abort() 并禁止后续业务 reader/EOF 动作。该同步回调无 await，不取异步锁，不发送其他远端动作。
2. session_started 调用 super，再记录 exec 已确认；若停止标志已设则关闭本 channel；只在真正 started 后访问 stdin/stdout/stderr。正常路径立即 write_eof，不发送交互输入。
3. opener 协程真正进入 create_session 前再次检查停止标志/deadline，若已停止则在尚无 channel-open 的情况下直接结束；不能因任务晚获调度而在 force 后新发开通道请求。opener 返回/失败始终由 attempt 观察；返回结果先复查停止标志，迟到 process 只能清理，不进入命令执行第二次或发布给其他 ID。回调仅修改 attempt 私有事件循环本地状态；更新 Manager 索引/计数须异步取得 state_lock。
4. connection_lost 调 super 并记录本通道完成；它不是物理断线 observer，不能因通道拒绝就使全连接失效。

## 6. 同步顺序、数据流与关键逻辑

### 6.1 统一操作与审计顺序

1. 为每次调用生成 UUID operation_id、单调开始时间/总 deadline，先检查 stopping 与 sink.available。参数/状态失败不记录原 args；可验证的 name/command/force 才进白名单，session_id 只计算 SHA-256 hex session_ref。
2. 执行业务校验；在 state_lock 内创建可撤销 admission：connect 槽位、execute BUSY+SessionOperation、close_reservation 或 list 的 generation 快照。不能 await 审计、网络、TOFU、线程 I/O。状态拒绝保存固定 outcome，依然走第 3/6 步。
3. 锁外 append(started)。失败或请求已取消则锁内撤销本 admission：不启动 build/exec、不使 close 不可逆。若该 physical 尚被其他预留拥有，绝不能取消别人的 flight。审计线程实际开始后保留现有 shield/join，不用超时将线程遗弃。
4. started 成功后再次检查 deadline/取消。activate 接通已预留的业务；只在这里启动/加入 build、允许发 exec、或提交 CLOSING。审计期间 reload 若已退役 execute，先前已获 BUSY 的命令仍可按冻结旧目标执行；connect 提交必须复查当前 revision，close rollback 也不得恢复已退役 ID。
5. execute 的业务 worker 单独 create_task，由 SessionOperation/Manager 注册；MCP 调用只 shield 等 outcome。force 仅标记并取消该 worker，runner 不因 worker CancelledError 重抛请求取消；将可观察结果转换 OPERATION_CANCELLED。真实请求取消另走局部停止通知，在监督任务中继续结算和完成审计，可向已断开的请求传播取消但不能丢所有权。
6. 锁外 append(finished)，每 operation_id 恰一次尝试；失败保留实际 outcome、audit_warning=true、sink 熔断后续新操作，不回滚已发布 ID/命令/关闭/catalog。
7. finished 尝试结束后锁内完成 admission/Operation 终态。执行尚有 opener/channel/readers 未收敛时仍 BUSY/CLOSING，注册 finalizer；不能在 finally 无条件回 IDLE。资源后来全部完成且 finished 已尝试才完成 terminal future。执行拒绝/未尝试 exec 恢复原 idle 点；已尝试 exec 则在最终结算点重计 idle。

result future 表示可返回 outcome，terminal future 表示上述完整结算。execute 可以在 deadline+清理等待预算后返回有界超时/取消结果，但只要资源未结算，其 SessionOperation 和 ID 槽位继续留存；转 CLOSING 后不可再执行。冻结 CommandData 前先停止/join readers，或使 CommandState.finalized 后拒绝任何再追加；受监督 reader 后续完成仍计资源所有权，不能将可变 buffer 暴露给调用者。

### 6.2 connect 原子预留和 flight

锁内按固定创建顺序：当前 revision 的健康 READY 有槽位 → 当前 revision 未 abandoned 的 CONNECTING 且有槽位 → 若 name 账本未满，新建 CONNECTING 物理项及第一个预留 → 否则立即 NODE_CAPACITY_EXCEEDED。不等待容量释放，不循环等待 closing。READY 复用优先于 flight；不同 name 即使同 endpoint 也不合池。

一次 connect 只拥有一个 reservation；同 flight 可有多个 reservation，但总槽位始终受上限约束。RESERVED 包括尚等 started 的申请，也计容量；APPROVED 表示 started 成功，首个 approved 的 activate 原子确定 build task/deadline。预留时不启动 SSH，某首申请 started 卡住也不妨碍另一个已通过 started 的申请启动同 flight。

flight.deadline 在首个 approved 调用启动时固定，不能晚于该调用总 deadline；后加入者等待截止为 `min(自己的 deadline, flight.deadline)`，不延长共享 build。某调用超时/取消用 shield 保住 build，撤销自己一个槽位；其他 approved/尚持有效 reservation 的调用仍拥有物理项。只有“无任何有效 reservation 且无任何已提交 ID/Operation 所有权”的已启动 flight 才能 abandoned+CLOSING 并清理，不能让迟到成功变 READY；若已有 ID，最后一个未提交等待者撤销只释放自身槽位，绝不关闭该 transport。若尚未启动且无资源/task，撤销最后 reservation 可立即删物理项。

Factory 只在锁外执行 endpoint lock → 获取 pin → 显式 AsyncSSH connect/认证 → 核验实际 server key → commit(pin)。保留 `config=None`、禁 agent/默认 key/config/certs/代理、显式认证顺序与所有既有安全参数；添加 `keepalive_interval=limits.ssh_keepalive_interval_s`，明确 `keepalive_count_max=3`，不新增配置。认证成功且 commit 完成才交给 Manager；deadline 过后不启动下一远端动作，已开始 commit 的实际 I/O 仍按原事务观察，不撤销已可靠保存的 pin。

build 成功后先在 state_lock 下复核 physical 身份/状态、observer 健康、service/revision及剩余归属，将认证与 TOFU 完成的物理项置 READY 并完成共享 build-result；不代替所有调用批量发布 ID。每个已通过本调用 started 的 APPROVED 等待者再锁内执行 commit_session，复核其未退役/未取消/未过 deadline 的预留，生成自己的新 ID。尚等 started 的 RESERVED 继续占位，绝不能提前生成 ID；连接此时已 READY 也不绕过审计。转换无 await，COMMITTED 预留移出集合、ID 加入同一 physical，idle_since=提交时 now。metadata-only 新 generation 保留 revision 可提交；身份变化/删除报 NODE_CHANGED（即使旧 physical 已清完），不发布旧 ID。一个调用提交失败不阻止其他有效调用。build-result 已完成后仍有预留/ID则保持同一物理项，不能因 flight 等待者归零回收已被认领连接。

断线竞态、TOFU/认证失败或最后调用取消之后，由一个 build finalizer 观察所有迟到返回及 observer 半连接；只关闭它拥有的未发布 physical，不能影响别的池项。失败不缓存，不自动重发；下次显式 connect 可在仍有空余物理额度时尝试。若半连接/物理 close 未完成，即使所有 reservation 已撤销，原物理项仍 CLOSING 占额。

connect 成功提交后请求取消/HTTP 丢响应，不撤销 ID 或复用其 token；正常 idle 回收。finished 审计失败也保留真实已创建 ID 和成功 data，仅 warning；客户端不得将未收到结果当成未连接。

### 6.3 execute、idle 与输出

state_lock 内检查：已知 ID → 未退役且 physical 健康 → 无 close_reservation/CLOSING → IDLE 且 `now < idle_since + timeout`，否则按 5.1 错误。恰到期将其不可入场并调度内部关闭，再报 UNAVAILABLE，不等 reaper。成功原子 IDLE→BUSY，登记唯一 SessionOperation、previous_idle_since 和冻结 node/physical；BUSY 包括 started、过滤、开通道、读取、清理及 finished 尝试。

started 通过后过滤原始 command（既有 blacklist search / whitelist fullmatch），不 trim/拆行/包装。过滤、审计或 deadline 在 exec 尝试前拒绝，恢复 previous_idle_since；若此时已过期，直接进入到期回收。调用 begin_exec 前最后检查 stop/deadline，并在同一事件循环无 await 的段中设 exec_attempted 与登记 attempt/opener；不允许“发起任务后尚未登记”窗口。

正常得到 process 后 EOF，stdout/stderr 两 reader 并行，沿用共享原始字节上限和分流增量 decoder；恰好达到 max_output_bytes 可成功，多一字节才超限。reader 同步计数段不 await；成功需两 reader 结束并获得退出状态。0 成功；非零 REMOTE_EXIT_NONZERO；缺状态/信号/通道拒绝 EXECUTION_FAILED，未知码 null。超时、超限、主动取消保留已确认前缀和相应标志。remote_process_may_continue 保守 true；不因收到 close/TERM ACK 宣称进程终止。

取消/通道失败只局部收尾；健康 transport 保留，单通道 MaxSessions 拒绝不清空所有 ID。已尝试 exec 且资源和审计最终结算后，若 ID 仍有效则 BUSY→IDLE、idle_since=此刻；非零/已收敛超时同样重计。retiring、force、实际断线或未收敛则 CLOSING，不能回 IDLE。

idle 只属于每 ID：connect 提交起算，BUSY/清理暂停；list、失败调用、busy/closing 拒绝、connect 其他 ID、keepalive 不刷新。reaper 与入场共用 state_lock/同一 `>=` 判断，默认每不超过 1 秒扫描并发起过期回收；假时钟注入统一 monotonic callable，不 monkeypatch 整个 asyncio 时钟。A/B 共 transport 仍独立到期，A BUSY 不保护 B。

### 6.4 close、force 和三个取消窗口

正常 close BUSY 立即 SESSION_BUSY，不预留关闭资格、不取消命令、不刷新 idle。IDLE close 或 force BUSY：锁内设置可撤销 close_reservation，立即封住 execute 入场；锁外 started；成功后锁内提交 CLOSING 和唯一 close future，才通知 worker 局部取消。started 失败撤销自己资格，保留原 ID/command/idle；若期间独立完成了命令或发生 reload/断线，按那些事实结算，不恢复过时 BUSY/IDLE 快照。

CLOSING 或已有 close_reservation：normal 返回 SESSION_CLOSING；force 加入同一 close future。若最初资格尚待 started，则 joiner 等待该资格结果，不得替对方提前取消；原资格 started 失败时 joiner可在自身 started 已成功、仍有预算且 ID 有效时重新竞争资格，否则返回稳定错误，绝不悬挂。所有调用各有 OperationContext/started/finished，只有一个 finalizer 真正取消/释放。

force 不取消 ASGI/MCP 请求，只设 SessionOperation.cancel_reason 并取消已登记的独立 worker；worker 尚未创建（例如 execute 还在 started 审计等待）时也先保留 stop flag，后续 activate 必须直接结算取消，不能再发 exec。worker 若已提交真实 outcome，保留真实结果；否则得到 OPERATION_CANCELLED 与有界部分输出。close 等待 execute terminal（包括 execute finished 尝试），但 execute 的 terminal 不等待 close future，防止循环等待。命令结束时仅交还自身资源给 close owner，不使 CLOSING 回 IDLE。

| 取消窗口 | 已有资源与动作 | 迟到结算及必要断言 |
| --- | --- | --- |
| channel-open 确认前 | 没有公开 channel；设置 stop flag，取消业务 worker，opener shield 保留，不裸 cancel create_session | 返回 close budget 到期可为 CLOSE_FAILED；后续确认触发 connection_made 登记 channel 后立即 abort，此时尚未发 exec；观察 opener 异常与 channel.wait_closed。B 的 transport/在途/后续 exec 保持成功。 |
| channel 已取得，exec 确认前 | connection_made 已捕获 channel，exec 可能已发送；terminate 只在合适 started 状态尝试，立即 close/必要 abort 自己 channel | 结果未知不重发；opener 等 exec/close 结果并最终观察结束；不把未获得 process 当无资源。B 不受影响。 |
| exec 已接受，上层迟到返回 | 已有 channel/session_started，但 wait_started 尚未交给 worker | stop flag 先关闭拥有的 channel；opener 迟到返回只关闭同一个 process，不创建第二次 exec/readers；若确认 terminal 更早则保留已完成结果。 |

清理顺序：同步标停止 → 通知/取消业务 worker → 局部 terminate（可用时）/close channel → cancel 并观察 readers → 观察 shield opener 和迟到 process → 必要时公共 channel.abort → channel/process.wait_closed → execute finished 尝试 → terminal → 删除该 ID。清理等待上界使用 shutdown_grace_s，受进程 shutdown deadline 缩短；同一 explicit close 从调用开始计算绝对预算，不能为每个 await 重置预算。超时/execute 清理最多额外用一段同样上界；不通过 `_settle` 无限等永不确认的网络 opener，使工具无法返回。

预算到但任一资源未确认：close 返回 SESSION_CLOSE_FAILED，ID 保留 CLOSING、所属槽位和 Manager supervised finalizer；execute 返回其取消/超时等真实结果且不再可入场。future 用 shield 加 timeout，不取消 future/finalizer。再次 force 可等同一个 future；预算每个新调用独立，不能重发 cancel/exec 或重复释放。审计已熔断时外部新 force 仍被门禁拒绝，内部 closing finalizer 继续推进。

删除最后一个 ID 之后、没有 reservation/未发布 Operation 所有权时立即开始 physical.close。若 physical.wait_closed 在本 close 预算内不能完成，返回 SESSION_CLOSE_FAILED，**ID 可以已删除，物理账本仍占位**；不重建该 ID、不保存无限墓碑。此时重复旧 ID 为 UNAVAILABLE。单 ID close 的 closed=true 仅当它应等待的本地资源及最后物理关闭均结算；同连接还有其他 ID 时只需本 ID 结算。

请求取消、HTTP transport 终止、命令 deadline/输出上限共用 request_stop/局部清理。普通请求取消后若本 ID 健康且清理完整可最终 IDLE；未收敛转 CLOSING。跨 POST cancelled 通知不依赖 SDK 临时 request map；force 的进程级 session_id→Operation 绑定才是可靠关闭入口。

### 6.5 reload、断线和同步 publication

保留现有候选读取/校验/原生 watcher/epoch guard。prepare_inventory 在锁外完成 endpoint/key 的有限线程工作；plan_inventory 在 state_lock 内构造**无可见变更**的完整 plan，包含新 current revisions、待退役 ID/physical、catalog generation，所有可能失败的准备先完成。

publication 锁序严格为：`sink.redaction_barrier → state_lock`，同步提交次序为安装预分配的秘密并集、revision/accepting 与 ID 入场标志、generation/catalog 指针；同一 critical section 无 await/SSH/文件 I/O。退出该 section 后再创建/唤醒清理 worker、写 reload record，不能让 observer/新命令看见半提交状态。同步调度清单可在锁内登记，实际协程 I/O 必须等待解锁。

- metadata-only：按总体设计的有效连接身份 tuple 比较相等，保留 revision、physical、LogicalSession 对象/idle 值、connect reservations/flight；新 list 看到新元数据，新入场操作冻结最新 generation/node，已有操作保留旧 binding。
- 删除/重命名/连接身份变化：提交点立刻取消旧 revision accepting；旧 ID 在相同锁下对新 execute/close 不再可入场。IDLE 转内部 CLOSING；BUSY 设 retiring，保持已入场命令在旧 deadline 内完成，不被 reload 取消。其最终结算后删 ID。close_reservation 若未完成审计也不能导致恢复旧 ID 入场。
- 旧 connect 预留/flight 不得发布 ID，调用最终 NODE_CHANGED；可通知其等待者及早结束，仍须由旧 build 所有者收敛迟到/半连接。metadata 变更不触发 NODE_CHANGED。
- name 账本跨 revision 不清零；同名删除重加也沿用旧 closing 占额。旧 callback/finalizer 只修改它捕获的 physical/revision/ID 对象，从集合删除还须对象身份相等，不能 pop(name) 删除新映射。
- 凭据新秘密先于 generation 可见，旧秘密沿用现有进程期单调并集；reload 不改 known_hosts、不触发建连、不改变启动环境、limits、filter、HTTP 或 logging。

物理 observer.connection_lost 同步先设 dead（阻止锁外下一动作），异步调度 Manager.on_disconnect(physical)。入场锁内还需检查 observer/transport 健康，消除通知任务尚未跑的窗口。实际断线在锁内将 physical 禁分配/执行、全部 ID 不可用，已知结果/输出仍交给各 Operation 结算；断线不换绑、不自动 connect，不因普通 exec 拒绝调用这一路径。物理 wait_closed/所有资源结算才归还名额。

### 6.6 审计投影与退出

OperationContext/Record 增 session_ref（session_id UTF-8 的 SHA-256 小写 64 位 hex）及 force 的严格布尔白名单；可用 typed 字段明确存储，禁止从任意 dict 全量 dump。connect started 尚无 ID则 session_ref=null，成功 finished 填摘要；execute/close 从 ID 冻结归属得 node_name，不重新找当前同名节点。未知/无效字符串不回显，避免日志垃圾；原 ID 一律不落日志。command 仍只经过既有 Redactor（先字面秘密、再正则），结果真实 stdout/stderr 不脱敏不入审计。

所有业务拒绝包括参数/ID/busy/capacity 均统一 started/finished；sink 已不可用或 started 无法落地是门禁例外，不谎称日志已写。finished 失败不改变实际成功/失败及部分结果，后续四工具门禁关闭；idle/断线/reload 已提交后的内部 closing/退出收尾不受此门禁阻断。both 仍不保证跨介质原子性。

退出使用一份总 deadline：先同步关 runner admission/registry publication/manager admission → 停 native watcher 和 reload worker → 宽限内等已入场 execute → 对未结束的每 ID Operation 发局部停止，观察结果/finished → 撤销未提交 connect/close reservation 并接管 late build → 删除已结算 ID/关闭空 physical → audit → known_hosts 单写锁。runner._active 不能只注册 HTTP task，还必须监督脱离请求的结果/完成审计任务；Manager 持所有尚未结算 finalizer。

正常有限故障下反复 aclose 幂等、最终资源为零。shutdown 总 deadline 后停服可 abort 进程拥有的 physical（此时已全局封闭入场，不属 force 的误伤路径）；仍不确认的网络资源保留明确 owner/固定诊断直到实际收敛或进程退出，不清空账本伪称完成。既有不可取消线程审计/本地 I/O 仍需观察真实结果，可超过 grace；不新增“保证任意内核 I/O 都有界”的承诺。

## 7. 关键实现决定（ADR）

| 决定 | 背景/选项 | 选择及代价 |
| --- | --- | --- |
| 一个会话协调器替换旧池 | 继续旧 lease 外包一层、双池并存、整体替换 | 按总体设计整体替换，避免 name 旁路/双计数；代价为全部旧 fixture/调用链需迁移，不能仅新增未使用 sessions.py。 |
| 物理账本覆盖同名所有 revision | 按 revision 分池限额、固定 50 ID、name 跨代账本 | 采用 name 跨代物理项 + 每连接 ID/预留计数；代价是旧 closing 可阻塞新目标 connect，明确容量错误而非排队。 |
| 公共 create_session + process 子类回调 | create_process 取消后整连接 abort、私有库 patch、公共回调 | 使用公共回调及 shield opener，先拿 channel 再等 exec；代价为两个完成时点和迟到监督，协议未确认可持续占额。 |
| 业务结果与完整终态分开 | force cancel HTTP 请求、无限等清理、拆分 result/terminal | 取消独立 worker，HTTP 可返回工具信封；terminal 包括资源与 finished 尝试。代价是“响应已失败”后仍须监管 CLOSING。 |
| 统一可撤销 admission | started 后才抢状态、锁内写审计、先预留后门禁 | 先锁内可撤销预留/BUSY/close_reservation，锁外 started 再激活；代价为 rollback 需与 reload/独立完成共同结算，不能恢复快照覆盖新事实。 |
| 保留已有 publication/监视 | 全量重做 watcher、改轮询、沿用 barrier | 沿用 barrier→state_lock 同步提交及原生监视；代价为严格锁序、准备/提交/排空分离，继续如实披露 Linux 未实测边界。 |

均为总体设计的实施细化，无新技术选型、未经授权的限额或偏离。

## 8. 同期测试方案

以下是 fixer 必须新增/迁移的验收证据，执行由后续 test-runner 完成。按项目现有 `asyncio.run`、pytest markers、tmp_path、假凭据、屏障风格实现，不增加测试框架。任何关键测试不得仅在 TASK-013 计划中出现。

### 8.1 模块与确定性竞态

| 编号/位置 | 场景与断言 |
| --- | --- |
| M1 `test_public_models.py/test_config_input.py/test_cli.py` | 四 DTO/required/extra=false，force strict；全部新默认，容量值 bool/float/string/0/负数拒，duration 非有限/非法拒；四退役键单独/新旧并存/任意旧值均安全 CONFIG_FIELD_REMOVED，legacy 同检，split strict 不变。 |
| M2 `test_sessions.py` | 每次新 ID、冲突重生；前 10 一连接、第 11 新连接、默认第 51 立即容量失败；改配置 2×3 后第 7 失败，证明无固定 50；同 endpoint 不同 name 不合池。50+并发申请在所有屏障点两个不变量成立。 |
| M3 `test_sessions.py/test_operations.py` | 同 flight 预留计数上限；首申请 started 卡住、第二 approved 能启动；首/中/最后等待者取消/超时、失败/认证/TOFU/commit/deadline 竞争；一人取消不终止别人、不延长 flight；已有成功提交 ID 时，最后未提交 reservation 取消只还自己槽位、该 ID 继续使用同 transport；未发布半连接关闭卡住仍占物理额，放开后只释放一次；提交后丢响应 ID 等 idle。 |
| M4 `test_sessions.py/test_commands.py` | 同 ID 竞争只一个 worker/opener，另一立即 BUSY；A 清理屏障中仍 BUSY。5 个同节点不同 ID、17 个以上跨 ID 在释放工作屏障前同时到执行点，不以运行耗时推测并发，不存在旧 semaphore/队列。 |
| M5 `test_sessions.py` | 注入单调假时钟：A/B 共 transport 不同 idle、恰到期拒、reaper 未跑亦拒、BUSY/清理/finished 等待暂停；过滤/参数/started 拒绝不续租；非零/已收敛超时最终才重计；keepalive/list/B 活动不影响 A。最后归属删除立即 close，wait_closed 卡住仍占额。 |
| M6 `test_sessions.py/test_operations.py` | normal BUSY close 无取消/无状态变化；force 资格与 execute 双向竞争；started 失败 rollback 零远端副作用；close 审计等待期间命令先结束/发生 reload/断线，不能恢复旧快照；重复 force 加同 future、normal CLOSING、first close started 失败的 joiner 有明确结局；close 预算不重置。 |
| M7 `test_commands.py/test_operations.py` | 保留双流大输出、精确边界、UTF-8 跨块/UTF-16 BOM/替换、非零/无状态、原串/黑白名单；timeout/limit/force 保存部分 CommandData，terminal 已提交结果不改取消；worker 与请求不同 task；外层可返回 OPERATION_CANCELLED，finished 恰一次。 |
| M8 `test_inventory_sessions.py/test_inventory_reload.py` | metadata 逐字段保留 ID/physical/idle；身份 tuple 八字段各触发退役，idle ID 禁入，已 BUSY 操作原目标完成；建连中换代 NODE_CHANGED/metadata 可成功；删除重加同名、旧/新/closing/connecting 同限额；旧 finalizer 迟到不删新资源；新旧秘密并集/发布前 barrier；无效候选所有指针不变。 |
| M9 `test_operations.py/test_audit.py/test_audit_console.py` | 四工具含失败的白名单投影、session_ref 固定摘要且无原 ID；file/console/both started 失败各类 admission rollback、零 build/exec/close 副作用；finished 成功/非零/timeout/cancel/close 失败真实结果与 warning保留，之后 gate 关闭，内部 finalizer/reaper 仍推进。 |
| M10 `test_sessions.py/test_lifecycle.py` | observer.dead 通知异步处理前已拒入；实际断线同 physical 所有 ID 失效，不换绑、不重放；旧 disconnect 不碰新 physical。反复 shutdown/断线/reaper/reload/close 竞争幂等，正常释放后 connections、IDs、reservations、opener/readers/worker/finalizers、locks/handles 为零；未完成者明确 CLOSING owner。 |

### 8.2 隔离 SSH 协议证据（本任务必交）

继续 `tests/conftest.py:182–268` 的 fixture-owned 数值 loopback、临时 host/user key、假密码和 accept/handler 资源收敛。新增 `tests/ssh_protocol_support.py` 只用于 fixture：

- 使用 server_factory/session_factory 保存每个测试通道、对应连接与原始 exec 次数。channel-open 窗口沿用现有公共 `send_channel_open_confirmation` 拦截点，但只拦 fixture-owned 连接上的指定 A 通道，保存确认参数并用显式 release 补发；B 确认正常通过。不能像旧测试丢掉确认后只能断 transport。fixture 退出先释放并观察延迟确认任务，再清理监听器。
- exec 确认前窗口只在指定 A 的 server channel 实例发送边界暂存 `MSG_CHANNEL_SUCCESS`，独立记录 exec_received 和 ack_sent；其他通道包正常发送。测试夹具可包装该实例 `send_packet`，在 release 后仅向仍存活的通道交付原 ACK；若 close 握手已结束则丢弃未发的 ACK，绝不向已删除通道发包误损整个 transport。不能仅用晚启动 process_factory 假装 exec ACK 未发。此测试 hook 依据本地 `channel.py:431–445`（响应后启动 session）的真实顺序，生产不得使用私有 hook；依赖升级时重核。
- exec 已接受迟到返回窗口可包装生产边界调用的公共 create_session，先实际完成真实协议、记录 accepted，再在返回前屏障；不取消这个 wrapper 后丢掉返回值。connection_made/session_started 的真实事件必须记录。
- 每窗口分别做 force、operation deadline、外层调用取消：在同一 physical 上预先创建 A、B，B 有进行中命令和 A 关闭后的新命令；断言 B 使用同一 transport 成功，不重建、不被取消；A 原始命令最多发送一次。确认前取消后释放屏障必须零 exec；其他窗口明确可能执行，绝不重发。
- 确认无限挂起时 close 在预算内 SESSION_CLOSE_FAILED，A CLOSING 占槽，物理占额，B 正常；再次 force 等同 future，放开后 opener/channel/readers/worker 均被 join，A 删除并恰一次释放。另以 transport.wait_closed 屏障证明最后 ID 删除后物理额度仍保留。
- 正常真实 exec 验证原字符串、多行/中文、无 PTY、stdin EOF、每命令独立通道/环境，不用固定 shell 包装。fixture 只证明 SSH exec 请求隔离；真实 Linux/Windows shell 不保存 cd/env 的兼容性仍如实待实机核验。
- 延续密码/普通 key/加密 key、禁本机凭据、认证失败不 pin、真实 TOFU commit 门禁/损坏/换 key/别名锁、连接超时、断线。keepalive 默认 15/计数 3 通过连接参数断言；另配短 interval 真实静默 SSH fixture，观察保活请求与断线通知（可在 fixture 拦截 global request），断言不发送用户命令、不修改 ID idle，不宣称精确 45 秒 SLA。

不得以只有返回 process 后取消的替身覆盖，或以 abort 全连接后 B 显式重连成功作为隔离证据。fixture 收尾放开全部测试屏障并 join；测试释放屏障是诊断收尾，不能掩盖产品在屏障未释放时错误报告成功。

### 8.3 真实 HTTP 与官方 SDK（本任务必交）

使用现有 `http_service`（实际 app.serve/uvicorn/loopback TCP）及同时标注 http_integration/ssh_integration 的隔离网策略。保留 Bearer/Origin/Host/路由/错误脱敏全部回归。

1. 官方 ClientSession initialize/list_tools，恰为按固定顺序 list_nodes、connect_node、execute_command、close_session；无 Mcp-Session-Id，required/额外参数 schema准确；完整四工具调用及两次 connect 新 ID。关闭/更换 HTTP 连接乃至新 SDK 客户端后使用旧有效 ID execute/close，证明逻辑生命周期独立。
2. 原始合法 tools/call JSON-RPC 请求表驱动，arguments 省略、缺 ID、旧 name-only、null/number/空/超长/未知/到期/退役 ID、额外 name/连接参数、空 command、force 非 bool、busy、closing、close failed、capacity、未知 node、NODE_CHANGED、SSH/TOFU/过滤/审计失败、非零/timeout/limit/cancel 全部断言 HTTP 200、result 而非 error、isError=true、完整信封及 Text/structured 相等。缺 ID 优先级单测和 HTTP 均覆盖；不靠客户端 schema 校验替服务器证据。
3. 业务 handler/DTO/序列化故障注入返回安全 INTERNAL_ERROR 信封；同时畸形 JSON、arguments 非对象、缺 tools/call.name、认证/Origin/Host/route/media 等继续协议/HTTP 错误。不能把所有失败统改 200。
4. 真实 HTTP 的执行 A 与 force A 并行，A 可收到 OPERATION_CANCELLED+已保留输出，close 收敛或明确 CLOSE_FAILED；同 transport B 在途及后续成功。必须覆盖一次真实 ACK 延迟失败并迟到结算，不只 MockAdapter 返回码。
5. `test_gateway_integration.py` 的 file/console/both 与 `test_inventory_integration.py` 的原生事件用例同期迁移成显式 ID：真实原子替换 metadata 保留旧 ID，连接身份变化旧 BUSY 命令仍旧服务/编码/审计，旧 ID 拒新执行，新 connect 用新目标；至少一个跨代容量屏障/半写候选保留旧代证据。保留 watcher 关闭/恢复与 Windows 适用原生测试，不要求本任务重新声称 Linux 实机通过。

### 8.4 验证命令与证据交付

实施时先由 test-runner 分模块执行上述 tests，再全量 `uv run --locked python -m pytest`；服务构建检查由实施/验收阶段的 test-runner 执行 `uv build`，本设计阶段不执行。TASK-013 负责 wheel/sdist 隔离安装和额外组合故障，不能用它推迟 M1–M10、三个实际协议窗口或本节 HTTP 证据。

报告须区分测试替身、真实 loopback HTTP、隔离 SSH 协议、实际原生目录通知、真实 Linux/Windows SSH 目标、Pi-Desktop。记录当前分支/commit、命令、通过/失败/跳过、资源断言及限制；兼容记录只追加本任务实际结果，不改写历史。未提供真实外部环境则明确逐项待验证，不访问实际 config/.env/生产节点。

## 9. 八条验收逐条映射

| TASK-012 验收 | 覆盖的实现设计 | 必需证据 |
| --- | --- | --- |
| 1 四工具、新随机 ID、健康认证/TOFU、仅 ID 执行 | 4.1、5.1、5.3、6.2/6.3，MCP dispatch 与 SSH 工厂 | M1/M2/M3；官方 SDK 四工具流程；原始 HTTP 缺/错 ID/旧 name-only/extra 参数零远端动作；真实认证/TOFU publication。 |
| 2 默认 10×5、健康先复用、第 11/51、预留/取消/closing/跨代计数 | 4.2/4.3、6.2/6.4/6.5 | M2/M3/M8；可配置 2×3；并发 flight/half connection/close 屏障中持续不变量；同名删除重加及别名独立池；HTTP 容量错误。 |
| 3 同 ID 单任务立即 BUSY、不同 ID >4/>16、独立 exec/默认 shell/无 PTY | 5.3、6.1/6.3 | M4/M7；执行屏障在释放前证明 5+同 Node、17+跨 ID 入场；真实通道计数/原 command/EOF/PTY断言，文档独立 cd/env 边界。 |
| 4 每 ID 1800、创建/最终结束、执行清理暂停、恰到期、最后归属关闭、15 keepalive、断线/HTTP独立 | 4.3、6.2/6.3/6.5 | M5/M10；真实 keepalive/断线、物理 wait_closed 占额；SDK 换 HTTP 客户端保 ID；假时钟 A/B。 |
| 5 normal BUSY 无影响、force 原子/局部收敛、三窗口/B隔离、closing保额/未知远端 | 5.3、6.1/6.4 | M6/M7/M10；8.2 三窗口 × force/timeout/request cancel；真实 HTTP force 返回取消信封；预算内失败、放开后迟到结算及 B 同 transport成功。 |
| 6 metadata 保留、身份/删除原子禁旧 ID、旧目标命令排空、删重加/建连换代/迟到/容量/秘密 | 4.1/4.2、6.2/6.5/6.6 | M8/M9；真实原生文件事件+隔离双 SSH目标，旧/新 binding/encoding/cleanup 不换向；barrier秘密与 known_hosts 不变；原生 watcher回归。 |
| 7 业务 HTTP200/完整信封/缺 ID、输出、过滤/TOFU/审计、force不取消请求 | 5.1/5.2、6.1/6.3/6.4/6.6 | M7/M9；8.3 原始 HTTP 全错误表、DTO故障兜底、协议非业务错误、实际 execute/force 双请求返回与审计门禁。 |
| 8 新配置/拒旧、README样例、模块+HTTP+SSH同期测试 | 3、4.3、8 全节、10 | M1、样例测试、全量回归与构建；README逐项 session_id非身份隔离/独立exec/容量/idle vs keepalive/未知结果；兼容记录分层，不推至013。 |

## 10. 实施次序、风险与偏离

建议按以下依赖顺序实施，测试随各步新增/迁移，最终以完整纵向能力验收：

1. DTO/errors/limits/拒旧与配置样例；新增 ports 和会话内存类型，建立不变量测试。保持依赖版本不变。
2. 从旧 ssh 池抽出认证/TOFU工厂，完成公共 create_session 回调/ExecAttempt，优先完成真实协议三窗口+B隔离 fixture，避免最后才发现第三方取消边界不成立。
3. 实施 sessions 容量/flight/ID入场/idle/关闭/断线与迟到监督；接 runner 的可撤销 admission、独立 worker、结果/terminal/finished，迁移 command 数据流，删除旧 lease/quotas/name旁路。
4. 接 inventory 同锁 publication、跨 revision账本/退役/秘密 barrier 和 app shutdown；完成竞态/资源模块测试及既有有效能力回归。
5. 一次注册最终四工具/业务校验/信封兜底；完成真实 HTTP、隔离 SSH、原生 watcher 与审计目的地集成证据；同步 README/示例/兼容记录，执行适用全量测试和构建。

主要风险：公共回调前无 channel 的远端不确认、exec 已发结果未知、关闭预算耗尽、审计有限慢 I/O、旧代排空暂占新代容量。均按已确认总体设计保留所有权、明确错误/closing及兼容边界，不通过整连接取消、提前释放、重发命令、额外 semaphore 或新管理入口规避。

**必要歧义：无。偏离总体设计：无。** `PROJECT_RULES.md` 的初始文件传输表述与新目标冲突已由总体设计第 1/6/12 节明确取代，不修改该文件。无 UI，不需要 ui-designer。本次仅创建本文；实施、构建测试、提交和验收由后续流程负责。

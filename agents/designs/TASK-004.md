# TASK-004 同步命令实现设计

## 概述

实现 `execute_command(name, command)`，一次调用同步等待执行完成或失败。
沿用整体设计 §6.2、§6.3、§8.3 和现有审计、SSH 租约；不提供任务管理工具。
目标默认 shell 的 SSH exec 原样发送命令，不申请 PTY，stdin 发送 EOF。
部分输出是真实目标数据，可能含连接信息；网关自身错误永远采用固定安全消息。

## 现状

- `config.py:190-208,389-395,472-486` 已提供限额及默认过滤配置，启动校验两个列表但仅保存源字符串。
- `models.py:34-54,214-233` 提供 Limits、FilterPolicy 和带绝对截止时间的 OperationContext。
- `operations.py:65-155` 统一 started/finished、超时、取消和清理；外层超时当前丢失业务部分数据。
- `ssh.py:109-129,193-294` 租约暴露具体 connection，acquire 自动将租约清理注册到 context。
- `ssh.py:393-455` 连接以代际和锁管理；无公开的按租约失效接口。
- `ports.py:25-41` SessionLease 当前只声明 node_name 和 aclose。
- `mcp_server.py:54-75,114-171` 只注册 list_nodes，显式验证输入和构造 SDK 工具结果。
- `errors.py:16-24,47-69` 已有本任务全部公开错误及固定消息。
- `audit.py` 已对输入投影脱敏，`OperationRecord` 有 exit_code/partial，但 runner 未填充。
- `tests/test_operations.py` 和 `tests/test_ssh_integration.py` 已有审计及隔离 SSH fixture。
- 本地 AsyncSSH 2.24.1 `channel.py:1249-1257` 对空字符串发送 shell 而非 exec。

## 实施计划与文件

1. `models.py`：新增严格冻结的 `ExecuteCommandInput`、`CommandData`，扩充必要的内部审计摘要。
2. `policy.py`（新建）：从 FilterPolicy 源字符串构造不可变编译规则，提供纯同步 `allows(command)`。
3. `app.py`：启动时构造策略并注入命令服务，失败映射 `REGEX_INVALID`，须早于 HTTP 监听。
4. `ports.py`：定义命令所需窄接口，扩展租约打开命令通道及失效连接代际的方法。
5. `ssh.py`：AsyncSSH 实现独立通道、启动取消处理与代际失效，保留现有 quota/建连所有权。
6. `commands.py`（新建）：组装策略、会话和字节读取器，产出 `OperationOutcome[CommandData]`。
7. `operations.py`：为超时指定可选结果快照回调，并把可选 exit_code/partial 写入完成审计。
8. `mcp_server.py`：注册工具、严格输入 schema、路由和 `ToolResult[CommandData]` 序列化。
9. `README.md`：更新现有工具清单、命令/过滤语义、结果、远端进程风险和验证边界。
10. 新增命令/策略测试并扩展会话、操作、HTTP/SSH 集成测试；不引入新依赖。

## 数据模型与迁移

- 无数据库、磁盘格式或配置字段迁移；现有 JSON 默认值和启动错误约定保持不变。
- `ExecuteCommandInput`：`name: str` 使用现有节点标签约束；`command: str` 严格类型且长度至少 1。
- command 不调用 strip、normalize、splitlines 或模板处理；空白、多行和 NUL 不预处理。
- 空串返回 `INVALID_ARGUMENT`：AsyncSSH 将其解释为交互 shell，不能满足 exec 契约。
- NUL 或其他目标协议不能发送的非空字符串，原样尝试；发送失败统一 `EXECUTION_FAILED`。
- input JSON schema 必填 name、command，`additionalProperties=false`，不允许连接覆盖或 timeout 覆盖。
- `CommandData` 固定字段：`stdout: str`、`stderr: str`、`exit_code: int | null`。
- 另有 `duration_ms: int`、`timed_out: bool`、`output_limited: bool`。
- 增加固定字段 `remote_process_may_continue: bool`，对所有调用统一为 true，避免推断远端进程状态。
- 开始执行前的超时也提供空输出、null exit_code、timed_out=true 的 CommandData。
- 无效输入、策略拒绝、节点/连接失败可返回 data=null；审计不可用或停止沿用现有 runner 行为。
- 原始字节和增量解码器仅为本次内存状态，不写审计；不把执行参数数据模型直接序列化到日志。

## 接口

### MCP 与服务

- `execute_command(name: str, command: str) -> ToolResult[CommandData]`。
- ToolResult 沿用 `ok, operation_id, data, error, audit_warning`；失败时 `isError=true`。
- MCP structuredContent 与 text JSON 使用同一信封；禁止 SDK 原始验证错误回显输入。
- `CommandService.execute(name, command, context) -> OperationOutcome[CommandData]`。
- adapter 创建独立调用状态，传给 service 和 runner 的 `on_timeout` 闭包；不得跨调用共享。
- `runner.run(..., timeout_s=limits.command_timeout_s, node_name=name, on_timeout=...)`。
- 在 started 持久化后执行输入校验、节点查找、过滤、acquire 和命令；任何远程操作前须已写 started。
- 参数不合法时，仅将已经单独验证通过的 name/command 投影给审计，避免原始复杂参数泄露。
- 已验证 command 原串作为审计输入的副本，sink 脱敏；实际执行仍用原始独立字符串。
- SDK 的额外参数、任务请求、未知工具继续走现有固定错误和安全 guard。

### 策略与租约

- `CompiledCommandPolicy.from_config(policy)` 编译 blacklist 和 whitelist，包含非活动列表，不附加 flags。
- `allows(command: str) -> bool`：blacklist 的任意 `search` 命中拒绝；whitelist 的任意 `fullmatch` 命中允许。
- 空 blacklist 全允许，空 whitelist 全拒绝；表达式内用户显式 flags 正常生效。
- 启动构造策略时捕获 `re.error`、OverflowError、RecursionError 并转安全 `StartupError(REGEX_INVALID)`。
- 保留 config 现有逐项位置校验；构造策略不回显规则，重启后生效。
- `SessionLease.open_exec(command: str) -> CommandChannel`；调用者仅知字节流和通道控制，不接触连接配置。
- `SessionLease.invalidate() -> None`：按当前 handle 身份锁内退休该代际，幂等，不误删更新后的连接。
- `CommandChannel` 包含异步读取 stdout/stderr、`exit_status`、`terminate()`、`close()`、`wait_closed()`。
- 具体 SSH 适配器使用 `connection.create_process(command, encoding=None, request_pty=False)`。
- `create_process` 成功后立即 `process.stdin.write_eof()`；不发送 stdin 数据，不指定 shell 或环境。
- 不调用 `run()`/`communicate()`，避免等待全部输出或混淆字节上限；不重发 exec。

## 数据流与关键逻辑

### 调用、截止时间和清理

1. 接收请求并建立计时状态；runner 按现有单调时钟建立绝对截止时间并写 started。
2. 校验输入并查节点、执行编译策略；拒绝发生在 acquire 和 SSH exec 之前。
3. `acquire` 按现有节点额度→全局额度、共享建连及 connect_timeout 限制执行。
4. 成功取得租约后打开一次 exec 通道，创建并发 reader；到 EOF 和通道关闭后读取退出状态。
5. 正常结束或异常均先停止本通道 reader、关闭本通道，再由现有 context 栈释放租约。
6. runner 原有 timeout 覆盖排队、建连、打开通道和读取；计时从 started 之前开始。
7. 使用 `on_timeout` 仅在 runner 自身 `TimeoutError` 分支读取调用状态，构造带部分输出的 outcome。
8. 捕获 `OperationError(OPERATION_TIMEOUT)` 的 acquire 路径也调用相同快照；其他 OperationError 不受影响。
9. 超时发生时 invoke 的 finally 必须先停止并等待 reader，再由 on_timeout 快照；禁止并发修改快照。
10. 客户端取消、关停取消仍按 runner 现有规则完成清理和 finished 后传播 CancelledError，不伪装成结果。
11. cleanup/finished 不受已耗尽的操作 deadline 约束；duration 使用 runner 的相同单调起点，非负毫秒。
12. 选择通道清理预算 1 秒，关停中取 `min(1 秒, runner.shutdown_deadline 剩余)`。
13. 超时/超限时 best-effort `terminate()`，立即 `close()`，等待 `wait_closed()` 至清理预算结束。
14. 通道未及时关闭、打开过程取消且通道所有权不明、连接异常时，invalidate 此租约的连接代际。
15. 失效须锁内立即取消发布，底层 abort 并交 SessionManager 跟踪关闭；等待器不能无限阻塞本次清理。
16. 失效可能中断同连接其他租约，这是资源不确定时的保守代价；不对健康连接做全连接 abort。
17. reader 取消后 await 收敛并消费异常；若底层读任务拒绝取消则失效连接以解除阻塞。
18. 正常连接保持复用；损坏连接以现有 observer/is_closed 判定或显式 invalidate 后供下次调用重建。
19. 超时、异常、通道关闭无论发生于 exec 发送前后，都不在本次调用自动重试。
20. 清理预算是对正常 AsyncSSH 与可取消异步任务的工程上限，不承诺卡死的 Python/OS 操作硬实时结束。

### 双流、限额与编码

- 同时启动 stdout/stderr reader，固定最大读取块例如 16 KiB；不按行读取。
- 每个 reader 完成一次 read 后，在无 await 的临界片段更新同一 shared remaining/count。
- 接收顺序为事件循环实际调度顺序，不保证两个流间的真实时间全序。
- 剩余 R 时保留当前块前 `min(R, len(chunk))` 字节到对应流，合计保留不超过 max_output_bytes。
- 当块长度大于 R 才标记 output_limited；R=0 时必须继续读到真实额外字节或双方 EOF。
- 两流总字节数恰等于上限且 EOF/正常退出时不超限；不能因达到上限提前关闭。
- 任一 reader 发现额外字节后立即通知主协程，中止另外一个 reader，先固定前缀再清理通道。
- 合计限制的是保留的原始字节，不是解码后字符数；单次 read/AsyncSSH 缓冲有额外有限开销。
- 每流独立 `codecs.getincrementaldecoder(node.encoding)(errors="replace")`，只喂保留前缀。
- 每次对保留字节 `decode(..., final=False)`；所有 reader 停止后各自 `final=True` 一次。
- 非法字节或边界截断的不完整字符以替换字符表示；不把被丢弃字节喂给解码器。
- 不能依赖 `read()` 到达 chunk 边界正好对应字符；不得对每一块独立 decode。
- 统计/保留和解码异常不暴露底层异常，映射 `EXECUTION_FAILED` 并保留已得到的安全部分数据。

### 结果和错误映射

| 情况 | ok / error.code | data 与标记 |
| --- | --- | --- |
| 完整退出码 0 | true / null | 双流、0、两个标记 false |
| 完整非零退出 | false / REMOTE_EXIT_NONZERO | 双流、实际非零码、两个标记 false |
| 无 exit status 或收到 signal | false / EXECUTION_FAILED | 已保留双流、exit_code=null、两个标记 false |
| 操作总截止时间 | false / OPERATION_TIMEOUT | 部分双流、exit_code=null、timed_out=true |
| 真实多出上限字节 | false / OUTPUT_LIMIT_EXCEEDED | 部分双流、exit_code=null、output_limited=true |
| 通道打开/读取/协议异常 | false / EXECUTION_FAILED | 已保留双流，未知码 null，标记 false |
| 节点不存在/规则拒绝 | false / NODE_NOT_FOUND 或 COMMAND_REJECTED | data=null，不泄露命令或规则 |
| 认证、主机密钥、建连失败 | false / 既有 SSH_* 或 HOST_KEY_* | data=null，沿用 SessionManager 分类 |
| 错误参数、审计失败、停止 | false / 既有 INVALID_ARGUMENT、AUDIT_UNAVAILABLE、SERVICE_STOPPING | data=null |

- 超限与超时竞态以先被主协程确认的终止原因为准；已观察到超限后不覆盖为普通成功。
- 不信任终止后偶然到达的 exit status；超时或超限固定 null，两个标记互斥。
- 输出字段不经脱敏，因为其是调用者请求的真实目标输出；错误 message 不拼接异常或命令。
- `remote_process_may_continue=true` 是警告，不保证进程存活或退出；非零退出仍是业务失败。

### 审计与生命周期

- started 和 finished 均只允许固定输入字段 name/command；由现有 Redactor 脱敏副本。
- finished 可写 exit_code 与 partial（超时、超限或执行异常时 true），不写 stdout/stderr、字节或结果对象。
- runner 的 `OperationOutcome` 扩充可选审计摘要，只有明确字段允许传入 `_record`。
- started 失败不执行策略后的远程动作；finished 失败保留实际结果、audit_warning=true、熔断后续调用。
- 失败、取消、超限及 shutdown 保持至多一次 finished；绝不因审计重放远端命令。
- 日志与错误不包含配置 host/port/username/凭据或底层异常；管理员主动公开的 name 不作秘密保证。

## 决策记录

- 原始正则：备选 shell 解析/字符黑名单；选择原串 search/fullmatch，成本是规则不能构成 shell 安全沙箱。
- 输出：备选收完再截断；选择并行读取、单共享字节预算，成本是跨流先后不可预测及解码替换字符。
- 超时：备选业务单独另起相对时钟；选择 runner 原绝对截止并增加快照回调，成本是修改共享 runner 契约。
- SSH：备选每次独立连接；选择共享租约独立通道，不确定损坏时退休代际，成本是可能影响并发操作。
- 取消：备选无限等待通道关闭；选择 1 秒有界等待并在不确定时失效连接，成本是可能放弃健康连接。
- 空命令：备选直接传空串；选择参数拒绝，因为 AsyncSSH 会发送 shell 请求而非 exec。

## 测试点与验收映射

1. 规则：默认/空列表、双列表含无效正则均启动失败；search 与 fullmatch、显式 flags、多行、未 trim 覆盖。
2. 原串：真实隔离 SSH 服务捕获 exec 字符串、PTY 请求和 stdin EOF；覆盖空白、管道、重定向、分号及多行。
3. 输出：双方大于通道窗口同时写且不死锁；总限额 -1、等于、+1，双流竞争、块越界、多字节中文跨块。
4. 状态：退出 0、非零、缺少 exit-status、signal、错误编码替换，校验两个流和完整 envelope/isError。
5. 截止：额度队列、共享建连、exec 打开、持续输出各处超时，核验标记、部分输出和总计时。
6. 清理：超限/超时/取消时 reader 和本通道退出；正常连接可复用，半开/传输损坏则代际失效后下次重连。
7. 并发：一个命令通道失败不破坏健康连接上的其他租约；必要失效只影响当前代际且不误退休新连接。
8. 确保发送过的命令调用次数恰为一次，包含连接中断、结束审计失败和超限情形。
9. 注入敏感命令、凭据和诊断：执行字符串原样；JSONL 不含输出或秘密；固定错误不泄露底层信息。
10. started 写入失败不执行，finished 失败保留部分结果并熔断；取消和关停完成记录及释放 quota。
11. HTTP 集成核对工具 schema 拒绝额外连接参数、固定错误、双格式结果以及不新增后台工具。
12. 文档及结果核对远端进程可能继续运行；Linux/Windows 真实目标兼容证据仍属 TASK-006。

验收 1 对应测试 1；验收 2 对应测试 2；验收 3 对应测试 3、4；
验收 4 对应测试 5、6、7、8；验收 5 对应测试 9、10、11；验收 6 对应测试 4、11、12。
测试使用现有 fake、临时文件和 fixture 拥有的 loopback SSH/HTTP，不连接生产目标。

## 风险与偏差

- 无整体架构实质偏离；空命令拒绝是确保真实 exec 的参数边界，所有非空字符串不改写。
- Python `re` 对恶意复杂表达式没有硬超时；规则由管理员配置，不能视为安全沙箱。
- 输出内的敏感数据由调用者直接接收，审计脱敏不意味着输出脱敏。
- 终止请求和通道关闭不证明目标进程死亡；服务不提供进程查询、停止或后台任务承诺。
- AsyncSSH 内部缓冲不受应用保留字节上限直接约束；需覆盖流控，不能宣称进程总内存等于上限。
- 如发现库取消期间有未归属通道，必须先补齐通道所有权或保守退休连接，再交付，不能留下后台孤儿。

## 建议验证命令

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_config_input.py tests/test_config_resolution.py tests/test_operations.py tests/test_sessions.py tests/test_ssh_integration.py
.\.venv\Scripts\python.exe -m pytest
```

新增的命令/策略测试随全量测试运行；先在本机安装既有锁定依赖。设计阶段不执行测试或构建。

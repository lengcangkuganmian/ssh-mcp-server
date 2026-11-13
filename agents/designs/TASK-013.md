# TASK-013：逻辑连接跨模块故障验证与安装产物交付实现设计

日期：2026-11-13。模式：任务实现设计。依据 `TASKS.md:289–304` 的七条完整验收、`PROJECT_RULES.md`、`MISTAKE.md`、`agents/roles/architect.md`、总体设计第 5–9、12、13 节、`agents/designs/TASK-012.md` 全文及 `agents/dev_history/TASK-012.md`、`TASK-013.md`。不涉及 UI，无需 ui-designer。

本文只定义后续实施及验证，不是测试报告。设计阶段仅只读调研，未运行构建、测试、安装、外部 SSH 或客户端；不读取实际配置、`.env` 或凭据。只新增本文，不改总体设计、已完成任务设计/历史、版本、依赖或锁文件，不提交、不发布、不部署。

## 1. 任务概述与统一术语

### 1.1 目标及非目标

在 TASK-012 已接通的四工具上，补齐“实际 loopback HTTP / 官方 SDK → 隔离 SSH 协议 → 实际审计 sink → 实际原生 inventory 事件”的**组合故障证据**，并验证两种新构建产物的隔离安装运行。优先增加测试、完善产物验证器和公开证据；只有新增用例证明具体产品缺陷时，才做原模块内最小修复并保留复现。

不重写 `SessionManager`、`OperationRunner` 或 SSH 适配器；不另建连接池、身份系统、诊断端点、人工 reload、轮询替代 watcher、全局 semaphore 或自动命令重试。不重新承担 TASK-012 已交付的核心模块全覆盖。不把协议 fixture 称为真实 Linux/Windows 目标，不把构建或脚本静态编译称为安装验证。

### 1.2 核心概念（domain-modeling skill 不可用时的角色备用要求）

沿用总体设计的唯一名称，不另造会话别名：

- **InventoryGeneration → NodeRevision**：目录快照指向有效连接身份；metadata 更新可保留 revision。
- **NodePool → PhysicalConnection**：按 name 的跨 revision 容量账本，包含 CONNECTING/READY/DRAINING/CLOSING。
- **ConnectionReservation → LogicalSession**：connect 的可撤销预留提交成新随机 `session_id`；ID 永久固定归属一条 physical。
- **LogicalSession → SessionOperation**：每 ID 至多一个操作，操作拥有 worker、opener、channel/process、readers、resources/finalizer、result 和 terminal。
- **OperationContext / OperationRecord**：一次工具调用及审计关联；使用 operation_id 和 session_ref，不把原始 ID 写日志。
- HTTP 的 `Mcp-Session-Id` 不属于上述领域模型。官方 SDK 客户端/HTTP TCP 连接的关闭，不是删除 LogicalSession 的指令。

## 2. 现状、可复用证据与真正缺口

以下为设计时文件行号，实施中允许移动，以测试函数名为稳定定位依据。

| 现有位置 | 已实现/已有覆盖 | TASK-013 真正需要补的部分 |
| --- | --- | --- |
| `src/ssh_mcp_server/mcp_server.py:96–125,159–180,194–264` | 四工具、stateless JSON、显式参数顺序校验和完整业务信封已经存在 | 不重新注册/实现工具；补真实 HTTP 的状态与故障组合及安全协议分层回归 |
| `sessions.py:151–176,381–449,470–632` | 唯一状态锁、可注入 idle clock、局部关闭/监督、跨代账本和 shutdown 已存在 | 在实际 HTTP 链上观察精确 idle、closing 保额和最终归零，不因请求结束误判 terminal |
| `ssh.py:89–150,153–237`、`commands.py:93–171` | 显式认证/TOFU，公共 create_session 回调，shield opener，结果与资源结算分离 | 复用现有协议屏障；组合 HTTP 请求取消/确定性期限、迟到 opener、真实 sink 失败和 native publication |
| `operations.py:78–196`、`audit.py:110–140,212–231` | admission→started→远端动作→finished→finalize；实际 sink I/O 失败熔断 | 不用返回指定错误的假 runner 替代；在真实 sink 的 write/flush 边界注入，验证三模式及 both 两种单端故障 |
| `inventory.py:33–60`、`reload.py:112–134,179–196,205–283` | barrier→state_lock 原子发布、真实 watcher 与稳定双采样/最终复核 | 原生触发的 metadata/身份/capacity/迟到清理/审计故障联动；审计熔断后不能期待继续发布 |
| `tests/test_session_http.py:43,96,128,187,229,254` | 原始缺错 ID/容量/非零，SDK 换客户端，三个窗口 force，超时/超限/认证/TOFU，兜底和已读前缀 | SDK 重连与**精确 idle 在同一 HTTP 纵向场景**；明确 raw CLOSING/CLOSE_FAILED；HTTP timeout/request-cancel 与协议屏障组合 |
| `tests/test_session_protocol.py:24,130,154,184,219` | 三窗口×三种 stop 的 9 例；独立 exec；keepalive；最后物理关闭保额；真实在途断线与不重放 | 保留，不复制/删除；其中 timeout/request 使用直接 adapter 调用，不等于真实 HTTP 请求任务取消 |
| `tests/test_session_lifecycle.py:97,187,223`、`tests/test_operations.py:222` | 模块替身上的 admission 回滚、finished 保真、实际审计 sink 失败 | 增加实际 HTTP→真实隔离 SSH 的 started/finished 失败，及成功 reload 后旧操作完成失败的联合证据 |
| `tests/test_inventory_integration.py:26,133,232` | 实际原生替换到新目标；旧 cleanup 精确归属；拒旧恢复及 metadata 保 ID | metadata 保 idle、跨代 physical-close 屏障占额、稳定非法/半写候选保全状态，均需纵向组合；`:133` 直接 publish，不能当作 native 触发证据 |
| `tests/ssh_protocol_support.py:12–82` | 可释放的 channel/exec/accepted 屏障，ACK 不投递给已关闭通道 | 增加可选命令/目标连接选择，避免新测试误拦 B 或其他服务；保留默认接口 |
| `tests/conftest.py:71–178,182–269,326–409` | 真实 app.serve/uvicorn，双 marker 数值 loopback 白名单，生成密钥；HTTP fixture 退出检查 active/tasks | 继续使用。注意 HTTP fixture **强制 shutdown_grace_s=0.2**（`:364`），不能以 config 内其他 grace 值计算断言；补 owned-resource 检查，不放宽网策略 |
| `scripts/verify_artifacts.py:19–93` | 产物路径隔离、installed app.serve/SDK、CLI help/version 的框架 | **确定的过时契约**：`:70` 仍断言两工具，`:74` execute 仍 required name，inventory 为空且不执行 connect/execute/close；当前产物运行必不满足该旧断言。此为已查明脚本缺口，不是会话核心未实现 |
| `scripts/verify_artifacts.py:101–116,179–221`、`tests/test_artifact_contract.py:16–52` | 拒绝退役模块、归档安全/metadata、sdist 重建 wheel、两个 venv；合成契约不安装 | 更新四工具真实最小 smoke，保留安全和双环境隔离；增加离线开关、失败/超时证据、helper 契约测试；不能只执行 compile(HELPER) |
| `README.md:177–215,309–337`、`examples/http_client.py:17–35`、`tests/test_examples.py:12,39` | README 已有四工具片段；默认脚本故意只读发现；配置样例已是八项新 limits | 执行 README 片段的 fixture 验证；收紧样例精确契约断言；补真实新产物/组合故障结果而非改变只读默认 |
| `docs/compatibility.md:195–223` | TASK-012 分层证据、1242 passed/7 skips、外部环境和安装缺口已明确 | 追加 TASK-013 新记录及当前索引，保留历史事实，未执行项逐项待验证 |

基线来源：`agents/dev_history/TASK-012.md:99–109` 记录 Windows / Python 3.14.8 / uv 0.13.0，最终 **1242 passed、0 failed、7 平台 skip**，wheel/sdist 构建通过，但未做 TASK-013 安装 smoke。本次只读看到了本地 mcp 1.30.0、AsyncSSH 2.24.1、pytest 9.2.0 的 dist-info 目录，没有重跑验证，因此这些是历史/静态依据，不是本分支新通过结果。

## 3. 实施文件边界、接口及数据流

### 3.1 实施文件白名单

| 文件 | 预期变更 |
| --- | --- |
| **新增** `tests/cross_module_support.py` | 本任务专用 SDK/raw 信封检查、实际 native 观测、受控期限、sink 故障、owned-resource 断言；不包装出新的生产用例 API |
| **新增** `tests/test_cross_module_faults.py` | 第 5 节 C1–C9 的组合测试；文件级 http_integration + ssh_integration，现有 asyncio.run/pytest/tmp_path 风格 |
| `tests/ssh_protocol_support.py` | ProtocolBarrier 增可选 `command='uncertain'`、`client_connection=None`；保存目标 opener，实例级确认 hook；默认行为及现有 9 例保持兼容 |
| `tests/test_artifact_contract.py` | 保留退役归档测试，补 helper 四工具和隔离命令/失败报告的纯单元测试，不在 pytest 中安装 |
| `scripts/verify_artifacts.py` | 更新 HELPER 为 installed-package 真实 HTTP/SSH 四工具；保持双 venv；offline 与结构化安全报告/超时收尾 |
| `tests/test_examples.py` | 精确 limits/拒旧/默认发现断言；真实 HTTP 执行 README 唯一 Python 四工具块 |
| `README.md`、`docs/compatibility.md` | 补可复现命令、当前证据/待验证矩阵，消除当前说明与旧 smoke 断言不一致；不改历史执行结果 |
| `examples/http_client.py`、`config.example.json`、`config.inventory.example.json`、`.env.example` | **检查优先，不预设修改**；目前内容已符合最终契约。仅测试暴露不一致时最小修正；默认脚本仍不 connect/execute |
| `src/ssh_mcp_server/{sessions,ssh,commands,operations,inventory,reload,inventory_watch,mcp_server,audit,app}.py` | **条件性边界，不安排重构**：仅在 C 测试稳定复现具体缺陷时，改负责该不变量的最小位置，并带回归。若需要新公共 API、改变架构/取消语义/监视策略，停止上报 |

不改 `pyproject.toml`、`uv.lock`、`PROJECT_RULES.md`、总体设计、TASK-001～012 设计/历史、CHANGELOG/版本。主 agent 的 TASKS/本任务历史记录由主 agent 维护，不属于 fixer 的业务文件白名单。不得把安装临时 venv、generated helper、测试日志、假凭据/host key、实际产物证明 JSON 写进源码树；均位于 scratch。

### 3.2 保持不变的公共接口

工具恰为 `list_nodes`、`connect_node(name)`、`execute_command(session_id, command)`、`close_session(session_id, force=false)`；execute/close 不接受 name 或连接覆盖。业务结果为 HTTP 200 的 JSON-RPC **result** / CallToolResult，`isError == not ok`，TextContent JSON 与 structuredContent 相等，信封键完整且 null 不省略：`{ok, operation_id, data, error, audit_warning}`。

认证 401、Origin 403、未知路径 404、HTTP method/media/version/Host 等保持现有标准。畸形 tools/call 外层 params 的现有 SDK 行为可能是 **HTTP 200 / JSON-RPC error**，不能将它误判为业务信封或统一改 4xx。无新 schema、配置、领域状态、错误码、持久化数据或迁移；版本保持 0.1.0。

### 3.3 测试支持的最小内部接口

全部只在 tests 定义，禁止新增生产诊断接口：

- `assert_envelope(call_tool_result_or_raw_result, expected_code=None)`：精确双表示/键集/UUID operation_id/isError/空值；返回 payload 便于结果断言，不修改结果。
- `native_observer` 分两步：进入 http_service 前仅安装 reload._sample 的观察 wrapper（原同步采样仍执行，完成后 call_soon_threadsafe 通知启动样本完成）；service ready 后附加到**实际已创建实例**的 poll_nowait，调用原方法后记录非 NONE 的真实 hint，并记录 generation/rejected record。这样即使启动采样早于 ready 也不漏屏障。不得替换 watcher_factory、手调 _hint 或调用 registry.publish 触发被称为 native 的场景。
- `DeadlineControl`：仅在 commands **模块局部**绑定一个转发 asyncio 的测试代理，timeout_at 返回真正的 `asyncio.Timeout` 并按 current_task 保存；其他属性全部转发原 asyncio。取得 operation.worker 对应上下文，在协议 entered 屏障后同步把 operation.context.deadline_monotonic 设为 loop.time()，并对该 Timeout.reschedule(同一时点)，使 opener 的 deadline 检查和真实取消定时器一致。不修改全局 asyncio/time、不 fake SSH、不抛指定业务错误替代超时。选择该 seam 是为了避免“0.05 秒碰巧足够开通道”的调度猜测。
- `SinkFault`：按选定 tool/event/operation_id 仅 arm 一次 write/flush 故障，保留真实 append→sanitize→serialize→write→trip 路径；记录尝试次数与实际抵达两端的行。线程等待使用 threading.Event + loop.call_soon_threadsafe 通知，不能在事件循环里阻塞 wait。
- `capture_request_owner`：在测试包装的 McpAdapter._dispatch_tool 中按选定 command 捕获 `asyncio.current_task()`，之后仍 await 原实现。用于取消实际 HTTP server 调用任务；不能取消 SessionOperation.worker 冒充请求取消。
- `assert_capacity(manager)` 与 `assert_owned_settled(captured_operations, captured_physicals, manager, runner, *, service_stopped)`：只检查特定 owner 与账本，不遍历对象 repr、不序列化内部 node；具体断言见第 4.5 节。

原 raw_call helper 的全响应“FAKE_PASSWORD 不出现”不能直接套用故意保留命令真实 stdout 的场景；新 helper 将**错误/目录/审计脱敏**与**命令 data 原样保真**分开检查。

### 3.4 数据流

正常与故障测试都走真实 HTTP POST/官方 SDK → 现有 McpAdapter → runner 可撤销 admission/真实审计 → sessions / CommandService → 真实 AsyncSSH；inventory 只由临时文件的真实原生事件经现有 reloader 完整候选提交。测试仅在规定的外部 I/O/确认/任务取消/期限边界施加控制，然后观察实际行为。

安装验证器的控制平面仍是 standalone Python 脚本；其生成 helper 只导入新 venv 的 installed package 和已安装依赖，不导入 `tests`、源码 helper 或工作区模块。wheel 与 sdist-derived wheel 的 smoke 各有独立状态/venv/workdir，不共享 host-key 信任或逻辑 ID。

## 4. 确定性控制、故障注入及不变量

### 4.1 时间分离

1. **逻辑 idle**：只替换 live manager.clock 为列表/闭包假时钟，在第一次 connect 前设定；真实 operation deadline、asyncio、原生 watcher/线程时间仍使用真实单调时间。通过入场的 `>=` 判断验证恰到期，不依赖 sleep 1800 秒或 reaper 碰巧扫到。
2. **command deadline**：使用第 3.3 节 DeadlineControl，在实际协议 entered 后 reschedule A 的真实 timeout；B 的期限不变。不通过缩短全局 deadline 连带误伤 B。
3. **关闭预算**：真实运行现有 0.2 秒 HTTP fixture grace；等待结果使用 5 秒 watchdog（单窗口总 watchdog 10 秒），只检查预算内返回明确失败而不是精确耗时。watchdog 触发视为失败，不写 skip、不自动重跑掩盖。
4. **native**：在 service 启动前将 reload.RESCAN_INTERVAL_S 设为 10000，保留真实 backend、原始去抖/稳定采样间隔；等待启动样本已完成后再写文件。实际 hint 与 generation/rejected record 是屏障，单阶段用 5 秒 watchdog；不以“睡一会然后目录看起来变了”作证。
5. 所有任务/future 的诊断等待用 shield 保护产品 owner；finally 释放测试屏障、gather 所有测试任务并清理 fixture。**放开屏障后的 fixture 清理成功，不能补救放开前产品误报关闭成功或提前释放容量。**

### 4.2 三个协议窗口

复用 ProtocolBarrier 的真实 packet/公共 create_session 边界，目标只选 A：

| opening | entered 代表的事实 | stop 后必须断言 |
| --- | --- | --- |
| channel | fixture server 已收到 open 请求，真正 open-confirmation 尚未发出 | 没有公开 channel 可关；预算到可 CLOSE_FAILED，A CLOSING/占额。释放后 connection_made 立即局部关闭，原始 A **零 exec** |
| exec | 已有 channel，真实 exec request 已收；MSG_CHANNEL_SUCCESS 尚未送达客户端 | ack_sent=false、attempt.accepted=false；原始 A 最多一次 exec。局部 abort 可能已经收敛，不强制其必须持有 CLOSING 或 CLOSE_FAILED |
| accepted | 原 create_session 真正成功且回调证明已 accepted，测试 wrapper 尚未把返回值交给 opener 上层 | attempt.channel/accepted 已就绪；wrapper 不因调用者取消而丢返回值，预算到失败并占额；释放后只结算此 process，不再次 exec |

B 必须在 arm A 前已入场并停在自己 process 屏障；A stop/失败后 B 在途和之后新命令均成功，且还是**同一个 PhysicalConnection、同一个底层连接**。不得用“B 自动重连成功”代替隔离。记录原始 exec-request 次数，而不只数 process_factory 调用；exec ACK 未发时 process_factory 可能尚未启动。测试私有 packet hook 限 fixture 实例，升级 AsyncSSH 时需复核，不在生产访问私有 channel map。

exec 次数观察的确切测试 hook：本地 `.venv/Lib/site-packages/asyncssh/channel.py:414–423` 按实例 getattr 分派请求，`:1728–1740` 的 _process_exec_request 解析原串。确认 wrapper 在转发/暂存 open-confirmation 前，给 fixture-owned server channel 实例附加委托原方法的 _process_exec_request 观察器；用 SSHPacket(packet.get_remaining_payload()) 副本取 command，原 packet 不消耗、不改动。只存内存计数/不写原串日志，其他通道仍正常处理；该 hook 只取证而不造成故障，不能全局替换生产解析器。

### 4.3 请求取消不是 HTTP 断开保证

C3 的 request 参数使用真实 HTTP 发送 A、捕获实际 server dispatch task，再对该 task.cancel() 注入请求取消；从真实 runner 的取消路径到 SessionOperation 局部收尾，继续观察 finished/terminal。客户端侧 pending HTTP 同时取消并观察结束，可无业务响应。

另验证“SDK 客户端自然退出/换 TCP”不删除健康 ID（C1）。**不能声称仅 httpx task.cancel 或拔 TCP 必然让 Uvicorn/SDK 取消 handler**；HTTP disconnect、服务端 task cancellation 和 stateless 跨 POST notifications/cancelled 是三件事。现有协议范围不新增跨 POST 取消表；C3 报告明确把 server task.cancel 标为故障注入，不称为外部客户端取消路由已验证。

### 4.4 审计故障矩阵与安全

实际 delivery 目标采用四个参数值：`file`、`console`、`both-file`、`both-console`。后两者均 destination=both，分别使 file 或 console 失败，覆盖部分抵达且不静默降级。

- file：包装 live sink._write_file，解析已脱敏 JSON 行选中阶段后抛 OSError；失败必须经 _append_sync 的 _trip。可另在调用原 write 后抛异常表示投递确认未知，不补写。
- console：在 sink 构造前以测试专用可控 TextIO（内部 StringIO）替换借用 stdout，选定 write/flush 在真实 _write_console 内抛 BrokenPipeError/OSError，验证 _console_uncertain；stderr 另捕获。不得在全进程关真实 stdout 或改变用户终端。
- 在 live sink.append 外包仅作观察并始终委托原实现的 wrapper，记录 operation_id/event 的**尝试**；再用真实 _sanitize/已序列化行观察投递。不可用 _sanitize 的调用次数代替 append 尝试，因为 _console_uncertain 时 sink 会在 sanitize 前拒绝在途 finished。started 失败不承诺完整落地，finished 失败只承诺恰一次尝试，不要求两个 sink 都有一条完整 finished，不伪造投递成功。
- 正常可投递行逐行 json.loads 后检查，不只 grep JSON 转义前文本；健康 both 两端同序。部分抵达保留，零重放/零补写；新调用门禁检查全部四工具。
- 秘密仅运行时生成/TEST_ONLY：Bearer、旧/新 password、passphrase、生成私钥路径/正文、注入异常的 PRIVATE_DIAGNOSTIC、原始 session_id。旧命令 started 时只放当时已知旧秘密；**不能放尚未发布的新秘密再要求旧 redactor 预知它**。新 generation 可见后才发含新旧秘密的命令，验证单调并集。
- HTTP 错误和 PublicNode/审计/诊断不泄露凭据、原异常、内部对象、ID；成功 connect/close 的 data 正常含 ID，不能错误要求它们不含 ID。审计只有 SHA-256 session_ref。命令真实 stdout/stderr 故意含 sentinel 时必须原样返回，不能通过篡改结果达成“脱敏”。对这些 data 不作任意秘密不出现承诺。
- 测试/JUnit 不记录敏感对象 repr、完整 HTTP headers/原始 ID/命令；诊断只报场景代号、计数、固定错误码。只使用 fake secrets；实际配置/用户 HOME/SSH agent 完全隔离。

### 4.5 容量、资源归零和未收敛归属

在每个 entered、stop、publication、失败返回、release、最终关闭检查：

- 每 name 所有 revision 的 `len(pool.physicals) <= max_connections_per_node`。
- 每 physical 的 `len(ids) + len(reservations) <= max_sessions_per_connection`，同一 reservation 转 ID 只计一次；closing 的 owned ID/物理项不提前删。
- 未收敛时保留 captured LogicalSession/PhysicalConnection/SessionOperation 的对象身份，A.state=CLOSING，terminal 未完成，opener/resources/finalizer 有明确任务 owner，manager._tasks 持监督链；新执行返回 CLOSING（退役/断线则 UNAVAILABLE），新 connect 容量满则 NODE_CAPACITY_EXCEEDED。
- 释放后逐个 await captured operation.terminal；worker/readers/resources/finalizer、attempt.opener/settled 均 done，实际 channel/process.wait_closed 完成。opener 不应被裸 cancel 丢弃；accepted 窗口迟到对象只有一次关闭归属。
- 对已完成 physical：ids/reservations 为空、flight.task 若存在则 done、close_task done、底层 connection.is_closed 且 wait_closed 完成，并且不在任何 pool.physicals 中。历史 `ssh.connections` 是观测列表，不要求 list 为空，应要求每条实际关闭。
- 服务仍运行、全部 ID 已显式关完后：manager._sessions 为空，所有 physical/预留为零，runner._active 和 _admissions 为空，manager 的未完成任务只允许唯一 _reaper。当前接受中的 revision/空当前 NodePool 是配置缓存，**不要求其个数为零**；已无资源的退役 revision 必须回收。
- service 退出后：manager._tasks 为空、_reaper.done、runner active/admissions 为空；reloader.close_complete=true、_pump_task/_worker_task done、Windows watcher handle/event=None、pending=false、`_PENDING_WINDOWS` 无本实例；Linux 实跑时 fd=None。不清空 pending 表伪造成功。
- known_hosts 单写锁能用新 HostKeyStore.start/aclose 重新获取；审计文件可 rename；HTTP listener 端口可重绑，fixture SSH accepted connections 已自然关闭，process handler 任务全部结束。上述断言先于 fixture 强制 abort；finally 的兜底 abort 只保证测试不污染后续用例，不算产品证据。
- 完整 handle 数不可能是进程级“零”。复用原 `test_W4_real_subprocess_repeated_idle_shutdown_resources[win32]` 的热身后 GetProcessHandleCount 不增长/30 次原生关闭证据；新增联合场景检查**本次拥有**的句柄/任务/连接/容量归零。永不完成的内核/远端资源只报明确 owner 与失败，不承诺全局强制清零。

## 5. 新增/增强测试的实施定义

新 C1–C9 均位于 `tests/test_cross_module_faults.py`；除说明外复用真实 http_service/ssh_service，不把 Fake transport 放进这些纵向测试。表中函数名为要求的稳定测试名。

### C1：HTTP 重连与精确逻辑 idle 分离

`test_C1_sdk_http_reconnect_and_exact_logical_idle`

- service ready 后、首 connect 前将 manager.clock 设为受控值。测试 wrapper 在锁外用 gate 暂停后台 reaper 的 reap_once，先等 reaper_entered，保证推进假时钟后由真正 HTTP 入场的 _resolve 首先观察到期，而非依赖一次网络请求赶在一秒扫描前完成；finally 释放并委托原 reap_once。SDK A 在 t=100 connect A，在 t=200 connect B（共一 physical），退出其 SDK/HTTP client。新 SDK B 禁 keepalive，initialize/list_tools/list_nodes，在 t=200 使用原 ID B 成功执行（暂不关闭），保留 B 的最终 idle=200。
- SDK/HTTP request+response hooks 双向无 Mcp-Session-Id；get_id() is None。测试 ASGI 观察器只收 scope.client，证明换了实际 TCP，而非仅重新构造对象。
- 保持 B 在 t=200 的最终 idle，推进至 t=1900，**不先 reap**，A 恰到期 execute 得 UNAVAILABLE、零 A exec；B 仍有效且同 physical。HTTP 重连不更改 A.idle_since；B 的活动不续 A。最后关 B 后 physical/容量归零，审计相应调用成对。所有四工具通过官方 SDK 成功路径，过期错误另用原始 HTTP 检查。

### C2：raw 合法业务请求与协议分层

`test_C2_raw_state_and_transport_failures_are_envelopes`

- 复用已有 raw 缺错 ID/strict 参数/容量/非零/超时矩阵，不再复制所有参数；新增显式 raw CLOSING、CLOSE_FAILED（由 C3 留存 opener）、SSH_CONNECT_FAILED 和 EXECUTION_FAILED 的线级证据。
- 建连失败：auth_gate 使真实 SSH 握手处于受控在途，待 auth_entered 后 fixture server abort 自己的 accepted connection；放开 gate，断言无已发布 ID/TOFU 新 pin，结果为安全 SSH_CONNECT_FAILED。不要连接未授权的“估计没监听”的端口。
- 通道失败：第二个隔离 SSH fixture 不提供 process/session handler，真实 channel-open 拒绝使 execute 得 EXECUTION_FAILED；transport 健康、ID 不换绑，不自动重试。
- 每个新 raw 请求检查 status=200、JSON-RPC result/no error、完整双表示/isError/operation_id；检查零额外 exec/连接。缺/错 ID、未知 Node、auth、TOFU、非零、timeout 等复用第 8 节指定既有测试。
- 同次验证执行既有协议/安全测试；不把协议 error（即使 HTTP 200）当成工具业务 result。

### C3：HTTP × 三窗口 × 三停止方式

`test_C3_http_protocol_stop_late_opener_keeps_B`，参数 `opening=[channel,exec,accepted] × stop=[force,timeout,request]`，共 9 例。

1. 通过 HTTP connect A/B，slots=2、connections=1；B-inflight 已进入服务端屏障。arm A，HTTP 发 uncertain，等实际协议 entered。
2. raw 重复执行 A 得 BUSY；normal close 得 BUSY、不改变 stop reason。分别 force、DeadlineControl 到期、捕获的 HTTP server task.cancel。
3. force/timeout 可返回时检查真实 OPERATION_CANCELLED/OPERATION_TIMEOUT data 和 isError，force 不取消 A 的外层请求。request 允许没有 HTTP 结果，但必须最终 finished 尝试一次和资源结算。
4. channel/accepted 屏障不放开：force 或随后 force 得 CLOSE_FAILED，raw execute A 得 CLOSING；再次 force 加同一 close_task；第三 connect 因 A/B 占满得 CAPACITY，不排队。exec 窗口允许局部 abort 已收敛，不硬造失败。
5. **A 屏障仍未释放时**让 B-inflight 成功，然后 B-after 成功；底层连接对象及 accepted connection 数均未变，B 未被取消。A channel 确认前 zero exec，其他窗口原始 exec-request<=1。
6. release/join opener/terminal，A 槽位才释放，显式 connect C 可复用 B 的健康 physical；关 B/C 后归零，finished 各一次，原始 exec 无 replay。request/timeout 在 exec 已完整收敛时 A 可回 IDLE，按实际契约显式关闭后再申请 C，不强行断言必删除。

C2 的 raw 状态错误可由这个测试共用同一信封检查器完成，不再另搭假 closing manager。

### C4：真实 native metadata/身份/跨代容量

`test_C4_native_metadata_identity_and_cross_revision_capacity`，参数 `mode=[split,legacy]`。

- 同目录临时写入、flush/fsync 后 os.replace inventory；禁周期兜底并观察真实 hint。先 metadata-only 更新 description/tags：generation 更新，LogicalSession、physical、revision、idle_since 对象和值不变；新 SDK list 看新元数据，known_hosts bytes 不变。
- 在旧目标 A 启动并屏障保持 old-command；原生替换为同名新目标 N（不同 fixture 端口和新假 password），等待 generation 完整发布。旧 ID 新执行 UNAVAILABLE，old-command 不被 reload 取消；新 connect/execute 到 N。
- limits slots=1、connections=2。旧 BUSY physical + 新 READY physical 恰占两项，第三 connect 原始 HTTP 立即 CAPACITY；不允许按 revision 各算上限。
- 包装**旧 physical 实例**的 wait_closed，old-command 完成后保持 physical-close 屏障：旧命令结果仍来自 A，旧 ID 可已删除，但旧账本仍占额，第三 connect 仍 CAPACITY。release 后旧项消失，新 ID 对象/physical 不变、继续到 N；新 connect 此时才可成功。
- publication 前后 known_hosts 不变；只有显式新 connect 后才新增新端点 pin。审计冻结旧 node/operation 归属，旧清理不触碰新连接。最终已完成旧/新资源全归零。

`test_C4_native_halfwrite_invalid_candidate_preserves_snapshot`，参数 `candidate=[half-json,invalid-schema]`。

- 使用实际稳定半截 JSON/非法凭据结构（仅假 sentinel）并等待实际 rejected record，而非写坏后立刻断言；保持 snapshot/generation/catalog/revision、redactor secrets、现有 ID/idle/physical/trust 全不变。
- 同一旧 ID 可继续成功执行，非法候选不得建连/部分发布。随后 atomic replace 完整合法 metadata 候选，等真实 hint/成功 generation 后恢复；收尾 watcher/锁检查。合法但中间可解析 JSON 仍无事务保证，不夸大稳定采样能力。

### C5–C7：实际审计投递故障与真实远端副作用

`test_C5_http_started_sink_failure_has_zero_remote_effects`，参数四 sink target × `tool=[list_nodes,connect_node,execute_command,close_session]`。

- 启动及必要 ID 准备完毕后才 arm 对应 started，不能让 startup 先失败。connect 零新增物理握手；execute 零新增 exec；close 不删除 ID、不关闭 physical、撤销 close_reservation 且 idle 不变；list 无 SSH 副作用。
- 每项 raw 结果 AUDIT_UNAVAILABLE；预留/BUSY/关闭资格正确撤销。全部四工具后续都被门禁拒绝且零新远端动作，部分已投递 started 不重复补写。
- close_session 再参数化 `case=busy-force`（基础场景为 `case=idle`），仍属于同一 test_C5_http_started_sink_failure_has_zero_remote_effects 的四 sink target 矩阵：A 已实际在途，close started 失败不得 cancel A；放行 A 证明命令仍完成，finished 是否抵达按已故障 sink 语义断言，不误要求成功写出。

`test_C6_http_finished_sink_failure_preserves_outcome_and_closes_gate`，参数四 sink target × `outcome=[success,nonzero,timeout,force]`。

- 真实 SSH 输出已被客户端 reader 确认后才触发 timeout/force；用 operation.state.parts 的有界条件等待保证已读，不只依赖服务端 write 已调用。非零 exit=7；success exit=0；timeout/force 未知 exit=null、保留双流前缀/标志。
- 发出目标 execute 前先 arm 其 finished 投递故障（由该次 started 捕获 operation_id，不能等命令完成再 arm）；仅该 execute 的 finished 失败。结果与未注入时真实 outcome 一致、audit_warning=true，operation_id 不变，force 的外层 execute 不被取消。恰一 finished 尝试，无命令/finished 重放。
- 继续 raw 调全部四工具得到门禁 AUDIT_UNAVAILABLE。内部 reaper/closing/shutdown 不受门禁阻断；显式恢复测试 stream 后也不能使已熔断服务自动恢复业务。

`test_C7_http_finished_failure_preserves_committed_connect_and_close`，参数四 sink target × `tool=[connect_node,close_session]`。

- connect finished 失败：返回真实新 ID/ok=true/warning，ID 已绑定真实认证/TOFU 完成的 physical；后续门禁拒绝但内部 shutdown 回收。
- close finished 失败：返回 closed=true/ok=true/warning，ID/该有资源已实际收敛，不能回滚复活；之后新调用拒绝。与 C6 一起覆盖三种不可逆结果保真。

### C8：四模块同时参与的联合故障与新旧秘密

`test_C8_native_secret_union_late_opener_and_finished_sink_failure`，参数 `destination=[file,console,both]`。固定 slots=1、connections=2；file 故障注入 _write_file，console/both 故障注入测试自有 console 流，both 的另一端故障由 C6/C7 补齐。

- 旧目标 A 的 HTTP command 含已知旧假秘密；ProtocolBarrier(accepted, command=该原串) 保持真实 accepted/opener 未返回。原生命名替换发布同名新目标 N/新假秘密，旧 A 操作仍按冻结目标排空。
- 新 SDK 显式 connect N，执行包含**新旧**假秘密的 inert fixture 命令，检查实际投递 JSONL 都脱敏；新目标只收到一次。旧 A/new N 同时占额期间 raw 容量错误正确。
- 先 arm **A finished** 的实际 sink 故障，再对 A 的真实 worker timeout reschedule。A 返回 OPERATION_TIMEOUT + 保真 data + audit_warning；未释放 accepted 屏障前 A 仍 CLOSING/旧 physical 占额，不能提前清零。错误注入异常同时含新旧秘密、原 ID、PRIVATE_DIAGNOSTIC，公开错误/审计/诊断不泄露。
- 审计已熔断后新的四工具拒绝；再写合法 inventory 不应绕过 inventory.publish 的 sink.available 门禁，不能要求熔断后仍能成功新发布。
- 放开旧 opener 后旧资源最终结算，**不重发 A、不伤新 N 的 physical**；服务内部 shutdown 再清 N，即使业务 close 已被门禁阻止也归零。确保 sink 失败不回滚已提交 generation、不缩回秘密并集。

该用例是不能由独立模块测试相加替代的 HTTP/SSH/审计/native 联合证据；其全部 backend 都真实运行，只有 ACK/返回、期限和 sink 故障为明示注入。

### C9：反复生命周期与有限故障后资源收敛

`test_C9_repeated_disconnect_native_reload_shutdown_has_no_owned_leaks`

- 一个 service 生命周期中循环 10 轮显式 connect/execute/close；每轮检查已完成 owner/容量归零，不以最终进程退出掩盖逐轮增长。
- 加一轮 A/B 在途真实 SSH server transport abort，已读双流前缀后结果 EXECUTION_FAILED；旧 ID 全失效、无隐式重连/重放，仅显式 connect 得新 physical。复用 `test_real_disconnect_stops_both_inflight_IDs_and_releases_old_physical` 的精确断言，纵向请求改走 HTTP。
- 加原生 metadata 与身份换代，以及 service shutdown 与**已进入但尚未完成的候选 prepare**竞争：包装本次 manager.prepare_inventory、await release 后仍调原方法。先由实际事件使 prepare entered，再开始 shutdown，确认停止入场/epoch 后放行，generation 不迟到发布。
- 有限屏障均释放后 runner/manager/reloader/SSH handlers/known_hosts 锁/审计文件/HTTP listener 按第 4.5 节结算；native handle 全关。真正永不确认的资源归属由 C3/C8 屏障未释放时证明，不把其混入“全部为零”报告。

## 6. wheel/sdist 隔离安装与 smoke 设计

### 6.1 延续现有验证器，不从源码运行冒充安装

继续 `scripts/verify_artifacts.py --wheel PATH --sdist PATH --output-dir OUTSIDE_SOURCE` 的入口和已有 archive 安全检查，新增 `--offline`（默认保持既有在线可用行为；本任务执行命令使用离线）。该开关传给每一个 uv 子命令；缺缓存时明确失败/待准备，不能静默联网或把未安装写 passed。

执行链：

1. 记录受检 commit、工作区内容标识/是否 dirty、Python/uv、uv.lock SHA-256；解析本仓库 pyproject 的当前预期 name/version/requires-python，不改版本。记录输入 wheel/sdist 的实际路径、大小、SHA-256、metadata、entrypoint；验证版本均为 0.1.0。
2. wheel/sdist/rebuilt wheel 均检查路径穿越、敏感成员、links/special files、entrypoint、requires-python，拒绝 `transfer`/`local_io` 的源码、pyc、扩展模块（保留现有拒绝规则）；确认 sessions/commands/ssh/inventory/reload/inventory_watch 运行模块存在。sdist 的 name 检查不代替 wheel 的 runtime 成员检查。
3. 在 scratch 的 sdist-source 解包本次输入 sdist并从该目录重建 wheel；记录 rebuilt hash，不回到仓库 build。依赖来自当前 uv.lock 的 `uv export --locked --no-dev --no-emit-project`，不得 editable install，不安装 dev/project 源码。
4. 各建新 wheel-env、sdist-env；`uv pip sync` 锁定 runtime requirements，再 `uv pip install --no-deps` 对应实际 wheel。清洗环境，仅保留平台运行所需变量，设置新 HOME/USERPROFILE/PYTHONUTF8；移除 PYTHONPATH/PYTHONHOME、Token、SSH agent/proxy/UV_PROJECT_ENVIRONMENT、用户 pip 配置等可注入项目/凭据的变量。需要显式配置 uv 的非默认联网行为时由 runner 说明，不读取用户凭据配置作兼容测试。
5. 在两份独立空 workdir、尚未生成 config/env 前运行已安装 `Scripts\ssh-mcp-server.exe --help`、`--version`，断言 exit=0，version 与 metadata 完全一致；不能只 endswith 匹配。然后以该 venv 的绝对 python `-I <scratch helper>` 运行真实四工具 smoke。
6. 保留现有“installed app.serve + 仅包装 _Server 收集 ready/runner、停止服务”的可控 runtime 方式；CLI 本身通过已安装 exe 的 help/version 验证。**不宣称这验证了 Windows CLI Ctrl+C/宿主杀进程行为**，也不为此新增控制端口或依赖不可靠的控制台信号。

### 6.2 HELPER 的真实最小四工具

生成 helper 不导入 tests 或工作区 scripts；内嵌足够小的 fixture SSH server：`asyncssh.listen('127.0.0.1',0,config=None,...)`、运行时生成 host key、明确 TEST_ONLY_USER/密码，固定 command `artifact-smoke` 的无 shell handler，记录 command/PTY/env/EOF/exec 次数，输出固定 UTF-8 `artifact-ok 中文` 和 exit 0。不调用本机 shell，不读取用户 key，不访问外部目标。生产 SSH connect 参数仍由 installed package 决定。

- 先断言 imported package 与 distribution 均位于本 sys.prefix/site-packages 下、不在仓库；sys.path 不含 source root。必要期望版本/source-root 由 parent 作为非秘密参数传入，helper 不打开仓库文件。
- helper 自己拥有的 HTTP/SSH listener 和连接仅用数值 loopback；可用局部 wrapper 校验 SSH connect 的 host/port 是刚创建的 fixture 端点，httpx trust_env=False，保持清洗 HOME/env；禁止对外 SSH。helper 运行阶段不需要索引网络，依赖已安装完毕。
- 临时 service+split inventory 指向此 fixture，state/audit 在本 workdir；临时 .env 只有假 Token，调用 app.prepare(..., environ={})，启动 installed app.serve，ready waiter 的成功、异常、超时分支全部 cancel/gather。
- 未认证 HTTP 为 401；SDK initialize 的 server version 等于预期，双向 header hooks 无 Mcp-Session-Id，get_id=None。
- tools/list 精确四工具/顺序；additionalProperties=false；required 分别为无必填、name、session_id+command、session_id；force bool/default=false。discover 返回唯一 smoke 节点且没有私有字段。
- SDK client A connect 成功，ID 非空/idle_timeout_s 正确。关闭 A 后，**新 SDK client B** 用原 ID 执行固定 command，检查完整双表示/ok、stdout、exit=0、无超时/超限；随后 close，closed=true；再 raw execute 旧 ID 得 HTTP200/SESSION_UNAVAILABLE，可作为额外最小负例。
- 实际 server 记录只有一次 artifact-smoke、无 PTY/env、stdin EOF，只有一次 SSH 物理连接；实际 TOFU 文件有该 host key；审计四工具 started/finished 各成对、session_ref 正确且无原 ID/秘密/输出。
- 停 HTTP 前先断言显式 close 后 ID/预留/physical 为零，server accepted connection 自然关闭、opener/readers/workers 完成；停 HTTP 后 watcher/任务/锁及 listener 收尾按第 4.5 节检查。SSH listener/其处理任务最终关闭；重获 known_hosts 锁、重绑 HTTP 端口。断言失败后的 fixture abort 只能标为 cleanup，不改 passed。
- helper 只输出安全摘要（installed 路径、version、工具列表/每阶段布尔、连接/exec/资源计数），不输出真实 ID、配置原文、headers 或输出正文。两环境成功均必须由真实 helper exit=0 + 完整摘要验证，不能以 parent 默认 True 代替。

### 6.3 报告、单元契约与失败收尾

保留独立 `run-<uuid>/result.json`、每阶段 log；增加每环境 `cli_help/cli_version/installed_origin/four_tools/ssh_exec/audit/cleanup` 明确字段，记录是否 offline、开始/结束、命令/cwd/exit、输入和 rebuilt 哈希。命令列表不得带 Token/密码；当前 helper 用假配置，不将包索引凭据写日志。失败结果使用阶段名+固定类别/异常类型，不写 `str(exc)`（现 `verify_artifacts.py:226` 会回显任意异常文本）。

command timeout 后杀/等整个测试拥有的子进程、close PIPE/log；该阶段和报告必须写 `timeout`/failed，不能因未 append stage 而丢证据。venv/helper 超时兜底不得作为“资源正常收敛”通过；未完成的阶段/cleanup 明确 false。finally 删除两 workdir 的临时假 env/配置凭据和生成私钥文件，保留无秘密结果/日志；不删除用户目录/旧证据。

补 `tests/test_artifact_contract.py`：

- 复用 `test_retired_archive_members_rejected`、`test_clean_minimal_wheel_and_sdist_names_pass`；后者的合成合法包随新增“必有运行模块”检查补入六个零内容模块成员，不删除它或弱化检查以继续接受真正缺模块的包。
- 新增 `test_artifact_helper_four_tool_sequence_and_strict_schema`：HELPER 中抽一个仅依赖传入 SDK/session 的 `exercise_four_tools` 子函数，单测用受限替身验证精确调用顺序、ID 传播、execute 无 name、strict schema、不接受旧两工具；compile 全 HELPER。可用 AST 只提取该定义执行，不能通过 execute 整个 HELPER 触发安装/服务。
- 新增 `test_artifact_commands_keep_two_isolated_noneditable_environments`：将 parent command runner 的 subprocess 边界设替身，检查两个独立 venv/workdir、sdist 重建路径、-I、runtime-only export、--no-deps、绝对 CLI 路径、环境无 PYTHONPATH/Token，offline 传播到每次 uv。
- 新增 `test_artifact_failure_and_timeout_report_is_safe`：注入含假 secret 的异常/TimeoutExpired，确认安全 failed_stage/exit/timeout、无原异常文本、记录未完成环境、子进程 wait/临时 env 删除；测试不真正安装或访问索引。

对 command runner/报告生成作必要小函数提取以便上述纯单元测试；不引入打包框架或扩大运行依赖。这些单元测试只证明验证器的契约，真正安装成功仍须后续命令独立执行。

## 7. 公开文档、样例与兼容记录

1. README 保留版本 0.1.0 与最终四工具；更新测试/构建/隔离安装命令和新证据索引，不将 TASK-012 的 1242 或旧 wheel hash 挪作本次结果。记录两个产物各自 CLI、installed-origin、四工具与资源摘要，解释 sdist 是从输入源码包重建 wheel 后独立安装。
2. 保留 examples/http_client.py 的无副作用默认（只列工具/list_nodes）；不新增自动选第一个节点、自动执行/重试或手动 reload。现有配置/`.env.example` 已是占位值与新 limits，若无需改动则在文档与测试记录“复用并验证”，不为制造 diff 重写。
3. 在 `tests/test_examples.py` 新增同时标记 http_integration 与 ssh_integration 的 `test_readme_four_tool_snippet_real_http`：定位 README 唯一 Python fenced block（当前 `:192–215`），封装为 async 函数，在已经 initialize 的真实 SDK session 中执行原片段；fixture node 名设 my-node、允许固定命令 pwd，只由 inert SSH handler 返回确定文本，**不执行实际 shell**。断言四工具序列、ID 传播、finally close、双表示及审计/零资源，文档片段任何漂移都失败。保留现有 test_example_client_real_http 证明默认脚本不 SSH。
4. 增强 `test_example_config_inheritance`：limits 精确八键/默认，四退役键不存在（不仅 transfer_timeout_s），组内继承/覆盖及 clear-null、假 key/env 来源保持；不加载实际仓库 config.json 或 .env。
5. docs/compatibility.md 只调整开头当前索引并追加 TASK-013 节，不篡改既有 TASK 历史。按下表分层，逐格记录执行版本/commit/dirty标识、命令、pytest节点/参数、结果/skip、原生 backend、产物哈希/摘要证据与限制：

| 层级 | TASK-013 记录要求 |
| --- | --- |
| 替身/确定性注入 | DeadlineControl、sink fault、任务取消、packet ACK hook 明示，不冒充真实故障自然发生 |
| 实际 loopback HTTP/官方 SDK | C1–C9 中真实请求；跨客户端/无头、原始业务/协议分层；不是 Pi-Desktop 实测 |
| 隔离 SSH 协议 | 真实 handshake/exec/ACK/断线/TOFU，fixture 无真实默认 shell；不外推 cd/env/远端进程死亡 |
| Windows 原生监视 | 实际 ReadDirectoryChangesW、本次文件系统/路径、周期兜底禁用时触发；owned handle 及原 30 轮子进程检查 |
| wheel/sdist 安装 | 两份新 venv、installed package 路径/metadata、CLI、真实四工具、审计和收尾；构建与安装分别记录 |
| 实际 Linux 本机/inotify/PIPE/PTY/权限 | 未提供 runner：**待验证**；列七项平台 skip，不计 passed，不伪造 sys.platform |
| 实际 Linux SSH 目标 | **待验证：未提供授权目标**，默认 shell/命令、cd/env、编码/双流/EOF/no PTY、认证/TOFU/MaxSessions/keepalive/取消边界分项 |
| 实际 Windows SSH 目标 | **待验证：未提供授权目标**，OpenSSH/默认 shell/版本/语法/encoding 等同样分项 |
| Pi-Desktop | **待验证：未提供版本与实际接入环境**，初始化、四工具 schema、ID 保存/复用、错误与部分结果展示、normal/force、HTTP 重连、禁止自动重放分项 |

不保证全部第三方客户端兼容，不访问外部节点、安装 WSL/Docker 或索取/读取实际凭据。未来授权的实机验证另记录，不因这些环境缺失跳过当前 Windows/loopback/产物必需验证。

## 8. 七条验收标准完整映射

以下“新增”是实施要求，不是已运行结论。命令组 A–F 见第 9 节，均给出完整文件/节点，不依赖模糊的 `-k session`。

| TASKS.md 验收条款（完整要点） | 新增具体测试/产物证据 | 复用的具体测试名与文件 | 必跑命令 |
| --- | --- | --- | --- |
| **1** 真实 HTTP/官方 SDK 发现→连接→执行→关闭；跨 HTTP/客户端使用有效 ID，无 Mcp-Session-Id；逻辑 idle 与 HTTP 重连不耦合 | C1 `test_C1_sdk_http_reconnect_and_exact_logical_idle`；双 installed helper 的四工具/换 SDK | `tests/test_session_http.py::test_official_sdk_four_tools_reconnect_HTTP_keeps_logical_ID`；`tests/test_sessions.py::test_M5_independent_idle_exact_expiry_and_last_close_capacity`；`tests/test_session_protocol.py::test_real_keepalive_sends_no_exec_and_does_not_refresh_idle` | A、B、D、E |
| **2** 原始合法 call 的缺/错 ID、busy、closing、close failed、capacity、node/SSH、nonzero/timeout：200/result/isError/完整信封；认证/Origin/路由/畸形协议保持标准 | C2；C3 的 raw BUSY/CLOSING/CLOSE_FAILED/CAPACITY；C5–C7 审计失败信封 | `tests/test_session_http.py::test_raw_http_strict_ID_priority_full_envelopes_and_capacity`、`::test_raw_HTTP_remote_and_policy_failures_preserve_results`、`::test_raw_HTTP_handler_DTO_serialization_faults_stay_safe_envelopes`；`tests/test_http_integration.py::test_all_methods_require_auth_even_for_unknown_paths`、`::test_origin_is_exact_for_every_method`、`::test_sdk_protocol_validation_and_business_errors_are_redacted`、`::test_sdk_body_limit_413_preserves_safe_protocol_boundary`；`tests/test_http_security.py` 全文件 | A、B、C、D |
| **3** 隔离协议实际控制 open/exec 确认，组合 force/请求取消/timeout/late opener；B 在途及后续同连接不受影响，不重放；未收敛失败占位、释放后最终结算 | C3 9 例；C8 accepted+native+finished failure；第 4.5 owner/计数检查 | `tests/test_session_protocol.py::test_three_real_windows_keep_same_transport_B`、`::test_real_last_ID_deleted_but_physical_wait_closed_keeps_capacity`；`tests/test_session_http.py::test_real_HTTP_force_returns_cancel_envelope_and_late_ACK_keeps_B`、`::test_real_HTTP_force_retains_already_read_partial_output` | A、B、D |
| **4** 实际原生 atomic replace；metadata 保 ID，身份后旧任务旧目标/新连接新目标、旧 ID 禁执行、跨代容量；半写/非法保旧；无人工入口/纯轮询替代 | C4 两测试（split/legacy、两非法候选）；C8；C9 stop/publication 竞争；真实 hint + 禁兜底屏障 | `tests/test_inventory_integration.py::test_H1_same_sdk_client_new_calls_new_inventory_old_command_old_target`、`::test_legacy_native_reload_rejects_removed_field_and_recovers`、`::test_old_command_cleanup_keeps_original_generation`；`tests/test_inventory_sessions.py::test_M8_metadata_preserves_id_physical_idle_and_latest_binding`、`::test_M8_delete_readd_cross_revision_closing_capacity_and_old_finalizer`、`::test_M8_connect_flight_revision_change_or_metadata_commit`；`tests/test_inventory_watcher.py::test_W3_real_native_trigger_without_periodic_and_parent_rebuild`、`::test_L1_unavailable_native_is_static_not_polling` | A、C、D |
| **5** file/console/both started 零远端副作用；finished 真实结果/warning/后续门禁；新旧秘密/异常不泄露；重复连接关闭/断线/reload/shutdown 无已完成泄漏，未完成 closing 明确 owner | C5–C9（both-file/both-console 分开）；实际 sink 投递与资源清单；两 installed helper 的 audit/cleanup | `tests/test_session_lifecycle.py::test_M9_started_failure_rolls_back_local_admission_zero_side_effects`、`::test_M9_finished_failure_keeps_real_command_data_and_warning`、`::test_M9_finished_failure_preserves_committed_connect_or_close`、`::test_M7_stubborn_reader_retains_closing_slot_and_frozen_output_while_B_runs`；`tests/test_session_protocol.py::test_real_disconnect_stops_both_inflight_IDs_and_releases_old_physical`；`tests/test_inventory_reload.py::test_S1_monotonic_secret_union_and_safe_reload_projection`、`::test_S1_slow_append_barrier_and_epoch_guard`；`tests/test_gateway_integration.py::test_gateway_shutdown_releases_real_resources`；`tests/test_inventory_watch_native.py::test_W4_real_subprocess_repeated_idle_shutdown_resources`；`tests/test_audit_console_process.py` 全文件 | A、B、C、D、E |
| **6** 当前 Windows/Python3.14 适用全量及 uv 构建；两包无退役模块；隔离安装 CLI/version/真实 HTTP 四工具，非源码冒充 | 第 6 节输入/重建/两 venv 新 result.json；三个新增 artifact verifier 单测 | `tests/test_artifact_contract.py::test_retired_archive_members_rejected`、`::test_clean_minimal_wheel_and_sdist_names_pass`；`tests/test_cli.py::test_help_version_without_config_or_secret_io`；`tests/test_public_models.py::test_retired_runtime_surface_and_public_codes_are_absent`；适用全量 | D、E（必须实际安装成功，单测不能替代） |
| **7** README/配置/客户端样例与最终契约一致可验证；分层兼容矩阵与真实目标/Pi 待验证；不改完成任务设计/历史、不发布 | 新 `tests/test_examples.py::test_readme_four_tool_snippet_real_http`；README/compatibility 新命令与证据/待验证格；第 7 节 | `tests/test_examples.py::test_example_config_inheritance`、`::test_example_client_real_http`；历史实测不当本轮证据；diff 白名单/版本与锁文件不变检查 | A、D、E、F |

## 9. 确切构建、测试、安装 smoke 命令与证据

以下仅供后续 test-runner 执行，本设计未执行。命令在 `D:\Workspace\mcp\ssh-mcp-server`、当前任务分支运行；PowerShell 7，沿用 Windows Python 3.14 / uv。每阶段保留 stdout/stderr/exit code 与 SHA-256；出现任何新 skip 必须解释，禁止用扩大 skip 或删除旧测试消除失败。

### A：本任务新增联合测试及公开样例/验证器契约

```powershell
uv run --locked python -m pytest tests/test_cross_module_faults.py tests/test_artifact_contract.py tests/test_examples.py -ra -o junit_family=xunit1 --junitxml "$env:PI_SCRATCH_DIR\TASK-013-A.xml" --basetemp "$env:PI_SCRATCH_DIR\TASK-013-A-temp"
```

### B：四工具/协议/局部取消与精确资源回归

```powershell
uv run --locked python -m pytest tests/test_session_http.py tests/test_session_protocol.py tests/test_session_lifecycle.py tests/test_sessions.py tests/test_commands.py tests/test_operations.py tests/test_ssh_integration.py -ra -o junit_family=xunit1 --junitxml "$env:PI_SCRATCH_DIR\TASK-013-B.xml" --basetemp "$env:PI_SCRATCH_DIR\TASK-013-B-temp"
```

### C：native、审计目的地、HTTP 标准错误与退出

```powershell
uv run --locked python -m pytest tests/test_inventory_integration.py tests/test_inventory_sessions.py tests/test_inventory_reload.py tests/test_inventory_watcher.py tests/test_inventory_watch_native.py tests/test_http_security.py tests/test_http_integration.py tests/test_gateway_integration.py tests/test_audit.py tests/test_audit_console.py tests/test_audit_console_process.py tests/test_lifecycle.py -ra -o junit_family=xunit1 --junitxml "$env:PI_SCRATCH_DIR\TASK-013-C.xml" --basetemp "$env:PI_SCRATCH_DIR\TASK-013-C-temp"
```

### D：最终全量、锁和全新产物

```powershell
uv run --locked python -m pytest -ra -o junit_family=xunit1 --junitxml "$env:PI_SCRATCH_DIR\TASK-013-full.xml" --basetemp "$env:PI_SCRATCH_DIR\TASK-013-full-temp"
uv lock --check --offline
$dist = Join-Path $env:PI_SCRATCH_DIR ('TASK-013-dist-' + [guid]::NewGuid().ToString('N'))
uv build --offline --out-dir $dist
```

全量必须覆盖 A–C，不把分组通过替代最终当前分支全量。构建使用新 scratch 目录避免拿历史 `dist/` 的 0.1.0 文件冒充；普通用户默认 `uv build` 的产物仍为 dist/，没有改变项目打包目录约定。离线缺缓存明确上报，只有主 agent 获得许可后再补缓存/在线安装；不得静默降级为只编译。

### E：两种产物实际隔离安装（更新验证器后）

沿用上面同一 PowerShell 会话中的 `$dist`；绝对路径绑定本次输入。

```powershell
$wheel = Join-Path $dist 'ssh_mcp_server-0.1.0-py3-none-any.whl'
$sdist = Join-Path $dist 'ssh_mcp_server-0.1.0.tar.gz'
Get-FileHash -Algorithm SHA256 $wheel, $sdist
uv run --locked --offline python scripts\verify_artifacts.py --offline --wheel $wheel --sdist $sdist --output-dir "$env:PI_SCRATCH_DIR\TASK-013-artifact-evidence"
```

验证器实际运行的关键命令（由它代入绝对路径，在对应 scratch cwd，不要求 runner 手工再做一遍）：

```text
uv --offline export --locked --no-dev --no-emit-project --format requirements.txt --output-file <run>\runtime-requirements.txt
uv --offline build --wheel --python <current-python> --out-dir <run>\sdist-wheel    # cwd=<run>\sdist-source\<archive-root>
uv --offline venv --python <current-python> <run>\wheel-env
uv --offline pip sync --python <run>\wheel-env\Scripts\python.exe <run>\runtime-requirements.txt
uv --offline pip install --python <run>\wheel-env\Scripts\python.exe --no-deps <input-wheel>
<run>\wheel-env\Scripts\ssh-mcp-server.exe --help
<run>\wheel-env\Scripts\ssh-mcp-server.exe --version
<run>\wheel-env\Scripts\python.exe -I <run>\smoke.py <non-secret-expected-version/source-root-args>
# sdist-env 重复上述 venv/sync/install/help/version/-I，安装对象是刚从输入 sdist 重建的 wheel
```

产物 smoke 成功标准不是日志最后一行可解析就够：parent 必须验证 helper 所有 required 布尔和资源计数、CLI 精确版本、installed origin、实际新哈希及两环境全部 passed；任一失败整体退出非零。保存 result.json 与命令日志相对证据路径，公开兼容文档只复制脱敏摘要，不提交 generated runtime 文件。

### F：边界和文档准确性复核

```powershell
git diff --check
git diff --name-only
git diff -- pyproject.toml uv.lock PROJECT_RULES.md CHANGELOG.md agents/designs/ARCHITECTURE.md
```

后一个 diff 应为空；检查本次没有 TASK-001～012 的设计/历史改动（主 agent 本任务流程文件另列）。记录受检 HEAD、工作区 diff/内容快照、Python/uv 版本、pytest pass/fail/七项已知平台 skip、每条验收对应的测试节点、构建及两安装结果。最终独立验收需对最终代码重跑 D/E/F，不能沿用实施前脚本结果。

## 10. 关键决定（ADR：上下文、选项、决定与成本）

| 决定 | 上下文/备选 | 选择、后果及成本 |
| --- | --- | --- |
| 证据优先、原模块最小修复 | 已有1242通过基线；可重写核心、扩大模块单测，或补真实联合场景 | 选择后者。避免造第二套会话机制；代价是测试要看内部 owner/账本，内部字段改名需同步维护测试 |
| 原生事件必须可直接辨认 | generation 变化也可能来自周期采样；备选只看最终状态或禁兜底+观测真实 hint | 后者，保留原生生产实现。代价为实际 OS 事件的有界等待和平台区分，Linux 缺环境不能冒充通过 |
| 真期限/精确请求 owner 注入 | 短 sleep、伪造 timeout 返回或自然断 TCP均不足以证明指定路径 | 使用真正 Timeout.reschedule 和捕获的 server dispatch task.cancel；代价为明确测试 seam，不能宣称实际第三方取消路由已验证 |
| 审计在 delivery 边界故障 | 假 sink/假业务码容易绕过门禁、部分写和线程收敛；也可破坏真实用户 stdout | 选实际 sink + 测试自有流/file hook。成本是 both 两个失败端和 finished 尝试/抵达的区分，不保证双端原子 |
| 沿用双环境 artifact verifier | 可在源码 pytest 内冒充 smoke、只装 wheel，或扩展已有外置验证器 | 继续两新 venv、sdist先独立重建、-I installed helper。代价是缓存/安装时间与可用性；离线缺依赖必须失败，不发布版本 |
| 只读默认样例不扩大权限 | 为展示四工具可让样例默认自动选节点执行，或保持只读/执行明确授权片段 | 保持现有只读默认；在隔离协议 fixture 执行 README 原片段。成本是用户需手动选择/授权真实命令，测试不证明外部 shell 行为 |
| 保留历史、追加本轮证据 | 可全局替换历史“两工具/传输”字样，或清晰索引+分任务记录 | 后者。不改完成任务设计/历史及历史事实；成本是兼容文档有历史篇幅，需要在开头/最新节明确当前契约 |

均是现有总体设计的实现细化，没有架构偏离。

## 11. 实施顺序、质量门槛、风险与待确认项

### 11.1 建议顺序

1. 提取测试支持/扩展 ProtocolBarrier 的选择参数，先做 C1/C2/C3；验证没有误拦 B、没有把客户端断开当服务器取消。
2. 做 C4 原生 observer/跨代关闭保额/非法候选；保持所有生产 watcher 逻辑，先证明真实 hint 来源。
3. 做 C5–C9 实际 audit/secret/late opener/native/shutdown 组合，补精确 owner/归零断言；发现确定产品缺陷再定向修复并跑 B/C。
4. 更新 artifact verifier 的四工具 installed helper、离线/安全报告和纯单测；补 README 片段测试/精确配置断言，运行 A。
5. test-runner 执行 D/E/F，获取两份实际安装证据；文档只录入这些实际结果/待验证格；独立审查后对最终代码再 D/E/F。

### 11.2 可测质量门槛

- C3 九例实际协议屏障，channel 确认前取消后 zero exec，其他窗口最多一次；B 在途/后续始终同 physical；原生 C4/C8 不靠周期兜底/手调 publish。
- 任何已完成 owner 的连接/通道/任务/预留/句柄实际归零；未完成 CLOSING 的身份与占额可追溯，释放屏障后最终收敛，不以集合.clear 假造结果。
- 全量0 failed，不新增未经说明的平台/不稳定 skip；原七项 skip 如有变化逐项解释。重复有限故障用例不是无限压力/随机模糊测试。
- wheel、sdist、sdist-derived wheel 无退役运行模块/秘密，两个新 venv 均 CLI/help/version/installed-origin/真实四工具/审计/资源通过；源码 suite 或编译 helper 不能替代。
- 文档无新的“全部客户端/双平台可靠自动监视/真实远端已测/远端进程必停止”宣称，无版本变更/发布/外部节点访问。

### 11.3 风险与偏离

主要风险为 packet hook 对 AsyncSSH 2.24.1 的依赖、Windows 原生事件与文件占用调度、有限审计线程不可裸取消、离线构建/安装缓存不足、测试取消 seam 与真实客户端行为的边界。分别用版本/实例限定、entered/record 屏障和有限 watchdog、释放后 join、明确失败阶段和分层兼容记录应对；不改变总体设计规避。

无产品歧义、无必要架构偏离、无须用户追加决定。外部 Linux/Windows SSH、Linux 本机原生能力和 Pi-Desktop 环境缺失是已知**待验证证据项**，不是默认授权；后续若要访问/安装需另行用户授权。若新增测试暴露必须改变公共契约/原生策略/核心所有权才能解决的问题，立即停止并向主 agent 报告，不能在本任务静默重设计。

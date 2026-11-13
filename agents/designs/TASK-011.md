# TASK-011 任务实现设计：无状态 MCP HTTP 与文件传输能力退役

设计日期：2026-11-13。模式：任务实现设计；无 UI。基线：`task/TASK-011`，HEAD `a259e59`（从 `master` 创建）。本设计仅依据只读源码、测试、锁文件与本地已安装 SDK 调研；**没有执行测试、安装、构建或实际客户端验证，不代表验收通过**。

## 1. 任务概述

### 1.1 目标、依据与边界

落实 `TASKS.md:241–255` 的六项验收，遵循已于 2026-11-12 确认的 `ARCHITECTURE.md` 6.5、8.1、ADR-12/13、12.1、13.4/13.5。交付一个可运行的两工具中间版本：

- MCP HTTP 使用 `json_response=True, stateless=True`；每请求仍认证、检查 Origin/Host、执行原有协议边界。
- 仅暴露 `list_nodes`、`execute_command(name, command)`；完整删除专用文件传输，而不是隐藏工具。
- 删除 `limits.transfer_timeout_s` 并显式拒旧；命令、认证、TOFU、审计及原生 inventory 行为保留。
- README、公开样例、自动化测试及已有产物验证脚本同步符合本阶段事实。

**不做**：新增 connect_node/close_session/session_id；改 execute 的 name 参数；替换旧 SessionManager/lease/flight；移除 16/4 semaphore 或旧 300 秒连接 idle；新增两级容量、逻辑 idle、keepalive 配置、session_ref、force 或单操作通道新所有权模型。上述均属 TASK-012。TASK-013 的最终四工具组合验收、完整隔离安装证据不提前宣称完成。不升级 SDK、协议、依赖或版本；不改原生监视器为纯轮询，不新增 reload 控制面。`PROJECT_RULES.md` 的历史传输目标与已确认架构不一致，由用户维护，不在本任务改写。

### 1.2 核心概念与关系（无 domain-modeling skill 的备用建模）

本会话没有可调用的 domain-modeling skill，采用角色备用要求；全文统一以下名字：

| 概念 | 本阶段定义及关系 |
| --- | --- |
| PublicNode | 目录对客户端的白名单投影，不含连接秘密 |
| InventoryGeneration / NodeRevision | 不可变目录快照／连接身份代际；每次 OperationBinding 固定其归属 |
| OperationBinding | 在 started 审计之前冻结的目录/节点归属；reload 不改向在途命令 |
| OperationContext / OperationOutcome | 单次调用的期限/清理上下文及真实结果；由 OperationRunner 统一管理 |
| SessionManager / SessionLease | **现有内部**按节点 revision 管理的连接、短租约和额度；不是新增对外逻辑会话 |
| MCP transport | SDK 逐 HTTP 请求创建并终止的传输；不拥有进程级 SSH 池、审计或 inventory |
| ToolResult / OperationRecord | 公开结果信封／固定审计投影；删除传输专用部分，保留命令部分 |

删除 TransferInput、TransferData、TransferState、TransferCounts、TransferService、LocalIO 及其关系，不用空壳、兼容别名或新的传输服务代替。

## 2. 现状分析与证据

以下行号均为设计时基线，实施后允许变化。

### 2.1 应用实现

| 现有位置 | 事实与影响 |
| --- | --- |
| `src/ssh_mcp_server/mcp_server.py:79–117,153–253` | CommandService 与 TransferService 同时装配，注册四个旧工具；manager 为 stateless=False；transfer 分支散布在安全输入、deadline、取消回调、结果类型中 |
| 同文件 `:255–307,344–410` | 纯 ASGI 认证/Origin→router→SDK→安全错误替换；manager.run() 在 lifespan 中，先结算 runner 再退出 SDK |
| `ssh.py:135–237`、`ports.py:39–50` | 除 open_exec 外存在 validate_scp_path、open_sftp、open_scp；`_retire_and_wait` 仅由传输调用，随其删除。invalidate、aclose 仍属通用命令清理 |
| `models.py:39–50,257–314,391–411` | Limits 含传输时限；两个专用 DTO；OperationRecord 带四个传输计数。`partial` 并非专用字段：`commands.py:84–85` 仍设置它 |
| `operations.py:26–44,175–180,223–240` | TransferCounts 及 finished 投影；其余 admission、绑定、清理、审计熔断、期限/取消、shutdown 共用 |
| `audit.py:21–24,145–182` | 输入白名单含路径/协议/递归/覆盖；所有操作日志均输出四个传输计数字段（即使为 null） |
| `errors.py:17–24,63–71,77–85` | 九个文件传输专用业务码及固定消息；安全字段名白名单包括 transfer_timeout_s。当前尚无 CONFIG_FIELD_REMOVED |
| `config.py:193–203,458–468,521–554` | 输入模型含 transfer_timeout_s；load_config 严格 JSON→ConfigInput；legacy reload 在验证 inventory 前丢弃 service 节，需在丢弃前检测退役键 |
| `commands.py:94–176`、`ssh.py:157–169` | 原始命令、默认 shell/无 PTY/关闭 stdin、并行双流及连接级兜底已有实现；本任务不重写 |

### 2.2 SDK 与依赖核对（以本地文件为准，不查“最新版本”）

- `pyproject.toml:10–21`：运行依赖 anyio、mcp、starlette、uvicorn、asyncssh[bcrypt]、pydantic、python-dotenv；dev 为 httpx、pytest。**不存在独立 scp/sftp/文件传输包可删除**。
- `uv.lock:28–43,346–364,662–695`：AsyncSSH 2.24.1、mcp 1.30.0，根项目保留 bcrypt extra。MCP 仍依赖 httpx-sse、sse-starlette、python-multipart、Windows pywin32 等；不能因本服务没有文件传输/SSE 主流程而剪除 SDK 的传递依赖。
- `.venv/Lib/site-packages/mcp-1.30.0.dist-info/METADATA:3` 确认安装版本；本地 `mcp/types.py:27` 的协议常量为 `2025-11-25`。沿用现有协商，不硬编码新协议，也不把该日期叫“最新协议”。
- 本地 SDK `mcp/server/streamable_http_manager.py:209–255`：stateless 分支逐请求创建 transport，`mcp_session_id=None`、`event_store=None`、继承 json_response/security_settings；运行 `Server.run(stateless=True)`，finally 终止该次 transport。只切现有配置开关即可。
- 本地 `mcp/server/streamable_http.py:348–379,878–925`：只有存在 transport session ID 才写响应头/校验匹配；无状态仍校验协议版本。`:574` 起通知使用 202；`:710–795` GET 可以建立独立 SSE，**不是自动 405**；`:797–807` 无 ID 的 DELETE 为 405。
- 本地 `mcp/client/streamable_http.py:174–207,273–286,597–615,619–705`：官方客户端仅在获取 ID 后发该头；无 ID 不开常驻 GET、不在结束时 DELETE；第三返回值回调会返回 None。
- `.venv/Lib/site-packages/asyncssh-2.24.1.dist-info/METADATA:29–32` 及 `asyncssh/public_key.py:48,1193,2568`：bcrypt 是 OpenSSH 加密私钥 KDF 所需。`tests/conftest.py:313–325` 和 `tests/test_ssh_integration.py:58–100` 仍使用加密私钥认证。因此 **pyproject.toml 和 uv.lock 预期零改动**；也保留 AsyncSSH/cryptography/anyio 等共用依赖及锁定版本。

### 2.3 测试与交付现状

- 专用文件：`tests/test_transfer.py`、`test_transfer_integration.py`、`test_local_io.py`；不能机械整删前忽略其中并行 exec、取消收敛等通用断言。
- 混合文件：`test_gateway_integration.py`、`test_inventory_integration.py`、`test_http_integration.py`、`test_sessions.py`、`test_operations.py`、`test_public_models.py`、`test_config_input.py`、`test_audit_console.py`。具体迁移清单见 3.3。
- `tests/conftest.py:182–271` 的 ssh_service 同时提供通用认证/命令服务及 `sftp_factory/allow_scp` 开关；保留前者，只删后者。
- `tests/test_http_integration.py:24–29,38–89,118–161,246–275` 假定有 HTTP session，含 404/409、结束时 DELETE、持久 GET 断言，不能仅改 tools/list 后照搬。
- `README.md:3,68,114,129,150–218,258–263` 仍描述传输；`config.example.json:11` 含旧字段；`examples/http_client.py` 已是只读发现，可继续安全演示。
- `scripts/verify_artifacts.py:61–75` 的安装后 helper 仍断言旧四工具和传输 schema；归档安全检查 `:98–124,174–195` 尚不拒绝退役模块。只改源码不改该脚本会让下一次产物验证必败。

## 3. 实现方案

### 3.1 运行模块完整删除清单

路径前缀为 `src/ssh_mcp_server/`，除注明整体删除外均为局部删除。

| 文件 | 必须删除／修改 | 必须保留 |
| --- | --- | --- |
| `transfer.py` | **整体删除**：传输服务、锁、SFTP 元数据/负载、SCP probe/负载、路径检查、staging/commit/清理 ledger、失败降级相关全部实现 | 无替代模块 |
| `local_io.py` | **整体删除**：LocalIO、LocalFile、_Descriptor 及专用线程/句柄接管 | 不影响 audit/known_hosts/config 自身文件 I/O |
| `mcp_server.py` | 删除 transfer import/装配、transfer_tools、发现说明中的传输推荐、四工具集合中的两项、路径 safe_inputs、TransferState、invoke 的传输分支、传输 timeout/on_cancel/结果泛型；manager 切 stateless=True | 两工具、显式低层 dispatch、命令 CommandState/on_timeout、ToolResult 双表示及安全兜底、现有生命周期 |
| `ssh.py` | 删除 validate_scp_path、AsyncSSHSessionLease.open_sftp/open_scp、仅传输使用的 `_retire_and_wait`，并清理因此无引用的局部 import/注释 | open_exec、invalidate、lease/flight、TOFU、旧额度/idle、inventory revision 及 shutdown |
| `ports.py` | SessionLease 删除 open_sftp/open_scp | 命令/审计接口，不设计新会话 port |
| `models.py` | 删除 Limits.transfer_timeout_s、TransferInput、TransferData、只为路径校验使用的 ntpath import；OperationRecord 删除 files_transferred/directories_created/bytes_transferred/skipped_links | CommandData、PublicNode、ToolResult、OperationContext/Binding、**partial**、exit_code/duration 等通用字段 |
| `operations.py` | 删除 TransferCounts、OperationOutcome.transfer_counts、_record 的 transfer_counts 参数与四计数赋值、调用点；删除 on_cancel 参数和回调分支（现存调用者全部属于 TransferState） | partial、_settle、started/finished、熔断和所有清理路径；取消分支直接沿用现有默认 OperationOutcome(error_code=code)，不改 SERVICE_STOPPING/EXECUTION_FAILED 和 CancelledError 传播语义 |
| `audit.py` | _INPUT_KEYS 收紧为 name/group/tags/command；删除四计数的类型检查与投影，不再输出 null 占位 | partial、duration_ms/exit_code/success/error_code，安全 JSONL 序列化、双端门禁和 redaction barrier |
| `errors.py` | ErrorCode 与 _MESSAGES 删除 LOCAL_IO_FAILED、REMOTE_IO_FAILED、PATH_NOT_FOUND、TARGET_EXISTS、PATH_TYPE_CONFLICT、RECURSIVE_REQUIRED、UNSUPPORTED_FILE_TYPE、PROTOCOL_UNAVAILABLE、SCP_PATH_UNSUPPORTED；新增安全启动消息 CONFIG_FIELD_REMOVED | 其他命令/SSH/TOFU/配置码；`_FIELDS` 中 **刻意保留 transfer_timeout_s** 只用于安全迁移位置显示，不构成有效配置 |
| `config.py` | LimitsInput 删除 transfer_timeout_s，新增退役字段静态检测，启动及 legacy reload 调用（见第 4 节） | 其余配置严格性、继承、来源互斥、环境冻结和路径规则 |

不修改 `app.py` 装配顺序、`known_hosts.py` 信任持久化、`inventory.py/reload.py/inventory_watch.py` 的状态机/原生适配器。可在 `config.py` 的候选解析边界加拒旧检测，不把它实现成新的 watcher 或服务配置热加载。

### 3.2 两工具 dispatch 与数据流

正常 HTTP → Bearer → Origin → 固定 `/mcp` router → SDK Host/媒体类型/协议/JSON-RPC → low-level `_call_tool` → OperationRunner → 原有命令或目录逻辑 → finished → CallToolResult。

1. manager 仅改 `stateless=True`，保留 json_response、security_settings、run() lifespan、单 worker；不添加 event store、HTTP session idle 参数、头部缓存或手写 session 管理。
2. `_list_tools` 恰返回 `[self.tool, self.command_tool]`。发现说明推荐 `list_nodes → execute_command(name, command)`，只说明本阶段，不塞入未来 connect/close 流程。
3. `tool_name` 仅接受这两项，其余归一成 `unknown`。未知名（包括 upload/download）沿用通用 INVALID_ARGUMENT 路径：safe_inputs={}、node_name=None、无传输 deadline、无旧 DTO 验证、无本地路径读取或 SSH acquire。保留原有 unknown 审计，不回显用户工具名/args；不保留专门的 upload/download handler 或“disabled transfer”服务。
4. 保留 execute 输入 required=name/command、additionalProperties=false，执行 CommandService.execute(name,command,...)；list_nodes 可省略 arguments。未知/已退役工具即使带完整旧参数也不能进入任何远程/本地业务分支。
5. 结果仅按命令/目录选择 ToolResult 泛型；业务错误仍 HTTP 200、JSON-RPC result、isError=true、固定信封及一致 TextContent/structuredContent。协议层错误继续按 SDK，不能把所有异常强制转 200。
6. 保持 OperationRunner 的进程级 `_active`、绑定释放、清理与 finished；SDK 单次 transport 消失不是全局 stop/关闭 SSH 的信号。仅实际服务 lifespan shutdown 进入原退出流程。

### 3.3 专用测试/fixtures 删除与混合测试迁移台账

**先迁移有效断言，再删除专用文件；不得为 suite 通过整删混合文件或改成宽松集合断言。** 行号为原位置。

| 位置 | 处理与保留的断言 |
| --- | --- |
| `tests/test_transfer.py`、`test_local_io.py` | 整体删除；路径/链接/目录/commit、文件 worker/descriptor 的业务契约随功能退役。通用 _settle/审计 IO 的取消覆盖由 operations/audit 现有测试保留，不将 LocalIO 搬到别处 |
| `test_transfer_integration.py:19–965` | 整体删除文件及文件树、SFTP server、SCP 私有 handler monkeypatch 等专用 fixtures。删除前迁移 `:451–500` 的 long exec→拒绝调用→after exec、同一健康连接/额度归还断言到 gateway（见下一行）。`:506–609` 的 SCP opener 窗口属于退役通路，删除其 probe/payload/commit 断言；通用 exec 半开/取消/不重放证据必须保留并在 ssh 集成补下述用例，不能声称已实现 TASK-012 的通道局部取消 |
| `test_gateway_integration.py:19–136` | 改名 `test_two_tools_http_ssh_audit`，移除 protocol 参数和全部文件源/目标/hash/SFTP/SCP 观察。保留 password/encrypted_key × file/console/both，精确两工具、发现不建 SSH、原始多行 command、不改写输出、默认 shell/no PTY/EOF、stdout/stderr/exit_code、operation_id 唯一、UTC、started/finished 成对、双端一致、秘密/输出不进入日志或诊断；增加 known_hosts pin 内容与认证后持久化断言 |
| 同文件 `:139–169` | 保留认证/Origin 拒绝零 SSH 与后续授权命令可执行；可将 upload/download 作为**退役负向攻击输入**加入，不搭建传输 fixture；本地 sentinel 文件/目录测试见 7.2 |
| 同文件 `:172–256` | 原样保留重启 JSON/env/规则/TOFU 不变、环境优先级及双 marker 网络隔离 |
| 同文件 `:259–286` | 保留真实命令 SSH_AUTH_FAILED 及结果/审计/stderr 脱敏；删除传输 protocol 参数分支，可用现有命令 EXECUTION_FAILED fixture 验证执行失败，不继续使用 PROTOCOL_UNAVAILABLE |
| 同文件 `:289–349` | 删除 upload 步骤、SFTP root/source 和临时文件断言；保留 short→long 命令 shutdown、finished、runner/lease/handle/task/reaper 收敛、服务端连接关闭、known_hosts 锁可重开、HTTP 端口可重绑及日志可改名 |
| 同文件 `:353–407` | 替换为 `test_retired_tools_do_not_disturb_inflight_command`：long 命令在屏障中；合法旧 upload/download 直调稳定失败；long 与 after 命令均各执行一次、健康 handle 不变、没有额外 SSH 连接、额度/lease 归还、审计成对。删除 junction、父路径和 SFTP 缺失矩阵。迁入原 transfer integration 的并行 exec 有效覆盖 |
| 同文件 `:411–497` | 删除 LocalIO 等待/下载专用测试。其“清理完成前不可 finished/退出、并行命令可推进”的通用保障保留在 gateway 命令 shutdown、`test_sessions.py:718–810` 和 audit 慢 IO 测试；必要时为命令 _cleanup 加屏障测试，不保留文件 worker 空壳 |
| `test_inventory_integration.py:30–105,210–273` | 删除两组传输 T1 及相关 imports/参数。把**通用旧代清理归属**迁成一个命令参数矩阵：error/cancel × 删除/同名换端点；在旧命令 cleanup 屏障换代，旧 context/lease 始终归属 A，旧清理/迟到释放不修改 B 的 handle/额度，known_hosts 不被 reload 改写，bindings/leases 最终归零、finished 一次。可复用原有 manager/registry/runner，不保留 transfer cleanup reconnect、payload/local temp 断言 |
| 同文件 `:108–185` | H1 保留 split/legacy、真实文件原子替换→原生事件→generation 发布、在途 A/新调用 B、编码/tags、冻结 env/service 对象、TOFU 不变、退出 worker 关闭。改两工具断言、`get_mcp_session_id() is None`，不再以相同非空 HTTP sid 为证据；改测试名说明“同一 SDK 客户端”而非持久 HTTP session |
| 同文件 `:188–207` | 保留 adapter/server prelisten failure 关闭 native watcher 测试 |
| `test_sessions.py:813–877` | 删除 scp 两测试及专属 Process fixture。保留 `:670–717` exec 半开/旧代 invalidate、`:771–810` 重复取消/锁竞争；将 scp 测试中的“旧 lease 失效不可关新 handle”有效通用断言明确留在 `test_invalidate_old_generation_does_not_retire_new_generation`（`:703`），无需保留 `_retire_and_wait`。late SCP Process 精确关闭属于已删入口，不强加给旧 exec；exec 迟到完成按当前连接级兜底取证，不提前改为 TASK-012 单通道保证 |
| `test_ssh_integration.py` | 保留所有认证/TOFU/网络隔离和 `:458–610` 命令集成；补真实 exec opener 取消/超时回归：fixture 延迟 channel-open 确认，及 create_process 得到真实 process 后延迟交付，使用**正常传播取消**的包装，记录命令最多一次、旧 transport 关闭后无通道/任务泄漏、后续显式命令可重建。保留现有连接级清理语义；不测试/承诺抗恶意吞取消 opener、同连接其他 ID 不受影响等未来能力 |
| `test_operations.py:214–232` | 删除 TransferCounts 专用测试；其他 finished 故障测试 `:65,239` 的 REMOTE_IO_FAILED 改为仍有效的 EXECUTION_FAILED，保留成功/失败真实 data、partial、audit_warning、后续熔断、调用次数=1，不能删除失败参数维度 |
| `test_audit_console.py:291–329` | 保留全部秘密来源（含覆盖 defaults、key bytes/path/passphrase）与三目的地；输入改为 command/name/group/tags，例如将 REGEX_SENTINEL 放 group，不再使用 local_path/remote_path。保留正则与字面量的脱敏覆盖。`:332–345` 增加旧路径/协议/递归/覆盖投影被拒绝且双端零写入 |
| `test_public_models.py:85–114` | 删除三个专用 TransferInput/Data 测试；保留前面所有 PublicNode/ToolResult/错误白名单断言；增加退役模型/业务码不出现在运行公开 schema 的检查 |
| `test_config_input.py:137–148` | transfer_timeout_s 从“有效 duration 字段”参数矩阵移除；新增拒旧矩阵。其余 duration/正整数/继承/严格 JSON 测试不变 |
| `test_http_integration.py` | 四工具期望→精确两项；删 transfer schema 正向用例。`:521–587` 发现说明去传输文本，但保留 ALL/AND/all/*/顺序/schema/双表示/1024 节点/脱敏；`:624–637` 未知目标错误仅对 execute 保留 NODE_NOT_FOUND，退役工具另测 INVALID_ARGUMENT。HTTP session 假设整体迁移，详见 7.1 |
| `tests/conftest.py:190–193,244–248` | 从 ssh_service running 参数和 asyncssh.listen 参数移除 sftp_factory、allow_scp；保留 process_factory、认证门、blackhole、端点授权、connections/methods/users、finally 关闭与三类 marker 的严格网络防护。http_service/keys/document/env fixtures 保留 |

专用 helper 位于被删测试模块内部时一并删除；保留测试不得继续 import 被删模块。不要动 `inventory_support.install_test_bindings`（现阶段内部 lease 测试仍需），也不要把真实 fixture 网络限制改宽以便测试通过。

### 3.4 文档、公开样例与产物验证

- `README.md`：首段明确 TASK-011 两工具/name-command 中间版本；HTTP 为无状态 JSON，正常 POST 不依赖/返回 Mcp-Session-Id；初始化/协议协商仍使用官方 SDK，每请求 Bearer 必需。删除工具表、参数、首次试用 PowerShell/hash 流程、FAQ、安全限制中的当前传输入口，清除 shared-directory/local_path/SFTP 辅助元数据/传输清理重连等说明。
- 配置参考删除 transfer_timeout_s 默认，新增迁移说明及固定错误示例：`limits.transfer_timeout_s: CONFIG_FIELD_REMOVED: limits.transfer_timeout_s 已移除；请删除该键。` 管理员删除该键后重启；不自动修改真实配置。旧 idle_connection_s=300、并发 16/4 与命令总期限仍含等待/隐式连接，明确本阶段保持，勿复制最终架构示例的新字段。
- inventory 章节只删除传输锁/清理/payload 叙述，保留命令冻结归属、不重放、原生事件+兜底重扫、降级/平台事实。legacy 服务节忽略规则补充“退役键例外：检测后拒绝候选”。
- `config.example.json` 只删除 limits.transfer_timeout_s；保留当前其他 limits。核对 `config.inventory.example.json`、`.env.example` 没有传输专用项则不必改，保留占位凭据与 split 路径语义，不读/改真实 config.json、inventory.json、.env。
- `examples/http_client.py` 继续只读 list_nodes，不自动执行真实命令；适度更新注释/docstring 为无状态两工具中间版，使用第三返回值 `get_mcp_session_id` 并检查 None（可不输出，保持示例现有 stdout 契约）。不手工持有/传递 Mcp-Session-Id；不加入最终 session_id。`tests/test_examples.py` 保留空/非空目录、顺序、秘密不泄露与 generated key 的配置校验，新增样例配置无旧字段检查，真实样例请求头也受 7.1 的观察验证。
- `scripts/verify_artifacts.py` 当前就更新：helper 精确两工具、execute required=name/command，移除传输 schema；增加无 Mcp-Session-Id 观察。`inspect_wheel`、sdist 输入成员检查、sdist 重建 wheel 检查统一拒绝包内 `ssh_mcp_server/transfer.py`、`local_io.py`（并拒绝相应编译模块残留）；保留敏感文件、归档路径、entrypoint、版本、site-packages 隔离和退出资源断言。测试新增 `tests/test_artifact_contract.py`：合成最小归档验证旧模块被拒绝、无旧模块可通过该检查，不需安装环境。
- `docs/compatibility.md` **追加**本阶段证据/限制，不篡改 TASK-006/007/009/010 的历史实测。把原“实际环境验收步骤”中传输操作明确标作历史退役，不再推荐执行；新步骤仅两工具。记录 Windows 本地、loopback HTTP/隔离 SSH、native watcher 的具体结果/skip；Linux 真机、实际 Linux/Windows SSH 目标及 Pi-Desktop 未验证即逐项标待验证。
- 当前构建检查应验证 wheel/sdist 无退役模块且仍含 commands/ssh/inventory/reload/inventory_watch。**不能拿现有 dist/ 的旧 0.1.0 包证明删除成功**。完整双产物隔离安装/最终四工具 smoke 留 TASK-013；脚本本阶段先维护正确，不能留必失败断言。版本保持 0.1.0；不发布、不改历史任务/设计/开发历史。

## 4. 数据模型变更与迁移

### 4.1 配置拒旧实现

在 `config.py` 新增一个最小纯检测函数，例如 `_reject_removed_fields(data: object) -> None`：

1. 仅在 `type(data) is dict` 且 `type(data.get("limits")) is dict` 时检查已知键 `transfer_timeout_s` 是否存在，**用键存在性而非值真假**。
2. 存在即 `raise StartupError("CONFIG_FIELD_REMOVED", ("limits", "transfer_timeout_s"))`；不读取、格式化、序列化原值，不打印整个输入，也不递归扫描任意用户字串。
3. 在 `load_config` 对 service 的 `_decode_input(raw)` **之后、ConfigInput 验证和 inventory/私钥读取之前**调用。严格 UTF-8、重复键、非有限 JSON 数先遵循原解析错误；Token 必需性保持原顺序。
4. 在 `parse_inventory` 的 **legacy 分支投影 groups 之前**复用检测；新旧键同时存在同样拒绝。其余已知 service 节仍不重新应用，`limits=False` 等既有 legacy 忽略语义保留。
5. split inventory 根含 limits 原本就是未知服务字段，继续 CONFIG_SCHEMA_INVALID，不扩大其 schema，也不读取 split service 文件进行热校验。
6. `errors.py` 的固定 _MESSAGES 新增 `CONFIG_FIELD_REMOVED: "limits.transfer_timeout_s 已移除；请删除该键。"`；沿用 StartupError 安全 location。该码属于启动/候选诊断，不加入工具 ErrorCode/PUBLIC_CODES。

`LimitsInput`/冻结 `Limits` 不再声明该键，常规 extra=forbid 不放宽。即使有人绕过公开 loader 直接验证输入模型，也不能接受该键；稳定迁移错误由公开 startup/legacy 解析边界负责。

### 4.2 迁移边界

无需数据库或状态文件迁移。不读改管理员文件、不清理 known_hosts、不转换真实日志；历史 JSONL 保持可读，新记录不再写四计数字段。原有日志追加只检查末尾换行完整性（`audit.py:259–266`），不重新验证历史记录字段，不要求历史行拥有新 schema。管理员只移除退役键并重启；本任务不要求更换旧 idle/并发配置或引入最终逻辑连接字段。删除文件传输是刻意的不兼容功能移除，不保留旧参数兼容入口。

## 5. 接口定义

| 边界 | 输入/输出/错误 |
| --- | --- |
| tools/list | 恰两工具，顺序 list_nodes、execute_command；两者 inputSchema additionalProperties=false |
| list_nodes | 现有 name?/group?/tags?，省略 arguments 等价 {}；成功 data.nodes 为白名单节点序列 |
| execute_command | 严格 name:str(1..128)、command:非空 str；原串不 trim；成功/部分失败为现有 CommandData |
| upload/download/其他未知工具 | 完整旧参数或任意 args 均不能触发业务操作；合法 tools/call 经 Runner 返回 INVALID_ARGUMENT（审计门已坏/停服时仍可为既有 AUDIT_UNAVAILABLE/SERVICE_STOPPING），data=null；未知输入不投影到审计 |
| 工具结果 | `{ok,operation_id,data,error,audit_warning}`，同 JSON 的 content/structuredContent；失败 isError=true；不新增 TASK-012 错误码 |
| HTTP | 初始化/普通请求为 SDK JSON；通知通常 202；无 Mcp-Session-Id 请求头需求/响应头输出。不强制禁止客户端携带旧头，忽略其状态意义，不能绕过安全边界 |
| 非业务错误 | 鉴权401、Origin403、路由404、方法405、Host421、媒体/协议/JSON-RPC 按现有 SDK/安全封装。外层 tools/call 参数类型非法可为 SDK JSON-RPC error，不伪装为业务成功 |

不得改用 SDK 默认装饰器前置验证替代当前 request_handlers 显式业务校验。保留 _guard 非工具安全处理，以及 _call_tool 结果转换失败的完整安全信封。

## 6. 关键逻辑、边界与决策记录

### 6.1 HTTP 与进程资源生命周期

MCP 无状态仅取消 transport session 表的跨请求用途，不表示每 POST 重建 SessionManager/Redactor/Registry 或重置 SSH idle。同一进程的命令池仍按现有规则复用。HTTP client A 退出、新 HTTP client B 初始化或合法原始 POST 均独立认证后可使用同一节点；不能在请求 finally 中 runner.begin_stopping/manager.aclose。

GET 无 Last-Event-ID 按本地 SDK 可返回 200 SSE，使用 `raw.stream` 读取 headers 后主动关闭，避免等待永不结束的 body；换 GET 是新的独立 transport，不应再断言同一 session 409。GET 带 Last-Event-ID 保留现有 router 的安全400防挂起；DELETE 正确认证后 SDK 为405，不会关闭 SSH 或服务。无 Token/错误 Origin 仍先返回401/403，不因旧 session 头被接受而跳过。

无状态 SDK 不保证跨 POST `notifications/cancelled` 能找到另一请求的 request map，不能将其测试等同请求级取消。保留命令 deadline、调用任务取消、ASGI/进程退出清理的既有证据；不在 TASK-011 加 session_id→Operation 表、force 或持久 MCP cancel 路由。文档不保证断开后一定拿到响应，也不自动重放结果未知的命令。

### 6.2 主要决定（局部 ADR）

| 决定 | 背景与备选 | 选择、理由与代价 |
| --- | --- | --- |
| D11-1：复用 SDK stateless 分支 | 可延长 HTTP idle、手写 HTTP 会话或升级 SDK | 仅切开关并保留安全/lifespan；成本是失去跨请求 transport 取消/续传状态，需改旧 session 测试与诚实说明 |
| D11-2：删除而非隐藏 | 可只删 schema 或保留私有 SFTP/SCP | 删除模块/ports/DTO/错误/计数/fixture；符合 ADR-13、消除旁路；成本为不兼容与混合测试迁移工作 |
| D11-3：静态拒旧在解析边界 | 可默认忽略、依赖 extra_forbidden 或自动改键 | 统一固定 CONFIG_FIELD_REMOVED，legacy 投影前检测；成本为用户需删键重启，但无值泄露/静默失效 |
| D11-4：保留共享依赖 | 可将 AsyncSSH/bcrypt 或 SDK 间接依赖误当传输专用 | 核对 manifest/lock/安装源码后当前无可删包；成本是依赖体积不会随源码同比缩减，换取认证和 SDK 完整性 |
| D11-5：不提前重做 SSH 所有权 | 可在删除 open_scp 时顺手移植其 opener 监管到 exec | 保留当前命令语义与连接级兜底；成本是未来 TASK-012 仍需整体替换，避免本任务留下两套半接通会话模型 |

## 7. 测试要点与验证命令

### 7.1 无状态真实 HTTP / 官方 SDK（验收 1、5）

全部使用现有 http_service/ssh_service，真实 loopback TCP + 官方 `streamable_http_client`/ClientSession，不用 ASGITransport 或 manager 替身冒充真实证据。

1. 保留 origin absent/精确允许两参数；SDK initialize→list_tools→list_nodes→ping→execute（实际执行用 gateway 的隔离 SSH）。第三回调命名 `get_mcp_session_id` 并始终为 None。
2. 用 httpx request/response event hooks 记录**每次** SDK 请求/响应头（只保留 method/header 是否存在，不能输出 Token）；断言所有请求未发 Mcp-Session-Id、所有响应均无该头，普通结果 content-type=application/json。
3. 在同一 SDK ClientSession 对应 httpx client 设置 `Limits(max_keepalive_connections=0)`，至少初始化、发现与后续工具调用走不同 TCP 连接；通过测试用 ASGI 包装记录 scope.client 的端口/连接标识，断言确实换连接（仅观察，不改生产路由），不能仅换 JSON-RPC request id 冒充换连接。
4. A 的完整官方客户端退出后，创建全新的 httpx+SDK 客户端 B，再初始化/发现/调用；命令 E2E 记录两次不同命令各一次，SSH 健康池可继续复用，HTTP 退出本身不关连接。此处无逻辑 session_id，不宣称 TASK-013 的跨实例逻辑 ID 验收。
5. 原始合法 HTTP 初始化（从 types 构造）检查无响应 session 头；新的 client 仅用 Bearer/协商协议/Accept/Content-Type，无初始化 state 头也能后续 tools/list/tools/call；initialized notification 为202且无 ID。以初始化协商所得 protocolVersion 构建后续头，不要求升级协议。
6. 任意历史 `Mcp-Session-Id: retired-test-id` 的合法 ping/list 请求仍成功且无新 ID；该头不是授权。DELETE=405、GET SSE=200后主动断开、GET+Last-Event-ID=400，随后正常 POST 仍可用。替换原404 expired session/409 duplicate GET/必需DELETE的测试，保留 shutdown 端口/日志资源断言。
7. 保留所有方法/未知路径的 Bearer 401、重复 auth、Origin 逐字匹配和重复头403、空 allowed_origins、Host421、路由404、OPTIONS等405；补有效状态前后和带旧 ID 的矩阵。保留拒绝请求不读 body，安全审计坏/stderr坏不改变原401/403。
8. 保留畸形 JSON/外层非法 params、未知协议、Accept406、Content-Type错误、安全 handler 异常与结果转换失败；补 SDK request body 上限413场景（按安装 manager 的实际默认上限构造合法/超限请求，不新增产品配置），确保脱敏。不把 SDK JSON-RPC error 和业务信封混为一谈。

### 7.2 退役与配置（验收 2、3）

- 单元与真实 HTTP 均验证精确 tools/list；直接调用两个退役名称分别带完整旧参数（有效绝对 Windows 路径、scp/sftp 可作**负向字面输入**）、缺参、恶意额外字段。断言 HTTP200/result/isError、INVALID_ARGUMENT、完整信封、双表示一致、无原值回显。
- 使用 tmp_path 中已有 sentinel 文件、未创建目标、隔离 SSH process 调用计数和 asyncssh.connect spy：直调前后文件 bytes/目录集合不变，零 SSH acquire/新连接/命令，非业务状态文件/审计记录可按正常服务生命周期变化。与在途 long exec 混测时该命令不受影响，不能只证明“调用失败”。
- 静态检查源码无传输模块/类/open_sftp/open_scp/validate_scp_path/九专用业务码/计数字段；公开 schema 无 Transfer DTO。可做 importlib.util.find_spec 的缺模块断言，但不得 import 已退役实现。bcrypt 加密 key 认证测试继续通过。
- 拒旧值矩阵：300、0、false、null、字符串/秘密 sentinel、对象/数组；inline legacy 与 split service 均拒绝，错误仅 code+安全路径+固定说明，旧键与有效其他键及未来新键并存也拒绝。省略该键成功，Limits 与样例不含该属性。
- CLI 通过 cli.run/fake_server 验证拒绝发生在监听/SSH/审计初始化前，退出码沿用 StartupError 的2（`cli.py:65–67`），stdout/stderr/异常不含旧值或配置全文；不碰实际 service 配置。
- legacy parse 与真实原生 reload 都测：合法旧代运行→原子写含旧键候选→generation/catalog/秘密集合/连接/固定 service 对象不变，安全 rejected/CONFIG_FIELD_REMOVED location 正确→删除旧键并原子替换后可正常发布。split inventory 误加 limits 仍按未知字段拒绝；legacy `limits=False` 继续只忽略固定服务字段。
- 审计新行不再输出四计数；command 的 partial/exit_code/duration 保留；retired 输入 keys 被 _sanitize 拒绝且任一 sink 无泄露。

### 7.3 其余能力回归（验收 4、5、6）

全量保留 commands/policy 的原串正则语义、无固定字符黑名单、默认 shell/no PTY/EOF、并行 stdout/stderr/合计字节恰上限与超限、增量编码、非零/无状态/null exit、期限/取消、没有已发命令自动重试。保留密码/明文及加密私钥、禁用本机隐式凭据、真实认证后 TOFU 保存门、换 key 拒绝、保存失败、端点别名锁等测试。

保留 audit/file-console-both 的启动/started 全端门禁、finished 成功/失败真实结果+warning+后续熔断、字面秘密→正则、安全投影、有限慢 IO/取消/退出、真实 PIPE/console 平台区分。配置全部继承/覆盖/清空/重复键/未知字段/秘密快照断言继续运行。

保留 native watcher 的 Windows/Linux 实现与既有平台 skip，实际原子替换事件、overflow/恢复、父目录重建、同名多代/绑定、迟到清理、shutdown owner 和资源验证；不改测试为手动调用 reload 或 content polling 来伪装原生通过。测试规模减少仅来自退役矩阵，不能拿减少的总数与旧1351项直接比较通过率，交付时附本节迁移台账。

### 7.4 供实施后 test-runner 使用的命令（本设计阶段不执行）

在仓库根目录 PowerShell 7 执行；所有新临时证据在指定 scratch。使用现有 `.venv` 避免 uv run 隐式同步依赖；若缺包或离线缓存不足，报告阻塞，不自动安装/升级。命令退出非0必须如实上报。

```powershell
$s = 'C:\Users\charleskang\.pi-desktop\scratch\11cb99ff-4809-4885-ae7d-060607e5286c'
# 定向：删除/迁移、真实 HTTP、命令/认证及审计
.\.venv\Scripts\python.exe -B -m pytest tests/test_config_input.py tests/test_cli.py tests/test_public_models.py tests/test_operations.py tests/test_audit.py tests/test_audit_console.py tests/test_http_security.py tests/test_http_integration.py tests/test_gateway_integration.py tests/test_sessions.py tests/test_ssh_integration.py tests/test_examples.py tests/test_artifact_contract.py -q -rs -p no:cacheprovider -o junit_family=xunit1 --basetemp "$s\task011-targeted-tmp" --junitxml "$s\task011-targeted.xml"
# 原生 inventory 与旧代归属回归
.\.venv\Scripts\python.exe -B -m pytest tests/test_inventory_reload.py tests/test_inventory_sessions.py tests/test_inventory_watcher.py tests/test_inventory_watch_native.py tests/test_inventory_integration.py -q -rs -p no:cacheprovider -o junit_family=xunit1 --basetemp "$s\task011-inventory-tmp" --junitxml "$s\task011-inventory.xml"
# 最终全量；不设新排除项或删除平台适用的核心测试
.\.venv\Scripts\python.exe -B -m pytest -q -rs -p no:cacheprovider -o junit_family=xunit1 --basetemp "$s\task011-full-tmp" --junitxml "$s\task011-full.xml"
# 锁定关系及构建，不变更依赖；输出在 scratch，避免混用 dist 的历史同版本产物
uv lock --check --offline
uv build --offline --out-dir "$s\task011-dist"
git diff --check
```

构建后成员验证（不安装、不启动真实节点；源码已删除不等于归档一定已删除）：

```powershell
@'
from pathlib import Path
import sys, tarfile, zipfile
p = Path(sys.argv[1])
archives = [p/'ssh_mcp_server-0.1.0-py3-none-any.whl', p/'ssh_mcp_server-0.1.0.tar.gz']
for artifact in archives:
    if artifact.suffix == '.whl':
        with zipfile.ZipFile(artifact) as f: names = f.namelist()
    else:
        with tarfile.open(artifact, 'r:gz') as f: names = f.getnames()
    package_names = [n for n in names if 'ssh_mcp_server/' in n]
    assert package_names, artifact
    assert not any(Path(n).stem.split('.')[0] in {'transfer', 'local_io'}
                   for n in package_names), artifact
    for module in ('commands.py', 'ssh.py', 'inventory.py', 'reload.py', 'inventory_watch.py'):
        assert any(n.endswith('/ssh_mcp_server/' + module) or
                   n == 'ssh_mcp_server/' + module for n in names), (artifact, module)
    print(artifact.name, 'member checks passed')
'@ | .\.venv\Scripts\python.exe -B - "$s\task011-dist"
```

如主 agent **另行授权安装 smoke**，更新后的现有脚本可用以下命令验证本阶段两工具（会创建隔离环境/安装包，不属于本次设计执行权限，也非最终四工具证据）：

```powershell
.\.venv\Scripts\python.exe -B scripts/verify_artifacts.py --wheel "$s\task011-dist\ssh_mcp_server-0.1.0-py3-none-any.whl" --sdist "$s\task011-dist\ssh_mcp_server-0.1.0.tar.gz" --output-dir "$s\task011-artifacts"
```

测试输出、日志、JUnit 与构建的 hash/成员表由 test-runner 留在 scratch，按实际平台记录 pass/fail/skip/reason；脚本安装行为可能访问包索引，未经允许不得运行。TASK-011 不要求真实 Pi-Desktop/远端验证，不能把 loopback fixture 或历史产物报告当作此类证据。

## 8. 六项验收标准映射

| # | TASK-011 验收（TASKS.md 行号） | 设计与实施点 | 必需证据 |
| --- | --- | --- | --- |
| 1 | 无状态 JSON、真实 HTTP/SDK 初始化发现后续调用、换连接、无 session 头、不升级（250） | 2.2、3.2、5、6.1、7.1 | manager 两 flag；event hooks 双向无头；真实不同 TCP 连接与全新客户端请求；初始化/通知/工具/ping；锁定版本不变 |
| 2 | 仅两工具，直调无副作用，运行模块/专用数据/fixtures/tests 删除（251） | 3.1、3.3、7.2 | 精确 schema/list；raw 合法直调失败且零业务 IO；在途 exec 不受影响；静态/归档删除检查及迁移台账 |
| 3 | 删 transfer_timeout_s、安全拒旧、仅删实际专用依赖（252） | 2.2、4、7.2 | 启动/legacy 候选拒旧值矩阵、CLI2/安全位置、样例/schema 无键；pyproject/lock 预期零改、加密 key 认证保留 |
| 4 | 命令语义、默认 shell/输出/期限/取消不重放，保留混合测试（253） | 3.3、6.1、7.3 | commands/sessions/真实 SSH/gateway；旧代清理迁移；认证/TOFU/审计原断言保留；无 TASK-012 偷跑 |
| 5 | Bearer/Origin/Host/错误分层、三审计目的地、继承与原生 reload（254） | 3.2–3.3、4、5、7.1–7.3 | security/protocol 矩阵；三端 started/finished 故障；config/全部 inventory/native 平台适用测试，不以纯轮询取代 |
| 6 | README/公开配置/客户端同步，迁移与中间版本准确、无假 Pi 验证（255） | 3.4、7.3–7.4 | 样例真实 HTTP 和 generated keys 配置校验；文档当前用法无传输；明确 name-command、未完成四工具；产物脚本与归档检查适配；兼容记录如实分层 |

## 9. 实施顺序、风险与偏离

### 9.1 fixer 实施顺序

1. 先按 3.3 建立断言迁移清单，落地保留的命令/审计/旧代测试与新增 stateless/退役负向/拒旧用例；此时不要求测试全绿，也不删混合文件。
2. 配置/模型/错误：实现启动及 legacy 拒旧、删除专用 DTO/Limits/错误码，迁移 operations/audit 的失败码与投影测试；保留 partial 与 `_FIELDS` 迁移键。
3. MCP 与 SSH 边界纵向删除：去传输 dispatch/装配/ports/SSH 方法，整体删 transfer/local_io；切 SDK stateless，保留 runner/原退出所有权。不要同时重构命令池。
4. 完成混合测试移植，删除专用 tests/fixture 参数、残余 import，更新 session 假设；先定向验证，再所有 inventory/native 回归、最后全量。测试由 test-runner 执行，本设计不代执行。
5. 同步 README、公开 config、只读客户端、兼容记录与产物验证 helper/归档检查；构建新包并检查退役模块不存在。交审查时一并给出删除台账、最新测试/构建结果与未验证平台，不提交历史/真实配置变更。

无 UI，不需要 ui-designer。

### 9.2 风险、限制及待确认问题

- 已确认总体设计与本任务分界一致，**无架构偏离、无待用户确认的关键歧义**；若实施发现必须换 SDK、改命令取消模型或替代原生监视才能通过，先停止上报，不自行扩大范围。
- 跨 POST transport session 消失会使旧 SDK GET/DELETE/session 测试失效；必须按实际 SDK 行为迁移，不把合法 GET 强改405、不把未知 session 头强改404。客户端重试策略仍不属于服务端保证。
- 退役后测试数量应下降，不代表可删命令/安全覆盖；尤其不要漏掉 transfer 文件中的并行 exec、operations 中专用失败码承载的通用 finished 失败、audit 中路径承载的秘密脱敏及 inventory 的旧目标归属断言。
- 旧 exec 连接级清理与未来单 ID 局部 force 隔离不同。本任务只保留与验证当前语义，不借迁移 SCP 测试引入半套新会话模型；无未知结果自动重放。
- no session header、业务/协议错误分层和原生 reload 的断言必须来自本分支实际重跑；历史兼容记录和本次只读调研均不构成新运行证据。
- 源码删除不能证明旧 dist 包不存在旧模块；同版本重新构建应使用独立 scratch 输出，并记录对应 commit/工作区状态与 hash。完整隔离安装仍按后续任务/授权执行，不擅自发布版本。

# TASK-006：Windows 集成、目标兼容证据、用户文档与构建实现设计

## 1. 任务概述

依据 `TASKS.md:136–154`，补足 Windows / Python 3.14 下的跨模块证据、交付文档和 0.1.0 产物隔离安装验证。遵循 `ARCHITECTURE.md` §4、§8、§9 以及 TASK-001 至 TASK-005 的既有设计；保持单进程 HTTP MCP、静态配置快照、SessionManager、OperationRunner、JSONL 审计和真实双协议传输架构。

本任务以测试、验证脚本和文档为主要实现；只有新增验证证明现有实现无法满足验收时，才定向修复相应生产文件并增加回归。无新增工具、配置字段、shell 包装/检测、服务、部署或性能目标，无 UI。服务运行基线为 Windows；Linux、Windows 是 SSH **目标**平台，不新增 Linux 服务端交付要求。实际主分支为 master，本设计不操作 Git。

设计需确认：否。真实目标未提供时逐项记录“待实机核验”是验收明确允许的交付方式，不是需求歧义或阻塞。本文仅为实施方案；设计阶段没有执行测试、构建、安装或真实目标连接。

沿用术语：ConfigSnapshot 是单次启动的不可变配置；OperationContext 对应一次工具调用；SessionLease 对应共享 SSH 连接上的一次使用；ToolResult 与 OperationRecord 通过 operation_id 关联。新增“验证记录”仅是交付证据，不能作为应用业务状态或新的运行接口。

## 2. 现状与缺口

以下行号为设计调查时的基线；旧任务设计中的“现状”描述不能代替当前源码。

| 当前依据 | 已具备的能力或证据 | TASK-006 补项 |
| --- | --- | --- |
| `src/ssh_mcp_server/app.py:122–196` | 校验后取得状态锁、审计、会话并运行真实 Uvicorn；finally 按操作/SSH/审计/状态顺序清理 | 复用实际 serve，不另造测试装配；补同时运行 HTTP 与传输后的清理断言 |
| `src/ssh_mcp_server/mcp_server.py:59–106,142–239` | 四工具、严格模型、统一 text/structuredContent、isError，命令/传输共享 runner/sessions | 不改公开接口；文件成功与业务失败必须通过 SDK 客户端真实 HTTP 取证 |
| `tests/conftest.py:36–179,182–270,327–403` | 数值 loopback/fixture 端口许可、真实 AsyncSSH、真实 HTTP fixture，支持两种 marker 同时使用 | 扩展 HTTP fixture 的真实配置路径准备和状态路径保留能力；保持网络许可边界 |
| `tests/test_http_integration.py:37–235,245–317` | 官方客户端、四工具清单、list_nodes、各 HTTP 方法 Token/Origin、错误脱敏、审计失败与基础退出 | 复用现有认证用例；补实际远端副作用前的拒绝证据 |
| `tests/test_ssh_integration.py:455–529` | 原始 exec/EOF/无 PTY、连接复用；已有命令 HTTP→真实隔离 SSH→JSONL | 延伸为四工具组合和文件审计，不把命令链路误报为尚无实现 |
| `tests/test_transfer_integration.py:19–102` | SFTP/SCP 双向、中文空格、二进制哈希、目录/空目录、覆盖、冲突；直接 runner/adapter 调用 | 当前 upload/download 调用未通过 HTTP；补真实 SDK→HTTP 链路 |
| `tests/test_transfer_integration.py:105–181,222–367,371–425` | 缺协议不回退、中断/取消/临时项清理、握手失效；最后一组模拟 Linux 链接元数据 | 不重复建设故障矩阵；注明元数据模拟性质，补必要的 HTTP 错误出口 |
| `tests/test_transfer_integration.py:184–219` | 真正创建本机 Windows junction | 只能证明本地文件检查，不能证明 Windows SSH 目标 reparse 行为 |
| `tests/test_ssh_integration.py:56–229`；`tests/test_known_hosts.py` | 三类 SSH 凭据、TOFU 保存、重启与换钥拒绝、Windows OS 锁/释放 | 全量回归复用；兼容记录区分隔离协议证据与实机证据 |
| `src/ssh_mcp_server/ssh.py:109–164`；`transfer.py:62–105,123–209` | 远端正斜杠；SCP 限定路径字符、原生 scp -f/-t；SFTP 元数据辅助、无自动协议回退 | 实际默认 shell/路径映射仍须按目标记录；不增加 shell 自动选择 |
| `README.md:5–172`；两个根示例 | 已有启动、认证、配置、过滤、TOFU、审计与传输边界 | 整理为完整手册，增加可复制四工具调用、产物安装、故障定位与兼容记录链接，去除阶段性“留待 TASK-006”文案 |
| `pyproject.toml:1–36`；`cli.py:23–32` | 0.1.0、Python >=3.14、uv_build、控制台入口、从发行元数据取版本 | 验证实际 wheel/sdist 元数据、隔离安装及 HTTP，不新增版本常量 |
| `agents/dev_history/TASK-005.md:50–68` | 历史最终独立结果：819 passed、1 个 Windows 不适用 POSIX skip；uv build 成功 | 是前置历史证据，不是本任务新结果；本任务最终代码须重新全量与构建/安装 |

没有现成 `scripts/`、`docs/` 或 `examples/` 验证设施。本任务新增下述最小文件，不引入 CI 平台、容器或测试依赖。现有 pytest 使用同步测试函数加 `asyncio.run()`，继续沿用。

## 3. 实施方案与文件边界

| 文件 | 具体改动 |
| --- | --- |
| `tests/conftest.py` | 保留原默认行为；给 http_service 增加从真实文件经 app.prepare 准备快照和保留配置内运行路径的可选参数；ssh_service 增加可选密码来源回调，见 §4.1。按需提供只含当前测试资源的观测值，不改生产 API |
| `tests/test_gateway_integration.py`（新增） | 同时标记 http_integration、ssh_integration；实现 §4 的四工具、拒绝副作用、脱敏、重启和真实资源清理测试 |
| `tests/test_examples.py`（新增） | 在 tmp_path 中验证根示例的实际解析和凭据/继承语义；检查新增客户端示例不嵌秘密，无默认远端执行 |
| `scripts/verify_artifacts.py`（新增） | 使用已构建的 wheel/sdist，隔离安装、sdist 重建、入口/元数据/HTTP smoke 和机器可读验证记录，见 §6。不安装到项目 .venv，不运行项目全量测试 |
| `examples/http_client.py`（新增） | 官方 SDK 的最小可运行 HTTP 客户端，只默认执行 list_nodes。读取 URL/Token 环境；四工具输入示例放 README，避免运行示例自动产生远端副作用 |
| `docs/compatibility.md`（新增） | 当前 Windows 本地验证环境与命令/结果引用；Linux/Windows 目标逐项矩阵、受控实机操作步骤、未验证项和证据边界，见 §5 |
| `README.md` | 保留已正确的字段和安全边界，补齐 §7 的完整使用路径和示例；链接 compatibility 文档及验证脚本 |
| `config.example.json`、`.env.example` | 仅在说明或示例确有缺口时修改；保留占位值，注明 encoding 按实际目标输出选择，gbk 不是所有 Windows 目标的默认保证 |
| `pyproject.toml` | 可将仍为“configuration foundation”的 description 更新为实际四工具网关描述；保持版本、入口、依赖范围和后端；仅打包验证证实内容缺失时补精确构建配置 |
| `src/ssh_mcp_server/{app,config,mcp_server,ssh,transfer,operations,audit,cli}.py` | 条件性、最小修复清单，不预设必须修改。先有失败用例和原因，再修改直接责任模块，不开展重构或借机升级依赖 |

uv.lock 默认保持不变；没有新运行/测试依赖需求。不修改 PROJECT_RULES、AGENTS、整体设计、前置任务设计和已完成任务内容。

数据流保持：官方 ClientSession → 真实 TCP /mcp → 认证/Origin → 官方 SDK → McpAdapter → OperationRunner / JSONL started → Catalog / CommandService / TransferService → SessionManager → 隔离 SSH exec/SFTP/原生 SCP → 资源清理 → JSONL finished → ToolResult → 官方客户端。

## 4. 跨模块自动化设计

### 4.1 fixture 扩展与隔离

给现有 `http_service()` 增加如下可选测试参数，不改变原 config 用法：

- `config_path: Path | None = None`：出现时与 config 互斥；用 `app.prepare(config_path, env_file, env_file_explicit=True, environ=...)` 真正重新读取 JSON/.env，不用 load helper 重写文件。
- `env_file: Path | None = None`：config_path 模式必需，由测试在 tmp_path 创建；`environ: Mapping[str,str] | None` 默认为现有 environment fixture 的假 Token 映射。需要验证 .env Token 时显式传空映射，避免进程环境覆盖。
- `preserve_runtime_paths: bool = False`：为 true 时不替换 snapshot.logging.path 和 state.known_hosts；重启测试复用同一状态与日志。默认仍使用现有逐运行独立路径，避免影响前置测试。

HTTP 监听继续选取 fixture 预留/登记的数值 127.0.0.1 临时端口。测试不以该替换证明 http.port 热更新；验证重点是实际配置/秘密/规则快照。原 origins 和关闭预算默认行为可沿用。每轮重新 prepare、构建新的 SDK manager/sink/sessions，不能复用关闭后的 manager。

沿用双 marker 已支持的 `_SSHNetworkPolicy`，不得为综合测试放宽到任意 loopback/外部端点。HTTP listener 及 SSH listener 独立登记，监听启动 capability 只在启动必要区间设置；所有退出路径撤销端口许可。保留 HTTP-only、无 marker、async_runtime 的 SSH 拒绝回归，保留 Windows Proactor/ConnectEx 目的端点检查。增加一个双 marker 自检：服务正常可达，同时未登记的 loopback 和外部地址在 AsyncSSH、socket/connect_ex、公开 loop 建连接口被拒绝；禁止实际尝试外网。

SSH fixture 使用其现有 process_factory + chroot SFTPServer + allow_scp。测试命令 handler 只捕获原串并生成受控输出，不启动本机 shell；SCP 由隔离服务处理真实协议。所有密钥临时生成，HOME/USERPROFILE/cwd 指向隔离目录，所有 HTTP client 设置 trust_env=False。读取示例文件必须在 autouse chdir 后使用 conftest.ROOT 定位。

为 G3 给 `ssh_service.running` 增加可选 `password_source: Callable[[], str] | None = None`：validate_password 比较 supplied 与回调当次返回值；省略时继续比较现有 password 字符串。测试用自己的可变字典保存当前假密码，在两轮 MCP 服务之间改 A 为 B，保持同一个 SSH listener/端口/主机 key。回调只影响隔离服务认证，不进入生产装配，不持久化密码；不必重启 SSH fixture 或增加生产凭据刷新接口。

### 4.2 G1：四工具完整链路

`test_four_tools_http_ssh_audit` 参数化 protocol=sftp/scp，SSH auth=password/encrypted_key；加密 key 复用现有 keys/假 passphrase，配置仅启用被测方式。三类 SSH 凭据的完整认证细节沿用现有测试，不必再做乘积扩张。

1. 在 tmp_path 创建含“中文 source”目录、嵌套文件、空目录、包含 NUL 和全部字节值的二进制文件；文件总大小跨越一个传输块；计算 SHA-256。
2. 启动隔离 SSH 与实际 serve。先 SDK initialize、list_tools，断言恰好四工具；list_nodes 覆盖 name/group/tags 组合并且无 SSH 建连。
3. execute_command 发送含首尾空白、多行、中文、一个已知假秘密及一个 redact_patterns 匹配串的原始命令；handler 断言原串、term_type=None、stdin EOF，返回确定的中文 stdout 和独立 stderr。
4. upload 通过 session.call_tool 复制精确目录根；断言空目录、层级、文件数、字节数、protocol；download 到另一个本地绝对目录，逐文件哈希及空目录一致。单文件上传/下载另用明确叶路径，证明不会隐式追加 basename。
5. 通过 HTTP 再次传到已有文件，默认得到 TARGET_EXISTS 且旧字节不变；overwrite=true 使用不同 payload 证明真正替换。目录不设 recursive 得 RECURSIVE_REQUIRED，文件/目录冲突不破坏目标。
6. 核对每个响应的 isError、structuredContent、text JSON 完全一致，operation_id 唯一。工具不接受 host/port/username/凭据覆盖。
7. 读取实际 JsonlAuditSink 文件，逐 operation_id 找到恰好 started/finished；list 节点为 null，其他 node_name 正确，UTC/耗时合法，失败也有终态。传输计数、protocol、partial 与返回一致。
8. 日志不含输出 sentinel、文件 payload sentinel、Token、密码/passphrase、私钥内容、原始诊断；命令/路径投影已脱敏，handler 仍收到原命令。真实命令输出允许包含主动返回的秘密，不对 ToolResult.data.stdout 作错误的全量“零秘密”断言。

SCP 参数组复用现有证据手法：禁止客户端 `SFTPClientFile.read/write` 承载 payload，真实上传下载仍成功；观测原生 scp -f/-t 启动，禁止 -r。SFTP 组禁止 lease.open_scp，避免两种协议静默混用。仅观测/断言适配器行为，不替换实际数据传输或 operation runner。

### 4.3 G2：认证、公开错误和脱敏

`test_denied_requests_have_no_remote_effects`：实际 SSH 服务在线但尚未建连；在现有真实 HTTP 认证矩阵之外，补一组有实际 upload/execute 参数的原始 HTTP tools/call 请求，错误/缺失 Token 返回 401，合法 Token+非法 Origin 返回 403；SSH connections/命令计数/目标目录保持未变化，审计仅固定 security 事件，没有请求正文。随后同一服务的授权 SDK 调用成功。

`test_remote_failure_is_safe_over_http`：用现有 fixture 的错误 SSH 密码取得 SSH_AUTH_FAILED；用缺 SFTP 子系统场景分别调用 upload/download，取得 PROTOCOL_UNAVAILABLE。结果、JSONL、捕获 stderr 不含受控 username、假凭据、私钥路径或原始错误诊断。连接 host/port 在公开结果中检查字段和诊断结构，避免对整个 JSON 搜索短数字端口导致误报。需要诊断 sentinel 的错误注入应放在适配器异常边界，其他 HTTP/SSH 路径保持真实；明确这是故障注入，不称为某种目标兼容实测。

既有 `test_session_never_replaces_token_for_each_protocol_request`、Origin 矩阵、配置失败不监听、审计 started/finished 故障用例继续随全量运行，不为本任务机械复制一套。

### 4.4 G3：配置快照与重启加载

`test_restart_loads_json_env_and_rules` 使用真实 config_path/.env、保留同一 known_hosts 和日志：

1. .env 设置 Token A 与 SSH 密码变量 A；配置节点标签/description A，blacklist 拒绝一个确定命令。启动前 prepare 后通过 HTTP 证明旧目录、Token、过滤行为；执行一个允许命令建立并持久化 TOFU。
2. 原地改 JSON 的公开元数据/过滤规则，改 .env 为 Token B、密码 B，但保持服务运行；再次查询和调用仍用 A 的快照，Token B 返回 401，新标签和新规则尚不生效。可使用另一个尚未建立连接的同端点节点证明旧 SSH 密码快照仍被使用；不通过强制重连已有命令来制造自动重试。
3. 关闭 SDK 客户端与服务，证明旧状态锁释放。隔离 SSH 的密码验证从 A 改为 B（测试控制，不改目标 OS）；重新运行必须通过 app.prepare 再读同路径。
4. 新服务只接受 Token B；A 返回 401；列表元数据/过滤为 B；新 SSH 认证接受 B，同一主机公钥 pin 保留且可用。日志按 operation_id 区分两轮，服务启动事件出现两次，任何 Token/密码均已脱敏。

可将 SSH 密码变化拆为独立小用例以保持主测试清楚，但不能只手工 dataclasses.replace 快照就声称已验证配置重启读取。首轮在线编辑是“不热加载”的证据，第二轮重新 prepare 才是重启加载证据。

### 4.5 G4：实际资源清理

`test_gateway_shutdown_releases_real_resources`：完成一次命令及传输以确保 SSH/SFTP/SCP 资源真正创建，再启动一个由 Event 控制的长 exec，通过 server.should_exit 走正常应用 shutdown；在进入取消路径前等待 handler 明确收到调用。以可观测屏障和 wait_for 控制完成，不用固定 sleep 猜测。

验证 runner 无活动调用；SessionManager 无 leases/handles/acquirers/flight/待清理 tasks，reaper 已结束；隔离服务已接受连接 wait_closed 完成；HTTP listener 关闭且端口可以重新 bind；日志 sink 不可用且 Windows 下日志可 rename；同一路径新的 HostKeyStore 可以 start/aclose。只检查属于该服务的任务，不能把 pytest/HTTP SDK 自己尚在关闭的任务当泄漏。临时传输项检查沿用既有测试，成功链路下应无 .ssh-mcp-*。

关停时客户端未必收到完整工具结果，不断言“连接关闭必返回某个 HTTP 业务码”；通过实际审计 finished、runner 终结和资源归还证明清理。退出后关闭 client/context，等待其任务结束。新增场景对真实可取消 AsyncSSH 给出有限测试超时，但不增加产品硬实时或远端进程死亡承诺。

## 5. 兼容性记录和实机验证方案

### 5.1 记录格式与证据边界

`docs/compatibility.md` 分三部分：Windows 本地运行基线、隔离自动化证据、真实目标矩阵。每次执行记录日期/代码提交、Windows 与 Python/uv/锁定依赖版本、命令、exit code、通过/失败/skip 数和原因、原始日志/JUnit 路径或受控证据编号。历史 819 passed 只作基线；实施后的数字从本次独立报告填写。

目标每条记录至少有：平台、目标测试别名、实际 OS/SSH 服务版本、管理员确认的默认 shell/版本与输出编码、SFTP/SCP 路径表示及 scp 前提、测试项、输入概述、预期、实际结果、证据编号、限制。使用测试别名隐藏真实 endpoint/username；生产秘密、完整配置、原始敏感输出不入 Git。原始受控证据放 scratch/授权的本地忽略目录，公开文档只写脱敏结论。

以下矩阵在初始实现中必须逐行出现；没有已授权真实目标时，Linux 和 Windows 两列的**每一个单元格**写“待实机核验：未提供真实目标”。不能只在页首笼统备注后留空、填写“通过”或用平台名标记模拟服务。已运行失败写“失败”并列具体限制，缺能力/权限写“待实机核验：原因”，不得改成已通过。

| 实机项目 | Linux 目标 | Windows 目标 | 必需证据 |
| --- | --- | --- | --- |
| 默认 shell 的基本命令、退出 0/非零与 stderr | 待实机核验 | 待实机核验 | 原始 command、无 PTY/EOF 前提、退出码/双流 |
| 多行原串命令 | 待实机核验 | 待实机核验 | shell 已确认的语法、预期行与实际行 |
| 中文输出与配置 encoding | 待实机核验 | 待实机核验 | 期望中文、实际文本/编码配置 |
| SFTP 中文/空格路径双向单文件 | 待实机核验 | 待实机核验 | 目标路径表示、精确叶路径、双向结果 |
| SCP 中文/空格路径双向单文件 | 待实机核验 | 待实机核验 | 原生 scp 可用、SFTP 元数据可用、shell 路径表达 |
| SFTP 二进制双向 | 待实机核验 | 待实机核验 | 文件大小和源/往返 SHA-256 |
| SCP 二进制双向 | 待实机核验 | 待实机核验 | 文件大小和源/往返 SHA-256 |
| SFTP 递归目录、空目录与 recursive=false | 待实机核验 | 待实机核验 | 精确目标根、树/哈希、无递归拒绝 |
| SCP 递归目录、空目录与 recursive=false | 待实机核验 | 待实机核验 | 逐文件 SCP、树/哈希、无递归拒绝 |
| SFTP 覆盖拒绝/显式替换/目录合并/类型冲突 | 待实机核验 | 待实机核验 | 旧内容保留、新内容哈希、错误码 |
| SCP 覆盖拒绝/显式替换/目录合并/类型冲突 | 待实机核验 | 待实机核验 | 同上及服务器无覆盖/替换能力 |
| SFTP 源根/嵌套链接、目标根/父/叶链接 | 待实机核验 | 待实机核验 | skipped_links、PATH_TYPE_CONFLICT、未跟随 |
| SCP 源根/嵌套链接、目标根/父/叶链接 | 待实机核验 | 待实机核验 | 元数据检查及未跟随，Windows 见下述限制 |
| TOFU 首次保存、服务重启后同 key 成功 | 待实机核验 | 待实机核验 | 持久 pin、同一配置端点与重启结果 |
| 同端点主机 key 变化拒绝及核验后恢复 | 待实机核验 | 待实机核验 | HOST_KEY_CHANGED、旧 pin 不变、受控恢复记录 |

Windows 本机 junction 与模拟 Linux lstat 的已有结果写在“隔离自动化证据”部分，不能填入以上实机通过栏。SFTP v3 不保证暴露所有远端 Windows reparse 信息；实机应区分普通 symlink 与 junction/reparse 的返回属性和行为，无法识别的类型明确记录限制，不声称所有远端 reparse 均受保护。

### 5.2 可执行的实机步骤

无真实目标时只交付此清单，不自动寻找目标、使用本机已有 SSH 配置或尝试连接参考项目中的服务器。

1. 由管理员提供已授权、可写入/清理的专用测试目标与目录，确认默认 shell、scp 可执行与 SFTP 子系统。每次生成唯一测试根，所有写入限于其中。命令不由 os_type 自动推导；按管理员确认的 shell 采用相应语法，例如 POSIX printf、cmd echo、PowerShell Write-Output，并分别注明是哪一种。绝不把外部显式 shell 包装当默认 shell 验证。
2. Windows 服务以真实配置和假/专用测试凭据启动，通过 README 官方客户端执行四工具。命令测试先基本命令，再退出非零/双流、多行、中文；捕获预期与实际，encoding 不正确则修正节点 encoding 后重启重测并记录。
3. 同一套本机二进制/目录 fixture 对两协议分别上传、下载、计算哈希；测试中文/空格路径，普通目标覆盖、目录合并、类型冲突和链接。路径由目标管理员确认；Windows 的 `C:/...`、`/C:/...` 或相对路径并非通用等价写法，按服务器实际映射记录，不在文档保证未经实测的形式。
4. 链接由管理员在专用根内创建；无权限则逐项标待核验，不能拿普通目录替代。源链接测试验证根与嵌套跳过；目标根/父/叶验证拒绝且链接目标内容不变。
5. 换钥只对可重建的专用 SSH 实例实施，保持配置 host/port 不变，服务断开/重启迫使新握手；第一次信任 K1，再切换 K2，验证 HOST_KEY_CHANGED 与旧 pin 未更新。不得要求修改生产主机 key；没有可换钥实例时该行待核验。恢复步骤为停服务、独立核验身份、备份状态并仅删除对应 pin、重启重新 TOFU。
6. 清理测试专属远端根及本地下载目录，保留脱敏结果。报告无法清理的部分与人工处理项，不删除目标非测试文件或整体用户 known_hosts。

## 6. 构建和隔离产物验证

### 6.1 运行顺序与脚本契约

后续由 test-runner 在 Windows 执行；本设计不执行。先锁定依赖和全量测试，再构建，最后验证产物。例：

```powershell
uv sync --locked --python 3.14
uv lock --check --python 3.14
uv run --locked python -m pytest -q -rs -o junit_family=xunit1 --junitxml="$env:PI_SCRATCH_DIR\task006-tests.xml"
uv run --locked ssh-mcp-server --version
uv build
uv run --locked python scripts/verify_artifacts.py --wheel .\dist\ssh_mcp_server-0.1.0-py3-none-any.whl --sdist .\dist\ssh_mcp_server-0.1.0.tar.gz --output-dir "$env:PI_SCRATCH_DIR\task006-artifacts"
```

`--wheel/--sdist` 必填，要求对应本次 build；`--output-dir` 必填且在源码树之外，脚本在其下建立唯一 run 子目录，拒绝复用/覆盖已有运行目录。uv 可执行通过调用时解析的绝对路径使用；Python 为当前 `sys.executable`，先断言 Windows 和 3.14.x。整个脚本只访问传入产物/仓库锁文件与自己的输出目录，不读取真实 config/.env/SSH 用户文件。脚本使用 subprocess 参数数组、明确 cwd/env/timeout，不调用 shell，不打印凭据。成功退出 0，任一验证失败非零并写失败阶段；不因前一阶段失败继续生成“通过”摘要。

脚本负责验证，不负责版本发布、签名、tag、push、部署或自动修复依赖。构建过程可能访问包索引下载依赖/后端，必须明确记录；HTTP smoke 本身只有数值 loopback，空 groups 不连接任何 SSH 目标。

### 6.2 隔离安装步骤

1. 记录源提交、Python/uv 版本、uv.lock SHA-256、两个输入产物绝对路径/大小/SHA-256；读取 wheel METADATA/entry_points、sdist PKG-INFO/pyproject。要求发行名归一化为 ssh-mcp-server、Version=0.1.0、Requires-Python >=3.14、控制台映射正确。检查归档不存在真实 .env/config.json、secrets、runtime、私钥/日志等；不要误拒绝文档中的占位字符串或 `.env.example`。
2. 运行 `uv export --locked --no-dev --no-emit-project --format requirements-txt --output-file <run>/runtime-requirements.txt` 导出锁定运行依赖。导出命令 cwd 为仓库，仅此步骤依赖项目；保留 hashes/markers，不手写第二份版本约束。
3. `uv venv --python <当前3.14解释器> <run>/wheel-env`，再用 `uv pip sync --python <env>/Scripts/python.exe <runtime-requirements>` 安装锁定运行依赖；随后 `uv pip install --python <env-python> --no-deps <绝对wheel>`。不能 editable install，也不能只在项目 .venv import 测试。
4. 检查 sdist 成员均在唯一顶层目录内，不含绝对路径、.. 或越界链接；安全解压到 <run>/sdist-source。以解压源码为 cwd，`uv build --wheel --out-dir <run>/sdist-wheel` 重建（使用当前 3.14 和既有 uv_build 要求）；检查重建 wheel 的同样元数据。此步骤证明 sdist 可以独立重建，不能用原 wheel 代替它。
5. 另建 `<run>/sdist-env`，同步同一锁定运行依赖，然后 --no-deps 安装从 sdist 重建的 wheel；两环境互不共享 site-packages，不继承系统包。不要求两次 wheel 的压缩字节哈希一致，只要求版本/接口/安装与 smoke 正确。
6. 两环境分别执行下面的入口、来源和 HTTP smoke。所有子进程 cwd 使用 run 内空工作目录，移除 PYTHONPATH/PYTHONHOME/VIRTUAL_ENV、真实 SSH/服务秘密及 UV 项目环境覆盖；仅按需保留 SYSTEMROOT、系统 PATH、TEMP/TMP 等基础系统变量，HOME/USERPROFILE 指向隔离目录，PYTHONUTF8=1。不要把 PATH 整体清空导致 Windows 运行时失效。

若当前锁定 uv 的参数形式不同，由 fixer 只读核对本地 `uv <command> --help` 后采用等价命令，并在脚本/README 同步；不升级 uv/依赖来回避问题。uv export 不锁定构建后端补丁版本，记录实际安装的后端；本方案目标是锁定运行依赖、可重复步骤和可追溯产物，不承诺离线或逐字节可重现构建。

### 6.3 每个安装环境的 smoke

- 使用绝对 `<env>/Scripts/ssh-mcp-server.exe --help/--version`，要求退出 0、版本精确 0.1.0；无配置和 Token 时仍可帮助/版本。实际 console executable 必须被执行，不能只检查 pyproject 声明。
- `<env-python> -I` 执行隔离校验 helper：importlib.metadata.version=0.1.0；包 `__file__` 和 distribution 根路径都位于本 env 的 site-packages，确认无指向仓库 src 的 editable .pth。`-I` 去除用户 site/环境注入，不给 sys.path 插入仓库。
- helper 源码从验证脚本写入 run 临时目录，启动时用 -I 明确脚本路径，只导入安装包和已安装依赖，不导入 tests/conftest。生成 `groups: []`、loopback 临时 HTTP 端口、隔离 JSONL/state 绝对路径及临时 Token。启动安装包的实际 app.prepare/serve；仅为观测启动/停止可使用现有 `_Server.startup` 事件与 should_exit，手法与现有 fixture 一致，不能替换业务 runner/adapter/SSH。
- 官方 ClientSession 经真实 TCP initialize（serverInfo.version=0.1.0）、list_tools（恰好四个）、call_tool(list_nodes)（空列表成功、text/structuredContent 一致）和 ping；用不带 Token 的请求确认 401。不提供健康或停止 HTTP 新端点，不用 ASGI in-memory transport。
- finally 正常关闭 SDK client，再 should_exit 并 await serve，检查端口能重新 bind、JSONL started/finished、状态锁可重新获取。helper 超时后父脚本才终止其子进程并标记验证失败，不能以强杀当正常清理成功。这里 HTTP 服务在 helper 内受控运行，console 入口另行执行帮助/版本，避免依赖 Windows 控制台 Ctrl+Break 可用性。

结果写 `<run>/result.json`：每阶段命令（不含 Token）、cwd、exit code、起止时间、日志相对路径；环境和包来源；输入与重建产物 metadata/hash；两环境入口/版本/HTTP/清理布尔结论；失败时明确阶段。原始 stdout/stderr、依赖导出和 JUnit 留在 scratch，不提交。脚本清理自己创建的临时凭据/工作目录和子进程，保留非秘密证据；可保留安装环境供复核，但不可留下运行中的服务。

## 7. 用户文档和示例

README 按实际实现整理，保留已有准确技术细节；用户应能从干净 Windows + uv/Python 3.14 按文档完成以下过程：

1. 从源码 `uv sync --locked --python 3.14` 启动；另给 wheel 安装的独立 venv/`uv pip install --python ... <wheel>` 和绝对 console 入口命令。不要求安装者拥有仓库或源码 .venv。说明 sdist 会构建、需要可用构建依赖。
2. 复制配置/.env 示例、替换占位私钥/秘密；提供最小 `{"groups":[]}` 接入 smoke。解释 Token 为全部 Node 权限、进程环境覆盖 .env、--config/--env-file 路径锚点及无热加载。
3. 展示两个组、组内 defaults、跨组不继承、列表替换、显式 null 清除私钥/passphrase 后改密码、value/env 两种来源；encoding 为目标实际输出编码，os_type 仅元数据。
4. 官方 SDK 的 HTTP/Bearer 初始化，URL `/mcp`，Origin 精确匹配；给 examples/http_client.py 的环境变量/运行命令，默认只查询目录；不增加应用客户端 CLI。
5. 四工具并列参数表与可复制 JSON：list_nodes 精确筛选/ALL；execute_command 原始字符串和多行；upload/download Windows `C:\\...` 或 UNC 的 JSON 转义、同机路径含义、两协议和 recursive/overwrite。示例明确目录是精确根、不追加 basename、父目录前提、空目录和部分完成。shell 命令按已确认目标区分，不提供保证所有 shell 通用的一条命令。
6. 单 Token/无连接覆盖、统一信封/isError/operation_id、常见错误码、command stdout/stderr 可能包含敏感内容，工具错误固定脱敏；过滤 search/fullmatch、空规则语义、非沙箱；超时不重试、通道关闭不证明进程终止。
7. SFTP 子系统与原生 SCP + SFTP 元数据的双重前提、无回退；远端正斜杠、SCP 字符限制、Windows 路径映射待实机结论；本地 reparse 跳过/目标拒绝和远端 v3 属性限制。目录失败不回滚、覆盖旧内容不可恢复与发布确认不确定边界。
8. 首次 TOFU 风险、服务独占 JSON pin 格式、状态锁不是 OpenSSH known_hosts；安全轮换恢复的具体步骤，禁止删除 .lock 强解锁。凭据、配置和状态变化需停服/重启。
9. JSONL started/finished、脱敏规则、未知秘密边界、不记录输出/payload；AUDIT_UNAVAILABLE 与 audit_warning 的恢复方式及不重放。列最小故障定位表：无 Token、配置/密钥错误、401/403、SSH_AUTH_FAILED、HOST_KEY_CHANGED、PROTOCOL_UNAVAILABLE、路径/覆盖、日志不可写。
10. 全量测试/uv build/产物验证命令、输出路径、平台 skip 解释；链接 docs/compatibility.md，明确当前实机通过/失败/待核验范围。移除“最终四工具综合验证留后续任务”等过期措辞，不把未知兼容项删除。

`test_examples.py` 在 tmp_path 复制根 JSON；创建示例相对路径处的新生成加密 key，用明确测试假值满足所有 env 引用，验证加载、tags=[]、私钥/passphrase=null 和分组不串值。禁止修改仓库示例为真实 key/密码。原始 `.env.example` 和 JSON 中凭据只能是 REPLACE_ME/EXAMPLE 类占位或变量名；测试不得依赖用户环境。客户端示例不硬编码 Token，不自动执行命令/上传/下载；用真实空目录服务复用验证其 SDK 调用路径即可，不为文案编写大量镜像测试。

## 8. 数据模型和接口变化

无配置/DTO/状态文件/日志格式迁移；四工具输入、ToolResult、错误码和 host key v1 JSON 保持现状。新增接口仅是 §4.1 测试 fixture 参数、§6.1 验证脚本参数和示例客户端的环境输入（`SSH_MCP_URL` 可省略默认 loopback URL；`SSH_MCP_BEARER_TOKEN` 必需）。示例环境只属于示例脚本，不扩展服务配置接口。

兼容证据采用 Markdown；产物验证 result.json 是脚本输出，非服务 API，字段由 §6.3 固定。不将临时 Token/环境全量快照写入其中。所有开发注释、类型标注和文件风格沿用现有 PEP8/简洁用途说明。

## 9. 测试点与验收标准映射

| TASK-006 验收 | 实施设计和具体证据 | 通过/交付判定 |
| --- | --- | --- |
| 1. Windows 全量；真实 HTTP 四工具、认证、脱敏、配置重启、清理 | §4 G1–G4，tests/test_gateway_integration.py；既有 test_http_integration/test_ssh_integration/test_transfer_integration/test_lifecycle 全量；§6 的 Windows JUnit/日志 | 当前代码 Windows Python 3.14 全量 0 failure/error；仅真实平台不适用项可 skip 并注明；新增四工具/重启/清理必执行，不能用 skip 掩盖失败 |
| 2. Linux 与 Windows 的默认 shell、多行中文、双协议路径/二进制/目录/覆盖/链接/换钥 | §5 两平台逐项矩阵和受控步骤，docs/compatibility.md；自动化结果单列来源 | 每格有实测结论和证据，或按验收 3 明确待实机核验；不得用单目标/单协议通过填另一格 |
| 3. 隔离与替身可用；无真实目标明确列待核验，不增加压测 | §4.1 网络 guard、临时凭据；§5.1 区分本机 junction、模拟元数据、隔离协议、真实目标 | 无生产连接；无真实目标时上述全部对应格写完整待核验原因，不构成任务阻塞，不宣称实机兼容通过 |
| 4. 完整 uv/Python3.14、HTTP/Bearer 用户文档及所列边界 | §7 README/客户端示例、§5 实机步骤、test_examples.py | 源码和产物两条启动路径明确，四工具输入可复制；继承/秘密/过滤/路径/覆盖/协议/TOFU/日志/远端进程边界全部可定位 |
| 5. 无秘密示例；uv build 0.1.0 wheel/sdist；隔离入口/版本/HTTP | §6 verify_artifacts.py、§7 示例检查 | 本次产物元数据/归档合格；wheel 与 sdist 重建安装两环境均在源码树外正常 import、入口版本和真实 HTTP smoke，result.json 各阶段成功 |

最终验证以最后一次影响源码/依赖/示例/脚本改动后的独立运行结果为准；前置任务构建成功不代替本次产物验收。文档填入的统计必须和实际报告一致；测试失败、未执行、平台不适用、待实机核验分别记录，不混为“通过”。

## 10. 决策、风险与实施顺序

### 决策记录

- **保留架构，集中补证据**：背景是五个前置任务已交付核心模块；备选为重新装配测试网关或改生产架构。选择复用 app.serve、现有 fixture 和官方客户端。成本是测试需要有限观测内部生命周期，但可直接验证真实交付路径；内部观测不变为产品 API。
- **完整文件 HTTP 链路与既有细粒度测试配合**：背景是命令完整链路已有、文件仅直接调用；备选为全量重复所有组合。选择新增少量双协议/凭据集成和重启/清理测试，旧细粒度矩阵全量回归。成本是证据需明确交叉引用，不能只报新增测试数。
- **实机结论逐项记录**：背景是缺真实目标且验收明确允许；备选为阻塞设计或把 AsyncSSH 称为 Linux/Windows 实机。选择自动化和平台实测分栏，没有目标逐格待核验。成本是无法在本任务凭隔离服务确认真实默认 shell、路径和 reparse 兼容性。
- **双安装环境验证 wheel 和 sdist**：背景是项目 editable 可运行不证明打包完整；备选为只检查归档元数据、只安装 wheel。选择锁文件导出运行依赖、两个新 venv、sdist 独立重建和安装包真实 HTTP。成本是额外安装/下载与构建时间，但无需新依赖或平台；不承诺离线/位级可重现。
- **安装后 HTTP helper 受控停止**：背景是 Windows 自动化未必有控制台可发送 Ctrl+Break；备选为强杀 console 进程并宣称清理成功。选择实际 console 的 help/version 加安装包真实生命周期 helper 的 HTTP/正常停止。成本是完整 CLI 持续服务启动依赖现有 CLI/生命周期测试共同证明，证据中明确两者职责。

### 风险与偏离

无整体设计偏离，无需用户设计确认，无需 ui-designer。没有真实目标是明确允许的证据限制。实际 OpenSSH 默认 shell、路径映射、SCP 支持与 Windows reparse 元数据不能从本机 AsyncSSH 推断；不得为消除待核验状态而引入 shell 包装、协议回退或放松主机 key 检查。

全局传输锁、逐文件 SCP、覆盖提交能力不足失败、目录部分完成及关停不保证远端进程退出继续遵守原约定。新测试若触发现有缺陷，仅修复直接违约行为并回归；若确实需要改变产品契约/整体设计，则向主 agent 报告该具体偏离，不能自行扩展任务。

### 实施顺序

1. fixer 扩展 fixture、新增 G1–G4 与隔离自检；优先填 HTTP 文件链路和配置重启的实际缺口。
2. fixer 增加产物验证脚本和最小客户端示例，补示例解析测试；按失败证据定向修复必要问题。
3. fixer 完成 README 和 compatibility 文档；没有授权真实目标时逐项填待实机核验，不主动连接或请求本任务设计确认。
4. test-runner 执行 Windows 锁定环境、全量测试、uv build、双产物隔离验证，保存当前证据；若获得授权真实测试目标，再按 §5 独立补实机结论。
5. 核对五条验收和所有 skip/待核验边界，完成既有审查与验收流程。本设计不提交 Git，也不预先声明任何新验证通过。

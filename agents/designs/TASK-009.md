# TASK-009：操作审计支持控制台输出

## 1. 任务概述

按 `TASKS.md:197–215` 的五项验收，实现启动期固定的 `logging.destination = file | console | both`，缺省仍为 `file`。遵循 `ARCHITECTURE.md` §8.6、§13.2 与 ADR-09：统一安全事件内容、全部选中目的地参与门禁，失败不降级、不重放。

领域概念：**AuditRecord** 是现有三种固定事件；**Redactor** 处理已知秘密和配置正则；**AuditSink** 是统一串行化、投递和健康状态边界；**Destination** 仅表示文件或 stdout 的写入动作。OperationRunner 只依赖 AuditSink，不判断模式。

无 UI，无需 ui-designer 或设计确认。本设计不改整体架构、不引入依赖、不涉及 TASK-010 的配置拆分、监视器、generation 或动态秘密更新。本会话未提供可加载的 domain-modeling skill，按角色的无 skill 备用要求记录领域概念与 ADR。

## 2. 现状与依据

| 现有位置 | 当前行为与本任务影响 |
| --- | --- |
| `src/ssh_mcp_server/audit.py:17–65,68–186` | JsonlAuditSink 已包含输入白名单、Redactor、序列化、async/thread 双锁、轮转和永久熔断；append 取消后仍等待真实线程完成，finished 可在熔断后尽力写入。保留这些单一责任入口，拆出目的地写入方法。 |
| `src/ssh_mcp_server/models.py:58–65,328–367` | LoggingConfig 无模式；三种事件 dataclass 已固定字段。无需增加事件类型或公开 DTO。 |
| `src/ssh_mcp_server/config.py:211–217,360–373,400–428,488–494` | 日志字段严格校验，路径相对 JSON 目录；known_secrets 收集 Token/password/passphrase，尚未纳入私钥路径、文本。需补上私钥相关脱敏证据所需的启动期字面量。 |
| `src/ssh_mcp_server/operations.py:90–175,177–193` | started 写完才 invoke；finished 失败保留 outcome、audit_warning；取消和 shutdown 等待清理与审计。保持业务流程，修复 stderr 告警自身异常可能覆盖真实结果的问题。 |
| `src/ssh_mcp_server/app.py:100–119,122–196` | 状态锁先于日志；service_started 成功后才构造 HTTP；退出顺序 HTTP→runner→sessions→sink→state。纯 console 应跳过日志文件与状态文件碰撞检查。 |
| `src/ssh_mcp_server/mcp_server.py:289–325,378` | 安全拒绝写固定事件，失败仍返回 401/403；固定告警不能因 stderr 也关闭而改变响应。 |
| `src/ssh_mcp_server/errors.py:72–105`、`cli.py:35–73` | 配置错误位置白名单需加入 destination；CLI 不需要增加覆盖配置的参数，帮助和运行说明指出配置入口即可。 |
| `tests/test_audit.py:26–233`、`test_operations.py:27–179` | 已测文件轮转、并发行、短写/flush、取消、熔断与真实结果；保留默认模式的测试及现有构造方式。 |
| `tests/test_lifecycle.py:43–110,215–359`、`tests/conftest.py:328–411` | 已有启动前失败、逆序清理、真实 HTTP 及 shutdown fixture；扩展实际 sink 的 console/both 场景，不把 file 专用 path 断言套在 console 上。 |
| `tests/test_gateway_integration.py:21–120`、`test_http_integration.py:279–375` | 已有四工具真实回环链路、秘密/输出隔离及孤立 surrogate 的日志回归，可扩展目的地矩阵。 |

环境只读调查：当前分支 `task/TASK-009`；已有 `TASKS.md` 修改和新增 `agents/dev_history/TASK-009.md`，是进入设计阶段的既有改动，本次保留。Windows 项目 `.venv` 为 Python 3.14.8，已安装 mcp 1.30.0、uvicorn 0.54.0、anyio 4.16.0、pydantic 2.14.2、pytest 9.2.0，并存在 uv.lock。WSL 命令存在但 `wsl --list --quiet` 退出 1，Docker 命令不可用；**没有已确认可运行的 Linux 环境，也没有实际终端测试结果**。未读取环境变量值、用户 SSH 配置、生产凭据或外部目标。

## 3. 文件与实现顺序

| 文件 | 实施内容 |
| --- | --- |
| `src/ssh_mcp_server/models.py` | 在 LoggingConfig 末尾加 `destination: Literal["file", "console", "both"] = "file"`，保留已有四参数构造兼容性。 |
| `src/ssh_mcp_server/config.py` | LoggingInput 加相同 Literal 缺省字段；构造 LoggingConfig 时显式传 destination；console 的未使用日志路径用 `resolve_path(..., follow_symlinks=False)` 只做语法校验与基准拼接，避免路径解析访问文件系统；按 §4 补充秘密集合。 |
| `src/ssh_mcp_server/errors.py` | `_FIELDS` 加 destination；增加小型 `safe_diagnostic(text: str) -> None`，仅供经过限制的启动诊断和代码固定告警使用，write/flush stderr 异常均不外传、不递归报警。 |
| `src/ssh_mcp_server/audit.py` | 保留 JsonlAuditSink 名称和现有四个位置参数，新增仅关键字 destination、可注入 console_stream；它成为所有 JSONL 模式的协调器。提取 `_serialize`、`_write_file`、`_write_console`，保留 `_sanitize`、`_rotate` 与默认 file 属性/测试入口。 |
| `src/ssh_mcp_server/ports.py` | 只更新 AuditSink 的投递保证/关闭注释，接口方法保持不变。 |
| `src/ssh_mcp_server/app.py` | 向 sink 传模式；在 _safe_logging 作用域内绑定 stdout；只有 file/both 执行日志路径碰撞检查。安全日志 handler 使用 safe_diagnostic，生命周期顺序不变。 |
| `src/ssh_mcp_server/operations.py`、`mcp_server.py`、`cli.py` | 将固定 stderr 输出改用 safe_diagnostic，包括 finished 告警、清理告警、安全拒绝和 HTTP 错误告警；保留所有响应、结果和退出码。CLI help 简述由 logging.destination 选择审计目的地，不新增 CLI 开关。 |
| `config.example.json`、`README.md` | 示例显式写 file；列出三模式、缺省兼容、stdout/stderr、UTF-8 启动方式、轮转适用范围及 §6 的投递/退出限制。 |
| `docs/compatibility.md` | 为本任务单独记录平台、终端/管道种类、命令与新证据；Linux/交互终端未执行时明确待验证，不重写历史结论。 |
| `tests/test_config_input.py`、`test_config_resolution.py`、`test_cli.py` | 配置兼容/严格校验/安全错误位置、模式装配和帮助说明。 |
| `tests/test_audit.py`、`test_operations.py`、`test_lifecycle.py`、`test_http_security.py`、`test_http_integration.py`、`test_gateway_integration.py` | 按 §7 扩展默认回归、模式矩阵、实际输出与门禁证据。 |
| 新增 `tests/test_audit_console.py`、`tests/test_audit_console_process.py` | 分别放可控流故障测试和真实子进程管道/终端测试；不新增测试依赖。必要时只为这些测试扩展 conftest 的隔离子进程环境/辅助函数，不放宽现有 network guard。 |

先完成配置与统一序列化，再实现两个写入方法与错误状态，接入启动/诊断边界，最后补集成和真实系统测试及文档。不要为本任务建立插件注册器、子进程日志服务或另一个审计队列。

## 4. 数据模型与接口

### 4.1 配置和迁移

```json
"logging": {
  "destination": "file",
  "path": "./runtime/operations.jsonl",
  "max_bytes": 10485760,
  "backup_count": 5,
  "redact_patterns": []
}
```

`logging` 省略、空对象或旧对象均保持 file。destination 大小写敏感；null、空串、未知值、数字、bool、数组/对象均由严格 Pydantic 拒绝，错误仅显示 `logging.destination` 和固定类别。原 path/max_bytes/backup_count 的类型、默认值、正值约束与相对路径规则继续有效，console 下也校验声明值；但不检查审计文件可写性、不 mkdir/open/stat/rotate 该文件，也不因其与 state/lock/backup 同名拒绝服务。known_hosts 与其锁仍是必需的独立资源，console 不意味着服务完全不创建状态文件。

无存量日志迁移，无版本/依赖变更；目的地与正则均重启生效。

### 4.2 AuditSink 和构造兼容

保留 ports.AuditSink 的 `available`、`append(record)`、`aclose()`；更新注释为“所选输出接受并 flush”，避免把它描述为磁盘 durable。具体 JsonlAuditSink 仍提供 `start()`：校验选择的输出并投递一次 service_started。

保留构造 `JsonlAuditSink(path, max_bytes, backup_count, redactor)`；新增 `*, destination="file", console_stream=...`。用私有 sentinel 区分“未传 stream，捕获此时 sys.stdout”和“显式传 None，stdout 不可用”；只在包含 console 时读取/使用 stdout，file 不依赖 stdout。绑定的流生命周期内不替换，不使用 `sys.__stdout__` 绕过重定向，不关闭/reconfigure/detach 全局 stdout，不新建 TextIOWrapper 持有其 fd。

所有异常统一为无原始消息的 AuditUnavailable；invalid record、序列化、编码、write、flush、file close/rotate 故障都使 sink 熔断。追加失败不会返回投递成功状态。

### 4.3 白名单和已知秘密

保留三种精确 record 类型、事件集合及 `_INPUT_KEYS`。把 asdict 的隐含字段集合改成显式顶层字段构造/允许列表，覆盖现有 OperationRecord 的全部字段；ServiceRecord 仅 event/recorded_at，SecurityRecord 仅 event/recorded_at。拒绝 dict、子类、未知 inputs 和非法值；不接受 stdout/stderr、文件内容、配置对象或异常。

继续按当前方式脱敏 inputs 与 node_name/tool/operation，其他字符串字段按现有可信生成值或固定类别限定，不将异常消息放入 error_code。所有输出仅接收这一份安全投影。

在 config 启动解析中补充：`_explicit` 将非空 private_key 原始路径字符串也纳入 secrets（包括被覆盖的声明）；成功解析的每个 node 将 `str(private_key)`、`as_posix()` 加入 secrets；从已有 private_key_bytes 收集可严格 UTF-8 解码的完整私钥文本及非空的非头尾正文行，兼容 CRLF/LF 文本，复用现有读取结果，不再读盘。完整字符串优先、marker 不重复替换的 Redactor 行为不变。二进制密钥不尝试任意编码猜测，其 bytes/模型永远不进入记录。测试使用临时生成的私钥，不能提交真实密钥或完整私钥测试日志。

这是静态启动期秘密集合的必要补齐；不设计 TASK-010 的旧秘密保留、候选配置或运行时更新。不能承诺识别任意秘密片段、转义/编码/变形后的未知秘密；管理员正则仍有边界。

## 5. 关键控制流

### 5.1 只生成一次安全行

在统一 `_io_lock` 内完成健康检查、`_sanitize(record)`、一次 JSON 序列化和全部目的地写入；异步 `_async_lock` 包住整个线程动作及其结算。不得先对外输出再脱敏。

沿用 `json.dumps(ensure_ascii=False, allow_nan=False, separators=(",", ":"))` 加一个 LF，并以 UTF-8、backslashreplace 转成规范 bytes；再从该 bytes 解码得到规范 text，供 console 写入。这样 file 保持 UTF-8/轮转计量和现有孤立 surrogate 回归，console 不会把原始 surrogate 交给编码器。换行、CR、引号、控制字符均由 JSON 转义，输入不能制造额外事件行。

模式投递顺序固定：file；console；both 为 **file→console，遇错即停**。每条记录只 sanitize/serialize 一次，两端是同一个安全 JSON 内容；Windows text stdout 的 CRLF 翻译允许，比较内容时规范化行结束符，不声称两端字节恒等。

### 5.2 文件和控制台写入

文件方法只接收规范 bytes，复用现有目录创建、尾部完整性检查、UTF-8 字节轮转、单次 append、长度核验、flush、with-close。长度不足直接失败，不能重写整行；超过 max_bytes 的单事件仍整体写入，backup_count=0 及备份顺序不变。console 分支完全不调用这些方法。

控制台方法只接收规范 text：

1. start 检查 stdout 非 None、未 closed，write/flush 可调用；若提供 writable() 则必须为真。初始化和每条写入前，对已声明 encoding 做严格编码预检（即使流 errors=replace/ignore 也不能容许已知不可表示字符被静默替换）；StringIO 等无 encoding 的流由 write 实际行为决定。
2. 一次 `stream.write(line)`，必须返回恰好 `len(line)` 的字符数；0、None、短写、异常均失败，不进行余段/整行重试。
3. 每行紧接 `flush()`，只有 write 和 flush 都成功才确认该目的地接受。不依赖行缓冲、-u 或 logging.StreamHandler 的默认吞错行为，不通过普通 logging 输出审计。
4. UnicodeEncodeError、BrokenPipeError、OSError、ValueError/closed、flush 异常统一熔断。预检编码失败发生在投递前，可避免 both 因明显编码问题先落文件；实际 write/flush 失败仍可能部分投递。

兼容 UTF-8 真实终端和 UTF-8 重定向是交付主路径；保留 Unicode 可读文件。未配置 UTF-8 时，ASCII 的 service_started 可能成功，后续中文/emoji 事件编码失败必须熔断，不能悄悄变成问号或切换文件模式。文档用 `PYTHONIOENCODING=utf-8:strict` 指导重定向，以 `PYTHONUTF8=1` 辅助固定运行环境；真实 Windows 控制台是否采用 console Unicode IO 仍由实测确认，不能仅凭环境变量推断。

### 5.3 门禁、部分写入和熔断

| 阶段 | 任一必要输出失败后的行为 |
| --- | --- |
| service_started | `_healthy=false`，AUDIT_STARTUP_FAILED，HTTP Server 不构造/不监听；已写出的 file/service 记录保留，finally 释放已取得的资源。 |
| started | 不调用 invoke、不产生远端副作用，返回 AUDIT_UNAVAILABLE；排队 started 在锁内重新检查健康并拒绝，不能仅依赖 runner 的前置 available。 |
| finished | 保留真实成功/失败和部分数据，audit_warning=true，固定安全告警；后续新工具调用拒绝到重启，不重放。 |
| 安全拒绝事件 | 失败同样熔断；仍按现有认证结果 401/403 响应，不能读取未认证正文来补日志。 |

`available` 永久由 `_healthy and not _closed` 决定。已经完成所有目的地 started 的其他在途操作可继续结束，熔断不代表取消其已发生副作用。保留当前 finished 例外：在不可用后仍可尽力投递**另一条**在途 finished，但成功也不能重开门禁；每次仍要求完整的所选目的地集合，不切换成单目的地。

对 console 的实际 write 已开始后出现短写/异常，或 flush 异常，记录 `_console_uncertain=true`：无法检查/修复 stdout 尾部，后续 finished 在尝试任何目的地前直接失败，避免继续拼接可能破损的半行或只投递剩余文件端。编码预检失败没有污染流，不必置该标记，但健康仍永久熔断。file 部分行由既有尾部检查拒绝；文件故障在恢复后允许在途 finished 尽力写入，保持已有测试语义。不要向破损 stdout 再写“失败事件”或修复换行。

safe_diagnostic 只向 stderr 写安全文本并 flush，捕获其编码/关闭/写入/flush 异常；必须先设置熔断状态，再尝试告警。告警不可用时无递归、无原异常/traceback；不能因此覆盖真实 ToolResult 或取消 401/403。stderr 不属于额外审计目的地，其故障不会让本已成功的审计变成失败。

### 5.4 并发、取消和关闭

保持一个进程、一个 worker、一个共享 sink；文件与 stdout 的一次完整行写入都在同一 `_io_lock` 下。多个操作、安全事件和 finished 使用同一锁，both 两端的成功事件顺序一致；不保证多个独立进程向同一管道/文件输出时不交错。诊断保留 stderr，用户合并 `2>&1` 后将不再得到纯审计 JSONL；文档要求分开重定向。

append 沿用 shield/settle，并在已取得 `_async_lock` 后的线程结算区使用与 operations._settle 相同的 `anyio.CancelScope(shield=True)`，避免 MCP 的 AnyIO 层取消重复打断等待；不反向导入 operations 造成模块循环。调用者取消不能把已开始的本地写入当作取消成功，必须等实际线程结果，再传播取消；等待锁期间取消且未启动 worker 则直接退出。started 期间取消后即使写完也不 invoke，runner 按既有取消路径收尾。不得只用 wait_for 包住 to_thread 后遗弃线程，不能在尚写入时关闭流或释放串行锁。

shutdown 保持一个现有 deadline：停止新工具→等待/取消 runner 在途操作并写 finished→关闭 SSH→sink.aclose→释放 state。aclose 在异步锁后标 closed、幂等，不新增审计 shutdown 事件；每行已 flush，不额外 close/flush 借用 stdout，避免无意义的额外失败或关闭嵌入宿主的输出。已取锁的有限写入完成/失败后，等候者依次看到 closed/熔断；不留后台日志任务或 worker。

**deadline 限制必须如实记录**：shutdown_grace_s 是既有操作等待/取消预算，不是已发起同步 write/flush 的强制终止期限。有限慢写在释放屏障后必须收敛；永久不消费的满管道、永久内核/文件 I/O 挂起可能使 join 和进程退出无限等待，需要外部进程管理器终止，届时末条记录可能不完整。当前 Python 3.14.8 本地源码确认 to_thread 使用默认 executor，Runner.close 关闭 executor，线程退出路径仍 join；取消 Future 不提供终止系统写入的能力。本任务不新增队列丢弃、守护线程遗弃、后台写入超时假成功或跨平台原生可取消 I/O 子系统。

## 6. 投递保证与 ADR

### ADR-009-1：一个现有协调器、两个简单写入方法

背景：投影/健康状态目前都在 JsonlAuditSink，已有多个测试使用其默认构造和故障注入。备选：分别实现独立 ConsoleAuditSink + CompositeSink；引入新分发层；扩展原 JSONL sink。决策：扩展原类，目的地方法不持有自己的 Redactor/序列化/门禁。代价：类同时管理两种本地输出，但避免双层锁、重复健康状态及无必要兼容包装；JSONL 类名仍准确表示格式。

### ADR-009-2：stdout 审计、stderr 安全诊断、严格编码

背景：需结构化输出且不得透传第三方诊断。备选：stderr 混合审计、ASCII 转义所有记录、重配全局 stdout、直接写 fd。决策：保留可读 UTF-8 序列化，写借用的 text stdout、严格预检和逐行 flush；继续 _safe_logging 并加不可抛出的安全诊断出口。代价：不兼容的终端编码会拒绝操作，管理员须正确设置 UTF-8；Windows 换行/不同合法编码不承诺原始字节完全一致。

### ADR-009-3：both 全体成功与固定顺序

背景：file 和 console 无跨介质事务。备选：任一成功即可、失败改用剩余目的地、并行 fan-out、固定顺序全成功。决策：file→console，预检后每端 write/flush 全成功才返回；任一故障熔断。代价：可能只有 file 有完整记录、console 有部分/完整但确认失败的记录，或文件有半行且 console 未尝试。不会回滚文件、补写该事件或重放操作；重复操作 ID 不是投递重试机制。后续在途 finished 的允许尝试不构成健康恢复或模式降级。

### ADR-009-4：沿用真实写入结算，不虚构退出上限

背景：现有审计与 TASK-007 清理均等待已发起的本地 I/O，Python 线程不能通用地安全终止。备选：新增日志进程/平台可取消 I/O、超时遗弃线程、保留当前结算。决策：保留并测试有限阻塞后收敛，明确永久阻塞边界。代价：不能保证任意失效设备或不消费的管道在 shutdown_grace_s 内退出；若未来要求硬退出上限，需另行确认并设计隔离写入机制。

投递“成功”仅证明所选流接口报告完整 write、flush 成功，文件还完成 close；不等于 fsync/断电持久化、终端用户实际看见、管道下游已读取/解析/持久化，或采集器无丢弃。下游先接收后丢弃、窗口被宿主直接杀死、stderr 也关闭均可能无法回报；不提供端到端 ACK。flush 抛错时记录可能已全部抵达，仍保守判失败。真实终端关闭若 OS 直接终止进程，无法返回 audit_warning，只能观察终止及可能缺少 finished。

## 7. 测试与自动化证据计划

所有测试沿用 pytest 同步函数 + asyncio.run、async_runtime/http_integration/ssh_integration 的现有隔离规则。临时目录、假 Token/password/passphrase 和运行时生成密钥；子进程显式最小环境，不复制实际环境、HOME/.ssh/.env 或生产配置。事件/线程屏障决定阶段，有限外层 watchdog；失败 finally 释放屏障、关闭管道、terminate/kill 并 wait 子进程。单测失败不能把 worker 留到 pytest 退出。

| 编号 / 文件 | 自动化场景与必须断言 |
| --- | --- |
| C1 `test_config_input/resolution.py`、`test_cli.py` | logging 省略/旧字段/三个合法模式；destination 无效类型与值、大小写、未知字段；错误位置安全。console 声明 path/轮转仍校验但不可写路径不访问；file/both path 冲突仍拒绝，console 同名不拒绝。示例和 CLI help 对应真实配置模型。 |
| A1 `test_audit.py`、`test_audit_console.py` | 三模式输出 service_started、started、finished、两类 SecurityRecord；both 逐行规范化后相同，spy 证明每记录仅投影/序列化一次。保留默认文件全部轮转、UTF-8 字节边界、backup=0、超大行、坏尾部回归。console 通过禁止文件写方法及审计路径 mkdir/open 的 spy，证明无 JSONL/备份/审计目录产生；正常 known_hosts 不算审计文件。 |
| A2 相同文件 + gateway | Token、继承/覆盖密码和 passphrase、私钥原始/解析路径、完整文本与正文行、正则样本混入 command/path/name 等允许字符串；先解析 JSON 再查秘密（避免转义掩盖泄露）。拒绝 stdout/ResolvedNode/未知 keys。三种输出均查秘密、输出哨兵、文件内容、底层异常和 traceback；执行端收到的原始命令/路径不变，ToolResult 真实输出不被日志脱敏改写。 |
| A3 `test_audit_console.py` | 流 spy 逐行核对 write→flush；返回 None/0/短长度、write/flush 抛 OSError/BrokenPipeError/UnicodeEncodeError/ValueError，关闭流和 None stdout；每种失败均熔断，告警不含异常。ASCII strict 流写中文须失败，即使 errors=replace 也在预检拒绝；UTF-8 中文/emoji/跨行/孤立 surrogate 可解析。 |
| A4 `test_audit.py` / console | gather 至少 50 条含中文、引号、CR/LF 和较长输入的独立 ID：每行均可解析，计数和 ID 集合无缺失/重复，both 事件顺序一致。slow write 屏障期间 heartbeat 继续；取消 append + 并发 aclose 不抢先完成，释放后写入结算、closed/重复 close 正确，stdout 仍归宿主使用。 |
| F1 `test_operations.py` | 三模式 × started/finished × 两端相应故障；真实协调器和目的地故障注入，started invoke 次数=0；finished invoke=1、真实成功/失败/partial 数据保持、audit_warning=true，下一调用不执行。并发已入场 A、失败 B、排队 C，A 可按策略完成，C 不执行。 |
| F2 `test_audit_console.py` | both file 成功而 console write/flush 失败：文件行保留、结果失败、无重试；file 失败则 stdout 不增加。短写污染 console 后在途 finished 不再追加；编码预检失败不污染 console。flush 已实际输出后抛错仍不可用，不谎报两端一致。 |
| L1 `test_lifecycle.py` | 任一必要端 start/flush 失败都不构造 _Server；state 锁释放、sink closed；file 模式 stdout 不可用仍成功。正常/取消/bind 失败保持逆序清理；slow console 写/flush 时 shutdown 等待，释放后 active/task 清空，state 可重新取得；不额外关 stdout。stderr 同时关闭/编码失败时不改变启动错误、真实操作结果或退出码。 |
| H1 `test_http_security.py`、`test_http_integration.py` | 官方客户端真实 HTTP 的 console/both 查询及故障门禁；错误 Token/Origin 生成固定安全事件，故障仍 401/403 且不读正文。第三方 logger 的 message/args/exc_info/extra 注入秘密，根/已存在子 logger 只输出固定诊断，恢复 handlers；stdout 只有 JSONL，stderr 无秘密。 |
| G1 `test_gateway_integration.py` | 将现有四工具隔离 HTTP→SSH 集成扩展三目的地，覆盖 list/命令/上传/下载、正则和凭据；核对 started/finished 成对与唯一 ID，双目的地内容一致；命令输出/文件内容只在预期结果/文件中出现，不在任一审计或 stderr。 |
| P1 `test_audit_console_process.py` | 以下真实系统管道/终端用例；记录 OS、Python、终端类型、编码、测试节点和退出码。替身和实测分开标注。 |

### 7.1 Windows：实际可执行方法

真实管道测试使用 `subprocess.Popen([sys.executable, helper, ...], stdout=PIPE, stderr=PIPE, stdin=PIPE, env=最小假环境)`，所有测试输入/辅助脚本在 tmp_path。helper 直接使用生产 sink 和 OperationRunner；控制命令走 stdin，结果/阶段通过测试专用临时结果文件回报，不能把测试状态混进审计 stdout，也不新增产品控制入口。

- **重定向/flush**：父进程以 bytes 持续读 stdout/stderr，helper 在 stdout 正常块缓冲模式写事件后等待 stdin；父进程必须在 helper 退出前读到完整一行，证明产品 flush。并发大行测试父进程持续消费，解析完整事件与秘密断言。
- **真实断管**：先握手完成 service_started；父进程关闭唯一的 stdout 读端，再通过 stdin 允许 started 或 finished 阶段继续。实际 write/flush 必须返回故障、helper 回报门禁/真实结果和 warning；不能用 PowerShell `| Select-Object -First` 充当稳定 broken-pipe 证据。stderr 单独消费避免另一条满管道造成假死。
- **编码**：独立子进程设置 `PYTHONIOENCODING=ascii:strict`，向 sink 写中文，证明编码拒绝；另一例 ascii:replace 证明预检无静默替换；UTF-8 strict 写中文/emoji 正常。Windows console Unicode 路径与重定向编码是两种场景。
- **有限阻塞及 shutdown**：先用受控流屏障准确确认锁/结算；真实管道再使用大于管道容量的多条/长记录，父进程暂不读后开始消费，helper 最终关闭并退出。用握手及超时判断而非假设固定容量；测试超时必须 kill/wait 子进程。永久不读的 watchdog 测试只证明外部终止边界，不能标成产品有界退出成功。
- **实际 Windows 控制台**：新增 Windows 专用测试以 CREATE_NEW_CONSOLE 启动隔离 helper，在私有控制台使用 `CONOUT$` / Win32 console 句柄（ctypes 标准库）。写入正常 Unicode 审计，使用 GetConsoleScreenBufferInfo/ReadConsoleOutputCharacterW 读回字符，与预期 JSON 的可见字符比较并处理屏幕换行；随后关闭该 helper 拥有的测试输出流，验证下一写拒绝。不操作用户现有控制台。无交互桌面/控制台 API 时以明确原因 skip，`docs/compatibility.md` 标实际控制台待验证；不得由 PIPE 测试冒充真实终端。关闭宿主直接杀死进程的情况按 §6 记录。

这些进程测试不需要真实 SSH、WSL、Docker 或外网。需要 HTTP 的案例继续使用现有 loopback fixture 和标记，不从 helper 访问实际节点。

### 7.2 Linux：可移交执行的方法与当前缺口

目前未确认可用 Linux，禁止声称已通过。执行者先仅输出能力和状态：WSL 查询退出码、可否运行 Python 3.14、或已有 Linux runner 的布尔可用性；不要枚举凭据、环境值、SSH hosts、容器完整配置或联网尝试未知目标。没有环境就把本项留作待验证证据，不自动安装 WSL/镜像或连接外部 SSH。

获得已授权 Linux 运行环境后，在该环境使用项目锁定依赖运行 P1 和审计相关测试。真实管道 Popen 方法相同；真实终端用标准库 `pty.openpty()`，slave 作为 helper stdout，父进程从 master 读完整 JSONL，配置 UTF-8 并处理 PTY 的 CRLF。关闭 master 后，以 stdin 握手触发下一写；实际 EIO/BrokenPipeError 或进程终止必须如实记录，不假设与 Windows 错误号相同。PTY helper 不自动取得测试终端为控制终端，避免 SIGHUP 掩盖需要观察的写入错误；另将终止信号作为边界案例。POSIX 专用测试以平台条件 skip，不能通过 monkeypatch os.name 在 Windows 假冒。

无需把整个现有 Windows 本地路径/传输产品宣称为 Linux 服务端：本项验证的是新增 stdout 审计边界与真实 Linux 终端/管道。新审计测试和现有适用子集在 Linux 执行；全量 suite 的历史平台条件另行如实记录。

### 7.3 执行命令与证据交付

设计阶段不运行构建或测试。实施后优先定向，随后一次全量回归和现有构建；全程保持锁定依赖且不自动访问网络（环境未备好则报告缺少包）：

```powershell
uv run --offline --locked python -m pytest tests/test_config_input.py tests/test_config_resolution.py tests/test_cli.py tests/test_audit.py tests/test_audit_console.py tests/test_audit_console_process.py tests/test_operations.py tests/test_lifecycle.py tests/test_http_security.py tests/test_http_integration.py tests/test_gateway_integration.py -q -rs
uv run --offline --locked python -m pytest -q -rs --junitxml="$env:PI_SCRATCH_DIR\task009-tests.xml"
uv build --offline
```

Linux 使用相同定向测试文件与已有可用的 Python 3.14 项目环境，证据路径改为其执行环境的临时目录；不要照搬 Windows PowerShell 路径或声称本机 Linux 命令已执行。已有正确环境也可直接调用 `.venv` 的 Python，避免同步操作。

验收报告为每个节点提供命令/退出码/通过与 skip 数、OS 和 Python、stdout 编码、具体终端或管道类型、非秘密 JUnit 路径；控制台/Linux 未验证项单列。真实终端与两个平台的缺失证据是验收缺口，不能仅凭设计或单元替身宣布第 5 条全部满足。

## 8. 验收标准映射

| TASKS 标准 | 设计位置 | 自动化证据 |
| --- | --- | --- |
| 1. 模式/兼容/轮转/纯 console/文档 | §3、§4.1、§5.2 | C1、A1，console 禁审计文件访问与不存在断言；默认轮转回归；示例加载和 help 校验。 |
| 2. 同事件及 started/finished 门禁 | §4.2–4.3、§5.1、§5.3 | A1、F1、H1、G1；真实调用次数与结果断言。 |
| 3. 共用白名单/Redactor/无泄露 | §4.3、§5.1–5.3 | A2、H1、G1；文件、stdout、stderr 分别检查，解码 JSON 后再查秘密。 |
| 4. 启动/运行失败无降级/部分写入 | §5.3、§6 | F1、F2、L1、P1；无 listener、熔断、保留结果及文件/流部分抵达事实。 |
| 5. 并发/关闭/flush/编码/shutdown/跨平台边界 | §5.2–5.4、§6、§7.1–7.3 | A3、A4、L1、P1；Windows 真实管道/控制台与 Linux PIPE/PTY 分别留证，缺环境明确待验证。 |

## 9. 风险、偏离和待定问题

没有要求偏离整体设计的决策，也没有需要用户澄清的产品问题。保留当前线程结算方式与永久阻塞限制，符合既有审计生命周期；不在此任务引入硬退出上限。

主要风险：both 无原子提交；stdout 无端到端接收确认；编码设置可能使中文事件在启动后首次失败；写入失败的 console 尾部无法恢复；永不返回的同步 I/O 可能拖住退出；两个流都关闭时固定告警也无法送达。均须按上述失败/部分投递语义实现和记录。

**真实验证缺口**：当前 Linux 不可用，Windows 私有控制台 API/桌面能力尚未实测。它们不阻塞程序设计和已授权实施，但在补齐证据前不能宣布跨平台实际终端验证完成。不得扩大为 TASK-010，也不得通过降级为仅 file/best effort console 来掩盖缺口。

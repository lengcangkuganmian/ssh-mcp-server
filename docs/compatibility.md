# 兼容性与验证记录

## Windows 本地基线

2026-11-06 17:21:27 +08:00 的独立初验环境：Windows 11 企业版 10.0.26300 x64，uv 0.13.0，Python 3.14.8，mcp 1.30.0、asyncssh 2.24.1、pydantic 2.14.2。执行时 HEAD 为 `19cf8ce`，实施改动尚未提交；此记录不是对后续提交 `389cbf2` 的重跑。最终复验结果见 [TASK-006 开发历史](../agents/dev_history/TASK-006.md)。

`uv sync --locked --python 3.14`、`uv lock --check --python 3.14` 成功；全量测试 832 项，831 passed、0 failed、1 skipped，耗时 28.04 秒。唯一 skip 为 `tests/test_known_hosts.py:1014` 的 POSIX flock 权限测试，在 Windows 不适用。`ssh-mcp-server --version` 为 0.1.0；`uv build`、`git diff --check` 及双产物隔离验证均通过。

初验产物：wheel 57383 字节，SHA-256 `65332e4d85dc9d20ea67778ffac411142c304ffc71c3119b6b8faa9631b616a4`；sdist 50657 字节，SHA-256 `e1b13b289cba55cc62abdb44e065568512adceebbbaf49654d5e8553a5e64245`。非秘密本地证据相对于当次会话 `$env:PI_SCRATCH_DIR`：测试日志 `task006-initial-tests.log`、JUnit `task006-initial-tests.xml`，双产物结果 `task006-independent-artifacts/run-b2870871b0784719912b263706495ff3/result.json`。

## 隔离自动化证据

隔离 AsyncSSH 服务与真实 loopback HTTP 验证协议链路，不代表 Linux 或 Windows 真实 SSH 目标。既有本机 Windows junction 测试仅证明本地路径检查；模拟 Linux lstat 的测试仅证明元数据处理，均不能证明远端 Windows reparse 行为。SFTP v3 不保证暴露全部远端 Windows reparse 属性。

## TASK-007 实施验证（2026-11-09）

本次为 `task/TASK-007` 未提交实施工作区的开发验证，环境为 Windows 11 10.0.26300 x64、Python 3.14.8，沿用锁定依赖；不替代后续独立 test-runner 复验。执行 `uv run --locked python -m pytest -q -rs -o junit_family=xunit1 --junitxml="$env:PI_SCRATCH_DIR\task007-final-tests.xml"`：**975 passed、1 skipped、0 failed，40.25 秒**。唯一 skip 仍为 `tests/test_known_hosts.py:1014` 的 POSIX flock/权限测试。非秘密证据在本会话 scratch：`task007-final-tests.log`、`task007-final-tests.xml`。

`uv build` 成功生成 0.1.0 wheel 与 sdist（`task007-final-build.log`）；已检查两个产物均包含新增 `local_io.py`。本次未重跑 TASK-006 双产物独立安装验证，也未把历史产物哈希作为本次证据。

| 验证项 | 本次实际证据与范围 |
| --- | --- |
| 源父链先于目标动作 | `test_transfer.py` 的双向双协议、文件/目录、最近/更高层元数据拒绝矩阵；`..`、点组件、尾分隔符、驱动器/UNC anchor；目标动作禁用 spy 与零计数 |
| 本地 junction 与远端链接 | `test_windows_junction_source_and_target` 在 Windows 实际创建 junction，两协议拒绝父级，保留源根/递归项跳过，正常源哈希一致；远端父级 symlink 为明确标注的 LinkMetadata 模拟；父链变更后保留首个已提交文件并停止后续项 |
| 健康缺 SFTP | 真实隔离 SSH 未提供 SFTP，预热后两协议 upload/download 重复失败；原 handle/connection 对象、单 accepted connection、并行长 exec 与后续 exec 成功；真实 HTTP 也验证拒绝后的同代际命令 |
| SCP 三阶段 pending | probe、upload `-t`、download `-f` × cancel/timeout；实际延迟 channel-open 确认及实际接受 exec 后迟到返回；旧连接/通道和受控 SCP handler 结束、opener join、零暂存与额度 1 恢复；另有锁占用、同轮返回/取消的确定性适配器测试 |
| 清理失败与不确定性 | SCP 暂存已创建后，旧租约释放，再用正常新租约仅清元数据；重连失败、remove 确认丢失、stopping 均断言 partial=true、零确认计数且不重发 payload/commit。残留由 fixture 在断言后清理，不计作产品成功 |
| 本地 worker 与总 deadline | 实际 lstat/scandir/open/fstat/read/write/close/mkdir/link/replace/unlink 的有限屏障；AnyIO、重复 task.cancel、超时、排队 worker 不启动、迟到 fd/发布结果接管、短写和目录分批；两协议慢读/慢写/清理期间 heartbeat 与同节点 exec 推进，释放屏障前无抢跑清理/finished/锁释放 |
| HTTP 关停与审计 | 官方 SDK 经真实 HTTP 下载慢写时并行命令成功；关停等待 worker，随后关闭句柄/清暂存，恰一 started/finished，runner/manager/双额度归还；取消不要求客户端收到业务结果 |

慢 I/O 的健康连接用例在隔离 AsyncSSH 原生 SCP handler 边界捕获 TERM，使其按受控进程退出收敛；未捕获的 TERM 会由该库升级为真实连接损坏。测试仍使用真实 SSH/SCP payload 和文件操作，不代表外部 Linux/Windows scp 对 TERM 的行为。连接关闭仅证明本服务资源收敛；真实目标进程死亡、远端不可达时的删除结果，以及永久内核 I/O 挂起均无保证。原 deadline 停止新业务，已启动本地 I/O 的异步 join/清理可超过 deadline；远端提交或清理确认未知使用既有 partial 契约。

TASK-005/006 设计索引已直接核验：`TASKS.md:131` 与 `TASKS.md:151` 分别指向 `agents/designs/TASK-005.md` 和 `agents/designs/TASK-006.md`。本次未修改这些已完成任务。

## 真实目标矩阵

| 项目 | Linux 目标 | Windows 目标 | 必需证据 |
| --- | --- | --- | --- |
| 默认 shell 基本命令、退出 0/非零、stderr | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 原始命令、无 PTY/EOF、退出码和双流 |
| 多行原串命令 | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | shell 语法、预期和实际 |
| 中文输出与 encoding | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 文本与编码 |
| SFTP 中文/空格路径双向单文件 | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 路径表示、精确叶路径、双向结果 |
| SCP 中文/空格路径双向单文件 | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 原生 scp、SFTP 元数据、shell 路径 |
| SFTP 二进制双向 | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 大小及源/往返 SHA-256 |
| SCP 二进制双向 | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 大小及源/往返 SHA-256 |
| SFTP 递归目录、空目录与 recursive=false | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 目标根、树、哈希、拒绝 |
| SCP 递归目录、空目录与 recursive=false | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 逐文件 SCP、树、哈希、拒绝 |
| SFTP 覆盖拒绝、替换、合并、类型冲突 | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 旧内容、新哈希、错误码 |
| SCP 覆盖拒绝、替换、合并、类型冲突 | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 内容、错误码、服务器能力 |
| SFTP 源父级/源根/嵌套链接、目标根/父/叶链接 | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 父级拒绝前零目标动作、skipped_links、PATH_TYPE_CONFLICT、未跟随 |
| SCP 源父级/源根/嵌套链接、目标根/父/叶链接 | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 元数据与未跟随，reparse 限制 |
| 缺 SFTP 健康共享代际与 SCP pending 清理 | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | 同连接并行 exec、原生 scp 生命周期、远端暂存及 partial 边界 |
| TOFU 首次保存、重启后同 key | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | pin 与重启结果 |
| 同端点 key 变化拒绝与核验后恢复 | 待实机核验：未提供真实目标 | 待实机核验：未提供真实目标 | HOST_KEY_CHANGED、旧 pin、恢复记录 |

## 受控实机步骤

1. 管理员提供授权的专用目标及可清理目录，确认 OS/SSH 版本、默认 shell/版本、编码、SFTP 与原生 scp 能力。为每次测试创建唯一根，所有写入限于其中；不要使用生产主机 key 做换钥实验。
2. 用专用凭据启动服务，通过官方客户端分别测试基本命令、非零退出和双流、多行与中文。命令使用管理员确认的默认 shell 语法，不以显式 shell 包装代替默认 shell 测试。
3. 两协议分别执行单文件、二进制、目录和空目录双向传输，比较 SHA-256；验证拒绝覆盖、显式替换、合并和类型冲突。目标管理员确认 Windows 路径映射，`C:/...`、`/C:/...` 与相对路径不保证等价。
4. 管理员在专用根创建链接，检查源根/嵌套跳过和目标根/父/叶拒绝，确认链接目标未改变；分别记录 symlink 与 junction/reparse 属性，无法识别或无权限逐项标待核验。
5. 可重建的专用 SSH 实例先信任 K1，再在同端点切换 K2 并重连，确认拒绝及旧 pin 不变。停服、独立核验身份、备份状态并仅删除对应 pin，重启重新 TOFU；不可用则待核验。
6. 清理专用远端根与本地下载，记录无法清理项。每条记录包含目标测试别名、OS/SSH/shell/编码/路径、输入概述、预期、实际、证据编号和限制；不提交 endpoint、用户名、秘密或原始敏感输出。

## TASK-009 stdout 审计实施验证（2026-11-10）

本次为设计提交 `97f3764` 后、`task/TASK-009` 未提交工作区的开发自查；独立 test-runner 尚需复验。实际环境为 Windows 11 10.0.26300 AMD64、CPython 3.14.8（MSC v.1944），使用现有 `.venv` 锁定依赖，未联网、安装 WSL/镜像或连接外部节点。父进程默认 stdout 为 gbk；测试中的 PIPE 子进程显式设 UTF-8 strict 或 ASCII strict/replace，私有控制台测试自行打开 UTF-8 `CONOUT$`，不重配父进程或用户终端。

| 证据 | 实际运行与边界 |
| --- | --- |
| C1、A1–A4、F1–F2 | 三模式配置、默认 file 和轮转回归；统一投影/一次序列化、60 个并发大事件同序；纯 console 禁用 mkdir/open/stat/文件写入和轮转的 spy；运行时生成私钥的路径/文本/正文与继承覆盖秘密；解析 JSON 后检查脱敏。可控 text 流覆盖 None/关闭/不可写、短写、OSError/BrokenPipeError/UnicodeEncodeError/ValueError、flush、ASCII replace 预检和双端部分抵达。它们是故障注入替身，不冒充真实管道。 |
| L1、H1、G1 | 官方 SDK 经实际回环 HTTP 查询和四工具→隔离 AsyncSSH 的三目的地、双协议、两认证矩阵；验证真实调用参数和输出不受日志脱敏改写。包括 401/403 不读正文、stderr 损坏不改结果、启动失败不构造监听器、状态锁释放、root/已有 child logger 的 message/args/exc_info/extra 丢弃及 handlers 恢复。SSH 端是测试 fixture，不是实际 Linux/Windows 目标。 |
| Windows PIPE：flush/Unicode | `test_P1_pipe_utf8_flush_before_exit` 在正常块缓冲（非 -u、line_buffering=false）Popen 子进程等待 stdin 期间读到完整 service_started，随后读到中文/emoji 事件；console/both 两例均通过，helper 退出码 0。 |
| Windows PIPE：真实断开 | `test_P1_real_pipe_disconnect_gates_operation` 在 service_started 或 started 握手后关闭唯一 stdout 读端，再允许 started/finished；console/both 四例均通过。started 调用数 0；finished 调用数 1，保留真实数据与 audit_warning，后续拒绝。both 中已写文件行保留。 |
| Windows PIPE：编码与背压 | `test_P1_real_pipe_encoding_fails_without_replacement` 的 ascii:strict/ascii:replace 均在中文投递前拒绝，文件和 stdout 仅有 startup；大于 4 MiB 的真实 PIPE 记录开始消费后结算；`test_P1_real_pipe_concurrent_long_rows` 对 50 次操作/100 行持续消费、逐行 JSON 和唯一 ID/双端顺序检查。均通过，helper 退出码 0。 |
| Windows 私有真实控制台 | `test_P1_private_windows_console_unicode_and_closed_handle` 使用 CREATE_NEW_CONSOLE，打开自有 CONOUT$，GetConsoleScreenBufferInfo/ReadConsoleOutputCharacterW 实际读回中文 JSON 字符；关闭该测试流后下一操作拒绝。实际通过，非 skip，helper 退出码 0；没有操作用户当前控制台。测试未模拟宿主被 OS 直接终止。 |
| Linux PIPE/PTY | **未执行，待 Linux runner 验证。** 当前没有已确认可用的 Linux 环境；沿用设计阶段 WSL 查询退出 1、Docker 不可用的能力记录，本次未尝试安装或连接。通用 Popen 测试可在 Linux 运行；两个 `sys.platform.startswith("linux")` 的 pty.openpty 测试分别覆盖 UTF-8/CRLF 和关闭 master 后实际写入拒绝，在本机明确 skip，未用 monkeypatch 伪造 Linux。 |

子进程 helper 直接使用生产 JsonlAuditSink/OperationRunner，只有 stdin 控制和临时状态文件属于测试。故意断管用例在 asyncio.run/真实 I/O/aclose 结算并写出测试报告后，用测试专用 os._exit(0) 避免解释器对已损坏借用 stdout 再次 flush；此退出码证明 helper 协议完成，不能推断实际 CLI 解释器退出时的二次 flush 行为。子进程均有 finally kill/wait/关闭管道/读线程 join、25 秒 watchdog；线程故障注入均有有限屏障及 finally 释放，未留下产品后台审计任务。

已执行命令（在仓库目录；`.venv` 直接调用避免同步或网络）：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_config_input.py tests/test_config_resolution.py tests/test_cli.py tests/test_audit.py tests/test_audit_console.py tests/test_audit_console_process.py tests/test_operations.py tests/test_lifecycle.py tests/test_http_security.py tests/test_http_integration.py tests/test_gateway_integration.py -q -rs --basetemp "$env:PI_SCRATCH_DIR\task009-targeted" --junitxml="$env:PI_SCRATCH_DIR\task009-targeted.xml"
.\.venv\Scripts\python.exe -m pytest tests/test_audit_console.py tests/test_audit_console_process.py tests/test_operations.py tests/test_lifecycle.py -q -rs -o junit_family=xunit1 --basetemp "$env:PI_SCRATCH_DIR\task009-extended" --junitxml="$env:PI_SCRATCH_DIR\task009-extended.xml"
uv build --offline
```

第一条为补充测试前的定向结果：退出 0，**667 passed、2 skipped，33.88 秒**；6 个 warnings 来自既有 CLI record_property 与 xunit2 不兼容，后续使用 xunit1。补充 flush 异常、真实并发 PIPE、logger 和 started 取消测试后的第二条：退出 0，**161 passed、2 skipped，8.25 秒**，无 warnings；两项 skip 均为 Linux PTY。离线构建退出 0，生成 0.1.0 wheel 与 sdist。证据位于本会话 scratch 的 `task009-targeted.xml`、`task009-extended.xml`，不写入项目。

Linux 获得已授权 Python 3.14/锁定依赖环境后，先执行 `python -m pytest tests/test_audit.py tests/test_audit_console.py tests/test_audit_console_process.py -q -rs`，记录实际 OS、Python、encoding、PIPE/PTY 类型、退出码及 skips；配置/HTTP/传输全量 suite 的历史 Windows 本地路径约束须另行识别，不能由新增审计测试通过宣称整个服务 Linux 兼容。本次没有 Linux 实测，跨平台实际终端验收仍有证据缺口。

投递保证限于接口报告完整 write/flush，文件还需 close；没有 fsync 或下游 ACK。both 固定 file→console，实际写入失败可能部分抵达且不回滚/重试/降级；console write/flush 污染尾部后在途 finished 也拒绝。仅编码预检失败不会污染流。stdout 借用且不关闭，stderr 故障不覆盖业务结果。有限慢 write/flush 释放后，取消、runner、sink、状态锁按序收敛；永久不消费的满管道/内核 I/O 不能由线程取消强制结束，shutdown_grace_s 不是进程硬退出保证，需外部进程管理器终止。宿主杀死进程、下游收到后丢弃或终端实际未显示不在可检测保证内。

最终全量回归命令为 `.\.venv\Scripts\python.exe -m pytest -q -rs -o junit_family=xunit1 --junitxml="$env:PI_SCRATCH_DIR\task009-full.xml" --basetemp="$env:PI_SCRATCH_DIR\task009-full-temp"`。由 scratch 中的有界后台启动器执行（180 秒 watchdog，未触发）：**退出 0，1195 passed、3 skipped，53.73 秒，无 warnings**。三项 skip 为两个 Linux PTY 节点和既有 `test_known_hosts.py:1014` POSIX flock/权限测试。最终证据为 scratch 的 `task009-full.log`、`task009-full.xml`、`task009-full-result.json`；没有把开发自查当作独立复验或 Linux 实测。

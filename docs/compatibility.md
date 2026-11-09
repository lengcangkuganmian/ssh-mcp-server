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

# TASK-007：传输可靠性与通道生命周期实施设计

## 1. 概述

按 `TASKS.md:163–170` 的六项验收整改现有传输，不改变四工具 schema、ToolResult、错误码/固定消息、计数定义、认证、审计、过滤或协议选择。遵循 `ARCHITECTURE.md` §4、§8.2、§8.4–8.6、ADR-06，以及 TASK-005/006；保留全局传输锁、原生逐文件 SCP、SFTP 元数据辅助和同目录暂存提交。无需 UI、数据库迁移、依赖升级或新增配置。

术语统一：**连接代际**是 `_Handle` 对应的一条 SSH 连接；**租约**同时拥有该代际引用和两个操作额度；**打开任务**负责尚未返回的协议/进程打开；**本地 I/O 所有者**负责工作线程结果及文件/目录句柄；**暂存项**是本操作排他创建的 `.ssh-mcp-*`；**提交**是暂存项向精确目标的发布。取消不能使这些所有权消失。

本设计只写本文件，未运行测试、构建、安装或远端访问。以下源码行号是调查基线。

## 2. 当前事实与缺口

| 依据 | 事实及改动原因 |
| --- | --- |
| `src/ssh_mcp_server/transfer.py:85–105,303–414` | 父级检查只用于目标；源根检查不能发现 `linked-parent/plain-file`。本地 lstat、scandir、open/fstat/read/write/close、mkdir、replace/link/unlink 均同步执行 |
| `transfer.py:123–209`；`ssh.py:157–164` | probe/send/receive 都在 `open_scp` 返回后才进入 finally；`create_process` pending 时没有过程句柄可关闭 |
| `ssh.py:145–155` | `open_sftp` 对全部 BaseException invalidate，导致正常子系统拒绝也破坏健康共享代际 |
| `ssh.py:166–168,439–501` | invalidate 已绑定租约的具体 `_Handle`，但只安排退役；返回不表示关闭完成。manager 跟踪退役任务，释放租约幂等 |
| `transfer.py:241–263,351–358` | 远端提交已在取消屏蔽下观察结果并记录不确定性；暂存清理失败被吞掉，连接退役后旧 SFTP 不能再承担删除 |
| `operations.py:120–145,157–193`；`mcp_server.py:205–214` | invoke 停止后快照，context 清理后 finished；取消最终向调用方传播。必须在 invoke 内先完成传输/I/O 收尾，否则快照可能过早 |
| `known_hosts.py:178–208,254–270` | 已有线程结果先接管、再传播取消的项目先例；不修改此模块或把其私有函数作为新公共依赖 |
| `tests/test_transfer.py:213–254`；`tests/test_transfer_integration.py:284–367` | 已覆盖握手卡住、提交不确定和关闭卡住，缺正常能力拒绝的同代际断言、源父级矩阵及 SCP 半开矩阵 |

锁文件 `uv.lock:28–29` 与已安装 `.venv/Lib/site-packages/asyncssh-2.24.1.dist-info/METADATA:2–3` 均为 AsyncSSH 2.24.1。只读依赖源码得到以下实施事实，不依赖网上版本：

- `asyncssh/connection.py:4460–4470,4570–4584`：先创建 channel、等待 session/exec，再做 process.redirect，最后才返回 process。返回前不代表 exec 尚未发送。
- `asyncssh/channel.py:698–717,737–747,1149–1155,1249–1267`：等待 channel-open 或 exec/subsystem 回复时，调用者未必已有 channel 引用；session request 被明确拒绝时库调用 channel.close 后抛 ChannelOpenError。
- `asyncssh/channel.py:207–250`：连接关闭负责唤醒打开/请求等待者及移除通道。直接取消高层 await 没有同等的所有权保证。
- `asyncssh/connection.py:5828–5834`、`asyncssh/sftp.py:8274–8294`：SFTP 在 session 打开后还要协商版本/limits，期间取消不能一概视作干净的能力拒绝。

## 3. 实施文件和控制流

| 文件 | 必须实施的内容 |
| --- | --- |
| `src/ssh_mcp_server/transfer.py` | 两方向源父级预检及逐项复查；使用本地 I/O 适配器；统一 SCP 过程清理、暂存台账及失败收尾；固定总 deadline；清理失败置 uncertain |
| `src/ssh_mcp_server/local_io.py`（新增） | 内部具体适配器，封装受所有权保护的线程调用、普通文件句柄和分批目录遍历；不引入框架/插件或公开配置 |
| `src/ssh_mcp_server/ssh.py` | SFTP 能力拒绝分类；SCP 打开任务所有权；增加私有的精确代际退役并等待方法，保留已有 invalidate/aclose 契约 |
| `tests/test_local_io.py`（新增） | 结果接管、有限慢 I/O、重复取消、短写、错误、句柄与清理顺序 |
| `tests/test_transfer.py`、`tests/test_transfer_integration.py` | §8 矩阵、真实协议与确定性故障注入 |
| `tests/test_sessions.py` | 同代际健康复用、半开退役/迟到返回、旧租约不影响新代际、额度为 1 时恢复 |
| `tests/test_gateway_integration.py` | 少量真实 HTTP 出口：父级拒绝、缺 SFTP 后命令、慢 I/O/关停审计与资源归还 |
| `README.md`、`docs/compatibility.md` | 父级拒绝、能力/连接区别、I/O 收尾时限、SCP 清理和远端不确定边界；仅填写实际新证据 |

`ports.py` 不必扩展：保留 `open_sftp/open_scp/invalidate/aclose`；新退役等待细节留在 AsyncSSH 适配器。`operations.py`、`mcp_server.py`、`app.py` 原则上不改：传输 invoke 自己拥有并等待工作，既有活动调用登记和关停顺序足以承接。若测试证明需要微调这些文件，只修正相关收尾顺序，不改命令路径或审计协议。

一次调用按下列顺序运行：started → 进入原 deadline → 取得全局传输锁 → 创建本次本地 I/O 所有者 → upload 检查本地源父级 → 取得租约和 SFTP → download 检查远端源父级 → SCP 无写入探测 → 逐项源/目标检查、暂存、payload、提交 → 失败停止业务 → 资源收尾 → state 快照 → context 幂等释放租约 → finished。所有检查和排队沿用同一 context deadline，不按阶段/文件重置。

## 4. 数据模型及内部接口

无 DTO、配置、JSONL 或状态文件迁移。`TransferState.files/dirs/bytes/links/uncertain` 保留；仅事件循环接管操作结果后修改计数。失败时 `partial = bool(files or dirs or links or uncertain)`，成功仍为 false；files/bytes 只统计已确认提交的文件。

新增内部类型的最小职责如下，名字可按现有风格实现：

- `LocalIO(context)`：`call(action, *, adopt=None, cleanup=False)`；一项在途 worker，保存取消状态；结果/异常被完整观察。`adopt(result)` 在恢复取消前同步接管新句柄或已完成副作用。`drain()` 等待已启动工作结束，不能取消底层线程。
- `LocalFile`：由 LocalIO 接管的二进制句柄；异步 `read(size)`、`write_all(bytes)`、`close()`；read/write/fstat/close 都走 worker。打开成功但 fstat/验证失败时同步工作函数先关闭 fd 再抛错，避免无结果的 fd 泄漏。
- 本地目录游标：worker 打开 scandir 并接管；每次最多取 128 个名字，检查名字后递归；结束/异常在 worker 关闭。不能返回仍未登记的迭代器，也不能把整棵树或无限大目录读入内存。
- 暂存台账：方向、精确路径、`owned`、是否正在提交、是否已确认提交；未确认排他创建的候选路径不能作为已拥有项盲删。清理只针对本次已确认拥有的项。
- SSH 私有 `_retire_and_wait()`：在 manager 锁内对租约自身 `_Handle` 调用既有 `_retire(..., block=False, abort=True)` 并取得 close_task；锁外屏蔽取消等待该任务。不按 node name 重新取 handle，不关闭较新代际，不提前释放额度。重复调用复用同一 close_task。

## 5. 路径预检与目标副作用边界

### 5.1 源父级

两协议共用完全相同的源检查：upload 对本地源所有祖先逐层 lstat，download 对远端源所有祖先逐层 SFTP lstat。先从根/驱动器/UNC anchor 或远端 `.`、`/` 检查到直接父级；不存在为 PATH_NOT_FOUND；不是普通目录（含本地任何 reparse、junction/symlink 和远端 symlink）为 PATH_TYPE_CONFLICT。源父级拒绝不计 skipped_links。源叶项自身为链接/reparse 继续按既有规则跳过计数，不跟随；正常父级路径仍成功。

检查输入路径的实际逐级路径，不用 resolve/realpath 跟随后再检查，也不能先 normpath 抹掉 `linked/../file` 中被访问的链接组件。本地继续使用 Windows 绝对路径/UNC 语义，远端继续正斜杠；不扩展路径或增加路径授权。补充中间 `.`/`..`、尾分隔符和盘根/UNC 测试，确保不引入隐式跟随漏洞。

根级源父链预检必须发生在目标 mkdir、暂存 open、覆盖/rename/link/replace、SCP 写入之前。upload 在取得远端资源前先查本地父级；download 在取得只读 SFTP 元数据能力后先查远端父级。SCP probe 放在该预检之后；probe 本身不写文件。进入 `_upload/_download` 的递归项也执行同样预检，并在创建目标、打开源 payload 和提交前复查涉及的源父链/叶项及目标父链/叶项。

目录无需先建立全树清单：根源父级非法必须全程零目标副作用；遍历后外部变更导致某子项检查失败则立即停止，之前已完成项按既有 partial 语义保留。保持同服务全局锁，不声称能消除外部写者的 TOCTOU。

### 5.2 本地源、目标及发布

本地 `_local_kind/_local_parents` 的同步实现可保留作为 worker 内函数，业务异步路径只通过 LocalIO 调用。upload 的普通源打开、fstat 和叶项复查应在创建该文件的远端暂存之前完成。下载的源父链复查在本地 mkdir/暂存创建前完成。目标父链/类型、无覆盖/显式替换规则全部保留。

本地无覆盖发布继续 `os.link(temp, target)`，覆盖继续 `os.replace(temp, target)`；发布工作函数只做一次发布系统调用，不夹带可掩盖成功结果的后续 unlink。loop 接管成功后更新 files/bytes 和 published：replace 成功使 owned=false；link 成功后暂存名字仍存在，owned 保持 true，独立 unlink 成功后才清除。这样取消/超时发生在发布期间，也能如实记录已完成文件；不得删除已提交目标“回滚”。

## 6. SFTP 与 SCP 的所有权收敛

### 6.1 SFTP 能力拒绝

`open_sftp` 单独捕获 ChannelOpenError：若该 lease 的 handle 仍 usable，映射固定 PROTOCOL_UNAVAILABLE，保留 handle/连接，不 invalidate，不重连，不回退；让依赖完成其已明确拒绝通道的关闭。对连接已关闭/dead 的 ChannelOpenError，或版本协商取消、超时、其他所有权不明错误，按原代际退役规则处理；外层超时仍为 OPERATION_TIMEOUT，不能吞成能力缺失。

不把所有 asyncssh.Error/OSError/SFTPError 统称 PROTOCOL_UNAVAILABLE，也不缓存一个“永远不可用”的节点状态。真实缺子系统的重复 upload/download 都稳定得到能力错误，同一连接上的并行及后续 exec 成功。保持已有 SFTP version stall 退役/恢复用例，防止修复健康拒绝时放松半开握手清理。

### 6.2 SCP 打开任务

在 `AsyncSSHSessionLease.open_scp` 内对每次 create_process 建立独立、显式持有的 Task，并通过 shield 等待。使用一个 async 包装函数创建 task，兼容依赖返回的 awaitable/context-manager wrapper；不要假定 create_task 接受任何 awaitable。所有路径只调用 create_process 一次。

| 打开状态 | 收敛规则 |
| --- | --- |
| 已返回且所有权交给调用方 | probe/send/receive 的 finally 负责过程：失败时尝试 terminate，close，限时 wait_closed；超出预算或关闭失败则精确退役原代际并等关闭 |
| pending 时外部取消或 deadline 触发 | 屏蔽后续取消；先标记并安排原代际 abort，阻止新调用复用该 handle；取消并 join 打开任务，观察其异常；若竞态中任务返回了 process，接管后 close/等待；最后等待原连接 close_task，再传播原取消/超时 |
| task 已完成但 caller 尚未接管时取消 | 同上，必须读取 task.result，不能因 task.done 就跳过清理；迟到 process 不允许进入业务传输 |
| 明确 exec/channel 拒绝 | 无 payload 重试；库已关闭且连接健康时可保留连接；缺 scp 的分类仍由原无写入 probe 完成；确实断开或未知所有权则精确退役 |

把这个规则置于 lease 内，统一覆盖 probe、上传 `-t` 和下载 `-f`；不能只在 `_probe/_scp_send/_scp_receive` 拿到 process 后增加 finally。保留 `scp -f/-t`、PIPE、encoding=None、无 PTY、路径字符校验，禁止裸递归或本机 scp 子进程。

本次过程关闭使用一个绝对清理截止点（默认当前时间加 1 秒，受 shutdown_deadline 截断），不为 terminate/close/wait 每步刷新预算。强制退役后等待 manager 现有关闭任务，沿用其 shutdown_grace/abort 收敛；不留下无人观察的 opener/waiter/诊断读取 task。重复取消仍需完成相同收尾。开通道前参数校验失败不触发 invalidate。

### 6.3 暂存与清理连接

单靠 abort 不能满足上传 SCP pending 后远端暂存删除：暂存已通过旧 SFTP 排他创建，而旧连接已不能使用。实现独立的失败收尾函数，按以下顺序执行：

1. 停止 payload/打开任务并确认其所属连接/过程已收敛；等待本地在途 I/O，接管迟到句柄/提交结果；关闭本地文件/目录和远端文件句柄。
2. 若旧 SFTP 仍有效，按一次独立清理预算删除 owned 未完成远端暂存。删除失败不吞成“已清理”；已不存在可视为暂存不存在。
3. 若原代际已退役，先关闭旧 SFTP 并幂等释放旧租约。随后仅为清理取得正常 SessionManager 租约：创建私有 cleanup OperationContext，沿用 operation_id/节点，独立 AsyncExitStack，deadline 为 `min(now+1s, shutdown_deadline)`；不新写 started/finished。清理仍走正常 TOFU、连接去重和额度，不借用过期业务 deadline，不绕过 stopping。先释放旧租约避免额度为 1 时自锁；原 context 后续 aclose 幂等。
4. 新清理租约只允许 SFTP 元数据检查和对确属本操作的暂存做一次 remove；删除前复查父链与暂存普通文件类型，不使用目标路径删除、不再次发 payload/mkdir/commit/probe。清理连接自身的开启/关闭按同样所有权规则完成，finally 关闭私有 stack。不得循环重连或重试 outcome 未知的 remove。
5. 清理连接不可建立、服务 stopping、远端断开、类型改变或删除确认失败时设置 state.uncertain；停止进一步远端动作。主错误保持原超时/取消/传输类别，不用清理错误覆盖它。正常受控故障恢复场景必须验证零暂存；不可达远端明确保留不确定边界。

这是一笔新清理元数据操作，不是重发原传输。发布确认未知时，允许清理仍存在的 owned 暂存，但不得从最终目标存在性推断成功、增加文件计数或重发 rename。已有目录/已提交文件不清理。本地暂存同样在 I/O drain、关闭句柄后单独 unlink；无主错误而清理失败时返回 LOCAL_IO_FAILED 并 partial=true，有主错误时保留主错误且标记不完整清理，不能把残留暂存报告为成功。

## 7. 阻塞本地 I/O、deadline 和终态

所有可能阻塞的本地文件调用放到 `asyncio.to_thread`：lstat/父级检查、打开与 fdopen/fstat、分批 scandir、读取、完整写入、flush/close、mkdir、link/replace/unlink。同步路径拼接、名字校验和 state 更新可留在 loop。每次 payload 块至多 128 KiB；一个操作同一时刻只提交一项本地 worker，不并发操作同一 fd，不预读/排队整文件；沿用全局锁使线程积压有界。不得交给 AsyncSSH 的本地文件重定向以绕开此适配器。

LocalIO.call 的实现顺序必须是：

1. 调度前执行 AnyIO cancellation checkpoint，再检查原 deadline；从检查到登记 task 不插 await。worker 真正开始动作前再次检查 deadline/停止标记，避免排队任务在失效后开始新业务副作用。cleanup 动作使用明确的清理分支。
2. 建立并登记 worker task，以 shield 等待；等待/收尾同时使用 AnyIO CancelScope(shield=True) 和 asyncio.shield，承受 scope 的 level cancellation 与重复 task.cancel。取消/超时到达时记录终止原因（包含退出 shield 后的有效 scope 取消状态）并禁止后续业务 I/O。不要直接 cancel to_thread task；这会丢失仍在运行的同步操作结果。退出保护范围后用 cancellation checkpoint 恢复 scope 取消或传播原 asyncio 取消。
3. 无论正常、取消、线程异常都异步 join 实际 worker。取得结果后，先调用 adopt 接管 fd/目录游标、发布成功或目录已创建的事实，再处理异常/传播取消。取消优先级保留，线程异常不能把已到达的总 timeout 改成 INTERNAL_ERROR。
4. 取消期间不能 close 同一 fd、unlink/rename 同一暂存或释放全局传输锁、租约/额度，也不能写 finished。后台 I/O 完成后，按 §6.3 清理；最后再快照并由 runner 收尾。关闭失败继续处理其他资源，不能提前跳出整个 finalizer。

`write_all` 正确处理短写；读取完成但已取消的块丢弃，不能再发送远端；写暂存期间取消则等写完成后关闭并删除；mkdir/本地发布完成后取消，先接管已发生副作用计数，停止后续业务。网络步骤和各 worker 前后都检查原绝对 deadline，尤其避免大量立即完成的 await 使定时器来不及调度。远端提交维持现有“提交一次、观察确认、未知置 uncertain”，禁止为追赶超时启动新提交。

**时限含义**：原 deadline 是停止业务的时点；结果/取消传播可等待不可强杀的已启动系统调用及清理。等待必须是异步的，事件循环和并行命令继续推进。沿用 `README.md:195` 的边界：shutdown_grace 不是永久卡死内核 I/O 的硬实时保证；不能用无限同步 join 阻塞 loop、弃置线程、提前宣告清理完成或引入可杀线程保证。有限慢 I/O 故障必须在释放屏障后有限时间内收敛；永久内核挂起仍保持明确所有者和活动调用，不能谎报零资源。

**公开边界**：不增加响应字段或泄露临时路径/底层诊断。确认提交的计数为下界；远端提交或清理无法确认时，失败响应及 finished 的 partial=true，即使 files/bytes 为 0。README 明确 partial=true 可同时表示已知部分完成和无法确认副作用，partial=false 也不证明远端进程死亡。关闭 SSH/terminate 只能证明本服务资源停止，不能证明任意目标系统中的进程已被杀；隔离 fixture 必须实际观察其可控 SCP handler 退出，真实目标仍保留既有进程边界。

## 8. 回归测试矩阵与可测目标

沿用同步 pytest 函数 + asyncio.run、现有 network guard、临时目录和假凭据。用 asyncio.Event / threading.Event 与 loop.call_soon_threadsafe 建屏障；async 测试主线程不得阻塞等待 threading.Event，不能靠固定 sleep 猜测发生阶段。所有故障测试有外层有限 watchdog；测试 finally 释放 worker/服务屏障并 join，失败也不留下线程或 fixture 进程。

| 组/测试文件 | 必须覆盖与断言 |
| --- | --- |
| P1 `test_transfer.py` | 协议 sftp/scp × upload/download × 源为普通文件/目录。祖先最近级/更高层链接均 PATH_TYPE_CONFLICT；local reparse 位、junction、symlink 与 remote symlink 元数据；全部目标 mkdir/open/payload/publish spy 为 0，目标目录未创建、旧内容未改变、无暂存，计数 0/partial=false |
| P2 `test_transfer_integration.py` | 两协议真实 Windows 本地 junction 作为 upload 源父级，普通叶文件和目录都拒绝；复用 LinkMetadata 模拟远端源父级 symlink 的双协议下载（明确模拟性质）。同树改用正常父级后成功并比较哈希；源根链接/递归链接跳过和目标父级拒绝继续通过。真实 symlink 无权限时单列原因，不能替代 Windows junction 必执行项 |
| P3 `test_transfer.py` | `linked/../file`、点组件、尾分隔符、盘根/UNC anchor；检查顺序不能折叠链接；已开始目录后父链改变，停止后续项且 partial/旧内容正确 |
| S1 `test_sessions.py`、`test_transfer_integration.py` | 真实缺 SFTP 子系统，先预热共享 SSH，再并行长 exec 与 upload/download；sftp/scp 均 PROTOCOL_UNAVAILABLE，无 fallback。失败后 handle/connection 对象完全相同、server accepted 仍为 1，长 exec 与后续命令成功；重复请求结果稳定且额度归还。传输锁使 transfer 串行，不冒称并行 transfer payload |
| S2 现有握手/关闭用例 | version 协商 stall 取消/超时仍退役；真实连接损坏才恢复新代际；旧租约清理不得退役新代际。保留 `test_sftp_handshake_cancellation_invalidates_lease`、version stall 和 stalled close 的覆盖意图 |
| C1 `test_sessions.py`、`test_transfer_integration.py` | probe / upload -t / download -f × cancel / timeout。在 create_process 未返回设置屏障；至少覆盖 channel-open pending、exec 已实际接受但回复/返回被延迟。观察原连接 close、所有真实 channel/受控 handler 结束；opener/waiter 全 join；被注入故障的打开阶段调用次数为 1（此前正常 probe 另计一次），没有重复 exec/payload/commit |
| C2 同上 | 返回 process 与取消同轮竞态、迟到成功返回、重复 task.cancel、取消时 manager 锁被占用；均接管关闭。global/node 额度为 1 时清理不自锁；后续正常传输/命令可按需建立新连接。能力健康拒绝不得走此退役分支 |
| C3 `test_transfer_integration.py` | SCP upload 已创建远端暂存后 pending 打开被取消：旧代际关闭后仅元数据清理，零最终目标、零暂存；download 零本地暂存/可重命名目录证明句柄关闭。清理重连失败、remove 确认丢失、服务 stopping 分别 partial=true，且 payload/commit 不重发；测试最终由 fixture 单独清理隔离根，不把 fixture 清理误作产品成功 |
| L1 `test_local_io.py` | 分别阻塞 lstat/scandir/open/fstat/read/write/close/mkdir/link/replace/unlink 的受控有限 worker；timeout、raw 重复 cancel、AnyIO cancel。已取消 scope 不启动 worker；打开后才取消仍接管并关闭 fd；异常路径无泄漏；短写正确、worker 一次一个、块大小有界 |
| L2 `test_transfer_integration.py` | 两协议 upload 慢本地读、download 慢本地写分别走 timeout/cancel。在 worker 阻塞期间 heartbeat 至少推进 3 次、同节点普通 exec 在测试 watchdog 内完成；终止标记到达后不再发新 payload/提交。释放屏障前 close/unlink/发布/finished/锁释放均未发生；释放后确认清理顺序、0 worker、0 暂存/句柄/租约/额度占用，健康连接不因单纯本地慢 I/O 被替换 |
| L3 本地及 transfer 测试 | 本地发布或 mkdir 已完成、返回被延迟时 timeout/cancel：实际副作用准确接管计数/审计，不回滚不重试；本地 close/cleanup 慢时仍可推进并行 exec。远端 commit 确认未知继续原 partial=true 测试 |
| H1 `test_gateway_integration.py` | SDK 经真实 HTTP 验证父级拒绝及 PROTOCOL_UNAVAILABLE 后同代际命令成功；slow-I/O 关停等待释放后审计恰一 started/finished、无活动 runner/manager 资源。取消不强求客户端收到业务结果，按审计与资源取证 |
| R1 全量 | 命令输出/过滤、TOFU/额度、两协议目录/中文空格/二进制/覆盖/链接、真实 HTTP 认证/Origin/脱敏、审计故障及 examples/lifecycle 全部回归；SCP 禁 SFTP payload，SFTP 禁 SCP；不新增网络权限 |

每个故障测试都核对：业务发送次数、目标副作用清单、已确认计数/partial、全局锁、文件/目录句柄、I/O task、SSH channel/handler、租约、manager 关闭任务及两个 semaphore 恢复。只检查本服务拥有的任务，不用整个 asyncio.all_tasks 为空断言 HTTP SDK 已全部退出。

后续 test-runner 在 Windows Python 3.14 锁定环境先跑相关测试，再跑 `uv run --locked python -m pytest -q -rs` 和 `uv build`；保存 scratch 下新日志/JUnit、实际通过数与 skip 原因。仅当打包内容/产物相关改动需要重新证明时复用现有 `scripts/verify_artifacts.py`，不扩充发布范围；不引用 TASK-006 历史数字冒充当前结果。不增加依赖、外网目标、压测或未经授权实机访问。

## 9. 六项验收映射

| TASK-007 验收原意 | 实施与证据 |
| --- | --- |
| 1. 双向双协议源父级在任何目标副作用前拒绝，正常路径成功 | §5；P1–P3 的调用顺序 spy、真实 junction、模拟远端元数据和正常哈希；区分父级拒绝与源叶链接跳过 |
| 2. SFTP unavailable 保持健康共享代际，损坏按所有权退役 | §6.1；S1/S2 同对象、单 accepted connection、并行/后续 exec 与损坏恢复 |
| 3. SCP probe/upload/download create_process pending 取消/超时无资源遗留、不重试、可恢复 | §6.2–6.3；C1–C3 的真实半开、迟到返回、额度 1、受控 handler/暂存收敛和后续新连接；不可确认远端副作用按 §7 如实报告 |
| 4. 本地阻塞 I/O offload、总 deadline/取消、并行推进、清理不抢跑及所有权 | §4、§7；L1–L3/H1 的有界故障屏障、结果接管、计数、资源和事件循环推进证据 |
| 5. 公开命令/传输/HTTP/审计契约和全量回归，无副作用重试 | §1、§7、§8 R1；README/compatibility 新证据与边界；全量独立报告 |
| 6. TASK-005/006 设计索引 | 已核验 `TASKS.md:131,151` 分别链接 `agents/designs/TASK-005.md`、`agents/designs/TASK-006.md`，当前正确；验收记录标注核验即可，不再修改已完成任务 |

## 10. 决策、风险与实施顺序

| 决策 | 背景与备选 | 选择、成本与后果 |
| --- | --- | --- |
| 逐级检查源父链 | 只查叶项漏掉链接祖先；resolve 会跟随后抹掉证据；全树预扫描增加内存且仍有竞态 | 共同规则先预检再逐项复查，复用全局锁；增加元数据调用，继续承认外部 TOCTOU |
| 仅正常 SFTP 能力拒绝保留连接 | 全异常 invalidate 已破坏并行命令；全部保留会泄漏半开协商通道 | 按明确拒绝/实际连接健康分类；少量特殊分支需要真实拒绝及 stall 两组回归 |
| SCP 未返回过程时退役精确代际 | 只有高层 create_process 无法提前持有 channel；另一方案是更换底层 session factory/依赖私有 channel 管理 | 保留现有公共依赖 API、拥有 opener，异常时 abort 原代际并 join；成本是同一旧代际在途命令可能失败、需要重新连接。健康能力拒绝不承担此成本，旧操作永不重放 |
| 本地 I/O 所有者等待真实工作 | 直接同步阻塞 loop；裸 to_thread 超时弃置会与清理竞争；子进程体系超出当前必要范围 | 线程 offload、单项有界输入、结果接管和异步 drain；取消传播/关停可能晚于 deadline，永久内核故障无硬实时保证，符合既有边界 |
| 失败清理可单次新租约 | abort 后旧 SFTP 无法清远端暂存；绕过 SessionManager 会破坏信任/额度 | 先释放旧租约、独立有界 cleanup context、只做元数据补偿；增加一次可失败连接成本，失败 partial=true；不引入传输重试或停止期间特权通道 |

无整体架构偏离，无需要用户确认的需求歧义，无需 ui-designer。验收中的资源清零针对本服务拥有的本地工作、通道、租约及可控测试进程；任意真实目标进程死亡、网络不可达后的远端删除及永久内核挂起仍沿用整体设计和现有用户文档的明确限制。不得以这些限制省略受控故障场景的实际零资源证据。

实施顺序：① 增加源父级红例与正常对照，落实预检；② 修正 SFTP 分类、实现 SCP opener/精确退役及迟到返回收敛；③ 引入 LocalIO 并替换全部同步文件调用，接入统一失败清理/必要清理租约；④ 完成 C/L/H 矩阵与现有命令回归；⑤ 补 README/compatibility 和索引核验证据，由 test-runner 执行相关测试、全量和构建，再审查与验收。不要在步骤②完成后就宣称 pending SCP 暂存已清理；它依赖步骤③的收尾实现。

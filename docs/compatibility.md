# 兼容性与验证记录

## 当前契约：五工具与交换机只读接入

调用及配置见 [README](../README.md)。`list_nodes`、`connect_node`、`execute_command`、`close_session` 保留原参数；新增 `set_switch_privilege(session_id, enabled)`，只接收会话 ID 和严格布尔值。服务器（未标系统、Linux、Windows）仍使用无 PTY 的独立 `exec`，误调权限工具返回 `SWITCH_UNSUPPORTED`，不发远端命令。本轮不增加服务器真机覆盖。

### 交互与版本查询

`os_type` 描述 CLI 风格，不是固件鉴定。交换机每个 ID 独占 SSH 连接及持续 shell（`vt100`，120 列 × 40 行）。服务端自行确认初始视图、关闭本会话分页并等到原提示符返回，不猜模板、不改持久配置。下表的分页和退出命令均为内部动作，不是客户端可调用的查询。

| 设备类别 | `os_type` / `cli_profile` | 初始视图 | 会话分页初始化 | 查询 / 正常退出 |
| --- | --- | --- | --- | --- |
| Cisco IOS | `ios` / `ios` | `名称>` 或 `名称#` | `terminal length 0` | `show version` / `exit` |
| 原生 VRP、FutureMatrix、Huawei YunShan OS | `vrp` / `vrp` | `<名称>` | `screen-length 0 temporary` | `display version` / `quit` |
| H3C Comware | `vrp` / `comware` | `<名称>` | `screen-length disable` | `display version` / `quit` |

Comware 的 `% Screen-length configuration is disabled for current user.` 仅在分页初始化中按完整成功行识别。初始化失败不发 ID。查询成功返回 `stdout` 正文和 `exit_code: null`，不以短暂静默、孤立的 `>` 或 `#` 当作结束。裸 PTY 仍有边界限制：正文行与完整提示符恰好相同、后续分片尚未到达时，无法可靠区分二者。失步时丢弃会话，不自动应答、重连或重发。只有同步且空闲时才正常退出。

### MCP 真机证据（仅限相应提交与获准目标）

每个只读会话均通过正式 HTTP MCP 客户端发现、连接，在同一 ID 连续查询版本两次并正常关闭。各阶段有重复设备，不累加为独立设备总数。

| 阶段 / 提交 | 通过范围 | 身份核验与限制 |
| --- | --- | --- |
| A · `87135d9` | FutureMatrix 原生 VRP，`standard` 1 台通过 | 经当次授权使用隔离库首次信任，未独立核实身份。 |
| B · `44224dc` | 3 台、4 个组合通过：原生 VRP 和 YunShan 各 `standard`；同一旧 IOS 分别 `legacy-ctr`、`standard` | 原生 VRP 与 IOS 对照已有 OpenSSH 公钥及隔离信任库。YunShan 经当次授权比对历史 RSA 采集值，非带外核验。H3C 明确跳过，B 仅部分覆盖。 |
| C · `8e32099` | 原生 VRP、YunShan、旧 IOS 各 1 台，均 `standard`，3 台通过 | 经当次授权首次信任，未独立核验。首次 VRP 退出后同步标志断言不当，改为退出前查同步、退出后查连接释放，单独获准补验通过。未回归权限、旧档或 H3C。 |
| D · `cf8796e` | 原先未覆盖的 4 台旧设备分别通过，详见下表 | H3C 此次另获授权，不回填 B。仅验证只读操作，未测升降权。 |

B 和 C 中，原生 VRP 与旧 IOS 实际协商 AES-256-CTR，YunShan 为 AES-256-GCM。各次版本正文未见回显、提示符、分页残留或串流，验证了关闭、资源释放和审计脱敏。**只有 B** 在一台旧 IOS 上额外实测 `user → privileged → user`：服务端仅响应一次索密，两次 `changed: true`，恢复用户态；特权态未执行查询或配置。不是对 C 提交的权限实测，也不是对其他设备、命令或固件的保证。以上授权不延续至新的验证。

### 旧设备：四类证据分别看

**历史采集。** 采集客户端曾与两台 IOS 协商 group14 / AES-256-CBC，与一台 H3C 协商 group14 / AES-128-CBC，与另一台 IOS 协商 group1 / AES-256-CBC；均为 SHA-1 版 KEX 和 `hmac-sha1`。设备广告是候选列表，不是最终协商值。例如最后一台只广告 group1 和 `ssh-rsa`，但有多个 cipher 和 MAC 候选。历史采集既不是 MCP 验收，也不是可信指纹来源。

**库能力与节点策略。** 锁定的 AsyncSSH 2.24.1 支持这三种组合，但默认不启用 AES-CBC 或 group1。默认客户端连接仅提供上述 CBC 的回环端，或仅指定 CBC 连接只提供 group1 的回环端，均在认证前协商失败。`ssh_profile` 只作用于一条连接，不改变终端模板、主机签名策略、其他节点或服务器。

| 节点档位 | 客户端约束 | 验证边界 |
| --- | --- | --- |
| `standard` | 库默认算法 | 默认模拟端为 ChaCha20-Poly1305 |
| `legacy-ctr` | 仅 AES-CTR（256、192、128） | 默认模拟端为 AES-256-CTR |
| `legacy-cbc` | IOS / VRP 风格，仅 `aes256-cbc`、`aes128-cbc`，优先 256；KEX、MAC 沿用库默认值 | D 覆盖 IOS 和 Comware，不推断其他 VRP 设备 |
| `legacy-kex` | 仅 IOS，固定 `diffie-hellman-group1-sha1` / `aes256-cbc` / `hmac-sha1` | VRP（含 Comware）连接前拒绝；不是通用兼容档 |

**本机回环。** `tests/test_switch_profiles.py` 验证标准档和 CTR 档在受限 IOS 端均能协商 group14-sha1 / AES-128-CTR / HMAC-SHA1，对仅 CBC、仅 group1 或仅截断 MAC 的相应反例则拒绝。`tests/test_switch_integration.py` 的 `test_legacy_restricted_sample_HTTP_round_trip` 用真实 AsyncSSH 和正式 HTTP MCP 客户端：`faf6c57` 覆盖 CBC 三例，`cf8796e` 加入 K1，四例均完成登录、分页、两查和退出。每例仅提供下表对应的一种 KEX、cipher、MAC；握手成功且双端收发参数匹配，不是完整广告重放。C1/C2 是分别运行的相同能力样本。仅 K1 模拟端限制临时密钥并确认选中 `ssh-rsa` 签名，不能据此推断真机签名。

**D · HTTP MCP 真机实测（`cf8796e`，4/4）。** 下表取自本次连接的 KEX 事件和双向 cipher / MAC，不沿用历史值。四台主机公钥类型均为 `ssh-rsa`，**主机签名算法均未知**。三台 IOS 的已有 OpenSSH RSA 公钥及节点指纹均匹配；H3C 当次经授权仅比对历史 RSA 指纹，**未独立核验身份**，不能作为后续信任依据。

| 设备代号 | 节点档 / CLI | 实际 KEX | 双向 cipher / MAC | 同一 ID 两次查询（每次正文） | 退出 |
| --- | --- | --- | --- | --- | --- |
| IOS-C1 | `legacy-cbc` / `ios` | `diffie-hellman-group14-sha1` | `aes256-cbc` / `hmac-sha1` | `show version`，2767 字符、63 行 | `exit`，已释放 |
| IOS-C2 | `legacy-cbc` / `ios` | `diffie-hellman-group14-sha1` | `aes256-cbc` / `hmac-sha1` | `show version`，2680 字符、64 行 | `exit`，已释放 |
| H3C-C1 | `legacy-cbc` / `vrp` + `comware` | `diffie-hellman-group14-sha1` | `aes128-cbc` / `hmac-sha1` | `display version`，409 字符、13 行 | `quit`，已释放 |
| IOS-K1 | `legacy-kex` / `ios` | `diffie-hellman-group1-sha1` | `aes256-cbc` / `hmac-sha1` | `show version`，2763 字符、65 行 | `exit`，已释放 |

每台仅连接一次，均完成上列对应的分页初始化，返回 `user` / `whitelist`。8 次正文均无回显、提示符、分页残留、截断或超时，`stderr` 为空、`exit_code: null`。17 次工具调用均有成对脱敏审计，SSH、会话及容量已释放。未测 D 设备的权限切换、其他命令或故障注入；原 TCP 拒绝目标未重试，不推断其余未抽测资产可用。

### 风险与撤销

所有档位均默认首次信任，无需配置 `host_key_sha256`。请在可信网络中首次连接；SSH 认证成功后，服务自动将主机公钥保存到 `known_hosts`。后续公钥与记录不一致，或与节点上显式指定的指纹冲突时，在密码认证前返回 `HOST_KEY_CHANGED`，不覆盖记录，不自动降档。

固定主机身份不能消除 CBC、旧 SHA-1 组合及弱 group1 的风险。仅为确需兼容的节点启用；上游已对部分有限域 DH 支持发出弃用警告，升级依赖或更换运行平台后要重新验证。

撤销时保留可信指纹和信任记录，移除节点的 `ssh_profile` 或改回 `standard`；停止接入则移除节点。核对清单热更新已成功（无效候选整批回退），旧 ID 退役，在途操作按原规则收尾；新连接按新策略重新协商，可能失败。`test_real_legacy_profile_hot_update_retires_ID_and_renegotiates` 与 `test_mixed_node_profiles_keep_negotiation_and_rejection_isolated` 分别验证退役和多档隔离。

### 本地复验入口

Windows / Python 3.14 下串行运行，确保开发端口 `127.0.0.1:5002` 空闲。只用回环模拟 SSH、临时凭据和独立工作目录，不读取部署清单。`tests/test_examples.py` 覆盖公开样例与 README 的服务器、IOS 调用；`tests/test_switch_*.py` 覆盖三种终端交互、权限、分片、并发、审计、超时及清理。故障注入和并发压力只在本地进行。

```powershell
uv sync --locked --python 3.14
uv lock --check --python 3.14
$work = New-Item -ItemType Directory -Path (Join-Path $env:TEMP (New-Guid).Guid)
uv run --locked python -m pytest -q -rs --basetemp "$work\tests"
uv build --out-dir "$work\dist"
$wheel = (Get-Item "$work\dist\*.whl").FullName
$sdist = (Get-Item "$work\dist\*.tar.gz").FullName
uv run --locked python scripts\verify_artifacts.py --wheel $wheel --sdist $sdist --output-dir "$work\verify" --offline
```

`--offline` 要求本机已有依赖及构建缓存。验证脚本分别安装直接构建的 wheel 和由 sdist 重建的 wheel。核对 `result.json` 中两个环境的安装来源、CLI、五工具 HTTP、服务器 `exec`、标准 IOS 终端与权限切换、审计和清理结果。每个安装环境还须分别通过 IOS CBC、Comware CBC 和 IOS KEX 三个受限回环样本（两台同能力 IOS CBC 共用一个样本），每例两次版本查询并正常退出。安装或协商成功本身不算通过；产物回环不能替代 D 真机验证。

---

**以下为历史记录。** “当前”“本次”仅指所在章节的任务和执行时间。早期文件传输、两工具、四工具说明及旧测试计数不代表现行契约。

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

**历史步骤（TASK-011 起退役，不再执行下列传输步骤 3/4/6）：**下面保留原 TASK-006/007 的实机计划而非当前功能说明。当前版本只按文末 TASK-011 的两工具步骤验证；上方传输矩阵同为历史未实测记录。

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

## TASK-010 inventory 实施验证（2026-11-11）

本次为 `task/TASK-010`、设计提交 `958cde9` 后的**未提交实施工作区自测**，不是独立 test-runner 验收。实际为 Windows 11 10.0.26300 x64、CPython 3.14.8 / MSC v.1944；仓库 D: 与测试 scratch C: 均为 NTFS。沿用现有 `.venv` 与锁定依赖，没有联网、安装依赖/WSL/Docker 或访问外部主机。真实 HTTP/SSH 均限制在测试 fixture 授权的 loopback 端点，不代表真实 Linux/Windows SSH 服务器。

### 逐平台证据与标准 7

| 平台/项目 | 本次实际后端、证据及结论 |
| --- | --- |
| Windows 核心 | `test_inventory_reload.py`、`test_inventory_sessions.py`：严格 split/legacy 候选、环境独立快照、不可变 generation、started 前绑定、全出口释放、metadata 复用、八类连接字段换 revision、同名跨代额度、旧 reservation/flight、精确 retire/reaper 和 25 代资源收敛。全量 suite 同时保留原 1198 项（未删测试）。 |
| Windows 原生目录事件 | **实际 OVERLAPPED ReadDirectoryChangesW**：`test_W3_real_native_events_identity_and_idle_cancel[win32]` 用中文 basename 实际创建/写/rename-old/new/os.replace/delete，逐次直接 poll 收到 DIRTY；没有候选 worker 或内容轮询参与这一 adapter 证据。`test_W3_real_native_trigger_without_periodic_and_parent_rebuild[win32]` 在已知启动采样之后把 periodic 间隔调至 10000 秒，实际 replace 后 1.9 秒内发布，验证真实通知而非周期兜底。 |
| Windows 兜底/重建 | 上述真实控制器用例把父目录移走、同路径重新创建，确认旧 handle 不再可信，重新注册、最终 C 内容发布且旧 adapter 正常关闭。`test_W1_stable_content_hints_and_rescan` 的丢 hint、去抖/风暴、相同 mtime/大小、replace、prepare 间隙，以及 overflow/身份丢失、重建超时/任务故障均为**明确的控制器替身/注入**证据，不称作内核真实 overflow。 |
| Windows 取消/资源 | **实际独立 Python 子进程** `test_W4_real_subprocess_repeated_idle_shutdown_resources[win32]`：30 轮 start/close（空闲未决 IO 与同轮写入/stop 交替）、无需额外通知即正常退出码 0；每轮 adapter HANDLE/event 清空，热身后 `GetProcessHandleCount` 不增长，无新增 native 等待线程、pending 保留表为空，仅主 asyncio task。父测试有 20 秒 watchdog 与 finally kill/wait/管道关闭；通过路径未用强杀充当正常关闭。 |
| Linux 核心 | **未执行真实 Linux 测试**；只有 Windows 上的平台无关解析/核心证据。原生 POSIX 绝对路径测试在本机独立 skip，不用修改 sys.platform 冒充 POSIX。 |
| Linux inotify 事件/取消 | **未执行**；真实 Linux adapter 与子进程节点独立 skip。仅 inotify batch 解码、EAGAIN/EINTR/错误等边界使用明确替身；不能由这些替身推导 inotify 注册、fd 资源或实际取消可靠性。 |
| Linux 兜底/重建 | **未执行真实 Linux 控制器测试**；对应 native controller/rebuild 节点独立 skip。没有 Linux 发行版/WSL/Docker，不自行安装或连接。 |

因此仅交付已验证的 Windows 本地 NTFS 原生监视与核心；**标准 2 的 Windows/Linux 双平台可靠自动监视不能标记为全部满足**。Linux 运维保证暂为修改后重启生效；实现代码存在与实际验证不足分别记录。任何平台后端不可用、目录恢复失败或任务异常，运行时禁止继续自动发布、保留最后有效 generation，记录 WATCH_UNAVAILABLE/WATCH_DEGRADED，修复后重启。未知平台同样静态降级；没有新增手动控制面，也不退为纯轮询后声称成功。

### 其余标准的本次证据

| 标准 | 实际证据 |
| --- | --- |
| 1 配置/迁移/服务边界 | 两个 example 实际复制加载及继承回归；`C1/C2` 的互斥来源、路径三基准、空组/严格候选和独立环境；`H1[split,legacy]` 保持同一真实 HTTP/SDK 会话，split service 被写成非法 bytes 仍不重开，legacy 已知服务节改为错误类型仍不采纳，.env 改动不进入下一代认证。README 明确 known_hosts 不参与迁移。 |
| 3 完整候选/失败安全 | 复用原 strict/extra=forbid/重复键/秘密/密钥导入/encoding 解析器，新增两模式非法输入矩阵；Endpoint 错误在 pool 离线 prepare 拒绝；半写/缺失/key 后恢复由 worker 测试证明旧代不变。候选失败不建连、改 trust 或安装秘密。 |
| 4 原子 generation/入场 | G1 在 started 屏障中换代，旧操作仍是旧 host；未知节点不会因后来新增而突然存在；immutable catalog/index/revisions 拒绝原地写；H1 并行长命令留在 A，新命令到 B，同一 SDK session 和固定 service 对象身份不变。 |
| 5 资源与旧清理 | P1/P2 的 quota=1 跨代排队、旧 reservation 兑现、独立 flight、迟到 invalidate 不清新映射、reaper 及幂等 shutdown；T1 双协议上传 error/cancel × 替换/删除：A 创建暂存后发布 B，A 连接失效，清理只重连 A，B 同名暂存诱饵 bytes 保留且 B 从未接入，无 payload/commit 重放、双额度归还。双协议下载 error/cancel 保留 A payload、仅清本次本地暂存、不触及 B。 |
| 6 脱敏/信任 | 三审计目的地单调秘密并集、旧/新秘密、固定 ReloadRecord 投影；线程 append 屏障后 epoch guard 失效时零发布/零秘密扩展。真实 T1/H1 在 publish 前后比较 known_hosts bytes，未发生真实新端点连接之前完全相同；后续 B 握手新增 pin 仍为原 TOFU 契约，不是 reload 改 trust。 |
| 生命周期 | 真实 adapter 在 McpAdapter/HTTP 构造失败前已启动，finally 关闭；worker 有限线程屏障证明 shutdown 等其结束、没有迟到发布；队列中尚未执行的本地工作被 stop 封存。未知后端/首个注册失败/身份失败、worker/pump 异常及有限重建使用替身，Windows 极端永不完成取消只用替身证明 false 与强引用保留，**不称为无泄漏成功**。 |

### 命令、精确结果与缺口

最终执行（均有外层 240 秒 watchdog，未触发；pytest basetemp/JUnit/stdout/stderr 全在当次 `$env:PI_SCRATCH_DIR`）：

```powershell
.\.venv\Scripts\python.exe -m pytest -q -rs -o junit_family=xunit1 --junitxml "$env:PI_SCRATCH_DIR\task010-full-final.xml" --basetemp "$env:PI_SCRATCH_DIR\task010-full-final-tmp"
uv build --offline
git diff --check
```

全量 **退出 0，1344 passed、7 skipped、0 failed，66.93 秒，无 warnings**；总计 1351 项，相对原 1198 项增加 153 项，旧测试未删除。7 skips 为两个既有 Linux PTY、既有 POSIX flock/权限、新 POSIX 配置路径、Linux 真实 native events、Linux 真实取消/资源子进程及 Linux 真实 controller/rebuild。全量日志 `task010-full-final.log`、`task010-full-final.err`、JUnit `task010-full-final.xml`。离线构建 **退出 0**，生成 0.1.0 wheel/sdist，日志 `task010-build.log`；已直接检查两个包均含 inventory.py/reload.py/inventory_watch.py。沿用原 uv_build 打包范围，example 文件仍是源码仓库交付，不在 wheel/sdist；本次没有更改打包范围或重做隔离安装 smoke。`git diff --check` 退出 0。`config.inventory.json` 被既有 ignore 规则覆盖，`config.inventory.example.json` 不被忽略。

先前自测暴露 Windows CPython 3.14 的 path.stat 与 fstat 的 ctime 含义不同：稳定采样已改为同 API 内前后比较 ctime，跨 API 比较身份/模式/大小/mtime；不削弱双 bytes 稳定样本。首次全量的两个适配失败（split 样例与 frozen Catalog 的故障注入）已修复。审计子进程状态文件曾出现短暂 PermissionError，有限状态读取现可重试；另一次定向运行出现既有 PIPE helper 在等待输入时异常退出 1、未复现，独立重跑为 12 passed/2 skips，最终全量全过。此项保留为测试环境间歇风险，不将单次重跑包装成已查明根因。

仍未验证：Linux 所有原生/资源/恢复路径、真实权限撤销/ACL、真实内核 overflow、网络共享、宿主强杀/永久内核 IO，以及外部 SSH 目标。正常 NTFS 取消已实测，不代表 CancelIoEx 永远立即完成；异常不收敛明确 WATCH_SHUTDOWN_INCOMPLETE 并保留内核内存至进程退出。合法中间 JSON 无事务保证；秘密单调并集会增长，有限慢本地/审计 IO 可延长最终结算，硬退出仍需外部进程管理。独立 code-review/test-runner 及用户验收尚未执行。


## TASK-011 两工具中间版本实施自测（2026-11-13）

本节为 `task/TASK-011`、设计提交 `c97ec62` 后的**未提交工作区开发自测**，不替代独立审查、test-runner 复验或用户验收。上文 TASK-006/007/009/010 的历史证据保持原样；传输相关历史记录不是当前可用功能。当前仅 `list_nodes`、`execute_command(name, command)`，没有逻辑 session_id、connect/close 或最终四工具。专用 upload/download、SFTP/SCP 与 LocalIO 运行面已删除，不保留隐藏兼容入口或自动降级。

实际环境：Windows 11 10.0.26300 AMD64、CPython 3.14.8 / MSC v.1944，现有 `.venv` 中 mcp 1.30.0、AsyncSSH 2.24.1、bcrypt 5.0.0；manifest/uv.lock 无改动，无独立传输依赖可删。未安装/升级依赖、联网或连接外部节点；加密 OpenSSH 私钥认证继续使用 bcrypt 并通过。

| 当前契约 | 本次实际证据 |
| --- | --- |
| 无状态真实 HTTP | 官方 SDK initialize/list_tools/list_nodes/ping，httpx 双向 hooks 无 Mcp-Session-Id，JSON 响应；禁 keepalive 后通过 ASGI scope.client 端口实测至少六个 TCP 连接。退出 A 后全新 SDK/HTTP 客户端 B 可继续执行不同命令，SSH 健康 handle 复用，两个命令各执行一次。 |
| 安全/协议分层 | 每请求 Bearer、精确 Origin、Host、路由/方法、畸形 JSON/params、协议/媒体错误与业务信封保持；旧 ID 不具有授权作用。GET 独立 SSE 主动断开、DELETE 405、Last-Event-ID 400；真实 SDK 默认 body 上限恰好边界成功、超一字节 413 且不泄露正文。 |
| 退役工具无副作用 | 两个名称带完整旧参数、缺参和恶意额外字段，sftp/scp 仅为负向字面量：HTTP200、INVALID_ARGUMENT、data=null、完整双表示。独立 sentinel 文件/目录树 bytes/集合不变，零 acquire/连接/命令；在途 long 和后续 after 各一次、健康连接不变、额度/绑定/lease 归还、审计成对，四计数不再输出。 |
| 安全拒旧 | inline/split service 按键存在性拒绝 300/0/false/null/字符串/对象/数组及混合未来键；CLI 退出 2，尚未构造运行期，不回显值。legacy parse 拒旧而 limits=false 的忽略语义保留；split inventory limits 仍为 CONFIG_SCHEMA_INVALID。实际原生 replace 候选拒绝后 generation/catalog/秘密/活连接/固定服务对象/trust 不变，删除旧键后正常发布并继续命令。该测试把周期重扫间隔调为 10000 秒，观察真实 native hint，不把手动 reload 或纯轮询算通过。 |
| 命令旧代归属 | 将旧传输清理的通用断言迁为 error/cancel × 删除/同名换端点的真实命令 cleanup 屏障。旧 context/lease 留在 A，B 的健康 handle 不被迟到 invalidate/release 关闭；旧命令归还自己占用的跨代共享额度，重复释放不重复归还，最终 bindings/leases 清空且 finished 一次。 |
| exec opener | channel-open 确认延迟／真实 process 已接受但延迟交付 × 取消/期限。包装正常传播取消；仅连接级兜底，无通道或 opener 泄漏、不重放，后续显式命令可重建。不声称实现 TASK-012 的单通道 force 隔离或抗吞取消 opener。 |
| 认证、审计、inventory | password/encrypted_key × file/console/both 网关、原命令/策略/TOFU 矩阵保留；operations 的失败参数从退役码改为 EXECUTION_FAILED，仍覆盖双端 started/finished、真实结果/warning/后续熔断。原生 Windows OVERLAPPED 事件、父目录重建和真实子进程取消资源测试继续通过；生产 watcher 未改为轮询。 |

### 混合断言迁移台账

| 原覆盖 | 本阶段去向/处理 |
| --- | --- |
| transfer integration 并行长 exec→失败调用→后续 exec | `test_retired_tools_do_not_disturb_inflight_command`；保留原健康 handle/连接、一次执行和额度归还，增强零业务 I/O 与新 HTTP 客户端复用。 |
| transfer integration SCP pending 的通用取消/期限/不重放 | `test_real_exec_pending_open_converges_without_replay`；专用 probe/payload/commit 删去。 |
| gateway 四工具/认证/三目的地 | `test_two_tools_http_ssh_audit` 精确两工具，保留原串/双流/EOF/no PTY、UTC/唯一 ID/审计双端/脱敏，补认证后 pin；拒绝请求、重启 env/规则/TOFU、认证失败和 shutdown 资源检查保留。 |
| gateway LocalIO worker | 专用测试删除；通用清理完成前不可 finished/退出由命令 shutdown、inventory cleanup 屏障、sessions stubborn-reader/重复取消和 audit 慢 I/O 保留。 |
| inventory 两组传输 T1 | `test_old_command_cleanup_keeps_original_generation` error/cancel × 删除/换端点四例矩阵；H1 split/legacy 改为同一 SDK 客户端且 ID=None，原生更新/在途 A/新 B、冻结 env/service、trust、worker 退出与 prelisten failure 保留。 |
| sessions SCP 两项 | 删除专属 Process/入口；保留 exec 半开/重复取消、`test_invalidate_old_generation_does_not_retire_new_generation`，未保留 _retire_and_wait。 |
| operations/audit/public models/config | TransferCounts/DTO 专用测试删除；两个通用 finished 故障参数矩阵改 EXECUTION_FAILED；全部秘密来源改用 command/name/group/tags 承载，旧路径/协议/递归/覆盖投影拒绝且双端零写入；其余严格配置/公开模型断言保留并增拒旧/退役缺席检查。 |
| HTTP/fixture/专用文件 | 精确两工具，删除传输正向 schema 与持久 HTTP session 假设，保留发现 ALL/AND/all/*/顺序/1024 节点双表示和安全矩阵。ssh_service 只删 sftp_factory/allow_scp，不扩网络权限；transfer.py/local_io.py 及三个专用测试文件整体删除。 |

### 精确自测结果与证据

证据根为 `C:\Users\charleskang\.pi-desktop\scratch\11cb99ff-4809-4885-ae7d-060607e5286c`；pytest 使用 `.venv\Scripts\python.exe -B -m pytest`、`-p no:cacheprovider`、xunit1，全部 basetemp/JUnit/log 均在此根。定向文件清单与命令遵循任务设计 7.4；无新增排除项。

- 定向：退出 0，**691 passed、0 failed、0 skipped，29.24 秒**；`task011-targeted-final.log/xml`。
- inventory/native：退出 0，**142 passed、0 failed、4 skipped，11.73 秒**；`task011-inventory-final.log/xml`。四项 skip 为 POSIX 路径、Linux controller/rebuild、Linux 原生事件、Linux 取消资源。
- 最终全量：退出 0，**1173 passed、0 failed、7 skipped，52.81 秒，无 warnings**；`task011-full-final.log/xml`。七项 skip 为上述四项、两项 Linux PTY 和既有 POSIX flock/权限。1180 项总量减少来自退役矩阵收敛，不能与历史 1351 项直接比较通过率；有效断言迁移见上表。
- 首轮开发自测的适配失败如实保留：定向 679 passed/11 failed（新增 pin 前置检查误读不存在文件、opener 使用错误测试 Sink、样例尚有退役键）；inventory 138 passed/4 failed/4 skipped（新增测试误把本来跨代共享的 quota 当作独立 quota）。已修正测试/样例，未为通过测试修改现有 SSH 所有权或 native watcher。证据为 `task011-targeted-initial.*`、`task011-inventory-initial.*`。
- `uv lock --check --offline`、`uv build --offline --out-dir <scratch>\task011-dist` 均退出 0；新 wheel/sdist 为 0.1.0，未使用历史 dist。归档路径/敏感文件/entrypoint/版本及成员检查通过，两包不含退役源码/编译模块，仍含 commands/ssh/inventory/reload/inventory_watch，所有包内 Python 源 bytes 与工作区一致。`task011-lock-final.log`、`task011-build-final.log`、`task011-members.log/json` 保存输出、成员与 SHA-256；`git diff --check` 通过。
- 产物验证脚本已改为无状态两工具并拒绝退役归档模块，合成归档契约测试通过；**本轮未执行双产物隔离安装 smoke**（未授权安装，留后续验证），不将脚本维护或历史安装记录冒充新安装证据。

### 当前实机步骤与剩余限制

1. 管理员使用授权测试节点启动当前版本，删除旧 transfer_timeout_s；通过实际客户端官方初始化/发现，确认仅两工具、无 session 头和每请求 Bearer。
2. 仅执行授权的无害默认 shell 命令，验证原串/无 PTY/EOF、双流、退出码/编码和审计；断开后结果未知不要自动重发。换 HTTP 连接和新客户端后再次显式调用。
3. 独立核验并记录真实 TOFU/换钥流程、native inventory 更新与拒旧恢复；保留原固定服务字段重启边界，不运行历史文件传输步骤。

**待验证而非通过：Pi-Desktop 实际 MCP 接入、实际 Linux/Windows SSH 目标、Linux 真机（包括 inotify、PTY、资源与恢复）**。仅 Windows 本地 NTFS 与隔离 loopback HTTP/SSH 有本次证据。真实 ACL 撤销/内核 overflow、网络共享、宿主强杀/永久内核 IO 等边界仍未验证。HTTP 无状态不保证跨 POST 取消路由或断开后获取结果；旧 lease/flight、16/4 额度和 300 秒连接 idle 均按本阶段保留，TASK-012/013 未提前宣称完成。

## TASK-012 四工具契约更新与待验证范围（2026-11-13）

最终验收对应审查完成提交 `4dc8df0`：独立 test-runner 在下述 Windows / Python 3.14.8 / uv 0.13.0 环境执行 `uv run --locked python -m pytest -ra`，退出 0：**1242 passed、0 failed、7 skipped，55.15 秒**（共 1249 项）。`uv build` 成功生成 0.1.0 wheel/sdist，`git diff --check` 通过；验收运行前后全部 96 个 tracked 文件的 SHA-256 均无变化。最终日志位于下述本会话证据根：`TASK-012-acceptance-pytest.log`、`TASK-012-acceptance-build.log`、`TASK-012-acceptance-diffcheck.log`；此前实施阶段结果保留如下。

此前实现阶段对应 `task/TASK-012` 核心实现提交 `2d793c4`。独立测试代理在 Windows、Python 3.14.8、uv 0.13.0 下执行 `uv run --locked python -m pytest`，退出 0：**1241 passed、0 failed、7 skipped，53.83 秒**（共 1248 项）；验证前后代码无变化。`uv build` 成功生成 0.1.0 wheel/sdist，`git diff --check` 通过；构建成功不代表产物已安装运行，也不表示发布新版本。实施自身最终自测为 1241 passed、7 skipped，51.99 秒，与独立复验分别记录。

本会话证据根为 `C:\Users\charleskang\.pi-desktop\scratch\81d947f6-8586-456e-9f7a-ed6a0275a17d`：独立全量日志 `TASK-012-independent-pytest.log`，实施报告 `TASK-012-implementation-report.md`，实施最终日志 `TASK-012-final-complete-pytest.log` / `TASK-012-final-complete-build.log`。7 项 skip 均为 Linux/POSIX 专属：两个 Linux PTY、POSIX 配置路径、Linux 原生事件、Linux 原生取消/资源、Linux 原生控制器/重建、POSIX flock/权限；没有将这些跳过项计为通过。

契约已更新为 `list_nodes → connect_node(name) → 保存 session_id → execute_command(session_id, command) → close_session(session_id, force=false)`。公开 schema 严格禁止额外字段/连接覆盖，execute/close 缺 ID 为业务 `SESSION_ID_REQUIRED`，旧 name-command 入口停止支持。session_id 是固定归属物理 SSH 连接的随机句柄，不是身份隔离、Mcp-Session-Id 或持续 shell；每命令独立 exec、目标默认 shell、无 PTY、stdin EOF，不保留 cd/env。默认每连接 10 ID、每 name 跨 revision 5 连接，包含分配/建连预留、旧代和 closing；健康优先复用、无容量立即失败，50 只是可配置默认值乘积。

每 ID idle 默认 1800 秒，从创建提交/已尝试 exec 的最终资源及审计结算点计时，忙碌清理暂停；keepalive 间隔 15 秒、count 3 不续租。normal close 不取消 BUSY；force 只局部收尾，预算内未确认则 SESSION_CLOSE_FAILED，closing/未关闭物理资源继续占位；不保证远端进程死亡，未知结果不得自动重放。metadata reload 保 ID/idle，连接身份变化禁止旧 ID 新操作，已入场旧任务排空。四工具业务失败为 HTTP 200 的完整 CallToolResult 信封/isError；安全 HTTP 与畸形协议错误保留标准处理。TOFU、过滤、双流输出上限、审计门禁/脱敏及原生父目录监视继续适用。

配置样例采用 `connect_timeout_s=15`、`command_timeout_s=60`、`max_output_bytes=1048576`、`shutdown_grace_s=5`、`max_sessions_per_connection=10`、`max_connections_per_node=5`、`session_idle_timeout_s=1800`、`ssh_keepalive_interval_s=15`。`transfer_timeout_s`、`idle_connection_s`、`max_concurrent_operations`、`max_operations_per_node` 出现即拒启动，legacy 候选同检，不自动映射。默认 HTTP 示例只展示工具并发现节点，不自动选择首节点连接/执行，不读取真实 .env。

| 证据层级 | TASK-012 本轮实测与待验证范围 |
| --- | --- |
| 替身/模块与确定性竞态 | 已随独立全量通过：四 DTO/schema 与默认/拒旧（`tests/test_public_models.py:107`、`tests/test_config_input.py:337`、`:355`）；10×5 / 改配 2×3 容量（`tests/test_sessions.py:163`）；60 个并发 connect 在认证屏障前保留 50 个预留、10 个立即拒绝（`:387`）；18 个不同 ID 的 worker 全部进入屏障才释放、同 ID BUSY、normal close 不取消（`tests/test_session_lifecycle.py:66`）。假时钟独立 idle/精确到期/最后连接 closing 占位（`tests/test_sessions.py:312`）、finished 审计暂停 idle（`tests/test_session_lifecycle.py:154`）、顽固 reader 保额与 B 推进（`:256`）均为模块替身证据，不冒充真实协议窗口。 |
| 真实 loopback HTTP / 官方 MCP SDK | 已通过实际 HTTP/SDK 四工具流程、两次 connect 返回不同 ID、换 HTTP/SDK 客户端继续使用原 ID、无 Mcp-Session-Id（`tests/test_session_http.py:96`）。原始合法 tools/call 的缺/错 ID、旧入口、额外字段、容量及非零退出保留 HTTP200/双表示/完整信封（`:43`）；三窗口 force 与 B 隔离（`:128`）、已读前缀与取消信封（`:254`）、超时/输出上限/过滤/认证/TOFU 失败（`:187`）通过。handler/DTO/序列化错误兜底为明确故障注入（`:229`）；既有 HTTP 安全与畸形协议测试随全量通过，不将业务 HTTP200 推广为安全/协议错误的状态码。 |
| 隔离 SSH 协议 fixture | `tests/test_session_protocol.py:24` 实测三个窗口（channel-open 确认前、exec 确认前、exec 已接受但迟到返回）× force/timeout/request 共 **9 个参数化用例**。fixture 持有真实 SSH 确认屏障：channel 确认前停止后零 exec，其他窗口至多一次、无自动重放；同一原 transport 的 B 在途与后续命令成功，迟到 opener/channel/process/readers/worker 结算，未确认终态保留 closing/额度。`:184` 另以真实连接的 wait_closed 屏障验证最后 ID 删除后物理额度继续占用；`:154` 在实际静默 SSH fixture 观察 keepalive 报文、不续 ID idle，并实际断线验证拒绝；`:130` 验证原串、no PTY、stdin EOF、双流和独立 exec channel。fixture 确认/回包观察使用测试专属 hooks，不证明外部 Linux/Windows shell 的 cd/env 或远端进程死亡。 |
| 最终验收新增真实断线回归 | `tests/test_session_protocol.py:219` 的 `test_real_disconnect_stops_both_inflight_IDs_and_releases_old_physical` 随最终全量通过：真实 fixture 服务端断开 A/B 在途共享 transport，两个结果均为 EXECUTION_FAILED 并保留双流前缀，finished 各一次；旧 ID 失效、无自动重放，仅显式 connect 创建新 physical，旧 worker/opener/readers/finalizer/连接资源结算且旧容量归零。此项为此前 1241 passed 增至最终 1242 passed 的新增用例，仍属于隔离 SSH 证据。 |
| 实际 Windows 原生目录事件 | 已通过本轮实际文件原生替换与双隔离 SSH 目标链路：`tests/test_inventory_integration.py:26` 的 split/legacy 下，身份变化拒绝旧 ID 新操作，旧 BUSY 命令仍在 A 排空，新 connect/命令到 B；`:133` 保留旧 cleanup 归属；`:232` 用实际原生 replace 验证拒旧恢复及 metadata 保 ID/physical/trust。metadata 保 idle、跨 revision/closing 容量和迟到 finalizer 另由模块测试 `tests/test_inventory_sessions.py:61`、`:86`、`:110` 证明。Windows ReadDirectoryChangesW、父目录重建及真实子进程取消/资源回归随全量通过（`tests/test_inventory_watch_native.py:187`、`:234`，`tests/test_inventory_watcher.py:242`）；注入 overflow 不称实际内核 overflow。 |
| 审计 PIPE 基线回归 | 已查明既有 PIPE EOF 是夹具 reader 向队列发布后尚未退出、父线程误判并 kill helper 的竞态，发生在 25 秒 watchdog 之前，非 watchdog 超时。`tests/test_audit_console_process.py:207` 有限 join 后才判断阻塞；`:395` 确定性回归保持 reader 发布后未退出，断言不误杀 helper。真实长行 PIPE console/both 与该回归随最终全量通过；未修改历史 TASK-010 的当时记录或削弱产品审计保证。 |
| 真实 Linux 环境 / inotify / PIPE/PTY | 未提供本轮真实环境，待验证核心、原生事件/取消/资源/恢复及终端；7 项平台 skip 不提供 Linux 实测证据，Windows 替身不证明 Linux。继续仅承诺修改后重启生效，不宣称双平台自动监视已验证。 |
| 真实 Linux SSH 目标 | 未提供授权外部目标，待核验默认 shell、多行/中文/encoding、独立 cd/env、无 PTY、stdin EOF、认证/TOFU、MaxSessions、keepalive/断线和远端取消边界；隔离 SSH 协议测试不替代实机。 |
| 真实 Windows SSH 目标 | 未提供授权外部目标，待核验实际 OpenSSH/默认 shell/版本、命令语法和 encoding、独立 cd/env、无 PTY、stdin EOF、认证/TOFU、通道限制及取消边界，不能由隔离 AsyncSSH fixture 推断。 |
| Pi-Desktop 实际客户端 | 未提供版本及实际接入证据，待核验初始化/四工具 schema、手动选 name、保存/跨请求使用 ID、错误/部分结果展示、normal/force close、HTTP 重连及禁自动重放；不保证第三方客户端会发送 schema 不完整的请求。 |
| 全量与产物 | 本轮模块、真实 loopback HTTP、隔离 SSH 协议、Windows 原生事件及适用全量已获最终独立验收（`4dc8df0`）：1242 passed、0 failed、7 skipped，55.15 秒；0.1.0 wheel/sdist 构建与 diff 检查通过，验收前后全部 96 个 tracked 文件 SHA-256 无变化。此前实现阶段的 1241 passed / 53.83 秒见本节历史记录。**TASK-013 的 wheel/sdist 隔离安装产物 smoke 尚未执行**，后续组合故障与产物运行证据另补；本轮构建不构成安装运行验证。 |

当前受控试用顺序：管理员先修改退役配置并使用授权测试节点启动；客户端初始化后检查恰四工具和每请求 Bearer，list_nodes 后明确选择 name，connect 成功保存 ID，显式执行已授权的默认 shell 无害命令，检查完整信封/双流/退出码，最后 normal close 并检查 closed=true；BUSY 或关闭失败按 README 处理。force、idle/断线、换钥和身份 reload 使用专用受控环境，记录预期、实际及限制，不运行上文历史文件传输步骤。任何实测记录均不提交 endpoint、账号、凭据、原始 ID 或敏感输出。

## TASK-013 安装产物与公开样例实施验证（2026-11-13）

本节只记录**独立交付工作包的开发实跑**，不是 TASK-013 组合故障工作包或最终验收。受检 HEAD `ace617c8d3a4581050d8cda349f216013f92d956`，分支 `task/TASK-013`，`dirty=true`；安装验证受检 tracked 内容 SHA-256 为 `88f4091973649ea9c6750b4b5f56947230fb0a15492ea0a3b6cfb5738aae54b9`，锁 SHA-256 为 `5fcdc3bcade69e3dcc262a761a7b47b738c0c555633861729e863ab057269e8d`。该内容摘要取自安装前、追加本节前的工作区，不表示最终代码不再变化；实际运行产物由下表三份哈希精确绑定。Windows / CPython 3.14.8、uv 0.13.0、pytest 9.2.0，沿用 mcp 1.30.0 / AsyncSSH 2.24.1；版本仍 0.1.0，依赖/锁未修改，未访问外部 SSH 或读取实际 `.env`/凭据。

证据根（下列路径均相对此根）为 `C:\Users\charleskang\.pi-desktop\scratch\011a84bf-a595-4f87-914a-418b53b1c5c7`：

- 定向命令：`uv run --locked --offline python -m pytest tests/test_artifact_contract.py tests/test_examples.py -ra -p no:cacheprovider -o junit_family=xunit1 --junitxml <scratch>\TASK-013-delivery-targeted-3.xml --basetemp <scratch>\TASK-013-delivery-targeted-3`；退出 0，**46 passed、0 failed、0 skipped，1.82 秒**。日志 `TASK-013-delivery-targeted-3.log` / XML。不是 1242 项历史全量的重跑。
- 公开文档与安全断言补齐后的最终定向复跑：同两文件、同参数，证据改为 `TASK-013-delivery-final.log` / `TASK-013-delivery-final.xml` 和独立 basetemp `TASK-013-delivery-final`；退出 0，**46 passed、0 failed、0 skipped，1.95 秒**。这仍是本工作包开发验证，不是全量/最终独立验收。
- 实际构建：`uv build --offline --out-dir <scratch>\TASK-013-delivery-dist-76800e509274489c83b54c5ca7b4db57`，退出 0；日志 `TASK-013-delivery-build-11.log`。每次开发安装尝试均使用新的 scratch 构建目录，不拿历史 dist 作证。
- 实际双安装：`uv run --locked --offline python scripts\verify_artifacts.py --offline --wheel <上述dist>\ssh_mcp_server-0.1.0-py3-none-any.whl --sdist <上述dist>\ssh_mcp_server-0.1.0.tar.gz --output-dir <scratch>\TASK-013-delivery-artifacts`，退出 0；2026-11-13 16:26:26–16:26:36 +08:00，**两环境均 passed**，无 timeout。结果为 `TASK-013-delivery-artifacts\run-bb6d341a336b49a5a86a53878b8ee294\result.json`，包含完整安全阶段命令/cwd/退出码/时间及相对日志。

| 实际归档 | 字节数 | SHA-256 |
| --- | ---: | --- |
| 输入 wheel | 76762 | `3d86ab0b8b38251d35d1626c02abfac7a7bac7d4e8d38246e823deee24426cd0` |
| 输入 sdist | 84337 | `509fb6fc7a7cfbe767f8c46516a6f2f4a1299ce047b4c539dbeb948ec474511a` |
| 从该 sdist 独立重建 wheel | 76762 | `3d86ab0b8b38251d35d1626c02abfac7a7bac7d4e8d38246e823deee24426cd0` |

三归档均通过安全成员、版本/Requires-Python、entrypoint 检查，包含 sessions/commands/ssh/inventory/reload/inventory_watch，且无 transfer/local_io 源码、pyc 或扩展模块。sdist 解包到本 run 的 `sdist-source\ssh_mcp_server-0.1.0`，重建命令 cwd 为该目录，不从仓库重建。runtime-only locked export 后，两新 venv 各自 sync + `--no-deps` 非 editable 安装；所有 uv 子命令明确 `--offline --no-config`，本次缓存足够，未静默联网。

| 每环境实际证据 | 原 wheel：wheel-env | sdist-derived wheel：sdist-env |
| --- | --- | --- |
| 空 workdir 绝对 CLI help / 精确 version | true / `ssh-mcp-server 0.1.0` | true / `ssh-mcp-server 0.1.0` |
| `-I` installed-origin | 本 run `wheel-env\Lib\site-packages\ssh_mcp_server\__init__.py`，distribution 同前缀，不在源码树 | 本 run `sdist-env\Lib\site-packages\ssh_mcp_server\__init__.py`，distribution 同前缀，不在源码树 |
| four_tools / ssh_exec / audit / cleanup | 全部 true | 全部 true |
| 实际 SSH 连接 / 固定 exec 次数 | 1 / 1 | 1 / 1 |
| 最终 session / physical / reservation / owned-task | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |

### 证据分层与不能外推的结论

| 层级 | 本工作包实际证据或待验证状态 |
| --- | --- |
| 替身/确定性注入 | `test_artifact_helper_four_tool_sequence_and_strict_schema` AST 只执行纯 helper 函数：两工具、额外参数/旧 name-command、force 与双表示漂移均拒绝。`test_artifact_commands_keep_two_isolated_noneditable_environments` 在 Popen 边界用替身检查双 venv/workdir、sdist cwd、runtime-only/no-deps、绝对 CLI、-I、清洗环境与 offline 传播。失败/timeout、tree kill/wait、缺缓存以及未安装 not_run 为纯单测，**pytest 内未真正安装**，不冒充真实超时/索引故障实测。 |
| 实际 loopback HTTP / 官方 SDK | 两 installed helper 实际 initialize→严格四工具 schema→发现唯一公开节点→客户端 A connect→全新客户端 B 用原 ID execute/close；双向 hooks 与 get_id 均无 Mcp-Session-Id。401 与已关 ID 的 raw HTTP200 / SESSION_UNAVAILABLE 为真实请求；双表示完整信封/isError/operation_id 均检查。不代表 Pi-Desktop 已接入，也不证明自然 HTTP 断开会取消 server task。 |
| 隔离 SSH 协议 | 内嵌 AsyncSSH 仅数值 loopback、自生 host key/TEST_ONLY 凭据、固定 inert command；真实握手/认证、UTF-8 输出/exit0、no PTY/env、stdin EOF、一次连接/exec、真实 TOFU pin，未启动 shell。不能外推外部 OS、默认 shell 的 cd/env 或远端进程死亡。 |
| 实际审计与资源 | 已解析真实 JSONL，四工具 started/finished 成对、operation_id 与已知 ID 的 SHA-256 session_ref 正确；已关/未知 ID 没有绑定，其 session_ref 为 null，不伪造关联；原 ID/Token/密码/输出不落日志。显式 close 前后检查 operation terminal、worker/readers/opener/settled/process、physical/flight/close、容量和远端 accepted connection 自然关闭；服务退出后 manager/runner、watcher、锁、审计 rename 与 HTTP 端口重绑通过。失败 fallback abort 不计作通过。 |
| Windows 原生监视 | installed 服务实际创建本机 Windows watcher，退出时 pump/worker done、close_complete=true、HANDLE/event=None、pending=false，未在 pending 保留表中。本工作包**未验证新的 native reload/组合故障场景或 30 轮 handle 增长**；TASK-012 历史 native 证据仍为历史，TASK-013 C1–C9 及最终全量由后续 runner 单独记录。 |
| 公开样例 | `test_example_config_inheritance` 精确检查八项 limits 与省略后的新默认，四退役键逐一由真实 loader 拒绝；组内继承/覆盖/clear-null、假 key/env 来源保持。原配置/客户端样例无不一致，未修改；默认客户端两参数例只读发现、零 SSH。`test_readme_four_tool_snippet_real_http[success,finally-close]` 原样执行 README 唯一四工具 Python 块，实际 HTTP→隔离 SSH pwd（inert handler，不执行 shell），验证 ID 传播、双表示、finally close、审计及资源归零；后者的客户端异常为明确注入。 |
| TASK-013 C1–C9 / 最终全量 | **本工作包未运行、不可提前标 passed**；核心代理可能继续修改测试/实现。稳定分支须独立 runner 重新全量、全新构建、双安装及 diff 边界检查；当前定向/安装结果不能代替。 |
| 实际 Linux 本机 / inotify / PIPE/PTY / 权限 | **待验证：未提供 Linux runner**。本次定向没有平台 skip；既有全量七项平台 skip 为两个 Linux PTY、POSIX 配置路径、Linux 原生事件、Linux 取消资源、Linux controller/rebuild、POSIX flock/权限，未计通过，不能用 Windows 替身冒充 Linux。 |
| 实际 Linux SSH 目标 | **待验证：未提供授权目标**。默认 shell/版本、命令/多行/cd/env、encoding/双流、EOF/no PTY、认证/TOFU/MaxSessions/keepalive、断线/取消边界逐项缺实机证据。 |
| 实际 Windows SSH 目标 | **待验证：未提供授权目标**。实际 OpenSSH、默认 shell/版本/语法、encoding、独立 cd/env、双流/EOF/no PTY、认证/TOFU/通道限制及取消边界逐项待核验。 |
| Pi-Desktop | **待验证：未提供版本和实际接入环境**。初始化/四工具 schema、手动选 name、保存/跨请求复用 ID、错误和部分输出展示、normal/force close、HTTP 重连及禁止自动重放尚无实测；不保证所有第三方客户端兼容。 |

实施早期 installed helper 曾真实失败，失败 result.json 均保留（不是通过）：清洗掉 USER/USERNAME 后 AsyncSSH 在 Windows 的本地用户名初始化失败，现仅注入固定 TEST_ONLY_LOCAL_USER，不恢复用户身份/凭据；另修正 helper 把 Windows pending list 当 dict、把已关 ID 的无绑定审计误判为应有 session_ref 的错误断言。旧验证器两工具/name-command/空 inventory 已按最终四工具替换；没有为迁就 helper 修改生产核心。最终上述两次成功安装（包括 `run-53ecdc1866f1491db6823316ef63845c` 的先行通过和本节记录的更新后复跑）才算安装证据。

限制：CLI 本身只实跑 help/version，HTTP smoke 通过 installed `app.serve` 与仅收集 ready/runner 的 `_Server` 包装运行；**不宣称 Windows CLI Ctrl+C、宿主强杀或永久 IO 的退出保证**。timeout 清理是失败兜底而非资源正常收敛成功；安全日志只保留固定类别/类型、helper 数字行号与安全业务码，不保存任意异常原文/子进程诊断。临时假 env/config/inventory 最终删除，生成 host key 仅在内存；结果和安全日志不包含原始 ID/秘密。没有外部 SSH、WSL/Docker 安装、发布、部署或版本更新。

### 审查前独立验证与审查断言补强（2026-11-13）

以下为独立 test-runner 实际报告，不沿用上方交付代理自测作为独立结果。受检分支 `task/TASK-013`，HEAD **`ace617c8d3a4581050d8cda349f216013f92d956` + dirty 工作区**，不是后续实施提交 `8a36df1` 的重新运行。Windows / CPython 3.14.8 / pytest 9.2.0 / AnyIO 4.16.0 / uv 0.13.0。2026-11-13 16:37:22 起依次执行一次全量、离线锁检查、全新构建、双安装、diff 检查，五项命令全部退出 0，无联网回退。验证前后 HEAD 不变，`git ls-files --cached --others --exclude-standard` 的 **100 个非忽略文件路径集合和各文件 SHA-256 均无变化**（包含两个新增组合测试文件）；before/after 快照清单本身 SHA-256 均为 `6b2d30ec487cacf3abbcb92d01f7965e34034105ff7b69e10953fc5179605d3e`。此不变性只指该次独立运行，不能外推到后续文档和断言修改。

独立全量 `uv run --locked --offline python -m pytest -ra`（完整参数见 `TASK-013-independent-run.ps1`）：**1335 passed、0 failed、0 errors、7 skipped，共 1342 项，pytest 98.77 秒**；无 warning、xfail 或新增 skip。其中 `tests/test_cross_module_faults.py` **63/63**、`tests/test_artifact_contract.py` **41/41**、`tests/test_examples.py` **5/5** 通过。7 skips 均为原有 Linux/POSIX 限制：两个 Linux PTY、POSIX 配置路径、Linux 原生事件、Linux 取消/资源、Linux controller/rebuild、POSIX flock/权限；未计为通过。`uv lock --check --offline`、`uv build --offline --out-dir <本次独立dist>`、验证器 `--offline` 双安装及 `git diff --check` 均成功；版本仍 0.1.0，锁 SHA-256 仍为 `5fcdc3bcade69e3dcc262a761a7b47b738c0c555633861729e863ab057269e8d`，依赖/版本/既有设计历史保护范围 diff 为空。

证据均相对上方同一 scratch 根：`TASK-013-independent-report.md`、`TASK-013-independent-full.log` / `.xml`、`TASK-013-independent-lock.log`、`TASK-013-independent-build.log`、`TASK-013-independent-artifacts.log`、`TASK-013-independent-diff-check.log`；精确命令/退出码/时间见 `TASK-013-independent-run.ps1` / `TASK-013-independent-commands.json`，内容快照见 `TASK-013-independent-before.json` / `TASK-013-independent-after.json`。

独立输入来自全新目录 `TASK-013-independent-dist-df59a80f1f4e4f65a76090850bf0a26a`，不是历史 dist。实际结果为 **`TASK-013-independent-artifact-evidence\run-aa6a25fea64e437184e98ef961f11f08\result.json`**；重建 wheel 位于该 run 的 `sdist-wheel`，从该输入 sdist 解包的源码目录独立重建，不返回仓库构建。

| 审查前独立实际产物 | 字节数 | SHA-256 |
| --- | ---: | --- |
| 输入 `ssh_mcp_server-0.1.0-py3-none-any.whl` | 78122 | `817f2188ea9bde1eb6094c360b3e1eca002ffcdbc9e0faf5211940ec73066dd6` |
| 输入 `ssh_mcp_server-0.1.0.tar.gz` | 87096 | `46a7e739432c1dacc5e2619b40db08d3a0046200bb60536c3b3858d75d745f0f` |
| 该 sdist 独立重建的 wheel | 78122 | `817f2188ea9bde1eb6094c360b3e1eca002ffcdbc9e0faf5211940ec73066dd6` |

三份哈希均由独立 runner 只读重算匹配，归档检查通过且不含退役运行模块；metadata 为 `ssh-mcp-server 0.1.0`、Requires-Python `>=3.14`。实际双安装 **26/26 stages passed、0 timeout**，全部子进程 `child_reaped=true`、`temporary_inputs_removed=true`，两 workdir 的假 env/config/inventory 共六文件均已删除；每个 uv 子命令均显式 `--no-config --offline`，runtime-only locked export 后在两新 venv 非 editable 安装，分别用 `python -I` 和独立 workdir 实跑，不从源码导入冒充安装。

| 每环境七项 check 与资源 | wheel-env | sdist-env（安装重建 wheel） |
| --- | --- | --- |
| cli_help / cli_version / installed_origin | true / true（精确 0.1.0）/ true | true / true（精确 0.1.0）/ true |
| four_tools / ssh_exec / audit / cleanup | true / true / true / true | true / true / true / true |
| package 与 distribution 来源 | 本 run `wheel-env\Lib\site-packages`，不在源码树 | 本 run `sdist-env\Lib\site-packages`，不在源码树 |
| 实际 SSH 连接 / exec 次数 | 1 / 1 | 1 / 1 |
| 最终 sessions / physicals / reservations / owned_tasks | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |

七条验收证据对应（仅此审查前独立版本，不预写最终验收）：

| 标准 | 独立通过的证据 |
| --- | --- |
| 1 HTTP/SDK、跨 TCP/客户端 ID、独立 idle | C1、session_http/sessions 及两 installed helper 四工具/来源检查；真实 SDK 换连接保 ID、精确逻辑到期分离。 |
| 2 业务与协议分层 | C2/C3/C5–C7、session_http/http_integration/http_security；完整 HTTP200/result/isError 信封与 401/403/路由/畸形协议标准错误分别验证。 |
| 3 三窗口停止、B 隔离及最终结算 | C3 九组合、C8 三组合、session_protocol 十三项；真实协议屏障、force/真实期限/服务器任务取消注入、原 transport 的 B 在途和后续、无重放、closing 保额及释放后 owner 收敛。 |
| 4 native 换代与失败保旧 | C4 四项、C8/C9 及 inventory 本机适用项；禁周期兜底观察真实 Windows 原生 hint，metadata 保 ID/idle、身份换代旧任务归属/跨代容量、半写/非法候选保旧。 |
| 5 审计/秘密/资源 | C5 二十、C6 十六、C7 八、C8 三、C9 一项，审计/生命周期适用回归及两包 audit/cleanup；started 零副作用、finished 结果保真/warning/门禁，单调秘密并集、有限故障后 owned 资源归零。 |
| 6 全量、锁、构建和安装 | Windows/Python 3.14.8 适用全量 1335 passed；离线锁、新 wheel/sdist/重建 wheel 检查及双安装 26 stages 通过，两环境七项 check 全 true、资源四项全零。 |
| 7 样例、公开范围与保护边界 | artifact contract 41、examples 5 项（含 README 原片段真实 HTTP）通过；版本/已完成设计历史保护 diff 为空，外部平台与 Pi 待验证边界保留。 |

证据分层：HTTP/官方 SDK、无 shell 的隔离 AsyncSSH 握手/exec/TOFU、实际 JsonlAuditSink 文件/测试自有 console 流及 Windows `ReadDirectoryChangesW` 均真实运行；ACK/late-opener 屏障、真实 Timeout.reschedule、sink write/flush 故障与服务器 dispatch task.cancel 是明确的**测试故障注入**。审计尝试与实际抵达分开，命令输出保真与日志脱敏分开；客户端 TCP 自然断开不等于服务端取消。不得外推默认 shell/cd/env、远端进程死亡或进程级全部 handle 为零。**Linux 本机（inotify/PIPE/PTY/权限/资源/恢复）、外部 Linux SSH、外部 Windows SSH、Pi-Desktop 均仍待验证**，原七项 skip 不提供这些环境的通过证据。

审查后仅补强一个测试断言：在 `tests/test_cross_module_faults.py::test_C3_http_protocol_stop_late_opener_keeps_B` 释放 late channel-open 确认，并完成原 opener/terminal/owned-resource 结算后，对 `opening=channel` 严格断言原始 `uncertain` exec-request **等于 0**；原先放开前零 exec、其他窗口至多一次、单 opener 和其他断言全部保留。基于实施提交 `8a36df1` 的本次定向修改，实际仅执行一次：

```powershell
uv run --locked --offline python -m pytest tests/test_cross_module_faults.py::test_C3_http_protocol_stop_late_opener_keeps_B tests/test_session_protocol.py -ra -o junit_family=xunit1 --junitxml "$env:PI_SCRATCH_DIR\TASK-013-review-C3.xml" --basetemp "$env:PI_SCRATCH_DIR\TASK-013-review-C3-temp"
```

退出 0，**22 passed、0 failed、0 skipped，8.93 秒**（C3 九组合，包含 force/timeout/request 三个 channel 参数；原协议十三项）。日志 `TASK-013-review-C3.log`、JUnit `TASK-013-review-C3.xml`。未改生产/其他断言，未重复全量或安装。以上产物哈希只属于**审查前独立验证**；主 agent 后续将安排独立最终 runner 对最终代码统一复跑全量/全新构建/双安装，结果尚未生成，本节不预写最终 passed。

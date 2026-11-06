# TASK-005 实施设计：SFTP 与真实 SCP 文件传输

## 1. 概述

实现 MCP `upload`、`download`，复用节点目录、SessionManager、OperationRunner 和审计。
默认 SFTP；显式 SCP 使用原生 SCP 逐文件传内容，同连接 SFTP 只提供元数据辅助，遵循整体设计第 8.4、8.5 节及 ADR-06。
范围为同机 Windows 绝对本地路径和目标路径；不实现 TASK-006、路径授权、属性保真、进度任务、续传或自动重试。
任务设计需确认：否；无需 UI 设计。

## 2. 现状

- `src/ssh_mcp_server/mcp_server.py` 注册 `list_nodes` 和 `execute_command`，严格输入、结构化信封及 isError 由适配层处理。
- `models.py` 已有 `ToolResult`、`OperationContext`、`OperationRecord` 的传输计数字段，尚无传输请求和结果 DTO。
- `operations.py` 的 `OperationRunner.run` 在 started 审计后以同一 deadline 包围 invoke，支持 `on_timeout`；finished 尚未填入传输计数。
- `ssh.py` 的 `SessionManager.acquire` 管理每节点和全局额度并将租约释放加入 context cleanup；`AsyncSSHSessionLease.connection` 存在，但 `ports.py` 尚无传输能力。
- `audit.py` 已允许传输请求字段并脱敏；`errors.py` 已包含本任务所需公开错误代码和固定描述。
- `commands.py` 的独立状态和受保护清理可作为取消、关闭和租约失效的实现参考。

## 3. 实施方案与数据流

### 文件改动

1. `models.py`：新增严格 `TransferInput`、`TransferData`，定义第 5 节契约；保留通用 ToolResult。
2. `ports.py`、`ssh.py`：在 SessionLease 增加受控 SFTP 会话与原生单文件 SCP 能力；AsyncSSH 细节留在 SSH 适配边界，不让业务直接持有连接或另建连接。所有通道可取消、关闭并跟随租约清理。
3. 新增 `transfer.py`：TransferService、每次调用独立 TransferState、本地文件适配、SFTP 元数据和 payload、SCP payload；一个应用实例持有协调锁。
4. `mcp_server.py`：注册两个严格 schema，验证输入并分别调用 TransferService；按照节点和方向、协议选择 transfer timeout、on_timeout 和 `ToolResult[TransferData]`。
5. `operations.py`：给 OperationOutcome 增加可选、固定形状的传输计数摘要；finished record 从摘要填充已有四个计数及 partial。命令和列表行为不变。
6. 测试：新增 `tests/test_transfer.py`、`tests/test_transfer_integration.py`，补充 MCP、operation、audit 和会话测试；沿用现有 pytest/隔离 SSH fixture。

### 调用顺序

1. MCP 对可安全记录的输入投影，调用 runner；started 写失败则不发生文件或网络副作用。
2. 在 runner deadline 内验证参数、校验节点，再获取传输协调锁和 SessionManager 租约；全部排队均计入总超时。
3. 启动 SFTP 会话；SCP 模式同时验证原生 SCP 可用性，不能依靠猜测或在有副作用失败后重试判断。缺失任一返回 `PROTOCOL_UNAVAILABLE`。
4. 校验源和目标根及父路径，按目录逐条检查、创建目录、逐文件复制；每个文件在最终提交成功后累计计数。
5. 遇首个错误停止，清理本次未完成临时项、关闭通道、释放锁和租约，再输出状态和 finished 审计。成功与失败均无文件内容。

## 4. 数据模型与迁移

无持久业务数据、配置变更或迁移。JSONL finished 记录原本已有可选计数字段，本任务给传输调用填值；旧日志继续有效。
计数及状态仅属于当前调用，不跨操作复用；不返回目录项清单，避免公开结果随目录规模增长。

## 5. 工具接口与错误

两个工具完全相同字段，均禁止额外字段、null 和隐式类型转换：

| 字段 | 类型及约束 |
| --- | --- |
| `name` | 必填、非空节点名，沿用现有 label 校验 |
| `local_path` | 必填非空字符串；Windows 驱动器绝对路径或 UNC 绝对路径，拒绝相对、`C:relative` 和 NUL |
| `remote_path` | 必填非空目标协议路径；拒绝 NUL；不做本地 Windows 路径规范化，不扩展 `~`、通配符 |
| `protocol` | `sftp` 或 `scp`，默认 `sftp` |
| `recursive` | 严格布尔，默认 false |
| `overwrite` | 严格布尔，默认 false |

`upload`：源为 local_path，目标为 remote_path；`download` 方向相反。local_path 指服务进程所在机器，不是 MCP 客户端的远程文件系统。
远端路径由目标协议解释；单文件目标是精确文件路径，目录目标是精确目录根，不附加源 basename。

返回现有信封 `{ok, operation_id, data, error, audit_warning}`；MCP `isError = not ok`。
`TransferData` 字段：`direction` 为 `upload`/`download`；`protocol` 为实际选择协议；
`files_transferred`、`directories_created`、`bytes_transferred`、`skipped_links` 为非负整数；
`partial` 为布尔；`duration_ms` 为从 context 创建到生成快照的单调时钟毫秒数。
`files_transferred` 仅计已成功提交的普通文件；`bytes_transferred` 为这些文件实际提交字节总数，不包含失败文件的暂存字节。
`directories_created` 仅计本操作成功新建的目标目录，包含目标根；合并已有目录不计。
`skipped_links` 每个被发现的源链接/reparse 项计一次，包括源根；跳过目录链接不遍历其子项。
成功包括只跳过链接的情况，`partial=false`；失败时只要已提交文件、已创建目录或已跳过链接，`partial=true`，否则为 false。
失败在进入传输状态之后返回可用 TransferData 快照，验证等发生在状态建立之前可返回 `data=null`；超时也应返回快照。

错误不回显底层异常、连接串、SCP stderr、文件内容或秘密：
- 输入、节点、连接和主机密钥沿用 `INVALID_ARGUMENT`、`NODE_NOT_FOUND`、`SSH_*`、`HOST_KEY_*`。
- 不存在源或所需父目录为 `PATH_NOT_FOUND`；已存在普通目标且未允许覆盖为 `TARGET_EXISTS`。
- 文件/目录冲突、目标链接或 reparse 为 `PATH_TYPE_CONFLICT`；源特殊文件为 `UNSUPPORTED_FILE_TYPE`；未声明递归的目录为 `RECURSIVE_REQUIRED`。
- 本地或远端 IO/中断分别为 `LOCAL_IO_FAILED` / `REMOTE_IO_FAILED`；明确不支持所需排他/无覆盖提交能力时对应目标端 IO 错误，不能改为覆盖提交。
- SFTP 子系统或原生 scp 不可用为 `PROTOCOL_UNAVAILABLE`；SCP 路径无法安全表达为 `SCP_PATH_UNSUPPORTED`。
- 整次操作超过 deadline 为 `OPERATION_TIMEOUT`；审计/停止错误沿用现有规范。对无法可靠区分 scp 缺失与一般执行失败的底层异常，实施时以可验证的能力检测分类，不泄露 stderr。

## 6. 关键逻辑

### 6.1 遍历与路径边界

- 用本地 `lstat`、Windows reparse 属性和 SFTP `lstat` 区分普通文件、目录、链接及其他类型；源任何 reparse（含 junction）按链接跳过。
- 源根为链接直接成功且 skipped_links=1；目录未设置 recursive 时在创建目标前报错。
- 不进入源链接目录；特殊文件立即报错。逐项传输前重新 lstat 源并检查目标及父目录；对可用的平台使用不跟随链接的打开方式，不能安全打开时失败。
- 目标路径的现有根、所有被操作父目录、目标叶项均不得为链接/reparse；不得删除它们或将它们作为目录使用。此检查不是针对恶意外部并发写者的强沙箱。
- 单文件目标父目录必须已存在；目录目标根的父目录必须已存在；递归中创建缺失根及内部目录，包含空目录。已有目录合并；类型冲突不删除、不转换。
- 对 SFTP 远端枚举项，把服务器返回的名字当不可信单个 basename：拒绝空名、`.`、`..`、绝对路径、分隔符、NUL、驱动器/UNC 等；不直接信任完整返回路径。仅通过已验证组件拼接，并在本地下载前验证结果保持目标根内，按 Windows 规则拒绝盘符、备用数据流、保留名或其他会改变路径含义的组件。
- 对 SCP 下载，校验远端列举名和 SCP 文件头名称；不能验证文件头或库无法阻止其影响指定目标时，拒绝该操作，不允许服务器指定本地输出路径。先核对所用 AsyncSSH API 的实际能力。

### 6.2 写入、覆盖与协调

- 同一服务实例的传输使用一个异步全局传输锁，涵盖检查、遍历、写入和提交；两方向、两协议共享，避免同服务路径别名及祖孙目录交叉造成竞态。代价是传输互相串行，等待受总 deadline 约束；命令仍使用共享 SessionManager 额度。
- 每个文件先在目标同目录创建随机、操作专属临时文件；确认名称不存在且用排他创建，限制创建文件权限；只清理能确认属于当前操作的临时项。失败不删除既有目标。
- SFTP payload 写临时文件；SCP payload 逐文件写临时路径，必须确认 SCP 不会重定向或绕过专属暂存项。下载端优先使用已排他创建的本地文件句柄或库支持的等价安全暂存能力。
- `overwrite=false` 最终提交必须使用目标端经验证的原子无覆盖发布/排他创建能力；不允许 `exists` 后普通 rename/截断。目标已存在映射 `TARGET_EXISTS`；能力不支持明确失败并清理暂存。
- `overwrite=true` 提交前再次 lstat，只有不存在或普通文件可提交；目录、链接及 reparse 均拒绝。采用目标支持的同目录替换，能力不足时明确 IO 错误；不承诺旧内容在全部故障中可恢复。
- 本地可使用平台支持的无覆盖提交/排他创建方案，远端通过 SFTP 支持的无覆盖提交或其他经验证的元数据能力；不得为了无覆盖而用 SFTP 传输 SCP 文件内容。
- 临时项在失败、取消、超时和提交后按所有权尽力清理；连接断开导致无法远端清理时保留已完成计数、返回错误，不声称已删除。不要清理已提交目标或其他操作的文件。
- 清理在取消屏蔽下执行，受有限关闭预算及 shutdown deadline 约束；停止内容通道并等待其终止后才能快照或删除暂存，资源所有权不确定时 invalidate 租约。线程中的本地 IO 不得被取消后继续后台写入并抢先清理。

### 6.3 SCP 安全与协议区分

- SCP 文件数据只调用 AsyncSSH 原生 SCP，每次一个经检查普通文件，禁止递归 SCP；目录和空目录由本地/SFTP 元数据操作创建。
- SCP 使用同一租约上的 SFTP 辅助遍历、lstat、目录创建、临时项和最终提交；SFTP 不承载该模式的文件 payload。
- 使用 AsyncSSH 的连接对象和明确路径参数，避免 `host:path` 解析本地 Windows 盘符；不得手工拼接未经核验的 shell 命令，不按 os_type 猜 shell 或增加 shell 包装。
- 实施者必须核实已安装 AsyncSSH 对目标默认 shell 的转义和路径 API；只放行已能证明被完整表达为单一路径的字符/路径，无法证明的路径包括注入或歧义形式直接 `SCP_PATH_UNSUPPORTED`。中文及空格需在支持的目标验证，不因无法证明而静默转换协议。
- 能力探测必须无文件副作用，不得将任意传输失败解释为 scp 缺失。协议缺失、传输失败、连接断开均不得自动重试或回退。

### 6.4 超时、审计与部分结果

- `limits.transfer_timeout_s` 是单一总预算：从 runner 创建 context 起覆盖审计后剩余时间、锁/额度排队、连接、检查和传输；不在每文件重置。清理可在截止后按有界清理预算收尾。
- `TransferState` 在 invoke 前创建；所有业务错误转为携带 state 快照的 OperationOutcome；runner 的 `on_timeout` 在传输任务已停止并完成有界清理后读取同一 state。
- 将四个计数和 partial 传入 finished 审计；started/finished 输入只投影已验证安全类型，路径按现有 Redactor 脱敏。不得记录文件字节、原始 SSH 异常或 stderr。
- 审计 started 失败不开始；finished 失败保留真实结果并 `audit_warning=true`，不重放。外部取消/服务停止仍需完成清理及 finished 审计，复用 runner 既有取消传播约定。

## 7. 重要决策

- **协议**：背景是 SCP 会跟随链接；备选裸递归 SCP 或 SFTP 冒充 SCP。选择 ADR-06 原生单文件 SCP + SFTP 元数据，代价是目标同时需要 scp 和 SFTP、逐文件开销。
- **提交**：背景是默认不覆盖及中途中断；备选直接写目标或先检查再截断。选择专属暂存 + 有能力保证的无覆盖提交，代价是额外空间、元数据操作及不支持时明确失败。
- **并发**：背景是目录与文件目标可重叠；备选路径锁和全局锁。选择单进程全局传输锁，代价是并行吞吐下降，但容易覆盖目录祖孙和别名；不约束外部进程。
- **进度**：背景是失败可有副作用；备选只报告成功/失败。选择仅对已提交文件计数并保留目录/链接计数，代价是不能以字节数表示失败文件已传字节。

## 8. 测试要点与验收映射

1. **验收 1**：两方向、两协议单文件和递归目录、嵌套空目录；随机二进制 SHA-256 一致；中文/空格、本地 Windows drive/UNC 正例及相对/drive-relative 反例；断言目标精确根和 recursive=false 无目标副作用。
2. **验收 2**：默认已存在文件拒绝且原字节不变；overwrite=true 替换；已有目录合并、内部逐项检查；所有文件/目录交叉冲突不删除任何既有项。
3. **验收 3**：本地及远端源根/递归链接、Windows reparse/junction；目标根/父级/叶级链接拒绝；注入绝对、`..`、分隔符、盘符、保留名和意外 SCP header 名称，不得越界；中途失败验证临时项和精确部分计数。
4. **验收 4**：分别计数/拦截 SFTP payload 和 SCP payload 通道，证明 scp 模式每个文件原生 SCP 且 SFTP 仅元数据；关闭 SFTP 或 scp 时 `PROTOCOL_UNAVAILABLE`，无回退；SFTP 模式不使用 SCP。
5. **验收 5**：断言目录没有递归 SCP；两并发操作命中同路径和目录祖孙路径，`overwrite=false` 恰一方提交且不覆盖；模拟无无覆盖提交能力、外部竞争及重检查，能力不足失败、不破坏旧数据。
6. **验收 6**：锁排队、连接、传输及提交各阶段超时；中断、取消、关闭、远端清理失败；验证没有重试、正确关闭租约、局部结果与审计计数、日志和结果不含 payload/秘密；非法 SCP 路径无副作用拒绝。

补充 HTTP/MCP schema、严格类型、固定错误和 isError、started/finished 审计失败与取消、现有命令回归；对临时文件所有权、同服务锁释放及超时计数添加确定性故障注入。
隔离 AsyncSSH 服务及替身可自动验证协议和故障，不应描述为真实 Windows SSH 目标验证。若无真实目标，明确标记 Windows 默认 shell、SCP 中文/空格路径及 SFTP 路径映射待实机核验；不以隔离服务替代此证据。

## 9. 风险与偏离

无整体设计偏离，无需用户确认的实际需求歧义。AsyncSSH API、SCP 目标路径和无覆盖提交能力需实施时对实际依赖及服务器核验；不满足时按上述规则明确失败。
外部不可信并发写者、服务器伪造元数据、崩溃及连接断开可能使检查和清理不完整；不承诺强沙箱、完整目录事务或对外部写者绝对原子保证。
本地平台及目标的真实 Windows SCP 兼容证据不能由纯 mock 推断；TASK-006 的兼容文档与整体验证不在本任务实施范围。

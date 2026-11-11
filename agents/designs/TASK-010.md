# TASK-010：Node/Group inventory 自动热重载任务实现设计

设计日期：2026-11-11。基线：`master 167d134`，任务分支 `task/TASK-010`。本文件仅为实现设计，不代表测试、构建或 Linux 实测已经完成；无 UI，不需要 ui-designer。

## 1. 概述、边界与领域术语

目标：仅自动更新 Node/Group inventory；完整验证后原子发布不可变 generation。HTTP/MCP 会话不重启，旧操作及其清理继续使用入场时绑定的配置。严格保持四个既有工具及其 schema、审计门禁、TOFU 和“不重放副作用”约定；不增加依赖、监听端口、CLI 参数、信号、IPC、HTTP/MCP 管理工具或任何手动 reload 入口。

遵循整体设计 13.3/ADR-10 及 13.4/ADR-11：以 **Windows 原生父目录通知 / Linux inotify 为主触发，目标路径内容重扫为兜底**，完整候选仍由单一 worker 校验并原子发布。纯内容轮询不是原生监视的替代实现；后端不可用、未知平台或可靠性证据不足时按标准 7 明确降级为重启生效，不新增手动控制面。本次不修改总体设计，无架构偏离或新增产品问题；Linux 实测环境仍未确认。

未提供可调用的 domain-modeling skill，按角色备用要求使用以下统一术语：

| 名称 | 唯一定义及关系 |
| --- | --- |
| ServiceConfig | 启动时解析的 http/state/limits/filter/logging 和 Bearer；整个进程不变 |
| InventorySource | 启动时固定的 inventory 路径、路径基准及 split/legacy 模式；不随 reload 切换 |
| EnvironmentSnapshot | `.env` 与进程环境合并后的独立只读副本；启动后不重新读取来源 |
| InventoryCandidate | 从一次稳定内容构造的完整、离线校验完成的候选，包括有序 nodes、group_names、秘密字面量 |
| InventoryGeneration | 带递增编号的不可变 Catalog 与节点 revision 映射；当前版本只用一个指针表示 |
| NodeRevision | 同名节点的一套有效连接配置的进程内不透明整数身份，不是秘密散列 |
| OperationBinding | 入场时保留的 generation、ResolvedNode 和 NodeRevision 的使用权；结束前不能切换 |
| PoolEntry | 某 NodeRevision 的连接/建连 flight/租约状态；与可变运行状态对应，不放入不可变 Catalog |
| SessionLease | 一次通道使用及 Node/global 两项额度的所有权；从已保留的 OperationBinding 取得 |
| NameQuota | 按 Node name 共享、跨 revision 延续的并发额度；不因 reload 增大 |

## 2. 现状与具体缺口

以下行号均为设计基线的定位点，实施后允许移动：

- `src/ssh_mcp_server/config.py:221-229,322-344,434-514`：一个 ConfigInput/ConfigSnapshot 同时加载服务与 groups；已有重复键、严格类型、继承、秘密、私钥与编码检查，必须复用而不是另写弱校验器。
- `config.py:232-250`：路径解析统一使用 Windows 模糊路径判定；在 POSIX 上会误拒绝 `/...`。`263-296,347-358` 已采用大小写归一化环境副本，reload 应保存并复用此既有语义，不顺便更改 Linux 的环境变量大小写契约。
- `models.py:69-99`：ResolvedNode/ConfigSnapshot 已冻结且隐藏秘密 repr；`307-319` 的 OperationContext 尚无配置绑定。不得把运行中可变 pool 状态塞入这些冻结节点。
- `catalog.py:12-38`：有序 nodes 和公开白名单投影可保留；内部 `_by_name` 仍为可变 dict，需要封装只读映射，不能原地更新。
- `app.py:28-36,120-195`：prepare 丢弃环境和配置来源；serve 只创建静态 Catalog。退出预算和 `_Server.shutdown` 现由 runner 统一接管，watcher 必须接入相同停止线性化点。
- `operations.py:90-113,135-174`：started 前未绑定目标；started 失败提前 return，当前 cleanup 只在 invoke 周围执行。新增绑定必须由覆盖所有出口的 finally 释放，不能只登记到目前的 cleanup 栈。
- `mcp_server.py:68-82,188-226`、`commands.py:94-100`、`transfer.py:369-398`：执行时各自从静态目录查 name；必须改为从 context 中的同一代读取，命令 encoding 也由绑定节点取得。
- `ssh.py:224-277,286-387`：entries 以 name 为键，quota 放在 entry；`389-522` 已有 flight、pending_claims、精确 handle 退役和取消收敛。`550-610` reaper/shutdown 只遍历当前 entries，需包含排空旧 entries。**现有 `_retire()` 会关闭连接，不可在 reload 时直接调用以打断在途租约。**
- `transfer.py:313-367`：失效连接的暂存清理当前按 `context.node_name` 再 acquire，同名节点更新后会误连新目标；必须传原绑定，清理只能做原目标元数据操作。
- `audit.py:32-69,103-200`：脱敏字面量启动时固定，实际投影在工作线程 `_append_sync()` 内完成；新增秘密必须与整条记录的投影/写入串行化，不能只替换一个无锁共享 tuple。
- `known_hosts.py:60-72` 的端点身份及现有存储/锁保持不变。reload 不读写 pin，连接时仍走现有认证成功后 commit 流程。
- 既有测试使用 `asyncio.run`、显式 Event/Queue 屏障、隔离网络和真实 loopback fixture，而非 pytest-asyncio；见 `tests/test_sessions.py:25-143`、`tests/conftest.py:275-411`。延续其风格和网络隔离，不引入测试框架。

## 3. 配置拆分、数据模型与迁移

### 3.1 文件契约

推荐新格式：继续以 `--config`（默认 `./config.json`）选择 service 文件，新增唯一根字段 `inventory_file`：

```json
{
  "http": {"host": "127.0.0.1", "port": 8765, "allowed_origins": []},
  "state": {"known_hosts": "./runtime/known_hosts"},
  "logging": {"destination": "file", "path": "./runtime/operations.jsonl"},
  "inventory_file": "./config.inventory.json"
}
```

`config.inventory.json`：

```json
{"groups": [{"name": "example", "defaults": {"port": 22}, "nodes": []}]}
```

- inventory 根**仅**接受 `groups`；group 仍为 name/defaults/nodes，节点只能出现在 group.nodes。允许 `groups: []` 和空组，拒绝未知字段及显式 null；不新增顶层 defaults、独立 nodes 或另一套继承方式。
- service 的 http/state/limits/filter/logging 沿用当前严格模型、默认值和 logging.destination 行为；Bearer 仍只来自环境，JSON 不增加 Token 字段。
- `groups` 与 `inventory_file` 在启动时恰好选一个；两者皆有/皆无均 `CONFIG_SCHEMA_INVALID`，不做静默优先级选择。不增加 schema_version 或自动迁移器。
- **兼容旧单文件**：无 inventory_file 而有 groups 时，原 ConfigInput 仍整体严格校验；该文件同时是启动期 service 来源及 legacy inventory 来源，自动监视它的内容。运行期只抽取 groups，已知服务节不重新验证/套用，其修改即使类型无效也不会改变服务；但整份文件必须是合法严格 JSON，重复键仍拒绝，未知根字段仍拒绝。服务节删去亦不恢复默认值。新增 inventory_file、改变格式或来源路径只能重启生效，不在运行中切换模式。
- split 模式运行期完全不打开 service 文件；legacy 模式必须读取同一物理文件但只解析 inventory 的模型。文档明确这个兼容例外，不能宣传为重新加载 service。

### 3.2 路径与环境

| 输入 | 固定路径基准 |
| --- | --- |
| --config、--env-file/default .env | 启动 CWD，维持现有入口行为 |
| service.inventory_file | service 文件目录；启动时转为绝对路径并固定 |
| state.known_hosts、logging.path | service 文件目录，console 不访问未选用的日志文件 |
| node/defaults.private_key | inventory 文件目录；legacy 则是旧单文件目录 |
| 传输 local_path | 维持现有 Windows 绝对路径契约；不借本任务扩展 Linux 文件传输路径 |

不扩展 `~`、环境占位符或 glob。不每轮读取 CWD。split inventory 使用相对 service 基准形成的绝对词法路径（follow_symlinks=False）；监视时重新打开该入口，不缓存文件句柄/inode，也不每轮 resolve 到另一个路径。service/legacy 文件的首次路径解析维持现有 resolve 行为，因此 legacy 监视启动时选中的实际文件路径，不承诺跟随配置 symlink 别名重新指向，改变别名指向须重启。允许常规路径引用但不承诺攻击者并发改父级链接的安全沙箱；推荐常规本地目录/普通文件，文件类型及读取一致性每轮检查。

`resolve_path()` 仅在原生 Windows 上使用现有 drive-relative/root-relative 拒绝规则；POSIX 配置/密钥路径接受原生绝对/相对路径，拒绝不适用的 Windows drive-qualified 输入，避免把它悄悄当作 POSIX 相对路径。这个最小修正只服务于配置/监视测试，不更改 TransferInput 或现有 Windows local_path 限制。

启动先复制进程环境，再用现有 `load_environment()` 合并指定 `.env`；冻结其返回 dict 的独立副本（MappingProxyType，不保留调用者可变 dict）。后续 `_secret()` 只用此快照，保留现有大写键归一化和进程空值覆盖 `.env` 行为。新引用若未在快照中存在则拒绝候选；改 `.env`/os.environ、Token 或环境秘密值须重启。

### 3.3 内部结构与兼容成本

保留 `load_config(path, environ) -> ConfigSnapshot`、`prepare(...) -> ConfigSnapshot`、`serve(snapshot)`，及 ConfigSnapshot 当前平铺字段，避免重写现有 replace(snapshot, http/limits/logging/state=...) 测试和 artifact smoke。它是**启动信封**，不是运行期 current 配置，也不再被业务用例当作实时目录。

在 `models.py` 添加冻结、slots、私有数据 repr=False 的结构：

- `InventorySource(path: Path, base_dir: Path, mode: Literal['split','legacy'])`。
- `InventoryBootstrap(source, environment, group_names: tuple[str,...], known_secrets: tuple[str,...], source_digest: bytes)`；known_secrets 仅为初始 inventory 的秘密集合，不混入仅属 service 的 Bearer；source_digest 必须由实际解析的那份启动 bytes 计算，不能解析后另读文件计算。给 ConfigSnapshot 末尾追加 `inventory_bootstrap: InventoryBootstrap | None = None`，repr=False。实际 `load_config` 总是填入；None 仅保留既有手工构造快照的“无文件来源”内部能力，不对 CLI 暴露开关。
- `InventoryCandidate(nodes: tuple[ResolvedNode,...], group_names: tuple[str,...], known_secrets: tuple[str,...])`。不保留 Pydantic 原始模型；空组也保留用于校验、组计数和代比较，不新增公开 list_groups。
- `InventoryGeneration(number: int, catalog: Catalog, revisions: Mapping[str,int], group_names: tuple[str,...])`；冻结 tuple/只读映射，不包含 pool entry、任务或可变私钥对象；generation 从 1 开始且只在有效内容语义变化时递增。
- `OperationBinding(generation, node: ResolvedNode | None, revision: int | None)` 是内部所有权令牌；释放标记/计数归 registry/pool 管理，不影响 generation 不可变性。未知节点亦绑定当时 generation，reload 后不能突然变成已存在。
- OperationContext 尾部追加隐藏 repr 的可选 binding 字段；不改变现有位置参数顺序。生产 runner 总是绑定；SessionManager 不允许缺少绑定时回退到“当前 name”。

ConfigSnapshot.nodes/known_secrets 仅表示初始数据；不要更新它们。运行期静态服务字段继续从该不可变信封读取，实时目录仅经 registry/context。registry 私有 `_accepted_candidate` 保留当前候选用于语义判等（含 inventory-only secrets），随成功发布一起换引用；不是重解析原始输入。Catalog 的内部索引改为只读映射，不新增原地更新方法。models 中 Catalog/registry/adapter 类型使用前向引用和 TYPE_CHECKING，不能造成循环导入。

### 3.4 用户迁移

1. 旧配置可不迁移直接启动；继承、文件相对路径及启动行为保持兼容。
2. 推荐停服备份，将 groups（只此字段）移至 inventory 文件，在原文件添加 inventory_file 并删除 groups；若 inventory 移到别的目录，重写相对私钥路径以保持原目标文件不变。
3. 原 state/logging 路径仍留在 service，**不得复制/移动/删除 known_hosts 以完成配置迁移**。重启一次后 inventory 更新自动触发；以后换 service 字段仍须重启。
4. 运行期改私钥文件本身不构成触发条件：仅监视 inventory 内容，不监视密钥目录/.env。轮换私钥请修改 inventory 引用到新文件或同时修改其内容；只 touch inventory/同字节替换不会触发已接受内容重解析。此前因 key/read 失败的未接受候选会按重试规则再验证，须文档注明。

## 4. 实现文件与内部 API

新增三个小模块：inventory.py 管代际协调、reload.py 管单一候选 worker、inventory_watch.py 仅封装两个原生目录通知后端；其余复用现有池/审计/生命周期。不引入事件总线、通用配置框架、第三方 watcher 依赖或第二套连接池。

| 文件 | 具体改动 |
| --- | --- |
| `src/ssh_mcp_server/config.py` | 拆 ServiceInput/InventoryInput 与 legacy 启动联合判定；抽严格 bytes→JSON、groups 完整解析/继承公共函数；保留 load_config 包装；EnvironmentSnapshot/来源/路径；所有 StartupError 安全化 |
| `src/ssh_mcp_server/models.py` | 上述数据结构、context binding；新增固定 ReloadRecord 审计联合成员 |
| `src/ssh_mcp_server/catalog.py` | 深只读目录；原列表顺序/过滤/投影不变 |
| `src/ssh_mcp_server/inventory.py`（新增） | InventoryRegistry：current、admit/release、候选原子发布，协调 pool 与 redactor |
| `src/ssh_mcp_server/reload.py`（新增） | 原生事件合并、目标内容重扫/双稳定样本、单一串行 InventoryReloader、有限重建与失败去重、stop/join |
| `src/ssh_mcp_server/inventory_watch.py`（新增） | 私有 WindowsDirectoryWatcher / LinuxDirectoryWatcher；ctypes API 签名/结构、非阻塞取通知、目录身份检查、取消与句柄/fd 所有权；模块导入时不加载不适用平台库 |
| `src/ssh_mcp_server/ssh.py` | revision entry、跨代 NameQuota、离线准备、安装/排空、绑定租用、旧 entry 全集与竞争清理；保留现有 SSH 握手/主机校验逻辑 |
| `src/ssh_mcp_server/ports.py` | SessionProvider.acquire 改为绑定参数；补所需绑定/清理类型标注，不新增无关通用协议 |
| `src/ssh_mcp_server/operations.py` | started 前绑定、所有出口释放、首个 stop 同时停止 registry/reloader；不更改门禁/真实结果语义 |
| `src/ssh_mcp_server/commands.py` | node/encoding 从 binding 读取，租约传 binding，取消与输出处理保留 |
| `src/ssh_mcp_server/transfer.py` | 主传输与 cleanup/reconnect 全传原 binding；不重新按 name 查当前目录；维持原所有权 ledger、partial 与禁重试 |
| `src/ssh_mcp_server/mcp_server.py` | list/command/transfer 使用 context.generation/binding；构造时不再把固定 Catalog 下发为实时来源；四工具 schema 不变 |
| `src/ssh_mcp_server/audit.py` | 单调增补秘密及 redaction publication barrier；白名单投影 ReloadRecord，保持 file/console/both 行为 |
| `src/ssh_mcp_server/app.py` | 装配 registry/reloader/native watcher；先注册通知再立即重扫；启动失败按7固定诊断并静态运行；stop顺序与失败逆序释放，保持 _safe_logging 范围 |
| `src/ssh_mcp_server/errors.py` | inventory_file 安全字段位置；内部稳定 READ/UNSTABLE/RELOAD/WATCH 状态类别，不扩充 MCP 公开控制面 |
| `config.example.json` | 改成推荐 split service 样例，使用 inventory_file；当前完整节点示例移至下一项 |
| `config.inventory.example.json`（新增） | 仅 groups，沿用当前示例的组/节点/继承/占位秘密，不放真实配置 |
| `.gitignore` | 现有 config.*.json 规则已覆盖 config.inventory.json 并放行 config.*.example.json；仅验证，无需为此改规则 |
| `.env.example` | 通常不改，沿用变量名；仅在说明需要强调启动快照时调整注释，不新增真实值 |
| `README.md` | 两文件复制/启动步骤、legacy/迁移、路径表、不可热更字段、原生监视+兜底重扫/失败/退出/凭据边界；后端不可用及未验证平台明确重启边界 |
| `docs/compatibility.md` | TASK-010 Windows/Linux 监视/核心证据矩阵，明确未验证与降级，不覆盖历史证据 |
| `tests/` | 按第 9 节拆分；既有 fixture/直接租用测试适配，不机械改全仓库 |
| `scripts/verify_artifacts.py` | 其现有 legacy 最小配置仍有效；优先不改，产物测试另验证新模块/示例包含情况 |

内部 API 契约（名字固定，类型允许就地补充 TYPE_CHECKING，避免 operations↔inventory↔ssh 的运行期循环导入）：

```text
config.parse_inventory(raw: bytes, source: InventorySource,
                       environment: Mapping[str,str]) -> InventoryCandidate
  严格 JSON + 模型 + 全组解析；失败仅 StartupError(code, sanitized_location)。

SessionManager.prepare_inventory(candidate) -> PreparedInventory       [async]
  在线程中离线归一化 Endpoint/导入 frozen key bytes；不碰连接、quota 或 trust。
SessionManager.plan_inventory(prepared) -> PoolInstallPlan             [sync]
  state_lock 内仅分配/规划 entries、NameQuota 和映射，不改可见状态。
SessionManager.install_inventory(plan: PoolInstallPlan) -> None        [sync]
  同一 state_lock 内安装已分配计划；plan.revisions 提供 generation 的只读映射。
SessionManager.hold_binding(generation, name) -> OperationBinding     [sync]
  state_lock 内保留 node revision；找不到 name 返回 node/revision=None，不先抛错。
SessionManager.release_binding(binding)                               [async]
  幂等；state_lock 内减保留数，触发旧 entry 排空；关闭/join 在锁外。
SessionManager.acquire(binding, context) -> SessionLease              [async]
  不查 current/name；核验未释放且归属本 manager 的原绑定；仍按 Node→global 取额度。

InventoryRegistry.admit(node_name: str | None) -> OperationBinding     [async]
  state_lock 内检查 stopping，读取一个 current 并保留对应 revision。
InventoryRegistry.publish(candidate, prepared, *,
                          publication_guard: Callable[[],bool] | None = None) -> bool [async]
  false=语义无变化或 guard 已失效；guard 只在提交前读取 stop/原生监视epoch，不做IO。
  仅供内部自动 worker/核心测试；不是用户可调用入口。
InventoryRegistry.release(binding)                                   [async]
InventoryRegistry.begin_stopping()                                   [sync]

JsonlAuditSink.redaction_barrier()                                    [async context manager]
  占用原 _async_lock，等待已开始 append 工作线程结束；内部禁止再次 append。
Redactor.prepare_extension(secrets) -> RedactionState                 [sync]
Redactor.install_extension(state)                                    [sync]
  单调并集；patterns 保持启动值；完整状态引用一次替换。

make_directory_watcher(source: InventorySource) -> NativeDirectoryWatcher
  sys.platform == 'win32' / startswith('linux') 选择具体后端，其他平台返回固定不可用结果。
NativeDirectoryWatcher.start() -> None                               [sync]
  注册固定 inventory 父目录；Windows 提交首个 OVERLAPPED，Linux安装非阻塞watch。
NativeDirectoryWatcher.poll_nowait() -> WatchHint                     [sync]
  每次有界取一次原生完成/缓冲批次；NONE|DIRTY|RESCAN|REBUILD，禁止等待内核完成。
NativeDirectoryWatcher.check_identity() -> bool                       [async]
  所有权受控的本地检查；验证已注册目录仍对应固定父路径，不读取其他配置文件。
NativeDirectoryWatcher.begin_stopping() -> None                       [sync]
  幂等；停止rearm，Windows只发CancelIoEx请求，Linux标记不再read。
NativeDirectoryWatcher.aclose(deadline: float) -> bool                [async]
  在共享预算内取消并观察完成后释放句柄/fd；false为清理未证实，不得报告资源已释放。
InventoryReloader.start() -> Literal['active','degraded']              [async]
  先注册原生监视再重扫，拥有一个event pump task和一个候选worker task。
InventoryReloader.begin_stopping()                                    [sync]
InventoryReloader.aclose(deadline)                                    [async]
  封闭发布门、停止pump/worker，观察原生取消和所有已启动本地工作；不新增监视线程。
```

PreparedInventory 为 ssh.py 的私有适配器结果（ResolvedNode + Endpoint + 已导入 key），不进入公开 DTO；registry 只传递给 pool。现有校验阶段已导入 key，pool 为可用对象再次导入的既有成本允许保留，不能为了减少一次导入而跳过候选校验。不要持有 pool 锁做文件/密钥 IO。

`InventoryRegistry(initial: InventoryCandidate, sessions: SessionManager, sink: JsonlAuditSink)` 在 `await sessions.start()` 后构造：SessionManager 保留现有 Catalog 构造输入，start 为初始节点分配 revision 并建立当前映射；registry 使用该映射建立 generation 1，不重复安装或分配 revision。app 从 snapshot.nodes 和 inventory_bootstrap 的 group_names/known_secrets 构造 initial；仅对 bootstrap=None 的内部快照按节点首次出现顺序推导组名并使用 snapshot.known_secrets，不启动文件监视。runner 构造参数增加可选 registry/reloader，生产 serve 总是提供 registry；无 registry 的既有纯审计单测不得调用实际 SessionManager。

## 5. 原生目录监视与稳定内容重扫

### 5.1 最小后端、所有权与调度

严格落实总体 13.4/ADR-11：监视固定 inventory 路径的**父目录**、非递归，事件只表示“目标可能变化”，实际内容始终重新打开目标文件读取。仅用标准库 asyncio/ctypes/os/struct；不增加依赖或同步阻塞监视线程，不让默认 executor 跑无限期 ReadDirectoryChangesW / 阻塞read / 无界WaitForSingleObject。两个后端位于一个私有文件，不扩展 ports.py 为通用插件系统。

InventoryReloader 拥有两个 asyncio Task（均登记、观察异常、幂等join）：

- **event pump**：每 `NATIVE_TICK_S=0.05` 秒调用一次 poll_nowait，原生完成取出后立即重新布防；每tick处理至多一批、至多64KiB通知，防止事件风暴占满loop。只更新递增 hint_seq、合并标志及一个 asyncio.Event，不保存无限队列，不解析/校验inventory，不等待审计。候选worker做慢IO时pump仍推进。
- **candidate worker**：唯一允许读取/完整校验/prepare/publish的执行者。等待dirty Event、稳定复查deadline或 `RESCAN_INTERVAL_S=2` 的兜底时刻；重扫不是第二个发布路径。线程只承接有限的文件采样/密钥导入，不承接原生通知等待；同一类本地检查最多一项在途并且保留所有权。

内部常量另为 `DEBOUNCE_S=0.2`、`MAX_DEBOUNCE_S=1`、`STABLE_SAMPLE_GAP_S=0.5`、`REBUILD_RETRY_S=0.5`、`REBUILD_WINDOW_S=10`，单元测试可注入时钟/adapter，不新增服务配置/CLI入口。长期监视handle/fd由adapter独占，只在同一loop线程操作；身份检查工作线程仅取得固定路径和启动时缓存的原目录身份，独占其短寿命检查handle并自行finally关闭，不访问/关闭共享监视handle，避免fd复用/取消竞争。

### 5.2 WindowsDirectoryWatcher

采用 `ctypes.WinDLL('kernel32', use_last_error=True)`，每个函数明确 argtypes/restype，HANDLE/指针/ULONG_PTR按解释器位宽声明，INVALID_HANDLE_VALUE不能用32位整数截断。OVERLAPPED按平台ABI定义，缓冲区为DWORD对齐的32KiB数组；不依赖私有asyncio Proactor API，不改变现有loop policy。

1. CreateFileW 打开父目录：`FILE_LIST_DIRECTORY`，共享 `FILE_SHARE_READ|FILE_SHARE_WRITE|FILE_SHARE_DELETE`，`OPEN_EXISTING`，`FILE_FLAG_BACKUP_SEMANTICS|FILE_FLAG_OVERLAPPED`。只持父目录handle，不长期持inventory文件handle，允许编辑器原子替换。创建一个自有manual-reset event放在OVERLAPPED.hEvent，任一后续初始化失败都逆序关闭已分配资源。
2. `ReadDirectoryChangesW(..., bWatchSubtree=False, FILE_NOTIFY_CHANGE_FILE_NAME|DIR_NAME|LAST_WRITE|SIZE|ATTRIBUTES|SECURITY, ..., &overlapped, None)` 提交一个异步请求。poll_nowait仅用 `GetOverlappedResult(..., bWait=False)` 查看完成；`ERROR_IO_INCOMPLETE`只是暂无结果，不是故障。不使用同步ReadDirectoryChangesW或blocking Wait调用。任一时刻最多一个未完成请求，不在完成前复用OVERLAPPED/缓冲区。
3. 完成后在有界缓冲中严格校验 FILE_NOTIFY_INFORMATION 的 NextEntryOffset/FileNameLength/UTF-16长度；目标basename按Windows路径大小写语义比较。ADDED/REMOVED/MODIFIED/RENAMED_OLD_NAME/RENAMED_NEW_NAME任一匹配即DIRTY，不要求配对rename；不打开旁边临时文件。畸形记录、零字节完成或ERROR_NOTIFY_ENUM_DIR均视为RESCAN（不能当“无变化”）。解析/拷贝必要标志后重置event并立即重新提交通知，再唤醒worker。
4. ReadDirectoryChangesW不负责报告被监视目录自身替换。因此start在loop缓存GetFileInformationByHandle的卷号/FileIndex，每2秒和任何异常后把该身份与固定父路径检查结果比较：受控本地worker重新打开同路径的短寿命目录handle并查询身份，短handle必须finally关闭，不访问共享监视handle；不在pool锁内执行。身份改变、目录丢失或通知请求错误为REBUILD，不能继续相信旧目录handle仍监视新路径。
5. begin_stopping先禁止rearm，再对本次OVERLAPPED调用CancelIoEx；ERROR_NOT_FOUND可能是完成竞争，不等于可直接释放。aclose在剩余共享deadline内，每个native tick用GetOverlappedResult(FALSE)观察正常完成、ERROR_OPERATION_ABORTED或其他已完成失败，观察到完成才关闭event/目录handle并释放缓冲。停止后的完成通知被丢弃，绝不唤醒发布。

**原生取消硬边界**：CancelIoEx只请求取消，并不保证立即完成。不得用async task.cancel或close后立刻释放ctypes内存来伪造收敛；若deadline内仍IO_INCOMPLETE，返回false、固定 `WATCH_SHUTDOWN_INCOMPLETE`，把未完成请求的handle/event/OVERLAPPED/buffer保留在adapter模块的进程寿命强引用保留表，停止所有pump/worker，等待进程退出的OS回收，不无界join也不留下等待线程。此为显式降级异常，不是“无句柄泄漏”成功：正常本地目录用例必须证明可观察取消并清空资源；若实际平台反复不能收敛，不能宣称自动监视已可靠交付，按标准7记录重启/外部进程结束边界。保留表只容纳已停止未完成请求，不再次用于监视/发布；不为此建立长期重试服务。

### 5.3 LinuxDirectoryWatcher

Linux时才用 `ctypes.CDLL(None, use_errno=True)` 绑定libc的 inotify_init1/inotify_add_watch，明确签名；缺少符号/不支持平台直接不可用，不调用shell命令。`inotify_init1(os.O_NONBLOCK|os.O_CLOEXEC)`建立自有fd，add_watch监视固定父目录；请求mask为 `IN_CREATE|IN_DELETE|IN_MOVED_FROM|IN_MOVED_TO|IN_MODIFY|IN_CLOSE_WRITE|IN_ATTRIB|IN_DELETE_SELF|IN_MOVE_SELF|IN_ONLYDIR`。IN_UNMOUNT/IN_IGNORED/IN_Q_OVERFLOW等自动报告位在解码阶段单独处理，不依赖将输出位加入请求mask。不监视目标inode，不依赖rename cookie配对。

poll_nowait用一次有界 `os.read(fd,65536)` 取通知，EAGAIN返回NONE，EINTR留待下tick；struct按本机字节序解码 `iIII + len字节name`，严格核验长度，name以os.fsencode(target.name)逐字节精确匹配。IN_Q_OVERFLOW（包括wd=-1）优先返回RESCAN并标记需要重新注册；IN_IGNORED/IN_DELETE_SELF/IN_MOVE_SELF/IN_UNMOUNT为REBUILD，无name事件不能被basename过滤掉。缓冲不完整/意外fd错误不能忽略为无变化。

每2秒用父路径stat身份(st_dev,st_ino)复核add_watch时记录的目录身份，捕获未收到self事件或目录被移走后同名重建。注册前后身份不一致则不标active；重建关闭旧inotify fd后创建新实例，避免旧wd/IN_IGNORED与复用wd混淆；成功后请求全量目标重扫。无需asyncio.add_reader，统一50ms非阻塞pump即可；aclose与read同loop线程串行，停止pump后os.close自有fd一次即释放该实例全部watches，没有后台阻塞read线程或额外唤醒pipe。

### 5.4 启动、丢失恢复与降级状态

状态为 `active → recovering → active/degraded → stopping → closed`。start先完整注册原生父目录监视，再起pump/worker并立即重扫；startup source_digest仅作基线，不能把第一次新样本默认为已经接受，从而漏掉prepare到注册间的修改。创建handle/event/fd或首个通知请求/add_watch失败必须清理部分资源，记录固定WATCH_UNAVAILABLE，在旧启动generation上以degraded运行HTTP；本次进程不自动改用纯轮询发布，修复后需重启。

active时，即使丢失普通通知，2秒兜底重扫也检测最终稳定bytes；同大小/mtime不变也比较内容。溢出/畸形事件触发RESCAN并验证目录/重新注册，丢失父目录身份则立即进入recovering并递增watch_epoch。**recovering期间暂停发布**，保留当前generation，pump先关闭旧adapter，再每0.5秒尝试make_directory_watcher/start重新注册固定父路径，总预算10秒（每次不能重置预算）；旧Windows请求取消观察最多使用min(1秒,恢复剩余预算,关停剩余预算)，若未完成直接degraded，不堆积新旧请求。不递归注册祖先目录、不放宽ACL或创建目录。成功进入active、再递增epoch并立即重扫，期间变化合并为最终状态；超时/权限拒绝/未知不可恢复错误进入degraded，关后端并停自动候选worker，只有重启恢复，不以永久兜底轮询掩盖原生后端失效。

每份候选开始时捕获active epoch；发布前用publication_guard在第6.2节锁内检查 `not stopping && watcher_state == active && watch_epoch == captured_epoch`。目录重建/监视失效期间做完的候选必须丢弃并重新稳定采样，防止等待审计barrier时发生失效却迟到提交。guard失效返回false的候选不得标记为已接受/缓存成功；worker只在当前epoch仍有效且候选确与registry已接受值相同时，才把“语义无变化”的false记作已检查。原生后端自身不持pool或audit锁；degraded事件仅为固定类别，不泄露路径/原生异常。

### 5.5 去抖、双稳定样本与单一候选

原生事件与periodic RESCAN都只合并为dirty：首hint后0.2秒开始读取，重复事件延长quiet窗口但不超过首hint+1秒；持续风暴亦安排有界检查，不无限等待“最后一个事件”。Event清除/seq捕获在同一loop同步段完成，worker读期间的新hint保留为一次后续检查，不丢失、不生成并发worker。

采样在受所有权管理的to_thread工作中执行，检查普通文件，比较path stat、open后fstat、读完fstat及末尾path stat；一次读取的身份/长度/元数据不一致则INVENTORY_UNSTABLE。相邻两份可读**原始bytes相等且至少相隔0.5秒**才构造完整候选，不用mtime代替内容。SHA-256仅用于内部判等、不写日志。稳定样本复查按deadline执行，不等待第二条OS事件；采样缺失/权限失败/半写非法JSON不改变current。

同一有效内容仅处理一次；确定性JSON/schema/重名/环境/encoding错误按内容去重，内容改变再试；KEY_LOAD_FAILED/CONFIG_READ_FAILED等可能恢复的外部资源错误在active时每5秒重试，同类重复诊断至多60秒一条。parse_inventory读key/JSON解析和pool离线prepare串行在受所有权管理的线程任务执行，pump不被它们阻塞；准备完重新取一致样本，bytes或epoch不符就丢弃。只剩一个后续检查标志，最终稳定状态会被发现，不保证采纳两次检查之间短暂出现又消失的每个版本。legacy仅服务节变化仍不更新服务或递增相同inventory代。

### 5.6 可验证范围与发布方约定

普通本地文件系统、有限IO与健康原生后端前提下，事件驱动路径的测试目标为最终稳定内容后 `<=2秒+候选校验耗时`；丢失事件由兜底重扫检测，宽限目标 `<=4秒+校验耗时`；重建另加最长10秒恢复窗口，不是硬实时SLA。稳态每2秒一次整文件兜底读，事件去抖和稳定样本另需读取；内存O(inventory+候选+在途旧代)及固定32/64KiB事件缓冲，不新增inventory/节点裁剪限制。

推荐同目录临时文件写完/关闭后原子replace目标，不把临时文件设为source。无效半写必拒绝；连续两个相等且恰好合法的中间JSON无法证明不是最终配置，不声称原生CLOSE_WRITE/稳定窗口可提供跨平台编辑事务。只长期持父目录监视handle/fd，采样文件及时关闭；Windows共享删除避免阻止替换。不保证网络共享、恶意路径替换、永久内核IO或宿主强杀；文件系统及有限取消行为必须分别实测，不能由API可用性推导Windows/Linux可靠性。

原生API核对依据：Microsoft Learn 的 ReadDirectoryChangesW、CancelIoEx/GetOverlappedResult 文档，以及 Linux man-pages 的 inotify(7)/inotify_init(2)。实施必须验证ctypes ABI、通知边界与实际取消行为；文档/API查询不是平台实测证据。

## 6. 完整校验与原子发布

### 6.1 候选完整性

将 `config.py` 现有 `_pairs/_bad_constant/_finite_float`、InputModel、Group/Defaults/Node、`_explicit/_secret/_node/_encoding` 抽成共享调用路径。split 启动、legacy 启动和 reload 使用同一 inventory 解析器。依次覆盖：

- UTF-8 无 BOM、JSON 根对象、所有层重复键和非标准/溢出数字；所有字段 strict/extra=forbid，拒绝 bool 当 port/错误容器/null。
- Group name 唯一，Node name 全局唯一（跨组同名仍拒绝）；name/tag 规则、重复 tags；保留有序组、空组和有序节点。
- 内建→本组 defaults→节点的字段出现语义；列表/SecretSpec 整体替换，仅四类字段允许 null 清空，不跨组继承。
- 所有声明的密码/passphrase 来源，包括后来被覆盖的来源，都先解析；缺失/空环境值、来源并存/非法 source 拒绝。
- 每个有效节点最终 host/username/认证组合、text encoding、私钥路径/读取/解密导入检查；pool 离线 prepare 再用既有 Endpoint.from_node 归一化，避免只在新节点首次连接时才发现无效 host。
- 私钥内容冻结到候选 bytes，运行中建连不重新打开 key 文件。已有“未实际使用的 defaults 密钥路径只做输入/秘密来源校验，最终节点才读 key/查 encoding”的语义保持，不额外要求空组必须是可连接目标。

任一候选失败均不改变 generation、当前 entries、quota 或 known_hosts；正常失败不用 traceback、原始异常、模型 dump、实际名字/路径作诊断。复用 StartupError 的类别和受限字段位置（索引数字、字段白名单、未知占位）；内部新增 UNSTABLE/WATCH_FAILED/SERVICE_STOPPING 等固定结果，不把这些注册成 MCP 工具错误或返回配置管理结果。

### 6.2 线性化与发布事务

registry 与 SessionManager 共享同一 `state_lock`（沿用 manager._lock，不再增加第二个池状态锁）。admit、install、claim、reaper 选择和 release 都在这个锁保护下操作；锁内不得 await IO/关闭/审计或导入 key。

发布顺序：

1. 锁外 parse candidate、构造只读 Catalog、准备 endpoints/keys 和 Redactor 的秘密并集状态；不根据锁外观察的 lease/flight 计数决定关闭。
2. 取得 sink.redaction_barrier（原 `_async_lock`），先等待早先 append 完整投影/写入结束；再取得 state_lock。**固定锁序：audit async lock → pool state lock**。操作路径不得持有 pool 锁等待 audit，线程 IO 不获取 pool 锁。
3. 再检查 registry/manager/reloader stopping、sink.available，以及提供时的publication_guard。guard仅同步读取监视active/epoch，无IO、无副作用，失败/抛错发生在任何可见变更之前；stop或guard失效就丢弃候选，不扩展秘密或改变pool。inventory语义完全相同则不递增generation。比较包含group_names、顺序、所有有效节点字段及候选秘密集合；不以源mtime判等。
4. 在锁内调用 plan_inventory，仅规划并分配全部新 entry/NameQuota/映射，先用 plan.revisions 构造 new_generation；这些步骤可失败但不改可见状态。随后无 await 地安装 Redactor 新状态（先于发布）、install_inventory(plan) 的 pool 映射/旧 entry draining 状态，最后赋值 `_accepted_candidate` 和 `registry._current = new_generation`。commit 部分只安装已建对象，不执行 key 导入/有意抛错的回调；秘密加多不回退。退役关闭任务在计划/提交中登记所有权，锁外启动或观察，不能出现未跟踪的 create_task。
5. 释放锁和 barrier 后启动/观察已登记的空闲退役关闭任务，写 ReloadRecord。关闭失败不能回滚 current；成功记录写失败亦不能回滚或重做操作，沿用 sink 故障熔断新业务的策略。始终禁止“为了写成功日志”重放已经执行的命令或传输。

逻辑线性化点为 current 指针赋值；admit 同锁读取，保证每个操作全旧或全新。同步 commit 不调用可取消的协程；测试故障钩子设在 commit 前，不用不安全的“半更新后 try/except 回滚”。所有迟到候选必须重新检查停止状态，退出后不得发布。

ReloadRecord 使用固定字段：event=`inventory_reload`，result=`published|rejected|watch_degraded|watch_recovered`，时间、旧/新 generation 编号（失败相同）、整数节点/组数、稳定 error_code 和安全 location。不包含路径、源 digest、revision 签名、host/username、凭据或原始配置。正常重复内容无日志风暴；审计目的地语义不变，失败 fallback 仅固定 stderr 提示，不新增独立日志系统。

## 7. 操作、连接与清理的代际所有权

### 7.1 入场绑定及结束

OperationRunner 注册 `_active` 并创建 context 后、**任何 started 写入/业务排队 await 前**调用 registry.admit。admit 只保留配置使用权，不消耗 SSH 操作并发额度，不连接 SSH；锁内完成保留和返回，中间无取消点，runner 将返回值立即赋给 context.binding，并由已设立的顶层 finally 接管。admit 锁竞争计入从 run 起算的同一 timeout；服务停止仍优先拒绝新调用。admit 本身超时/停止而尚未绑定时，不调用业务 callback；按既有固定结果处理，不留下 reservation。

- list_nodes 使用 `context.binding.generation.catalog`，即使 started 阻塞期间发生 reload 也返回完整入场旧列表。
- command/transfer 在原参数校验之后对绑定执行 require_bound_node(name)，未知节点固定为当时 NODE_NOT_FOUND；参数错误仍优先 INVALID_ARGUMENT，不因为提前保留而改变现有校验次序。
- command 用绑定 node.encoding 解码，用同一个 binding acquire；禁止 catalog 查旧、pool 查新的组合。服务 limits/filter 来自启动值，不重新构造策略。
- runner 在顶层 finally 释放 binding，覆盖 started 失败、invoke 失败、timeout、AnyIO/asyncio 重复取消、finished 失败；释放在业务清理与 finished append 结算之后，且遵守 `_settle()` 所有权模式。
- 缺失/已释放/外来 manager binding、context name 不符、terminal context 均 INTERNAL_ERROR，不做当前目录的 fallback。直接池单测需显式 admit/release，而不是给生产 API 留绕过入口。

### 7.2 复用、退役与额度

PoolEntry 改以 NodeRevision 为键，同时维护当前 name→revision 与“所有尚未回收 entries”集合；revision 递增整数永不重用（删除再添加亦新建）。比较只在同名当前节点之间进行：

- 连接身份逐字段精确比较 host、port、username、password、private_key 的解析路径和 frozen bytes、passphrase、encoding。任何一个改变则新 revision；使用实际值比较，不记录秘密散列，不只比较 key 路径。更换认证来源但解析结果完全相同可复用。
- 仅 tags/description/os_type、group、排序变化保留 revision 与健康连接；binding.node 仍是各自 generation 的新/旧 ResolvedNode，不把 entry.node 当作新公开元数据来源。defaults 按最终有效字段比较。
- 新增/重命名建立新 entry；删除使旧 entry draining。reload 不预连任何目标。
- **entry.draining 与 handle.retiring 分开**：前者禁止发布后新入场业务获得该 revision；后者沿用现有不可用/关闭含义。不可为了 reload 把在用 handle 标成 unusable 并 abort。
- 发布前 admit 已登记 reservation 的操作（包括等待 started、传输锁、Node/global 额度或 flight 的操作）是已有操作，允许兑现原 reservation 并完成原目标租约；不能因当前节点已删/改而失败或改连。所谓“停止新租约”是停止新业务入场，不撤销已有 reservation。不得只数已实际发出的 lease，否则会误关尚在排队的旧操作。
- 旧 entry `admissions == 0 && lease_count == 0 && pending_claims == 0` 且无仍被需要的 flight 时才启动关闭；无保留/租约的旧空闲连接立即退役。最后 release_binding/release/leave_flight 都触发同一 drain 检查。精确 entry/handle 对象检查防止迟到 close 清掉新映射。

保留一个进程全局 semaphore；NameQuota 按 name 跨全部旧/新 revision 共享，Node→global 的获取顺序保持，不因 reload 重置令牌。删除再添加同名时，只要旧 reservation/lease/entry 未收敛就复用其 NameQuota；无当前引用且全部引用结束后可回收。重命名按新 name 单独计额，但仍受全局限制。

### 7.3 flight、reaper 与 shutdown 竞争

- singleflight 按 revision 的 entry 分区。发布不取消仍有旧 reservation/waiter 的 flight；新 revision 不等待旧节点连接结束（同端点仍受既有 HostKeyStore.endpoint_lock 约束）。等待者取消不取消其他等待者；最后 waiter 离开沿用 abandoned/关闭半连接策略。
- flight 完成时只能发布到它捕获的 entry，不按当前 name 查写；即使 entry 已 draining，仍可供已有 reservation 使用。若已无人需要/closing，则关闭迟到连接。保留 pending_claims 在返回前取消窗口的保护。
- reaper 遍历当前及排空 entries；选择与 claim/drain 使用同一锁。健康连接只有无租约、无 pending claims 才能按空闲期关闭；draining reservation 尚未兑现时可保留连接至操作完成，不能按“当前不可见”强关。
- shutdown 遍历 all_entries、handles、flights、leases、acquirers 和 owned close tasks，不只当前 name map。force close 和晚到 lease.aclose/release_binding 幂等，不双还额度、不出现负计数。
- 不自动重放 SSH exec、SCP payload、rename/commit 或 finished 日志。重新建连仅用于尚未发送业务或原目标清理，不等于重试已有副作用。

### 7.4 旧代传输清理

TransferService 不再持有用于运行时查找的静态 Catalog。传输业务从 context.binding 取得节点，等待现有全局传输锁也不改绑定。

在 `transfer.py:341-344` 的 cleanup_context replace 中保留**同一 OperationBinding**（只是复制 deadline/cleanup 栈，不新增独立 admission、不提前 release）；失败连接释放 lease 后调用 `acquire(original_binding, cleanup_context)`。这属于原操作的保留使用权，可以对已 draining entry 重连，但只到旧 frozen endpoint/账号/key，仍执行原 TOFU，不读取当前同名节点。

仍遵守：先关原 SFTP/坏连接并归还旧 lease，再拿 Node/global 额度避免 slots=1 自锁；只有 ledger 中已确认归本次所有的暂存文件可删除；不重发 payload 或不确定 commit。原目标断开、凭据已撤销、停止中或清理预算耗尽时只能 best-effort、partial/uncertain=true 并记录固定类别，不切换新节点“清理成功”。同名新目标放置同路径诱饵文件的回归测试必须证明其从未被访问/删除。

## 8. 脱敏、known_hosts 与生命周期

### 8.1 脱敏

采用**进程寿命单调并集**，不为旧秘密实现引用计数回收：所有成功候选的秘密至少保留到退出，严格强于“旧代操作结束”。复用 `_explicit()` 收集被覆盖的密码/passphrase/私钥输入路径，并保留最终 key 绝对路径、as_posix、可解码完整私钥文本/正文行的既有收集规则；Bearer 永远保留。固定正则不热更新。

新秘密通过 redaction_barrier 在发布前纳入整条记录的脱敏状态；一次 `_sanitize()` 不能一部分字段用旧规则、一部分用新规则。早于 barrier 已完成写出的记录不追溯重写，系统不能识别尚未成功配置的未来秘密；文档不能承诺回溯脱敏。被拒绝候选从不记录原始值，亦不改变 current。

成本：长运行且频繁轮换会积累秘密匹配规则和内存；不静默设上限或淘汰旧秘密，定期受控重启可清理。没有必要为本任务建立按代 secret GC 系统。

### 8.2 known_hosts 不变

reload 的 parse/prepare/install 不调用 HostKeyStore 的 pin 更新/删除/重载，不关闭/重建 store 或其 OS 锁。没有远端操作时 reload 前后 trust 文件 bytes 和 pins 应完全相同。

同名改 host/port 在以后真实握手时按新 endpoint 进行既有 TOFU；同端点改凭据不改变 pin；同端点换服务器 key 仍 HOST_KEY_CHANGED。旧清理重连也不能绕过校验。测试中后续连接新增新端点 pin 属于既有建连语义，不应误称“reload 改写 known_hosts”。

### 8.3 装配、停止与降级

启动：prepare完整加载→创建redactor/store/sink→SessionManager.start→初始registry/generation→reloader.start先注册原生父目录监视，再启动pump/唯一候选worker并立即重扫→创建HTTP。原生后端初始化失败且部分资源已安全清理时，仅禁用自动触发、记录固定degraded诊断，旧启动generation仍可服务；不是静默纯轮询成功。其他既有初始化失败仍拒绝服务并逆序清理reloader/runner/sessions/sink/store，保持_safe_logging到最后。watch任务从start起登记，HTTP bind/SDK失败也须关闭，不依赖HTTP已监听。

将 reloader 作为 runner 的可选内部生命周期依赖；`OperationRunner.begin_stopping(deadline)` 同步封闭 registry admission 和 reloader 发布门，再通知 sessions；`_Server.shutdown` 现有调用及 app finally 都覆盖这一入口，不只在 finally 才停监视。

退出顺序：

1. 同步设置 stopping、共享首个 deadline，拒绝新业务及 reload。
2. reloader.begin_stopping同步关闭发布门、增加epoch、调用adapter.begin_stopping请求原生取消，并唤醒pump/worker停止等待；禁止rearm/重建/新采样。aclose持有唯一close_task，先join不再运行原生调用的pump，再在共享deadline内观察Windows取消完成/关闭Linuxfd，记录明确bool完成结果；候选worker取消仅封存未开始工作，已提交的文件采样/密钥线程结果必须接管、关闭文件并join，迟到结果丢弃。两个任务异常由reloader收敛，不允许在故障task内自await：用登记的close_task负责关闭，排除自身后join其余task，重复aclose复用该task。不得在关闭adapter后让旧pump再读复用fd。
3. runner 按同一剩余预算 drain/取消操作，让旧清理结束并释放绑定。
4. sessions 关闭 all_entries/leases/flights/reaper/close tasks；最后 sink drain 与 store 解锁。

原生监视不新增常驻等待线程：Windows是一个OVERLAPPED请求、Linux是非阻塞fd，pump仅在asyncio.sleep/Event等待，停止空闲监视不依赖再来一条文件事件。aclose不使用无限WaitForSingleObject/GetOverlappedResult(TRUE)/thread.join；Windows取消未完成必须走5.2的强引用保留与固定失败结果，不能把未确认清理写成“句柄已释放”。有限本地to_thread采样/身份检查/密钥工作仍按现有LocalIO/_settle接管，取消await不是停止线程；有限慢IO可能延长最终结算，永久内核IO/计算阻塞仍需外部进程管理器结束，不承诺进程硬退出。

目标文件短时不可读只保留旧版本并按5.5重试，不等同原生watch失效；目录身份丢失/通知API失败按5.4有限恢复，任一pump/worker未预期异常必须观察、封闭发布门、关闭另一任务/adapter并记录watch_degraded。原生不可用/未知平台采用静态generation，恢复方式只说明**修复后重启**；平台可靠性未被验证则在交付文档按7降级，不能由兜底重扫或mock证明原生要求已满足。内部publish仅用于核心测试/自动worker，不包装手动命令，不新增控制面或无界重启循环。

## 9. 测试拆分、证据与可测目标

遵循现有隔离 fixture 和标记。核心同步解析不需要网络；async 单测用 asyncio.run，竞争使用 Event/Queue 或有限 worker 屏障，真实文件监视用最终条件等待+硬 watchdog，不用长 sleep 冒充同步证据。测试 finally 必须释放屏障、关闭临时文件/进程、join 任务，不能测试超时后遗留运行者。

### 9.1 建议测试文件与矩阵

| ID / 文件 | 必测场景与断言 |
| --- | --- |
| C1 `tests/test_config_input.py`、`test_config_resolution.py` | split/legacy 两种输入；两来源互斥；inventory 禁服务字段；重复键/未知字段/严格类型/null/重名/空组；继承、列表替换、四 null 清除、跨组独立；来源完整解析/环境缺失；私钥缺失/目录/损坏/加密/错误口令/冻结 bytes；encoding；新路径三基准；POSIX 原生路径（仅真实 POSIX 判为实测）；原 Windows 路径回归 |
| C2 新 `tests/test_inventory_reload.py` | 从真实 bytes 解析→prepare→publish 的核心测试：非法完整候选零变更；Endpoint 非法在发布前拒绝；成功时一指针切换；groups/defaults/add/remove/rename/order/空组变化；完全语义相同不增代；service 固定对象/Token/filter/limits/sink/store 身份不变；known_hosts bytes 不变；环境 dict/os.environ/.env 变化不被采用 |
| W1 新 `tests/test_inventory_watcher.py` | 注入原生hint/采样/时钟的控制器状态机：去抖有最大1秒不被风暴饿死、双稳定样本（只一条hint仍有后续复查）、重复/合并只发布一次；same mtime+size不同bytes；校验中A→B→C只收敛最终C；原子替换/半写/缺失/短暂不可读；失败去重/5秒重试；静默丢事件由periodic重扫发现；recovering期间与审计barrier后epoch guard失效均零提交 |
| W2 新 `tests/test_inventory_watch_native.py`（确定性替身） | 分别注入WinAPI/libc边界，测FILE_NOTIFY_INFORMATION/inotify_event多条/边界/畸形/无name/溢出与rename不配对；Windows IO_INCOMPLETE/零字节/ENUM_DIR、rearm失败、CancelIoEx成功/NOT_FOUND/正常完成/ABORTED竞争、句柄ABI宽度与仅完成后释放；Linux EAGAIN/EINTR/Q_OVERFLOW(wd=-1)/IGNORED/MOVE_SELF/DELETE_SELF/UNMOUNT、重复close/fd复用保护。逐分配点启动失败逆序关资源；未知平台固定不可用，禁止fallback纯轮询发布。替身结果不算原生实测 |
| W3 新 `tests/test_inventory_watch_native.py`（实际平台） | 在真实当前OS临时本地目录直接运行相应adapter：实际写/close/create/delete/rename-old/new/os.replace与中文basename；旁边临时文件不被读取；停用控制器周期兜底重扫仍须收到真实DIRTY并最终更新，以证明不是兜底冒充原生。目录移走/删除再原路径重建须重注册后恢复；相同mtime与大小但不同bytes仍能识别内容。真实权限/目录删除若平台条件不能证明则单独skip并说明；退出后目录可删除且实际handle/fd回到基线 |
| W4 同上原生故障与进程用例 | 溢出/丢事件用受控batch注入证明恢复算法；可额外制造原生事件风暴，但未观测到真实overflow不得报为真实溢出实测。用有限watchdog的独立子进程执行空闲未决通知shutdown、通知完成与stop同轮、反复start/close及恢复期间退出，确认无需再写文件即可退出、无监视线程/任务/正常句柄残留；父进程finally kill/wait/关闭测试管道。极端永不完成取消仅用替身验证失败结果/内存保留，不将其称为成功无泄漏 |
| G1 `tests/test_inventory_reload.py`、`test_operations.py` | 在 started 写入屏障前后 reload；排队/未 acquire 操作维持原 binding；未知 name 后新增仍返回原 not-found；list_nodes 并发循环只出现完整 old/new 有序列表；started 失败/超时/finished 失败/AnyIO及重复取消均释放 admission；参数错误优先级、审计每次恰一 started/finished（started 写失败例外） |
| P1 新 `tests/test_inventory_sessions.py` | 复用既有受控 connector/store：host/port/username/password/passphrase/private_key路径与bytes/encoding 分别变化；只改 metadata/group/order 不换连接；删除/再添加/rename；在途旧 lease 不被 close，旧 reservation 可兑现，最后引用释放才 close；空闲旧 handle 立即 close；旧迟到 close/invalidate 不影响新 entry |
| P2 同上及 `tests/test_sessions.py` | flight auth/commit/claim 屏障与 reload；一个 waiter 取消、最后 waiter 取消、迟到 flight；reaper/claim/release/reload 两种顺序；同名跨代 NodeQuota=1、global=1 不超发/不双还，热节点不占 global 阻塞别节点；删除再添加不重置额度；old entries 从 all_entries 回收；stress 多次发布后计数归零 |
| T1 `tests/test_transfer_integration.py` | 双协议、上传/下载、失败/取消至少定向参数化：旧 A 创建暂存→同名发布 B→A 连接失效→清理重连只打 A；B 放同路径诱饵不可被访问；删节点亦可用原 reservation 清理；A 不可达/凭据撤销/stop 时 partial=true；slots=1 不死锁；payload/commit/用户命令执行次数不增加；本地 fd/LocalIO/ledger 清理结算 |
| S1 `tests/test_audit.py`、`test_audit_console.py` | 新秘密/旧秘密均脱敏（被覆盖声明、加密 key 路径/正文亦包含），三目的地；新秘密在 publish 前注册；慢 append 与 publish barrier 两种调度顺序，整条字段使用一致状态；旧代 finished 在 reload 后仍脱敏；失败候选错误/日志不含 host/path/秘密，诊断只安全 location；sink 失败不 rollback/replay |
| L1 `tests/test_lifecycle.py` | 监听前失败、service cancel/bind/SDK启动失败均关原生adapter和两task；逐初始化点故障/首个请求失败/缺符号降级但不部分应用；校验/目录重建/原生取消期间shutdown；同一首个deadline及幂等close；无新hint也能停；worker迟到结果与epoch guard零发布；有限线程接管后释放；关闭顺序watch→runner→sessions→sink→store；取消超时必须显式failure而非虚报资源全释放 |
| H1 `tests/test_http_integration.py`、`test_gateway_integration.py` | 真实 HTTP/官方 SDK 保持同一服务与会话：文件自动替换后新 list/命令采新代，既有长命令保持旧目标/encoding；四工具 schema 无 reload；Token/Origin/监听/limits/filter/logging 改 service 不生效；legacy 只 groups 生效；保留未筛选全列表/精确与ALL语义、安全投影 |
| D1 `tests/test_examples.py`、`test_cli.py` | split 双样例复制/路径替换后真实 load；legacy 启动回归；--help/工具/路由不增加 reload；推荐命名受 gitignore 保护；artifact smoke legacy 仍有效且新模块可打包；README 不宣称 Linux/跨平台已测 |

现有直接 `SessionManager.acquire(name, context)` 测试（`test_sessions.py`、`test_ssh_integration.py`、transfer fixture）须迁移到显式生成 binding，或由公共测试 helper 先 registry.admit 再运行 acquire 并在 finally registry.release。不能删掉既有 singleflight/known_hosts/SCP pending/LocalIO 取消测试来降低适配成本；单测断言同时检查当前 map 与 all_entries，不把“map 空”当成没有旧资源。

### 9.2 量化/结构化验收证据

- 正常有限 IO：所有失败后 current/generation 不变；成功观察只为完整 old/new；最终全局/NameQuota 等于配置容量，admissions/leases/pending_claims 不为负，关闭后 owned tasks/handles/flights/acquirers/entry 引用清空。
- 内容连续稳定且正常IO：原生事件触发在`2秒+校验耗时`、丢失通知后兜底在`4秒+校验耗时`的宽限目标内，重建另计最长10秒窗口；每份有效内容只发布一次，风暴不增加task/队列数量。测试目标不是硬SLA，必须分别保留原生触发与兜底路径证据。
- 主机状态：单独调用 publish 无 SSH 调用且 trust bytes/pins 不变；后续真实建连的 TOFU 行为另测。
- 安全：敏感哨兵覆盖 stdout/stderr、所有 audit 目的地、HTTP/MCP 错误；只查日志并不足以证明安全。远端命令真实输出仍不按日志规则篡改。
- 设计阶段不运行测试/构建。实施者提供定向证据；test-runner 独立执行定向及全量回归、离线构建/产物 smoke。沿用现有 `.venv` Python3.14/锁，不安装 WSL、Docker 或新依赖以冒充跨平台环境。

原生资源证据须区分：API替身调用计数、真实当前平台handle/fd及任务终态、独立进程按期结束三类。Windows可用GetProcessHandleCount观察热身后多轮start/close资源不随轮数增长，并验证本adapter所有HANDLE均已关闭；Linux可在可用的/proc/self/fd对比前后fd及inotify描述符。测量本身的临时句柄须关掉，不把进程强杀退出当正常取消证据。Linux节点只在真实Linux runner运行，Windows节点只在真实Windows运行；跨平台字节解析器可用构造batch测，但不能篡改sys.platform加载另一平台后端冒充实测。

### 9.3 标准 7 的降级判定

为TASK-010单列Windows核心、Windows原生目录触发与取消、Windows兜底/重建、Linux核心、Linux原生inotify触发与取消、Linux兜底/重建的证据；每行记录OS/Python/提交、文件系统、实际后端、执行命令/结果、skip及未测项。分别标识真实原生事件与注入overflow/通知丢失等故障证据。当前只知道Windows/Python3.14存在，**没有任何本次原生监视测试结论**。

Linux runner未确认/不可用时，可交付已验证的Windows核心与原生监视，Linux仅标设计目标/未验证；标准2的双平台可靠自动监视不得标已满足，按标准7明确交付降级、未验证平台只支持重启生效的运维保证。任何后端无法初始化/可靠恢复/有限取消、未知平台，运行时静态保留旧generation并记录WATCH_UNAVAILABLE或WATCH_DEGRADED，禁用自动发布，修复后重启；不能改为纯轮询继续发布再声称符合原生监视要求。实现存在但证据不足与运行时后端失败要分别写明；不增平台开关、手动publish入口或替代管理端点。真实权限/overflow等证据缺口逐项记录，不用健康路径实测掩盖。

## 10. 七条验收标准映射

| 标准 | 设计位置 | 最低证据 |
| --- | --- | --- |
| 1 配置边界/迁移/路径/环境 | 3、4、6、8 | C1/C2、D1、H1，双样例与迁移文档一致 |
| 2 自动稳定监视与资源 | 5、8.3、9.3 | W1–W4/L1；原生触发、兜底、重建、有限取消分别取证；Windows/Linux未验证项按7降级 |
| 3 完整候选、失败安全 | 6.1、6.2、8.1 | C1/C2/S1；失败前后快照/池/信任不变 |
| 4 不可变代际及入场绑定 | 3.3、6.2、7.1 | C2/G1/P1/H1；等待started、排队及编码边界 |
| 5 pool/lease/cleanup/竞争 | 7、8.3 | P1/P2/T1/L1，所有资源与额度终态、零副作用重放 |
| 6 凭据脱敏/旧秘密/信任/环境 | 3.2、8.1、8.2 | C2/S1/T1，发布barrier前后及旧finished、trust字节证据 |
| 7 验证不足的显式降级 | 5.4/5.6、8.3、9.3 | docs/compatibility逐平台原生证据与README静态/重启边界；无纯轮询替代宣称或手动入口 |

## 11. 重要决策（ADR）与代价

### ADR-T10-01：双文件为推荐，旧单文件严格兼容

背景：固定 service 与动态 inventory 当前混在一个 JSON，直接破坏旧格式会放大迁移。选项：拒绝旧格式、运行期全量 ConfigSnapshot 重载、双文件+legacy projection。决策：新 inventory_file + 旧 groups 互斥；只热更 inventory。后果：旧部署无需立刻迁移，但必须维护两种源解析分支；legacy JSON 语法错误仍会阻止该文件的 inventory 更新，服务字段的运行期更改不生效。

### ADR-T10-02：原生父目录通知 + 目标重扫，符合总体 ADR-11

背景：总体设计13.4/ADR-11已经明确Windows/Linux父目录原生监视，不能以实现偏好替换。选项：ctypes最小原生adapter配重扫、引入第三方跨平台watch库、纯轮询（不符合既定约束）。决策：Windows OVERLAPPED ReadDirectoryChangesW / Linux非阻塞inotify，统一有界event pump，只给单一候选worker发合并hint；双稳定样本、2秒兜底重扫、父路径身份检查与有限重建共同处理原子替换、风暴及事件丢失。后果：增加一个小平台边界模块和ABI/取消/资源测试成本，换取符合总体设计且不引入长期阻塞监视线程；取消/可靠性无法证明或平台未知则明确按7静态降级重启，不能拿周期重扫冒充原生验收。

### ADR-T10-03：配置入场 reservation + revision pool，而非每代重建池

背景：只换目录会让 name 缓存及尚未 acquire 的旧操作错配；每个 generation 一套池会使并发额度和连接数膨胀。选项：全池强断、每代独立 manager、按有效配置 revision 共享 entries。决策：入场先保留 revision，metadata 复用、连接变化排空，NameQuota 跨代共享。后果：保留旧 entry 集合及引用计数，必须覆盖 started/排队/清理；换取无在途目标漂移和不因 reload 重置额度。

### ADR-T10-04：秘密进程级单调保留 + 审计发布 barrier

背景：旧 finished 与工作线程投影可能晚于 swap。选项：只保留新秘密、按代精细回收、并集。决策：成功候选秘密保留到进程退出，原审计 async lock 与状态锁构成发布 barrier。后果：实现和证明简单、旧操作不会失去脱敏；频繁轮换增加内存/匹配成本，不能追溯处理已写记录，可能被慢审计IO延迟发布。

### ADR-T10-05：保持启动信封内部兼容，不重设计全项目

背景：平铺 ConfigSnapshot 已广泛用于测试、HTTP安全和 dataclasses.replace。选项：整体重写配置API、保留原结构但逻辑拆分。决策：增加隐藏 bootstrap 元数据，运行期只使用 Registry 的 generation，固定服务字段原样保留。后果：短期有 nodes=initial 与 current 两种概念，必须命名/测试约束避免误用；降低无关文件迁移及破坏既有工具安全契约的风险。

## 12. 风险、待确认点与实施顺序

无新增产品待确认问题，修订方案符合ARCHITECTURE.md 13.3–13.4及ADR-10/11，不需要修改总体设计。既定配置/代际/清理/脱敏方案保留；原生API结构、有限重建、状态与降级边界已在本文件明确。实施不得自行退回纯轮询，也不得静默修改总体文档。

需如实保留的实施风险：Linux真实环境尚未确认；ctypes ABI/Windows原生取消/目录身份及Linux inotify权限与资源限额需实测；现有Windows local_path契约不因watcher可移植而扩展为整个服务Linux兼容；合法半写中间态无法绝对识别；永久OS IO/审计背压可能延长退出，Windows取消不完成必须显式保留原生内存并报告降级，不能虚报零泄漏；秘密并集增长及在途旧连接并存边界不变。

建议 fixer 按以下顺序实施，每步附相关测试，不另拆产品任务：

1. **配置与数据（C1/D1）**：抽共享严格解析、添加 bootstrap/候选模型、路径/快照、新双样例和 legacy 回归。
2. **pool 与 registry（C2/P1/P2）**：revision/NameQuota/all_entries、离线 prepare、共享锁原子 install/admit/release，保留握手/TOFU。
3. **操作与清理（G1/T1）**：runner 全出口绑定所有权、list/command/transfer 一致读取、原绑定清理重连；迁移直接池测试helper。
4. **脱敏与事务（S1）**：publication barrier、秘密并集、ReloadRecord，证明与 pool/current 一起线性化。
5. **自动触发与生命周期（W1–W4/L1）**：先实现两个原生adapter的非阻塞事件/取消/资源测试，再接hint合并、双稳定样本/兜底重扫/有限重建与startup/stop；无新入口，失效时静态降级重启。
6. **端到端及交付（H1/D1）**：真实 HTTP→隔离SSH回归、完整suite/产物由test-runner执行，README/compatibility逐平台留证或明确标准7降级。

本任务无 UI，故不添加 UI 设计占位章节。

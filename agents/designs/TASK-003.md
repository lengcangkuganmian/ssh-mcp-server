# TASK-003：SSH 会话复用与 TOFU 主机密钥实现设计

设计日期：2026-11-06。任务实现设计；设计无需用户确认；无 UI。只实现 TASK-003，不注册 TASK-004/005 工具，也不实现命令执行、过滤或文件传输。

## 1. 任务概述

依据 `TASKS.md:73–87` 和 `ARCHITECTURE.md` §4–6、§8.1–8.2、ADR-02/04，实现配置驱动认证、按 Node 的连接 singleflight、共享连接租约、TOFU 状态、操作额度与退出清理。保留单进程、单事件循环、单 HTTP worker、静态配置快照以及现有审计/错误边界。

基本不变量：

1. 每个 Node 至多一个正在建立/清理的连接代次和一条可租用连接；别名 Node 的认证与连接独立。
2. HostKeyPin 按配置端点身份共享，不能按 Node name、username、解析后的 IP 或 MCP session 分区。
3. 公钥回调只判定/暂存；真实握手验证持有证明、显式凭据认证成功、状态提交成功，三者全部成立后才发布连接。
4. 一次租约持有一个 Node 额度和一个全局额度；同一连接的租约各自独立，连接空闲回收不得关闭在用连接。
5. 每个调用保留原 OperationContext 的绝对截止点。等待额度、等待共享建连、等待端点锁及状态提交均计入，不能在进入下一阶段时重置预算。
6. 最后一个调用者退出、启动失败和 shutdown 均有资源所有者；不能遗留半连接、未观察异常的任务、正在写状态的线程或持有状态锁的句柄。

服务端仍以整体架构确认的 Windows 为交付基线；本任务按委派要求给状态锁实现 Linux 分支，不将其扩张为 Linux HTTP/目标端完整兼容承诺。实际主分支为 master；本设计不操作分支。

## 2. 现状与核验依据

### 2.1 现有代码

| 位置 | 已有能力 | 本任务处理 |
| --- | --- | --- |
| `models.py:67–97` | ResolvedNode 隐藏 repr，包含启动时冻结的 private_key_bytes；配置不可变 | 保留字段和构造契约，不重新读取私钥路径 |
| `config.py:398–427` | 启动已使用 import_private_key 校验密钥/口令，再保存原始 bytes | 会话适配器启动时从这些 bytes 导入可用密钥；不把第三方对象加进模型 |
| `models.py:214–233` | OperationContext、绝对截止点、remaining_s、AsyncExitStack | 直接沿用，不新建另一份操作上下文 |
| `catalog.py:33–38` | require_node 精确查找，未知 name 为 NODE_NOT_FOUND | 会话入口先使用它，再排队/连接 |
| `operations.py:35–44,62–155` | started 先写、总 timeout、固定错误、受保护清理及 finished | 保留 run 签名和执行语义；只注入可选 SessionProvider 并传递停止信号 |
| `operations.py:157–173` | 按一个 shutdown deadline 等待/取消登记调用 | 继续先清理调用，随后由 app 关闭共享会话 |
| `ports.py:8–22` | 仅 AuditSink | 增加租约及会话提供者最小协议 |
| `app.py:96–146` | 日志先于 HTTP 初始化、共享截止点、finally 清理 | 在日志前获取状态锁/加载状态，监听前初始化会话，按依赖反序退出 |
| `mcp_server.py:54–81,114–171,299–328` | 当前只注册 list_nodes；SDK lifespan 先 drain runner | 保留工具列表与 SDK 关闭职责，不加占位工具 |
| `errors.py:6–14,35–57,96–106` | 所需公开错误已有，消息固定 | 新增两项安全启动类别，公开 ErrorCode 集合不变 |
| `tests/conftest.py:32–85` | 默认禁止 asyncssh.connect/listen；仅 HTTP 或事件循环有受限网络许可 | 增加独立 SSH 隔离测试许可，不能只加 marker 后整体撤销防护 |
| `pyproject.toml:15,23–28` | AsyncSSH >=2.24.1,<3；pytest 无异步插件，已有两个 marker | 只新增 ssh_integration marker；继续同步测试函数内 asyncio.run |

当前未存在 ssh.py/known_hosts.py，也没有已有服务信任文件格式或迁移负担。委派提供的基线是 522 项测试通过；本设计未运行测试、构建或任何 SSH 网络连接。

### 2.2 本地 AsyncSSH 2.24.1 实际 API

下面路径均相对 `.venv/Lib/site-packages/asyncssh/`，依据本地安装的官方包源码；`version.py:29` 明确为 2.24.1。实施不得照搬不同版本示例。

| API / 源码位置 | 核验结果与设计约束 |
| --- | --- |
| `connection.py:9188–9304` | await asyncssh.connect(host, port, *, config, **kwargs) 返回 SSHClientConnection；内部 wait='auth'。connect 返回是认证成功边界，不是 TCP 建立边界 |
| `connection.py:2633–2684` | auth_completed 在 USERAUTH_SUCCESS 后调用，随后才完成 connect waiter；回调中不做持久化或发布 |
| `client.py:77–100,124–162` | connection_made 可保存半连接；validate_host_public_key(host, addr, port, key) 是同步 bool 回调，不可 await；接受公钥后库验证对应私钥持有证明 |
| `connection.py:1356–1389,3554–3572` | known_hosts=None 会关闭回调校验；b''、[]、() 等空值可能回退用户 known_hosts。必须传 truthy 的三元组 `((), (), ())`，保留校验且信任集合为空 |
| `known_hosts.py:327–396` | 三元组是支持的内存 trusted/CA/revoked 集合，自动补齐 X509 集合；不用库的文件匹配，避免 IP 匹配和非默认端口回落无端口记录 |
| `kex_dh.py:234–244,262–276` | validate_server_host_key 后仍验证交换签名；不能把回调被调用或 get_server_host_key 有值当作握手成功 |
| `connection.py:3650–3684` | get_server_host_key() 返回本连接实际协商公钥或 None；建立完成后再次与回调捕获值比对；None 不可 TOFU |
| `connection.py:8162–8220,8243–8262,8382–8439,3499,3797` | config=None 不读取用户 config；agent_path=None 在 :8388 被规范化为空字符串，显式 client_keys=[key] 时 :8435 保留该路径，仍会在 :3499 构造 agent 并在 :3797 查询。因此所有节点统一 client_keys=None，关闭默认密钥加载与 agent 路径，再通过 observer 的 public_key_auth_requested 一次性提供已配置 key；**[]/() 仍能走 load_default_keypairs**；其余禁用认证/转发约束不变 |
| `connection.py:7804–7818,2642–2643` | disable_trivial_auth=True 拒绝未实际挑战凭据的 none/trivial 认证；确保显式凭据真正参与认证 |
| `public_key.py:3165–3204,3442–3569`, `client.py:247–272` | import_private_key(bytes, passphrase) 返回 SSHKey；通过 observer.public_key_auth_requested() 首次返回 [key]、随后返回 None，不通过 connect 的 client_keys 参数提供 key，也不提供路径/原始 bytes，避免默认身份、文件及相邻 -cert.pub 探测 |
| `public_key.py:1223–1270` | export_public_key('openssh') 返回 bytes，可能带 comment 和换行；状态只保存前两个字段（算法、base64），比较也使用这个规范值 |
| `connection.py:624–719,3574–3597` | server_host_key_algs 支持减法通配模式；用 `'-*-cert-v01@openssh.com'` 从库默认集合排除 OpenSSH 证书；同时关闭 X509 信任，保持原生公钥模式 |
| `connection.py:471–553,2876–2920` | 库在多数连接异常/取消后 abort + wait_closed；应用仍保存 connection_made 捕获的半连接并在失败路径兜底，不能仅依赖 connect 返回值。close/abort 是同步方法，wait_closed 是协程 |
| `connection.py:1245–1248,1117–1132` | is_closed 取 close_event，connection_lost 回调发生在 event 设置前；适配器另设同步 dead 标志，不能只靠 is_closed 防止该窗口复用 |
| `connection.py:9408–9530`, `listener.py:68–105` | 隔离服务器 await asyncssh.listen('127.0.0.1',0,server_factory=...,server_host_keys=[key],config=None)；acceptor.get_port / close / wait_closed。关闭 listener 不会关闭现有连接，fixture 必须自己收集并关闭服务端连接 |
| `server.py:144,371–412,486–525` | 测试服务器可实现 begin_auth、public_key_auth_supported/validate_public_key、password_auth_supported/validate_password；认证始终要求假凭据 |

known_hosts 三元组始终为空，所有端点都走应用公钥回调。这使“已有 pin 的不同算法新 key”也实际到达拒绝逻辑，不会因为仅提供旧算法而丢失 HOST_KEY_CHANGED 的证据。不得用 known_hosts=None、先裸取 key 再重连、自动接受 hostkeys 扩展或用户 ~/.ssh 状态绕过这条链路。

另通过 `.venv/Scripts/python.exe -B` 的 inspect 只读核验当前 CPython 3.14：`Lib/asyncio/windows_events.py:577` 的 IocpProactor.connect 实际调用 BindLocal/ConnectEx，ProactorEventLoop.sock_connect 直接进入该方法。因此 §7.2 同时限制事件循环公开建连入口；本次 inspect 未创建事件循环或访问网络。

## 3. 实现方案与文件边界

### 3.1 改动清单

| 文件 | 实施内容 |
| --- | --- |
| 新增 `src/ssh_mcp_server/known_hosts.py` | Endpoint/HostKeyPin、严格版本化状态解析、端点锁、写锁、跨平台单写者句柄、原子提交和取消保护 |
| 新增 `src/ssh_mcp_server/ssh.py` | AsyncSSH client observer、显式认证参数、SessionManager、flight/连接代次、租约、配额、回收和关闭 |
| `src/ssh_mcp_server/ports.py` | 无第三方类型的 SessionLease、SessionProvider 协议 |
| `src/ssh_mcp_server/operations.py` | `OperationRunner(sink, *, sessions=None)`，保存 sessions；begin_stopping 调用它的同名方法；不把连接额度加到 list_nodes |
| `src/ssh_mcp_server/app.py` | 装配 HostKeyStore/SessionManager 并传给 runner，预监听启动与完整清理；状态/日志路径冲突检查 |
| `src/ssh_mcp_server/errors.py` | 固定启动类别 HOST_KEY_STATE_LOCKED（“主机密钥状态已由另一服务实例占用。”）/ HOST_KEY_STATE_STARTUP_FAILED（“主机密钥状态无法初始化。”）；不把状态路径/OS 消息带入错误 |
| `tests/conftest.py`, `pyproject.toml` | 受控 SSH 网络 fixture/marker；现有 HTTP fixture 每次运行使用独立状态路径 |
| 新增 `tests/test_known_hosts.py`, `tests/test_sessions.py`, `tests/test_ssh_integration.py` | 存储/并发替身测试与真实 loopback SSH 测试 |
| 现有 `tests/test_operations.py`, `tests/test_lifecycle.py`, `tests/test_cli.py` | 会话注入、预监听失败与停止顺序回归；其他文件仅在明确阶段断言需要更新时修改 |

不新增依赖，不改配置 schema/公共 DTO。Catalog、ConfigSnapshot、ResolvedNode、OperationContext 的现有 API 保留。ssh.py 内可以用小型私有 dataclass 表达状态，不把第三方连接对象加入 models.py。

### 3.2 数据流

未来工具的用法由本任务提供接口，当前仅用内部测试 callback 调用：

`runner.run(..., timeout_s=既有操作限额)` → started 持久化 → callback 用 `runner.sessions.acquire(name, context)` → Node 额度 → 全局额度 → 缓存检查 / 同 Node flight → 端点锁 → 公钥回调 + 握手 + 认证 → 状态提交 → 发布连接 → 原子领取租约 → callback 返回 → context.cleanup 释放租约/额度 → finished。

TASK-004/005 在取得租约后创建各自通道，并在 context.cleanup 中晚于租约登记通道清理，从而 LIFO 先关通道再归还租约。不得对共享 connection 使用 `async with connection`，否则某个操作退出会关闭所有租约的连接。

### 3.3 领域对象与状态所有者

- Endpoint：规范化的配置 host 与 int port；隐藏 repr；用于信任、端点锁和状态记录。
- HostKeyPin：Endpoint 与规范公钥字符串；一个端点只有一个 pin，非“每算法一把可自动增加”。
- Flight：Node 的一次共享建连代次，含 Task、固定 build_deadline、waiter 数、abandoned 标志和 observer；不持有某一个调用者的可变 context。
- ConnectionHandle：一个代次已认证/已提交的连接、observer、lease_count、pending_claims、idle_since、dead/retiring 标志。旧租约始终指向自己的 handle。
- SessionLease：一次使用权与两个配额 token；aclose 至多释放一次。不能用“当前 Node 的连接”代替创建它时的 handle。
- HostKeyStore：独占文件句柄、一份当前已提交快照、每端点 asyncio.Lock、一个 asyncio 写锁；同步文件动作放在受管理线程内。
- SessionManager：私有 Node 表/配额、一个短期 asyncio 状态锁、active lease 集合、flight/handle/reaper/关闭任务的唯一所有者。该状态锁内不做网络、文件或等待配额的 await。

## 4. 数据模型、状态格式与迁移

### 4.1 端点规范化

函数 `Endpoint.from_node(node)` 只使用配置快照，不做 DNS 反查、CNAME/IP 合并或从公钥回调 addr 反推身份：

1. IP 字面量用 ipaddress 规范化；IPv6 支持合法成对方括号并输出无括号 compressed 形式；scope id 保留，不把不同 scope 合并。
2. DNS 名用 IDNA ASCII 并小写；保留末尾根域点，避免将受本地 search domain 影响的名称与绝对名称合并；不静默 trim 配置字段。
3. port 保持原来的严格整数值。Node name、username 不参与身份。
4. 同一规范化 host/port 的 Node 是别名；localhost、127.0.0.1、不同配置 DNS 名即使解析到相同机器也分别 TOFU，这是配置端点身份的边界。
5. 无法规范化的配置端点在预监听 SessionManager.start 中映射安全 CREDENTIALS_INVALID，不能留下部分配置服务。connect 使用该规范 host，配置来源仍是唯一来源。

### 4.2 服务独占状态

`state.known_hosts` 的文件名保留；内容采用严格 UTF-8 JSON，不是操作系统的 OpenSSH known_hosts。架构未规定磁盘编码；TASK-001/002 没有旧格式需要迁移。选择 JSON 明确保存端点字段，避免 host pattern、IPv6 分隔和默认端口回落语义。

```json
{"version":1,"pins":[{"host":"127.0.0.1","port":22022,"public_key":"ssh-ed25519 BASE64_PUBLIC_KEY"}]}
```

示例为格式说明，实际 key 测试时生成。记录按 `(host,port)` 排序，使用固定字段集合；公开响应/审计不能包含记录本身。

- 文件不存在或恰为零 bytes：逻辑空存储；首次提交才创建/替换主文件。只有空白、截断 JSON 或非 UTF-8 不是空存储。
- 禁止重复 JSON 键、未知字段、错误 version、非严格类型（包括 bool 充当 port/version）、重复端点、非规范端点和非法公钥。
- public_key 必须恰为两个单行 ASCII 字段，import_public_key 成功且重新导出的算法/base64 一致；不接受私钥、证书、comment、多 key 列表或任意多行。
- 存在任一损坏记录即整体拒绝启动，不丢弃记录后继续、不静默覆盖；读取异常统一安全启动错误。
- 当前状态只包含公钥与端点，没有密码、username、私钥/passphrase 或 Node name。运行目录权限依赖服务账户；POSIX 新文件使用 0600，Windows 使用服务账户现有目录 ACL，不宣称新增 ACL 管理。
- 不提供自动迁移、热加载或轮换工具。管理员停服后核验、删除对应 pins 记录，再重启重新 TOFU；清空存储意味着所有端点重新首次信任。

## 5. 最小接口定义

`ports.py` 只引用标准库与核心模型：

```python
class SessionLease(Protocol):
    @property
    def node_name(self) -> str: ...
    async def aclose(self) -> None: ...

class SessionProvider(Protocol):
    async def acquire(self, name: str, context: OperationContext) -> SessionLease: ...
    def begin_stopping(self, deadline: float | None = None) -> None: ...
    async def aclose(self, deadline: float) -> None: ...
```

具体 `ssh.SessionManager.acquire` 返回 `ssh.AsyncSSHSessionLease`，它另外有只读 `connection: asyncssh.SSHClientConnection`，仅供同属基础设施的 ssh/transfer 适配器使用。核心 operations 不检查具体连接类型；未来执行/传输边界在各自任务增加，不在这里预造命令/SFTP/SCP 协议方法。

`acquire` 契约：

- name 必须通过 Catalog.require_node；context 必须尚未 terminal，node_name 必须匹配，远端操作必须有有限 deadline；内部调用契约错误按安全 INTERNAL_ERROR，禁止把无预算变成无限建连。
- 成功前已增加租约引用计数并同步登记 `context.cleanup.push_async_callback(lease.aclose)`；两步之间不 await。调用者也可提早 aclose，重复调用无效。
- await acquire 时仍在 OperationRunner 的 asyncio.timeout_at 内；acquire 自己也按同一绝对点限时，保证直接边界测试不会无限等待。不重置外层预算。
- 失败抛 OperationError；调用方取消保留 CancelledError，不在连接层把它变成业务成功或 INTERNAL_ERROR。
- 不能通过该接口传 host、username、凭据、协议或连接覆盖字段；外部 MCP schema 不变。

`known_hosts.py` 内部接口：

- `HostKeyStore(path)`；`await start()` 获取进程锁并严格加载；`await aclose()` 等待已开始提交落定后解锁/关句柄，重复关闭安全。
- `endpoint_lock(endpoint)` 返回由 store 持有的 asyncio.Lock；端点集合来自静态配置，不做动态淘汰导致同端点多锁。
- `pin_for(endpoint) -> HostKeyPin | None`：事件循环内同步读取当前已提交快照。
- `await commit(endpoint, canonical_key, *, deadline)`：调用时必须持有端点锁；获取写锁后从最新快照合并，原子持久化成功后同步更新内存。若已有相同 pin 则无写入，已有不同 pin 抛 HOST_KEY_CHANGED。
- store 自身仅让 SSHKey 解析/字节序列化停留在基础设施内部；不把底层异常保存在公开错误对象上。

`ssh.py` 管理器 API：`SessionManager(catalog, store, limits)`、`await start()`、上述三个协议方法；start 仅导入冻结密钥和启动 reaper，不预连所有节点。测试可 monkeypatch 本模块私有连接工厂/时钟/提交动作，无需增加生产插件配置。

## 6. 关键逻辑

### 6.1 显式认证参数

SessionManager.start 从每个 ResolvedNode.private_key_bytes 和 passphrase 导入 SSHKey（密钥解密通过受管理 to_thread，避免阻塞 loop）；对象私有保存。所有节点的 connect 参数统一 `client_keys=None`；每个 Flight 的 observer 持有该预导入的冻结 key，public_key_auth_requested() 首次取出并清空引用、返回 `[key]`，之后返回 None；密码节点始终返回 None。这样避免 AsyncSSH 2.24.1 在显式 client_keys 非 None 时将 agent_path=None 规范化为空路径后仍构造/查询 agent。导入异常在 HTTP 监听前映射 KEY_LOAD_FAILED；启动中途取消须等该本地任务落定后清理。绝不再次读取 private_key 路径，也不把它发给 AsyncSSH；配置加载后替换/删除文件不得改变凭据。public_key_auth 和 preferred_auth 仍按显式配置启用，保持先 key 后 password 的顺序与回退。

每次 connect 的显式参数至少包含：

| 参数 | 值 |
| --- | --- |
| host / port / username | 仅配置快照及其 Endpoint 规范化结果 |
| config | None，且不传带外 options 对象 |
| client_factory | 返回该 Flight 唯一的 observer |
| known_hosts | `((), (), ())`，不使用用户文件或异步 known_hosts callable |
| client_keys | 所有节点统一 **None**；配置 key 仅由 observer.public_key_auth_requested() 一次性返回 `[已导入 SSHKey]`，后续返回 None；不能改为 connect 参数中的 key 列表或空列表 |
| client_certs | `[]`；observer 提供已导入 key 对象，不探测相邻证书文件 |
| password | 配置值或 None |
| public_key_auth / password_auth | 按是否显式配置分别 true/false |
| preferred_auth | 仅已配置项，固定 publickey 在 password 前 |
| kbdint_auth / host_based_auth / gss_auth / gss_kex | 全部 False |
| agent_path / pkcs11_provider | None；禁用 agent 同时依赖 client_keys=None，不能仅凭 agent_path=None 判断 |
| agent_forwarding / client_host_keysign | False |
| client_host_keys | None |
| x509_trusted_certs / x509_trusted_cert_paths | None / `[]`，避免本机 CA bundle/path 探测 |
| server_host_key_algs | `'-*-cert-v01@openssh.com'`，原生公钥默认算法集合，不自行放开禁用算法 |
| server_host_keys_handler | None；不从服务端新增 key 扩展自动更新 pin |
| disable_trivial_auth | True，拒绝未实际验证凭据的 none 认证 |
| connect_timeout | 本代次当前剩余秒数，必须 >0；不能传 0（库会视为无上限） |
| login_timeout | 同一剩余秒数；外层绝对 timeout 仍是最终边界 |
| canonicalize_hostname / tunnel / proxy_command | False / None / None |

只实现主机原生公钥 TOFU，不扩张为主机证书 CA 产品。服务器仅提供证书/不兼容算法时安全 SSH_CONNECT_FAILED；原有 pin 不会因协商失败被替换。库默认安全算法升级仍受 uv.lock 和集成测试约束。

### 6.2 TOFU 时序与同端点协调

一次 Flight 的整个过程：

1. 在 build_deadline 下等待 Endpoint 锁；**先锁后读取 pin**。别名各建各的连接，但握手到提交不能并发越过此锁。
2. observer 持有此时的 expected pin，candidate 初始 None；connection_made 只保存半连接引用。
3. validate_host_public_key 是纯同步逻辑：规范化回调 key；有 expected 则只允许完全相等；没有 expected 则暂存第一把 candidate；后续回调只允许同一 candidate。不同值设 `key_mismatch=True` 并返回 False；不输出 host/addr/key，不读写文件。
4. `await asyncssh.connect(...)` 完成。若失败，candidate 直接丢弃，认证失败不会 commit；回调被调用但签名非法同样不 commit。
5. 检查 observer.authenticated（由 auth_completed 标记）、observer.dead、connection.is_closed，以及 get_server_host_key 的规范值与 candidate/expected 一致。任一缺失均拒绝发布并关闭连接。
6. 仍在端点锁内执行 store.commit；已知且相同 pin 可无写入。新 pin 必须等真实磁盘提交结果，不接受“后台已安排保存”。
7. 提交成功，将 observer 的 expected 固定为该 pin，使之后 rekey 仍只能使用它；复查预算、abandoned、manager closing 和连接存活。
8. 在 manager 状态锁内发布 ConnectionHandle；该动作不 await。此后 Flight 才完成供等待者领取租约；最后释放端点锁。

别名场景的确定行为：

- A、B 都是同端点且都成功：一个先握手/认证/保存；另一个获得锁后看到已提交 pin 并校验。连接各自属于 Node，但磁盘只新增一次端点。
- A 认证失败：即便已看到 key K1，也不占据任何信任状态；B 可在随后成功认证时保存 K2。不能用全局 pending-key 表提前固化 K1。
- A 成功保存 K1 后 B 收到 K2：B 返回 HOST_KEY_CHANGED，且 B 不进入用户认证阶段；K1 保留。重启同样适用。
- 不同端点互不等待握手，只在短期写锁串行提交。
- 网络断开恰好发生在提交期间：提交若已开始可完成可信记录，但复查存活后拒绝发布。这条记录来源是一次已成功握手和认证，保留它是正确行为。
- 已发布连接 rekey 收到不同 key：回调拒绝，标记 dead 并由断开清理移除；不自动更新 pin，不重试任何已经开始的业务。

### 6.3 单写者锁与严格启动

锁路径由规范化绝对状态路径 `with_name(name + '.lock')` 派生；先 resolve 实际路径/父目录，再派生锁，Windows 比较路径用 normcase。独立 lock 文件不参与状态文件 replace，持有至所有状态 IO/会话清理完成。

- 父目录按需创建；以二进制读写创建/打开 lock，不能 truncate。确保有至少一个占位字节，flush 后 seek(0)。锁文件内容不记录 PID、端点或秘密。
- Windows：`msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)` 非阻塞锁第一个字节；释放前 seek(0)，`LK_UNLCK,1`，然后 close。
- Linux/POSIX：`fcntl.flock(fd, LOCK_EX | LOCK_NB)`，结束 LOCK_UN 后 close。平台模块条件导入，不能 Windows 导入 fcntl 或 Linux 导入 msvcrt。
- 锁占用为 HOST_KEY_STATE_LOCKED；mkdir/open/其他 OS 锁错误或状态读取/解析失败为 HOST_KEY_STATE_STARTUP_FAILED。失败时关闭本次句柄，不能解锁别人的句柄。
- 同进程多个 store 独立 open 同文件也须拒绝第二个；真实子进程测试额外证明不是仅靠进程内 set。锁存在本身不表示占用，进程崩溃后由 OS 释放；**任何退出路径都不 unlink lock 文件**，否则 Linux 可形成两套 inode 锁。
- 不锁主状态文件，因 replace 会更换 inode/文件对象；不使用 PID 文件、exists 检测或用删除 lock 强行恢复。
- 测试需验证释放后同路径能再获取锁；Windows 句柄可关闭后 rename；持锁程序被终止后 stale lock 不阻止重启。
- start 的 mkdir/拿锁/读文件也通过受管理 to_thread；同步 worker 自己负责失败时关闭句柄，成功结果包含持锁句柄与快照。若等待 start 的任务取消，必须先取回 worker 结果、将句柄记入 store 所有权，再执行 aclose 后传播取消。不能丢弃一个已在后台拿到锁的返回值；应用 finally 即使 start 未返回也要清理已构造 store。

app 在创建日志前校验状态主文件、lock 文件不得等于 logging.path 或其有限 backup 路径，避免日志轮转/覆盖破坏信任或锁；冲突映射 HOST_KEY_STATE_STARTUP_FAILED。不扩大为通用目录授权/硬链接防御系统。运行状态应在普通本地文件系统；不承诺 NFS/SMB 锁和原子替换的额外保证，运行中人工编辑及刻意硬链接别名不受支持。

### 6.4 原子保存、写失败与取消

store.commit 的顺序：

1. 在原 deadline 内获取 asyncio 写锁；锁内重新读取内存最新已提交快照，而非复用握手开始时整份字典。
2. 已有相同值直接返回；不同值拒绝；新端点生成包含所有旧 pin 的候选快照。
3. 再检查截止点；创建唯一受跟踪 Task 执行 `asyncio.to_thread(_commit_sync, candidate)`，直到动作落定一直持有写锁和端点锁。
4. `_commit_sync` 使用同目录唯一 tempfile（mkstemp/os.fdopen，非固定 temp 名）；写完整 UTF-8 bytes，检查短写，flush → os.fsync(fd) → 关闭 temp 句柄 → os.replace(temp, state_path)。Windows 上替换前不能仍打开 temp 或主状态读取句柄。
5. replace 成功返回后，在事件循环同步赋值当前内存快照，没有 await 间隙。不能在替换后增加会把“已提交”误判为“未提交”的必需 IO；本任务不增加跨平台目录 fsync 的硬性保证。
6. 失败不发布新 pin/连接，不改内存旧快照，不退化直接覆盖；try/finally 关闭 fd 并尽力清除本次 temp，清理失败仅固定告警。下一次调用可重试失败的连接与保存；不缓存节点失败。

取消规则是事务的一部分：

- 等端点锁、写锁或开始 IO 前被取消：不触发新写入，释放已取得资源。
- to_thread 已启动后，asyncio.shield 本身不够；必须像现有 `_settle` 一样循环等待真实 task 完成，结合 `anyio.CancelScope(shield=True)` 抵御 SDK 的取消作用域；记录取消并延后传播，不能释放锁让另一次提交用旧快照覆盖它。
- 即使调用已取消，实际 replace 成功仍先更新内存再重抛 CancelledError；随后 Flight 关闭连接并不发布。保留已提交 pin，因为它已经来自成功认证。实际写失败则旧状态不变。
- 取消和写成功交错也必须让下一写者看见真实已提交快照；不能只返回“取消”而忽略线程结果。
- store.aclose 等待写锁/所有 IO task 落定再释放进程锁。退出取消不能让状态后台线程在另一个进程获得锁后继续写。
- 原子性保证是正常本地文件系统上的全旧或全新文件；不承诺超出架构的断电持久性，损坏文件重启拒绝读取。

### 6.5 每 Node singleflight 与等待者取消

所有 entry/flight/handle 状态转移使用同一个 manager 短期状态锁；网络及清理在锁外。每个 Node 的一条 Flight 记录在创建 Task **之前**放入 entry，waiter/pending_claims 在锁内先增加，再离锁 await。

- 缓存可用时，同一临界区检查 !dead、!retiring、!is_closed 并增加 lease_count；不会先取出裸 connection 再异步登记租约。
- 无缓存时加入当前 Flight；await `asyncio.shield(flight.task)`，外层等待者仍受自己的 context deadline/取消限制。
- 建连成功后，等待者在同一状态锁中校验 generation 与存活、减少 pending claim、增加 lease_count、构造并登记 lease。没有 await 的交接避免“连接发布但还没领取就被回收”。
- 某个等待者取消/超时仅减少自己的等待引用，不取消其他调用仍需要的 Flight；包括最先创建 Flight 的等待者。
- 最后一个等待者退出且没有租约时，将 Flight 标记 abandoned，至多 cancel 一次，并等待其清理落定；期间保持 retiring flight 记录。新调用可以在自身 deadline 内等待这一代清理结束后新建，不得与仍提交/清理中的旧代重叠。
- Flight 失败后清除 entry 中对它的引用，所有已加入等待者拿到同一安全失败；下一个新调用可建新代，不能缓存 exception/Future 为永久失败。
- 成功与取消同时发生且所有 pending claim 最终归零、lease_count 也为零：无人领取的连接立即 retire/关闭，不因为被 shield 而成为无主缓存。
- 任何 Flight/close/eviction Task 都由 manager 集合拥有并取回结果；done callback 不抛异常、不只移除集合却丢弃异常。归属比较必须使用对象 identity/代次，旧 Flight finally 不得删除新连接。

重连只发生在后续 acquire 的连接失效检测，或新调用等待 abandoned 代清理后首次开始自己的连接；已经收到建连失败的调用不自动再尝试，已经发出命令/写入的调用更不能重放。

### 6.6 额度、截止点与错误优先级

会话管理器创建一个 `asyncio.BoundedSemaphore(max_concurrent_operations)`，每 Node 一个 `BoundedSemaphore(max_operations_per_node)`。每次远端操作固定 **Node → global** 顺序：先限制热点 Node，再等待全局，避免很多等待同一 Node 的调用占满全局额度。释放逆序；不持有 manager 状态锁等待信号量。list_nodes 不消耗 SSH 额度。

额度在 acquire 成功后归 SessionLease 所有；失败前由本次临时持有者清理。不用两个无条件 release 掩盖“只取得一把”的情形。使用局部 token 布尔/ExitStack，所有取消点均可准确释放；移交 lease 与登记清理同步完成。等待共享 Flight 的每个操作也占自身额度，因为配额限制的是操作而非 TCP 数量。

时间规则：

- OperationRunner 在 started 审计之前已经确定 D_op，沿用其 time.monotonic 时间轴。会话入口先检查剩余；若审计已耗尽预算则不排队/连接。
- 首个实际创建 Flight 的操作决定 `D_build=min(D_op, now+connect_timeout_s)`；该代次固定，不随加入者延长，也不随任一等待者取消而提前缩短。
- Flight 的 deadline 覆盖端点等待、参数构造、TCP、握手、认证、提交及发布前检查；每个等待者仍用自己的 D_op。晚加入者可能与该代一起失败，这是确定的单次建连策略，下一次调用可重试。
- 独立 `asyncio.timeout_at(D_build)` 包围整个构建；调用 AsyncSSH 前用当前剩余预算设置 connect/login timeout，不把排队前的完整时长重新传入。
- 每个开始远端动作/启动提交/发布/交接租约的边界都显式检查 now < deadline，防止到期后尚未投递 cancellation 时继续执行；剩余 0 必须立即失败。
- connect_timeout 或总期限耗尽统一 OPERATION_TIMEOUT。`asyncio.CancelledError` 原样上抛，OperationRunner 已定义 finished 的取消/停止代码。

正常拒绝顺序：SERVICE_STOPPING（新入口）→ require_node → context 契约/剩余预算 → 配额与连接。若观察到 key_mismatch，连接错误映射 HOST_KEY_CHANGED；否则 PermissionDenied → SSH_AUTH_FAILED；普通网络/协议异常 → SSH_CONNECT_FAILED。TimeoutError 不能被宽泛 Exception 分支改成 SSH_CONNECT_FAILED。存储提交失败单独映射 HOST_KEY_STORE_FAILED。

### 6.7 空闲、失联与半连接

- 租约仅在成功交接后计数。释放最后一个租约且无 pending claim 时设置 idle_since=now；仍有租约时 idle_since=None，不能以最后一次 connect 的时间回收。
- 一个 manager 级 reaper，周期 `min(1.0,idle_connection_s)` 秒；调用可直接单测的 `_reap_once(now)`。普通调度下到期后不超过一个扫描间隔进入关闭；不用墙钟与长真实 sleep 测竞态。
- reaper 在同一状态锁内仅选 lease_count=0、pending_claims=0、无 flight 且已达到空闲阈值的 handle，先标 retiring/从可租用缓存取走，锁外关闭；租用先胜出则扫描跳过，回收先胜出则新调用等待关闭后建新代。
- observer.connection_lost 同步设 dead。它可以调度一个受 manager 跟踪的驱逐任务，但 acquire 必须先看 dead，因此无需等任务取得锁就能拒用旧连接。
- 失联 handle 的已有租约仍保留引用，释放只改该旧 handle；新连接可以由后续 acquire 建立，不被旧租约晚到的 aclose 误减/关闭。
- 半连接 owner 来自 connection_made；connect 返回前失败、timeout、cancel、认证失败、提交失败，均从 observer 或返回值找到它并 abort + wait_closed。库自身可能已清理，兜底必须可重复。
- 空闲回收优先 close；失败/半连接/关停到期用 abort。正常 retire 的关闭截止点为 `now+shutdown_grace_s`，已进入 shutdown 则再取与共享 shutdown deadline 的较小值；到期立即 abort 后 await wait_closed。该预算仅用于连接清理，不重置操作/建连预算。不能在取消中的 finally 无保护 await 一次就放弃关闭。
- 不自行探测远端或定时重连；不自动恢复已打开通道。后续执行/传输失败对通道的处理留给 TASK-004/005。

### 6.8 生命周期与共享关闭预算

app 按以下顺序初始化，全部处于 `_safe_logging` 内；变量先设 None/启动标志，任何中途失败都走相同反向清理：

1. 保留现有 Token 与 Redactor 校验。
2. 检查状态/日志路径冲突，HostKeyStore.start：拿 OS 锁、加载状态；失败不启动 audit/HTTP。
3. JsonlAuditSink.start；失败释放 store；测试中的 mkdir/open 故障必须精确注入日志路径，不能误打新状态目录而保留旧错误断言。
4. 创建 Catalog、SessionManager、OperationRunner(sink,sessions=manager)；await manager.start 导入密钥/启动 reaper，不连接 SSH。
5. McpAdapter/HTTP 启动，仍只暴露 list_nodes。连接管理器可由 runner.sessions 供后续工具用例取得，避免无用地改 MCP 构造函数。

状态分 RUNNING → DRAINING → CLOSING → CLOSED：

- runner.begin_stopping(deadline) 仍只保存第一次完整 deadline，并同步调用 `sessions.begin_stopping(self.shutdown_deadline)`；manager 也保存第一次非 None 截止点，供正在关闭的连接共用。它进入 DRAINING，拒绝新的 acquire；此前已经登记等待的 acquire 可在原预算和 shutdown grace 内完成，已持有租约继续工作。
- `_Server.shutdown` 与 SDK lifespan 保留其现有 drain runner 的顺序和相同预算；不要在 SDK task group 退出前丢弃操作清理/finished。
- app finally 再幂等 drain runner，随后 manager.aclose(deadline) 进入 CLOSING。先停止 reaper 的继续扫描、给所有 flight/active/retiring handle 发出关闭信号，并取消 flight；到共享 deadline 对所有尚未关闭的已知连接同步 abort，之后再 join reaper/flight/close tasks。必须包括已经被 reaper 取走的 retiring handle，不能先 await 一个仍使用旧 retire 预算的 reaper 再去 abort。各连接并行收尾，不逐个等待一份 grace；已开始的本地 IO 仍按 §6.4 落定。
- manager 完全清理后，关闭 sink，最后 store.aclose 释放状态锁；各层用嵌套 try/finally，某个 close 错误不得阻止其余资源释放。
- 调用清理、状态提交与最终关闭用受保护的已跟踪 Task 等待落定；外部重复 cancel 或 AnyIO 取消作用域不能在锁释放前中断。关闭完成后按现有语义传播原取消。
- direct manager.aclose（未经过 runner）同样拒绝新 acquire、取消全部 Flight、关闭所有 handle；管理器跟踪每个成功 lease，在强制关闭后逐个幂等释放额度并标记已释放，晚到的 lease.aclose 无操作、不下溢。生产正常路径先 drain runner，避免关闭仍在 grace 内的正常租约。

shutdown grace 是等待业务完成的统一预算；实际已开始的普通本地文件 IO 仍必须落定。这沿用 `TASK-002.md:262` 的明确限制：Python 不能在内核文件系统永久阻塞时强杀线程。测试必须证明正常文件系统无遗留任务/写入，不能用超时退出测试掩盖后台状态写者。

### 6.9 安全错误与日志

所有库异常只在边界内检查类型，构造 `OperationError(code) from None` 或 `StartupError(code,('state','known_hosts')) from None`；不拼接 str/repr，不保存原异常为结果/审计附加字段。连接失败由 OperationRunner 已有 started/finished 记录 Node name 和稳定代码，SSH 层不另写未审核的诊断事件。

| 故障 | 分类 |
| --- | --- |
| 进程锁已被占用 | HOST_KEY_STATE_LOCKED（仅启动） |
| 状态读取/解析/锁其他 IO 失败或路径冲突 | HOST_KEY_STATE_STARTUP_FAILED（仅启动） |
| 密钥导入异常 | KEY_LOAD_FAILED（启动） |
| 明确公钥不匹配 | HOST_KEY_CHANGED |
| 认证拒绝，包括 trivial auth | SSH_AUTH_FAILED |
| DNS/TCP/握手签名/算法协商等失败，无 key_mismatch | SSH_CONNECT_FAILED |
| 额度/端点等待/建连/提交截止点耗尽 | OPERATION_TIMEOUT |
| 新信任不能可靠提交 | HOST_KEY_STORE_FAILED |
| 新调用遇停止 | SERVICE_STOPPING |

app._safe_logging 必须在连接/reaper/清理/状态线程全部结束后才恢复；保证 AsyncSSH 日志进入固定 handler，即使库内部原消息含 host/user 也不格式化它。明确不调用 asyncssh.set_debug_level，不把 logging debug 记录转写审计，不打印 Task 或配置模型。所有应用创建 Task 必须取回异常，防止默认 loop “Task exception was never retrieved” 输出 traceback。

## 7. 测试设计与可执行矩阵

### 7.1 两类证据的边界

继续现有 pytest 风格：同步 test 内 asyncio.run，替身异步测试用 async_runtime marker；真实 SSH 用独立 ssh_integration marker，无 pytest-asyncio 新依赖。

**真实 loopback SSH 必须覆盖**：密码/明文私钥/加密私钥认证、显式方法顺序和回退、错误凭据、none/trivial 拒绝、公钥回调来自真实握手、无效交换签名不落 pin、保存后重启、同算法/不同算法 key 更换拒绝、认证后存储失败不发布、真实断开后的新连接。不能只 mock connect 返回成功来证明这些要求。

**替身负责可控竞态/故障**：每个 await 的取消/timeout、同 Node singleflight、端点等待、内存发布屏障、不同端点写入合并、慢 fsync/replace、重复 cancel、reaper/租约竞态和 shutdown。替身提供 connection_made/auth_completed/key callback/connection_lost 的可控屏障和 close/abort/wait_closed 计数，保持与实际协议事件顺序一致。

**真实 OS 文件测试必须覆盖**：temp/replace/严格加载、同进程锁冲突、子进程锁冲突与退出释放、Windows 句柄关闭。mock 锁失败只能补错误映射，不代替 OS 排他证据。Linux 分支至少有平台条件测试；本轮 Windows 未执行的 Linux OS 行为应标记未运行，不能声称已有实测证据。

### 7.2 安全放行现有网络 fixture

实施时最先改此处，后面的集成测试才能在有效隔离内运行：

1. pyproject 注册 `ssh_integration: permits fixture-owned numeric loopback SSH endpoints only`；默认 isolated 仍先把 asyncssh.connect/listen 设 forbidden，未标记测试继续全部禁止。
2. isolated 在 monkeypatch 前捕获原 asyncssh.connect/listen、socket 类/socketpair，创建每测试私有 NetworkPolicy。只有 ssh_integration 分支安装受限包装；不能以 http_integration 或 async_runtime 间接放开 SSH。TASK-003 的 SSH 与 HTTP marker 不混用，未来跨模块测试再显式扩充联合策略。
3. SSH 分支仍 monkeypatch Server.run=forbidden，防止顺带启动 MCP；环境清空/cwd=tmp_path 不变。将 HOME、USERPROFILE、USERNAME 明确指向测试目录/假本地用户，避免 getpass.getuser 在空 Windows 环境失败及任何真实用户 SSH 文件读取。
4. ssh_service fixture 返回 asynccontextmanager 工厂，所有 host key/用户 key 在 tmp_path 运行时生成；只调用包装 listen(host='127.0.0.1',port=0,config=None,server_factory=...,server_host_keys=[generated_key])。包装拒绝通配 host、字符串 localhost、预连接 sock、隧道、代理、带外 options；未通过 fixture 的 listen 仍 forbidden。NetworkPolicy 用 ContextVar capability 包围这次 await listen，并在 finally reset，授权只属于 fixture 调用上下文，不使用全局布尔/环境开关。
5. listener 创建成功立即将 ('127.0.0.1',listener.get_port()) 注册到本测试许可表，fixture 退出移除。connect 包装仅允许表内 Endpoint，并要求 config=None、无 sock/tunnel/proxy/options；应用 connect 仍通过 asyncssh 模块属性查找，不能 `from asyncssh import connect` 或在导入时保存未受防护函数绕过 monkeypatch。
6. socket 包装的 bind 只允许带 listener capability 的数字 127.0.0.1:0；connect/connect_ex 只允许许可表内端口。用 subclass 保留 socket API，拒绝非 IPv4/IPv6 应用网络、sendto/sendmsg 等外发捷径；不允许 wildcard 或经 DNS 解析后才检查。另在 isolated 中包装事件循环的 create_connection/create_server/sock_connect（保留签名与 kwargs），触及原方法前按端点/capability 检查；create_connection 的带外 sock 一律拒绝，sock_connect 只能向已注册端点连接且不得传入已连接外部 socket。覆盖 BaseEventLoop 及当前平台实际覆盖的公开方法，fixture 自检必须包含直接 loop 调用。Windows Proactor 实际用 ConnectEx，不能仅依赖 socket subclass；其内部 BindLocal 不创建 listener，仍由 loop/AsyncSSH 两层目的端点检查约束。HTTP 分支独立保留，不能直接套用其更宽的 loopback 规则。
7. asyncio Windows 唤醒 socketpair 用已捕获的原始 socketpair 同步构建，参考现有 conftest:71–78；仅在这一无 await 的内部调用临时恢复 socket.socket 类及捕获的原 socket 方法，结束立即恢复 guard。不把该例外暴露给应用，不能允许任意本地随机端口以适配 wakeup。
8. fixture 始终收集服务端连接，退出先停止 listener，再 abort/await 所有已接受连接，移除许可表；最后断言管理器自有 Task 集合为空。listen.close 单独不够。连接黑洞可在 fixture 内用同样许可机制创建 loopback asyncio TCP server，只读取/阻塞握手，不监听公网。
9. 新增 fixture 自检：普通测试仍禁止 connect/listen；SSH 测试尝试公网/域名/未注册 loopback 端口/通配 bind/sock 或 tunnel 均在触网前 AssertionError；关闭 fixture 后原端点不可再连接。测试错误不能通过 monkeypatch.undo() 全局撤销隔离解决。

锁测试子进程只运行最小标准库/HostKeyStore worker，不启动 app/SSH。使用 sys.executable、明确源码路径与隔离 cwd/env、stdin/stdout 单字节/固定协议协调，不 sleep 猜时序；不输出配置/异常/文件内容。沿用 SUBPROCESS_ENV，显式增加所需假用户变量；父进程 finally terminate/wait，确保失败也不遗留持锁子进程。

### 7.3 测试矩阵

所有并发测试用 asyncio.Event/受控队列屏障，thread IO 用 threading.Event 配合异步观察；真实 wall timeout 只作测试整体 watchdog，不能作为竞态正确性的断言来源。

| ID / 文件 | 场景与必要断言 | 证据类型 |
| --- | --- | --- |
| A1 / test_ssh_integration | password-only、plain key、encrypted key 三种真实认证；服务器记录使用的方法和已验证 username（只留测试内存），取得租约且有 pin；配置后删除/替换 key 文件仍成功 | 真实 SSH |
| A2 / test_ssh_integration | key+password：key 成功不尝试 password；key 被拒后允许已配置 password；仅 key 不偷偷尝试 password/kbdint，错误凭据为 SSH_AUTH_FAILED，无 pin、无缓存 | 真实 SSH |
| A3 / test_sessions + integration | 在假 HOME 放默认 key/config/known_hosts、设置 SSH_AUTH_SOCK；spy/forbid connection.load_default_keypairs、SSHAgentClient 工厂及配置文件读取；三类真实认证仍成功；参数统一断言 client_keys=None、config=None、禁用 flags，并核对 observer 仅提供一次冻结 key | 参数替身 + 真实 SSH |
| A4 / test_ssh_integration | 服务器 begin_auth=False 提供 none；disable_trivial_auth 拒绝，无 pin；交换签名被破坏（仅测试 host key.sign 用另一把 key 签名）即使 callback 曾看到公钥也不得持久化 | 真实 SSH |
| A5 / test_ssh_integration | 黑洞握手/延迟认证超时 OPERATION_TIMEOUT，连接两端最终关闭；服务器主动断开后下一 acquire 建新代，旧租约晚释放不影响新代 | 真实 SSH |
| S1 / test_sessions | N 个同 Node 首次 acquire，gate 阻塞 connect；只一次工厂调用，成功租约的 connection identity 相同、lease_count=N、quota 计数正确 | 替身 |
| S2 / test_sessions | 首个/中间等待者取消，其他继续成功；较早截止等待者超时不取消其他；最后等待者取消才使 flight abandoned，半连接 abort/wait，后来调用等清理后新代 | 替身 |
| S3 / test_sessions | connect/auth/commit 失败，每个等待者同代码；entry 不留失败 task；新调用可重试；Task 异常已取回 | 替身 |
| S4 / test_sessions | connection_made 后返回前取消、connect 返回同 tick 取消、发布后领取前取消、重复 cancel；无无主连接、无重复 release、无计数下溢 | 替身 |
| S5 / test_sessions | 旧 handle dead→新 handle 发布→旧 lease 释放；旧 finally 不删除/关闭新 handle；is_closed 尚 false 而 observer.dead true 时不复用 | 替身 |
| T1 / test_ssh_integration | 首次真实 key 暂存后 gate 阻塞认证/提交，acquire 不完成；auth 成功但提交未完成仍不可租；提交完才发布 | 真实 SSH + 提交屏障 |
| T2 / test_ssh_integration | 关闭 manager/store 后全新对象加载同文件，同 key 可用；改同算法 key/改另一算法 key，HOST_KEY_CHANGED、无认证、旧文件不变；别名同样拒绝 | 真实 SSH |
| T3 / test_sessions + integration | 同端点 A/B 并发：B 握手等待 A 提交；成功只一个 pin；A 错误凭据不得留 pending pin，A 失败后 B 用不同 key 成功可首次信任；A 成功后 B 不同 key 必拒绝 | 替身时序 + 真实 SSH 关键路径 |
| H1 / test_known_hosts | 规范化 IP/IPv6/IDNA/大小写/不同端口；用户名/Node name 不影响 pin，DNS 不按解析 IP 合并，末尾根点/scope 不误合并 | 纯单元 |
| H2 / test_known_hosts | missing/zero-byte/有效文件加载；空白、重复 JSON 键/端点、非法 version/type/key、未知字段、截断 UTF-8/JSON，启动拒绝且原文件完整保留 | 实际临时文件 |
| H3 / test_known_hosts | 两端点同时 commit，阻塞首个 IO 后再入第二个，最终磁盘与内存都包含两条；反向顺序同样成立；相同值无额外 replace、冲突不可覆盖 | 替身 gate + 实际文件 |
| H4 / test_known_hosts | 在 temp 创建、write/short-write、flush、fsync、close、replace 注入故障；旧主文件 bytes 不变、内存不前进、新连接不能租用、句柄关闭/temp 尽力删除 | 实际文件 + 精确 IO 替身 |
| H5 / test_known_hosts | spy 断言 fsync→close→replace，temp 与主文件同目录；replace 阻塞期间主文件仍是完整旧值，返回后是完整新值；禁止直接覆盖 | 实际文件 |
| H6 / test_known_hosts | 等写锁取消不写；to_thread 内阻塞 replace 时取消并再取消、另一端点提交等待；第一成功则第二合并它，第一失败则保持旧值；内存/磁盘始终一致，锁不提前释放 | 线程屏障 + 实际文件 |
| H7 / test_known_hosts | 同进程第二 store、真实第二子进程持锁均拒绝；父正常关闭/强制结束持锁子进程后新对象可获取；遗留 lock 文件不阻塞；不同状态路径可同时持锁 | 真实 OS 锁 |
| Q1 / test_sessions | 小配额 global=2/node=1，跨 Node 占用与热点排队，最大计数不越界；仅 Node/两者均取得时分别取消，后续全部 quota 可再用 | 替身 |
| Q2 / test_sessions | 等 Node/global/端点锁各耗尽总预算；remaining=0 不触发 connect；D_build=min 首个调用剩余与 connect_timeout；后来 waiter 不延长它；短 waiter 自己先退出 | 替身/可控时钟 |
| R1 / test_sessions | 释放最后租约后才计 idle；精确阈值与阈值前扫描；同锁竞争租用先胜/回收先胜；pending claim 阻止回收；shutdown 停止 reaper | 可控时钟 + 屏障 |
| L1 / test_lifecycle | state lock/load、audit、key import、SDK、HTTP bind 每阶段失败，后面资源未启动，前面全部关闭；start worker 已拿锁但尚未返回时重复取消，句柄结果仍被接管/关闭、锁可重获；空配置仍持锁；状态日志路径冲突拒绝 | 生命周期替身 + 文件 |
| L2 / test_lifecycle | shutdown grace 前租约正常完成，deadline 后取消；连接中/端点等待中/提交中/close 中取消，manager task 集合空、信号量归还、audit 最后 finished 后关闭、store 最后解锁 | 替身 + 实际文件 |
| L3 / test_lifecycle | begin_stopping 后新 runner/acquire 拒绝；之前 acquire 可 drain；重复 aclose/serve cancel/SDK failure 不重复 release；慢 close 到期使用 abort，不再等第二个 grace | 替身 |
| E1 / test_operations + integration | 每类 connect/auth/host/store/timeout 异常嵌入 HOST/PORT/USER/PASSWORD/PASSPHRASE/KEYPATH/DIAGNOSTIC sentinel；公开 ToolResult、JSONL、stderr 无值/原异常；只有固定 code/message | 真实 runner/audit + 替身/SSH |
| E2 / test_lifecycle | AsyncSSH/asyncio 子 logger 警告、连接丢失及后台失败注入；safe logger 保持到任务全关闭，原 handlers 恢复，无 never-retrieved traceback | 生命周期/日志捕获 |
| F1 / conftest 自检 | 未标记/HTTP-only/async_runtime 仍禁止 SSH；SSH-only 只允许 fixture 端口；公网、域名、未注册本地端点、绕过参数以及直接 loop.create_connection/create_server/sock_connect 被 guard 在触网前拒绝 | 网络隔离自检 |

H4 的提交失败同时在真实 SSH 已认证后注入一次，证明“不发布”并非仅替身行为。T3 的“认证失败不固化信任”必须区分 Node，与 A/B 共享 Endpoint 而不同 username/password 的情形组合，不能只测试同名重试。

### 7.4 后续执行命令与证据要求

本设计不运行命令。实施后的 test-runner 在 Windows 项目根目录使用既有 `.venv`，建议按顺序执行：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_known_hosts.py tests/test_sessions.py -q
.\.venv\Scripts\python.exe -m pytest tests/test_ssh_integration.py -q
.\.venv\Scripts\python.exe -m pytest tests/test_operations.py tests/test_lifecycle.py tests/test_cli.py -q
.\.venv\Scripts\python.exe -m pytest -q
```

完整测试必须包含实际 loopback 集成，不得默认 skip ssh_integration。Linux 有条件时用 `.venv/bin/python -m pytest tests/test_known_hosts.py -q` 为 Linux 锁留证；缺少环境就明确记录未运行。保留基线全量回归与新增矩阵结果、平台、AsyncSSH 版本、异常泄露断言；构建由主流程后续 test-runner 按项目要求执行，不在设计阶段执行。

## 8. 六项验收标准映射

| TASK-003 标准 | 设计位置 | 交付证据 |
| --- | --- | --- |
| 1. 三类认证、失败/超时/重连、无隐式本机身份 | §2.2、§6.1、§6.6–6.7 | A1–A5、A3 的加载禁止与真实连接组合 |
| 2. 同节点 singleflight、等待者取消、失败重试、半连接、回收竞争 | §3.3、§6.5、§6.7 | S1–S5、R1；按代次/引用计数和工厂次数断言 |
| 3. 真实握手、认证后持久化再发布、重启信任、变更及别名拒绝 | §4、§6.2、§6.4 | A4、T1–T3；真实 key 交换及提交门控 |
| 4. 别名/多端点并发、原子替换、坏状态/写失败、第二写者、保存失败不使用 | §6.2–6.4、§6.8 | T3、H2–H7、T1 后注入 H4、L1 |
| 5. 全局/Node 额度、connect/idle/总期限、取消与停止清理 | §5、§6.5–6.8 | Q1–Q2、R1、S2/S4、L1–L3 |
| 6. 隔离 SSH+替身、无公开/日志泄露、不接生产 | §6.9、§7.1–7.4 | A/T 真实 loopback，S/Q/R 可控替身，E1–E2、F1、H7 子进程隔离 |

## 9. 决策记录、风险与偏离

### ADR-T3-01：租约同时持有操作配额

背景：命令/传输尚未实现，但要共享相同额度，现有 runner 也负责 list_nodes。备选：所有 runner.run 都占额；工具各自获取；在 acquire/lease 内统一持有。决策：选择后者，Node→global 固定顺序，额度至 lease.aclose 才归还。代价：等待建连的每个操作也占额，Node 槽可能等全局，但热点 Node 不会以无限等待者堵住全局；未来工具不得绕过租约。

### ADR-T3-02：独立公钥回调与 JSON pin 存储

背景：需要真实握手 TOFU、准确端点身份和损坏文件拒绝，现有无状态格式。备选：直接用 OpenSSH known_hosts 解析/自动更新；关闭校验裸取 key；严格自有记录并用内存空信任集合驱动回调。决策：第三种。代价：状态不是用户 OpenSSH 文件，需明确格式；优点是无通配/端口回落/用户配置来源，签名证明由 AsyncSSH 保持，取消与认证提交时序由应用控制。

### ADR-T3-03：端点锁覆盖认证，写锁仅覆盖提交

背景：同端点不同 Node 的凭据不同，失败认证不应抢先决定 pin。备选：提前缓存候选公钥；所有连接用一个大锁；每端点完整握手事务加短写锁。决策：第三种。代价：同端点别名首次握手串行并消费 deadline；不同端点握手并行，不丢提交，认证失败不会污染其他 Node 的首次信任。

### ADR-T3-04：共享建连固定代次截止点

背景：共享任务不能由某个等待者取消，但仍需连接上限和操作总预算。备选：每次加入延长截止点；仅用 connect_timeout 忽略首个操作剩余；代次固定 min 截止点、等待者各自超时。决策：第三种，保持整体设计。代价：较晚加入者可能随首代较短预算失败；无自动重试，新调用可以再建连，时限与取消行为可重复验证。

### ADR-T3-05：取消不放弃已经开始的状态提交

背景：to_thread 不因 coroutine cancel 停止，提前解锁会丢更新或造成第二写者。备选：取消即返回；把文件动作放 loop 同步阻塞；跟踪线程任务并落定后传播。决策：第三种，沿用 TASK-002 的受保护本地 IO 语义。代价：异常慢的本地 FS 会使清理超出业务 grace；不能声称任意内核故障下硬实时退出。新连接仍不得越过提交/取消检查发布。

### ADR-T3-06：独立永久 lock 文件上的 OS 排他锁

背景：主文件原子替换会变换文件对象，第二写者必须跨进程拒绝。备选：锁主文件、exists/PID、引入第三方锁包、标准库平台分支。决策：永久 lock 文件 + msvcrt/fcntl，持有至全部状态 IO 关闭。代价：需要 Windows/Linux 分支测试；网络 FS/恶意硬链接不在保证内，不删除 stale lock。

风险与处理：

- TOFU 首次中间人风险保持已确认产品语义；不改成预配 pin，不新增用户审批步骤。
- 真实 loopback AsyncSSH 证明库协议与凭据/生命周期，不证明真实 Windows/Linux SSH 服务的命令/SCP 路径能力；后者仍属于 TASK-006 的目标兼容证据。
- AsyncSSH 默认值有多处用户文件/agent 回退；认证参数和假 HOME 禁止读取测试为强制回归项，所有节点须保持 client_keys=None，通过 observer 一次性提供配置 key；agent_path=None 单独不能保证不构造 agent，client_keys=[]、known_hosts=b'' 也不能出现。
- 总期限/关闭预算可能先于线程 IO 完成；停远端动作与完成本地状态清理是两个边界，测试必须分别断言，不能为准时返回而释放仍写入的锁。
- JSON 状态与日志路径相撞会破坏信任，故预监听拒绝明确冲突；无需更改管理员配置 schema。
- 对整体架构无实质偏离；JSON 状态编码、配额获取顺序和端点规范化是原架构未固定的实施细节。Linux lock 分支是委派明确要求的局部兼容，不扩大交付范围。本次认证参数修正是落实同一“无隐式 agent/default key/user config”安全约束的 AsyncSSH 2.24.1 API 纠正，不是新方案：实际 `src/ssh_mcp_server/ssh.py:50–58,324–339` 与 `tests/test_ssh_integration.py:56–99,102–123` 已分别实现一次性 key 回调、统一 client_keys=None，以及三类认证下禁止用户 SSH 文件/default loader/agent 工厂和先 key 后 password 回退的验证。
- 需用户决定事项：**无**。无新的需求歧义，不需要 UI designer，也不需要修改 ARCHITECTURE.md。

## 10. 实施顺序

1. 先完善受限 ssh_integration fixture/自检与临时目录隔离；新增协议和固定启动错误。
2. 实现 Endpoint、严格状态解析、真实 OS 单写者锁和原子 commit，完成 H1–H7。
3. 实现显式认证与 observer/TOFU 建连事务，先以真实 loopback 覆盖 A1–A5、T1–T3。
4. 实现 Node flight/handle、租约引用、额度/绝对 deadline、reaper 与所有取消/失联竞态，完成 S/Q/R。
5. 接入 runner.sessions 和 app 初始化/关闭顺序；更新有阶段性预期的生命周期测试，不改 MCP 工具集合，完成 L/E。
6. test-runner 执行新增测试及完整回归；reviewer 重点核对提交取消、旧代 finally、锁释放顺序和隔离 fixture 不能被 marker 全局绕过。由主 agent 按既定流程提交/验收。

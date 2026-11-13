# ssh-mcp-server 0.1.0

面向 AI Agent 的 SSH MCP 网关，通过无状态 Streamable HTTP JSON 提供四个工具：`list_nodes`、`connect_node`、`execute_command` 和 `close_session`。使用流程为 **list_nodes → connect_node(name) → 保存 session_id → execute_command(session_id, command) → close_session(session_id, force=false)**。版本仍为 0.1.0，要求 Python >= 3.14 和 [uv](https://docs.astral.sh/uv/)。接口沿用 TASK-012；TASK-013 独立交付工作包的定向样例/安装证据及未验证范围见 [兼容性记录](docs/compatibility.md)。

## 快速开始

在 Windows 的 PowerShell 中进入仓库目录，安装依赖并创建本地配置：

```powershell
uv sync --locked --python 3.14
Copy-Item .\config.example.json .\config.json
Copy-Item .\config.inventory.example.json .\config.inventory.json
Copy-Item .\.env.example .\.env
```

编辑 `.env`，将 `SSH_MCP_BEARER_TOKEN` 替换为自己生成的非空服务 Token。Token 只能包含 ASCII 字母、数字、`.`、`_`、`~`、`+`、`/`、`-`，末尾可带 `=`；不要包含空白。

编辑 `config.inventory.json`：替换或删除占位节点后才能启动。只想先验证 MCP 接入时，将 inventory 文件改为下面的空目录，保留 service 文件 `config.json` 中的 `inventory_file`；这仍需要 Token：

```json
{"groups": []}
```

启动服务：

```powershell
uv run --locked ssh-mcp-server --config .\config.json
```

默认地址为 `http://127.0.0.1:8765/mcp`；保持窗口运行，按 Ctrl+C 停止。启动和节点查询不会主动连接 SSH 目标。Node/Group inventory 可自动更新；service、Token、`.env` 和进程环境变更须重启。Windows 原生监视的验证范围及 Linux 未验证降级见下文和兼容性记录，不能据此宣称双平台自动监视已满足。

## 修改配置

`config.example.json` 是固定 service 样例；`config.inventory.example.json` 是仅包含 `groups` 的 inventory 样例。节点的主机、账号、密码都是占位值，`./secrets/EXAMPLE_KEY` 不存在；替换或删除相关节点及继承 defaults，否则启动会失败。实际操作需要可访问的 SSH 目标和有效凭据。

例如，可将 `config.inventory.json` 替换为一个密码认证节点（主机和账号必须替换）：

```json
{
  "groups": [{
    "name": "my-servers",
    "nodes": [{
      "name": "my-node",
      "host": "YOUR_SSH_HOST",
      "port": 22,
      "username": "YOUR_SSH_USER",
      "password": {"env": "EXAMPLE_NODE_PASSWORD"},
      "os_type": "linux",
      "encoding": "utf-8"
    }]
  }]
}
```

在 `.env` 中将 `EXAMPLE_NODE_PASSWORD` 替换为该节点的真实 SSH 密码，Token 与节点密码是不同的秘密。原示例通过 `EXAMPLE_KEY_PASSPHRASE` 引用私钥口令，并包含 JSON 占位密码；替换或删除这些值，不要将真实秘密提交到仓库。私钥必须可读取且可用对应口令解密；相对私钥路径以 **inventory 文件目录**为基准（legacy 为旧单文件目录）。新环境引用必须已存在于启动快照，否则拒绝候选。

按实际目标选择 `encoding`；`os_type` 只是元数据，不选择远端 shell。配置采用 UTF-8 JSON，字段严格校验；节点名称须全局唯一。进程环境变量优先于 `.env`，即使进程中的值为空也会覆盖文件中的值。

### 全局配置参考

service 根对象必须恰选 `inventory_file` 或旧格式 `groups`，同时存在或都没有均拒绝；其余 service 节可省略并使用下列默认值。不接受未知字段或显式 `null` 节；两个文件均须为无 BOM 的严格 UTF-8 JSON。split inventory 根对象**仅接受 `groups`**，不能放服务节、顶层 defaults 或独立 nodes。允许空组和 `groups: []`。

| 节 | 字段及默认值 | 说明 |
| --- | --- | --- |
| `inventory_file` | 无默认值，如 `"./config.inventory.json"` | 推荐 split 来源；相对于 service 文件目录，启动固定路径 |
| `http` | `host: "127.0.0.1"`、`port: 8765`、`allowed_origins: []` | 监听地址、端口和允许的 Origin |
| `state` | `known_hosts: "./runtime/known_hosts"` | TOFU 主机公钥状态路径 |
| `limits` | `connect_timeout_s: 15`、`command_timeout_s: 60` | connect 包含入场、审计、认证及 TOFU/提交；execute 包含入场、审计、开通道及读输出，单位秒 |
| `limits` | `max_output_bytes: 1048576`、`shutdown_grace_s: 5` | stdout/stderr 合计原始字节上限；退出总宽限及显式 close 的等待预算，单位秒 |
| `limits` | `max_sessions_per_connection: 10`、`max_connections_per_node: 5` | 每物理连接 ID/预留槽位数；每 Node name 跨 revision 的物理连接数 |
| `limits` | `session_idle_timeout_s: 1800`、`ssh_keepalive_interval_s: 15` | 每逻辑 ID 空闲期限；SSH 链路保活间隔，单位秒，保活不续租 ID |
| `filter` | `mode: "blacklist"`、`blacklist: []`、`whitelist: []` | 命令正则策略 |
| `logging` | `destination: "file"`、`path: "./runtime/operations.jsonl"`、`max_bytes: 10485760`、`backup_count: 5`、`redact_patterns: []` | 审计目的地、文件路径、轮转字节数、备份数和脱敏正则 |

端口为 1 至 65535 的整数；时限、idle 和 keepalive 须为有限正数，容量、输出上限及日志轮转大小须为严格正整数，备份数为非负整数。拒绝 bool、字符串和非法数值，容量也拒绝浮点数。`allowed_origins` 每项为无通配符的绝对 HTTP(S) Origin，不含路径、末尾斜线、查询或片段；请求 Origin 必须与其中一项原串精确相等。默认空列表拒绝带 Origin 的请求，不发送 Origin 的客户端可使用；不提供 CORS 预检支持。

**退役配置迁移：**以下 `limits` 键只要存在就以安全错误 `CONFIG_FIELD_REMOVED` 拒绝启动，与旧值类型、是否合法及是否同时配置新字段无关；不回显旧值、不自动改配置，也不自动映射旧额度。

| 退役键 | 管理员迁移操作 |
| --- | --- |
| `transfer_timeout_s` | 删除；专用文件传输已退役 |
| `idle_connection_s` | 删除后使用新默认 1800 秒，或显式设置 `session_idle_timeout_s`；连接 idle 与每 ID idle 不等价 |
| `max_concurrent_operations` | 删除；不映射到连接数，不保留旧全局 16 操作额度 |
| `max_operations_per_node` | 删除；不映射到 `max_connections_per_node`，不保留旧每节点 4 操作额度 |

legacy 热重载候选也按键存在性检测这四项，拒绝时保留最后有效目录；split inventory 仍严格拒绝服务字段。省略新字段使用上表默认值，不继承旧 300/16/4。停服备份并手动修改配置后重启，再显式 connect 获取新 ID；没有历史 ID 数据迁移。旧 `execute_command(name, command)` 不再支持，不能通过增加连接覆盖参数恢复。

### 分组、节点和秘密

每个 `groups` 元素包含唯一 `name`、可选 `defaults` 和必填 `nodes` 数组；每个节点必须有全局唯一的 `name`。`defaults` 只作用于本组，可设置下列除节点名以外的字段：

| 字段 | 默认值和说明 |
| --- | --- |
| `host`、`username` | 无默认值，最终必须为非空字符串 |
| `port` | `22` |
| `password`、`passphrase` | `null`；秘密对象，分别为密码和私钥口令 |
| `private_key` | `null`；私钥文件路径 |
| `tags` | `[]`；不重复的字符串数组 |
| `description` | `""` |
| `os_type` | `null`；可为 `linux` 或 `windows` |
| `encoding` | `"utf-8"`；按远端输出选择有效的文本编码 |

节点按“内建默认值 → 本组 `defaults` → 节点显式字段”继承；显式列表整体替换而非追加，例如 `tags: []` 清空继承标签。秘密对象也整体替换。最终至少配置密码或私钥之一；口令必须配合私钥。从继承的私钥改用密码时，应同时设置 `"private_key": null` 和 `"passphrase": null`。

私钥认证示例（替换主机、用户及私钥路径；未加密的私钥可省略 `passphrase`）：

```json
{
  "groups": [{
    "name": "ssh-key-servers",
    "defaults": {
      "username": "YOUR_SSH_USER",
      "private_key": "./secrets/my_key",
      "passphrase": {"env": "EXAMPLE_KEY_PASSPHRASE"},
      "tags": ["test"]
    },
    "nodes": [{"name": "key-node", "host": "YOUR_SSH_HOST"}]
  }]
}
```

在 `.env` 中设置实际的 `EXAMPLE_KEY_PASSPHRASE`。秘密对象须恰选 `{"env":"EXAMPLE_NODE_PASSWORD"}` 或 `{"value":"YOUR_LOCAL_SECRET"}`；引用必须在启动快照存在且非空，即使声明被节点覆盖也须有效。Token 只能来自启动环境/`.env`，不写入 JSON。私钥在启动和有效候选验证时读取、导入，之后建连只用冻结 bytes，不会交互询问口令。

### 路径和命令策略

`--config` 默认 `./config.json`、`--env-file` 默认 `./.env`，相对路径均以**启动 CWD**为基准，不向父目录搜索；默认 `.env` 可缺失，显式指定则不可缺失。`inventory_file`、`state.known_hosts`、`logging.path` 相对于 **service 文件目录**；私钥相对于 **inventory 文件目录**。路径不扩展 `~`、环境占位符或 glob；split 路径启动后固定为绝对词法入口，每次重新打开而非缓存 inode/文件句柄。legacy 首次 resolve 后监视实际文件，改 symlink 别名指向须重启。console 不访问未选用的日志路径。状态目录须可创建/写入，file/both 还要求日志目录可写；默认状态在 service 目录的 `runtime/`。

`filter` 的 `mode` 为 `blacklist` 或 `whitelist`。黑名单用正则 `search` 匹配完整命令中的任意位置，命中即拒绝；白名单用 `fullmatch` 匹配整个命令，至少命中一条才允许。空黑名单允许所有命令，空白名单拒绝所有命令。两组表达式都会在启动时检查，示例为配置根对象中的一个节：

```json
"filter": {"mode": "whitelist", "blacklist": [], "whitelist": ["pwd", "whoami"]}
```

这段示例只允许完整命令 `pwd` 或 `whoami`，不是安全沙箱；实际规则必须适配远端 shell 和自身安全策略。

### Inventory 自动更新、迁移与降级边界

- Windows 使用父目录 `ReadDirectoryChangesW`（OVERLAPPED 非阻塞通知）；Linux 实现非阻塞 inotify。通知只表示目标可能变化，唯一 worker 重新读目标；0.2 秒去抖（最长 1 秒）、相隔至少 0.5 秒的相等 bytes、完整离线校验后原子发布不可变 generation。每 2 秒内容重扫兜底，mtime/大小相同也比较内容；无效 JSON、重复键、非法继承/认证/encoding/私钥或暂时缺失不部分应用，继续旧代。
- 注册监视后立即重扫，防止启动间隙丢变更；父目录身份改变时暂停发布、最多 10 秒有限重建，成功后重新稳定采样。后端不能初始化、任务异常或恢复失败时，记录固定 `WATCH_UNAVAILABLE` / `WATCH_DEGRADED` 并**静态保留最后有效版本，修复后重启**，不以永久纯轮询掩盖原生失败；没有 CLI、信号、IPC、HTTP/MCP 手动 reload 入口。
- 在健康本地文件系统及有限 IO 下，事件触发目标为稳定内容后约 2 秒加校验时间，丢通知兜底约 4 秒加校验时间；不是硬实时 SLA。推荐同目录临时文件写完并关闭，再原子 replace 目标。两个相等且合法的中间 JSON 无法保证不是最终版本，不承诺编辑事务。网络共享、恶意父级链接替换及永久内核 IO 不在保证内。
- metadata-only（tags、description、os_type、组名、排序）更新保留连接、revision、已有 ID 和原 idle 起点。host、port、username、password、私钥路径/冻结 bytes、passphrase 或 encoding 等有效连接身份变化，以及删除/重命名节点，会在原子发布时禁止旧 ID 新入场；旧 BUSY 命令按原目标、凭据、编码和 deadline 排空后收尾，旧 ID 失效。旧 connect 不发布过时代 ID，返回 `NODE_CHANGED`；没有同名新节点接管旧 ID。旧新 revision、同名删除重加和 closing 仍共享容量账本，迟到清理只归属原资源，不重放命令。
- 服务字段（HTTP、Token/Origin、limits/filter、state/known_hosts、logging）只启动加载。split 运行期从不重开 service；legacy 只校验/应用 groups，已知服务节即使类型改坏也不生效或重置默认，**退役键例外**：上述四个 limits 键出现即拒绝整个候选。严格 JSON、重复键及未知根字段仍拒绝，新增 inventory_file/切换模式须重启。
- `.env` 与进程环境在启动时独立复制、保持既有大写键匹配和进程空值覆盖语义；后续文件监视不采纳环境变化。已接受的同字节内容不会再次导入私钥；仅改 key 文件或 touch inventory 不轮换 key，请修改 inventory 到新引用/内容。此前 key/read 失败的未接受候选约每 5 秒重试；确定性非法内容按内容去重，同类重复诊断至多每 60 秒一条。
- 成功候选的新秘密在发布前经整条审计记录 barrier 加入脱敏；Bearer 和所有历代秘密保留至退出，被覆盖声明、key 路径及可解码 key 正文也保留。不能追溯脱敏发布前已写记录，也不能预知未来未成功配置的秘密。秘密并集随轮换增长，受控重启可回收；不要将日志脱敏误认为命令真实输出会改写。reload 不读写/删除 trust pins，后续真实握手仍按端点执行既有 TOFU。
- 退出先封闭 admission/发布门、取消原生通知并观察完成、join worker，再结算操作/SSH/审计和 trust 锁。Windows `CancelIoEx` 仅是请求；若共享 deadline 内仍未完成，明确 `WATCH_SHUTDOWN_INCOMPLETE`，保留内核仍引用的 buffer/OVERLAPPED/handles 至进程退出，**不是无泄漏成功**。有限本地/审计线程 IO 须接管 join，可能超过 grace；永久 IO 仍需外部进程管理器结束。

**兼容迁移（停服进行一次）：**备份旧 JSON；只将 `groups` 移到 `config.inventory.json`，在原文件添加 `"inventory_file":"./config.inventory.json"` 并删除 groups，然后重启。inventory 移目录时重写相对私钥路径，保持目标不变；state/logging 仍留 service。**不要为迁移复制、移动、删除 known_hosts 或其锁。** 旧单文件结构仍可使用，但也必须删除上述退役 limits 键；无自动迁移器。

**平台验证边界：**TASK-012 接入新会话后的 Windows 本地 NTFS 原生替换、身份/metadata 更新及原生监视资源回归已随独立全量通过。Linux inotify/核心尚无真实 Linux runner 证据，Linux 运维保证仅为修改后重启生效，不宣称双平台自动热重载已满足。实现存在不等于可靠性已验证；原生权限、网络文件系统、真实内核 overflow 等未测项见 [兼容性记录](docs/compatibility.md)。

## 接入 MCP

在 MCP 客户端中选择 Streamable HTTP，配置 URL `http://127.0.0.1:8765/mcp` 和请求头 `Authorization: Bearer <服务Token>`。客户端需在每次请求携带 Token；此 Token 可访问全部已配置节点，请只提供给可信客户端。

服务使用 `stateless=True`、`json_response=True`。正常初始化、通知和后续 POST 不要求或返回 `Mcp-Session-Id`；仍使用官方 SDK 初始化与协议协商，每次请求独立检查 Bearer、Origin、Host。工具返回的 **`session_id` 是进程内 SSH 逻辑连接句柄，与 HTTP Header `Mcp-Session-Id` 无关**。换 TCP 连接、全新 SDK 客户端或客户端退出不删除有效 ID，也不刷新其 idle；服务重启则全部 ID 失效。GET 可返回独立 SSE，DELETE 返回 405；历史 session 头不具有授权或状态意义。无状态 SDK 不保证跨 POST 取消通知能定位另一请求，需通过 `close_session(session_id, force=true)` 请求局部停止；断开后结果可能未知，不保证可取回结果或远端进程终止，切勿自动重放。

`session_id` 每次 connect 都重新随机生成，固定归属健康、认证且 TOFU 持久化完成的物理连接；connect 不打开持续 shell。它只是不可预测句柄，**不是身份隔离或用户授权边界**：本服务为单管理员、单 Bearer Token，不同 AI 上下文之间没有强制 principal 隔离，持有同一 Token 与 ID 的客户端可操作该 ID。`operation_id` 只关联一次调用，也不能代替 `session_id`。

也可在另一个 PowerShell 窗口运行仓库示例。该示例从**当前进程环境**读取 Token，不会读取服务的 `.env`，请输入与服务相同的值：

```powershell
$env:SSH_MCP_BEARER_TOKEN = Read-Host 'Service token'
uv run --locked python examples/http_client.py
```

示例先展示四工具名称，再只读发现全部节点，省略筛选参数；不会自动选择首节点、connect、执行命令或关闭 ID。空目录返回空列表，并检查 SDK 的 `Mcp-Session-Id` 为 None。服务地址已修改时，可在运行示例前设置 `$env:SSH_MCP_URL`；`python examples/http_client.py --help` 只显示帮助，不读取 Token、`.env` 或访问服务。

官方 SDK 的以下两种调用等价，均按配置中的组顺序、再按组内节点顺序返回全部公开节点：

```python
result = await session.call_tool("list_nodes")       # 请求中省略 arguments
result = await session.call_tool("list_nodes", {})   # 显式空筛选对象
```

发现全部无需预先知道组名，也无需传入 `all`、`*`、空字符串或手工枚举组。先检查 `result.structuredContent["ok"]`，再从 `result.structuredContent["data"]["nodes"]` 中明确选择返回的 `name`，用它调用 `connect_node`；成功后保存返回的 `data.session_id`，仅将该 ID 用于 execute/close。空列表时不要凭空构造目标。发现成功不表示已验证 SSH 连通性。

## 工具试用

通过 MCP 客户端先发现并明确选择一个授权节点。将下例 `my-node` 替换为 `data.nodes` 中返回的确切名称，不能使用主机地址或组名。命令示例 `pwd` 适用于 POSIX shell，实际命令须适配目标默认 shell，先在授权测试目标试用。

| 工具 | 参数示例 | 成功 data |
| --- | --- | --- |
| `list_nodes` | 无参数或 `{}`；可选 `name`、`group`、`tags` | `{"nodes":[]}` 或包含公开节点的数组 |
| `connect_node` | `{"name":"my-node"}` | `{"session_id":"返回的新ID","name":"my-node","idle_timeout_s":1800}` |
| `execute_command` | `{"session_id":"保存的ID","command":"pwd"}` | stdout、stderr、退出码及执行状态 |
| `close_session` | `{"session_id":"保存的ID","force":false}` | `{"session_id":"保存的ID","closed":true}` |

四工具的公开 schema 均为 `additionalProperties=false`，禁止 host、port、username、凭据、期限等连接覆盖。connect 必填 name；execute 必填 session_id 和 command；close 必填 session_id，force 省略为 false 且必须为真正布尔值，不接受 0/1 或字符串。ID 为严格字符串、长度 1–128，不 trim 或改写；command 为非空原字符串，也不 trim、拆行或包装。execute/close 不接受 name。

以下片段在已经 initialize 的官方 `ClientSession`（变量 `session`）中运行；它会执行一条命令，需先明确授权目标与命令。仓库的默认示例脚本只做发现，不运行此片段。

```python
def require_ok(result):
    envelope = result.structuredContent
    if not envelope["ok"]:
        raise RuntimeError(envelope["error"]["code"])
    return envelope["data"]

nodes = require_ok(await session.call_tool("list_nodes"))["nodes"]
chosen_name = "my-node"  # 人工选择；不自动取 nodes[0]
if not any(node["name"] == chosen_name for node in nodes):
    raise RuntimeError("请从发现结果选择授权节点")
connected = require_ok(await session.call_tool("connect_node", {"name": chosen_name}))
session_id = connected["session_id"]  # 保存工具返回的 ID，不使用 HTTP session 头
try:
    result = await session.call_tool(
        "execute_command", {"session_id": session_id, "command": "pwd"},
    )
    print(result.structuredContent)  # 同时检查 ok、error 和可能的部分输出
finally:
    closed = await session.call_tool(
        "close_session", {"session_id": session_id, "force": False},
    )
    print(closed.structuredContent)  # BUSY/关闭失败须按下文处理，不能视为已释放
```

### list_nodes 发现契约

- 省略全部筛选（无参数或 `{}`）返回**全部** PublicNode；`name`、`group` 精确匹配且区分大小写，不做子串匹配。不同筛选按 **AND** 组合；`tags` 中所有标签必须精确匹配（**ALL**），也区分大小写。`tags: []` 不限制标签，但不移除其他筛选。
- `name="all"`、`name="*"`、`group="all"`、`group="*"` 都是普通字面值，只匹配实际配置的确切名称，不是通配符，也不代表全部。例如 `{"name":"alpha","group":"Z组","tags":["ops","linux"]}` 要同时满足三个条件。
- 合法但未知的 name/group/tag、AND 交集为空、或空目录，均成功返回 `nodes: []`，不是错误。空字符串和首尾空白非法；显式 `null`、错误类型、未知参数（包括 `all: true/false`）及连接覆盖字段仍返回 `INVALID_ARGUMENT`。**省略筛选不等于 `name=""`。**
- 查询中的未知名称返回成功空列表，`connect_node` 的未知 name 返回 `NODE_NOT_FOUND`。execute/close 只按 ID 解析，缺 ID 返回 `SESSION_ID_REQUIRED`；已退役的 upload/download 按名称调用返回 `INVALID_ARGUMENT`，没有专用运行入口。
- 每个 PublicNode 只有 `name`、`group`、`tags`（数组）、`description`，以及设置时才存在的 `os_type`（`linux` 或 `windows`）；没有 OS 时该字段省略。不会返回 host、port、username、password、private_key、passphrase、private_key_bytes、encoding 或内部 ResolvedNode。管理员仍应保证公开 tags/description 等元数据本身不含秘密，不应依赖自动脱敏。
- 结果保持配置顺序，不分页、无默认节点数上限、不静默裁剪；`limits.max_output_bytes` 只限制命令输出，不限制节点发现。较大目录由客户端完整读取后按需处理；这不承诺任意规模响应容量、客户端 UI 展示长度或模型上下文窗口，受限客户端须另行评估。
- group 只是节点公开元数据，不提供独立组目录，也不枚举空组。

工具返回统一信封，例如：

```json
{"ok":true,"operation_id":"00000000-0000-0000-0000-000000000001","data":{"nodes":[]},"error":null,"audit_warning":false}
```

`ok` 表示操作是否成功，`data` 是结果或 null，失败时 `error` 包含固定安全 `code` 和 `message`；`audit_warning` 独立表示完成审计失败。所有五个信封字段均保留，null 不省略。MCP `structuredContent` 与 TextContent 内 JSON 表示一致，`isError` 与 `ok` 互反。

合法 `tools/call` 的业务失败，包括参数校验、缺 ID、BUSY、容量不足、SSH/TOFU/过滤/审计及内部结果兜底，均为 **HTTP 200 → JSON-RPC result → CallToolResult（isError=true、ok=false）**。execute/close 的 arguments 省略视为 `{}`：缺 session_id（含旧 name-only 调用）优先返回 `SESSION_ID_REQUIRED`；ID 非字符串（包括 null）返回 `INVALID_ARGUMENT` 并提示先 connect；空/超长字符串为 `SESSION_UNAVAILABLE`。有 ID 再附 name 或连接字段返回 `INVALID_ARGUMENT`；合法形状的未知/已关/到期/退役/断线 ID 返回 `SESSION_UNAVAILABLE`，不隐式连接。客户端可能先按 schema 拒绝发送非法请求，服务端契约只适用于已到达的合法 tools/call。

鉴权、Origin、Host、HTTP 路由/方法/媒体类型、请求体、畸形 JSON-RPC、arguments 非对象或缺 tools/call.name 等仍为标准 HTTP/协议错误，不能一律当业务 HTTP 200。HTTP 断开不能保证收到任何信封。

命令结果包括 `stdout`、`stderr`、`exit_code`（整数或 null）、`duration_ms`、`timed_out`、`output_limited`、`remote_process_may_continue`。双流并行读取、共享 `max_output_bytes` 原始字节预算；恰好达到上限可成功，多出字节才超限。非零退出为 `REMOTE_EXIT_NONZERO`，缺状态/信号/通道失败为执行失败；超时、超限、主动取消可保留有界真实输出和未知退出码。connect 默认总期限 15 秒；execute 默认 60 秒，不隐式建连或等待容量。期限到后停止新远端动作，本地清理可额外使用有界等待预算；响应返回不代表资源已经释放。

### 执行、容量与每 ID 空闲

- 每条命令为独立 SSH exec，使用目标默认 shell、无 PTY、stdin EOF，不自动选择 bash/cmd/PowerShell。不同命令不保留 `cd`、环境变量或持续 shell；同一命令内的目录/环境操作须由该目标 shell 语法表达。`os_type` 不选择 shell，真实 Linux/Windows shell 行为仍须实机核验。
- 每 ID 同时最多一个操作，包含 started 审计、开通道、双流读取、资源清理及 finished 审计尝试；竞争执行立即 `SESSION_BUSY`，不排队。不同 ID 可并发，旧全局 16/每节点 4 semaphore 已移除；远端 OpenSSH `MaxSessions` 可能更低，导致单通道 `EXECUTION_FAILED`，不自动重试或降低本地分配规则。
- 默认每物理连接最多 10 个 ID/未完成分配预留，每 Node name 最多 5 条物理连接。当前 revision 的健康连接有空位先复用，再加入有位建连，最后预留新连接；无名额立即 `NODE_CAPACITY_EXCEEDED`，不等容量释放。无预留/旧代/关闭资源时，前 10 个 ID 复用一连接，第 11 个新建，第 51 次申请失败。**50 仅为默认 10×5 的派生容量**，两个 limits 可配置，不存在固定 50-ID 上限。
- CONNECTING、READY、DRAINING、CLOSING、半连接及建连预留都占物理账本；BUSY/CLOSING ID 与未提交 ID 预留都占各连接槽位，提交只计一次，取消/失败须真实结算后归还。跨旧新 revision、同名删除重加合计；不同 name 即使端点相同也不合池。因此可见 ID 少于 50 时仍可能容量不足。
- 每 ID idle 默认 1800 秒，从 connect 成功提交起计；执行及清理中暂停，已尝试 exec 的操作在资源结算且 finished 审计尝试结束后才重计，非零退出和已收敛超时也适用。exec 尝试前被参数、过滤、审计等拒绝不续租；list、BUSY/关闭拒绝、其他 ID 活动和 keepalive 都不刷新它。恰到期即拒绝，即使回收 worker 尚未扫描；共用连接的 A/B 仍各自到期。
- 最后 ID 删除且无预留/未发布操作归属时立即开始关闭物理连接，不另等一轮 idle。实际物理断线使该连接所有 ID 失效，不能换绑或自动重连；显式 connect 只能取得新 ID。
- SSH keepalive 默认间隔 15 秒，`keepalive_count_max=3`；它检测 server→node 链路，不是 MCP 心跳、connect timeout 或 ID 续租，也不保证精确 45 秒断线 SLA。

### 关闭、取消与未知结果

`close_session(session_id)` 默认 `force=false`：有效空闲 ID 进入不可逆 CLOSING 并结算删除；BUSY 立即 `SESSION_BUSY`，命令和 ID 保持有效，idle 不刷新。已进入关闭资格预留或 CLOSING 的 ID 拒绝新执行，normal close 返回 `SESSION_CLOSING`。

`force=true` 先原子预留关闭资格、封住该 ID 新入场；started 审计通过后提交 CLOSING，局部取消其 worker、opener、通道和 readers，等待 execute 的资源与 finished 审计结算；不会直接取消外层 MCP 请求。同物理连接其他 ID 继续工作。原 execute 可返回 `OPERATION_CANCELLED` 和有界部分输出；已先完成的真实结果保留。重复 force 加入同一关闭 future，不重复执行或释放。

显式 close 的等待预算从调用开始计算，默认 `shutdown_grace_s=5` 秒。channel-open 未确认、exec 已发送或已接受但上层迟到返回时，关闭可能无法在预算内确认；返回 `SESSION_CLOSE_FAILED`，保留 **CLOSING、槽位、物理账本和受监管清理**，迟到资源仍由原所有者收尾，不能再执行或提前复用。可再次 force 等同一关闭结果。若最后 ID 已删除而物理 wait_closed 未完成，仍占物理名额；该旧 ID 已是 UNAVAILABLE，不重建它。

关闭成功只表示应等待的本地资源结算，**force、TERM、超时或通道关闭都不保证远端进程已终止**。`remote_process_may_continue` 保持保守语义。没有响应、取消、断线或 exec 确认未知均不能证明命令未执行；**未知远端结果不可自动重放**，也没有后台结果轮询或恢复工具。

### 首次试用验证

1. 按快速开始使用空 `groups` 启动，在另一个窗口运行默认示例，检查四工具名称及 `ok=true`、`data.nodes=[]`；该步骤不连接 SSH。
2. 配置授权测试节点，通过 Windows 原生监视或在未验证平台重启采纳；修改启动环境/服务字段仍需重启。调用 list_nodes，从返回结果明确选择 name；空列表先检查配置。发现阶段不证明 SSH 可用。
3. 调用 `connect_node({"name":"my-node"})`，成功后保存 `data.session_id`；在该 ID 上显式执行目标 shell 的无害命令，检查信封、退出码和双流输出。最后调用 close_session，检查 `closed=true` 或按关闭错误处理。不得自动选择首节点执行，也不得在结果未知时重放。

## 审计目的地与运行

在 JSON 中配置 `logging.destination`，重启后生效；没有 CLI 覆盖开关。旧配置、省略 logging 或空对象均保持 `file`。字段只接受区分大小写的 `file`、`console`、`both`，其他值和 null 会被拒绝。

| destination | 行为 |
| --- | --- |
| `file`（默认） | UTF-8 JSON Lines 写入 `logging.path`，沿用按字节轮转；不依赖 stdout |
| `console` | 每个 JSON Lines 事件写入 stdout 并立即 flush；不检查或创建审计文件、目录和轮转备份 |
| `both` | 同一份安全事件依次写入 file→console，全部成功才接受该记录；不静默降级 |

示例节：`"logging": {"destination":"console"}`。console 下 path/max_bytes/backup_count 仍严格校验，但不检查未使用文件的可写性；`state.known_hosts` 和独占锁仍是独立必需资源，仍可能创建状态目录和锁文件。轮转仅用于 file/both，单条超大事件整体写入，`backup_count: 0` 不保留备份。

审计 stdout 只含固定的 `service_started`、操作 `started`/`finished`、`http_auth_rejected`/`http_origin_rejected` 和 `inventory_reload` 事件；后者只含 published/rejected/watch_degraded/watch_recovered、generation 编号、节点/组计数与安全错误类别/位置，不含 inventory 路径、host、digest 或凭据。四工具及参数/ID/忙碌/容量拒绝均走统一审计；已知 ID 的 node_name 来自冻结归属，使用 `session_ref`（session_id 的 SHA-256 小写十六进制摘要）和严格 force 字段关联，原始 ID 不落日志。运行诊断走 stderr，第三方日志仅保留固定安全提示。不要合并 `2>&1`，否则不再是纯审计 JSONL。命令 stdout/stderr 不进入审计。各目的地共用字段白名单、启动及成功历代 inventory 已知秘密的单调并集与固定 `redact_patterns`；无法识别任意未知秘密片段或编码/转义变形，公开元数据仍应由管理员保证安全。

建议使用 UTF-8 终端和 UTF-8 重定向。PowerShell 启动示例（先在配置选择 console/both）：

```powershell
$env:PYTHONIOENCODING = 'utf-8:strict'
$env:PYTHONUTF8 = '1'
uv run --locked ssh-mcp-server --config .\config.json 1> .\audit-output.jsonl 2> .\service-diagnostics.log
```

Linux 已具备项目环境时可用 `PYTHONIOENCODING=utf-8:strict PYTHONUTF8=1 uv run --locked ssh-mcp-server --config ./config.json >audit-output.jsonl 2>service-diagnostics.log`。Windows 原生控制台的 Unicode IO 与重定向编码是不同路径；平台实测范围见 [兼容性记录](docs/compatibility.md)。不要求 `-u`：产品逐行主动 flush。对流声明的 encoding 始终严格预检，即使 errors=replace/ignore 也不容许已知不可表示字符被替换。ASCII 启动事件成功后，首次中文/emoji 事件仍可能失败并熔断，须正确配置编码。

`service_started` 在所有选中端成功后才开始 HTTP 监听；操作 started 前只有可撤销本地预留，started 成功后才开始 build/exec 或不可逆 close。started 失败撤销自己预留，返回 `AUDIT_UNAVAILABLE`，不执行远端动作、不取消原命令或关闭 ID。finished 失败保留真实成功/失败、输出和部分 data 并设置 `audit_warning=true`，不撤销已提交 ID/关闭/目录；后续新工具调用拒绝，修复目的地后重启，不自动重放操作。idle、断线和已开始的 closing/退出清理仍继续。安全拒绝日志故障仍返回原 401/403。stderr 关闭或写入失败不会覆盖业务结果或启动退出码。

both 不提供跨介质原子提交：文件可能已有完整行而控制台没有、只有部分行，或 flush 报错时实际上已送达整行；文件短写也可能留下半行而 console 未尝试。不会回滚、补写或重试该事件。控制台实际 write/flush 故障后，因尾部无法修复，在途 finished 也不再向任一端追加；仅预检编码失败或可恢复文件故障时，已入场操作的 finished 可尽力投递全部选中端，成功也不恢复门禁。

成功仅表示所选接口报告完整 write、flush（文件还完成 close），不等于 fsync、断电持久化、用户看见、下游已读取/解析/持久化或采集器无丢失；没有端到端 ACK。一个进程共享串行 sink 保证完整行及双端成功事件顺序，不保证多独立进程共享输出时不交错。stdout 为借用流，服务不会关闭、重配或接管其 fd。

关停顺序为停止新业务及 publication→停止原生 watcher/reload worker→宽限内等在途命令→局部停止并结算剩余 ID 的操作/finished→释放 ID/预留、关闭物理及半连接→审计→known_hosts 单写锁。取消和关闭等待已开始同步 write/flush 的真实结果；`shutdown_grace_s` 是等待/取消预算，不能强制终止线程中的系统 I/O。有限慢写释放后会收敛，永久不消费的满管道或永久设备 I/O 挂起可能拖住退出，需要外部进程管理器终止，末条记录可能不完整。宿主关闭终端若由 OS 直接终止进程，也无法返回 audit_warning。

## 常见问题与安全

- 启动失败：检查 Token、JSON 格式、示例占位值、私钥路径及口令。所有声明的秘密引用都必须存在且非空。
- HTTP 401：检查客户端 Bearer Token 是否与服务一致；缺失或格式错误也会被拒绝。
- HTTP 403：检查请求的 `Origin` 是否与 `http.allowed_origins` 中某项精确一致；默认空列表拒绝带 Origin 的请求。
- SSH 认证失败：核验目标地址、账号和凭据；网关不使用 SSH agent 或用户默认私钥。
- 默认使用 TOFU 主机密钥信任，首次连接有中间人风险。`runtime/known_hosts` 是本项目的 JSON 状态，不是 OpenSSH known_hosts 文件，不能直接共用；服务对该状态持独占锁，第二实例不能共享它。换钥时先停服、独立核验目标身份并备份状态，删除对应端点的 pin 后重启；不要删除锁文件强行解锁。
- 操作审计默认写入轮转 JSONL `runtime/operations.jsonl`。完成审计失败会设置 `audit_warning` 并熔断新工具调用；修复日志存储后重启，不自动重放操作。命令输出可能包含敏感信息；命令过滤是管理策略，不是安全沙箱。超时或关闭连接不保证远端进程已终止。
- `.gitignore` 已覆盖 `.env`、`config.json`、`runtime/`、`secrets/` 等本地文件，但不会移除已跟踪的秘密；自定义路径需自行保护。

历史 TASK-012 审查完成提交 `4dc8df0` 已在 Windows 经最终独立验收：1242 passed、0 failed、7 skipped（Linux/POSIX 专属），55.15 秒，覆盖模块、真实 loopback HTTP、隔离 SSH 协议及 Windows 原生事件；0.1.0 wheel/sdist 构建及 diff 检查通过，验收运行前后全部 96 个 tracked 文件 SHA-256 无变化；该次未执行 TASK-013 隔离安装 smoke。本工作包新增的安装与样例实跑另见下节，不把该历史全量计数算作本轮结果。自动测试的隔离 SSH 服务不代表 Linux 或 Windows 真实目标；真实目标默认 shell、独立 cd/env、编码与认证，Pi-Desktop 实际接入和 Linux 真机仍待验证；详细证据见 [兼容性记录](docs/compatibility.md)。

## 测试与构建

在仓库目录执行：

```powershell
uv run --locked python -m pytest
uv build
```

构建产物位于 `dist/`。测试通过只能证明当前测试覆盖的行为，不能替代真实 SSH 目标的兼容性验证。

### 可选：安装构建产物

构建后可在独立环境安装 wheel（路径按实际文件调整）：

```powershell
uv venv --python 3.14 .\ssh-mcp-env
uv pip install --python .\ssh-mcp-env\Scripts\python.exe .\dist\ssh_mcp_server-0.1.0-py3-none-any.whl
.\ssh-mcp-env\Scripts\ssh-mcp-server.exe --version
.\ssh-mcp-env\Scripts\ssh-mcp-server.exe --config .\config.json --env-file .\.env
```

### 双产物可复现隔离验证（TASK-013）

在 Windows / Python 3.14 仓库环境执行，产物和证据均放源码树外的全新临时目录。下例**全程离线**，需要提前由管理员准备好锁定 runtime 依赖和构建后端缓存；缺缓存会失败，不会静默联网或将未安装标成通过：

```powershell
uv run --locked --offline python -m pytest tests/test_artifact_contract.py tests/test_examples.py -ra
$evidence = Join-Path ([IO.Path]::GetTempPath()) ('ssh-mcp-artifacts-' + [guid]::NewGuid().ToString('N'))
$dist = Join-Path $evidence 'dist'
uv build --offline --out-dir $dist
$wheel = Join-Path $dist 'ssh_mcp_server-0.1.0-py3-none-any.whl'
$sdist = Join-Path $dist 'ssh_mcp_server-0.1.0.tar.gz'
Get-FileHash -Algorithm SHA256 $wheel, $sdist
uv run --locked --offline python scripts/verify_artifacts.py --offline --wheel $wheel --sdist $sdist --output-dir (Join-Path $evidence 'verification')
```

验证器从**本次输入 sdist 独立解包重建 wheel**；从当前 `uv.lock` 导出 `--locked --no-dev --no-emit-project` runtime requirements，在两份全新 venv 分别 sync，再 `--no-deps` 安装原 wheel / sdist-derived wheel（非 editable）。每份均在独立空 workdir 先调用绝对 CLI `--help` / `--version`，随后绝对 Python `-I` 检查 installed-origin 并运行 installed `app.serve` 的真实 HTTP/官方 SDK 四工具。内嵌 AsyncSSH 仅监听数值 loopback、只处理固定 inert command，**不执行本机/远端 shell、不访问外部 SSH、不读取真实配置/凭据**；新 SDK 客户端继续使用旧逻辑 ID，检查无 Mcp-Session-Id、严格 schema、双表示信封、TOFU、实际 JSONL 审计及本次拥有的资源归零。

输出为独立 `run-<uuid>/result.json` 和安全阶段日志：包含 commit/dirty、tracked 内容摘要、锁与三份归档 SHA-256、实际命令/cwd/退出码/timeout，以及每环境 `cli_help`、`cli_version`、`installed_origin`、`four_tools`、`ssh_exec`、`audit`、`cleanup`。失败日志不保存原异常文本或任意子进程诊断；timeout 杀/等本次子进程树，未执行字段保持 false/not_run，临时假配置在 finally 删除。uv 子命令均禁用用户配置；HOME/环境被清洗，保留默认平台缓存位置（可显式使用非秘密 `UV_CACHE_DIR`），不继承 SSH agent、Token、代理或 Python 注入变量。需要在线准备缓存时须单独授权；去掉验证器和外层 uv 的 `--offline` 才是显式在线运行，可能访问包索引。

**本工作包实际开发验证（2026-11-13，非最终验收）：**两测试文件定向通过；两新 venv 的七个检查字段均 true，各一次 SSH 连接/exec，结束时 session/physical/reservation/owned-task 均为 0，CLI 精确版本为 `ssh-mcp-server 0.1.0`。实际计数、产物 hash、result.json 和失败修复记录见兼容性文档最新节。该证据仅覆盖独立交付工作包，不预先宣称 C1–C9 组合测试或最终全量通过；稳定分支仍须由独立 runner 重跑全量、全新构建和双安装。它也不验证 Windows CLI Ctrl+C/宿主强杀、真实 Linux/Windows SSH 默认 shell，或 Pi-Desktop 实际接入。

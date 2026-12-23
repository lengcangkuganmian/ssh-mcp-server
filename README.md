# ssh-mcp-server

通过 Streamable HTTP 提供五个 MCP 工具。服务器使用独立 SSH `exec`；已登记的 IOS、VRP 风格交换机使用持续终端，只接受模板允许的查询。需要 Python >= 3.14 和 `uv`。设备和连接档的实测范围见[兼容性记录](docs/compatibility.md)。

## 启动

在 PowerShell 中进入仓库目录，安装依赖并复制配置：

```powershell
uv sync --locked --python 3.14
Copy-Item .\.env.example .\.env
Copy-Item .\config.example.json .\config.json
Copy-Item .\config.inventory.example.json .\config.inventory.json
```

编辑 `.env`，设置自己的服务 Token：

```dotenv
SSH_MCP_BEARER_TOKEN=replace-with-your-own-random-token
```

Token 应为非空字符串，只包含 ASCII 字母、数字、`.`、`_`、`~`、`+`、`/`、`-`，末尾可带 `=`，不能包含空白。Token 必须通过环境变量或 `.env` 提供，不放入 JSON。

**复制样例后不能直接启动**：删除不用的示例组和节点，替换保留节点的地址、用户名、所有引用的环境占位值和示例私钥 `./secrets/EXAMPLE_KEY`（包括组内 `defaults`）。交换机无需预填主机指纹。如只读查询不需要 IOS 提权，删除节点的 `enable_password` 引用，不要留空值。也可以先将 `config.inventory.json` 替换为空清单：

```json
{"groups": []}
```

启动服务：

```powershell
uv run --locked ssh-mcp-server --config .\config.json
```

在 MCP 客户端中选择 Streamable HTTP，配置地址 `http://127.0.0.1:8765/mcp`（样例端口；本仓库开发验证时将 `http.port` 和客户端地址同步改为 `5002`），并在每次请求中携带请求头 `Authorization: Bearer <服务Token>`。不要把服务 Token、SSH 密码或提权口令放进工具参数。

## AI 工具调用流程

更新服务后，客户端需重新获取工具定义（`tools/list`；必要时刷新或重连），避免沿用缓存说明。

1. 不知道节点名或组名时，第一步**仅调用 `list_nodes({})`（或无参数）**。无需用户提供 `group`/`host`，不要猜参数；返回按配置顺序排列的全部公开节点元数据，不会连接 SSH。
2. 只有已知精确值时才可选筛选，例如 `group`。`name`、`group`、标签均精确匹配且区分大小写，字段间为 AND，标签间为 ALL；`tags: []` 不限制标签。不筛选应省略整个字段，不用空串、空格、`null`、`all` 或 `*` 表示全部；`all`/`*` 仍是合法普通字面值，不是通配符。不接受 `item`/`host`，也不自动修剪或归一化参数。
3. 选定全局唯一的 `name`。对于交换机（`os_type` 为 `ios` 或 `vrp`），可先用 `list_switch_command` 查看白名单，无需连接。
4. 要执行命令时，用该 `name` 调用 `connect_node`，不需要 `group`，不能用 `host`/`item` 替代。保存返回的 `data.session_id`，用于执行命令和关闭连接。

### 服务器：独立执行

未指定 `os_type` 或指定 `linux`、`windows` 时，每次 `execute_command` 都在独立的无 PTY 通道执行，不保留上次的工作目录；连接响应不增加交换机字段。

以下为按顺序发送的 `tools/call` 参数示例（每行是独立的 JSON 对象）；`example-group`/`example-node` 须替换为实际列表返回值，`<returned-session-id>` 须替换为连接返回值。第二步筛选可跳过，示例不含主机或凭据：

```json
{"name":"list_nodes","arguments":{}}
{"name":"list_nodes","arguments":{"group":"example-group"}}
{"name":"connect_node","arguments":{"name":"example-node"}}
{"name":"execute_command","arguments":{"session_id":"<returned-session-id>","command":"pwd"}}
{"name":"close_session","arguments":{"session_id":"<returned-session-id>"}}
```

- `INVALID_ARGUMENT`：检查参数；`execute_command`、`set_switch_privilege`、`close_session` 都需要已连接的 `session_id`，列清单无需先连接。
- 成功但 `data.nodes` 为空：移除所有过滤，调用 `list_nodes({})` 查全部；无过滤仍空则当前清单无节点，不要继续猜 `group`/`name`/`host`。服务不会自动放宽筛选或额外查询/连接。
- 每次响应的首个 JSON 文本与 `structuredContent` 相同；仅成功空列表会附加第二个固定文本块说明上述恢复方法，仍为 `isError: false`，不会改变数据或输出结构。

### 交换机：查询与可选的 IOS 权限切换

`list_switch_command` 只接受 `list_nodes` 返回的精确节点名 `name`，不建立 SSH 连接，也不需要 `session_id`。它按配置顺序原样返回当前节点生效模板的规则（包括继承或覆盖后的 `*`），不展开通配符。例如，若模板包含两条规则，响应中的 `data` 可以是：

```json
{"name":"example-ios-node","whitelist":["show version","show interface *"]}
```

客户端可据此选择 `show interface status` 等具体命令，不要直接发送 `*`。这份清单不探测设备实际支持的语法，也不代替全局 `filter` 和设备权限检查。节点不存在返回 `NODE_NOT_FOUND`，非交换机返回 `SWITCH_UNSUPPORTED`，参数格式错误返回 `INVALID_ARGUMENT`。

以下示例假设发现了 `example-ios-node`，连接返回 `mode: user` 和 `query_mode: whitelist`。**仅查询时跳过两行 `set_switch_privilege`**。只有获得授权且已配置独立提权凭据时才演示升降权；VRP 家族查询改用 `display version`，不调用权限工具。

```json
{"name":"list_nodes","arguments":{}}
{"name":"list_switch_command","arguments":{"name":"example-ios-node"}}
{"name":"connect_node","arguments":{"name":"example-ios-node"}}
{"name":"execute_command","arguments":{"session_id":"<returned-session-id>","command":"show version"}}
{"name":"set_switch_privilege","arguments":{"session_id":"<returned-session-id>","enabled":true}}
{"name":"set_switch_privilege","arguments":{"session_id":"<returned-session-id>","enabled":false}}
{"name":"close_session","arguments":{"session_id":"<returned-session-id>"}}
```

逐步检查 `ok` 和 `data`，不要整段盲发。连接成功时保存 `data.session_id`，用它替换后续占位符；无论客户端是否出错，都在清理路径尝试关闭已创建的会话，检查 `closed: true`。

- `connect_node` 等到终端提示符和本会话分页初始化成功才返回 ID，不自动提权。IOS 登录后也可能已是 `privileged`。每个交换机 ID 独占一条 SSH 连接，受 `max_connections_per_node` 限制；服务器继续按 `max_sessions_per_connection` 复用连接。
- `execute_command` 每次只传一条查询。成功时 `stdout` 为正文，不含横幅、命令回显及尾部提示符；`stderr` 为空、`exit_code` 为 `null`，不是进程退出码。`COMMAND_REJECTED` 为本地拒绝，不写终端、不续闲置时间；`SWITCH_DEVICE_ERROR` 为设备报错，终端仍同步时可继续使用。
- `set_switch_privilege` 只接受 ID 和必填布尔值 `enabled`。服务端仅在本次提权收到预期索密时提交一次口令。确认同名提示符后，成功切换返回 `changed: true`、`reason: null` 和实际 `mode`（提权 `privileged`、降权 `user`）。权限只属于该 ID，不扩大白名单。禁止用查询接口发送 `enable`、`disable`、配置命令或答复提示。
- `ok: true` 但 `changed: false` 表示未发送切换命令：已在目标态 `already_in_mode`、未配置提权 `not_configured`、VRP 不适用 `not_applicable`。以实际 `mode` 为准。服务器调用该工具返回 `SWITCH_UNSUPPORTED`，不执行远端命令。
- 查询和权限切换在同一 ID 上互斥（`SESSION_BUSY`）。`close_session` 默认 `force: false`；强关仅取消该 ID 的在途操作，远端结果可能未知。异常索密、确认、分页、超时、输出超限或断线可能使终端失步。遇到权限不确定、`SWITCH_DESYNCHRONIZED` 或 `SESSION_UNAVAILABLE` 时停止输入，不自动重发，核实状态后再显式连接。

## 配置文件

`config.json` 和 `config.inventory.json` 必须保存为 **UTF-8 无 BOM 的严格 JSON**，不能包含注释、尾随逗号或重复键；不接受未知字段。

### 服务配置：config.json

推荐的最小配置：

```json
{
  "inventory_file": "./config.inventory.json"
}
```

默认读取启动工作目录中的 `config.json`，可用 `--config` 指定其他文件。`inventory_file` 相对于**服务配置文件所在目录**解析。也可将 `groups` 直接写在 `config.json`，与 `inventory_file` 二选一。交换机模板 `switch_templates` 始终放在服务配置顶层。

其他可选服务字段见 [config.example.json](config.example.json)。添加交换机时请保留其中对应的模板；下例只展示如何修改监听地址和端口：

```json
{
  "inventory_file": "./config.inventory.json",
  "http": {
    "host": "127.0.0.1",
    "port": 8765
  }
}
```

### 节点清单：config.inventory.json

分离清单的根对象只包含 `groups` 数组；每组必填 `name` 和 `nodes`。每个节点需要 `name`、`host`、`username` 和认证信息。组名不能重复，节点名须全局唯一。公共字段可写在组内 `defaults`，节点显式字段优先。`port` 默认 `22`，`encoding` 默认 `utf-8`，还可配置 `tags` 和 `description`。

#### 服务器认证

密码认证示例，请替换主机和用户名：

```json
{
  "groups": [
    {
      "name": "my-servers",
      "nodes": [
        {
          "name": "my-node",
          "host": "YOUR_SSH_HOST",
          "username": "YOUR_SSH_USER",
          "password": {"env": "MY_SSH_PASSWORD"}
        }
      ]
    }
  ]
}
```

在 `.env` 中补充节点密码：

```dotenv
MY_SSH_PASSWORD=replace-with-your-ssh-password
```

服务器密码支持 `env` 引用或兼容旧配置的 `value` 字面值，二选一。请只使用环境引用，避免明文落入 JSON。引用的变量必须存在且非空。

私钥认证时，将节点中的 `password` 换为 `"private_key": "./secrets/my_key"`；加密私钥还需配置 `"passphrase": {"env":"MY_KEY_PASSPHRASE"}`，并在 `.env` 中设置对应口令。相对私钥路径以**节点清单所在目录**为基准，私钥文件须存在且可读取。

#### 交换机模板与信任

配套的 [config.inventory.example.json](config.inventory.example.json) 用 `os_type` 表示命令风格，用 `template` 引用同类型、非空的白名单。两者都可以从组继承；节点只能换模板，不能追加规则。`example-vrp` 组展示了 H3C 仅覆盖 `template` 的用法。

| 设备 | `os_type` | `template` | 模板 `cli_profile` | 样例唯一查询 |
| --- | --- | --- | --- | --- |
| Cisco IOS | `ios` | `ios-basic` | 默认 `ios` | `show version` |
| 华为 / FutureMatrix / YunShan OS | `vrp` | `vrp-basic` | 默认 `vrp` | `display version` |
| H3C Comware | `vrp` | `h3c-basic` | 显式 `comware` | `display version` |

- 交换机登录必须用 `password: {"env":"变量名"}`，不用私钥或明文。仅 IOS 可另设 `enable_password`，同样只能引用环境，不借用登录密码。该字段可继承、覆盖或在节点用 `null` 取消继承。变量名见 [.env.example](.env.example)。
- 查询必须同时通过全局 `filter` 和模板 `whitelist`。样例全局空黑名单**不限制服务器命令**，部署前按需收紧。模板不是正则：区分大小写、整行匹配，以完整小写 `show`（IOS）或 `display`（VRP/Comware）开头，词间单个 ASCII 空格，不允许串联、管道、重定向或控制字符。
- **所有交换机默认首次信任**，包括旧设备兼容档。请在可信网络中首次连接。SSH 认证成功后，服务按主机地址和端口将公钥保存到 `state.known_hosts`（默认 `./runtime/known_hosts`）。重连时公钥一致则静默通过；不一致则在发送密码前返回 `HOST_KEY_CHANGED`，不覆盖原记录。此时请先核实设备是否更换或重新生成了主机密钥。
- `host_key_sha256` 可省略。若已在节点上指定指纹（`SHA256:` 加不带填充的 Base64 摘要），首次连接也会核对它，且不能与已有信任记录冲突。旧版示例中的全零占位指纹应删除。

#### 交换机白名单通配符

例如，在 `switch_templates` 中为 VRP 设备配置以下模板，再让组或节点引用 `vrp-query`：

```json
{
  "vrp-query": {
    "os_type": "vrp",
    "whitelist": [
      "display vlan *",
      "display interface *",
      "display ip *",
      "display arp *",
      "display mac-address *",
      "display stp *",
      "display eth-trunk *"
    ]
  }
}
```

- 末尾独立的 `*` 匹配零个或多个完整参数。`display ip *` 允许 `display ip` 和 `display ip routing-table summary`，不允许 `display ipv6`。IOS 同理：`show interface *` 不匹配 `show interfaces`。
- 中间独立的 `*` 匹配一个参数；词内的 `*` 匹配该词内零个或多个字符，不跨空格。没有 `*` 时仅匹配原命令。
- 兼容原有的两种特殊规则：`show vlan id *` 只接受 1–4094，`show interfaces GigabitEthernet*` 只接受数字接口编号后缀；`display` 同理。白名单各条规则是**或**关系，更宽的规则也可单独放行命令。
- `*` 只写在模板中，客户端执行时传具体命令。`show *` 或 `display *` 范围很广，可能包含敏感配置；建议按需开放子命令。

#### 旧交换机：只为指定节点选档

优先使用 `standard`。只有确认设备需要旧协议并接受其风险后，才在清单的**节点**上指定 `ssh_profile`。它和可选的 `host_key_sha256` 都不能放在组 `defaults`。三个旧设备样例继承组的登录密码引用，不启用 IOS 提权。

| `ssh_profile` | 适用范围 | 清单示例 |
| --- | --- | --- |
| `standard`（默认） | 沿用 AsyncSSH 默认策略 | `example-ios-node`、`example-vrp-node`、`example-h3c-node` |
| `legacy-ctr` | 仅限 AES-CTR，不增加库默认范围外的算法 | 按需逐节点指定 |
| `legacy-cbc` | IOS 或 VRP 风格；仅 AES-256/128-CBC，密钥交换和 MAC 仍用库默认值 | `example-ios-cbc`、`example-h3c-cbc`（另选 `h3c-basic`） |
| `legacy-kex` | 仅 IOS，限 group1-sha1、AES-256-CBC 和 HMAC-SHA1 的组合 | `example-ios-kex` |

这些设置不改变其他节点、服务器或系统默认值。CBC 和旧密钥交换存在风险，尤其是 group1；指纹核验不能消除协议风险。档位不适用或算法不匹配时可返回 `SSH_PROFILE_INCOMPATIBLE`，服务不会换档重试或回退 `exec`。四台旧设备的[真机结果和未测范围](docs/compatibility.md)仅适用于相应提交和只读路径，不能按型号外推。

**撤销兼容档**：将该节点的 `ssh_profile` 改为 `standard` 或移除此字段，保留 `known_hosts` 及已配置的可信指纹。若要停用节点，从清单移除它。确认整批热更新成功后再按需新建连接；无效候选会保留上一版，不能视为撤销成功。连接档、指纹、模板或有效凭据改变后旧 ID 退役，在途操作按原规则收尾。若设备不支持标准档，撤销后可能无法重连。模板定义和环境快照在启动时冻结，修改后须重启。

### 环境文件：.env

默认从**启动工作目录**读取 `.env`，可用 `--env-file` 指定其他文件：

```powershell
uv run --locked ssh-mcp-server --config .\config.json --env-file .\.env
```

进程环境变量优先于 `.env`。修改 Token、环境变量或服务配置后，重启服务生效。

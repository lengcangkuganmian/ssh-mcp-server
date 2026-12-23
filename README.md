# ssh-mcp-server

基于 Streamable HTTP 的 SSH MCP 服务，提供 **6 个 MCP 工具**，用于向 AI 客户端安全暴露受控的 SSH 操作能力：

- **服务器（Linux / Windows）**：每次命令在独立无 PTY 的 SSH `exec` 通道执行，支持连接复用与命令过滤。
- **交换机（Cisco IOS / 华为 VRP / H3C Comware）**：使用持续 PTY 终端，仅允许执行模板白名单内的只读查询，可选支持 Cisco IOS 视图升降权。

运行环境要求：**Python >= 3.14**、**`uv`**。

---

## 1. 用法

### 1.1 安装与启动

在项目目录中安装依赖并复制示例配置：

```powershell
uv sync --locked --python 3.14
Copy-Item .\.env.example .\.env
Copy-Item .\config.example.json .\config.json
Copy-Item .\config.inventory.example.json .\config.inventory.json
```

复制示例后，启动前需完成两步准备：

1. **配置服务 Token**：编辑 `.env`，将 `SSH_MCP_BEARER_TOKEN` 改为自定义随机字符串（ASCII 字母、数字及 `._~+/-`，末尾可带 `=`，不能含空白）。
2. **准备节点清单**：示例清单中的主机地址、用户名、私钥路径（`./secrets/EXAMPLE_KEY`）及环境变量均为占位值，**不能直接启动**。请按需修改为真实节点，或先将 `config.inventory.json` 置为空清单以验证启动：

```json
{"groups": []}
```

启动服务：

```powershell
uv run --locked ssh-mcp-server --config .\config.json
```

常用命令行参数：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--config PATH` | `./config.json` | 指定服务配置文件路径（相对当前工作目录解析） |
| `--env-file PATH` | `./.env` | 指定环境变量文件；未显式传入且 `./.env` 不存在时，仅读取系统环境变量 |
| `--version` | — | 查看版本号 |
| `--help` | — | 查看命令行帮助 |

### 1.2 接入 MCP 客户端

在支持 **Streamable HTTP** 的 MCP 客户端中填写：

- **服务地址**：`http://127.0.0.1:8765/mcp`（端口与地址以 `config.json` 的 `http` 配置为准）
- **认证请求头**：`Authorization: Bearer <你的 SSH_MCP_BEARER_TOKEN>`

> 提示：服务 Token、SSH 密码、私钥口令和 IOS 提权口令全部由服务端托管，不要放入工具参数；升级或修改服务后，请让客户端重新刷新工具列表。

### 1.3 MCP 工具一览

| 工具 | 用途 | 必填参数 | 可选参数 |
| --- | --- | --- | --- |
| `list_nodes` | 列出已配置节点（只读，不连 SSH） | 无 | `name`、`group`、`tags` |
| `list_switch_command` | 查看交换机生效模板的命令白名单（只读，不连 SSH） | `name` | 无 |
| `connect_node` | 连接节点并创建逻辑会话，返回 `session_id` | `name` | 无 |
| `execute_command` | 在指定会话上执行一条命令或交换机查询 | `session_id`、`command` | 无 |
| `set_switch_privilege` | 切换 Cisco IOS 会话的用户/特权视图 | `session_id`、`enabled` | 无 |
| `close_session` | 关闭逻辑会话并回收资源 | `session_id` | `force`（默认 `false`） |

使用要点：

- **统一返回结构**：所有工具均返回 `{ "ok", "operation_id", "data", "error", "audit_warning" }`。
- **先发现再连接**：不确定节点名时直接调用 `list_nodes({})` 获取全部节点；筛选条件（`name`、`group`、`tags`）均为区分大小写的精确匹配（多条件为 AND，`tags` 须全部命中；不支持通配符，不筛选请直接省略字段，不要传 `null`、空串、`all` 或 `*`）。
- **节点名全局唯一**：`connect_node` 和 `list_switch_command` 只需传 `list_nodes` 返回的 `name`，无需传 `group` 或 `host`。

### 1.4 典型调用流程

#### 服务器（Linux / Windows）

未指定 `os_type`，或设为 `linux`、`windows` 的节点均按服务器处理。每次 `execute_command` 都在独立无 PTY 通道执行，**不保留工作目录和环境变量**。

按顺序调用的示例（将 `example-group`、`example-node` 和 `<returned-session-id>` 替换为实际返回值）：

```json
{"name":"list_nodes","arguments":{}}
{"name":"list_nodes","arguments":{"group":"example-group"}}
{"name":"connect_node","arguments":{"name":"example-node"}}
{"name":"execute_command","arguments":{"session_id":"<returned-session-id>","command":"pwd"}}
{"name":"close_session","arguments":{"session_id":"<returned-session-id>"}}
```

- 命令返回非零退出码时，`ok` 为 `false`、`error.code` 为 `REMOTE_EXIT_NONZERO`，`data` 中仍包含 `stdout`、`stderr` 和 `exit_code`。
- 使用完毕或客户端出错时，都应调用 `close_session` 释放会话（否则会等待空闲超时自动回收）。

#### 交换机（IOS / VRP / Comware）

`os_type` 为 `ios` 或 `vrp` 的节点按交换机处理：

1. 连接前可调用 `list_switch_command` 查看该节点模板允许的命令规则（按配置原样返回，含 `*`；执行时需填入具体命令，不要直接传 `*`）。
2. `connect_node` 会打开持续终端并自动关闭分页，成功后返回 `session_id`、当前视图 `mode`（`user` / `privileged`）及 `query_mode: "whitelist"`；连接时不会自动提权。
3. `execute_command` 每次只执行一条查询，返回正文 `stdout`（已去除横幅、命令回显与尾部提示符），`stderr` 为空、`exit_code` 为 `null`。
4. **仅 Cisco IOS** 支持 `set_switch_privilege` 切换视图（`enabled: true` 提权需配置 `enable_password`，`false` 降权）；权限仅对当前 `session_id` 生效，**不会扩大命令白名单**。VRP / Comware 无需调用此工具（调用会返回 `changed: false, reason: "not_applicable"`）。

完整示例（仅只读查询时跳过两条 `set_switch_privilege`；VRP/Comware 查询使用 `display ...`）：

```json
{"name":"list_nodes","arguments":{}}
{"name":"list_switch_command","arguments":{"name":"example-ios-node"}}
{"name":"connect_node","arguments":{"name":"example-ios-node"}}
{"name":"execute_command","arguments":{"session_id":"<returned-session-id>","command":"show version"}}
{"name":"set_switch_privilege","arguments":{"session_id":"<returned-session-id>","enabled":true}}
{"name":"set_switch_privilege","arguments":{"session_id":"<returned-session-id>","enabled":false}}
{"name":"close_session","arguments":{"session_id":"<returned-session-id>"}}
```

- 同一 `session_id` 同时只允许执行一个操作（查询或切换权限），并发调用会返回 `SESSION_BUSY`。
- 正常退出请用 `close_session`（`force: false`）；若需中断在途操作可传 `force: true`（远端状态可能未知）。
- 遇到 `SWITCH_DEVICE_ERROR`（设备报错但终端仍同步）可继续查询；遇到 `SWITCH_DESYNCHRONIZED` 或 `SESSION_UNAVAILABLE` 时会话已作废，需重新 `connect_node`。

### 1.5 常见错误码速查

| 错误码 | 常见原因 | 处理方式 |
| --- | --- | --- |
| `INVALID_ARGUMENT` | 参数缺失、类型错误、传了多余字段或 `null` | 对照工具参数表修正调用 |
| `NODE_NOT_FOUND` | 节点名不存在或大小写不匹配 | 调用 `list_nodes({})` 核对精确 `name` |
| `COMMAND_REJECTED` | 被全局 `filter` 或交换机模板白名单拒绝 | 检查过滤规则或先调用 `list_switch_command` |
| `SESSION_ID_REQUIRED` / `SESSION_UNAVAILABLE` | 未传 `session_id`，或会话已过期/关闭/配置变更 | 重新调用 `connect_node` 获取新会话 |
| `SESSION_BUSY` | 同一 `session_id` 上已有操作在执行 | 等待前序操作完成，或使用 `force: true` 强制关闭 |
| `HOST_KEY_CHANGED` | 目标主机 SSH 公钥与本地信任记录或指纹不符 | 核实设备是否重装/换钥，确认安全后再处理 `known_hosts` |
| `SSH_PROFILE_INCOMPATIBLE` | 交换机 SSH 算法与当前 `ssh_profile` 不兼容 | 核对设备支持的算法后再为该节点调整 `ssh_profile` |
| `SWITCH_DESYNCHRONIZED` | 交换机出现异常提示、分页、超时或输出超限导致失步 | 停止使用旧会话，核实状态后重新 `connect_node` |
| `AUDIT_UNAVAILABLE` | 审计日志写入失败，服务进入保护状态拒绝后续操作 | 排查日志磁盘/权限/控制台输出问题后重启服务 |

---

## 2. 配置方法

配置由三个文件组成（仓库中均提供对应示例文件）：

- **`.env`**：存放服务 Token 和节点密码/口令（参考 [.env.example](.env.example)）。
- **`config.json`**：服务监听、限额、命令过滤、交换机模板与审计日志配置（参考 [config.example.json](config.example.json)）。
- **`config.inventory.json`**：节点分组与连接信息清单（参考 [config.inventory.example.json](config.inventory.example.json)）。

> **JSON 格式要求**：`config.json` 和 `config.inventory.json` 必须为 **UTF-8 无 BOM 的严格 JSON**，不能包含注释、尾随逗号、重复键或未定义字段。

### 2.1 环境变量（`.env`）

```dotenv
SSH_MCP_BEARER_TOKEN=replace-with-your-own-random-token
MY_SSH_PASSWORD=replace-with-your-ssh-password
```

- `SSH_MCP_BEARER_TOKEN` 为必填项，只能通过环境变量或 `.env` 提供，不能写入 JSON。
- 清单中通过 `{"env": "变量名"}` 引用的变量必须存在且非空。
- **优先级**：进程环境变量高于 `.env`（变量名匹配不区分大小写）。

### 2.2 服务配置（`config.json`）

最简配置只需指定节点清单文件：

```json
{
  "inventory_file": "./config.inventory.json"
}
```

- `inventory_file` 与内联 `groups` **二选一**，推荐使用独立的 `inventory_file`（也支持将 `groups` 直接写在 `config.json` 中）。
- `config.json` 内的相对路径（`inventory_file`、`state.known_hosts`、`logging.path`）均以 **`config.json` 所在目录**为基准解析。

下面列出全部可选配置项及默认值：

#### `http`：HTTP 监听与来源限制

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `host` | `"127.0.0.1"` | 监听地址 |
| `port` | `8765` | 监听端口（`1–65535`） |
| `allowed_origins` | `[]` | 允许的浏览器 `Origin` 精确白名单（如 `["http://localhost:3000"]`，不支持通配符或路径）；非浏览器客户端不带 `Origin` 头时不受影响 |

#### `state`：主机密钥信任存储

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `known_hosts` | `"./runtime/known_hosts"` | 主机公钥持久化路径（服务启动时会占用同级 `.lock` 文件，禁止多实例共用同一文件，且不可与日志文件路径冲突） |

> 所有服务器与交换机默认采用**首次信任（TOFU）**：请在可信网络中完成首次连接，认证成功后服务会按 `host + port` 记录公钥；后续连接若公钥变化，会在发送密码前拒绝并返回 `HOST_KEY_CHANGED`，不会覆盖旧记录。

#### `limits`：超时与并发限额

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `connect_timeout_s` | `15` | SSH 建连与交换机初始化超时（秒） |
| `command_timeout_s` | `60` | 单次命令执行或交换机权限切换超时（秒） |
| `shutdown_grace_s` | `5` | 服务停机与会话关闭宽限时间（秒） |
| `max_output_bytes` | `1048576` | 单次命令最大原始输出字节数（默认 1 MiB，`stdout + stderr` 合计） |
| `max_sessions_per_connection` | `10` | 服务器单条物理 SSH 连接可复用的最大逻辑会话数（交换机固定为单会话独占连接） |
| `max_connections_per_node` | `5` | 单个节点允许的最大物理 SSH 连接数 |
| `session_idle_timeout_s` | `1800` | 逻辑会话空闲自动关闭时间（秒，默认 30 分钟） |
| `ssh_keepalive_interval_s` | `15` | SSH Keepalive 心跳间隔（秒） |

#### `filter`：全局命令过滤

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `mode` | `"blacklist"` | 过滤模式：`blacklist`（命中任一正则即拒绝）或 `whitelist`（须整行匹配任一正则才放行） |
| `blacklist` | `[]` | 黑名单正则列表（使用 `re.search` 匹配） |
| `whitelist` | `[]` | 白名单正则列表（使用 `re.fullmatch` 匹配） |

> 注意：默认的空黑名单**不限制任何服务器命令**，生产环境请按需配置过滤规则。交换机命令须**同时通过**全局 `filter` 和自身模板的 `whitelist`。无论当前模式如何，两个列表中的正则语法在启动时都会校验。

#### `logging`：JSONL 审计日志

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `destination` | `"file"` | 输出目标：`file`（仅文件）、`console`（标准输出）或 `both`（同时输出） |
| `path` | `"./runtime/operations.jsonl"` | JSONL 日志文件路径（`destination` 为 `file` 或 `both` 时生效） |
| `max_bytes` | `10485760` | 单个日志文件轮转大小阈值（默认 10 MiB） |
| `backup_count` | `5` | 轮转保留的备份文件数量（`0` 表示轮转时直接清空重来） |
| `redact_patterns` | `[]` | 额外脱敏正则列表，命中内容在审计日志中替换为 `[REDACTED]` |

> 服务端会自动保护 Token、密码、口令、私钥及交换机交互内容不落入审计日志。审计采用 **fail-closed** 策略：一旦写入失败，后续操作会被拒绝（`AUDIT_UNAVAILABLE`），需修复后重启。

#### `switch_templates`：交换机只读模板

所有交换机节点都必须引用 `config.json` 顶层 `switch_templates` 中定义的模板。每个模板包含：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `os_type` | 是 | 命令风格：`ios` 或 `vrp` |
| `cli_profile` | 否 | 终端适配配置：省略时与 `os_type` 相同；H3C Comware 设备需在 `os_type: "vrp"` 下显式设为 `"comware"` |
| `whitelist` | 是 | 非空、无重复的允许命令列表 |

常见设备对照：

| 设备类型 | `os_type` | `cli_profile` | 示例模板名 | 命令前缀 |
| --- | --- | --- | --- | --- |
| Cisco IOS | `ios` | `ios`（默认） | `ios-basic` | `show` |
| 华为 VRP / FutureMatrix / YunShan OS | `vrp` | `vrp`（默认） | `vrp-basic` | `display` |
| H3C Comware | `vrp` | `comware` | `h3c-basic` | `display` |

**模板白名单规则**（非正则表达式，区分大小写、整行匹配）：

- 仅允许 ASCII 字符、词间单个空格；禁止管道、重定向、命令串联和控制字符。
- 必须以小写 `show`（IOS）或 `display`（VRP / Comware）开头，且至少带一个后续词。
- 支持通配符 `*`：
  - **末尾独立的 `*`**：匹配 **0 个或多个**完整参数。例如 `display ip *` 放行 `display ip` 和 `display ip routing-table summary`，但不匹配 `display ipv6`；`show interface *` 不匹配 `show interfaces`。
  - **中间独立的 `*`**：匹配 **1 个**完整参数。
  - **词内的 `*`**：匹配该词内 0 个或多个字符，不跨空格。
  - **内置安全特例**：`show/display vlan id *` 仅匹配 `1–4094` 的整数；`show/display interfaces GigabitEthernet*` 仅匹配数字接口编号后缀（如 `0/0/1`）。
- 模板内多条规则为 **OR** 关系。`show *` / `display *` 范围过大（可能暴露敏感配置），建议按子命令最小化开放：

```json
{
  "switch_templates": {
    "vrp-query": {
      "os_type": "vrp",
      "whitelist": [
        "display version",
        "display vlan *",
        "display interface *",
        "display ip *",
        "display arp *",
        "display mac-address *"
      ]
    }
  }
}
```

### 2.3 节点清单（`config.inventory.json`）

清单根对象仅包含 `groups` 数组。每组必填 `name` 和 `nodes`，可选 `defaults`（供组内节点继承公共配置）：

- **唯一性**：组名不能重复；节点 `name` 必须**全局唯一**（1–128 个字符，首尾不含空白）。
- **继承与覆盖**：节点显式配置的字段覆盖组 `defaults`。若需取消组内继承的可空字段（如 `password`、`private_key`、`passphrase`、`os_type`、`template`、`enable_password`），可在节点中显式写为 `null`。

#### 节点字段一览

| 字段 | 适用对象 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `name` | 全部 | 是 | — | 全局唯一节点名 |
| `host` | 全部 | 是 | — | IP 或域名 |
| `port` | 全部 | 否 | `22` | SSH 端口（`1–65535`） |
| `username` | 全部 | 是 | — | SSH 登录用户名 |
| `os_type` | 全部 | 否 | `null` | `linux`、`windows`（或省略）为服务器；`ios`、`vrp` 为交换机 |
| `encoding` | 全部 | 否 | `"utf-8"` | 输出文本解码编码（中文 Windows 常用 `"gbk"`） |
| `tags` | 全部 | 否 | `[]` | 标签数组（无重复） |
| `description` | 全部 | 否 | `""` | 节点说明 |
| `password` | 全部 | 见说明 | `null` | 密码引用 `{"env": "变量名"}`；服务器至少配置 `password` 或 `private_key` 之一，交换机**必填**且仅允许 `env` 引用 |
| `private_key` | 仅服务器 | 见说明 | `null` | 私钥文件路径（相对路径以**清单文件所在目录**为基准） |
| `passphrase` | 仅服务器 | 否 | `null` | 加密私钥口令 `{"env": "变量名"}`（须与 `private_key` 同用） |
| `template` | 仅交换机 | 是 | — | 引用的 `switch_templates` 名称（`os_type` 须一致） |
| `enable_password` | 仅 IOS | 否 | `null` | 提权口令 `{"env": "变量名"}`；仅允许 `env` 引用，不复用登录密码 |
| `ssh_profile` | 仅交换机 | 否 | `"standard"` | 旧设备 SSH 算法兼容档，**只能写在节点上**，不能放组 `defaults` |
| `host_key_sha256` | 仅交换机 | 否 | `null` | 可选静态指纹固定（`SHA256:<无填充Base64>`），**只能写在节点上**，不能放组 `defaults` |

> 服务器的 `password` 和 `passphrase` 虽兼容旧版字面值 `{"value": "..."}`，但强烈建议统一使用 `{"env": "变量名"}`，避免明文凭据进入 JSON。

#### 示例一：服务器节点（密码认证 & 私钥认证）

```json
{
  "groups": [
    {
      "name": "prod-linux",
      "defaults": {
        "username": "ops",
        "private_key": "./secrets/ops_ed25519",
        "passphrase": {"env": "OPS_KEY_PASSPHRASE"},
        "os_type": "linux",
        "tags": ["prod", "linux"]
      },
      "nodes": [
        {
          "name": "app-01",
          "host": "10.0.1.10",
          "description": "应用服务器 1"
        },
        {
          "name": "bastion-pw",
          "host": "10.0.1.20",
          "private_key": null,
          "passphrase": null,
          "password": {"env": "BASTION_PASSWORD"},
          "tags": ["prod", "password"]
        }
      ]
    }
  ]
}
```

#### 示例二：交换机节点（含 H3C 覆盖模板与 IOS 提权）

```json
{
  "groups": [
    {
      "name": "campus-ios",
      "defaults": {
        "username": "netops",
        "password": {"env": "IOS_PASSWORD"},
        "os_type": "ios",
        "template": "ios-basic"
      },
      "nodes": [
        {
          "name": "sw-core-01",
          "host": "10.10.0.1",
          "enable_password": {"env": "IOS_ENABLE_PASSWORD"}
        }
      ]
    },
    {
      "name": "campus-vrp",
      "defaults": {
        "username": "netops",
        "password": {"env": "VRP_PASSWORD"},
        "os_type": "vrp",
        "template": "vrp-basic"
      },
      "nodes": [
        {"name": "hw-acc-01", "host": "10.10.1.1"},
        {"name": "h3c-acc-01", "host": "10.10.1.2", "template": "h3c-basic"}
      ]
    }
  ]
}
```

#### 旧交换机兼容档（`ssh_profile`）

默认请保持 `standard`。仅在确认老旧交换机不支持现代 SSH 算法并接受相应风险时，才为**指定单个节点**开启兼容档：

| `ssh_profile` | 适用范围 | 协商算法限制 |
| --- | --- | --- |
| `standard`（默认） | 所有交换机 | 沿用 AsyncSSH 默认安全策略 |
| `legacy-ctr` | IOS / VRP / Comware | 仅限制加密算法为 `aes256/192/128-ctr` |
| `legacy-cbc` | IOS / VRP / Comware | 加密算法改为 `aes256-cbc` / `aes128-cbc`，KEX 与 MAC 保持默认 |
| `legacy-kex` | **仅 IOS** | `diffie-hellman-group1-sha1` + `aes256-cbc` + `hmac-sha1`（安全风险较高，谨慎使用） |

- `ssh_profile` 只影响该节点，不影响其他设备或全局默认值；算法不匹配时返回 `SSH_PROFILE_INCOMPATIBLE`，不会降级重试。
- 如需撤销兼容档，将节点的 `ssh_profile` 改为 `standard` 或删除该字段即可（保留 `known_hosts` 记录）；配置生效后旧会话自动退役。
- `host_key_sha256` 可省略（默认使用首次信任 TOFU）；如在节点上指定了指纹，连接时会同时校验它，且不能与已有 `known_hosts` 记录冲突。

### 2.4 配置生效方式

| 修改内容 | 生效方式 | 说明 |
| --- | --- | --- |
| `config.inventory.json`（及单文件模式下的 `groups`） | **自动热更新** | Windows / Linux 原生监听文件变更；新配置校验失败时自动拒绝并保留上一有效版本。节点连接参数变更或节点删除后，旧 `session_id` 会退役（在途操作正常收尾），新调用需重新连接 |
| `.env` / 环境变量、`config.json`（`http`、`state`、`limits`、`filter`、`logging`、`switch_templates`） | **重启生效** | 环境快照与服务级配置在启动时冻结 |

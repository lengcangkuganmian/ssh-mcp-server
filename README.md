# ssh-mcp-server 0.1.0

面向 AI Agent 的 SSH MCP 网关，通过 Streamable HTTP 提供节点查询、远程命令和文件传输。TASK-001 至 TASK-007 已完成；当前首版试用目标为 Windows，要求 Python >= 3.14 和 [uv](https://docs.astral.sh/uv/)。

## 快速开始

在 Windows 的 PowerShell 中进入仓库目录，安装依赖并创建本地配置：

```powershell
uv sync --locked --python 3.14
Copy-Item .\config.example.json .\config.json
Copy-Item .\.env.example .\.env
```

编辑 `.env`，将 `SSH_MCP_BEARER_TOKEN` 替换为自己生成的非空服务 Token。Token 只能包含 ASCII 字母、数字、`.`、`_`、`~`、`+`、`/`、`-`，末尾可带 `=`；不要包含空白。

编辑 `config.json`：替换或删除示例中的占位节点后才能启动。只想先验证 MCP 接入时，可将整个文件改为下面的空节点目录；这仍需要 Token：

```json
{"groups": []}
```

启动服务：

```powershell
uv run --locked ssh-mcp-server --config .\config.json
```

默认地址为 `http://127.0.0.1:8765/mcp`；保持窗口运行，按 Ctrl+C 停止。启动和节点查询不会主动连接 SSH 目标。配置、凭据或 Token 变更后需重启服务。

## 修改配置

`config.example.json` 是结构示例，不是可直接使用的目标：主机、账号、密码都是占位值，`./secrets/EXAMPLE_KEY` 也不存在。替换或删除相关节点及其继承的默认配置；保留不存在的私钥路径会导致启动失败。实际试用需要可访问的 SSH 主机和有效凭据。

例如，可将 `config.json` 替换为一个密码认证节点（主机和账号必须替换）：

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

在 `.env` 中将 `EXAMPLE_NODE_PASSWORD` 替换为该节点的真实 SSH 密码，Token 与节点密码是不同的秘密。原示例也通过 `.env` 中的 `EXAMPLE_KEY_PASSPHRASE` 引用私钥口令，并包含一个直接写在 JSON 中的占位密码；请替换或删除这些示例值，避免将真实秘密写进受版本控制的文件。使用私钥时，`private_key` 必须指向可读取的真实私钥，若加密则需提供对应 `passphrase`。相对私钥路径以配置文件所在目录为基准。

按实际目标选择 `encoding`；`os_type` 只是元数据，不选择远端 shell。配置采用 UTF-8 JSON，字段严格校验；节点名称须全局唯一。进程环境变量优先于 `.env`，即使进程中的值为空也会覆盖文件中的值。

### 全局配置参考

JSON 根对象必须包含 `groups`，其他节可省略并使用以下默认值；不接受未知字段或显式 `null` 节。配置文件须为无 BOM 的 UTF-8 JSON。

| 节 | 字段及默认值 | 说明 |
| --- | --- | --- |
| `http` | `host: "127.0.0.1"`、`port: 8765`、`allowed_origins: []` | 监听地址、端口和允许的 Origin |
| `state` | `known_hosts: "./runtime/known_hosts"` | TOFU 主机公钥状态路径 |
| `limits` | `connect_timeout_s: 15`、`command_timeout_s: 60`、`transfer_timeout_s: 300` | 连接、命令和传输时限，单位秒 |
| `limits` | `idle_connection_s: 300`、`shutdown_grace_s: 5` | 空闲连接时间和关停宽限，单位秒 |
| `limits` | `max_output_bytes: 1048576`、`max_concurrent_operations: 16`、`max_operations_per_node: 4` | 命令输出总字节上限、全局和单节点并发上限 |
| `filter` | `mode: "blacklist"`、`blacklist: []`、`whitelist: []` | 命令正则策略 |
| `logging` | `destination: "file"`、`path: "./runtime/operations.jsonl"`、`max_bytes: 10485760`、`backup_count: 5`、`redact_patterns: []` | 审计目的地、文件路径、轮转字节数、备份数和脱敏正则 |

端口为 1 至 65535 的整数；时间限制须为有限正数，并发数、输出上限及日志轮转大小须为正整数，备份数为非负整数。`allowed_origins` 每项为无通配符的绝对 HTTP(S) Origin，不含路径、末尾斜线、查询或片段；请求 Origin 必须与其中一项原串精确相等。默认空列表拒绝带 Origin 的请求，不发送 Origin 的客户端可使用；不提供 CORS 预检支持。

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

在 `.env` 中设置实际的 `EXAMPLE_KEY_PASSPHRASE`。密码和口令的秘密对象必须恰好选择一种来源：`{"env":"EXAMPLE_NODE_PASSWORD"}` 从环境读取，或 `{"value":"YOUR_LOCAL_SECRET"}` 使用配置中的字面值；不要将实际秘密提交到仓库。引用变量必须存在且非空，即使该声明被节点覆盖也须有效。服务 Token 只能来自环境或 `.env`，不能写入 JSON。私钥在启动时读取并验证，不会交互询问口令。

### 路径和命令策略

`--config` 默认 `./config.json`，`--env-file` 默认 `./.env`，两者的相对路径均相对于**启动时的工作目录**，不会向父目录搜索。默认 `.env` 缺失时可只使用进程环境；显式指定的环境文件缺失会报错。`private_key`、`state.known_hosts` 和 `logging.path` 的相对路径则以 JSON 配置文件所在目录为基准。状态目录必须可创建和写入，包含 file 的模式还要求日志目录可写；默认运行状态保存在配置目录下的 `runtime/`。

`filter` 的 `mode` 为 `blacklist` 或 `whitelist`。黑名单用正则 `search` 匹配完整命令中的任意位置，命中即拒绝；白名单用 `fullmatch` 匹配整个命令，至少命中一条才允许。空黑名单允许所有命令，空白名单拒绝所有命令。两组表达式都会在启动时检查，示例为配置根对象中的一个节：

```json
"filter": {"mode": "whitelist", "blacklist": [], "whitelist": ["pwd", "whoami"]}
```

这段示例只允许完整命令 `pwd` 或 `whoami`，不是安全沙箱；实际规则必须适配远端 shell 和自身安全策略。

## 接入 MCP

在 MCP 客户端中选择 Streamable HTTP，配置 URL `http://127.0.0.1:8765/mcp` 和请求头 `Authorization: Bearer <服务Token>`。客户端需在每次请求携带 Token；此 Token 可访问全部已配置节点，请只提供给可信客户端。

也可在另一个 PowerShell 窗口运行仓库示例。该示例从**当前进程环境**读取 Token，不会读取服务的 `.env`，请输入与服务相同的值：

```powershell
$env:SSH_MCP_BEARER_TOKEN = Read-Host 'Service token'
uv run --locked python examples/http_client.py
```

示例只读发现全部节点，省略筛选参数，不会自动执行命令或传输；空目录会返回空列表。服务地址已修改时，可在运行示例前设置 `$env:SSH_MCP_URL`。

官方 SDK 的以下两种调用等价，均按配置中的组顺序、再按组内节点顺序返回全部公开节点：

```python
result = await session.call_tool("list_nodes")       # 请求中省略 arguments
result = await session.call_tool("list_nodes", {})   # 显式空筛选对象
```

发现全部无需预先知道组名，也无需传入 `all`、`*`、空字符串或手工枚举组。先检查 `result.structuredContent["ok"]`，再从 `result.structuredContent["data"]["nodes"]` 中选取返回的 `name`，将该名称用于后续操作；空列表时不要凭空构造目标。发现成功不表示已验证 SSH 连通性。

## 工具试用

通过 MCP 客户端先调用 `list_nodes` 发现节点并检查成功信封，再选用 `data.nodes` 返回的 `name` 替换下例中的 `my-node`，不要使用主机地址或组名代替节点名。路径须按自己的环境调整。命令示例适用于 POSIX shell，实际命令须适配目标默认 shell，且应先在授权的测试目标上试用。

| 工具 | 参数示例 | 作用 |
| --- | --- | --- |
| `list_nodes` | 无参数或 `{}` | 按配置顺序查询全部公开节点；可按 `name`、`group`、`tags` 筛选 |
| `execute_command` | `{"name":"my-node","command":"pwd"}` | 在远端同步执行命令 |
| `upload` | `{"name":"my-node","local_path":"C:\\transfer\\test.txt","remote_path":"/tmp/test.txt"}` | 上传本地文件 |
| `download` | `{"name":"my-node","local_path":"C:\\transfer\\download.txt","remote_path":"/tmp/test.txt"}` | 下载远端文件 |

传输的 `local_path` 是**服务所在 Windows 主机**上的驱动器或 UNC 绝对路径，不是客户端机器的路径。`remote_path` 由远端解释；单文件路径为目标文件的完整路径。可选 `protocol` 为 `sftp`（默认）或 `scp`；传目录须设置 `recursive: true`，覆盖已有文件须显式设置 `overwrite: true`。上传下载依赖远端服务能力，SCP 还需要 SFTP 提供目录和提交元数据。

### list_nodes 发现契约

- 省略全部筛选（无参数或 `{}`）返回**全部** PublicNode；`name`、`group` 精确匹配且区分大小写，不做子串匹配。不同筛选按 **AND** 组合；`tags` 中所有标签必须精确匹配（**ALL**），也区分大小写。`tags: []` 不限制标签，但不移除其他筛选。
- `name="all"`、`name="*"`、`group="all"`、`group="*"` 都是普通字面值，只匹配实际配置的确切名称，不是通配符，也不代表全部。例如 `{"name":"alpha","group":"Z组","tags":["ops","linux"]}` 要同时满足三个条件。
- 合法但未知的 name/group/tag、AND 交集为空、或空目录，均成功返回 `nodes: []`，不是错误。空字符串和首尾空白非法；显式 `null`、错误类型、未知参数（包括 `all: true/false`）及连接覆盖字段仍返回 `INVALID_ARGUMENT`。**省略筛选不等于 `name=""`。**
- 查询中的未知名称返回成功空列表，但 `execute_command`、`upload`、`download` 指向未知节点名时返回 `NODE_NOT_FOUND`（`ok=false`、`isError=true`）。
- 每个 PublicNode 只有 `name`、`group`、`tags`（数组）、`description`，以及设置时才存在的 `os_type`（`linux` 或 `windows`）；没有 OS 时该字段省略。不会返回 host、port、username、password、private_key、passphrase、private_key_bytes、encoding 或内部 ResolvedNode。管理员仍应保证公开 tags/description 等元数据本身不含秘密，不应依赖自动脱敏。
- 结果保持配置顺序，不分页、无默认节点数上限、不静默裁剪；`limits.max_output_bytes` 只限制命令输出，不限制节点发现。较大目录由客户端完整读取后按需处理；这不承诺任意规模响应容量、客户端 UI 展示长度或模型上下文窗口，受限客户端须另行评估。
- group 只是节点公开元数据，不提供独立组目录，也不枚举空组。

工具返回统一信封，例如：

```json
{"ok":true,"operation_id":"00000000-0000-0000-0000-000000000001","data":{"nodes":[]},"error":null,"audit_warning":false}
```

`ok` 表示操作是否成功，`data` 是结果或空值，失败时 `error` 包含 `code` 和 `message`；`audit_warning` 独立表示完成审计失败。命令结果含 `stdout`、`stderr`、`exit_code`、`timed_out`、`output_limited` 等；非零或缺失退出码、超时和输出超限均为失败，超时或超限可能返回部分输出。时限包括排队和连接；不自动重试已发送的命令。

远端路径使用正斜杠，不支持反斜杠；SCP 路径还限制 shell 元字符。目录传输的目标路径是精确目录根，启用 `recursive` 后保留空目录；覆盖只替换普通文件，目录合并，不转换冲突类型。源链接可能被跳过，目标链接被拒绝，远端 Windows reparse 类型不一定都能识别。失败时可能已经提交部分文件，检查结果中的 `partial` 和计数。

### 首次试用验证

1. 按快速开始使用空 `groups` 启动，在另一个窗口运行上面的示例客户端，确认 `ok` 为 `true` 且 `data.nodes` 为空。
2. 停止服务，配置真实节点及凭据后重启。用 MCP 客户端无参数或 `{}` 调用 `list_nodes`，检查 `ok=true`，从 `data.nodes` 选择一个返回的 `name` 替换下例的 `my-node`；空列表时先检查配置，不执行操作。此时仍未验证 SSH 连接。
3. 在授权的测试目标调用 `execute_command`，例如 `{"name":"my-node","command":"pwd"}`，确认 `ok`、退出码和输出；Windows 或其他 shell 请改用其无害命令。
4. 在服务主机上创建独立的临时目录和测试文件，生成可直接用于 MCP 客户端的参数。将 `$remote` 的 `/tmp` 替换成目标上已存在、可写且授权的测试目录，远端路径映射须按目标确认：

```powershell
$trial = Join-Path $env:TEMP ("ssh-mcp-trial-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $trial | Out-Null
$source = Join-Path $trial 'source.txt'
$download = Join-Path $trial 'download.txt'
Set-Content -Path $source -Value 'ssh mcp transfer test' -Encoding utf8
$remote = '/tmp/ssh-mcp-trial-' + [guid]::NewGuid().ToString('N') + '.txt'
@{name='my-node'; local_path=$source; remote_path=$remote} | ConvertTo-Json -Compress
@{name='my-node'; local_path=$download; remote_path=$remote} | ConvertTo-Json -Compress
```

5. 分别将输出的第一、第二个 JSON 作为 `upload`、`download` 参数，确认两次 `ok` 为 `true`。接着比较哈希，两行 `Hash` 应一致：

```powershell
Get-FileHash -Algorithm SHA256 $source, $download | Format-Table Path, Hash
```

完成后删除本地临时目录和远端测试文件；仅清理本次创建且已确认的路径。若 MCP 客户端和服务不在同一台机器，以上 PowerShell 操作必须在服务主机执行。

## 审计目的地与运行

在 JSON 中配置 `logging.destination`，重启后生效；没有 CLI 覆盖开关。旧配置、省略 logging 或空对象均保持 `file`。字段只接受区分大小写的 `file`、`console`、`both`，其他值和 null 会被拒绝。

| destination | 行为 |
| --- | --- |
| `file`（默认） | UTF-8 JSON Lines 写入 `logging.path`，沿用按字节轮转；不依赖 stdout |
| `console` | 每个 JSON Lines 事件写入 stdout 并立即 flush；不检查或创建审计文件、目录和轮转备份 |
| `both` | 同一份安全事件依次写入 file→console，全部成功才接受该记录；不静默降级 |

示例节：`"logging": {"destination":"console"}`。console 下 path/max_bytes/backup_count 仍严格校验，但不检查未使用文件的可写性；`state.known_hosts` 和独占锁仍是独立必需资源，仍可能创建状态目录和锁文件。轮转仅用于 file/both，单条超大事件整体写入，`backup_count: 0` 不保留备份。

审计 stdout 只含固定的 `service_started`、操作 `started`/`finished`、`http_auth_rejected`/`http_origin_rejected` 事件；运行诊断走 stderr，第三方日志仅保留固定安全提示。不要合并 `2>&1`，否则不再是纯审计 JSONL。命令 stdout/stderr 和文件内容不进入审计。各目的地共用字段白名单、启动期已知 Token/密码/passphrase/私钥路径和 UTF-8 私钥文本及正文行脱敏，以及 `redact_patterns`；无法识别任意未知秘密片段或编码、转义等变形，公开节点元数据仍应由管理员保证安全。

建议使用 UTF-8 终端和 UTF-8 重定向。PowerShell 启动示例（先在配置选择 console/both）：

```powershell
$env:PYTHONIOENCODING = 'utf-8:strict'
$env:PYTHONUTF8 = '1'
uv run --locked ssh-mcp-server --config .\config.json 1> .\audit-output.jsonl 2> .\service-diagnostics.log
```

Linux 已具备项目环境时可用 `PYTHONIOENCODING=utf-8:strict PYTHONUTF8=1 uv run --locked ssh-mcp-server --config ./config.json >audit-output.jsonl 2>service-diagnostics.log`。Windows 原生控制台的 Unicode IO 与重定向编码是不同路径；平台实测范围见 [兼容性记录](docs/compatibility.md)。不要求 `-u`：产品逐行主动 flush。对流声明的 encoding 始终严格预检，即使 errors=replace/ignore 也不容许已知不可表示字符被替换。ASCII 启动事件成功后，首次中文/emoji 事件仍可能失败并熔断，须正确配置编码。

`service_started` 在所有选中端成功后才开始 HTTP 监听；操作 `started` 成功后才执行。started 失败返回 `AUDIT_UNAVAILABLE`，finished 失败保留真实成功/失败、输出和 partial 数据并设置 `audit_warning=true`；后续新工具调用拒绝，修复目的地后重启，不自动重放操作。安全拒绝日志故障仍返回原 401/403。stderr 关闭或写入失败不会覆盖业务结果或启动退出码。

both 不提供跨介质原子提交：文件可能已有完整行而控制台没有、只有部分行，或 flush 报错时实际上已送达整行；文件短写也可能留下半行而 console 未尝试。不会回滚、补写或重试该事件。控制台实际 write/flush 故障后，因尾部无法修复，在途 finished 也不再向任一端追加；仅预检编码失败或可恢复文件故障时，已入场操作的 finished 可尽力投递全部选中端，成功也不恢复门禁。

成功仅表示所选接口报告完整 write、flush（文件还完成 close），不等于 fsync、断电持久化、用户看见、下游已读取/解析/持久化或采集器无丢失；没有端到端 ACK。一个进程共享串行 sink 保证完整行及双端成功事件顺序，不保证多独立进程共享输出时不交错。stdout 为借用流，服务不会关闭、重配或接管其 fd。

关停顺序为停止新业务→结算在途操作/finished→SSH→审计→状态锁。取消和关闭等待已开始同步 write/flush 的真实结果；`shutdown_grace_s` 是操作等待/取消预算，不能强制终止线程中的系统 I/O。有限慢写释放后会收敛，永久不消费的满管道或永久设备 I/O 挂起可能无限拖住退出，需要外部进程管理器终止，末条记录可能不完整。宿主关闭终端若由 OS 直接终止进程，也无法返回 audit_warning。

## 常见问题与安全

- 启动失败：检查 Token、JSON 格式、示例占位值、私钥路径及口令。所有声明的秘密引用都必须存在且非空。
- HTTP 401：检查客户端 Bearer Token 是否与服务一致；缺失或格式错误也会被拒绝。
- HTTP 403：检查请求的 `Origin` 是否与 `http.allowed_origins` 中某项精确一致；默认空列表拒绝带 Origin 的请求。
- SSH 认证失败：核验目标地址、账号和凭据；网关不使用 SSH agent 或用户默认私钥。
- 文件传输失败：检查远端 SFTP/SCP 能力、路径和权限；默认不覆盖目标文件，链接及路径类型冲突也会被拒绝。
- 默认使用 TOFU 主机密钥信任，首次连接有中间人风险。`runtime/known_hosts` 是本项目的 JSON 状态，不是 OpenSSH known_hosts 文件，不能直接共用；服务对该状态持独占锁，第二实例不能共享它。换钥时先停服、独立核验目标身份并备份状态，删除对应端点的 pin 后重启；不要删除锁文件强行解锁。
- 操作审计默认写入轮转 JSONL `runtime/operations.jsonl`。完成审计失败会设置 `audit_warning` 并熔断新工具调用；修复日志存储后重启，不自动重放操作。命令输出可能包含敏感信息；命令过滤是管理策略，不是安全沙箱。超时或关闭连接不保证远端进程已终止，传输失败也可能留下部分结果。
- `.gitignore` 已覆盖 `.env`、`config.json`、`runtime/`、`secrets/` 等本地文件，但不会移除已跟踪的秘密；自定义路径需自行保护。

本地自动测试使用隔离 SSH 服务，不代表所有 Linux 或 Windows SSH 目标已实测。目标默认 shell、编码、路径映射及 SFTP/SCP 能力仍需在真实目标上验证，详见 [兼容性记录](docs/compatibility.md)。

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

仓库还提供 wheel 和 sdist 的隔离产物验证脚本，要求 Windows、Python 3.14，输出目录必须位于源码树外；构建及安装可能访问包索引：

```powershell
uv run --locked python scripts/verify_artifacts.py --wheel .\dist\ssh_mcp_server-0.1.0-py3-none-any.whl --sdist .\dist\ssh_mcp_server-0.1.0.tar.gz --output-dir (Join-Path $env:TEMP 'ssh-mcp-artifacts')
```

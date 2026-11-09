# ssh-mcp-server 0.1.0

为同机 AI Agent 提供带 Bearer 认证的 HTTP MCP 网关。当前提供 `list_nodes`、同步 `execute_command`、`upload`、`download`、轮转 JSONL 操作日志、SSH 共享会话和 TOFU 主机密钥存储。启动及目录查询不会主动连接 SSH 目标。

## Windows 环境与运行

需要 uv、Python 3.14 和项目 `.venv`。在仓库目录使用 PowerShell 7：

```powershell
uv sync --locked --python 3.14
uv run --locked ssh-mcp-server --help
uv run --locked ssh-mcp-server --version
Copy-Item .\config.example.json .\config.json
Copy-Item .\.env.example .\.env
# 在本地编辑 config.json 和 .env，替换全部占位信息。
uv run --locked ssh-mcp-server --config .\config.json
```

示例中的域名、用户、密码和环境值均为占位。`./secrets/EXAMPLE_KEY` 也是占位路径；未替换成有效私钥时启动失败是预期行为。仓库不附带可用私钥。可先使用空目录配置 `{"groups":[]}` 验证 MCP 接入；仍必须提供服务 Token。

默认监听 `http://127.0.0.1:8765/mcp`，配置成功后持续运行，Ctrl+C 停止。入口保持 `ssh-mcp-server = "ssh_mcp_server:main"`，版本为 `0.1.0`；`--help` 和 `--version` 不读取配置或秘密。服务以单进程、单 worker 运行，不启用 reload。配置、凭据和 Token 变化需要重启。

独立安装 wheel（无需仓库或源码 .venv；将路径替换为实际 wheel）：

```powershell
uv venv --python 3.14 .\ssh-mcp-env
uv pip install --python .\ssh-mcp-env\Scripts\python.exe C:\path\ssh_mcp_server-0.1.0-py3-none-any.whl
.\ssh-mcp-env\Scripts\ssh-mcp-server.exe --version
.\ssh-mcp-env\Scripts\ssh-mcp-server.exe --config .\config.json --env-file .\.env
```

安装 sdist 时需要可用的构建后端依赖和构建环境。配置示例中的 `gbk` 仅为示例，`encoding` 必须按实际目标输出选择；`os_type` 仅是元数据，不选择 shell。

## MCP 接入与认证

客户端选择 Streamable HTTP，URL 为 `http://127.0.0.1:8765/mcp`，每个请求发送 `Authorization: Bearer <服务Token>`。一个 Token 可访问全部配置节点。初始化、通知、工具列表、工具调用、ping、GET/SSE、DELETE 和重连请求均重新鉴权，session ID 不替代 Token；缺失、格式错误、不匹配或重复 Authorization 统一返回 401。Token 只能使用 ASCII 字母、数字、`.`、`_`、`~`、`+`、`/`、`-`，并可带尾部 `=`；空白和 Unicode 非法，监听前拒绝，不会自动 trim。

Origin 缺省允许；存在时必须与 `http.allowed_origins` 中某一原串精确相等。空值、`null`、重复 Origin、不同大小写、端口、末尾斜线和逗号列表均不能命中。默认空白名单拒绝任何存在的 Origin。不启用 CORS，不返回 Access-Control-Allow-Origin，不提供匿名 OPTIONS preflight。

仅有精确 `/mcp` 路径；`/mcp/` 不重定向。POST、GET、DELETE 使用官方 SDK，其他方法认证后返回 405。无额外文件传输 HTTP 端点、旧 `/sse` 或 `/messages`、stdio 桥接和节点增删改工具。没有事件重放存储；认证通过的 `Last-Event-ID` GET 返回固定 400，普通 GET/SSE 可使用。

以下为使用已安装官方 SDK 的客户端示例，Token 从本地进程环境取得，不在代码中写入实际值：

```python
import asyncio
import os
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

async def main():
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + os.environ["SSH_MCP_BEARER_TOKEN"]},
        trust_env=False,
    ) as http:
        async with streamable_http_client(
            "http://127.0.0.1:8765/mcp", http_client=http,
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("list_nodes", {"tags": ["production"]})
                print(result.structuredContent)

asyncio.run(main())
```

仓库内也可执行 `uv run --locked python examples/http_client.py`；事先在当前进程设置 `SSH_MCP_BEARER_TOKEN`，可选设置 `SSH_MCP_URL`。示例默认只调用 `list_nodes`，不会执行命令或传输文件。

四工具的 `arguments` JSON 示例，须替换节点与路径；目标命令必须适配管理员确认的默认 shell：

| 工具 | 必填 | 可选 |
| --- | --- | --- |
| list_nodes | 无 | name、group、tags |
| execute_command | name、command | 无 |
| upload、download | name、local_path、remote_path | protocol、recursive、overwrite |

```json
{"name":"example-key-node","group":"example-linux","tags":["example","linux"]}
```

```json
{"name":"example-key-node","command":"printf 'one\\n'\nprintf 'two\\n'"}
```

```json
{"name":"example-key-node","local_path":"C:\\transfer\\source","remote_path":"/test/source","protocol":"sftp","recursive":true,"overwrite":false}
```

```json
{"name":"example-key-node","local_path":"C:\\transfer\\download","remote_path":"/test/source","protocol":"scp","recursive":true,"overwrite":false}
```

以上依次为 list_nodes、execute_command、upload、download 的参数，最后两项的本地路径均属于服务主机。示例命令是 POSIX shell 语法，不保证适用于其他默认 shell。

## list_nodes

仅接受可省略的 `name`、`group`、`tags`。name/group 区分大小写且精确匹配，多个 tags 按 ALL 匹配，各条件按 AND 组合；`tags: []` 表示无标签约束，重复查询标签幂等。不排序，保留配置顺序；无匹配和空目录均成功返回空列表。显式 null、空名称、首尾空白、错误类型和额外字段均拒绝，不能通过参数覆盖 host/port/username/凭据，也没有 os_type 筛选或分页。

公开节点仅含 name、group、tags、description、可选 os_type（未配置则省略），不序列化内部连接配置。所有工具结果使用统一信封：

```json
{"ok":true,"operation_id":"00000000-0000-0000-0000-000000000001","data":{"nodes":[]},"error":null,"audit_warning":false}
```

失败时 `ok=false`，`error` 为固定 `code`、`message`，`data` 可为 null；`audit_warning` 独立表达完成审计失败。MCP text content 和 structuredContent 是同一个信封。网关生成的错误不会返回底层异常、连接信息或原始输入。公开元数据由管理员主动填写，不应在 name/tags/description 中写入连接凭据；公开投影不会猜测并删除管理员主动公开的文本。

## execute_command

接受且只接受节点 `name` 和非空字符串 `command`。命令原串通过 SSH exec 交给目标默认 shell，不修改空白、多行、管道、重定向或分号；不分配 PTY，stdin 立即 EOF。空字符串被拒绝。规则是管理策略，不是 shell 安全沙箱。

返回 `stdout`、`stderr`、`exit_code`、`duration_ms`、`timed_out`、`output_limited` 和始终为 true 的 `remote_process_may_continue`。两个输出流并行读取，按合计原始字节限制保留，恰好等于上限仍成功；截断的字符以替换字符显示。目标真实输出原样返回，可能包含敏感信息。非零退出、缺失状态、超时及超限均为失败；超时或超限可带部分输出。总时限包含排队、连接与执行，已发送命令不会自动重试。
配置 `utf-16` 或 `utf-32` 时，输出流缺少完整 BOM 则不猜测字节序，该流每个保留字节显示为一个替换字符；有 BOM 的流正常增量解码，截断或非法字符以替换字符表示。

关闭通道或发送终止请求不证明远端进程已经终止；不提供后台任务、查询或停止工具。网关错误使用固定消息，审计不保存输出，脱敏仅作用于日志副本。真实目标验证状态见 [兼容性记录](docs/compatibility.md)。
取消或超限时关闭命令通道；读取任务在清理预算耗尽后仍未退出时，连接代际会被 abort 并等待读取任务收敛，关停也等待已登记的操作。对完全不响应取消且不随连接关闭结束的任意协程或系统调用，不能保证硬实时结束。

## upload 与 download

两工具均接受 `name`、`local_path`、`remote_path`，可选 `protocol`（默认 `sftp`，也可选 `scp`）、`recursive` 和 `overwrite`（均默认 false）。`local_path` 是服务进程所在机器的 Windows 驱动器或 UNC 绝对路径，不是 MCP 客户端机器的路径；远端路径由服务器解释。单文件目标为精确文件名，目录目标为精确目录根，目录须显式设置 `recursive=true`，保留空目录。

默认拒绝覆盖文件；`overwrite=true` 只替换普通文件，目录合并但不转换冲突类型。两协议、两方向都先逐级检查源父目录，再创建目标目录或暂存文件、探测 SCP 或发送 payload。本地源父级为 symlink、junction 或其他 reparse，或远端源父级为 symlink 时，返回 `PATH_TYPE_CONFLICT`；父级不存在返回 `PATH_NOT_FOUND`。父级拒绝不计入 skipped_links。检查保留输入中的 `..` 访问证据，不能通过 `linked/../file` 绕过；递归项和提交前继续复查，但不保证消除其他进程修改路径带来的 TOCTOU。

源叶项自身为链接或本地 Windows reparse 时仍跳过并计数，目标链接或 reparse 拒绝；远端 SFTP v3 无法识别所有 Windows reparse 类型，不保证跳过或拒绝所有远端 reparse。完成文件与新建目录不会在后续失败时回滚。结果和审计包含文件、字节、创建目录、跳过链接及 partial，不包含文件内容。确认提交的文件/字节数是已完成量的下界；失败时 `partial=true` 既可表示已知部分完成，也可表示提交或清理无法确认，即使文件/字节数均为 0。`partial=false` 也不证明远端进程已经终止。

远端路径使用正斜杠；SFTP 路径包含反斜杠时在传输前返回 `INVALID_ARGUMENT`，SCP 返回 `SCP_PATH_UNSUPPORTED`，以避免绕过父目录检查。SCP 内容使用原生 SCP，目录和提交元数据需要 SSH 连接提供 SFTP；缺少协议返回 `PROTOCOL_UNAVAILABLE`，不会回退。明确拒绝 SFTP 子系统且连接仍健康时保留原共享连接代际，并行及后续命令可继续使用；协商半开、超时或连接损坏时退役对应旧代际，后续调用按需建连，不重放已发送操作。

SCP 探测、上传和下载都持有尚未返回的进程打开任务。打开期间取消或超时会退役其连接代际、观察打开任务和迟到返回的进程并等待关闭；同一旧代际上的在途命令可能因此失败。失败收尾只删除本次确认排他创建的暂存项；旧连接已退役时，先归还旧租约，再通过正常信任与并发额度取得至多一次新租约，仅执行 SFTP 元数据清理。不会重发 payload 或提交；停止服务、清理重连失败或删除确认丢失时保留 partial 不确定边界。关闭 SSH 或发送终止请求不能证明任意真实目标系统中的进程已被杀。

本地文件检查、打开、目录分批遍历、读写、关闭和发布均通过受拥有的 worker 异步等待。总 deadline 包含排队和连接，并作为停止新业务动作的时点；已启动系统调用必须先结束，接管句柄或已完成发布的计数，再关闭和删除暂存项；完成收尾后才释放锁/租约及写 finished。取消、超时响应和关停因此可能晚于 deadline；等待期间事件循环和并行命令仍可推进。不会弃置后台文件 I/O，也不保证永久卡死的内核调用能结束。

为避免默认 shell 歧义，SCP 路径仅接受字母、数字、中文等字母数字、空格及 `/._-:`，不支持反斜杠和 shell 元字符；不支持的路径返回 `SCP_PATH_UNSUPPORTED`。Windows 目标默认 shell、SCP 中文与空格路径及 SFTP 路径映射尚需真实目标核验；隔离 SSH 测试不代表实机兼容。默认无覆盖发布依赖目标 SFTP 无覆盖 rename 或本地硬链接能力，能力不足会失败。

## 配置结构与严格校验

配置必须是无 BOM 的 UTF-8 JSON 对象，根字段仅允许 `http`、`state`、`limits`、`filter`、`logging`、`groups`。`groups` 必填，其余节可省略使用默认；任何节显式 null 均非法。空 groups 或组内空 nodes 合法，服务 Token 仍必需。

所有层严格校验，禁止未知字段、隐式类型转换、重复 JSON 键（包括嵌套）、NaN/Infinity 和浮点溢出。整数不接受 bool、字符串或 `22.0`。被覆盖的 defaults 仍须有效，所有声明的秘密引用也必须存在且非空。

| 全局节 | 支持字段与默认值 |
| --- | --- |
| `http` | `host="127.0.0.1"`，`port=8765`（整数 1..65535），`allowed_origins=[]` |
| `state` | `known_hosts="./runtime/known_hosts"`，服务独占的版本化 JSON 主机公钥状态 |
| `limits` | `connect_timeout_s=15`、`command_timeout_s=60`、`transfer_timeout_s=300`、`idle_connection_s=300`、`shutdown_grace_s=5`（有限且 >0）；`max_output_bytes=1048576`、`max_concurrent_operations=16`、`max_operations_per_node=4`（严格正整数） |
| `filter` | `mode="blacklist"`（仅 blacklist/whitelist），`blacklist=[]`、`whitelist=[]` |
| `logging` | `path="./runtime/operations.jsonl"`，`max_bytes=10485760`（严格正整数），`backup_count=5`（严格非负整数），`redact_patterns=[]` |

allowed_origins 每项必须是无通配符的绝对 HTTP(S) Origin：有 scheme 和 host，可带有效 port，无用户名/密码、path（包括末尾 `/`）、query 或 fragment，不接受 `null`。原串保存。

blacklist、whitelist 和 redact_patterns 均在启动时编译检查，即使当前 mode 未使用；合法空表达式和空列表可用，不附加 flags。黑名单对整个原始命令使用 search，任一匹配即拒绝；白名单使用 fullmatch，至少一条匹配才允许。空黑名单放行，空白名单拒绝全部。

每个 Group 仅有 name、可省略的 defaults 和必填数组 nodes，不允许嵌套组。defaults 不接受 name/nodes/defaults。每个 Node 必须有 name，所属组由容器提供，不接受节点 group 字段。

| defaults / Node 可继承字段 | 内建默认与约束 |
| --- | --- |
| host、username | 无默认；最终必须非空且非全空白 |
| port | 22，严格整数 1..65535 |
| password、passphrase | null；SecretSpec 对象 |
| private_key | null；非空私钥路径 |
| tags | []；字符串数组，单个显式列表内不重复 |
| description | 空字符串 |
| os_type | null；linux/windows/null |
| encoding | utf-8；有效 Python bytes→str 文本编码，非文本 codec 拒绝 |

组名、节点名、tag 长度 1..128，首尾无空白，区分大小写，允许中文，不 trim。组名唯一，节点名跨组全局唯一；不同名称使用同一连接端点合法。

继承顺序为“内建默认 → 本组 defaults → 节点显式字段”，defaults 不跨组。省略字段继承，显式字段整体替换；列表不拼接，SecretSpec 不深合并。tags=[] 清空标签，description="" 清空描述。仅 password/private_key/passphrase/os_type 接受显式 null 清除继承。最终节点至少有 password/private_key 之一，可以同时有；passphrase 必须有 private_key。清除继承私钥以改用密码时，也需清除 passphrase。

## 秘密、环境和路径

password/passphrase 使用 `{"value":"REPLACE_ME_LOCAL_SECRET"}` 或 `{"env":"EXAMPLE_NODE_PASSWORD"}`，恰好一个来源，不可直接写字符串、空值或两者同现。value 原样保存；env 名首尾无空白、无 NUL 或等号，引用缺失或空字符串失败。只展开一次。

服务 Token 仅来自 `SSH_MCP_BEARER_TOKEN` 环境或选定 `.env`，禁止写入 JSON。`.env` 先加载，进程环境覆盖；进程空值也覆盖，不回退。Windows 环境名不区分大小写，秘密值不改变。不修改 os.environ，禁用 `${NAME}` 插值。坏行、裸变量行、非法 UTF-8 或读取失败拒绝启动，重复赋值以后者为准。

`--config` 默认 `./config.json`，`--env-file` 默认 `./.env`，均独立相对启动 cwd，不向父目录搜索。默认 .env 缺失可忽略，显式指定则缺失失败；配置缺失总是失败。private_key、state.known_hosts、logging.path 的相对路径锚定配置文件所在目录。支持中文/空格、完整 Windows/UNC 绝对路径；禁止驱动器相对 `C:key` 和当前驱动器根路径 `\key`，不展开 ~、环境或通配符。

私钥必须是可读普通文件并能使用最终 passphrase 离线导入，不交互询问。AsyncSSH bcrypt extra 用于加密 OpenSSH 私钥。启动验证同一份 bytes 并冻结，源文件变化不刷新；不证明目标可达或认证成功。

## SSH 会话与主机密钥

会话只使用配置快照中的密码或已导入私钥；同时配置时先尝试公钥，拒绝后才尝试已配置密码。不会读取用户 SSH config、默认私钥、相邻证书或 SSH agent，也不启用 keyboard-interactive、GSS 或 hostbased 认证。none/trivial 认证会被拒绝。私钥源文件在配置加载后被替换或删除，不改变本次服务持有的凭据。

每个节点共享一条连接，并发首次请求合并为一次建连。每个操作取得独立租约，按节点再按全局取得额度；排队、端点协调、握手、认证及保存均计入原操作截止时间。取消某个等待者不影响其他等待者；最后一个等待者退出后关闭无人使用的半连接。最后一个租约归还后才开始计算空闲时间，断开后只由后续调用重建连接，不重放操作。

首次信任来自真实 SSH 握手：验证交换签名、显式凭据认证成功、原子保存主机公钥后才可租用连接。信任按规范化的配置 host 与 port 共享；不同节点名和 username 不隔离信任，同端点别名不能绕过换钥拒绝。同算法或不同算法的主机密钥变化均返回 `HOST_KEY_CHANGED`，不会自动接受新 key。DNS 名与其解析 IP 分别作为配置端点处理。

`state.known_hosts` 是本服务的 UTF-8 JSON（`version: 1`、`pins` 数组；每项仅有 `host`、`port`、`public_key`），不是 OpenSSH known_hosts 文件。不记录用户名、密码、私钥或口令。缺失或零字节文件代表空信任；损坏、重复或未知字段拒绝启动。新 pin 通过同目录临时文件写入、flush/fsync 后原子替换，保存失败返回 `HOST_KEY_STORE_FAILED` 并关闭该连接。

监听前先持有状态路径旁的永久 `.lock` 文件上的 OS 排他锁，第二实例返回 `HOST_KEY_STATE_LOCKED`；状态无法初始化或与日志/轮转文件冲突返回 `HOST_KEY_STATE_STARTUP_FAILED`。即使节点目录为空也持锁。正常退出按 HTTP/操作 → SSH 会话 → 审计 → 状态锁顺序清理；请勿删除 `.lock` 文件来强行解除占用。运行状态应放在普通本地文件系统，不承诺 NFS/SMB 的锁与替换语义。

主机换钥需要管理员停服，独立核验新主机身份，删除状态中对应端点的记录，再重启进行首次信任。删除全部 pins 意味着所有端点重新首次信任。运行中不支持人工修改、热加载或自动迁移；首次信任仍具有通常的首次连接中间人风险。

## 审计与故障恢复

监听前创建日志目录并写入、flush `service_started`；失败拒绝启动。每次工具调用（包括无效参数和未知工具）有独立 UUID，最多一次 started 和一次 finished 尝试。记录 UTC 时间、节点 name（目录查询为 null）、工具/操作、脱敏输入投影、单调耗时和结果。不记录 HTTP 头/body/session、内部配置、完整 stdout/stderr 或文件内容；安全拒绝仅记录固定分类。

先最长优先字面替换已知服务 Token、已声明密码/passphrase（包括被覆盖的声明），再按配置顺序应用 redact_patterns，对完整匹配替换 `[REDACTED]`。生成标记不再次参与替换。私钥内容靠不进入日志数据流隔离。未知秘密不保证自动识别；正则只影响日志，不改写实际操作输入或未来返回的真实输出。

JSONL 使用 UTF-8，每条恰好一行，正文换行转义。按实际字节数在完整行之间轮转，等于阈值不轮转，单条超大记录完整保留且允许暂时超过阈值。backup_count=N 保留至多 .1…​.N，0 表示轮转时丢弃旧内容。写入及轮转串行，write 必须完整并 flush；没有逐行 fsync，不承诺断电持久性或事务轮转。

started 持久化失败时不执行回调。finished 失败保留实际 ok/data/error 并标注 audit_warning=true，永久熔断新工具调用直至重启；不自动重放副作用。已准入调用继续，尽力写一次自己的 finished。修复存储后需重启新实例；没有热恢复工具。若活动文件存在未换行尾部，先停服保留证据并处理损坏尾行，再启动；不自动补行伪装完整记录。

停止时关闭新操作入口，在统一 shutdown_grace_s 预算内等待，随后取消未完成调用并执行本地清理/完成审计，再关闭 SDK sessions 和审计文件。永久阻塞的底层文件 IO 无法由 Python 强杀，宽限不是任意内核故障的硬实时保证。终端运行日志只保留固定事件，避免 SDK 原始异常泄露；退出恢复原 logger 状态。

退出码：帮助/版本/正常停止为 0，CLI、配置、非法 Token、审计和已分类 HTTP 启动错误为 2，未分类内部错误或异常中断为 1。诊断只包含固定类别及受控配置字段位置，不输出输入值、连接信息、路径或异常链。

常见故障：Token 缺失或错误检查环境及 401；403 检查精确 Origin；配置或私钥错误检查路径与 passphrase；`SSH_AUTH_FAILED` 核验目标凭据；`HOST_KEY_CHANGED` 按上述停服、独立核验和备份后轮换；`PROTOCOL_UNAVAILABLE` 检查子系统和 scp；`TARGET_EXISTS`、`PATH_TYPE_CONFLICT` 检查源/目标父目录、链接与覆盖设置；`AUDIT_UNAVAILABLE` 检查日志路径和权限并停服修复后重启，不重放操作。

## 本地文件保护与验证

.gitignore 覆盖实际配置、.env、secrets、runtime、私钥、日志、缓存和 dist，反向保留示例及 uv.lock。自定义路径请放在忽略目录或自行添加本地忽略；忽略规则不会删除已跟踪秘密。

```powershell
uv lock --check --python 3.14
uv sync --locked --python 3.14
uv run --locked python -m pytest
uv run --locked ssh-mcp-server --version
uv build
uv run --locked python scripts/verify_artifacts.py --wheel .\dist\ssh_mcp_server-0.1.0-py3-none-any.whl --sdist .\dist\ssh_mcp_server-0.1.0.tar.gz --output-dir (Join-Path $env:TEMP 'ssh-mcp-artifacts')
```

产物验证要求 Windows/Python 3.14，输出目录必须位于源码树外，可自行选择；每次创建独立子目录并保存 `result.json`、日志、锁定运行依赖及两个隔离环境。脚本安全解压并重建 sdist，再分别验证入口、版本、安装来源与 loopback HTTP；构建及安装可能访问包索引，不承诺离线或逐字节可重现。平台不适用的 pytest skip 须单独报告。

测试使用临时配置、假凭据、动态生成密钥及 loopback 官方 SDK/SSH 服务，不连接生产节点。SSH 集成测试仅放行 fixture 所有的数值 `127.0.0.1` 临时端口。隔离服务不代表实机兼容，Linux/Windows 目标逐项状态及实机操作见 [兼容性记录](docs/compatibility.md)。

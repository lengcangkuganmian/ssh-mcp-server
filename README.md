# ssh-mcp-server 0.1.0

为同机 AI Agent 提供带 Bearer 认证的 HTTP MCP 网关。当前已实现静态配置、官方 Python MCP SDK Streamable HTTP、唯一工具 `list_nodes` 和轮转 JSONL 操作日志。SSH 会话、命令、SFTP/SCP 和节点维护属于后续任务，当前不会连接 SSH 目标。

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

## list_nodes

仅接受可省略的 `name`、`group`、`tags`。name/group 区分大小写且精确匹配，多个 tags 按 ALL 匹配，各条件按 AND 组合；`tags: []` 表示无标签约束，重复查询标签幂等。不排序，保留配置顺序；无匹配和空目录均成功返回空列表。显式 null、空名称、首尾空白、错误类型和额外字段均拒绝，不能通过参数覆盖 host/port/username/凭据，也没有 os_type 筛选或分页。

公开节点仅含 name、group、tags、description、可选 os_type（未配置则省略），不序列化内部连接配置。所有工具结果使用统一信封：

```json
{"ok":true,"operation_id":"00000000-0000-0000-0000-000000000001","data":{"nodes":[]},"error":null,"audit_warning":false}
```

失败时 `ok=false`，`error` 为固定 `code`、`message`，`data` 可为 null；`audit_warning` 独立表达完成审计失败。MCP text content 和 structuredContent 是同一个信封。网关生成的错误不会返回底层异常、连接信息或原始输入。公开元数据由管理员主动填写，不应在 name/tags/description 中写入连接凭据；公开投影不会猜测并删除管理员主动公开的文本。

## 配置结构与严格校验

配置必须是无 BOM 的 UTF-8 JSON 对象，根字段仅允许 `http`、`state`、`limits`、`filter`、`logging`、`groups`。`groups` 必填，其余节可省略使用默认；任何节显式 null 均非法。空 groups 或组内空 nodes 合法，服务 Token 仍必需。

所有层严格校验，禁止未知字段、隐式类型转换、重复 JSON 键（包括嵌套）、NaN/Infinity 和浮点溢出。整数不接受 bool、字符串或 `22.0`。被覆盖的 defaults 仍须有效，所有声明的秘密引用也必须存在且非空。

| 全局节 | 支持字段与默认值 |
| --- | --- |
| `http` | `host="127.0.0.1"`，`port=8765`（整数 1..65535），`allowed_origins=[]` |
| `state` | `known_hosts="./runtime/known_hosts"`，当前仅解析，尚不创建 |
| `limits` | `connect_timeout_s=15`、`command_timeout_s=60`、`transfer_timeout_s=300`、`idle_connection_s=300`、`shutdown_grace_s=5`（有限且 >0）；`max_output_bytes=1048576`、`max_concurrent_operations=16`、`max_operations_per_node=4`（严格正整数） |
| `filter` | `mode="blacklist"`（仅 blacklist/whitelist），`blacklist=[]`、`whitelist=[]` |
| `logging` | `path="./runtime/operations.jsonl"`，`max_bytes=10485760`（严格正整数），`backup_count=5`（严格非负整数），`redact_patterns=[]` |

allowed_origins 每项必须是无通配符的绝对 HTTP(S) Origin：有 scheme 和 host，可带有效 port，无用户名/密码、path（包括末尾 `/`）、query 或 fragment，不接受 `null`。原串保存。

blacklist、whitelist 和 redact_patterns 均在启动时编译检查，即使当前 mode 未使用；合法空表达式和空列表可用，不附加 flags。当前不执行命令过滤；后续空黑名单放行、空白名单拒绝全部。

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

## 审计与故障恢复

监听前创建日志目录并写入、flush `service_started`；失败拒绝启动。每次工具调用（包括无效参数和未知工具）有独立 UUID，最多一次 started 和一次 finished 尝试。记录 UTC 时间、节点 name（目录查询为 null）、工具/操作、脱敏输入投影、单调耗时和结果。不记录 HTTP 头/body/session、内部配置、完整 stdout/stderr 或文件内容；安全拒绝仅记录固定分类。

先最长优先字面替换已知服务 Token、已声明密码/passphrase（包括被覆盖的声明），再按配置顺序应用 redact_patterns，对完整匹配替换 `[REDACTED]`。生成标记不再次参与替换。私钥内容靠不进入日志数据流隔离。未知秘密不保证自动识别；正则只影响日志，不改写实际操作输入或未来返回的真实输出。

JSONL 使用 UTF-8，每条恰好一行，正文换行转义。按实际字节数在完整行之间轮转，等于阈值不轮转，单条超大记录完整保留且允许暂时超过阈值。backup_count=N 保留至多 .1…​.N，0 表示轮转时丢弃旧内容。写入及轮转串行，write 必须完整并 flush；没有逐行 fsync，不承诺断电持久性或事务轮转。

started 持久化失败时不执行回调。finished 失败保留实际 ok/data/error 并标注 audit_warning=true，永久熔断新工具调用直至重启；不自动重放副作用。已准入调用继续，尽力写一次自己的 finished。修复存储后需重启新实例；没有热恢复工具。若活动文件存在未换行尾部，先停服保留证据并处理损坏尾行，再启动；不自动补行伪装完整记录。

停止时关闭新操作入口，在统一 shutdown_grace_s 预算内等待，随后取消未完成调用并执行本地清理/完成审计，再关闭 SDK sessions 和审计文件。永久阻塞的底层文件 IO 无法由 Python 强杀，宽限不是任意内核故障的硬实时保证。终端运行日志只保留固定事件，避免 SDK 原始异常泄露；退出恢复原 logger 状态。

退出码：帮助/版本/正常停止为 0，CLI、配置、非法 Token、审计和已分类 HTTP 启动错误为 2，未分类内部错误或异常中断为 1。诊断只包含固定类别及受控配置字段位置，不输出输入值、连接信息、路径或异常链。

## 本地文件保护与验证

.gitignore 覆盖实际配置、.env、secrets、runtime、私钥、日志、缓存和 dist，反向保留示例及 uv.lock。自定义路径请放在忽略目录或自行添加本地忽略；忽略规则不会删除已跟踪秘密。

```powershell
uv lock --check --python 3.14
uv sync --locked --python 3.14
uv run --locked python -m pytest
uv run --locked ssh-mcp-server --version
uv build
```

测试使用临时配置、假凭据、生成密钥及 loopback TCP 官方 SDK 客户端，不连接生产节点；全部 AsyncSSH 网络入口保持阻断。核心 HTTP 测试运行生产 app 生命周期，覆盖认证、Origin、严格参数、SDK 错误脱敏、审计 IO 故障和停止资源释放。构建产物为 dist/ 下的 0.1.0 wheel/sdist。Linux/Windows SSH 目标、TOFU、命令、传输兼容和最终四工具综合验证留后续任务，不以当前替身测试冒充实机证据。

# ssh-mcp-server 0.1.0

项目目标是为同机 Windows 上的 AI Agent 提供带 Bearer 认证的 HTTP MCP SSH 网关。当前已实现 TASK-001：命令行、静态配置解析和启动前离线校验。**当前命令验证后退出，尚不能供 Agent 接入。** HTTP MCP、请求认证、目录查询和日志写入由 TASK-002 实现，SSH 连接和操作由后续任务实现。

## Windows 环境与运行

需要 Windows、uv 和 Python 3.14。`.python-version` 固定为 3.14，项目依赖下界保持 `>=3.14`，项目环境为 `.venv`。在仓库目录使用 PowerShell 7：

```powershell
uv sync --locked --python 3.14
.\.venv\Scripts\python.exe --version
uv run --locked ssh-mcp-server --help
uv run --locked ssh-mcp-server --version
Copy-Item .\config.example.json .\config.json
Copy-Item .\.env.example .\.env
# 在本地编辑 config.json 和 .env，替换全部占位信息。
uv run --locked ssh-mcp-server --config .\config.json
```

示例中的域名、用户、密码和环境值均为占位，不是可用凭据。`./secrets/EXAMPLE_KEY` 也是占位路径；未替换成可读取的有效私钥时，启动校验失败是预期行为。仓库不附带可用私钥。密码示例同时展示 `value` 与 `env`，实际配置建议使用环境引用。

入口保持 `ssh-mcp-server = "ssh_mcp_server:main"`，`--version` 读取已安装包元数据并输出 `ssh-mcp-server 0.1.0`。`--help` 和 `--version` 不读取配置、环境文件或秘密。

成功时 stdout 仅输出：

```text
配置验证通过；HTTP MCP 尚未实现（TASK-002），未启动服务。
```

随后退出 0。这个阶段不创建 socket、绑定端口、连接 SSH、启动后台任务，或创建 runtime、known_hosts、日志文件。日志和状态路径只解析，尚未检查其未来写入权限。配置或凭据变化需重启（重新执行命令）；没有热加载。后续服务会使用启动时冻结的配置及私钥 bytes。

## 配置结构与严格校验

配置必须是无 BOM 的 UTF-8 JSON 对象，根字段仅允许 `http`、`state`、`limits`、`filter`、`logging`、`groups`。`groups` 必填，其余节可省略使用默认；任何节显式 `null` 都非法。空 `groups: []` 或组内 `nodes: []` 合法，服务 Token 仍必需。

所有层使用 Pydantic strict + extra forbid：禁止未知字段、隐式类型转换、重复 JSON 键（包括嵌套对象）、NaN/Infinity 和浮点溢出。整数不接受 bool、字符串或 `22.0`。被节点覆盖的 defaults 仍须完全有效，所有声明的秘密引用也必须存在且非空。

| 全局节 | 支持字段与默认值 |
| --- | --- |
| `http` | `host="127.0.0.1"`（非空、非全空白字符串），`port=8765`（整数 1..65535），`allowed_origins=[]`（字符串数组） |
| `state` | `known_hosts="./runtime/known_hosts"`（非空路径字符串） |
| `limits` | `connect_timeout_s=15`、`command_timeout_s=60`、`transfer_timeout_s=300`、`idle_connection_s=300`、`shutdown_grace_s=5`（有限且 >0 的 JSON int/float）；`max_output_bytes=1048576`、`max_concurrent_operations=16`、`max_operations_per_node=4`（严格正整数） |
| `filter` | `mode="blacklist"`（仅 `blacklist`/`whitelist`），`blacklist=[]`、`whitelist=[]`（严格字符串数组） |
| `logging` | `path="./runtime/operations.jsonl"`（非空路径字符串），`max_bytes=10485760`（严格正整数），`backup_count=5`（严格非负整数），`redact_patterns=[]`（严格字符串数组） |

`allowed_origins` 的各项必须是无通配符的绝对 HTTP(S) Origin：有 scheme 和 host，可带有效 port，不含用户名/密码、path（包括末尾 `/`）、query、fragment，也不接受字面 `null`。原串保存，供后续精确匹配；`[]` 有效。本阶段只验证输入形状，没有实现 CORS 或 HTTP 请求认证。

所有 `blacklist`、`whitelist` 和 `redact_patterns` 都会在启动时编译检查，即使当前 mode 未采用该列表。合法空正则可用，空列表可用。不添加正则 flags。本阶段不执行命令过滤或日志脱敏；未来空黑名单放行、空白名单拒绝全部。

每个 Group 仅有 `name`、可省略的 `defaults` 和必填数组 `nodes`。不允许嵌套组，`defaults: null` 非法。每个 Node 必须有 `name`，不接受 `group`；所属组由容器提供。defaults 不接受 `name`、`nodes` 或 `defaults`。

| defaults / Node 可继承字段 | 内建默认与约束 |
| --- | --- |
| `host`、`username` | 无默认；每个最终节点必须有非空、非全空白字符串 |
| `port` | `22`，严格整数 1..65535 |
| `password`、`passphrase` | `null`；使用下述 SecretSpec 对象 |
| `private_key` | `null`；非空私钥文件路径字符串 |
| `tags` | `[]`；严格字符串数组，每个显式列表内不得重复 |
| `description` | `""`；任意字符串，可空 |
| `os_type` | `null`；仅 `linux`、`windows` 或 `null` |
| `encoding` | `"utf-8"`；Python 注册的 bytes→str 文本编码，例如 `utf-8`、`gbk`；未知编码和 base64/hex 等非文本 codec 失败 |

组名、节点名和每个 tag 必须为 1..128 字符，首尾无空白，区分大小写，允许中文，不自动 trim。组名根内唯一，节点名跨所有组全局唯一；不同名称使用相同 host/port 合法。

继承顺序为“内建默认 → 本组 defaults 显式字段 → 节点显式字段”，defaults 不跨组。字段省略时继承；显式值整体替换，列表不拼接，SecretSpec 不深合并。`tags: []` 清空标签，`description: ""` 清空描述。

只有 `password`、`private_key`、`passphrase`、`os_type` 接受显式 `null`，用于清除继承值。其他字段显式 `null` 拒绝。最终节点至少配置 password/private_key 之一；可以同时配置。passphrase 必须有 private_key；清除继承密钥以改用密码时，也必须清除继承的 passphrase。defaults 可以是不完整模板，但每个最终节点必须完整。

## 秘密来源与环境

password/passphrase 必须是以下对象之一，不能直接写字符串：

```json
{"value": "REPLACE_ME_LOCAL_SECRET"}
```

```json
{"env": "EXAMPLE_NODE_PASSWORD"}
```

必须恰好出现 `value` 或 `env` 一个来源，不能两者同现，不能空对象、空字符串或来源内部 `null`。value 原样保存，密码中的空格有意义。env 名首尾不能有空白，不能含 NUL 或等号；引用值缺失或为空字符串会失败。引用只展开一次，不递归展开。

服务 Token 只能从 `SSH_MCP_BEARER_TOKEN` 环境变量或选定 `.env` 读取，禁止写入 JSON；缺失、空字符串或全空白拒绝启动。Token 不 trim 后保存。

`.env` 先加载，启动进程环境后覆盖；环境变量存在但为空也覆盖文件，随后触发 Token/引用校验失败，不回退。Windows 环境名按不区分大小写处理，不改变秘密值。只读取指定文件，不修改 `os.environ`。禁用 `${NAME}` 插值，字面内容原样保存；合法引号、注释、export 遵循 python-dotenv。坏行、无赋值裸变量行、非法 UTF-8 或读取失败拒绝启动；`NAME=` 是明确的空值。`.env` 重复赋值按后者覆盖。

## 路径与启动失败

`--config` 默认 `./config.json`，`--env-file` 默认 `./.env`，两者均相对进程启动 cwd，各自独立，不向父目录或用户目录搜索。默认 `.env` 缺失可忽略；显式指定 `--env-file` 时缺失失败。配置文件缺失始终失败。

private_key、state.known_hosts 和 logging.path 的相对路径锚定**配置文件所在目录**。支持包含中文/空格的路径、完整 Windows 绝对路径和 UNC 绝对路径。禁止驱动器相对路径（`C:key`）及依赖当前驱动器的根路径（`\key`）；不展开 `~`、环境变量或通配符。

私钥必须是可读普通文件，并使用最终 passphrase 离线导入；缺失、目录、损坏、仅公钥、不可支持的格式或缺失/错误 passphrase 都失败，不交互询问。AsyncSSH 的 bcrypt extra 用于加密 OpenSSH 私钥。未加密私钥无需 passphrase；其上显式提供 passphrase 不额外拒绝。启动时读取并验证同一份 bytes，成功后被冻结，不因源文件变化刷新。本校验不证明目标可达或认证成功。

退出码：帮助/版本/配置成功为 `0`，CLI 或已分类配置错误为 `2`，未分类内部错误或受控中断为 `1`。stderr 仅包含安全错误码、受控字段位置和固定说明，例如：

```text
groups[0].nodes[1].password: SECRET_REFERENCE_MISSING: 秘密引用缺失或为空。
```

错误不输出输入值、环境名、节点连接值、完整路径、原始配置、第三方异常、traceback 或异常链。未知字段位置显示 `<unknown>`。按位置在本地核查配置；不要将实际配置和秘密粘贴到共享日志。

## 本地文件保护

`.gitignore` 覆盖默认 `config.json`、`config.*.json`、`.env`、`.env.*`、`secrets/`、`runtime/`、常见私钥名、`*.pem/*.key/*.ppk`、测试缓存和日志；反向保留 `config.example.json`、`config.*.example.json`、`.env.example`，并追踪 `uv.lock`。

任意自定义文件名无法通过通配规则全面识别，请将实际文件放入已忽略目录或添加本地忽略。忽略规则不会清除已被 Git 跟踪的秘密；提交前检查 tracked/staged 文件。不要在任何追踪文件中写入实际凭据。

## 开发验证

已在 Windows 11、Python 3.14.8、uv 0.13.0 验证。锁定主依赖为 mcp 1.30.0、AsyncSSH 2.24.1、bcrypt 5.0.0、Pydantic 2.14.2、python-dotenv 1.2.4，开发测试为 pytest 9.2.0。`uv.lock` 固定完整解析版本；后续升级需重新验证。

```powershell
uv lock --python 3.14
uv sync --locked --python 3.14
uv run --locked python -m pytest
uv run --locked python -m pytest tests/test_dependency_smoke.py
uv build
```

测试全部使用 tmp 隔离 cwd/配置/环境，假凭据和运行时生成的私钥，不读取开发者实际配置或 SSH 文件，也不连接任何目标。启动测试阻断 socket、SDK runner 和 AsyncSSH 网络入口；最小 asyncio smoke 只使用事件循环自己的唤醒机制，并验证异步资源退出和无遗留任务。这些是配置/依赖验证，不是 HTTP 或 SSH 集成验证。

`uv build` 生成 `dist/ssh_mcp_server-0.1.0.tar.gz` 与 `dist/ssh_mcp_server-0.1.0-py3-none-any.whl`。产物应在源码目录之外的临时 Python 3.14 venv 安装并验证版本、入口、依赖和安全退出。最终四工具接入、TOFU、命令和传输手册及发布验证留 TASK-006。

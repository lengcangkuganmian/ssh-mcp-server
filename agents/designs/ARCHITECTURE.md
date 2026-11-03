# ssh-mcp-server v0.1.0 整体程序设计

设计日期：2026-11-03。状态：整体设计草案，供用户随整体设计与任务拆分统一审阅确认。无 Web UI；未由需求指定的参数均为“建议默认值”。

## 1. 背景与目标

- 第一目标是集中维护 SSH 连接配置与目标列表，Agent 仅以 Node 的 name 操作配置目标。
- 首版提供 HTTP MCP：查询目标、同步执行命令，以及同机 Windows 路径与目标路径间的文件上传、下载。
- 单管理员维护静态 JSON；单 Bearer Token 持有者可访问全部 Node，服务不提供节点增删改工具。
- 最新确认优先：MCP Server 与 AI Agent 同在 Windows 主机并共享工作目录；服务端只要求 Windows。
- `PROJECT_RULES.md:30` 的服务端 Windows/Linux 兼容描述为旧要求；SSH 目标仍覆盖 Linux、Windows。
- 版本固定为 0.1.0；沿用 Python 3.14、uv、项目 `.venv`、Pydantic、JSON 和控制台入口。
- 不包含后台命令任务、任务查询/终止、客户端 CLI、stdio 桥接、HTTP 文件传输端点或动态配置刷新。
- 不新增目标 shell 选择或检测；命令交由 SSH 服务配置的默认 shell 解释。
- 不把命令过滤称为安全沙箱，也不声称能阻止任意命令主动查询目标主机信息。

现状依据：`src/ssh_mcp_server/__init__.py:1` 只有打印占位；`README.md` 为空。
`pyproject.toml:1` 已声明 0.1.0、Python >=3.14、控制台入口和 uv_build，无业务依赖。
`.gitignore:1` 尚未覆盖实际凭据配置、`.env`、密钥、运行状态及操作日志，后续任务补齐。
本设计不修改上述文件；不重复调研参考项目，也不把参考项目缺陷当成产品需求。

## 2. 质量属性

| 属性 | 可验证要求 |
| --- | --- |
| 配置确定性 | 同一 JSON 与环境快照产生相同 ResolvedNode；无效配置、重名、缺失引用均拒绝启动 |
| 连接信息隔离 | 工具 schema 不接受连接覆盖字段；全部公开投影和网关错误不含配置 host/port/username/凭据 |
| HTTP 安全 | MCP 每个 HTTP 请求均检查 Bearer；缺失 Token 不监听；有 Origin 时必须通过精确白名单 |
| 主机身份 | 首次信任持久化后才发布可复用连接；已记录端点的主机密钥不匹配必拒绝 |
| 资源边界 | 命令并行消费 stdout/stderr；累计字节和操作时长有界；失败释放本次资源 |
| 文件正确性 | 两种协议真实区分；普通文件逐字节一致；链接、已有文件、目录部分完成有明确结果 |
| 可审计性 | 工具调用有时间、Node name、操作、脱敏输入、耗时和结果；不默认保存输出或文件内容 |
| 可维护性 | PEP8、类型标注、简洁用法 docstring；服务可用替身测试，不要求测试连接真实生产节点 |
| 兼容证据 | Windows 本地执行自动化；Linux/Windows 目标分别留证；缺少真实目标时标记待实机核验 |

建议默认值集中如下，均由 JSON 管理，工具调用不覆盖这些限制：

| 配置字段 | 建议默认值 | 含义 |
| --- | --- | --- |
| http.host / http.port | `127.0.0.1` / `8765` | 同机监听地址与端口 |
| http.allowed_origins | `[]` | 不接受任何带 Origin 的请求，管理员可列出精确 Origin |
| limits.connect_timeout_s | `15` | 单次 SSH 建连与认证总上限 |
| limits.command_timeout_s | `60` | 命令调用从进入服务到结束的总时限，包含排队和建连 |
| limits.transfer_timeout_s | `300` | 整次文件操作总时限，包含排队、检查和传输 |
| limits.max_output_bytes | `1048576` | stdout 与 stderr 合计原始字节上限，恰好达到仍可成功 |
| limits.max_concurrent_operations | `16` | 命令与传输共享的全局并发额度 |
| limits.max_operations_per_node | `4` | 同一 Node 共享连接上的同时操作额度 |
| limits.idle_connection_s | `300` | 无在途操作的连接达到空闲期后回收 |
| limits.shutdown_grace_s | `5` | 退出时等待在途操作与本地清理的时间 |
| logging.max_bytes / backup_count | `10485760` / `5` | UTF-8 JSON Lines 文件轮转，10 MiB 与 5 个备份 |

端口为 1–65535，时限、容量和并发数为正数，backup_count 为非负整数；不引入压测或吞吐指标。
默认输出解码为 UTF-8、错误字节替换；Node 可配置 encoding 适配实际 Windows 目标编码，不改变 shell。

## 3. 系统上下文

```mermaid
flowchart LR
    Admin[管理员] -->|静态 JSON / 环境变量 / 重启| Service[Windows Python MCP 进程]
    Agent[同机 AI Agent] -->|HTTP MCP + Bearer| Service
    Agent -->|共享 Windows 工作目录| Local[本机文件系统]
    Service -->|本地读写| Local
    Service -->|SSH exec / SFTP / 原生 SCP| Target[Linux 或 Windows SSH 目标]
    Service -->|本地持久化| State[known_hosts / 操作日志]
```

- HTTP 只承载 MCP 请求/结果；文件字节在服务的本地文件系统与 SSH 通道间流动。
- `local_path` 是这台 Windows 主机上 Agent 工作目录中的绝对路径，不是远端客户端文件路径。
- 服务使用启动账户的本地文件权限；目标操作使用配置账户的权限，不创建额外授权体系。
- 目标管理员提供 SSH 服务；SFTP 需要相应子系统，SCP 需要默认 shell 能启动兼容的远端 scp 程序。
- 公共目录仅暴露白名单元数据；凭据解析和连接细节永不进入公开 Node 数据。
- 管理员可从操作日志查看 Node 与错误类别；日志不是完整远端终端会话存档。

## 4. 容器与模块划分

仅一个部署进程、一个 asyncio 事件循环、一个 HTTP worker；不使用数据库、消息队列或独立服务。
保留 `ssh_mcp_server:main` 入口，`__init__.py` 只转交 `cli.py`，业务代码放在现有包内。

| 建议文件（相对 src/ssh_mcp_server/） | 职责 |
| --- | --- |
| cli.py / app.py | 命令行、启动装配、SDK 生命周期、退出清理；不承载领域规则 |
| config.py | JSON/Pydantic 校验、字段继承、环境引用和路径解析；生成只读配置快照 |
| models.py / errors.py | 领域类型、公开 DTO、稳定错误类别；不导入 SDK 或 AsyncSSH |
| catalog.py | name 精确查找、group/tags 筛选和 PublicNode 白名单投影 |
| policy.py | 启动编译 FilterPolicy；只判定完整原始命令字符串 |
| operations.py | 工具用例协调、额度/截止时间、OperationRecord 和统一结果 |
| ports.py | SSH 会话租用、执行、传输、主机密钥存储、审计的最小内部边界 |
| mcp_server.py | 官方 SDK 工具注册、HTTP Bearer/Origin 检查、DTO 与 MCP 结果映射 |
| ssh.py | AsyncSSH 连接复用、建连去重、认证和命令通道、底层异常分类 |
| known_hosts.py | TOFU 校验、端点锁、状态文件锁和原子持久化 |
| transfer.py | 公共传输规则；独立 SftpTransfer、ScpTransfer 实现和本地文件访问 |
| audit.py | 脱敏、JSON Lines、轮转、写入失败处理；不接收完整秘密配置 |

依赖方向：HTTP 适配器 → operations/catalog → 核心类型与 ports；SSH、文件、日志适配器实现 ports。
只在 `app.py` 装配实际适配器；不引入通用插件系统、服务定位器或为每个类机械新增接口。
共享实例：不可变 Catalog、编译后的 FilterPolicy、AuditSink、HostKeyStore、SessionManager 和并发额度。
每次工具调用创建独立 OperationContext；stdout 缓冲、传输计数、通道和截止时间不可跨调用共享。
SDK 生命周期统一拥有这些共享资源；MCP 会话标识不作为身份、凭据或 SSH 连接池的分区键。

## 5. 领域模型

| 术语 | 精确定义与约束 |
| --- | --- |
| Node | 管理员配置的可操作目标；name 在整个配置内唯一，不代表地址 |
| Group | 单层配置分组，name 唯一；一个 Node 恰属于一个 Group |
| Defaults | 某 Group 内可继承字段；仅作用于该组的 Node，不跨组传播 |
| SecretSpec | 密码/passphrase 的来源：JSON value 或环境变量 env，二者恰好一个 |
| ResolvedNode | 继承、校验、秘密引用解析完成后的内部只读连接配置，禁止整体序列化到外部 |
| PublicNode | 仅 name、group、tags、description、可选 os_type 的白名单 DTO |
| FilterPolicy | 全局 mode、blacklist、whitelist 及已编译正则；只用于用户命令工具 |
| HostKeyPin | 以配置 host 与 port 组成端点身份的受信任主机公钥记录，不以 Node name 为身份 |
| SessionLease | 某 Node 共享连接的一次使用权；持有期间不得被空闲回收 |
| OperationContext | operation_id、开始时间、单调时钟截止点、Node name、操作和本次清理状态 |
| OperationRecord | 一次工具调用的脱敏审计记录，包含终态，不包含默认命令输出/文件内容 |
| TransferRequest | 方向、本地绝对路径、远端路径、protocol、recursive、overwrite |
| ToolResult | 统一公开成功/失败信封，data 为工具专用 DTO，error 为稳定脱敏错误 |

name、Group name、tags 建议默认值：非空、首尾无空白、长度不超过 128 字符，区分大小写，允许中文。
不做模糊匹配、大小写折叠或静默 trim；重名按保存字符串判定，避免“看似精确但替换了目标”。
Node 不暴露可连接的地址；PublicNode 不能通过排除部分字段的方式从 ResolvedNode 整体 dump 得到。
os_type 是可选元数据，只允许 `linux`/`windows`；不参与 shell、命令改写或 SCP 引号规则选择。

### 5.1 继承与秘密

1. 按 Group 独立合并：产品内建默认 → 本组 Defaults → Node 显式字段；禁止跨 Group 共享可变默认对象。
2. 继承按字段处理，依据“字段是否出现”，不用真假值判断；列表 tags 整体替换，`[]` 可清空继承标签。
3. 可继承字段为 host、port、username、password、private_key、passphrase、tags、description、os_type、encoding。
4. name 不可继承；group 由容器决定。最终 host、username 必须非空，port 缺省为 22。
5. password、private_key、passphrase、os_type 可显式 null 清空继承值；其他字段显式 null 为无效配置。
6. SecretSpec 使用 `{"value":"占位值"}` 或 `{"env":"VARIABLE_NAME"}`；引用缺失/空值及两个来源并存均拒绝启动。
7. 最终至少有 password 或 private_key；passphrase 只在存在 private_key 时有效，错误组合拒绝启动。
8. 两种凭据同时配置时建议先私钥后密码；仅尝试显式配置的方法，不隐式采用本机 SSH agent、默认密钥或用户 SSH config。
9. private_key 是 Windows 本地文件路径；相对配置文件所在目录解析，启动时检查可读取与密钥/passphrase 可加载。
10. encoding 启动时校验编码名称；description 默认为空字符串，tags 默认为空列表，encoding 默认为 utf-8。

Pydantic 的 SecretStr/隐藏 repr 只是辅助；配置加载异常也必须避免携带 input_value、实际值或完整模型 repr。
JSON 重复对象键、额外未知字段、重复 tags、重复 Node/Group name 均建议作为无效配置拒绝，减少拼写误配。

## 6. 数据与接口约定

### 6.1 静态 JSON 示例

以下是建议配置形状，所有值均为示例占位；实际配置、密钥和 `.env` 禁止入 Git。

```json
{
  "http": {
    "host": "127.0.0.1", "port": 8765, "allowed_origins": []
  },
  "state": {"known_hosts": "./runtime/known_hosts"},
  "limits": {
    "connect_timeout_s": 15, "command_timeout_s": 60,
    "transfer_timeout_s": 300, "max_output_bytes": 1048576,
    "max_concurrent_operations": 16, "max_operations_per_node": 4,
    "idle_connection_s": 300, "shutdown_grace_s": 5
  },
  "filter": {"mode": "blacklist", "blacklist": [], "whitelist": []},
  "logging": {
    "path": "./runtime/operations.jsonl",
    "max_bytes": 10485760, "backup_count": 5,
    "redact_patterns": ["(?i)password=[^\\s]+"]
  },
  "groups": [
    {
      "name": "ops",
      "defaults": {
        "port": 22, "username": "EXAMPLE_USER",
        "private_key": "./secrets/EXAMPLE_KEY",
        "passphrase": {"env": "OPS_KEY_PASSPHRASE"},
        "tags": ["ops"], "encoding": "utf-8"
      },
      "nodes": [
        {
          "name": "linux-demo", "host": "linux.example.invalid",
          "description": "Linux 示例", "os_type": "linux"
        },
        {
          "name": "windows-demo", "host": "windows.example.invalid",
          "private_key": null, "passphrase": null,
          "password": {"env": "WINDOWS_SSH_PASSWORD"},
          "tags": ["windows", "test"], "os_type": "windows"
        }
      ]
    }
  ]
}
```

JSON 为 UTF-8；配置、known_hosts、日志路径相对配置文件目录解析；上传/下载 local_path 必须已是绝对路径。
建议 CLI：`uv run ssh-mcp-server --config .\config.json`；`--config` 默认 `./config.json`。
建议 `--env-file` 默认启动工作目录 `.env`，默认文件不存在可忽略；显式指定文件不存在时报错。
环境变量优先于 `.env`，两者加载后形成进程内快照；固定 Token 变量为 `SSH_MCP_BEARER_TOKEN`，无 JSON Token 字段。
`.env.example` 只列变量名和明显占位值；样例 JSON 使用 `.example.json` 命名，实际配置默认 `config.json`。

### 6.2 MCP 工具最小契约

所有 schema 禁止额外参数；尤其禁止 host、port、username、password、private_key 等连接覆盖参数。

| 工具 | 输入 | data 最小结构 |
| --- | --- | --- |
| list_nodes | `name?: str, group?: str, tags?: list[str]` | `{"nodes": [PublicNode]}` |
| execute_command | `name: str, command: str` | `{"stdout": str, "stderr": str, "exit_code": int或null, "duration_ms": int, "timed_out": bool, "output_limited": bool}` |
| upload | `name, local_path, remote_path, protocol="sftp", recursive=false, overwrite=false` | TransferResult |
| download | `name, local_path, remote_path, protocol="sftp", recursive=false, overwrite=false` | TransferResult |

list_nodes 的筛选按 AND 组合；tags 为 ALL 匹配，`[]` 等于无标签限制；保持配置中的 Node 顺序。
name 与 group 均精确匹配；查询列表无匹配返回空数组，实际操作的未知 name 返回 NODE_NOT_FOUND。
protocol 只允许 `sftp`/`scp`；recursive=false 遇到目录返回 RECURSIVE_REQUIRED；不提供跟随链接开关。
远端路径是非空的目标协议路径，支持空格/中文；不做 Windows 本地路径规范化、不扩展 `~` 或通配符。
TransferResult：direction、protocol、files_transferred、directories_created、bytes_transferred、skipped_links、partial、duration_ms。
返回最终结果，不返回进度任务 ID；operation_id 仅用于日志关联，不提供任务查询/终止接口。

建议统一信封：`{"ok": true, "operation_id": "随机UUID", "data": {...}, "error": null, "audit_warning": false}`；审计完成写入失败时 audit_warning 为 true。
失败仍返回相同信封，`ok=false`、`error={"code":"...","message":"固定安全描述"}`；允许 data 携带已获取的部分结果。
命令 exit_code=0 为成功；非零为 REMOTE_EXIT_NONZERO 且保留 stdout/stderr/exit_code；未知状态以 null 表示。
MCP 工具失败映射为工具结果的 isError；不把业务错误伪装成 HTTP 500，也不手写 MCP JSON-RPC 编解码。
SDK/HTTP 输入校验响应也须清除原始 input 和底层异常，不能依赖库的默认报错展示。

### 6.3 公开错误类别

| 类别 | 场景与公开信息 |
| --- | --- |
| INVALID_ARGUMENT / NODE_NOT_FOUND | 参数不符 / 指定 name 不存在；不回显整个输入对象 |
| COMMAND_REJECTED | FilterPolicy 拒绝；不返回规则内容或整段被拒命令 |
| SSH_CONNECT_FAILED / SSH_AUTH_FAILED | 地址解析、连接、认证失败；只包含 Node name 和固定描述 |
| HOST_KEY_CHANGED / HOST_KEY_STORE_FAILED | 主机公钥变化 / 无法可靠保存；不返回端点或底层异常 |
| OPERATION_TIMEOUT / OUTPUT_LIMIT_EXCEEDED | 超过总截止时间 / 实际输出超限；命令可附截断后的真实输出 |
| REMOTE_EXIT_NONZERO / EXECUTION_FAILED | 非零退出 / 无可用退出状态、通道异常 |
| LOCAL_IO_FAILED / REMOTE_IO_FAILED | 读取/写入失败；不附连接串、完整远端诊断或密钥文件路径 |
| PATH_NOT_FOUND / TARGET_EXISTS / PATH_TYPE_CONFLICT | 路径不存在、普通目标已存在、类型冲突 |
| RECURSIVE_REQUIRED / UNSUPPORTED_FILE_TYPE | 目录需显式递归 / 非普通文件与目录 |
| PROTOCOL_UNAVAILABLE / SCP_PATH_UNSUPPORTED | 缺子系统或 scp、无法安全表达路径；不静默换协议 |
| AUDIT_UNAVAILABLE / SERVICE_STOPPING / INTERNAL_ERROR | 审计不可用、退出中、未分类异常；只返回固定描述 |

配置错误仅向启动终端显示字段位置与类别，不显示秘密、连接值、整份 Pydantic 错误或 traceback。
网关产生的 SSH/SFTP/SCP 异常消息及远端 scp stderr 属于内部诊断，不能当作命令真实输出直接回传。
用户 execute_command 的 stdout/stderr 是目标真实输出，允许包含命令主动查询到的主机信息；不承诺自动阻止。

## 7. 技术选型

| 选择 | 理由、备选和代价 |
| --- | --- |
| Python 3.14 + uv/.venv | 遵循现有项目；不回退解释器解决依赖问题，先验证所选依赖在 3.14 的安装/运行 |
| 官方 Python MCP SDK + Streamable HTTP | 使用标准工具/schema/生命周期实现；不自写协议；SDK 具体稳定版本和 API 在实施 smoke 后锁定 |
| AsyncSSH | 同一异步体系支持 SSH、SFTP、原生 SCP；替代 Paramiko + 线程包装，代价是需要异步取消与关闭测试 |
| Pydantic | 配置与公开 DTO 各有独立类型；明确字段出现与 null；禁用默认值泄露式错误输出 |
| python-dotenv | 只负责可选 `.env` 解析，环境变量优先；不让其他库自行搜索多个父目录的 `.env` |
| 标准库 JSON/logging/pathlib/asyncio | 无数据库或审计平台；Windows 文件锁使用标准库平台能力，原子替换失败明确报错 |
| pytest + 异步测试支持 | 核心替身测试、真实 HTTP 与隔离 SSH fixture；仅引入这些测试所需的开发依赖 |
| 现有 uv_build | 保留打包约定，产出 wheel/sdist 到 dist/；不新增 Windows 可执行文件打包要求 |

官方 SDK 提供 Streamable HTTP；HTTP 规范要求校验 Origin，并建议本地 loopback 和认证。
AsyncSSH 官方文档区分 SFTP 与原生 SCP；其 SCP 递归默认跟随源链接，不能直接当作本设计的安全递归实现。
资料：`https://modelcontextprotocol.github.io/python-sdk/`、`https://github.com/modelcontextprotocol/python-sdk`、`https://modelcontextprotocol.io/specification/2025-11-25/basic/transports`。
资料：`https://asyncssh.readthedocs.io/en/latest/api.html`、`https://github.com/ronf/asyncssh`。
不固定未经运行验证的“最新版本号”；实现阶段验证兼容版本范围并生成 uv.lock，避免混用不同 SDK 主版本示例。

## 8. 横切关注点与生命周期

### 8.1 HTTP、启动与退出

1. 加载参数与 `.env`，检查非空 Bearer，再解析/继承/验证 JSON、秘密、密钥、编码、过滤与脱敏正则。
2. 获取状态单写者锁，加载 known_hosts，打开操作日志；任一步失败则清理已打开资源、非零退出且不监听 HTTP。
3. 创建共享服务并注册四个工具；建议 MCP 路径固定 `/mcp`，无额外文件、管理或健康检查 HTTP API。
4. HTTP 最外层先检查 Authorization，常量时间比较 Token；缺失/格式错误/不匹配均统一 401，不记录原始 Header。
5. 所有 MCP 方法和后续请求均检查认证；Origin 缺省允许，存在则精确匹配 allowed_origins，否则 403。
6. 不启用浏览器 CORS 通配、不把 MCP session ID 当 Token、不提供 OAuth 或用户/节点权限系统。
7. 退出先拒绝新调用，再按宽限期等待/取消在途操作；关闭通道、会话、日志与状态锁，清理后台回收任务。

### 8.2 SSH 连接与 TOFU

- SessionManager 按 Node name 保存一条可复用连接与一项在途建连任务；每个操作租用独立通道。
- 同 Node 同时首次连接等待同一任务；调用者取消不取消其他等待者所需的建连；结果失败时移除任务并关闭半连接。
- 建连失败只影响当前调用；下次调用可重新建连，不缓存失败，不自动重试已经发送的命令或文件写入。
- 空闲计时只在无租约时生效；断开的连接立即移除；回收与租用通过同一状态锁避免关闭在用连接。
- 全局/Node 操作额度统一获取顺序；等待包含在操作总时限内；建连时限取剩余总时限与 connect_timeout_s 的较小值。
- HostKeyStore 使用配置 host 的稳定规范化形式与 port 作为身份，同端点的多个 Node 不重复首次信任。
- 已存在端点只允许匹配已记录公钥；不因 key 类型、别名 Node 或重新认证而自动接纳另一把公钥。
- 新端点在实际 SSH 握手中验证公钥持有证明，暂存待信任键；认证成功后保存，保存成功前不向调用者发布连接。
- 不采用先裸取 key 再关闭校验重连的流程；认证失败不新增信任记录；保存失败立即关闭连接。
- 同端点握手到持久化期间持有异步端点锁；不同端点通过存储写锁合并当前快照，避免并发更新丢失。
- 进程启动对独立 lock 文件取得 Windows OS 文件锁并持有至退出，第二个共享状态写者拒绝启动；不能只检测文件是否存在。
- 已有文件损坏则拒绝启动；新文件可为空。临时文件与 known_hosts 同目录，写入、flush/fsync、关闭后原子替换。
- 替换失败不降级成直接覆盖；异常清理临时文件；不承诺超出 Windows 文件系统能力的断电持久性。
- known_hosts 为服务独占状态，运行中不支持人工改写；密钥正常轮换由管理员停服核验、移除指定记录、重启重新 TOFU。
- 首次信任仍可能遇到首次连接中间人风险；这里按已确认 TOFU 要求实现，不改为预配置主机密钥。

### 8.3 命令执行与过滤

- FilterPolicy 默认为 blacklist，两列表皆空；全部正则启动时编译，无效表达式拒绝启动。
- blacklist 对原始 command 做正则 search，任一命中即拒绝；无命中允许，空列表允许全部。
- whitelist 至少一条对整段原始 command fullmatch 才允许；空列表拒绝全部；不隐式加入 DOTALL 等 flags。
- 不 trim、拆行、展开变量或先改写 command；允许管道、分号、重定向与多行，不设置固定字符拒绝规则。
- 过滤只约束 execute_command，不把内部文件协议控制命令混入用户规则；其能力边界必须写进用户文档。
- 命令以原始字符串发送 SSH exec、无 PTY，stdin 关闭；使用服务默认 shell，不加 bash/cmd/PowerShell 包装。
- 并行读取 stdout/stderr 的字节流，共享累计限额；缓冲最多 max_output_bytes，收到超出字节才判为超限。
- 保存每个流保留下来的字节前缀，使用增量解码处理跨块字符；最终分别返回 stdout/stderr。
- 超时/超限时请求终止并关闭本次通道，返回部分输出与明确错误；共享连接未损坏时仍可复用。
- SSH 通道关闭或终止请求不证明远端进程已被杀；结果与文档明确远端进程可能继续运行，不提供后台管理承诺。

### 8.4 文件传输共同规则

- 两个工具共享同一 SessionManager 和操作额度；SFTP/原生 SCP 的文件数据通道必须真实独立且禁止静默回退。
- local_path 检查为 Windows 驱动器绝对路径或 UNC 绝对路径，拒绝相对路径及 `C:relative`；不经 `host:path` 解析。
- local_path 按共享工作目录语义使用，不新增虚构的远程客户端文件访问或传输 HTTP API。
- 目标路径按目标协议解释；SFTP 使用目标服务器的路径表示，SCP 还受目标默认 shell 引号及 scp 实现影响。
- 单文件目标是精确文件路径；目录目标是精确目录根路径，复制其内容，不隐式追加源 basename。
- 单文件目标父目录必须存在；目录递归可创建目标根及内部目录，根的父目录仍须存在；空目录也复制。
- 已有普通文件在 overwrite=false 时拒绝；overwrite=true 只覆盖普通文件，文件/目录类型冲突不自动删除。
- 已有目录可合并，但每个已有文件仍遵守 overwrite；不提供整棵目录事务、断点续传、重试、属性/ACL 保真承诺。
- 源链接跳过并计数；源根为链接则返回零文件与 skipped_links=1；目标链接拒绝使用，不删除或跟随。
- Windows 本地按 lstat/reparse 属性检查，建议保守跳过所有 reparse 项，包括 junction；文档说明云占位文件可能因此被跳过。
- 遍历过程中不进入链接目录，普通特殊文件拒绝；传输时复查所操作项，检查范围限于文件遍历与写入，不创建路径授权系统。
- 下载端不接受远端条目的绝对路径、`..` 越界或意外 basename；防止协议返回的名字逃出本次目标根。
- SFTP 使用不跟随链接的元数据遍历；默认覆盖拒绝使用排他创建，避免单纯 exists 后直接截断。
- 本地下载同样排他创建；overwrite=true 也先拒绝链接/类型冲突；失败尽力移除本次新建的不完整文件。
- 目录遇错立即停止，已完成文件保留；partial 与计数说明部分完成，不能把失败描述为事务回滚。
- overwrite=true 的旧内容不承诺可恢复；服务通过已有普通文件检查、同服务并发协调和协议支持的提交方式提供合理操作语义，不对任意外部或不可信写者提供强安全沙箱或绝对原子保证。
- 传输记录文件计数与字节数，不将文件内容载入 ToolResult/日志；目录条目不组成无限增长的公开清单。

### 8.5 SCP 元数据辅助与实现边界

AsyncSSH 原生 SCP 会复制链接目标内容，不能直接用裸递归 SCP 满足“默认跳过链接”；SCP 本身也不提供 SFTP 式的目录遍历和文件提交元数据操作。

明确建议采用方案 A：SCP 文件内容真实通过原生 SCP 通道传输；同一 SSH 连接另用 SFTP 仅做目录遍历、链接检查、存在性检查和必要的提交元数据操作，不用 SFTP payload 冒充 SCP。
选择 `protocol=scp` 时，目标必须同时提供可用的 `scp` 程序和 SFTP 子系统；任一能力缺失均返回 `PROTOCOL_UNAVAILABLE`，不得静默回退为 SFTP。
目录传输按已检查且不含链接的文件清单逐项使用 SCP 传输，禁用裸递归 SCP；源链接跳过并计数，目标链接拒绝使用。
已有普通文件在 `overwrite=false` 时拒绝；在 `overwrite=true` 时按服务内并发协调、临时文件及目标支持的提交能力执行。`overwrite=false` 使用目标支持的排他创建/无覆盖提交；能力不足时明确失败。
上述覆盖语义针对服务已知的普通文件和同服务并发，不对任意外部或不可信写者提供强安全沙箱或绝对原子不覆盖保证。
SCP 传输仍受目标默认 shell、远端 scp 程序和路径引号语义影响；中文/空格路径及 Windows 目标兼容性必须实测，不按 `os_type` 自动选择 shell，不增加 shell 包装或检测要求。
不能安全表达的路径返回 `SCP_PATH_UNSUPPORTED`；不安装目标工具、不拼接未经核验的命令。

### 8.6 操作记录、脱敏与失败策略

OperationRecord 建议字段：operation_id、started_at（UTC ISO 8601）、node_name（列表查询为 null）、tool、operation、
command 或 local_path/remote_path、protocol、duration_ms、success、error_code、exit_code、partial、计数。
持续时间使用单调时钟；固定操作名和 JSON 序列化避免换行注入伪造日志行。

- 建议每次调用先写 started，再写 finished；两条以 operation_id 关联，崩溃时留下未完成调用线索。
- 命令被过滤、未知 Node、传输失败也记录；认证失败只写固定 HTTP 安全事件，不记录未经认证的请求正文。
- 禁止记录 Authorization、Token、password、passphrase、私钥内容、ResolvedNode、原始 SDK/SSH 异常和 SSH 调试数据。
- 对命令及用户提供路径先替换内存中已知秘密字面量，再按 logging.redact_patterns 顺序完整替换匹配为 `[REDACTED]`。
- 脱敏正则启动时编译，无效拒绝启动；不在日志输出规则本身；过滤匹配使用脱敏前的原始命令。
- 不默认保存 stdout/stderr、文件内容或完整 HTTP 请求；工具向 Agent 返回的真实命令输出不经过日志脱敏规则改写。
- 脱敏不能识别未知任意命令中的所有秘密；文档要求管理员配置适合的规则，避免把敏感参数直接嵌入命令。
- 日志启动打不开则拒绝启动；运行时 started 写入失败则 AUDIT_UNAVAILABLE，本次不触发远端操作。
- finished 写入失败时保留真实执行/传输结果并附 `audit_warning=true`，向 stderr 写固定告警，后续新操作拒绝直到重启恢复。
- 不自动重放已执行操作以补日志；审计写入失败不能撤销远端副作用，也不能为了“成功日志”覆盖真实执行结论。
- 使用单一同步写入/轮转锁，必要本地文件 IO 放在线程边界；不引入日志队列丢弃策略或外部日志服务。

## 9. 部署与环境

- 建议开发启动：在 Windows 项目目录用 uv 建立 Python 3.14 `.venv`，同步锁定依赖后执行现有控制台命令。
- 运行只需本机账户、配置/秘密/状态文件读写权限、可用端口及到 SSH 目标的网络；不新增容器部署要求。
- 开发/测试用隔离目录和假凭据；实际配置、`.env`、密钥、known_hosts、操作日志和测试临时状态不得入 Git。
- `.gitignore` 后续明确包含 `config.json`、`.env`、`secrets/`、`runtime/`；保留 `.env.example` 与配置示例可跟踪。
- 不默认读取用户 `~/.ssh/config` 或 known_hosts，以免连接参数和首次信任状态来源不确定。
- 仅一个服务进程拥有某套运行状态；更改 JSON、环境变量、Token 或 known_hosts 均通过停服与重启生效。
- 默认监听 loopback；扩展远程网络部署、TLS 代理和多用户访问不属于本版交付，不为其新增端点。
- `uv build` 生成 `dist/` 内版本 0.1.0 的 wheel/sdist；版本来源沿用 pyproject.toml，不复制一份易漂移版本常量。
- 用户文档覆盖启动、MCP HTTP/Bearer 接入、配置继承、过滤语义、路径语义、协议依赖、TOFU 恢复和日志边界。
- 构建产物 smoke 应在干净 Windows 环境安装后验证入口/版本和最小 HTTP 工具调用，不把源码目录可运行等同于产物可用。

## 10. 架构决策记录（ADR）

### ADR-01：同机 Windows 的模块化单体

背景：Agent 与服务同机，当前代码只有控制台占位。备选：跨平台服务、拆分文件服务、客户端桥接。
决策：一个 Windows Python 进程，HTTP MCP 与本地文件访问同生命周期，保留既有入口。
后果：部署与文件语义简单；不支持把任意远端客户端路径直接解释为服务本地文件，也不承担 Linux 服务端兼容测试。

### ADR-02：异步 SSH 与官方 MCP SDK

背景：HTTP 调用等待 SSH IO，需同时支持 SFTP/SCP。备选：Paramiko + 工作线程、自写 MCP/SSH 封装。
决策：AsyncSSH + 官方 SDK Streamable HTTP，SDK 和第三方类型留在适配器边界。
后果：共享事件循环、取消和连接复用更直接；Python 3.14 与所选依赖 API/Windows 文件行为必须先 smoke，未验证不能宣称兼容。

### ADR-03：静态配置、字段继承与公开投影

背景：管理员统一维护连接信息，Agent 不得覆盖。备选：动态管理工具、数据库、深层合并和公开全量配置。
决策：组内按字段浅合并，列表替换；启动生成只读快照；PublicNode 显式字段构造。
后果：容易复现并测试，重启才生效；显式 null 的清除语义和秘密引用必须被完整记录在文档中。

### ADR-04：TOFU 与单写者 known_hosts

背景：用户已选择首次接受后续拒绝变化。备选：严格预配、关闭校验、跨进程复杂状态协调。
决策：实际握手验证、认证成功后原子保存、端点去重和状态单写者锁，持久化成功才发布连接。
后果：兼顾首次使用与后续检测；首次中间人风险保留，正常轮换需要管理员停服核验，状态写入失败会阻止连接使用。

### ADR-05：同步命令与原始正则规则

背景：首版只需等待命令结果，允许任意 shell 语法。备选：后台任务系统、shell 解析器、固定危险字符拦截。
决策：同步等待、原始字符串 search/fullmatch、输出/时限有界，不强制目标 shell。
后果：规则可预测但不是沙箱；复杂正则成本由管理员承担，超时不能证明远端进程已终止。

### ADR-06：SCP 的 SFTP 元数据辅助方案

背景：需求同时要求真实 SCP payload、递归传输默认跳过链接和已有文件默认拒绝覆盖；裸递归 SCP 会跟随源链接，SCP 本身缺少目录遍历和提交所需的元数据操作。
备选：裸递归 SCP（不能满足链接边界）；采用 SFTP 元数据辅助（增加 SFTP 子系统依赖）；降低链接/覆盖保证（不符合已确认要求）。
决策：采用并明确建议方案 A：SCP payload 真实走原生 SCP；SFTP 仅做目录遍历、链接检查、存在性和必要提交元数据。目录逐项传文件，禁用裸递归 SCP；目标缺少 scp 或 SFTP 时返回 `PROTOCOL_UNAVAILABLE`，不回退协议。
后果：保持 SFTP/SCP 的真实协议区分并满足链接边界，但 SCP 模式增加 SFTP 子系统前提；覆盖语义依赖已有普通文件检查、同服务并发协调和目标支持的提交能力，不对不可信外部写者承诺强安全沙箱或绝对原子保证。用户随整体设计与任务拆分统一审阅确认。

### ADR-07：本地操作日志与写入失败

背景：要追踪副作用而不持久化全部内容。备选：仅 best effort、操作失败即自动重试、外部审计服务。
决策：轮转 JSON Lines，开始记录失败不执行，完成记录失败保留实际结果并禁止后续新操作，显式提示审计警告。
后果：没有外部依赖且不会因日志失败重复执行；故障需要管理员恢复并重启，无法保证崩溃时总能写出完成记录。

## 11. 供整体确认的取舍与实施验证风险

本稿明确建议采用第 8.5 节和 ADR-06 的方案 A：SCP payload 真实走 SCP，SFTP 仅作目录遍历、链接检查、存在性和必要提交元数据通道；SCP 目标需要同时具备 `scp` 和 SFTP，缺失时明确 `PROTOCOL_UNAVAILABLE`，不静默回退。该建议由用户随整体设计与任务拆分统一审阅确认，不另设独立产品澄清问题。

目录传输按已检查清单逐项传输，禁用裸递归 SCP；覆盖操作针对已有普通文件与同服务并发提供合理语义，可使用临时文件和目标支持的提交能力。`overwrite=false` 使用目标支持的排他创建/无覆盖提交，能力不足时明确失败；不对任意外部或不可信写者承诺强安全沙箱或绝对原子不覆盖。

实施验证风险：

- Python 3.14 依赖组合、官方 SDK/AsyncSSH API 和打包产物需在开发阶段验证；本设计不固定未经验证的版本号。
- Windows 目标的默认 shell、原生 scp 路径引号和 SFTP 路径映射存在实现差异，需要实测；不增加 shell 自动检测或包装要求。
- 中文/空格应覆盖两种协议，二进制比较哈希；不把 Linux 目标测试通过推广成 Windows 目标全部兼容。
- reparse 保守跳过可能跳过云文件；外部进程改路径、网络断开和进程崩溃可能留下部分结果，文档需如实说明。
- Node description/tags 是管理员编写的公开元数据，管理员不得把连接凭据写入其中；未知命令秘密不能靠通用正则完全识别。
- 当前只验证配置隔离，不能对真实命令输出中主机信息作无依据的保证；Token 代表全部 Node 权限是明确产品语义。
- 本次仅修改设计文档；依赖安装、构建、测试、SSH 目标访问和产物验证留待开发阶段取证。

## 12. 建议的任务拆分

以下为可录入 TASKS 的草稿；整体设计统一审阅后再录入，不在本次直接修改任务文件。
顺序为 TASK-001 → TASK-002 → TASK-003 → TASK-004 → TASK-005 → TASK-006；测试随对应模块交付。
共同字段：状态“待开发”，设计需确认“否”，创建时间/更新时间 `2026-11-03`；实际日期按正式录入日更新。
各项设计文档 `agents/designs/TASK-xxx.md` 和开发历史 `agents/dev_history/TASK-xxx.md` 由后续流程填写；所有任务均为“待开发”，无额外 TASK-005 阻塞。

### TASK-001：运行骨架与静态配置解析

- 优先级：高；范围：后端；分支：`task/TASK-001`；依赖/相关任务：无。
- 目标：建立可启动的 Python 3.14/uv/.venv 项目骨架、配置模型和不可变 Catalog 输入，保留 0.1.0 与既有入口。
- 范围：cli/app 基础、models/config/errors、`.env` 加载、秘密路径、配置示例、忽略规则及兼容 smoke。
- 验收：所选依赖在 Windows Python 3.14 安装且最小导入/异步运行成功，提交验证后的 uv.lock，不宣称未验证版本兼容。
- 验收：自动化覆盖同组继承、不跨组、列表替换、显式 null、组/节点重名、重复 JSON 键、未知字段和无效类型。
- 验收：覆盖 JSON value/环境引用、环境优先级、缺失秘密、密钥加载、encoding 与安全配置错误；失败均不监听服务。
- 验收：实际配置/密钥/.env/状态受忽略保护；示例只有占位；入口与版本可核验；测试仅用隔离目录和假凭据。

### TASK-002：HTTP MCP、目标目录与操作日志基础

- 优先级：高；范围：后端；分支：`task/TASK-002`；依赖/相关任务：TASK-001。
- 目标：提供认证的 Streamable HTTP 和 list_nodes，实现所有后续工具共用的 DTO、错误、审计与 OperationContext。
- 范围：mcp_server、catalog、operations/audit 基础、共享服务生命周期；不提前实现远端操作。
- 验收：SDK 客户端通过真实本地 HTTP 完成初始化及 list_nodes；每类 HTTP 请求均拒绝错误 Token，缺失服务 Token 不启动。
- 验收：Origin 缺省/白名单/非法场景自动化；工具仅接受声明字段，公开结果和异常注入均不泄露配置连接值/凭据。
- 验收：name/group/tags ALL 精确筛选和空结果有测试；日志记录字段、脱敏、轮转、started/finished 及故障策略均有自动化证据。
- 验收：停止时释放日志和生命周期资源；未新增文件传输端点、stdio 或节点维护工具。

### TASK-003：SSH 会话复用与 TOFU 主机密钥

- 优先级：高；范围：后端；分支：`task/TASK-003`；依赖/相关任务：TASK-001、TASK-002。
- 目标：实现配置驱动的 SSH 认证、可靠 TOFU 和可租用的共享连接，错误统一脱敏。
- 范围：ssh/known_hosts、SessionManager、额度、超时、空闲回收；测试用隔离 SSH 服务和替身，不连接生产节点。
- 验收：密码、私钥、加密私钥、认证失败、连接超时和断开恢复有测试，未配置的本机默认身份不参与认证。
- 验收：同 Node 并发只建一次；等待者取消、失败重试、半连接清理、租约与回收竞争不留下坏缓存或误关在用连接。
- 验收：首次保存、重启复用、密钥变化拒绝、同端点别名并发、不同端点并发写入、状态损坏/写失败/第二写者均有证据。
- 验收：仅已持久化信任的连接可租用；公开与日志异常注入不含 host/port/username/秘密或原始异常。

### TASK-004：同步命令、规则过滤与输出边界

- 优先级：高；范围：后端；分支：`task/TASK-004`；依赖/相关任务：TASK-002、TASK-003。
- 目标：完成 execute_command，按默认 shell 执行原始字符串并返回有界 stdout/stderr/exit_code。
- 范围：policy、执行适配器、工具绑定及模块测试；不引入后台任务或 shell 检测/包装。
- 验收：黑名单 search、白名单整段 fullmatch、双空列表语义和无效正则启动失败完整测试，管道/重定向/多行不被固定规则拒绝。
- 验收：双流大输出、中文跨块解码、非零退出、缺失退出状态、超时/超限部分结果、失败后连接可用性均有测试。
- 验收：请求同步等待结束，队列/建连纳入总时限；输出累计字节上限正确；日志不保存完整输出，脱敏不改变执行字符串。
- 验收：结果与文档不把通道关闭当成远端进程已终止；全部类别映射为稳定脱敏结果。

### TASK-005：SFTP 与真实 SCP 文件上传下载

- 优先级：高；范围：后端；分支：`task/TASK-005`；依赖/相关任务：TASK-002、TASK-003、TASK-004。
- 目标：按 ADR-06 建议方案完成 upload/download，落实协议分离、递归、默认拒绝覆盖及跳过链接。
- 范围：transfer、本地路径访问、SFTP 元数据辅助、真实 SCP payload 传输、工具与日志绑定；不静默回退，不引入路径授权系统。
- 验收：自动化覆盖双向单文件/目录/空目录、二进制哈希、中文/空格、本地绝对路径校验和目标根精确语义。
- 验收：覆盖存在文件拒绝、显式覆盖、文件/目录冲突、链接源/目标、Windows reparse/junction、越界条目和失败部分计数。
- 验收：SCP 文件字节确实通过原生 SCP，目录禁用裸递归并逐项传输；SCP 模式要求目标同时具备 scp 和 SFTP，缺失时明确失败且无协议回退。
- 验收：已有普通文件与同服务并发按合理操作语义处理；`overwrite=false` 使用目标支持的排他创建/无覆盖提交，能力不足时明确失败；不对不可信外部写者宣称强安全沙箱或绝对原子保证。
- 验收：超时、中途断开、临时文件清理和覆盖竞态按上述方案测试；Windows 目标默认 shell 路径兼容需实测，不增加 shell 包装要求。

### TASK-006：Windows 集成、目标兼容证据、用法文档与构建

- 优先级：高；范围：后端、文档；分支：`task/TASK-006`；依赖/相关任务：TASK-001 至 TASK-005。
- 目标：汇总已有模块测试并补足跨模块 HTTP→SSH→日志集成、Linux/Windows 目标证据、用户文档和 0.1.0 dist 交付。
- 范围：集成 fixtures、兼容记录、README/用法/示例、构建与产物 smoke；不把核心模块测试拖到本任务才补。
- 验收：Windows 本地全量自动化通过，真实 HTTP 客户端验证四工具、认证、错误脱敏、重启加载与资源清理。
- 验收：目标矩阵分别记录 Linux/Windows 的默认 shell 命令、两协议中文/空格/二进制/多行/覆盖/链接与密钥变化验证。
- 验收：可用隔离环境与替身；未提供真实目标的项目明确“待实机核验”与未验证内容，不以替身冒充实机结果或宣称全兼容。
- 验收：用户可按文档启动/接入/配置；说明同机路径、TOFU/轮换、过滤局限、SCP 前提、日志脱敏及远端进程残留边界。
- 验收：`uv build` 产出 dist/ 中版本 0.1.0 的 wheel/sdist，隔离安装后入口、版本与最小 HTTP 调用 smoke 成功。

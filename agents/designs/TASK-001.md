# TASK-001：运行骨架与静态配置解析实现设计

设计日期：2026-11-03。适用分支：`task/TASK-001`。本文件是任务实现设计，不是实现或验证报告。

## 1. 任务概述

依据 `TASKS.md:32–50` 的全部要求，为 Windows / Python 3.14 / uv / 项目 `.venv` 建立配置启动骨架。保持发行版本 `0.1.0`、发行名 `ssh-mcp-server` 和控制台映射 `ssh-mcp-server = "ssh_mcp_server:main"`。配置只在进程启动时加载，形成深不可变快照；配置或凭据改变通过重启生效。

沿用整体设计的 Node、Group、Defaults、SecretSpec、ResolvedNode、FilterPolicy 术语，以及 ADR-01、ADR-02、ADR-03、ADR-05、ADR-07。下文的输入模型、配置快照和启动参数仅为实现结构，不增加业务领域概念。主 agent 已加载 domain-modeling，本任务不引入额外领域框架。

本任务完成 CLI、JSON/Pydantic 输入校验、继承、秘密来源、路径/密钥/encoding/正则启动校验、不可变结果、示例、忽略规则、依赖锁定及相应测试。HTTP MCP、Bearer 请求认证、目录查询、操作日志写入、状态锁、known_hosts 和所有 SSH 网络操作分别由后续任务交付。

### 1.1 TASK-002 之前的最小运行契约

`uv run ssh-mcp-server --config .\config.json` 在本任务中的完整行为：解析 CLI → 加载环境快照 → 校验非空服务 Token → 加载并验证全部静态配置 → 构造配置快照 → 向 stdout 输出固定说明“配置验证通过；HTTP MCP 尚未实现（TASK-002），未启动服务。”→ 正常退出 0。

该命令不进入无限等待，不创建 socket，不绑定端口，不连接目标，不创建日志/known_hosts/状态目录，也不启动后台任务。成功信息不包含节点数量、路径、连接值或秘密。README 必须说明此阶段的命令是配置验证骨架，尚不能供 Agent 接入。TASK-002 将成功验证后的分支接入真正 HTTP 生命周期；所有可能失败的配置验证仍须在监听前完成。

退出码固定：`0` 为帮助、版本或配置成功；`2` 为 CLI 或已分类的启动配置错误；`1` 为未分类内部启动错误。stderr 仅显示安全错误码、受控字段位置和固定说明，不附 traceback。`--help`、`--version` 不读取配置、环境文件或秘密。没有另加 `--serve`、客户端 CLI、stdio 或伪 HTTP 健康端点。

## 2. 现状分析与约束依据

| 当前文件 | 已调查状态 | 实施影响 |
| --- | --- | --- |
| `pyproject.toml:1–17` | 版本 0.1.0，Python >=3.14，dependencies 为空，既有入口，uv_build >=0.13.0,<0.14.0 | 保留版本、入口、构建后端和 Python 下界；增加经过实际验证的依赖约束及开发测试依赖 |
| `src/ssh_mcp_server/__init__.py:1–2` | 仅打印 Hello | 改为向 cli 委派，包导入不触发启动 |
| `.python-version:1` | 3.14 | 保持不变，验证实际使用解释器是 3.14.x |
| `.gitignore:1–13` | 仅 Python 产物、.venv、dist 等 | 增补配置、秘密、状态与测试缓存规则 |
| `README.md` | 空文件 | 补本任务可运行用法和边界，完整服务手册留 TASK-006 |
| 仓库文件清单 | 无 uv.lock、业务模块、tests、配置或环境示例 | 本任务新增所需文件；不迁移历史配置数据 |
| `agents/designs/ARCHITECTURE.md:77–98,123–137,189–193,260–268` | 入口/模块边界、字段语义、路径与环境、启动顺序已有约定 | 作为实现约束，任务设计仅细化，不改整体设计 |

只读 Git 调查确认当前分支为 `task/TASK-001`；已存在的 TASKS.md 与 dev_history 工作区变更属于主 agent，实施者不得覆盖。

整体设计已记录服务端仅 Windows 的最新确认，因此以 Windows 本地运行验证为准；Linux/Windows SSH 目标验证不属于本任务。整体文档仍含“草案”文字，但 `TASKS.md:26` 已记录 2026-11-03 确认，不因此重开整体设计审批。

## 3. 实现方案：文件与数据流

### 3.1 文件责任

| 文件 | 本任务改动与边界 |
| --- | --- |
| `pyproject.toml`、`uv.lock` | 官方 `mcp`、`asyncssh`、Pydantic v2、`python-dotenv`；开发依赖 pytest；沿用 uv_build。准确版本在 Windows 3.14 smoke 后确定，不预称兼容 |
| `src/ssh_mcp_server/__init__.py` | 保持 `main() -> None`，函数内导入 CLI 并以其返回码结束；普通 import 无 IO |
| `src/ssh_mcp_server/cli.py` | 标准库 argparse；`--config`、`--env-file`、`--help`、`--version`；退出码及安全终端输出 |
| `src/ssh_mcp_server/app.py` | `prepare()` 顺序装配启动参数和配置快照；本任务为同步准备过程，无网络服务 runner |
| `src/ssh_mcp_server/config.py` | 严格输入模型、JSON/.env 读取、组内合并、环境引用、配置相对路径、私钥离线验证、encoding 与正则验证、快照构造；第三方解析/密钥类型不流入核心 |
| `src/ssh_mcp_server/models.py` | 仅本任务需要的 frozen 核心配置结构和 ResolvedNode；不导入 MCP、AsyncSSH，不提前定义操作 DTO |
| `src/ssh_mcp_server/errors.py` | 安全启动错误结构、受控位置与格式化；不提前实现 SSH/HTTP/工具错误体系 |
| `config.example.json`、`.env.example` | 仅占位配置，展示继承与秘密来源 |
| `.gitignore`、`README.md` | 忽略保护、阶段用法、字段/路径/环境/失败行为及复现验证命令 |
| `tests/conftest.py` | 隔离 cwd、环境、临时配置和临时密钥 helper |
| `tests/test_config_input.py` | 完整严格输入、重复键/名称及字段出现语义 |
| `tests/test_config_resolution.py` | 组内继承、环境、凭据、路径、encoding、正则和深不可变 |
| `tests/test_cli.py` | CLI、版本、无监听、错误脱敏及重启加载 |
| `tests/test_dependency_smoke.py` | SDK/AsyncSSH/Pydantic/dotenv 的实际 API 最小导入和异步运行 smoke，不开启 HTTP/SSH |

不为每个 helper 添加端口接口；可测试边界为显式环境映射、启动 cwd 和纯合并输入。后续 HTTP 生命周期只从 app 接收成功快照，不直接读取 JSON 或再次读 os.environ。

### 3.2 单次准备流程

1. CLI 固定一次捕获启动 cwd 与 `dict(os.environ)`；help/version 路径提前结束。
2. 按 cwd 解析 CLI 的配置路径和 .env 路径；读取指定 .env，构造独立环境映射，绝不修改 os.environ。
3. 从合并映射中读取 `SSH_MCP_BEARER_TOKEN` 并校验，失败即结束。
4. 读取配置字节，以严格 UTF-8 解码，拒绝非法 JSON、重复键及非有限数值；Pydantic 验证完整输入结构。
5. 校验组/节点全局名称和标签；检查所有显式 SecretSpec 的来源和引用，执行每个 Group 的独立字段合并。
6. 验证每个最终 Node 的必填连接字段和凭据组合，解析秘密；相对文件路径锚定配置文件目录；离线加载最终采用的私钥，校验 encoding。
7. 校验全局限制、Origin 配置形状、FilterPolicy 与日志脱敏正则；构造全部嵌套均不可变的快照。
8. 仅完整成功时返回快照；任何中途结果均不对外发布。CLI 输出阶段成功说明并退出。

步骤 4–7 中不得打开日志、创建状态文件、执行 SSH 握手或创建 HTTP server。不要将半成品快照赋给模块全局变量。

## 4. 数据模型与迁移

### 4.1 完整输入模型

Pydantic 输入模型集中在 config.py，避免将可变原始配置误当运行领域对象。所有层级（根、http、state、limits、filter、logging、Group、Defaults、Node、SecretSpec）统一 `ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True, validate_default=True)`。以 `model_validate()` 验证标准库 JSON 解出的 Python 对象，严格模式不依赖 `model_validate_json()` 的 JSON 特例。

所有显式输入都先通过完整结构校验，不能只验证合并后结果，也不能在合并前丢弃未知字段：即使 Defaults 的错误字段将被 Node 覆盖，也必须失败。禁止类型转换、隐式 trim、大小写折叠以及从单值构造列表。根必须是 JSON 对象。

| 模型/字段 | 输入约束与缺省值 |
| --- | --- |
| 根 | 仅 http、state、limits、filter、logging、groups；groups 必须出现且为数组；其余节省略时使用下列内建默认；所有节显式 null 均拒绝 |
| http | host 为非空且非全空白字符串，默认 `127.0.0.1`；port 严格整数 1..65535，默认 8765；allowed_origins 为字符串数组，默认 [] |
| state | known_hosts 非空字符串，默认 `./runtime/known_hosts` |
| limits | connect_timeout_s=15、command_timeout_s=60、transfer_timeout_s=300、idle_connection_s=300、shutdown_grace_s=5：仅 JSON int/float、有限且 >0，拒绝 bool/字符串；max_output_bytes=1048576、max_concurrent_operations=16、max_operations_per_node=4：严格正整数 |
| filter | mode 仅 blacklist/whitelist，默认 blacklist；blacklist/whitelist 为严格字符串数组，默认均 []；允许合法空正则，其行为由正则本身决定 |
| logging | path 默认 `./runtime/operations.jsonl`；max_bytes 默认 10485760、严格正整数；backup_count 默认 5、严格非负整数；redact_patterns 为严格字符串数组，默认 [] |
| Group | 仅 name、defaults、nodes；name 和 nodes 必填；defaults 省略为全字段未提供，不能为 null；nodes 为数组，禁止嵌套 Group |
| Defaults | 仅可继承的 10 个字段，所有字段可省略；没有 name、nodes、group 或 defaults |
| Node | 必须有 name；其他允许字段与 Defaults 一致；group 由容器提供，不接受 group 输入 |
| SecretSpec | 仅 value 或 env，恰好一个实际出现；对应值必须为非空字符串，不能是 null；不是直接字符串 |

合法的空 groups 和空 nodes 数组表示空目录，不增加整体设计未要求的非空节点限制；服务 Token 仍必需。tags 缺省为 []，description 为 ""，encoding 为 "utf-8"，port 为 22；password/private_key/passphrase/os_type 内建为 None。host、username 无内建值，最终必须存在且为非空、非全空白字符串。

Defaults/Node 的可继承字段严格按整体设计：host、port、username、password、private_key、passphrase、tags、description、os_type、encoding。输入路径字段先保留字符串，不允许 Pydantic 在严格模式下因期待 Path 而拒绝合法 JSON 路径；输入有效后才生成 Path。

name、Group name、tags 中每个元素：字符串，1..128 字符，首尾无空白，区分大小写，允许中文；不修改保存值。每个显式 tags 列表内禁止重复；不能因后续覆盖而跳过 Defaults 的标签校验。Group name 在根内唯一，Node name 在所有 Group 中全局唯一；同 host/port 的不同 Node name 合法。description 是任意字符串（可空）；os_type 仅 linux/windows 或允许的 null。

Origin 输入校验只确认每项是无通配符的绝对 HTTP(S) Origin（scheme、host、可选有效 port，无用户名/密码、path/query/fragment；不接受字面 `null`）；存储原串、不正规化以便 TASK-002 精确匹配。[] 有效。不在本任务处理请求、CORS 或认证 Header。

### 4.2 字段出现与 null

用 `model_fields_set` 表示是否出现，以 `model_dump(exclude_unset=True)` 的语义取值，或逐字段访问 fields_set；不得使用 truthy、`exclude_none=True`、浅拷贝共享列表或 `node_value or default_value`。

可选原始字段可用内部 None 缺省支持省略，但必须以 before/model validator 区分“未出现”和“显式 null”：

| 字段 | 未出现 | 显式 null | 显式空值 |
| --- | --- | --- | --- |
| password、private_key、passphrase、os_type | 继承 | 清除继承值 | password/passphrase 的 SecretSpec 空 value/env、空 private_key 路径均拒绝 |
| tags | 继承 | 拒绝 | [] 整体替换为无标签 |
| description | 继承 | 拒绝 | "" 清空描述 |
| host、username、port、encoding | 继承 | 拒绝 | 空 host/username/encoding 拒绝 |
| name、Group name | 必填 | 拒绝 | 空字符串拒绝 |

null 清除仅属于上述四个可清除字段，不延伸为 SecretSpec 内部 `{ "value": null }` 或 `{ "env": null }`。SecretSpec 本身无继承深合并：Node 的整个 SecretSpec 替换 Defaults 的整个 SecretSpec。

### 4.3 运行快照与深不可变

使用标准库 `@dataclass(frozen=True, slots=True)` 表示快照及每个嵌套配置结构；不是只给外层 Pydantic 加 frozen。所有数组转为 tuple，全部嵌套节为 frozen dataclass，只有不可变的 str/int/float/bytes/Path/None；不保留原始 dict、list、Pydantic 模型或环境映射。Node 保持 Group/Node 的配置顺序，存储 `tuple[ResolvedNode, ...]`；不提前实现 Catalog 索引和 PublicNode。

ResolvedNode 包含 name、group、tags、description、os_type、host、port、username、encoding、password、private_key、passphrase，以及内部私钥 bytes。private_key 为解析后的绝对 Path，内部 bytes 为启动读取并成功离线校验的同一份内容；无私钥时两者均为 None。未来 SSH 适配器从已校验 bytes 创建第三方密钥对象，避免启动后再次读取路径导致配置快照内容漂移。不得将 AsyncSSH SSHKey 对象存入核心模型。

全局快照包含 HTTP/状态/限制/FilterPolicy 输入/日志配置、ResolvedNode tuple、Bearer Token，以及后续日志可用的已知秘密字面量 tuple。这里保存正则原串 tuple，使用 `re.compile` 完成启动有效性检查后丢弃临时对象；TASK-002/004 在其各自适配器装配中编译实际使用的规则，不在本任务实现过滤器或脱敏器。

password、passphrase、Token 解析为不可变 str，但字段 `repr=False`；ResolvedNode 和整个快照 `repr=False`，不提供通用 dump/JSON 方法。SecretSpec 输入中的 value 以 SecretStr 辅助隐藏，但不将 SecretStr 当深不可变运行存储。已知秘密集合只取 Token、声明的密码/passphrase 实际值，去重并按长度降序冻结；不保留整个环境或私钥文件的文本内容到该集合。

此处“不可变”指应用正常属性赋值和集合操作不可更改配置，不声称 Python 反射或内存转储防护。秘密仍在进程内存中；不可变性与不泄露分别通过模型和输出边界保证。

没有数据库或历史数据，迁移为无。JSON 是静态配置入口，配置快照仅内存存在，不写回已解析秘密。

## 5. 接口定义

接口使用类型标注、简洁模块/类/函数 docstring，PEP8。下列名称是实现约定，不要求为这些函数额外引入接口类。

| 接口 | 输入/输出与责任 |
| --- | --- |
| `cli.run(argv: Sequence[str] | None = None) -> int` | 获取 CLI 输入，调用 app；捕获并格式化启动错误；测试可直接提供 argv |
| `app.prepare(config_path: Path, env_file: Path, *, env_file_explicit: bool, environ: Mapping[str, str]) -> ConfigSnapshot` | 输入均已相对启动 cwd 解析；只在全部验证成功时返回；不启动服务 |
| `config.load_environment(env_file, *, explicit, environ) -> Mapping[str, str]` | 独立合并副本；不修改进程环境，不输出源值 |
| `config.load_config(config_path: Path, environ: Mapping[str, str]) -> ConfigSnapshot` | Token 校验、JSON、完整模型、继承、秘密、密钥、encoding 和正则检查，最后冻结；环境输入也先复制而不持有调用者可变映射 |
| 私有 JSON / 继承 / 凭据 helper | 仅返回本步骤有效数据；测试优先经公共加载接口，仅纯合并可直接单测 |
| `StartupError` | 普通异常类，仅保存受控 code、location tuple 和固定 message；不得持有原始异常、配置值、完整文件路径或 Pydantic 错误对象；异常对象本身不使用 frozen dataclass，以免阻碍 Python 设置 traceback |

`ConfigSnapshot` 是 models.py 中的技术结构，不是新的业务术语。应用层只消费成功快照；后续 app 扩展遵循“完整验证 → 初始化状态/日志 → 注册工具 → HTTP 监听”顺序。

`--version` 通过 `importlib.metadata.version("ssh-mcp-server")` 读取安装元数据，输出 `ssh-mcp-server 0.1.0`；不复制另一份版本常量，不为未安装源码树添加猜测版本。uv 项目安装和产物安装两种路径都应可核验。

## 6. 关键逻辑与边界

### 6.1 JSON 与完整结构校验

- 文件按严格 UTF-8 读取；非法字节/BOM、语法错误、非对象根、尾随数据均给受控错误。不得输出解析失败源行或上下文。
- 标准库 JSON 通过 object_pairs_hook 在每层对象检测重复键，发现即拒绝，不能采用“最后一个键获胜”；重复键名称也不原样输出。数组内独立对象相同字段名不算重复。
- parse_constant 拒绝 NaN/Infinity/-Infinity；浮点解析额外拒绝溢出至无穷大的值；Pydantic 时限字段也限定 finite。严格整数拒绝 true/false、"22"、22.0；时限允许 15 和 15.5，但拒绝 bool/字符串。
- 所有层额外字段一律失败；特别覆盖根 token、Node group、Defaults name、Group 内嵌 group、SecretSpec 额外连接字段等。测试“错误 Defaults 被正确 Node 覆盖”的输入仍必须失败。
- 只做本任务结构与启动可行性校验；不探测 host 可达性，不验证用户名是否远端存在。

### 6.2 独立分组与最终约束

为每个 Node 新建候选值：内建默认 → 该 Group 的显式 Defaults → Node 的显式字段。逐字段替换，列表不连接、SecretSpec 不深合并。Group 之间不复用候选 dict 或 tags list；Node name/group 单独赋值。

先校验所有原始字段，再对每个最终 Node 检查：host 和 username 已存在；port 在范围内；至少 password/private_key 一个存在；有 passphrase 必须有 private_key。允许同时显式配置密码和密钥，后续连接按整体设计先密钥后密码，仅这些配置方法可用。本任务不选择认证方法、不读 SSH agent、默认身份或用户 SSH config。

对“清除密钥以改密码”的 Node，必须同时清除继承 passphrase；仅清除 private_key 却遗留 passphrase 时失败。Defaults 可以是未完成配置（例如只有 username 或只有 passphrase），凭据组合在每个最终 Node 上检查。

### 6.3 环境和 .env

- `--config` 默认 `./config.json`，相对启动 cwd；`--env-file` 默认启动 cwd 的 `.env`，显式相对路径也相对启动 cwd。两者均不相对彼此，不向父目录或用户目录搜索。
- 仅默认 .env 不存在可忽略；显式给定文件不存在必须失败。默认或显式文件只要存在，遇到非普通可读文件、无权限、非法 UTF-8 或解析失败都拒绝启动。指定配置文件不存在总是错误。
- 使用 python-dotenv，仅读取该文件且关闭插值（`interpolate=False` 语义）。不调用会自动搜索的 find_dotenv 或修改 os.environ 的 load_dotenv。`.env` 中的 `${NAME}` 按字面保存，不额外展开、执行或二次引用。
- python-dotenv 对坏行可能采取警告并忽略；本项目必须将坏行变为安全失败。将版本对应的逐 binding 解析封装在单一 helper，检查 binding.error，屏蔽库原始警告；锁定后用 smoke 验证其 API。禁止仅调用 dotenv_values 后默认认为整份文件有效。空行、注释和合法 export/引号遵循所选库；无赋值的裸变量行拒绝，`NAME=` 为明确空字符串。重复赋值遵循 dotenv 的后者覆盖，JSON 重复键规则不适用于 .env。
- Windows 环境名按不区分大小写处理：环境快照、.env 键和 env 引用统一到大写键后查找，仅针对变量名，不改变秘密值；测试覆盖不同大小写的来源冲突。先装载 .env，再覆盖启动环境快照；环境变量存在但为空也覆盖 .env，不能偷偷回退。
- `SSH_MCP_BEARER_TOKEN` 不接受缺失、空字符串或全空白；不 strip 后保存。此阶段不实施 HTTP Header 解析，Token 的请求使用规则由 TASK-002 处理。JSON 没有 Token 字段，添加即未知字段失败。
- SecretSpec.env 是非空、首尾无空白且不含 NUL/等号的环境变量名；从上述合并快照读取。引用缺失或值为空字符串失败；秘密 value 是非空原样字符串，不 trim，密码/passphrase 的空格可能有意义。
- 所有显式 SecretSpec 都校验，包括被覆盖或无最终 Node 使用的 Defaults；声明的失效引用不能因覆盖而隐藏。最终凭据组合和私钥加载仅针对合并后 Node。此区分保证完整输入有效，同时允许 Defaults 作为不完整模板。
- 环境合并只做一次。配置、Token 和引用值在本次准备后不再自动刷新。

### 6.4 本地路径、私钥启动验证与 encoding

配置文件位置转为绝对规范化 Path；private_key、state.known_hosts、logging.path 的相对路径锚定该配置文件所在目录。绝对路径保持绝对语义；不 expanduser、expandvars、展开 `~` 或通配符。Windows 驱动器相对路径（如 `C:key`）及只有驱动器根依赖的路径（如 `\key`）不作为明确配置路径接受；配置相对路径和完整驱动器/UNC 绝对路径可用。CLI 相对路径仍以启动 cwd 为锚点。

日志和状态路径只解析、不打开或创建；其权限、存储损坏与锁由 TASK-002/003 的启动阶段处理，不在 TASK-001 预言成功。

对每个最终使用的 private_key：检查是可读取普通文件并实际读取 bytes，再通过 AsyncSSH 的离线私钥导入 API（预期 import_private_key，具体签名 smoke 核验）连同最终 passphrase 验证。公开密钥、格式损坏、缺失/错误 passphrase、不受支持格式、缺失文件、目录、读取失败均分类拒绝；不从文本日志或异常字符串判断错误类别。不指定 passphrase 时不得询问交互输入。无密码且无需解密的私钥合法；passphrase 配在可加载的未加密私钥上无需额外拒绝。

同一密钥路径若供不同 Node 使用，按各自最终 passphrase 验证；本任务不增加共享可变密钥缓存。读入成功且验证通过的 bytes 随 ResolvedNode 冻结，之后不因路径内容变化而静默刷新。私钥 bytes 不作 UTF-8 解码，不依赖系统 ANSI code page；文件名中文/空格通过 Path 处理。原始密钥对象仅用于启动验证，之后丢弃。

encoding 必须是 Python 注册的文本编码：查找成功且可创建 bytes→str 增量 decoder，decoder 实际产出 str；不能仅 codecs.lookup 成功就接受 base64/hex 等非文本转换 codec。检查过程不解码目标输出；保留管理员编码名称，不更改 shell，后续输出错误字节采用 replace。utf-8、gbk 等可用文本编码应通过；未知名称及非文本 codec 均安全失败。

### 6.5 正则与全局限制

全部 filter.blacklist、filter.whitelist、logging.redact_patterns 在启动时逐项 re.compile，任一非法则拒绝，不打印正则原串或 re.error。只校验，不在本任务执行命令过滤或日志脱敏。空列表合法，空白名单未来拒绝全部、空黑名单未来放行；不添加 DOTALL 等 flags，不静默修复表达式。

端口、时限、容量、并发数和轮转限制采用整体设计默认与边界；不增加“每节点额度必须小于全局”等未要求限制。正则复杂度不引入新的压测或执行超时框架。

### 6.6 所有失败路径脱敏

- `StartupError` 仅含固定类别与静态字段路径，例如 `groups[0].nodes[1].password: SECRET_SOURCE_INVALID`。数组索引可显示；不以 Node name、Group name、环境变量名、路径值或对象键原串构造消息。
- 建议安全类别：CLI_INVALID、ENV_FILE_INVALID、TOKEN_MISSING、CONFIG_READ_FAILED、CONFIG_JSON_INVALID、CONFIG_DUPLICATE_KEY、CONFIG_SCHEMA_INVALID、CONFIG_NAME_DUPLICATE、SECRET_SOURCE_INVALID、SECRET_REFERENCE_MISSING、CREDENTIALS_INVALID、KEY_LOAD_FAILED、ENCODING_INVALID、REGEX_INVALID、STARTUP_INTERNAL。无需细分底层库全部异常。
- Pydantic 错误仅提取受控 type 和 loc；若使用 errors()，关闭 input/context/url。loc 的字符串段只允许 schema 已知字段名，未知键统一显示 `<unknown>`，数组位置只允许非负索引；防止秘密写在未知键中经“位置”泄露。
- 不输出 str/repr(ValidationError)、完整 errors()、ctx、input、JSONDecodeError 的源行、dotenv binding、密钥异常、异常链或 traceback。配置模型与快照禁止被日志格式化。
- argparse 默认错误可能回显未知参数及其值，需覆写错误输出为固定帮助指引；`--config/--env-file` 缺值、额外参数也不回显命令行原文。
- 最外层对普通未分类 Exception 输出 STARTUP_INTERNAL；已分类异常也以 `from None` 消除终端异常链。KeyboardInterrupt 由入口按受控退出处理，不展示调试信息。设计不要求吞掉进程退出类异常。
- 不为了排错启用 AsyncSSH debug 或把第三方异常记入文件。本任务无运行日志。

## 7. 示例、忽略保护和用户说明

`config.example.json` 以整体设计配置形状为依据，展示默认全局节、两个独立 Group、组内 defaults、Node 覆盖、tags=[]、private_key/passphrase 同时 null 清除、password 的 env/value 两种形式。值只用 `*.example.invalid`、EXAMPLE_USER、`./secrets/EXAMPLE_KEY`、明显 `REPLACE_ME_*` 等占位。示例含私钥占位时，未替换文件拒绝启动是正确行为，README 明示；不随仓库附可用密钥。

`.env.example` 列出 `SSH_MCP_BEARER_TOKEN` 与示例引用变量，值为明显占位；说明占位不是实际可用凭据。实际用户复制、替换后才可启动，文档不演示真实密钥或 Token。隔离测试所需密钥运行时生成，不把静态私钥 fixture 追踪入 Git。

.gitignore 至少覆盖默认 `config.json`、实际配置命名如 `config.*.json`（显式反向保留 `config.example.json` / `config.*.example.json`）、`.env` / `.env.*`（反向保留 `.env.example`）、`secrets/`、`runtime/`、常见私钥名和 *.pem/*.key/*.ppk、测试缓存、*.log/*.jsonl；保留既有 .venv/build/dist 规则，uv.lock 不忽略。用 git check-ignore 分别证明实际文件忽略、示例可跟踪。

任意自定义实际配置路径无法靠通配规则全面识别，README 要求置于已忽略的 secrets/runtime 等目录或另加本地忽略，禁止把实际秘密写入追踪文件。实施交付检查 tracked/staged 文件，不把 .gitignore 当作能清除既有跟踪文件的机制。

README 本任务至少覆盖：Windows uv + Python 3.14 + .venv 准备；入口/版本；CLI 的验证后退出行为；完整支持字段、组内覆盖/null/列表语义；.env 与环境优先级、路径锚点、严格错误；实际文件保护；配置与秘密改变必须重启；后续 HTTP/SSH 功能所在任务。完整 Agent 接入、TOFU、命令和传输说明留后续任务。

## 8. 测试要点与交付验证计划

所有下列执行由后续 fixer/test-runner 完成；本次仅设计，未运行安装、测试或构建。测试用 tmp_path 隔离 cwd/配置/.env/密钥；显式清空或 monkeypatch 相关环境，不读取开发者真实 .env、config、用户 SSH 文件或生产目标。

### 8.1 自动化矩阵

| 测试族 | 必须场景与断言 |
| --- | --- |
| 完整输入 | 各层 extra forbid；根非对象；bool/字符串代整数、浮点代整数、null 代非空字段、容器/元素类型错；非法 NaN/Infinity/溢出；Defaults 错误被 Node 覆盖仍失败 |
| JSON/名称 | 顶层与深层重复键；同对象重复的秘密来源键；组重名、组内及跨组 Node 重名、标签重复；中文与大小写不同名称合法，不 trim |
| 继承 | 两组使用不同 defaults，后一组缺字段不会继承前组；每个 Node 独立；省略继承、显式值覆盖、[]/"" 清空、列表整体替换；四个允许 null 字段逐项清除，其他 null 全部拒绝 |
| SecretSpec | value/env 二选一、空对象、两者同现、来源 null/空值、字符串代对象；env 缺失/空；被覆盖 Defaults 中失效引用仍失败；秘密原空格保留 |
| 凭据组合 | 仅密码、仅私钥、两者并存合法；两者皆无、passphrase 无密钥失败；清除继承密钥但未清除 passphrase 失败 |
| 环境与路径 | 环境 > .env，环境空值掩盖 .env；Windows 名称大小写；默认 .env 缺失可忽略、显式缺失失败、坏行/编码/裸键失败；禁插值；配置和 env-file 相对 cwd、私钥/状态/日志相对配置目录；空格/中文/绝对路径；不搜索父目录 |
| 密钥 | 测试时生成未加密和加密私钥；正确/错误/缺失 passphrase；缺失/目录/损坏/仅公钥/读权限错误通过替身；离线加载无网络；变更源文件后旧快照 bytes 不变 |
| encoding/正则 | utf-8 与可用中文文本编码；未知/非文本 codec；全部正则源中无效项均失败，不因未采用的 mode 跳过另一列表；空列表和空正则合法 |
| 深不可变/重启 | 冻结属性赋值失败，tags/nodes/规则无 append；嵌套节不可改；输入 list/dict/environ 后续修改不影响快照；新一次 prepare 才读取变更配置/秘密 |
| CLI | --help/--version 无配置也成功，元数据版本 0.1.0；默认和显式路径；成功明确未启动 HTTP 并退出 0；启动错误返回 2，内部失败 1；包 import 无 IO |
| 不监听 | 在 prepare/CLI 测试禁止 socket 创建/bind/listen、SDK runner、AsyncSSH connect 和状态/日志创建，触发即失败；成功与每类错误都走真实本地加载路径。测试本身不启动 HTTP，不能将“无 HTTP 实现”说成 HTTP 集成验证 |
| 脱敏 | 在 JSON value、env、Token、未知字段名、非法正则、路径和底层注入异常中放唯一 sentinel；断言 stdout/stderr/异常格式无这些值、完整配置、输入值、traceback 或异常链；错误位置仅白名单字段与索引 |
| 示例/忽略 | 示例结构符合全输入模型；用临时文件替换占位密钥/环境可完成加载；版本示例无真实值；git check-ignore 覆盖实际文件与反向保留；uv.lock 可跟踪 |

无监听检查以阻断 socket 工厂及后续 runner 调用为主，不以绑定固定 8765 端口“没有冲突”推断安全。生产配置加载代码不得为了测试含特例。

### 8.2 依赖、锁文件和最小异步 smoke

1. 在 Windows 通过 uv 使用 Python 3.14.x 建立项目 `.venv`；记录 OS、`uv --version`、`.venv\Scripts\python.exe --version`。不降低 Python 要求以绕过依赖问题。
2. 选择官方 Python SDK `mcp` 的稳定兼容组合、AsyncSSH、Pydantic v2、python-dotenv；选择能满足已确认 API 的版本约束，避免安装同名非官方库或混用 SDK 主版本示例。不为未使用功能引入 mcp CLI extras、HTTP server 或 pytest 异步插件。
3. 生成 uv.lock，在全新/干净隔离环境按锁同步成功后，执行最小 smoke：import 官方 SDK 并创建无监听 Server 实例；import AsyncSSH 并离线生成/导入临时密钥；校验 Pydantic strict/extra/fields_set；验证锁定 dotenv 的错误 binding 与禁插值 API；`asyncio.run()` 内执行最小 coroutine 和异步资源退出，断言无遗留任务。无需开启 HTTP/SSH 证明依赖可导入和 asyncio 可运行。
4. smoke 使用实际安装包，不以 mock 冒充依赖兼容。准确版本来自 uv.lock 和已运行记录；如 Python 3.14 安装/API smoke 失败，停止交付并上报，不先提交未经验证的锁文件。
5. 运行本任务自动化；只针对新增失败修复，不加入压测要求。通过后锁文件与 pyproject 一致且可由锁复现。

建议验证命令（分阶段执行，语法按实施时本机 uv 支持核对）：`uv lock --python 3.14`、`uv sync --locked --python 3.14`、`uv run --locked python -m pytest`、`uv run --locked ssh-mcp-server --version`、`uv run --locked ssh-mcp-server --config <隔离配置>`、`uv build`。所有命令须确认项目解释器为 `.venv` 内 3.14.x；不是设计阶段执行清单。

### 8.3 构建与产物 smoke

本任务建立并运行 `uv build` 基线，产出 `dist/` 的 0.1.0 wheel/sdist，不手改包名或版本。另用项目之外的临时目录和隔离 Python 3.14 venv 安装 wheel，确认不借源码工作目录导入，检查 importlib.metadata、控制台入口、依赖最小导入和配置验证成功/安全失败；sdist 至少验证内容/元数据及可构建 wheel。锁定 uv_build 兼容边界沿用现状，构建隔离实际使用版本留证。

此阶段产物 smoke 不包含 HTTP 工具调用；TASK-002 提供 HTTP 集成，TASK-006 执行最终四工具和发布产物 smoke。说明本任务通过的精确范围，不提前宣称 HTTP 或目标 SSH 兼容。

## 9. 五项验收标准映射

| TASKS.md 验收项 | 设计覆盖 | 实施后必须提供的证据 |
| --- | --- | --- |
| 1：Windows 3.14 依赖、最小导入/异步运行、uv.lock、入口与版本 | §2、§3.1、§5、§8.2–8.3 | 实际解释器/uv/依赖版本记录；实际 smoke 与测试结果；锁同步结果；wheel/sdist 元数据与隔离入口/版本结果 |
| 2：独立 defaults、出现/省略、列表/null、重名/重复键/未知类型、无效拒启动 | §4.1–4.3、§6.1–6.2、§8.1 | 完整输入与继承矩阵自动化，包含错误 defaults 被覆盖、跨组重名、重复键；非零退出和不监听证据 |
| 3：密码/密钥/passphrase、value/env、路径、引用/组合/加载/encoding、错误脱敏 | §4.2–4.3、§6.3–6.4、§6.6、§8.1 | 隔离生成密钥的正反例、env/value 与组合校验、编码测试及 sentinel 不泄露断言 |
| 4：Token 环境/.env、环境优先、空值拒绝、CLI 路径/.env 约定 | §1.1、§3.2、§5、§6.3 | 显式/默认路径、优先级及空值覆盖测试；缺 Token 失败且不监听；无匿名运行分支 |
| 5：实际配置/秘密/状态不入 Git、占位示例、隔离假凭据、配置失败不监听 | §1.1、§6.6、§7、§8.1、§8.3 | git 跟踪/忽略核验、示例检查、隔离 fixtures、socket/网络 runner 禁用断言、构建与源码外 smoke |

设计映射不是验收完成。当前仅交付设计文档，全部运行证据由实施与验证阶段补齐。

## 10. 任务内决策记录

### ADR-03 / TASK-001-A：严格完整输入后再合并

背景：只校验合并结果会掩盖拼错/类型错误的 Defaults，真假值合并会破坏 null 和 []。备选：直接 dict.update 后仅校验最终 Node；宽松 Pydantic 自动转换。决策：所有层 strict/extra forbid，字段出现与值分开验证，再按组逐字段合并，最后校验最终 Node。所有声明 SecretSpec 引用也要有效。后果：配置问题确定地启动失败，代价是原始与最终两轮校验、即使覆盖掉的失效秘密引用也需修复。

### ADR-03 / TASK-001-B：冻结核心结构及启动读取的密钥 bytes

背景：外层 frozen 仍可经 list/内嵌模型或后续重读文件改变运行配置。备选：Pydantic frozen 加可变容器、保留 AsyncSSH SSHKey、每次连接重读文件。决策：核心 frozen dataclass + tuple/不可变标量，启动验证私钥 bytes 并纳入内部快照，第三方密钥对象不穿过核心边界。后果：重启加载语义一致，代价是内存保存敏感材料和后续连接重新离线导入；不增加密钥擦除/托管产品能力。

### ADR-01 / ADR-02 / TASK-001-C：当前 CLI 完成验证后退出

背景：HTTP 属于 TASK-002，但 TASK-001 必须有可核验入口和运行行为。备选：提前写 HTTP、验证后永远等待、无条件占位成功。决策：执行全部配置校验，成功明确报告尚未启动服务并退出 0，失败安全非零退出。后果：本任务可独立验证且保留后续装配位置；代价是 README 必须明确阶段行为，TASK-002 将成功分支扩展为实际服务生命周期。

### ADR-03 / ADR-07 / TASK-001-D：受控失败输出与独立环境副本

背景：默认库错误、.env 搜索/插值及 os.environ 写入会引入秘密泄露和来源不确定性。备选：直接打印异常、load_dotenv 默认行为。决策：只读明确文件、禁插值、环境存在即覆盖 .env、安全错误码和白名单位置；所有原始第三方异常止于解析边界。后果：来源可复现、错误输出不含秘密；代价是更少底层诊断，以及 dotenv parser 适配需随锁定版本 smoke。

## 11. 风险、偏离与未决问题

- 无需用户裁决的需求歧义，未偏离整体设计；CLI 的阶段行为、输入边界和冻结方式是 TASK-001 的实现细化。TASKS 的整体确认记录优先于整体文档遗留“草案”标题。
- 精确依赖版本和 dotenv/AsyncSSH API 兼容性待实施验证，不是待用户选择的问题。失败时保留 Python 3.14/uv/.venv/既有入口与 0.1.0 约束，上报具体阻碍。
- 密钥验证仅证明当前 bytes/passphrase 可加载，不证明目标会认证成功；Token 校验不等于已交付 HTTP 认证，路径解析不等于未来日志/状态可写。
- `.gitignore` 无法识别任意自定义文件中的秘密，示例检查和 tracked/staged 核验仍必要。启动错误有意省略原值，管理员需按安全位置在本地检查配置。
- 本任务无 UI，无需 ui-designer，也无 UI 占位章节。

## 12. 建议实施顺序

1. 保持现有入口/版本/解释器约束，增加依赖候选；由 test-runner 做 Windows 3.14 实际导入/API/asyncio smoke，确定范围并生成可复现锁文件。
2. 实现安全 StartupError、完整 Pydantic 输入模型和重复键 JSON 读取；先建立严格输入及字段出现测试。
3. 实现独立 Group 合并、环境/.env、SecretSpec 与最终凭据规则；完成路径、密钥 bytes、encoding、正则及深冻结模型，并补齐矩阵测试。
4. 装配 app.prepare 与 CLI/元数据版本路径，落实验证后退出契约；对所有成功/失败入口做无监听及脱敏断言。
5. 添加占位示例、ignore 与 README；核查跟踪保护、示例解析及完整任务测试。
6. 由 test-runner 从锁同步、运行测试和 uv build，完成源码外产物 smoke；将五项验收证据交主 agent 进入审查流程。此设计阶段不提交、安装或运行验证。

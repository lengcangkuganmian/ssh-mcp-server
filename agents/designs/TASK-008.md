# TASK-008：list_nodes 查询全部语义与客户端发现契约——任务实现设计

## 1. 任务概述

- 状态：任务实现设计；面向 `task/TASK-008`，不表示实现、构建或测试已完成。
- 需求依据：`TASKS.md:177-195`，尤其验收标准 1～5（186～190 行）。
- 架构依据：`agents/designs/ARCHITECTURE.md:195-217`（工具、筛选与信封），`493-512`（后续发现契约及 ADR-08），`570-578`（范围及实施取证要求）。已阅读后续 TASK-009/010 修订；本任务不提前实现其能力。
- 目标：让客户端明确知道“省略筛选就是全部”，并以真实官方 SDK／HTTP 回归证明无参数及 `{}` 均返回按配置顺序的完整 PublicNode；保留已有精确筛选、安全投影和错误契约。
- 实施主线：**保留正确业务逻辑，只增强工具 description、现有参数的描述元数据、用户文档、示例和回归测试。**
- 不做：新增 `all` 参数、通配符、`list_groups`、空组目录、分页、默认上限、响应截断、审计目的地扩展、inventory 拆分、热重载、依赖升级或 UI。无需 ui-designer。

### 1.1 领域术语

| 术语 | 含义与关系 |
| --- | --- |
| ResolvedNode | 配置加载后供内部连接使用的只读节点，含连接字段及凭据；不可整体对外序列化。 |
| PublicNode | ResolvedNode 的显式白名单投影，只含公开节点元数据。 |
| Catalog | 按配置顺序持有节点快照，提供公开查询与内部精确名称查找。 |
| ListNodesInput | 可选的 name、group、tags 筛选；不是操作目标或连接覆盖参数。 |
| Node name | 客户端发现后用于 execute_command、upload、download 的全局唯一标识；不是主机地址。 |

## 2. 现状分析与改动依据

以下是只读代码证据，不是本轮运行测试的结果。

| 位置 | 已有行为／缺口 | 结论 |
| --- | --- | --- |
| `src/ssh_mcp_server/config.py:441-471` | 按 groups 的声明顺序，再按组内 nodes 顺序追加节点。 | “配置顺序”指该展开顺序，不按名称、组名或标签排序。无需改加载器。 |
| `src/ssh_mcp_server/catalog.py:16-31` | 省略筛选时遍历全部；name/group 用不等判断；tags 用 all；直接构造 PublicNode，无切片或排序。 | 核心逻辑已正确，保持原样，增加回归保护。 |
| `src/ssh_mcp_server/catalog.py:33-38` | 内部 require_node 未命中抛出 NODE_NOT_FOUND。 | 不把列表的空结果语义传递到实际操作。 |
| `src/ssh_mcp_server/models.py:101-173` | 严格 DTO；筛选默认 None；显式 null 被拒绝；空字符串／首尾空白非法；tags JSON 数组转 tuple。PublicNode 显式字段，os_type 为 None 时省略。 | 保留校验及序列化，不改为宽松输入，也不替换为 ResolvedNode.model_dump。 |
| `src/ssh_mcp_server/mcp_server.py:44-56,77-84` | 手工输入 schema 只有 name/group/tags，均非必填，禁止额外属性；description 仅“列出配置节点并按精确条件筛选。” | 可选性已支持 `{}`，但发现语义不充分。只加描述元数据，不改变 schema 形状。 |
| `src/ssh_mcp_server/mcp_server.py:194-203,215-239` | arguments 为 None 时转换为 `{}`；结果同时输出 structuredContent 和完整 JSON TextContent；无节点数裁剪。 | 无参数路径已存在，需真实 HTTP 覆盖，不能只测 Catalog。 |
| `tests/test_catalog.py:20-39` | 已有 AND／ALL、大小写、白名单与 require_node 错误测试；缺少明确的全量顺序和 all/* 字面值矩阵。 | 扩展测试，不重写已有断言。 |
| `tests/test_http_integration.py:36-88,192-235,320-340` | 已有官方 SDK 真实回环 HTTP、工具 schema、安全校验、空对象查询和未知操作节点测试；默认目录仅一个节点；没有省略 arguments、多组全量顺序或较大响应测试。 | 在同文件追加独立发现契约测试，不改变原生命周期测试的三次操作／审计计数。 |
| `tests/conftest.py:71-104,313-325,329-411` | HTTP marker 仅放行回环 HTTP，SSH 仍被禁止；已有临时密钥与可传 config 的生产 HTTP 生命周期 fixture。 | 复用 fixture，不放宽网络隔离，不改 conftest。 |
| `README.md:122-164` | 已有 `{}` 示例、精确匹配和 AND／ALL；未明确“省略参数返回全部”、all/* 普通值及通用先发现后操作流程。 | 补齐接入和工具试用章节，不只依赖 JSON schema。 |
| `examples/http_client.py:10-19`、`tests/test_examples.py:32-49` | 示例只调用 `{}` 并打印信封；测试只有空目录且仅检查输出含 nodes。 | 示例展示无参数发现，测试同时覆盖空和非空目录并解析完整输出。 |

### 2.1 官方 SDK 的本地静态证据

- `.venv/Lib/site-packages/mcp/client/session.py:386-415`：`ClientSession.call_tool` 的 arguments 默认 None，调用可省略第二个参数；成功返回前会验证工具输出。
- `.venv/Lib/site-packages/mcp/shared/session.py:263`：请求序列化使用 `exclude_none=True`，省略参数调用应在网络上省略 arguments。
- `.venv/Lib/site-packages/mcp/client/session.py:417-448`：根据 tools/list 的 outputSchema 验证 structuredContent；`session.py:562` 缓存输出 schema。
- 这些证据只支持“当前代码/API 已有表达无筛选的能力”，不等于真实客户端实测通过。本轮未启动 HTTP、未运行构建或测试；实施阶段仍须按第 7 节取证。

## 3. 实现方案：文件、数据流与实施顺序

### 3.1 具体文件改动清单

| 文件 | 必须实施的内容 |
| --- | --- |
| `src/ssh_mcp_server/mcp_server.py` | 更新 list_nodes 工具 description；在 `_tool_schema()` 已有三个属性上补充 description。保留字段、类型、长度、可选性、additionalProperties、outputSchema、annotations、调用与结果封装。 |
| `tests/test_catalog.py` | 追加无筛选／空 tags 的全量顺序、全部 DTO 字段值、精确／AND／ALL、all/* 正负字面值及空 Catalog 回归。可以扩展本文件 node helper 的可选公开字段，不修改生产 Catalog。 |
| `tests/test_http_integration.py` | 追加第 7 节的工具发现、真实 HTTP 筛选矩阵、无 arguments 的网络证据、安全投影、未知操作目标和较大全量测试。测试 helper 限于本文件，复用 http_service。 |
| `README.md` | 补齐无筛选全量契约、SDK 两种调用形式、精确／AND／ALL／空 tags、all/*／空字符串／错误语义、PublicNode 字段及先发现 name 后操作步骤；解释较大列表的能力边界。 |
| `examples/http_client.py` | 改为 `session.call_tool("list_nodes")`，以局部变量接收并继续打印 structuredContent；简短注释说明 `{}` 等价，先从 data.nodes 取得 name 再操作。本示例不实际执行命令或传输，不改变当前打印信封的形式。 |
| `tests/test_examples.py` | 将现有真实 HTTP 示例测试扩展为空／非空目录；保持调用 main；用标准库 `ast.literal_eval` 解析现有打印格式，核对成功信封、完整顺序及白名单；审计仍只有 list_nodes。 |

明确不改：`catalog.py`、`models.py`、`config.py`、`commands.py`、`transfer.py`、`operations.py`、`tests/conftest.py`、配置示例／环境示例、依赖清单与锁文件、任务与整体设计。除非回归暴露违反既有契约的真实缺陷，不做顺带重构；发现缺陷时仅最小修复并在实施报告说明，不扩大本任务。

### 3.2 数据与控制流（保持不变）

1. 服务启动按 JSON groups/nodes 顺序生成 ConfigSnapshot.nodes；Catalog 持有这份有序快照。
2. 客户端经过 Bearer 认证并 initialize，通过 tools/list 获得增强后的说明和 schema。
3. `session.call_tool("list_nodes")` 在网络上不带 arguments；`session.call_tool("list_nodes", {})` 显式带空对象。
4. McpAdapter 将缺省 arguments 规范化为 `{}`，由 ListNodesInput 校验。仍通过 OperationRunner 的 started/finished 门禁，不绕开审计。
5. Catalog 做原有筛选，逐个显式构造 PublicNode，按源顺序返回所有匹配节点。
6. 适配器生成原有 ToolResult 信封与两个等价表示；官方 SDK 解析并按已发现的 outputSchema 验证成功结果。
7. 客户端从 `structuredContent["data"]["nodes"]` 选取 name，后续只把 name 传给操作工具；不猜 host/group 为目标，不把发现成功当成已验证 SSH 可连接。

### 3.3 实施顺序

1. 先添加 Catalog 及真实 HTTP 基线回归，固定原有语义；不把现有正确函数改写成“新实现”。
2. 更新工具 description／schema 描述及对应 tools/list 断言。
3. 添加私钥／凭据白名单与较大完整列表回归。
4. 更新 README、客户端示例及示例真实 HTTP 测试。
5. 由 test-runner 运行定向、全量测试与构建，逐条汇总验收证据；本设计阶段不运行这些命令。

## 4. 数据模型变更与迁移

**无数据结构、持久化或配置迁移。** 不新增 DTO、参数、节点字段、环境变量或配置项。

- PublicNode 仍只有 name、group、tags、description、可选 os_type。os_type 未设置时省略，设置时只能为 linux/windows；tags 在 JSON 中为数组。
- ListNodesInput 仍只有可选 name、group、tags；不添加 `all`、limit、cursor、page 等参数。
- 输出信封不变：`{ok, operation_id, data, error, audit_warning}`；成功 data 为 `{nodes: [...]}`。
- 不将输入 schema 改为直接使用 ListNodesInput.model_json_schema()：现有模型内部 None 默认与显式 null 拒绝有边界差异，本任务无需改变该成熟边界。
- 不借此修改版本号或配置文件示例。

## 5. 对外接口与发现说明

### 5.1 工具 description 的建议定稿

> 发现可操作节点：省略全部筛选参数（无参数或 {}）时，按配置顺序返回全部节点的公开元数据。name、group 精确匹配且区分大小写；多个筛选条件按 AND 组合，tags 中所有标签均须匹配（ALL），空 tags 数组不限制标签。all 和 * 在 name/group 中均为普通字面值，不是通配符；无匹配时返回空列表。客户端应先调用 list_nodes 获取节点 name，再用该 name 调用 execute_command、upload 或 download；本工具不验证 SSH 连通性，也不返回连接信息或凭据。

该说明来自服务端 tools/list，不能只写在 README 或注释。可为可读性调整标点，但必须保留每项语义。

### 5.2 输入 schema：仅描述元数据增强

结构保持 `_tool_schema()` 现状，属性 descriptions 明确为：

| 属性 | description 必须表达的内容 |
| --- | --- |
| name | 可省略；节点名精确、区分大小写；all/* 是字面值，不代表全部。 |
| group | 可省略；组名精确、区分大小写；all/* 是字面值，不代表全部；与其他筛选 AND。 |
| tags | 可省略；数组内全部标签精确匹配（ALL）；`[]` 无标签限制；与其他筛选 AND。 |

不增加 required 项，不增加 nullable 类型或额外字段。禁止连接覆盖参数；空字符串、显式 null 和其他非法输入继续返回 INVALID_ARGUMENT。

### 5.3 调用、结果和错误契约

| 调用 | 结果 |
| --- | --- |
| `call_tool("list_nodes")` | 全部节点；不需要客户端预先知道组名。 |
| `call_tool("list_nodes", {})` | 同上；比较 data.nodes，不比较每次不同的 operation_id。 |
| `{"tags": []}` | 无标签限制；其他已给筛选仍生效。 |
| `{"name":"all"}`／`{"name":"*"}` | 只匹配该确切名称；未配置则 nodes=[]。 |
| `{"group":"all"}`／`{"group":"*"}` | 只匹配该确切组名下的节点；未配置则 nodes=[]。 |
| 合法但未知的 name/group/tag，或 AND 交集为空 | `ok=true`、nodes=[]、error=null、isError=false。 |
| 空字符串、null、错误类型、未知参数（包括 all）、连接覆盖 | 原有 INVALID_ARGUMENT 工具失败；不回显原始输入。 |
| execute_command/upload/download 指向未知节点 name | 保持 NODE_NOT_FOUND、ok=false、isError=true；不是成功的空列表。 |
| 未知 MCP 工具名称 | 既有 INVALID_ARGUMENT，不与“未知节点 name”混淆。 |

README 必须明确：未设置任何筛选不是 name=""；发现全部无需 all、*、空字符串或手工枚举组。列出的 group 是节点公开元数据，不提供独立组目录或空组枚举。

### 5.4 README 与示例边界

- “接入 MCP”说明示例首先发现全部节点，展示省略 arguments 和 `{}` 两种等价 SDK 调用。
- “工具试用”把操作前提改为：先检查发现信封 ok，再从 data.nodes 选用返回的 name；空列表时不凭空构造操作目标。
- 补充 PublicNode 精确字段及无连接凭据的说明。管理员仍须保证 tags/description 等公开元数据本身不含秘密；本任务不添加会改变公开元数据的通用脱敏逻辑。
- 保留首次试用的授权及远端 shell 安全提示；示例保持只读发现，不自动选择第一个节点执行任何副作用。
- 不承诺模型上下文窗口、客户端 UI 的展示长度或任意规模响应容量。服务不分页、不静默裁剪；大目录必须由客户端完整读取后按需处理，受限模型客户端需要另行评估。

## 6. 关键逻辑、边界与决策记录

### 6.1 应保留的关键逻辑

- 可选性按“是否提供”判断，不用 `if query.name` 来兼容空字符串，也不加入 all/* 的特殊分支。
- name/group/tag 区分大小写、精确匹配，不做 trim、大小写转换、子串匹配、正则或 glob。
- tags 的 ALL 是 `all(tag in node.tags ...)`；空集合逻辑真，且不移除其他已提供条件。
- 过滤是有序子序列；不能先按 group 建集合再合并、排序、去重或按名称字典重新遍历。
- PublicNode 必须按字段显式构造；禁止 dump ResolvedNode 后排除黑名单，也不改变 os_type 省略规则。
- `max_output_bytes` 是现有命令输出限制，不可套用到 list_nodes；不能为满足大列表测试提高服务限制或截掉后半列表。
- 列表回归不需要连通任何 SSH 目标；未知目标操作应在连接之前失败。继续利用测试环境禁止 SSH 的守卫。

### 6.2 ADR-T008-01：不新增显式 all 参数

- 背景：验收 5 允许基于真实客户端证据评估 all，但无筛选必须始终有效。
- 备选：新增 all 并规定冲突／false 语义；复用 name/group 哨兵；保留三个筛选并增强发现描述。
- 决策：选择第三项。服务已有无参数规范化，schema 没有必填筛选，本地 SDK 接口允许省略 arguments；当前无证据表明必须新增 all。用 HTTP 请求观察加真实 SDK 回归补齐证据，不以想象的模型偏好新增参数。
- 后果／成本：不产生额外冲突与兼容分支，但无法保证所有模型都遵循描述；需维护明确工具元数据和文档。若后续某实际客户端存在兼容问题，先记录客户端、版本、请求和失败现象，再单独评估，不能在本任务悄悄加入 all。

### 6.3 ADR-T008-02：保留 Catalog 和 DTO，仅澄清元数据并增加测试

- 背景：全量、顺序、精确／AND／ALL 和白名单实现已存在，缺口主要在发现描述及回归强度。
- 备选：重写 Catalog／自动生成 schema；只更新文档；最小元数据变更加分层回归。
- 决策：选择第三项，沿用显式输入 schema 和公开 DTO，不引入新抽象。
- 后果／成本：回归风险最小，但手工 schema 与输入校验仍需测试保持一致；用 SDK tools/list 验证可选性、字段集合及描述，并覆盖非法输入。

### 6.4 ADR-T008-03：真实生产 HTTP 链路验证较大完整结果

- 背景：单节点或仅计数不能证明传输、序列化、SDK 输出校验和尾部完整性。
- 备选：只测 Catalog；使用 ASGI 内存模拟；复用真实回环 HTTP fixture，比较全量内容与网络请求形状。
- 决策：选择第三项，复用生产生命周期及官方 SDK，不 mock MCP／HTTP／Catalog，不增加容量优化或协议实现。
- 后果／成本：测试增加回环网络、JSON 序列化与 schema 验证开销；使用有界固定数据与有限超时。实测只覆盖该测试规模，不构成任意规模或模型上下文容量承诺。

## 7. 测试要点与真实 HTTP 矩阵

### 7.1 共同测试方法与确定性样本

Catalog 单测与 HTTP 集成各自构造预期公开数据；可以从声明的测试数据手工展开，但**不能调用 Catalog.list_nodes 或对 ResolvedNode 整体 dump 来生成 expected**，避免同源错误掩盖泄露或裁剪。

HTTP 测试在 `tests/test_http_integration.py` 追加独立函数，命名 `test_list_nodes_...`，沿用模块级 http_integration、asyncio.run、http_service(config=...)、带 Bearer 的 httpx.AsyncClient、trust_env=False、streamable_http_client、ClientSession。先 initialize，再 list_tools，然后正常 call_tool；保留官方成功结果的 schema 验证，不 patch SDK、传输、Catalog 或 response。

多组固定样本（所有连接值使用不可路由 `.invalid` 主机和明显测试专用凭据，按以下顺序声明）：

| group | name（顺序） | tags | os_type |
| --- | --- | --- | --- |
| Z组 | zulu | ops, linux | linux |
| Z组 | Alpha | ops | 未设置 |
| Z组 | alpha | ops, linux | windows |
| all | all | linux | 未设置 |
| all | node-in-all | ops, linux | linux |
| * | * | ops, linux | windows |
| * | node-in-star | [] | 未设置 |

每个节点使用可识别的公开 description。全量预期为 `[zulu, Alpha, alpha, all, node-in-all, *, node-in-star]`；故意不按字典序声明，跨组、大小写和特殊字面值都可识别。另准备仅含普通名称／普通组的小目录作为“无 all/* 字面值”样本，以及 groups=[] 空目录。

每个成功调用共同断言：

1. SDK call_tool 正常返回，isError=false；信封精确字段为 ok/operation_id/data/error/audit_warning，ok=true、error=null、audit_warning=false。
2. data 只有 nodes；**完整节点对象数组与独立 expected 相等**，不只比较数量或名称集合。
3. 恰有一个 TextContent；`json.loads(text) == structuredContent`。双表示都是完整信封，不只检查片段或字符串前缀。
4. 每个节点恰含 name/group/tags/description，以及仅在有值时的 os_type；覆盖无 OS、linux、windows 三种输出。
5. 响应正文、structuredContent、日志及捕获的服务诊断均无测试连接／凭据秘密；端口主要用严格字段白名单防泄露，避免将短数字子串误认为秘密。

### 7.2 HTTP 矩阵（必需）

| 编号 | 场景／输入 | 断言与独立预期 |
| --- | --- | --- |
| H01 | 固定样本 tools/list | 工具仍恰为 list_nodes、execute_command、upload、download；list_nodes description 覆盖全量、省略、精确、大小写、AND、ALL、字面值及先发现后操作；输入属性仍恰为 name/group/tags、无必填筛选、additionalProperties=false，各属性含约定描述；输出 PublicNode schema 只有白名单字段。断言关键语义片段，不锁死全部标点。 |
| H02 | `session.call_tool("list_nodes")` 与显式 `{}` | 两次 data.nodes 均严格等于上述七个完整对象；保持配置顺序。httpx 异步 request event hook 只读取 tools/call 请求 JSON：前者 params 无 arguments，后者 arguments=={}；不改请求／传输，不记录 Authorization。由此区分真正省略与 helper 偷换 `{}`。 |
| H03 | `{"tags":[]}`；`{"group":"Z组","tags":[]}` | 分别全量七节点、Z组原顺序三节点；不是清空结果或忽略 group。 |
| H04 | name=alpha、Alpha、ALPHA、alp | 分别只含 alpha、只含 Alpha、空、空，证明精确且区分大小写／非子串。 |
| H05 | group=Z组、z组、Z | 分别 Z组三节点、空、空。 |
| H06 | tags=[ops,linux]、[linux,ops]、[ops,missing]、[op] | 前两者均 `[zulu,alpha,node-in-all,*]` 且顺序一致；后两者为空，证明 ALL 和标签精确匹配。 |
| H07 | group=Z组 + tags=[ops,linux]；name=alpha + group=Z组 + tags=[linux,ops]；name=alpha + group=all；name=alpha + tags=[ops,missing] | 分别 `[zulu,alpha]`、`[alpha]`、空、空，覆盖三个条件的 AND 及合法字段之间矛盾。 |
| H08 | 含字面值样本 name=all、name=*、group=all、group=*；name=all+group=* | 分别 `[all]`、`[*]`、`[all,node-in-all]`、`[*,node-in-star]`、空，不得全量返回。 |
| H09 | 普通样本重复 name/group 的 all/* 四种查询；固定样本查询未知 name、group、tags | 全部为空且成功，不发生“未知则返回全部”或 NODE_NOT_FOUND。 |
| H10 | groups=[]；无参数、{} | 两种均成功且 nodes=[]，不要求提供任何人为组名。 |
| H11 | 空字符串 name/group、首尾空白、显式 null name/group/tags、tags 字符串／布尔元素、额外 host、额外 all=true／false | 保持 INVALID_ARGUMENT、isError=true、ok=false；错误固定安全且不回显敏感输入，不把空字符串当全量入口。无需改变既有原始协议错误测试。 |
| H12 | 普通样本中对 missing/all/* 分别调用 execute_command、upload、download | 未配置的目标一律 NODE_NOT_FOUND，ok=false、isError=true；JSON 文本与结构化信封一致，无秘密泄露，SSH 不得被调用。命令传合法非空 `echo`；传输使用合法 `C:\\TASK008\\file.txt` 和 `/task008/file.txt`，避免参数错误先行；内部先 require_node，不应读写该路径。 |
| H13 | 私钥／凭据安全样本；无参数、{}、一个匹配筛选 | 复用 keys 生成加密测试私钥，配置一个密码节点和一个 private_key/passphrase 节点；核对两个完整 PublicNode。响应中无 host/port/username/password/private_key/passphrase/private_key_bytes/encoding 字段或 ResolvedNode 包装；无 Token、假密码／passphrase、完整密钥路径、PEM 标记／密钥内容或已知连接字符串；日志、诊断同样扫描。密钥文件仅位于 tmp_path。 |
| H14 | 第 7.3 节较大目录；无参数和 {} | 完整 1,024 对象与顺序、正文／结构化双表示和末尾信息均校验；不修改任何响应上限来让测试通过。 |

H11/H12 失败结果也检查 TextContent／structuredContent 一致。保留现有 `test_sdk_protocol_validation_and_business_errors_are_redacted`、`test_command_http_schema_and_stable_invalid_arguments` 等安全回归，不用新测试替代它们。

### 7.3 较大完整列表的无截断验证（H14）

固定负载作为**回归规模而非产品容量上限**：

1. 通过真实配置加载四个组、每组 256 个节点，共 1,024 个全局唯一名称。组和节点按可预测但非字典序的次序排列；expected 按声明顺序独立展开。
2. 各节点 description 包含节点编号、约 512 个汉字的固定文本及独立尾标记（例如 LAST 的节点专属标记），并混合公开 tags、linux/windows/无 OS。所有标签与名称满足 128 字符限制。
3. 先计算独立 expected nodes 的紧凑 JSON UTF-8 大小，断言 **大于 1 MiB**，避免“节点多但响应仍很小”。为进一步隔离命令输出限制，配置 `limits.max_output_bytes=4096`，并断言 expected 字节数大于该限制；不要提高该限制。
4. 使用同一真实 SDK 会话分别无参数和 `{}` 调用。该测试单独采用有界 30 秒 HTTP 超时及 `read_timeout_seconds=timedelta(seconds=30)`；不无限等待、不把具体耗时作为性能 SLA。
5. 每次检查：SDK 成功解析且 outputSchema 验证未被绕开；len==1024；完整 names 顺序相等、无重复；**整个 nodes 数组及每个 description/tags/os_type 与 expected 相等**；首尾节点、各组边界、最后节点尾标记存在且值完整；TextContent JSON 完整可解析并等于 structuredContent。
6. 报告实际节点数、expected UTF-8 字节数、TextContent UTF-8 字节数及结果，不转储整份响应／凭据。可记录耗时用于诊断，不把尚未测得的数字写成已验证性能。
7. 若失败，先定位服务序列化／HTTP／SDK／测试超时或资源原因；不得缩减目录、裁剪响应、增设隐含 limit 或关掉 SDK 校验以通过验收。若需要分页或更大范围的容量设计，停止并向主 agent 报告待确认，不在 TASK-008 擅自改变默认全量语义。

### 7.4 Catalog 与示例回归

- Catalog：覆盖与 H02～H10 相同的关键逻辑，直接使用 ListNodesInput；无参语义对应 ListNodesInput() 和 model_validate({})。保留 require_node 失败测试，并检查确切 all/* 只在真实存在时可查找。
- 示例：空目录、至少两个跨组且非字典序的节点均启动真实 HTTP，调用 examples/http_client.py 的 main。捕获 stdout 并 ast.literal_eval 后断言完整公开结果；成功审计只包含 list_nodes，无命令／传输；示例仍不产生 SSH 连接。不能只断言输出含字符串 nodes。
- 安全样本中公开 metadata 不故意放入秘密；这是投影隔离测试，不声称任意管理员自由文本都能自动脱敏。保留现有异常注入脱敏回归。

### 7.5 构建／测试命令建议（供后续 test-runner，未执行）

在仓库根目录、既有 Python 3.14／uv 环境运行，沿用 README 和 pyproject 的命令，不升级依赖：

```powershell
# 定向回归，包含原有 HTTP 安全／生命周期与示例
uv run --locked python -m pytest tests/test_catalog.py tests/test_http_integration.py tests/test_examples.py

# 需要单独定位 TASK-008 HTTP 测试时（新增函数均按此命名）
uv run --locked python -m pytest tests/test_http_integration.py -k list_nodes -v

# 交付前全量回归，保留各测试的既有网络隔离
uv run --locked python -m pytest

# 标准构建；不修改版本或依赖
uv build
```

目标环境允许时，在 Windows 和 Linux 的 Python 3.14 上运行相同测试；未验证的平台必须如实列明。新增测试不引入新的 marker 或真实远程服务器依赖。测试数量与命令退出码、较大响应证据应由执行者附到验收报告；当前文档不能代替运行结果。

## 8. 验收标准逐条映射

| TASKS.md 验收标准 | 设计覆盖 | 所需实施／验收证据 |
| --- | --- | --- |
| 1. 真实 HTTP 无参数／{} 全量、有序，回归已有筛选；不依赖 all/*/空串/组名 | 第 3.2、5.3、6.1、7.1～7.3 节 | H02 的实际请求形状、七节点完整对象及顺序相等；H03～H07／H10／H14；Catalog 单测。 |
| 2. description 与用户文档明确省略全量、精确、AND、ALL、先发现 name 后操作 | 第 3.1、5.1～5.4 节 | tools/list 的 H01 元数据断言；README／示例改动审查；真实示例测试。 |
| 3. name/group 的 all/* 为字面值；未知筛选为空，未知操作节点保持既有错误 | 第 5.3、6.1、7.2 节 | H04～H09 正反字面值和未知条件矩阵、H12 三种操作工具 NODE_NOT_FOUND；保留原错误回归。 |
| 4. PublicNode 白名单、安全隔离、SDK 完整解析且不截断；不做组目录 | 第 1、4、6.1、7.1～7.4 节 | H01 工具集合／公开 schema；每次精确字段断言、H13 私钥与凭据扫描；H14 全数组、尾部及双表示解析；无 list_groups。 |
| 5. 有真实客户端证据才评估 all；不影响省略全量或精确兼容 | 第 2.1、5.2、6.2 节 | 当前静态证据与“不新增 all”的 ADR；H01 属性集合、H02 官方 SDK／网络证据、H11 未知参数兼容；如发现真实客户端反例，记录后重新确认，不预先扩参。 |

质量检查：所有成功结果精确等于预期公开数据；失败结果保持稳定错误码且不泄露输入；1,024 节点、超过 1 MiB 公开数据真实往返不丢失；既有全量测试与构建通过。上述检查均需运行证据，不以文档陈述替代。

## 9. 风险、偏离与待确认问题

- **偏离整体设计：无。** 遵循 6.2、13.1、ADR-08 和后续范围约束，不占用 TASK-009/010。
- 真实 SDK 测试能证明固定版本、固定目录规模的传输与解析，不证明任意模型客户端的上下文窗口；README 不得过度承诺。需要新增客户端兼容参数或分页时另行确认。
- 较大响应在 TextContent 与 structuredContent 中有双份序列化开销；保留既有兼容表示，不在此任务优化协议。用有界测试规模与超时控制回归成本。
- SDK 的省略 arguments 行为来自当前本地代码静态证据，H02 必须进一步以真实网络请求取证；不能把静态阅读当成测试已通过。
- 工具说明与 README 长期漂移的风险由 tools/list 语义断言、示例回归和审查控制，不新增文档生成器或全局契约框架。
- 本轮仅写任务设计文档，未运行构建／测试；不覆盖已有 TASKS.md、dev_history 工作区改动，不提交。
- **需用户确认的问题：无。** 本设计不增加参数、不更改既有行为、不改变整体架构；如实施取证出现第 7.3 节的容量阻塞，再暂停上报。

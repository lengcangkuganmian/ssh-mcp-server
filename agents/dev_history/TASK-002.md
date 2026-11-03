# TASK-002 开发历史

## 2026-11-03 13:49 +08:00 — 流程开始 / 设计中

- 执行者：主 agent。
- 用户要求：按要求完成 TASK-002。
- 已读取 MISTAKE.md、PROJECT_RULES.md 和 TASK-002 全部目标及验收标准。
- 初始工作区干净；TASK-001 已完成，无其他进行中任务。
- 遵循仓库既有主分支 master，从 master（abe69e2）创建 task/TASK-002；不创建 main。
- 任务仅涉及后端程序逻辑，设计需确认：否。调用配置指定的 architect 完成任务实现设计，不调用 UI 设计。
- 计划依次完成设计、实施与测试、一次代码审查、独立重新构建测试及逐项验收证据整理。
- 验收完成后等待用户确认再合并 master；未经明确要求不推送、不部署。

### 预定独立验证范围（尚未执行）

- 沿用前置任务验证命令：`uv sync --locked --python 3.14`、`uv lock --check --python 3.14`、`uv run --locked python -m pytest`、`uv run --locked ssh-mcp-server --version`、`uv build`。
- HTTP 使用本机 loopback 真实 TCP、官方 SDK 客户端初始化和工具调用；认证覆盖所有 MCP HTTP 方法与有效会话下的后续请求，Origin 覆盖缺省、精确白名单和非法值。
- 目录验证公开投影、name/group 精确匹配、tags ALL、条件 AND、顺序及空列表；严格 schema 和异常注入检查公开错误不回显输入/连接配置/凭据。
- 审计验证秘密和自定义正则、JSONL、轮转、started/finished 关联；开始写入失败阻止回调，完成写入失败保留回调真实结果且禁止后续操作，不重放副作用。
- 生命周期验证无效配置/Token/正则/日志打开失败时不监听；服务停止释放日志及 SDK 资源。仅暴露本任务工具，不连接任何真实 SSH 目标。
- 证据由独立 test-runner 输出命令退出码、用例通过/失败/跳过数量、六项验收映射及实际限制；scratch 保存临时日志，运行状态不加入 Git。

## 2026-11-03 14:15 +08:00 — 设计完成 / 开发中

- 执行者：architect-gccode-61sol-xhigh；主 agent 已核对完整设计文档和六项验收映射。
- 设计文档：agents/designs/TASK-002.md（本地官方 MCP SDK 1.30.0 接口核验、领域模型、ASGI 安全边界、JSONL/轮转故障策略、生命周期及分层测试矩阵）。
- 关键决策：纯 ASGI 外层对每类 HTTP 请求鉴权和精确 Origin 门禁；官方 low-level MCP SDK 保持协议编解码；独立 PublicNode 白名单投影；started 持久化成功才执行，finished 失败保真并熔断至重启。
- 无需用户裁决的关键歧义，未偏离整体设计；无 UI，不调用 ui-designer。不实现 SSH/命令/传输。
- 设计阶段已检查现有 SDK 默认错误回显及 Origin 行为，实施要求覆盖 SDK/ASGI 响应与运行日志的安全边界。
- 设计阶段未安装依赖、构建、运行测试或连接 SSH 目标；这些由实施与独立测试阶段提供证据。
- 已提交设计文档；后续由 fixer 按设计实施，test-runner 执行独立验证，不提交实现改动。

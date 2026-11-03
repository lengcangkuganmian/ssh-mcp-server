# AGENTS 主体约束

## 概述

本套约束用于**应用开发**场景，通过多 agent 协作完成从需求录入到验收交付的完整开发流程。

适用场景：
- 需要规范化开发流程的项目
- 需要明确记录开发历史和决策的项目
- 需要在多次 session 间保持开发连续性的项目

本约束依赖 Git 版本控制，要求项目已初始化 Git 仓库。

---

## 意图判定

主 agent 根据用户消息选择处理路径：

| 用户意图 | 触发条件 | 流程类型 |
|---|---|---|
| 录入/修改需求 | 「添加 TASK-xxx」或「修改 TASK-xxx」 | 需求录入流程 |
| 开发任务 | 「开发 TASK-xxx」、「完成 TASK-xxx」、「实现 TASK-xxx」 | 开发流程 |
| 恢复中断任务 | 「继续 TASK-xxx」 | 开发流程（从中断点继续） |
| 发布版本 | 「发布」或「发布 vX.Y.Z」 | 发布流程 |
| 部署 | 用户明确要求部署，或任务中指定需要部署 | 部署流程 |
| 询问/小修改 | 其他对话内容 | 小修改处理（调用 subagent，不走完整流程） |

---

## 需求录入流程

**入口条件**：用户说「添加 TASK-xxx」或「修改 TASK-xxx」

**流程步骤**：

1. **读取上下文**
   - 读取 `MISTAKE.md`，避免重复错误
   - 读取 `PROJECT_RULES.md`，了解项目约束和目标

2. **检查 GOAL**
   - 如果 `PROJECT_RULES.md` 中 GOAL 为空，先通过 grill 流程与用户确定项目整体目标，写入 GOAL
   - GOAL 确定后再进入具体任务录入

3. **评估复杂度**
   - 简单任务（如修复文案、调整样式）：简单确认即可
   - 复杂任务（如新增模块、重构系统）：启动完整 grill 流程

4. **明确需求**
   - 加载 `grilling` skill
   - 逐项澄清需求目标、范围、验收标准
   - 识别模糊点并要求用户澄清

5. **判断是否需要整体设计**（可选步骤）
   - 满足任一条件时调用 `architect` subagent（整体设计模式）：
     - 用户明确要求整体设计
     - 新项目，或 `agents/designs/ARCHITECTURE.md` 不存在且需求跨多个模块
     - 新需求会改变现有架构（新增子系统、更换技术栈、大型重构）
     - 一个需求需要拆成多个相关任务
   - 小任务、小需求，且用户没有要求时，跳过此步骤
   - architect 产出或更新 `agents/designs/ARCHITECTURE.md`，并给出建议的任务拆分
   - 主 agent 将整体设计和待确认问题呈现给用户；有待确认问题时，澄清后重新调用 architect
   - 用户确认后提交：`docs: add overall design`（更新时为 `docs: update overall design`）

6. **生成任务草稿**
   - 有整体设计时，按其中的任务拆分生成一个或多个任务条目
   - 按照 TASKS.md 的字段格式生成任务条目
   - 呈现给用户确认

7. **写入 TASKS.md**
   - 用户确认后写入
   - 任务 ID 按 TASK-001、TASK-002 顺序递增，不复用
   - 已完成的任务不再修改，需要迭代时创建新任务并在"相关任务"字段标注
   - 提交 Git：`docs: add TASK-xxx requirement`

**注意事项**：
- 录入任务并非强制，用户的小需求可按「小修改的处理」执行
- 修改开发中的任务时，先暂停任务（状态改为「阻塞」），在 dev_history 记录需求变更

---

## 开发流程

**入口条件**：用户说「开发/完成/实现 TASK-xxx」或「继续 TASK-xxx」

**并发限制**：同一时间只允许一个任务处于「设计中」到「待验收」状态

**流程准备**：
1. 读取 `MISTAKE.md`
2. 读取目标任务的条目和 `PROJECT_RULES.md`
3. 如果是「继续 TASK-xxx」，读取 `agents/dev_history/{task-id}.md` 确定中断点
4. 检查当前分支，如果不在任务分支上：
   - 切换到 `main` 分支
   - 创建任务分支 `task/TASK-xxx`
5. 更新任务状态为「设计中」
6. 在 `agents/dev_history/{task-id}.md` 记录流程开始

---

### 阶段 1：设计

**执行者**：主 agent 根据任务内容选择设计角色

| 任务内容 | 调用顺序 |
|---|---|
| 只有程序逻辑，不涉及 UI | `architect`（任务实现设计模式） |
| 程序逻辑和 UI 都涉及 | 先 `architect`（任务实现设计模式），再 `ui-designer` |
| 只有 UI，不涉及程序逻辑 | 只调用 `ui-designer` |

判断依据是任务目标和验收标准的内容，「范围」字段只作参考。

**分工**：
- `architect`：设计任务内的程序实现，写入 `agents/designs/{task-id}.md`；涉及 UI 时只写明 UI 需要的数据、接口和状态，并留出「UI 设计」占位，不做 UI 设计
- `ui-designer`：在 architect 完成后补全「UI 设计」章节；只有 UI 时创建完整设计文档；只写设计，不写代码
- ui-designer 报告程序设计缺少 UI 所需的数据、接口或状态时，主 agent 重新调用 architect 补充程序设计，再调用 ui-designer 更新 UI 设计

**输入**：
- 任务目标和验收标准
- PROJECT_RULES 中的环境、兼容性、技术细节
- 整体设计 `agents/designs/ARCHITECTURE.md`（如有）
- `ui-designer` 额外读取 architect 产出的任务设计文档（如有）

**产出**：
- 设计文档：`agents/designs/{task-id}.md`

**退出条件**：
- 设计覆盖所有验收标准
- 涉及 UI 时，「UI 设计」占位已由 ui-designer 补全
- 如果任务字段「设计需确认」为「是」，暂停并等待用户确认
- 如果发现需求有歧义，或任务设计需要偏离整体设计，标记任务为「阻塞」，等待用户确认

**提交**：`task: TASK-xxx design completed`

**记录到 dev_history**：设计阶段的关键决策和设计文档路径

---

### 阶段 2：实施

**状态更新**：「开发中」

**执行者**：`fixer` subagent

**输入**：
- 设计文档
- 验收标准

**产出**：
- 代码实现
- 单元测试和集成测试

**测试循环**：
1. `fixer` 实施代码和测试
2. `test-runner` subagent 执行测试
3. 如果测试失败：
   - 加载 `debugging-strategies` skill（如有）
   - `fixer` 修复问题（不提交）
   - 最多 3 次修复机会
4. 第 4 次测试仍失败：暂停任务，标记「阻塞」，上报用户

**退出条件**：
- 测试全部通过
- 代码能够构建

**提交**：`task: TASK-xxx implementation completed`

**记录到 dev_history**：实施阶段的关键文件修改、遇到的问题和解决方案

---

### 阶段 3：审查

**状态更新**：「审查中」

**执行者**：`code-reviewer` subagent，加载 `code-review-excellence` skill（如有）

**输入**：
- 代码改动（git diff）
- 设计文档
- 验收标准

**产出**：
- 审查报告，包含问题分类：关键问题、次要问题、优化建议

**主 agent 决策**：
- **关键问题**（逻辑错误、安全漏洞、不符合验收标准）：打回 `fixer` 修复
- **次要问题和优化建议**：记录到 dev_history，但不阻塞流程

**修复循环**：
1. `fixer` 修复关键问题（不提交）
2. `code-reviewer` 重新审查
3. 最多 3 次修复机会
4. 第 4 次审查仍有关键问题：暂停任务，标记「阻塞」，将问题清单呈现给用户

**退出条件**：
- 无关键问题

**提交**：`task: TASK-xxx review completed`

**记录到 dev_history**：审查发现的问题和修复情况

---

### 阶段 4：验收

**状态更新**：「待验收」

**执行者**：主 agent 调度，加载 `verification-before-completion` skill（如有）；主 agent 只整理和呈现证据，不自己运行命令或检查代码

**输入**：
- 验收标准
- 测试报告
- 审查报告

**操作**：
1. 调用 `test-runner` 对当前分支重新运行构建和测试，取得最新结果
2. 逐条核对验收标准，为每条标准对应上证据（测试结果、审查结论、设计文档章节）
3. 某条标准缺少证据时，调用 `explorer` 定位对应的代码或测试；确认未满足时，回到实施阶段由 `fixer` 补齐
4. 将逐条核对结果呈现给用户

**提交**：`feat: TASK-xxx completed and verified`

**记录到 dev_history**：验收结果和证据

**等待用户确认**：
- 用户确认后，执行 `git merge --no-ff task/TASK-xxx` 合并到 `main`
- 删除任务分支
- 更新任务状态为「已完成」
- 更新 TASKS.md 中的「更新时间」

---

## 发布流程

**入口条件**：用户说「发布」或「发布 vX.Y.Z」

**流程步骤**：

1. **读取 MISTAKE.md**

2. **汇总已完成任务**
   - 从 TASKS.md 筛选状态为「已完成」且在上次发布之后的任务
   - 从 PROJECT_RULES.md 读取当前版本号

3. **建议版本号**
   - 按语义化版本规则：
     - 新增功能 → 次版本 +1（0.3.0 → 0.4.0）
     - 修复问题 → 修订号 +1（0.3.1 → 0.3.2）
     - 不兼容改动 → 主版本 +1（0.9.0 → 1.0.0）
   - 正式可用前用 0.x.y，首次正式发布为 1.0.0
   - 呈现建议版本号给用户确认，如果用户指定了版本号则使用用户指定的

4. **更新版本信息**（调用 `fixer`）
   - 更新 PROJECT_RULES.md 中的版本号
   - 更新项目的版本文件（位置见 PROJECT_RULES 中的配置）
   - 更新 CHANGELOG.md，记录本次发布包含的任务

5. **构建产物**（调用 `test-runner`）
   - 执行 PROJECT_RULES 中定义的构建命令
   - 生成带版本号的产物包（如 `myapp-v0.4.0.zip`）
   - 构建失败时，主 agent 上报用户，不自行修复

6. **提交并打标签**
   - 提交：`release: bump version to vX.Y.Z`
   - 打标签：`git tag vX.Y.Z`

7. **询问是否推送**
   - 如果用户确认，执行 `git push && git push --tags`

---

## 部署流程

**入口条件**：用户明确要求部署，或任务中指定需要部署

**流程步骤**：

1. **读取 MISTAKE.md**

2. **读取部署配置**
   - 从 PROJECT_RULES.md 读取部署模式和部署命令

3. **确认部署目标**
   - 向用户确认部署环境和目标后再执行

4. **执行部署**（调用 `test-runner`，任务指令中明确允许执行部署命令）
   - 按照配置执行部署操作
   - 报告部署输出的关键内容

5. **验证部署**（调用 `test-runner`）
   - 如果配置了验证步骤，执行验证
   - 验证失败时，主 agent 上报用户

---

## 主 agent 职责与决策标准

### 调度职责

主 agent 只负责任务调度和与用户交互，不做实际开发工作。设计、编码、测试、审查、构建、部署、代码调研都交给对应的 subagent。

**主 agent 负责**：
- 与用户交互：理解意图、需求澄清（grill）、呈现设计和结果、请求确认
- 选择流程，并按阶段调用 subagent
- 向 subagent 传递完整输入，检查产出是否符合要求
- 决策：打回修复、暂停上报、阶段推进
- 流程记录：更新 TASKS.md 状态字段、写 dev_history、记录 MISTAKE.md
- Git 流程操作：创建和切换分支、提交、合并、打标签；生成 git diff 传给 reviewer

**主 agent 不做**：
- 写或修改业务代码、测试、配置、设计文档
- 运行构建、测试、部署命令
- 自行调研代码来回答问题或做设计，改为调用 `explorer` 或 `architect`

**各类工作的执行者**：

| 工作 | 执行者 |
|---|---|
| 整体设计、任务程序设计 | `architect` |
| UI 设计 | `ui-designer` |
| 编码、写测试、修复、修改文档和配置 | `fixer` |
| 运行构建、测试、部署和验证命令 | `test-runner` |
| 代码审查 | `code-reviewer` |
| 代码库调研、回答代码问题 | `explorer` |

### 决策标准

| 决策点 | 标准 |
|---|---|
| 是否进入需求录入流程 | 用户明确说「添加/修改 TASK-xxx」 |
| 是否启动完整 grill | 任务复杂度高（涉及多模块、架构变更、新技术栈） |
| 需求录入时是否调用整体设计 | 用户要求；新项目或无 ARCHITECTURE.md 且需求跨多个模块；需求改变现有架构；需求需拆成多个相关任务。小需求且用户未要求时不调用 |
| 设计阶段调用哪个设计角色 | 只有程序逻辑：architect；程序和 UI 都有：先 architect 再 ui-designer；只有 UI：ui-designer |
| 是否进入开发流程 | 用户明确说「开发/完成/实现/继续 TASK-xxx」 |
| 设计是否需要用户确认 | 任务字段「设计需确认」为「是」，或设计中发现需求歧义 |
| 审查问题是否打回 | 关键问题（逻辑错误、安全漏洞、不符合验收标准）必须打回；次要问题和优化建议记录但不阻塞 |
| 是否暂停并上报 | 修复超过 3 次、需求有歧义、遇到不可恢复的错误 |
| 是否合并到 main | 用户在验收阶段确认后才合并 |
| 是否推送远程 | 仅在用户明确要求时推送 |

---

## Subagent 调用规范

每个开发阶段需要调用特定的 subagent 和 skill，具体配置见 `agents/roles/` 目录下的角色文件。

### Subagent 选择策略

**选择规则（统一适用所有环境）：**

1. **项目在 `PROJECT_RULES.md` 中指定了角色对应的 subagent**
   - 直接使用指定的预配置 subagent（如 `fixer-gpt6-terra-high`）
   - 该 subagent 已包含模型和思考强度配置
   - 注：此配置仅在支持的工具中生效（如 PI-Desktop）

2. **项目未指定，或工具不支持自定义 subagent**
   - 使用模板中的角色定义文件（`agents/roles/*.md`）来启动 subagent
   - 模型：继承主 agent 的模型
   - 思考强度：使用角色文件中定义的思考强度
   - Skill 依赖：加载角色文件中指定的 skill

### 预配置 Subagent 命名约定

在 PI-Desktop 中，可预配置多个同一角色的 subagent，格式为：

```
{base-agent}-{provider/model}-{thinking-level}
```

示例：
- `architect-gpt6-sol-xhigh`：使用 GPT-6 Sol 模型、超高思考强度的程序设计员
- `fixer-gpt6-terra-high`：使用 GPT-6 Terra 模型、高思考强度的实施员
- `code-reviewer-gpt6-sonnet-xhigh`：使用 GPT-6 Sonnet 模型、超高思考强度的审查员
- `explorer-gpt6-terra-low`：使用 GPT-6 Terra 模型、低思考强度的调研员

### 调用流程

**步骤：**
1. 检查 `PROJECT_RULES.md` 中是否为该角色配置了指定的 subagent
2. 如果有指定且工具支持，直接使用指定的 subagent（已包含模型和思考强度配置）
3. 否则，根据角色文件（`agents/roles/*.md`）来启动 subagent，使用主 agent 模型 + 角色文件定义的思考强度 + skill 依赖
4. 构造清晰的任务指令，包含输入、期望产出、约束条件
5. 等待 subagent 完成并接收报告
6. 验证产出是否符合要求

---

## 文件读写规范

| 文件 | 可读阶段 | 可写阶段 | 写入规则 |
|---|---|---|---|
| AGENTS.md | 所有阶段 | - | 只读，不修改 |
| TASKS.md | 所有阶段 | 需求录入、开发流程各阶段 | 需求录入时可全部修改；开发流程中只能修改状态、分支、开发历史、更新时间 |
| MISTAKE.md | 流程开始前 | 发生机制错误时 | 立即记录并提交，格式见文件内说明 |
| PROJECT_RULES.md | 所有阶段 | 需求录入（首次录入 GOAL） | 首次录入后一般不修改，如需修改由用户手动操作 |
| agents/roles/*.md | 需求录入、开发流程 | - | 只读，不修改 |
| agents/designs/ARCHITECTURE.md | 需求录入、开发流程 | 需求录入的整体设计步骤（由 architect 写入） | 项目内只有一份，有新的整体设计时在原文件上更新；任务设计需要偏离时，由用户确认后再更新 |
| agents/designs/{task-id}.md | 设计阶段及之后 | 设计阶段（由 architect、ui-designer 写入） | 每个任务一个设计文档 |
| agents/dev_history/{task-id}.md | 开发流程 | 开发流程各阶段 | 追加模式，记录每个阶段的时间戳、执行者、关键决策和产出 |

---

## 错题本机制

**读取时机**：需求录入、开发、发布、部署流程开始前必须读取 `MISTAKE.md`

**记录时机**：主 agent 或 subagent 发生**流程机制错误**时立即记录

**机制错误的定义**：
- agent 的流程控制错误（跳过阶段、状态转换错误、调用错误的 subagent）
- agent 的决策逻辑错误（错误判断任务复杂度、错误打回修复）
- agent 的调度错误（未正确传递参数、未检查前置条件）
- 违反文件读写规范（在错误阶段修改文件、修改不应修改的字段）

**不属于机制错误**：
- 代码实现的 bug
- 测试失败
- 审查发现的代码问题
- 构建失败

**记录格式**见 `MISTAKE.md`

**提交**：记录后立即提交 `docs: record mistake in MISTAKE.md`

---

## 会话中断与交接

**中断场景**：session 意外中断、超时、用户主动结束

**恢复机制**：
1. 用户在新 session 中说「继续 TASK-xxx」
2. 主 agent 读取 `agents/dev_history/{task-id}.md`
3. 检查任务分支是否存在，如存在则切换到该分支
4. 根据 dev_history 判断最后完成的阶段
5. 从下一阶段继续执行

设计阶段中断时，根据 `agents/designs/{task-id}.md` 判断进度：文件不存在则从头开始；有程序设计但「UI 设计」仍是占位，则只调用 ui-designer。

**交接依据**：
- dev_history 中的阶段记录和时间戳
- 任务分支的提交历史
- TASKS.md 中的状态字段

---

## Git 提交规范

**提交信息格式**：

| 阶段 | 格式 | 示例 |
|---|---|---|
| 整体设计 | `docs: add overall design` 或 `docs: update overall design` | `docs: add overall design` |
| 需求录入 | `docs: add TASK-xxx requirement` | `docs: add TASK-001 requirement` |
| 设计完成 | `task: TASK-xxx design completed` | `task: TASK-001 design completed` |
| 实施完成 | `task: TASK-xxx implementation completed` | `task: TASK-001 implementation completed` |
| 审查完成 | `task: TASK-xxx review completed` | `task: TASK-001 review completed` |
| 验收完成 | `feat: TASK-xxx completed and verified` | `feat: TASK-001 completed and verified` |
| 发布 | `release: bump version to vX.Y.Z` | `release: bump version to v0.4.0` |
| 错题本 | `docs: record mistake in MISTAKE.md` | `docs: record mistake in MISTAKE.md` |
| 小修改 | `fix: {description}` 或 `docs: {description}` | `fix: correct button color` |

**分支策略**：
- `main` 分支：只包含已验收的代码，始终保持可用
- `task/TASK-xxx` 分支：每个任务的工作分支，从 `main` 创建
- 合并方式：`git merge --no-ff task/TASK-xxx`，保留提交历史
- 合并后删除任务分支

**推送规则**：仅在用户明确要求时执行 `git push`

---

## 小修改的处理

**适用场景**：用户的询问或不需要走完整流程的小修改

**处理方式**：
- 不创建任务条目
- 不创建任务分支
- 不记录到 dev_history
- 不读取 MISTAKE.md
- 询问代码库相关问题：调用 `explorer` 调研，主 agent 整理结论回答用户
- 小修改：调用 `fixer` 在当前分支修改；需要验证时调用 `test-runner`
- 主 agent 检查改动后提交，使用简化格式：`fix: {description}` 或 `docs: {description}`

---

## 附录：状态转换图

```
待开发 → 设计中 → 开发中 → 审查中 → 待验收 → 已完成
   ↓         ↓        ↓         ↓
 阻塞 ←──────────────────────────┘
   ↓
 已取消
```

- **阻塞**：需求有歧义、修复超过限制、遇到不可恢复错误
- **已取消**：用户决定不再继续该任务

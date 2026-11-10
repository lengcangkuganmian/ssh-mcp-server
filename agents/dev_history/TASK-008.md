# TASK-008 开发历史

## 2026-11-10 — 流程开始

- 执行者：主 agent。
- 用户要求：按要求完成 TASK-008。
- 已读取 MISTAKE.md、PROJECT_RULES.md 和 TASK-008 全部验收标准；其他任务均未处于开发中到待验收状态。
- 工作区初始干净；从既有主分支 master 创建 task/TASK-008，未创建 main，未推送。
- 状态：设计中。按设计、实施、测试构建、一次审查、最新复验与验收证据汇总推进；用户确认后才合并 master。
- 范围：list_nodes 无筛选完整发现契约、精确筛选兼容性、PublicNode 白名单、真实 HTTP MCP 回归、用户文档；不包含独立 group 工具或 TASK-009/TASK-010。

## 2026-11-10 — 设计完成

- 执行者：architect-gccode-61sol-xhigh；主 agent 核对设计覆盖范围。
- 设计文档：agents/designs/TASK-008.md。
- 关键决策：保留现有 Catalog、DTO、筛选与结果封装，仅增强 list_nodes 工具及参数描述、用户文档和示例，补齐 Catalog 与真实官方 SDK HTTP 回归。
- 无筛选与 {} 必须一致；name/group 精确区分大小写，AND、tags ALL，all/* 不作通配符。无证据需要新参数，故不新增 all。
- 验证设计包括真实请求省略 arguments、完整公开对象与双表示一致、私钥凭据白名单，以及 1,024 节点且公开 JSON 超过 1 MiB 的完整解析。
- 不涉及 UI，无需 ui-designer；不偏离整体设计，无待确认问题。设计阶段未运行测试或构建。
- 下一阶段：按设计实施；保留现有功能，测试和构建由 test-runner 独立执行。

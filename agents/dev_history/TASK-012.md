# TASK-012 开发历史

## 2026-11-13 13:40 +08:00 — 流程开始

- 执行者：主 agent。
- 用户要求：按要求完成 TASK-012。
- 已读取 MISTAKE.md、PROJECT_RULES.md 和 TASK-012 全部验收标准；TASK-011 已验收合并，工作区干净，无其他进行中的任务。
- 遵循仓库实际主分支 master，从 master 创建 task/TASK-012。
- 状态：设计中；设计无需用户额外确认。实现须遵循现有总体设计，不更改总体设计或已完成任务记录。
- 计划：任务实现设计 → 实施及模块/HTTP/隔离 SSH 测试 → 一次代码审查及必要修复 → 当前分支构建测试与逐条验收证据。

## 2026-11-13 — 改动前基线

- 执行者：test-runner（独立于设计运行）。
- Windows / PowerShell 7.6.9 / Python 3.14.8 / uv 0.13.0。
- `uv run pytest`：1172 passed、1 failed、7 skipped，54.90 秒。唯一失败为 `test_P1_real_pipe_concurrent_long_rows[both]`：读取审计管道遇 EOF，子进程提前退出；是否由 25 秒 watchdog 触发尚未确认。实施后需复查，不将其误判为本次引入。
- 跳过项均需 Linux/POSIX 的 PTY、原生目录事件、路径或文件锁/权限环境。
- `uv build`：成功生成 0.1.0 wheel/sdist，未修改版本。
- 完整日志：session scratch 下 `TASK-012-baseline-pytest.log`、`TASK-012-baseline-build.log`、`TASK-012-baseline-environment.log`、`TASK-012-baseline-diagnostics.log`。

## 2026-11-13 — 设计阶段

- 执行者：architect-gccode-61sol-xhigh；产出 `agents/designs/TASK-012.md`。
- 以 `sessions.py` 单一协调器替换旧 lease/16/4 semaphore；按 name 跨 revision 管理物理容量和每连接 ID/预留。
- 逐操作公共 `create_session` 回调捕获通道；分离可返回结果和资源/finished 审计全部结算终态，force 不取消外层请求。
- 一个状态锁保护会话、容量、revision 与 publication；锁外处理网络和审计，维持 redaction barrier → 状态锁顺序。
- 明确 admission/started/activate/finished/release 顺序，以及失败回滚、closing 保额和迟到回调归属。
- 八条验收均有实现章节及模块、真实 HTTP、隔离 SSH、原生目录事件测试映射，核心验证不推迟至 TASK-013。
- 必要歧义和总体设计偏离：无；不涉及 UI，无需 ui-designer；设计需确认字段为否，继续实施。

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

## 2026-11-13 — 实施开始

- 设计提交：`29dfd22`（`task: TASK-012 design completed`）。任务状态转开发中。
- 核心 fixer 独占 `src/**`、`tests/**`，负责完整纵向实现及同期模块、真实 HTTP、隔离 SSH、原生 watch 回归。
- 文档 fixer 独占 README.md、config.example.json、examples/http_client.py、docs/compatibility.md，与核心实现并行；双方不得修改相同路径。
- 已传递基线审计管道 EOF 失败和日志位置，要求定位复查，不通过跳过掩盖问题。
- 两个实施调用均禁止提交、改依赖/版本、读取实际凭据或访问外部节点；不修改总体设计及已完成任务。

## 2026-11-13 — 公开文档与样例实施完成

- 文档 fixer 已更新 README.md、config.example.json、examples/http_client.py、docs/compatibility.md，未越过其文件范围。
- README 覆盖四工具严格参数/调用流程、HTTP200业务信封、ID非身份隔离、独立exec、10×5容量/跨代closing占额、1800 idle与15 keepalive、局部force/未知结果和拒旧迁移。
- 客户端默认先展示四工具，再仅调用 list_nodes，不自动选择目标执行；配置样例采用设计八项新limits。
- 实际验证：JSON语法和精确limits、脚本静态编译、README Python片段静态编译、`--help`及四文件 `git diff --check` 全部通过，未做网络或运行时兼容断言。
- 后续测试注意：test_examples.py 原stdout整段 ast.literal_eval 应迁移为先验证Tools行、再解析末行结果；审计工具序列仍仅 list_nodes。
- 兼容记录先列契约和待验证矩阵，真实HTTP/SSH/native/第三方客户端结果待当前分支实际验证后补充。

## 2026-11-13 — 实施完成与独立验证

- 核心 fixer 完成 `sessions.py` 单一协调器，接通最终四工具，删除旧lease/16/4 semaphore；实现10×5可配容量、共享flight预留、每ID BUSY/idle、局部force与closing资源监督、跨revision原子发布和精确旧对象收尾。
- SSH使用公共create_session及回调捕获通道；结果与terminal分离，terminal涵盖opener/channel/readers/worker和finished审计。全部业务错误通过完整HTTP200 CallToolResult信封；新limits严格校验和退役键拒绝同期交付。
- 核心新增测试：test_session_http.py、test_session_lifecycle.py、test_session_protocol.py、ssh_protocol_support.py；迁移相关既有测试，保留认证/TOFU/过滤/输出/审计/native有效断言。
- 基线审计管道EOF根因：reader已向队列发布结果但线程尚未退出，父进程误杀helper。1.13秒即可复现，排除25秒watchdog；修正夹具并新增确定性回归，未改变产品审计语义。
- 开发中修复：TOFU提交取消所有权、channel-open超时局部收尾、shutdown worker等待、旧接口/样例输出解析等；最终相关测试均通过。
- 实施代理最终 `uv run --locked python -m pytest -ra`：1241 passed、7 skipped，51.99秒；`uv build`和src/tests diffcheck通过。
- 独立test-runner复跑 `uv run --locked python -m pytest`：1241 passed、0 failed、7 skipped，53.83秒；`uv build`生成0.1.0 wheel/sdist；全工作区 `git diff --check`退出0，仅LF/CRLF提示。验证前后HEAD和diff一致。
- 全部跳过为既有Linux/POSIX专属能力；Windows原生事件与loopback HTTP/隔离SSH协议通过，真实外部Linux/Windows目标、Pi-Desktop及安装产物隔离验证未宣称实测（后者属于TASK-013）。
- 完整日志位于session scratch：TASK-012-final-complete-pytest.log、TASK-012-final-complete-build.log、TASK-012-independent-pytest.log、TASK-012-independent-build.log、TASK-012-independent-diffcheck.log；实施报告 TASK-012-implementation-report.md。
- 已安排一次独立只读审查，重点检查状态与资源归属、容量、取消、revision、审计门禁及业务信封。

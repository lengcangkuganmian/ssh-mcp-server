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

## 2026-11-13 — 八条验收证据索引

以下测试均包含在独立运行的1241 passed中；最终验收状态在审查及验收阶段记录。

| 标准 | 实现与测试证据 |
| --- | --- |
| 1 四工具、新ID、健康认证/TOFU、只接受ID | `test_session_http.py:96` 官方SDK四工具/两次新ID/更换HTTP客户端；`:43` 原始HTTP缺错ID/旧name-only/extra零远端副作用；`test_ssh_integration.py:61/:156` 显式认证及TOFU提交门禁。 |
| 2 可配10×5容量、预留/回滚/closing/跨revision | `test_sessions.py:163` 默认10×5/自定2×3；`:387` 60并发在认证屏障时50预留/10立即拒绝；`:193/:220/:242/:414` flight审批/取消/半连接；`test_inventory_sessions.py:86/:110` 跨代/同名重加；`test_session_protocol.py:184` 物理wait_closed仍占额。 |
| 3 同ID立即BUSY、跨ID无旧4/16限制、独立exec | `test_session_lifecycle.py:66` 18个同节点worker在释放屏障前同时入场，同ID拒忙及normal close无取消；`test_session_protocol.py:130` 原串/独立通道/EOF/无PTY/双流大输出。 |
| 4 每ID1800 idle、最终结算重计、15 keepalive、断线与HTTP独立 | `test_sessions.py:312` 假时钟A/B/恰到期/BUSY暂停；`test_session_lifecycle.py:154` finished审计暂停idle；`test_session_protocol.py:154/:184` 真实保活/断线/物理关闭占额；`test_sessions.py:369` 同步dead及旧回调隔离；SDK重连同标准1。 |
| 5 normal/force、三窗口、B隔离、closing保额 | `test_session_protocol.py:24` channel-open/exec确认/accepted迟到返回 × force/timeout/request，共9例真实协议；`test_session_http.py:128/:254` 真实HTTP force及部分输出；`test_session_lifecycle.py:130/:256` started期零exec/顽固reader保额；`test_sessions.py:345` close资格失败与joiner竞争。 |
| 6 metadata保留、身份变化禁入与旧任务排空、跨代/迟到/秘密/native | `test_inventory_sessions.py:26/:61/:86/:110/:133` 8身份字段、metadata、删重加及代际回收；`test_inventory_integration.py:26/:133/:232` Windows原生替换+双隔离SSH、冻结清理归属、拒旧恢复；`test_inventory_reload.py:274/:293` 三审计目的地秘密并集及发布barrier；既有原生监视/TOFU回归。 |
| 7 业务HTTP200完整信封、部分结果、过滤/TOFU/审计、force可返回 | `test_session_http.py:43/:187/:229/:254` 原始HTTP错误矩阵/真实SSH失败/handler-DTO-序列化兜底/部分输出；`test_session_lifecycle.py:97/:187/:223` started回滚零副作用、finished保真warning及后续门禁；`test_commands.py` 真实有界输出/退出/过滤回归；HTTP安全及协议错误保持既有测试。 |
| 8 严格新配置、拒旧迁移、文档样例、同期核心测试 | `test_public_models.py:107`；`test_config_input.py:337/:355` 四退役字段/新旧并存/严格默认；`test_cli.py:415` 安全迁移；`test_examples.py:12/:37` 配置样例及只读SDK；README与compatibility已更新实际验证层级。 |

- 所有测试位置以实施报告记录时为准；新增修复可能移动行号，测试名保持可定位。
- 三协议窗口检查A最多一次exec、确认前停止零exec；B在途及后续均使用同一transport。未收敛时明确closing并保额，放开屏障后opener/channel/process/readers/worker/terminal收敛。
- 不将隔离协议证据解释为真实远端shell、Linux本地原生能力或Pi-Desktop实测；安装产物smoke按TASK-013交付。

## 2026-11-13 — 独立审查与一次定向补齐

- 执行者：code-reviewer-gccode-61sol-xhigh，唯一一次独立只读审查。
- 未发现可静态证明的严重生产代码缺陷；无次要问题或风格建议。
- 发现1项必要验收证据缺口：现有真实断线测试仅空闲ID，迁移中删除旧在途命令真实断线场景，导致验收4/设计M10的在途断线结算缺少直接证据。
- 决策：定向补回显式ID场景，同physical的A/B在途后由真实SSH服务端断线，检查两命令结果、finished恰一次、旧ID失效、不换绑/不重放、显式connect新physical以及旧资源/容量归零。若测试暴露具体缺陷同步最小修复。
- 不再次启动广泛审查，补齐后由test-runner做针对性与全量验收验证。

## 2026-11-13 — 审查问题定向补齐完成

- 执行者：原核心fixer续接，唯一修改 `tests/test_session_protocol.py`，没有生产代码变动或新增skip。
- 新增 `test_real_disconnect_stops_both_inflight_IDs_and_releases_old_physical`（:219），真实SSH服务端断开A/B共用transport，两命令均在途且客户端已读stdout/stderr前缀。
- 严格验证两结果/cancel_reason为EXECUTION_FAILED、部分输出保真、无伪造退出码，finished尝试各一次且started/finished各一条；旧ID拒绝，不隐式connect或换绑。
- 旧finished/finalizers仍在收尾时显式connect新physical成功；旧opener/channel/process/readers/worker/resources/finalizer/ID/reservation/物理额度全部释放，新对象不受旧清理影响；最终关闭新ID后容量归零。
- 服务端精确exec序列 A-inflight、B-inflight、explicit-new各一次，物理连接仅2条，证明不重放。
- 单独新测试：1 passed，0.16秒；protocol + session_lifecycle + lifecycle：85 passed，6.24秒；对应diffcheck通过。没有发现需要修改生产代码的缺陷。
- 日志：session scratch `TASK-012-M10-inflight-disconnect.log`、`TASK-012-M10-protocol-lifecycle.log`。
- 审查报告的唯一必要证据缺口已补齐，无剩余阻塞问题。按本次一次独立审查约定，不再启动广泛复审；进入最终验收复跑。

## 2026-11-13 — 最终技术验收

- 执行者：独立test-runner；受检提交 `4dc8df0`，分支 task/TASK-012，仅TASKS待验收状态未提交。
- `uv run --locked python -m pytest -ra`：收集1249项，**1242 passed、0 failed、7 skipped，55.15秒**，退出0；新增在途真实断线回归包含在全量中，未单独重复运行。
- `uv build`：退出0，成功生成dist/ssh_mcp_server-0.1.0.tar.gz（84225字节）和dist/ssh_mcp_server-0.1.0-py3-none-any.whl（76620字节），未改版本或发布。
- `git diff --check`：退出0，输出为空；96个已跟踪文件SHA-256前后0项内容变化，受检代码稳定。
- 环境：Windows、Python3.14.8、uv0.13.0、pytest9.2.0。
- 7项skip：2项实际Linux PTY；POSIX配置路径；Linux原生目录通知、原生取消/资源、原生控制器/重建；POSIX flock/权限。均既有平台限制，无新增跳过。
- 日志：session scratch `TASK-012-acceptance-pytest.log`、`TASK-012-acceptance-build.log`、`TASK-012-acceptance-diffcheck.log`；快照 `TASK-012-acceptance-before.json`、`TASK-012-acceptance-after.json`。
- 上述八条验收证据索引逐条对应通过的测试，唯一审查缺口已补上真实在途断线；八条技术验收均满足，无剩余实现/测试阻塞。
- 真实外部Linux/Windows目标及Pi-Desktop未实测；Linux本地平台能力待相应runner；产物隔离安装与额外组合故障按TASK-013实施，不宣称本任务已验证这些环境。
- 任务状态为待验收。按AGENTS.md开发流程，呈现可审阅结果后等待用户验收确认，才合并master/删除任务分支/标已完成；本轮不推送远程。

## 2026-11-13 15:18 +08:00 — 用户验收与合并

- 用户明确回复「合并」，确认验收并授权合并。
- 从干净的 task/TASK-012（最终提交 `4f27def`）切换master，以 `--no-ff` 合并，合并提交 `33fe2b3`（`merge: TASK-012 accepted`），无冲突。
- 已比较合并后src、tests、pyproject.toml和uv.lock，与已验收任务分支完全一致；沿用最终1242 passed、7 skipped及构建通过的验证结果，不重复运行未变更代码测试。
- TASKS.md状态更新为已完成，更新时间为2026-11-13；删除已合并任务分支，保留全部任务与合并历史。
- 本次仅本地合并与记录收尾，不推送远程。

# TASK-004 开发历史

## 2026-11-06 10:57 +08:00 — 流程开始

- 执行者：主 agent。
- 用户要求：按要求完成 TASK-004。
- 已读取 TASKS.md、PROJECT_RULES.md、MISTAKE.md；TASK-001～003 已完成，当前无其他进行中的任务。
- 起点：工作区干净，主分支为 master，起始提交 2112607；已从 master 创建 task/TASK-004。
- 范围：同步 execute_command、命令规则过滤、双流输出上限、总截止时间与稳定脱敏错误；不包含后台任务管理及文件传输。
- 设计无需用户单独确认，无 UI。按设计、实施、测试构建、审查、验收流程执行；验收后等待用户确认再合并到 master，不推送远程。

## 2026-11-06 — 设计完成 / 开发中

- 执行者：architect-gccode-61sol-xhigh；主 agent 已读取194行设计文档 agents/designs/TASK-004.md，核对六项验收映射。
- 设计沿用现有 OperationRunner 总截止时间、审计和 SessionManager 租约；增加命令输出快照、双流共享原始字节预算、按流增量解码和按连接代际失效。
- SSH exec 使用原始非空命令、encoding=None、request_pty=False，立即发送 stdin EOF；空串因 AsyncSSH 会发送 shell 请求而返回 INVALID_ARGUMENT。
- 恰等于上限仍允许成功；超限或总超时返回部分输出、稳定错误与标记。通道清理预算1秒，必要时退休对应连接代际，不重试已发送命令。
- CommandData 含 remote_process_may_continue=true；日志只记录脱敏输入与摘要，不持久化 stdout/stderr。
- 无UI、无需求歧义或整体架构实质偏离，无需设计确认；设计阶段未运行构建测试。
- 首次设计代理长时间无进展后停止，续接被工具拒绝；已按机制记录至 MISTAKE.md 并提交552f37e，新的限定范围设计调用已正常完成。

## 2026-11-06 — 实施完成 / 独立验证中

- 执行者：fixer-gccode-61sol-high。实现新增 policy.py、commands.py，扩展 models/ports/ssh/operations/app/mcp_server；README补充命令、过滤、输出与远端进程边界。
- 策略编译黑白两列表，原串search/fullmatch；输入严格且无连接/超时覆盖；SSH exec无PTY、原串且关闭stdin；双流并发消费、共享原始字节预算、增量解码、超时/超限部分结果与固定安全错误。
- OperationRunner可用超时快照并只记录exit_code/partial摘要；原始命令独立执行，日志脱敏副本且不保存输出；开始审计失败不执行，结束失败保留结果并熔断后续调用。
- 第一轮开发反馈720 passed、1 skipped、uv build通过，但报告明确验收缺口，主agent未推进验收，继续要求补齐HTTP→真实SSH、排队/建连/半开超时、连接恢复、代际及reader收敛证据。
- 补齐后开发反馈736 passed、1 skipped、uv build和git diff --check通过；唯一skip为Windows下POSIX flock/权限用例。该结果尚不是独立验收结论。
- 补充测试：test_command_real_http_to_ssh_and_audit、test_command_real_manager_queue_and_shared_connect_deadlines、test_command_half_open_exec_invalidates_and_reconnects、test_command_real_failure_reuse_or_rebuild、test_invalidate_old_generation_does_not_retire_new_generation、test_command_stubborn_reader_released_by_connection_abort。
- 清理修复：先关闭本通道；reader超过1秒预算则失效/abort对应连接，等待reader收敛。runner持续跟踪该操作，关停等待其退出；不声称能硬终止完全无视取消和连接关闭的任意协程。
- 已安排独立test-runner执行locked sync、lock check、全量pytest、版本入口和uv build，并保存本次原始日志/JUnit，不使用开发代理结果代替独立证据。

## 2026-11-06 11:37 +08:00 — 独立验证通过 / 审查中

- 执行者：test-runner-gccode-61sol-medium；主agent已核对原始pytest摘要和build metadata/产物元数据，未自行执行构建测试。
- 五条授权命令均按顺序各一次且exitCode0：uv sync --locked --python 3.14；uv lock --check --python 3.14；uv run --locked python -m pytest -q -rs -o junit_family=xunit1 --junitxml=<scratch>/task004-independent.xml；uv run --locked ssh-mcp-server --version；uv build。
- 全量737项：736 passed、0 failed、0 errors、1 skipped、0 pytest warnings，20.78秒。唯一skip为test_known_hosts.py:1014 POSIX flock/权限需POSIX主机；Windows本轮正常退出，未观察到资源挂起。
- 环境Windows10.0.26300.0 / Python3.14.8 / uv0.13.0；CLI ssh-mcp-server0.1.0。wheel/sdist元数据均Name=ssh-mcp-server、Version=0.1.0、Requires-Python>=3.14。
- wheel SHA256 E12448F2899480EBF96B9C9CD7852BD9E3F1C1FDB5E21FF607398E4CB3031278；sdist SHA256 3AE1CA38C5FFD338140144303A207661E6D969AAE150C47087D9051450791333。构建产物不提交。
- 原始证据：session scratch的task004-independent-{sync,lock,pytest,version,build}.{stdout,stderr,metadata.json}、task004-independent.xml、environment.txt及artifact-metadata.txt。
- runner逐条核对六项验收：原串策略与配置无效正则、真实exec默认shell/无PTY/EOF、双流各220万字节及合计边界/中文/状态、排队与共享建连/半开超时、故障复用或重建/代际/reader收敛、真实HTTP→SSH→审计与稳定错误/文档均有当前通过证据。
- 实机Linux/Windows目标兼容仍属TASK-006；未以loopback代替实机。当前无已知技术阻塞；下一步仅一次只读代码审查。

## 2026-11-06 — 一次代码审查完成 / 定向修复

- 执行者：code-reviewer-gccode-61sol-xhigh，只读审查d28ba4b相对master改动，未运行命令。
- 关键问题1：mcp_server.py:155接收JSON孤立代理字符后，audit.py以ensure_ascii=False编码UTF-8失败并永久熔断审计；需安全JSON转义并验证后续正常操作。
- 关键问题2：ssh.py:132在open_exec首次取消后等待invalidate锁时再次取消，可中断失效，调用方没有channel补清理；需失效流程抵抗重复取消并落定后再传播。
- 关键问题3：commands.py:39对合法utf-16编码但无BOM输出，incrementaldecoder的errors=replace仍抛错；需定义一致替换策略，覆盖无BOM和截断输入。
- 主agent判定三项均为本任务范围内具体缺陷，交原fixer定向修复并补红绿回归；次要问题和优化建议均无。
- 遵循一次审查限制，不启动第二轮广泛审查；修复后由独立runner核对定向回归并重新执行全量构建测试，再逐项技术验收。

## 2026-11-06 — 审查三项缺陷修复完成 / 待验收

- 执行者：原fixer-gccode-61sol-high，第1次定向修复；没有启动第二轮广泛审查。
- 审计：JSON序列化与脱敏之后UTF-8 backslashreplace，孤立代理字符转为合法JSON转义；test_command_surrogate_audit_does_not_trip_http覆盖高/低代理字符、字面转义串与后续正常命令，验证不会熔断。
- 取消：open_exec通过现有_settle等待invalidate落定再传播取消；test_open_exec_repeated_cancel_while_invalidate_locked持有真实manager锁，重复cancel后放锁，验证abort、quota、无重发和新代际正常。
- 解码：依赖BOM的utf-16/utf-32缺少完整BOM时不猜端序，每个保留字节输出一个替换字符；含BOM保持增量解码。test_utf16_bom_and_malformed_output_replacement与test_bom_codec_replacement_is_per_stream覆盖跨块/截断/合计字节上限/双流；README补充说明。
- 新回归先在原实现运行：3 failed、4 passed；修复后同组7 passed；相关命令/会话/审计/HTTP/SSH共143 passed；uv build和git diff --check通过。主agent已核对红灯日志，下一步核对绿灯与独立最终验证。
- 原始证据为session scratch/task004-review-fix-{red,green,related}.log等。修复只涉及本次具体问题，未改动依赖、架构或增加工具。
- 三项具体缺陷由红绿回归收敛；先前736项结果不再作为修复后的最终结论。提交本次修复后，由独立runner对新HEAD重新运行五命令并核对新增回归和六项验收标准。

## 2026-11-06 11:46 +08:00 — 最终技术验收通过，待用户确认

- 执行者：test-runner-gccode-61sol-medium；当前验证提交72c6a3321fbbbfaba22bf11b330ff52c04ac7930，task/TASK-004。主agent已核对原始pytest摘要、五条命令metadata和Git结束状态，只整理证据，未自行运行构建测试或检查业务代码。
- 五命令各重新独立执行一次且exitCode0：uv sync --locked --python 3.14；uv lock --check --python 3.14；uv run --locked python -m pytest -q -rs -o junit_family=xunit1 --junitxml=<scratch>/task004-acceptance.xml；uv run --locked ssh-mcp-server --version；uv build。
- 最新全量748项：747 passed、0 failed、0 errors、1 skipped、0 warnings，pytest21.52秒（JUnit21.276秒）。唯一skip为test_known_hosts.py:1014需要POSIX flock与权限语义；当前Windows无测试失败或观察到的资源挂起。
- 起止HEAD均72c6a33、工作区干净、git diff --check无输出；文件名核对未发现实际配置、私钥、日志或运行产物被跟踪，允许跟踪的示例为.env.example和config.example.json，未读取秘密。

### 六项验收标准核对

| 标准 | 结果 | 当前通过证据 |
| --- | --- | --- |
| 1. 默认黑名单/search，白名单/fullmatch，空规则和无效正则 | 通过 | test_commands.py:96策略语义、:256原始命令先过滤；test_config_resolution.py:341两类无效正则启动校验 |
| 2. 原样命令、默认shell、无PTY，不固定拒绝shell字符 | 通过 | test_ssh_integration.py:455真实隔离SSH捕获空格/管道/重定向/分号/多行原串、PTY缺省与stdin EOF |
| 3. 双流合计原始字节上限、增量解码、退出状态与标记 | 通过 | test_ssh_integration.py:455双流各220万字节；test_commands.py:108上限-1/等于/+1，:121中文跨块、非零/无退出状态；:269起BOM/无BOM/截断/双流解码回归 |
| 4. 排队/建连/执行总时限、部分输出、清理/连接恢复、不重试 | 通过 | test_sessions.py:643队列/共享建连，:668半开超时/取消，:701旧代失效不误关新代，:716 abort后reader收敛；test_ssh_integration.py:533真实SSH超限/超时/取消/读取故障/断连后的复用或重建和不重发 |
| 5. 审计不存输出、脱敏不改实际命令、配置与网关错误隔离 | 通过 | test_ssh_integration.py:492真实HTTP→真实隔离SSH→JSONL；test_commands.py:148结束审计失败/脱敏及开始失败用例；test_http_integration.py:338代理字符不熔断及后续正常调用 |
| 6. 稳定脱敏结果、远端进程可能继续，无后台/查询/停止工具 | 通过 | test_http_integration.py:315严格schema/稳定错误/双格式结果；CommandData remote_process_may_continue；README.md:74及相关段落明确通道关闭不保证进程结束 |

### 三项审查回归的独立证据

- test_command_surrogate_audit_does_not_trip_http：本次JUnit通过；真实HTTP中覆盖高/低代理字符、字面转义串、脱敏和后续正常调用。该回归替换命令服务，不声称孤立代理字符通过真实SSH编码发送。
- test_open_exec_repeated_cancel_while_invalidate_locked：本次JUnit通过；实际manager锁内屏障和重复取消，验证invalidate落定、abort、quota、新代际及不重发。
- test_utf16_bom_and_malformed_output_replacement及test_bom_codec_replacement_is_per_stream：本次JUnit参数化全部通过；UTF-16/32不猜端序、正常BOM/跨块/截断/字节限额/双流独立解码均覆盖。
- 一轮审查发现的三项具体问题已由修复前红灯、修复后绿灯及当前独立全量回归验证解决；未启动额外泛化审查。

### 最终环境、产物和证据边界

- Windows10.0.26300.0 / Python3.14.8 / uv0.13.0；入口ssh-mcp-server0.1.0。wheel和sdist元数据Name=ssh-mcp-server、Version=0.1.0、Requires-Python>=3.14。
- dist/ssh_mcp_server-0.1.0-py3-none-any.whl SHA256：3BC50EDE2969870F132DD37B7C355BE7FD165B23BD9D53A345B0689B97F48B8F。
- dist/ssh_mcp_server-0.1.0.tar.gz SHA256：C6AFA0AA5367BA1E25508963F88A1C4387B5D3BDA897CA17C842E527C0ED9BB4。
- 原始证据目录：C:\Users\charleskang\.pi-desktop\scratch\270a0f93-bdcc-4ac3-83cc-bdb85b8601b6；task004-acceptance.xml，以及task004-acceptance-{sync,lock,pytest,version,build}.{stdout,stderr,metadata.json}、git-start/end.txt、environment.txt、artifact-metadata.txt、hashes.txt。保留之前independent和review-fix红绿日志。
- 仅fixture-owned loopback SSH/HTTP与替身，无生产连接或部署；真实Linux/Windows目标兼容和产物隔离安装仍属TASK-006，未以替身或loopback冒充实机验证。
- 无剩余已知技术阻塞。后续只提交本验收记录，业务代码保持当前验证版本；TASKS.md保留待验收，按AGENTS.md规则等待用户验收确认后才合并master、删除任务分支并标记已完成。不推送远程。

## 2026-11-06 12:27 +08:00 — 用户验收确认 / 合并 master

- 用户明确指示“完成，合并”，确认TASK-004验收并授权合并到实际主分支master。
- 合并前工作区干净，任务最终提交00ea9d9；确认master为任务分支祖先，且业务代码、测试、README、pyproject.toml与uv.lock均与最终独立验证提交72c6a33一致。
- 已切换master，使用git merge --no-ff合并task/TASK-004，合并提交5584f63，无冲突；完整合并树与00ea9d9一致。
- TASKS.md状态更新为已完成，更新时间保持实际本地日期2026-11-06。本次仅合并和更新流程记录，业务代码保持最终747 passed、1 POSIX条件skip、构建通过的验收版本，未重复运行测试或构建。
- 收尾删除已合并的本地task/TASK-004分支，核验验收提交祖先关系、业务内容一致性和master工作区干净；不推送远程，不部署。

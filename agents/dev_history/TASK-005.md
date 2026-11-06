# TASK-005 开发历史

## 2026-11-06 12:29 +08:00 — 流程开始

- 执行者：主 agent。
- 已读取 MISTAKE.md、PROJECT_RULES.md 和 TASKS.md；前置 TASK-001 至 TASK-004 均已完成，没有其他进行中的任务。
- 仓库主分支为 master；初始工作区干净，从 master（b2a9163）创建 task/TASK-005。
- 任务状态更新为「设计中」；本任务仅涉及后端逻辑，调用 architect 产出实现设计。
- 按任务要求交付 upload/download、SFTP 与真实 SCP、路径和链接检查、覆盖协调、失败清理及对应测试。设计需确认为「否」。

## 2026-11-06 — 设计完成

- 执行者：architect-gccode-61sol-xhigh；主 agent 核对验收映射。
- 设计文档：agents/designs/TASK-005.md，覆盖六项验收；无 UI、无整体设计偏离，设计需确认字段为「否」，直接进入实施。
- 关键决策：原生逐文件 SCP + SFTP 元数据；全局传输锁；专属临时文件与无覆盖提交；源链接/reparse 跳过、目标链接拒绝；仅累计已提交文件字节，失败返回部分计数；复用总截止时间、租约和审计。
- 首次宽泛设计调用停止时未产出文件；更换限定范围的新调用完成设计，未尝试续接已停止代理。
- 无真实目标时 Windows 默认 shell/SCP 路径明确待实机核验，不把隔离服务视为实机证据。

## 2026-11-06 — 实施与独立初验

- 执行者：fixer-gccode-61sol-high；独立运行：test-runner-gccode-61sol-medium。
- 实现传输 DTO、OperationRunner 计数审计、共享租约 SFTP/SCP 通道、transfer.py、upload/download 注册和 README 说明；新增传输单元/隔离 SSH 测试并调整既有 HTTP 工具清单断言。
- 核实 AsyncSSH 公开 SCP API 的路径和接收约束后，实现受控原生 SCP ACK/文件头收发，文件内容不走 SFTP；协议模式不回退。
- 实施代理针对性测试 105 passed，相关回归 117 passed；不以此替代独立全量验证。
- 独立运行 uv run --locked python -m pytest -q：799 passed、1 skipped；Windows 跳过 POSIX flock/权限测试。uv build 成功，生成 dist/ 下 0.1.0 wheel/sdist；git diff --check 通过。
- 待集中审查核对：真实中断、无覆盖发布能力不足、清理预算、Windows junction/reparse 证据及 SCP 缺失分类；外部恶意并发写者的强沙箱保证不属于既定范围。
- 未连接真实目标；Windows 默认 shell/SCP 中文空格路径及 SFTP 路径映射仍待实机核验。

## 2026-11-06 — 集中审查与定向修复

- 执行者：code-reviewer-gccode-61sol-xhigh；主 agent 接收唯一一次广泛审查结果，打回 fixer 定向修复，状态回到「开发中」。
- 六个关键问题：SFTP 文件关闭无界等待；反斜杠远端路径绕过父级链接检查；尾随斜杠改变源链接及新目录根语义；提交回复等待期间取消会漏计；SFTP VERSION 握手取消泄漏半通道；非 127 的明确 SCP 缺失表现分类不完整。
- 补证据要求：真实本地 junction/递归链接、祖孙目录竞争、无覆盖提交能力不足、真实内容通道中断、关闭和提交期间取消。
- 次要问题：README 应把 reparse 检查保证限定本地，并说明远端 SFTP v3 属性边界。真实 Windows SSH 目标兼容待实机核验单独记录，不冒充自动化证据。
- 决策：修复以上具体问题并定向测试；不重启广泛审查。随后由独立运行代理核验回归触发场景、全量测试与构建。

## 2026-11-06 — 审查问题修复完成

- 执行者：fixer-gccode-61sol-high；主 agent 根据具体修复及回归结果推进，不再次启动广泛审查。
- 关闭/握手：显式 SFTP 文件关闭受清理预算与 shutdown deadline 约束，超时失效租约；SFTP 握手未交接所有权时取消/异常使连接代际失效。test_stalled_sftp_io_and_close_bounded、test_sftp_handshake_cancellation_invalidates_lease 覆盖基本故障；test_sftp_version_stall_retires_generations_and_recovers 使用真实服务抑制 VERSION，连续三次超时回收后可重新建连；test_stalled_close_recovers_real_manager_and_transfer 注入文件句柄 CLOSE 阻塞，使用真实 SessionManager 验证后续传输成功。
- 路径：副作用前拒绝远端反斜杠路径，去除非根尾斜杠；test_remote_path_normalization_and_backslash_rejection 及两协议目录集成覆盖精确根。test_remote_symlink_metadata_full_transfers 以服务端 lstat 替身模拟 Linux 链接元数据，其余网络和两协议数据传输真实，覆盖源根尾斜杠、递归跳过及目标父/根/叶拒绝。
- 提交：发布和计账使用受保护有界阶段；确认超时或连接丢失时标记结果不确定，不错误声称零副作用。test_commit_reply_delayed_preserves_counts、test_commit_timeout_reports_uncertain_and_invalidates 验证计数与不确定状态。
- 协议：SCP 缺失分类覆盖 127、9009、明确缺失诊断及普通 exit 1 的区分，test_probe_missing_classification；不输出底层诊断。
- 其他证据：真实本地 junction、祖孙路径竞争、无覆盖提交能力不足及真实 SFTP/SCP 内容传输中断测试已补；README 限定本地 reparse 保证，说明远端 SFTP v3 元数据限制及正斜杠路径要求。
- 最新定向组：tests/test_transfer.py、tests/test_transfer_integration.py、tests/test_sessions.py、tests/test_ssh_integration.py 共 116 passed、0 skipped。
- 六个审查触发情形已有修复和对应回归证据；进入待验收，调用独立运行代理重新全量测试和 uv 构建。

## 2026-11-06 — 最终独立验收

- 执行者：test-runner-gccode-61sol-medium；主 agent 根据最新测试报告整理证据。
- 验证代码提交：2167ca8；此后仅任务状态和本开发历史更新。
- uv run --locked python -m pytest -q：820 项，819 passed、0 failed、1 skipped。唯一跳过为 tests/test_known_hosts.py:1014 的 POSIX flock/权限测试，Windows 不适用；所有新增传输触发测试均执行通过。
- uv build：成功，版本 0.1.0，产物 dist/ssh_mcp_server-0.1.0.tar.gz 和 dist/ssh_mcp_server-0.1.0-py3-none-any.whl。git diff --check：成功。

| 验收 | 最终证据及结果 |
| --- | --- |
| 1. 双向单文件、目录、空目录、哈希、路径、精确根及 recursive | tests/test_transfer_integration.py:19 的 test_real_bidirectional_directory_and_binary 使用隔离 SSH 服务真实两协议传输，覆盖中文空格和二进制哈希、空目录、精确根及尾斜杠；tests/test_public_models.py:86 覆盖 Windows 本地绝对路径。自动化通过。 |
| 2. 默认拒绝覆盖、显式覆盖、目录合并及类型冲突 | test_real_bidirectional_directory_and_binary 的覆盖、合并及类型冲突断言（tests/test_transfer_integration.py:57）通过，保留既有目标数据。 |
| 3. 链接/reparse、越界条目、清理及部分计数 | test_windows_junction_source_and_target 实际创建本地 Windows junction，未跳过；test_remote_symlink_metadata_full_transfers 模拟远端 Linux lstat 链接属性，其余网络真实，覆盖源根/递归/尾斜杠及目标父/根/叶；test_malicious_enumeration_stops_before_path_join、文件头及部分计数测试通过。 |
| 4. 真实 SCP、SFTP 元数据辅助、无回退及缺协议 | 两协议集成中 SCP 模式禁用 SFTP 数据 read/write；test_protocol_missing_is_not_a_fallback、test_probe_missing_classification 覆盖缺子系统及 127/9009/明确缺失诊断与普通失败的区分。通过。 |
| 5. 逐文件 SCP、同服务协调、无覆盖发布与能力不足 | 集成覆盖同目标并发及 /ancestor 与 /ancestor/child 的父子路径交叉；test_unsupported_no_overwrite_publish_cleans_temp 注入 rename 不支持，验证失败和暂存清理。实际并发证据为父子层级，不将先前所述「祖孙」解释为额外跨两层实测；已满足已有文件和服务内重叠路径协调的验收要求。 |
| 6. 总超时、真实中断、清理、竞态、无重试及隔离 | test_disconnect_during_payload 在真实 SFTP/SCP 内容通道中断开连接；超时/取消、提交回复延迟/确认不确定、阻塞 IO/CLOSE、VERSION 握手回收重建及后续恢复测试全部通过；审计回归确认不保存 payload，无副作用自动重试。 |

### 证据边界与待核验项

- 本地实际开发/测试环境为 Windows；Linux 链接属性由受控 SFTPServer.lstat 替身模拟，不能称为真实 Linux SSH 目标验证。
- Windows SFTP v3 服务端可能把远端 junction/reparse 报为普通目录，无法由缺失的协议属性识别全部类型；本地 reparse/junction 保守检查有实测。README 已明确限制。
- 尚无真实 Windows SSH 目标，默认 shell、SCP 中文/空格路径及 SFTP 路径映射保留「待实机核验」，后续目标兼容证据属于 TASK-006 范围；不以隔离服务结果推断实机兼容。
- 远端路径使用正斜杠；无法安全检查/表达的路径明确拒绝。连接断开或提交确认预算耗尽可能使最终发布结果不确定，结果标记该边界；不承诺完整目录事务或对任意外部写者的强原子保证。

### 交付状态

- 已完成实现、一次集中审查后的定向修复、独立全量测试与构建。状态「待验收」，分支 task/TASK-005。
- 按 AGENTS.md 的验收合并要求等待用户确认；确认后合并到项目实际主分支 master 并删除任务分支。尚未合并或推送。

## 2026-11-06 16:36 +08:00 — 用户验收确认与合并

- 用户明确确认「完成，合并」，验收通过。
- 主 agent 在工作区干净、任务分支为 f13886a 的前提下，切换到 master 并执行 git merge --no-ff task/TASK-005；合并成功，无冲突，保留任务提交历史。
- TASKS.md 状态更新为「已完成」，更新时间为 2026-11-06。
- 验证沿用最终独立验收结果：819 passed、1 个 Windows 不适用的 POSIX 测试跳过，uv build 成功；本次合并无代码冲突或额外业务修改，不重复运行测试。
- 完成记录提交后删除已合并的本地任务分支，并核对 master、合并包含关系和工作区状态；不推送远程。
- 真实 Windows SSH 目标兼容待核验及远端 SFTP v3 reparse 属性边界保持既有记录。

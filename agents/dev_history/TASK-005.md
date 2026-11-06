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

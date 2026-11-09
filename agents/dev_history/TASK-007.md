# TASK-007 开发历史

## 2026-11-09 10:12 +08:00 — 流程开始

- 执行者：主 agent。
- 用户要求：按要求完成 TASK-007。
- 已读取 MISTAKE.md、PROJECT_RULES.md 和任务六项验收标准；前置任务均已完成，无其他活动任务。
- 工作区起始干净；项目主分支为 master，已从 master 创建 task/TASK-007。
- 状态进入「设计中」，由 architect 产出 agents/designs/TASK-007.md；本任务不涉及 UI，设计无需单独确认。
- TASK-005/006 的设计索引在当前基线已符合验收标准第 6 项，后续直接核验证据，不改动已完成任务内容。

## 2026-11-09 10:22 +08:00 — 设计完成

- 执行者：architect-gccode-61sol-xhigh；产出 agents/designs/TASK-007.md，覆盖六项验收，无 UI、无整体架构偏离或待确认歧义。
- 决策：源父级逐级预检且不规范化抹掉链接组件；明确 SFTP 能力拒绝保留健康代际；SCP opener 由租约持有，取消时精确退役并接管迟到 process。
- 决策：本地阻塞 I/O offload 并等待真实 worker 收尾；接管副作用后再清理。旧代际不可用时，释放旧租约后可单次取得正常清理租约，只删除本次 owned 暂存，不重发传输。
- 边界：业务 deadline 停止新动作，取消传播可等待已启动系统调用；无法确认远端提交/清理标记 partial，不保证远端任意进程死亡。
- 独立基线：Windows Python 3.14.8；uv run pytest -q 为 832 passed / 1 skipped（POSIX 文件锁权限专用）；uv build 成功生成 0.1.0 wheel/sdist。
- 调度错误已按错题本要求记录并单独提交 4e1d9e7，不影响实现或验证。

## 2026-11-09 — 实施交付，独立验证中

- 执行者：fixer-gccode-61sol-high；未提交，未修改流程受限文件。
- 新增 src/ssh_mcp_server/local_io.py：单 worker 所有权、deadline/AnyIO/重复取消、迟到句柄接管、短写、128 KiB 分块及 128 项目录批次。
- 修改 ssh.py：SFTP 明确能力拒绝保留健康代际；SCP opener 在 pending/迟到取消时精确退役并 join，统一覆盖 probe/-t/-f。
- 修改 transfer.py：源父链在目标副作用前逐级预检并复查；本地阻塞 I/O 异步托管；owned 暂存台账和必要单次清理租约；确认发布先计数，未知副作用保留 partial，不重发传输。
- 测试覆盖：新增 test_local_io.py；扩充 transfer、transfer_integration、sessions、gateway_integration，含真实 Windows junction、隔离 AsyncSSH 缺 SFTP、SCP 三阶段 pending、慢 I/O 并行推进/清理顺序、真实 HTTP 与审计资源收尾。
- README.md 与 docs/compatibility.md 更新实际行为与证据，模拟远端元数据及未连接实机均明确标注。
- 实施代理自测：uv run --locked python -m pytest -q -rs -o junit_family=xunit1 --junitxml=<scratch>/task007-final-tests.xml，975 passed / 1 skipped，40.25 秒；uv build 成功，wheel/sdist 均含 local_io.py；git diff --check 通过。
- 当前由独立 test-runner 重新验证全量、构建和验收映射，测试通过后进入审查。

## 2026-11-09 — 独立测试通过，进入审查

- 执行者：test-runner-gccode-61sol-medium；独立日志 task007-independent-tests.log 显示 975 passed / 1 skipped，39.90 秒，唯一跳过为 Windows 不适用的 POSIX flock/权限测试。
- 锁定环境全量命令：uv run --locked python -m pytest -q -rs -o junit_family=xunit1 --junitxml=<scratch>/task007-independent-tests.xml；uv build 生成 wheel/sdist 成功。
- 主 agent 据独立结果提交实施阶段；随后由 code-reviewer 进行一次聚焦审查，问题修复与针对性复验按实际发现执行。

## 2026-11-09 — 独立验收证据映射

独立 test-runner 完成六项映射，以下所列测试均在本次 JUnit 中执行通过；当前尚待审查及验收阶段最终复跑。

| 验收 | 证据与结果 |
| --- | --- |
| 1. 双向双协议源父链拒绝先于目标副作用 | tests/test_transfer.py:262 的 test_source_parent_rejected_before_any_target_action 覆盖 16 组合且目标动作/计数为 0；test_local_parent_keeps_link_evidence、test_remote_parent_keeps_link_evidence、test_windows_parent_anchor_order 覆盖点组件、驱动器/UNC。tests/test_transfer_integration.py:185 实际 Windows junction，两协议正常父链上传哈希成功；:387 明确模拟远端 symlink 元数据并验证两协议下载拒绝；:870 父链变化停止后续项。 |
| 2. SFTP 能力拒绝保留健康代际 | test_real_missing_sftp_preserves_parallel_exec_generation（transfer_integration.py:451）真实隔离 SSH 缺子系统，两协议各重复双向请求，handle/connection 同对象且仅一次建连，并行/后续 exec 成功、额度归还；gateway_integration.py:339 真实 HTTP/SDK 复验；原有 handshake/version stall 退役恢复继续通过。 |
| 3. SCP pending 收敛、不重发、恢复 | test_real_scp_pending_open_converges_and_recovers（transfer_integration.py:506）三阶段 × cancel/timeout × channel-open/accepted 共 12 项，检查 opener、连接、真实 channels/受控 handlers、暂存、租约/额度与恢复；sessions.py:813 的 6 项迟到/同轮取消/manager 锁测试检查精确代际；transfer_integration.py:774 覆盖清理连接失败/remove 确认丢失/stopping 的 partial 与无 payload 重试。 |
| 4. 本地 I/O deadline、取消、并行与清理所有权 | test_local_io.py 共 50 项，含 11 动作 × 3 取消模式 33 项、排队 worker、迟到 fd、短写、目录游标、异常；transfer_integration.py:615 共 28 慢 I/O 组合，检查 heartbeat、并行 exec、屏障前无抢跑清理/finished/额度释放，释放后零资源及计数；gateway_integration.py:397 两协议真实 HTTP 慢写关停，恰一 started/finished。 |
| 5. 全量契约与构建 | 20 个模块全量：975 passed、1 POSIX skipped、0 failed/errors，39.90 秒；命令、双协议、HTTP/Bearer/Origin/脱敏、审计、TOFU/额度均回归。uv build 成功，Python zipfile/tarfile 确认 wheel/sdist 含 local_io.py；git diff --check 退出码 0。 |
| 6. 设计索引 | TASKS.md:131 和 :151 分别链接 agents/designs/TASK-005.md、TASK-006.md，目标均存在，基线已正确无需改动。 |

- 独立原始证据位于本会话 scratch：task007-independent-tests.log、task007-independent-tests.xml、task007-independent-build.log。
- wheel 62,278 字节；sdist 55,134 字节；Python 3.14.8 / Windows AMD64。
- 证据边界：真实本地 junction 已执行，远端 symlink 元数据含明确模拟；未连接外部 Linux/Windows 实机。不能从受控 handler 收敛推断任意目标进程必然死亡；永久内核 I/O 和不可达远端删除仍保留文档边界。仅检查包成员，未重复 TASK-006 双产物隔离安装。

## 2026-11-09 — 审查发现与定向修复

- 执行者：code-reviewer-gccode-61sol-xhigh，一次静态只读审查 master→07a632a 的业务 diff。
- 必须修复 P2（验收 4）：local_io.py:107,198 中 worker 内复合动作缺少步骤间停止检查；download preflight 的末次 lstat 阻塞时被取消/超时，返回后仍可能 os.open 创建暂存；阻塞 write 返回短写后仍可能继续下一 write。
- 定向修复：preflight 后/open 前及每次 write 前检查 stopped 和原 deadline；保留迟到 fd 接管/关闭，新增 cancel/timeout 组合屏障测试，断言零创建和无第二写入。
- 其余审查重点未发现关键问题或实质验收遗漏；非阻塞建议无。交由 fixer 修复并由 test-runner 验证，不另启宽泛审查。

## 2026-11-09 — 审查问题修复完成

- 执行者：fixer-gccode-61sol-high，第 1 次定向修复，仅修改 local_io.py 与 test_local_io.py。
- 根因：worker 入口检查不足以保护内部复合步骤；已在 preflight 后/os.open 前，以及每次短写 stream.write 前检查 stopped 与原 deadline，cleanup 与迟到 fd 接管路径保留。
- 新增 test_stop_during_worker_blocks_next_file_action，两个动作边界 × cancel/timeout/AnyIO 共 6 项；原实现 6 failed（命中零创建/无第二写入断言），修复后通过。
- 定向测试命令：uv run --locked python -m pytest -q tests/test_local_io.py tests/test_transfer.py tests/test_transfer_integration.py --tb=short；189 passed，12.52 秒。
- 修复后全量：981 passed / 1 POSIX skipped，40.96 秒；git diff --check 通过。scratch 证据 task007-p2-red.log、task007-p2-related.log、task007-p2-full.log/xml。
- 唯一必须修复项已用复现/通过证据关闭；不重复宽泛审查。进入待验收，由独立 test-runner 对当前最终代码重新运行全量、构建及打包成员检查。

## 2026-11-09 — 最终独立验收通过，等待用户确认

- 执行者：test-runner-gccode-61sol-medium；验证代码提交 30c25cfb24ae60431d9893359d08a17da7eb120b，主 agent 只整理本报告，不自行执行验收检查。
- 最终命令：uv run --locked python -m pytest -q -rs -o junit_family=xunit1 --junitxml=<scratch>/task007-acceptance-tests.xml；981 passed、0 failed、1 skipped，39.28 秒（墙钟 40.48 秒），退出码 0。
- 唯一跳过 tests/test_known_hosts.py:1014，POSIX flock/权限在 Windows 不适用；本次测试/构建/diff 检查无警告。
- 独立核对审查小 diff 与 6 项屏障回归，preflight 后不创建、首次短写后不追加，cancel/timeout/AnyIO 均通过，worker/句柄/清理顺序符合要求。此前六项验收映射保持有效，未发现阻塞项。
- uv build 成功；wheel 62,288 字节、sdist 55,157 字节。两个包内 local_io.py 与当前源码逐字节相同，SHA-256 为 af8e4977e4b28fb5bb1bffb17f01ad067005b0a7a5eaeadbb70966334dc012a5。git diff --check 退出码 0。
- 最终 scratch 证据：task007-acceptance-tests.log/xml、task007-acceptance-build.log、task007-acceptance-members.log、task007-acceptance-diff-check.log。
- 已完成实现、独立全量回归、构建、一次审查及唯一问题修复，六项验收均有对应证据。任务保持「待验收」；用户确认后才合并 master、删除任务分支并标记已完成。不推送远程。
- 尚未覆盖的外部实机和远端/内核边界沿用上文记录及 README/docs/compatibility，不作为本次受控验收的已验证承诺。

## 2026-11-09 13:32 +08:00 — 用户验收确认与合并授权

- 用户明确确认：「完成，合并」。
- TASK-007 状态更新为「已完成」，更新时间为 2026-11-09；此前最终独立验证为 981 passed / 1 skipped，构建通过。
- 将本次验收记录随任务分支提交，以 --no-ff 合并至项目主分支 master，保留任务历史，并删除已合并的 task/TASK-007 分支；不推送远程。
- 本次仅更新流程记录和执行 Git 收尾，不修改业务代码；沿用已完成的独立验收结果，不重复运行测试。

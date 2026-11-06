# TASK-003 开发历史

## 2026-11-06 08:56 +08:00 — 流程开始 / 设计中

- 执行者：主 agent。
- 用户要求：按要求完成 TASK-003。
- 已读取 MISTAKE.md、PROJECT_RULES.md、TASK-003 六项验收标准和前置任务完成记录。
- 初始工作区干净；TASK-001、TASK-002 已完成，无其他进行中任务。
- 遵循实际主分支 master，从 c5b0d54 创建 task/TASK-003，不创建 main。
- 任务只有后端程序逻辑，设计需确认：否；由项目指定 architect 完成实现设计，再由 fixer 实施、test-runner 独立验证、code-reviewer 一次只读审查，最后重新验证并逐项整理证据。
- 范围仅 SSH 认证、会话租约/复用、TOFU、并发/超时/回收、生命周期和隔离测试；不提前实现命令与传输工具。
- 不访问生产节点；隔离 SSH 测试只允许本机临时服务，运行状态及测试凭据不进入 Git。
- 继承用户在前置任务中关于初版发布后人工功能验收、后续新 TASK 迭代的安排；技术验收仍逐项执行。合并按已有明确授权范围和项目流程判断，不推送、不部署。

## 2026-11-06 — 设计完成 / 开发中

- 执行者：architect-gccode-61sol-xhigh；设计文档 agents/designs/TASK-003.md，共474行，主 agent 已阅读并核对六项验收映射。
- 本地 AsyncSSH 2.24.1 源码核验：密码节点 client_keys=None；config=None、agent_path=None 等关闭带外身份；truthy 空信任三元组驱动真实公钥回调，认证和提交全部成功才发布连接。
- 会话按 Node 管理代次/租约，信任按规范化配置 host/port 管理；端点锁覆盖握手认证至提交，写锁合并最新快照；固定代次与各调用绝对deadline。
- 状态为版本化严格JSON，永久独立lock文件持有真实OS排他锁；同目录临时文件flush/fsync/close后replace；取消须等已开始线程落定后同步内存再传播。
- 无需求歧义或整体架构实质偏离，无UI，无需用户确认；未运行测试构建或连接SSH网络。
- 实施分为两个独立写入范围：known_hosts.py及对应测试；ssh/会话、生命周期、网络fixture及其他测试。两者按设计接口对接，不并发修改同一路径。
- 基线522项测试结果仅来自前置任务；本任务尚未执行验证，后续由独立runner出具当前代码证据。

## 2026-11-06 — 实施与独立验证通过 / 审查中

- 执行者：两名 fixer-gccode-61sol-high 分别完成状态模块与会话集成；test-runner-gccode-61sol-medium 独立验证。主 agent 整理报告并核对原始pytest/元数据/命令结果文件，未自行运行构建测试。
- 状态实现：Endpoint/HostKeyPin、严格JSON v1、Windows msvcrt/POSIX flock永久锁文件、端点锁与提交写锁、原子替换及取消线程落定；tests/test_known_hosts.py 121通过、1平台条件跳过，含真实子进程排他与退出释放。
- 会话实现：observer真实握手/认证/失联、每Node singleflight与代次、租约及Node→global额度、绝对deadline、半连接清理、同锁空闲回收、共享关闭期限；ports/runner注入及app反序生命周期、安全错误和日志边界。
- 测试隔离：仅fixture-owned数字127.0.0.1临时SSH端点，socket/公开loop入口和Windows Proactor相关路径防护；退出关闭所有已接受连接，普通/HTTP-only/async_runtime仍禁止SSH。真实SSH21项、会话替身30项，并补生命周期/operations/隔离回归。
- 实施中修复回收与shutdown交错、取消及截止点边界；实施代理最终全量705 passed、1 skipped。仅将独立runner最新结果作为阶段证据。
- API纠正：AsyncSSH2.24.1显式client_keys列表仍可能构造agent；统一connect(client_keys=None)，通过observer.public_key_auth_requested()一次性返回冻结私钥。真实认证中禁止agent工厂、默认key loader与用户SSH文件读取的测试通过。architect已同步设计§2.2/§6.1/测试矩阵；同一安全要求的API纠正，无整体架构偏离。
- 独立runner五命令均exitCode0：uv sync --locked --python 3.14；uv lock --check --python 3.14；uv run --locked python -m pytest -q -rs -o junit_family=xunit1 --junitxml=<scratch>/task003-independent.xml；uv run --locked ssh-mcp-server --version；uv build。
- 最新全量706项：705 passed / 0 failed / 0 errors / 1 skipped，16.91s，pytest无warnings。唯一skip为tests/test_known_hosts.py:1014 POSIX flock/权限需POSIX主机，本轮Windows未实测。
- 环境Windows11 x64 / Python3.14.8 / AsyncSSH2.24.1 / uv0.13.0；CLI ssh-mcp-server0.1.0。sync仅hardlink退回复制性能提示，不影响成功；git diff --check exit0，设计文档仅Git换行转换提示。
- 构建产物：dist/ssh_mcp_server-0.1.0-py3-none-any.whl（44943bytes，SHA256 EC5F3D5BE7FDDC4539C057C486DDC238D9CB62F67801DE402FABF4082EDFEA03）；sdist ssh_mcp_server-0.1.0.tar.gz（39655bytes，SHA256 124F16BF383AC921B568F9FE92AF3CE9500476446F8E37032BD6D710F2D5DE28）。产物不入Git。
- 原始证据：session scratch/task003-independent-{01-sync,02-lock-check,03-pytest,04-version,05-build}.log及各result.json、task003-independent.xml、metadata/artifact-metadata日志。
- 六项标准均有当前测试证据映射；Windows OS排他已实测；真实Windows/Linux目标兼容仍属TASK-006，不把loopback当作实机证据。未发现本任务技术阻塞。
- 提交实施后进行一次只读审查，关注认证来源、TOFU发布、取消提交一致性、代次/租约回收与shutdown及隔离fixture。最终验收再独立运行构建和全量测试，不推送、不部署。

## 2026-11-06 — 一次审查完成 / 定向修复

- 执行者：code-reviewer-gccode-61sol-xhigh；审查028315a相对master完整改动，只读未运行命令。
- 发现1项P2关键行为缺陷、无P1/次要问题/优化建议：ssh.py:236在已成功flight的原等待者尚未执行完_leave_flight时，连接handle失效，新调用移除旧handle却仍加入已完成旧flight，继承旧handle并返回SSH_CONNECT_FAILED，未尝试新建连接。
- 主 agent 判定属于TASK-003失联后重连契约，打回fixer定向修复；测试须在原_leave_flight实际逻辑之前设屏障，断开已发布handle后开始新acquire，证明第二工厂调用成功且旧代收尾不影响新代。
- 其余认证/握手/持久化发布、别名信任、提交取消一致性、额度/回收/退出、安全错误及隔离边界无具体问题。
- 遵循一次审查限制，不启动新的广泛审查；fixer修复后由独立runner执行回归、全量测试与构建并核对具体缺陷证据。

## 2026-11-06 — 审查缺陷定向修复完成 / 待验收

- 执行者：原fixer-gccode-61sol-high；仅修改ssh.py与test_sessions.py。
- 修复：选择flight时排除已成功完成、但结果handle已失效或不再是当前缓存的旧代，新增5行；旧等待者保留自身flight引用按identity收尾。不新增同一acquire内的失败重试，保留abandoned清理规则。
- 新回归test_S5_disconnect_before_old_waiter_leaves_flight_reconnects在实际_leave_flight逻辑之前阻塞原等待者，确认已登记租约和旧flight引用；断开handle后第二acquire建立第二连接；放行旧代并释放旧租约后新缓存/租约不受影响，Node与global额度最终完整。
- 红绿证据：旧实现新增用例1 failed（SSH_CONNECT_FAILED）；修复后1 passed；完整test_sessions.py 31 passed；两文件git diff --check通过。
- 原始日志：scratch/task003-p2-{red,green,sessions}.log。未做第二轮审查，按一次审查限制以定向复现/回归证据收敛具体问题。
- 本次修复后尚未运行全量/构建，不能沿用先前705项作为最终结论；提交审查修复后由独立runner对新HEAD重新运行五命令、全量及新增竞态回归，逐项核对验收标准。

## 2026-11-06 — 最终技术验收通过，待用户确认

- 执行者：test-runner-gccode-61sol-medium；验证HEAD 939dd13a6595a2cdf1d028e1db46c666efb9dc4e，task/TASK-003。主 agent已核对原始pytest摘要、五条命令result.json及metadata/JUnit统计，不自行运行构建测试或检查业务代码。
- 重新独立执行五命令全部exitCode0：uv sync --locked --python 3.14；uv lock --check --python 3.14；uv run --locked python -m pytest -q -rs -o junit_family=xunit1 --junitxml=<scratch>/task003-acceptance.xml；uv run --locked ssh-mcp-server --version；uv build。
- 全量707项：706 passed / 0 failed / 0 errors / 1 skipped / 0 pytest warnings，16.33s；未过滤marker，未重复测试。本次不沿用修复前705项结果。
- 唯一skip为POSIX flock/0600真实权限条件测试（test_known_hosts.py:1014）；当前Windows下无失败、无挂起、无技术阻塞，sync亦无hardlink警告。
- 当前测试族：真实SSH21/21、会话31/31、known_hosts121通过+1平台skip、生命周期29/29、operations10/10、HTTP集成27/27；前置配置、公开模型、认证、审计与HTTP安全回归均包含在全量中。

### 六项验收标准核对

| 标准 | 结果 | 当前证据 |
| --- | --- | --- |
| 1. 三类认证、认证失败/超时/重连，无隐式本机身份 | 通过 | test_ssh_integration.py:57三类真实认证及冻结私钥，禁止默认key/agent/用户SSH文件；:106认证顺序/拒绝；:264、:341超时/断开重连；test_sessions A3参数检查 |
| 2. singleflight、等待者取消隔离、失败重试、半连接与租约/回收竞争 | 通过 | test_sessions.py:146、:177、:198、:216、:247、:291、:306、:388；新增:579覆盖旧成功flight未收尾且连接已死时的新调用重连，31项全部通过 |
| 3. 实际握手、认证后持久化再发布、重启复用、换key及别名拒绝 | 通过 | test_ssh_integration.py:127无效签名/none不落pin；:152认证/提交双屏障；:201重启/同算法和不同算法换key/别名拒绝；:314失败认证不固化信任 |
| 4. 别名/多端点并发、原子提交、坏状态/写失败、第二写者及保存失败不使用 | 通过（Windows） | test_ssh_integration.py:232、:358并发保存，:179真实认证后replace失败不发布；test_known_hosts.py:205、:298、:372、:481、:581损坏/合并/写故障/原子性/取消；:913、:949、:963真实Windows同进程/跨进程排他及退出释放；POSIX实测未运行 |
| 5. 全局/节点额度、总截止期/建连限时、空闲回收、取消与退出释放 | 通过 | test_sessions.py:344、:367、:388、:419、:443、:505、:532、:558；test_lifecycle.py:314反序清理与日志保护；test_ssh_integration.py:413真实提交中重复取消仍落定 |
| 6. 隔离SSH及替身，公开错误/日志不泄露，不连接生产 | 通过 | test_ssh_integration.py:288网络guard自检及:382真实失败结果/JSONL/stderr；test_sessions.py:469底层payload隔离；test_lifecycle.py:314、:363、:371日志/marker隔离；fixture仅注册数字loopback临时端点 |

### 审查P2回归与证据边界

- 新增test_S5_disconnect_before_old_waiter_leaves_flight_reconnects在当前JUnit中执行通过（tests.test_sessions，line578，0.008s，无failure/error/skip）。runner确认gate在旧_leave_flight实际逻辑前，旧flight仍在entry且pending claim未退出；observer.dead=true但is_closed=false时新acquire工厂次数2，新handle在旧等待者/租约收尾后仍开放且保持当前缓存，最终额度完整。具体P2已由红绿及独立当前回归证据解决，未重启第二轮广泛审查。
- 资源结论限测试明确断言：真实SSH fixture关闭listener及所有接受连接、移除许可；manager关闭后tasks/leases/handles集合为空，再关闭store。未做外部抓包或宣称任意系统故障下的全局资源/网络保证。
- 未读取生产配置或连接生产节点。loopback AsyncSSH不替代真实Linux/Windows目标兼容证据；该部分仍属TASK-006。Linux/POSIX flock/权限尚未实测，已明确记录，不作为Windows交付阻塞。
- runner起止均939dd13、工作区干净、git diff --check exit0；Git文件名核查仅有允许跟踪的.env.example/config.example.json，无实际配置/私钥/日志/运行产物被跟踪，产物及代表性运行路径忽略规则生效。
- 环境Windows11 x64（10.0.26300）/CPython3.14.8/AsyncSSH2.24.1/uv0.13.0；CLI ssh-mcp-server0.1.0。

### 最终产物与原始证据

- dist/ssh_mcp_server-0.1.0-py3-none-any.whl：45004bytes，SHA256 07DC274D8C9708D565C8EED6A05A38C7736C01B007D97B6425BCB5C299506E0D。
- dist/ssh_mcp_server-0.1.0.tar.gz：39709bytes，SHA256 E00CCFD646506C15DD709E1ED2E1BF707300C25EACCDD03702C64ED14F0677B9。
- 两产物元数据均确认Name=ssh-mcp-server、Version=0.1.0、Requires-Python>=3.14，未额外做产物隔离安装（TASK-006）。
- 证据目录：C:\Users\charleskang\.pi-desktop\scratch\9336c88c-d867-419e-bcf7-4b9db881fd6a。文件task003-acceptance-{01-sync,02-lock-check,03-pytest,04-version,05-build}.log及各result.json、task003-acceptance.xml、task003-acceptance-start.log、task003-acceptance-metadata.log；保留之前independent与P2红绿日志。
- 此后只提交本验收记录，不改业务代码。TASKS.md保持待验收；依项目AGENTS.md验收确认规则，等待用户确认后才合并master并标记已完成。不推送、不部署。

## 2026-11-06 10:54 +08:00 — 用户验收确认 / 合并 master

- 用户明确指示“验收合并”，授权完成TASK-003验收收尾并合并实际主分支master。
- 合并前工作区干净，task/TASK-003最终验收提交e1f3f9b包含全部流程记录；已确认其src/tests/README.md/pyproject.toml/uv.lock与最终测试提交939dd13一致，master为任务分支祖先。
- 从task/TASK-003切换master，以git merge --no-ff合并，合并提交bf74b28，无冲突；完整合并树与e1f3f9b一致。
- TASKS.md状态更新为已完成；更新时间保持实际本地日期2026-11-06。此次仅合并及更新流程记录，业务代码保持最终706 passed、1 POSIX条件skip及构建通过的验收版本，未重复运行测试或构建。
- 收尾删除已合并的本地task/TASK-003分支，核验验收提交祖先关系、业务内容一致性及master工作区干净。不推送远程，不部署。

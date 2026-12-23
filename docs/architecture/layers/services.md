# services 层内细则

> 2026-11-01 从 src/pulseloop/services/AGENTS.md（26ab730）逐字搬来，仍然有效；改本层前读相关节，改了规则在这里改。长期规则见 ARCHITECTURE.md，层的入口见 src/pulseloop/services/AGENTS.md。

## 改动规则细则（原"改动规则"下定下的语义）

### 运行语义（2026-10-09 起，审计后修订）
- K 线入口预检（2026-11-02）：run 先拒绝 .gitmodules/160000（BAD_REPO），再预检作者和提交者身份；两者失败均不建运行目录。节点 gitlink 是 invalid_output，runtime 在路径越界裁决前清除新增 gitlink，并取回它覆盖的文件；细则与限制见 runtime 层细则、决定 2026-11-02-workspace-shapes.md。
- 运行目录：RunOptions.run_root 默认 <repo>/.pulseloop（首次写一个内容为 * 的 .gitignore，免得弄脏仓库，发布要求目标工作树干净）；
  运行目录 <run_root>/runs/<loop>/<run_id>/，工作区是其中的 workspace/（git worktree），节点产物在 nodes/，iteration 用户程序产物在 programs/。
  origin.json 记 loop 文件路径和仓库，resume 用它按 loop 文件目录解析 node_file。已有日志的运行目录不许再 run（用 resume）。
  读 loop 文件（common.read_loop，run/simulate/explain 与 interfaces 里经它的入口）时任何对象重复声明同一个键都是定义错误
  DUPLICATE_KEY（message 带键名），不静默只留后一个（B-14）。
- 收尾清理（H2，`RunOptions.cleanup`，run.py；实现在 rounds.py `cleanup`）：services 里 opt-in（默认 False），CLI run/resume、
  MCP run/resume、TUI 三个入口都开。只在定局（run_finished）后清，暂停、中断（可恢复）不清；每条定局路径都经 Runner.conclude（drive 收尾、resume 里人选 stop、恢复时漂移拒收），已定局而工作树还在的旧运行由开了 cleanup 的 resume 补清（2026-10-29）。删 workspace/ 工作树（worktree remove
  --force + prune）和本 run 的 pl/<loop>/<run_id>[-支线] 分支；运行目录里的日志、loop.json、origin.json、nodes/ 等产物不动。
  例外（裁定 8，2026-11-17 M 线 D-02）：因漂移（工作树或提交树与 round_candidate.tree 不符）以不可恢复定局时，工作树与它检出的分支保留，
  run_finished.reason 写工作树绝对路径、分支名与"取走外来改动后用 gc 清理"（分支因被终态提示引用而保留），warning 另带"保留工作树 X"；
  之后的终态 resume 不再把这棵工作树算作待清理（leftovers），不重复提醒。成功、普通失败、人工停止等其余定局照旧清理。
  分支 tip 既不在基线也不在 publish.to 里（没发布出去的接纳结果；无 publish 的 loop 就是产物本身）时保留分支，Outcome.warning
  写"保留分支 X：上面的提交 Y 没进基线也没发布"；终态 reason/命令按完整分支名保留引用（含 CAS 已成功但检出未同步），提示基于仍存在的引用给出备份后同步命令；删不掉也只进 warning，不改运行结论。清理后的运行：resume 先读日志判定局，
  定局即原样返回终态（status/stop_reason/reason/run_dir，回答不写日志），不要求工作树；inspect、progress（MCP wait）本来只读日志。
- 独占（契约"运行目录独占"）：run/resume 全程持有 Store 的目录锁，返回前 close。运行目录打不开分开报，错误都是
  `{code, message, at, fix, hint}`：
  - common.run_dir_problem（resume、inspect 等共用）：RUN_DIR_NOT_DIR（给的是文件，fix 指向它所在目录）、RUN_DIR_MISSING
    （不存在，fix 是新 run）、RUN_DIR_LOCKED（被别的进程占着，fix 是 inspect，稍后再 resume）、NOT_RUN_DIR（loop.json、events.jsonl、
    origin.json 一个都没有：指错了层级 runs/<loop>、runs/、Store root 时列出下面的运行或 loop，否则提示 v1 遗留目录）、
    RUN_DIR_CORRUPT（缺部分文件、events.jsonl 为空、loop/schema 错、origin 非对象或缺有效 loop_path/repo、日志读不了；fix 为新 run、
    hint 要求替换原始路径并保留坏目录）；workspace_required（没定局的 resume）时再查工作树，缺 workspace/.git、读不了或它指向的
    仓库已不在报 WORKSPACE_MISSING（hint 保留日志，恢复原工作树或新运行目录重跑）。只读用例可缺 origin.json（origin=False）。
  - resume._prepare：events.jsonl 存在但为空（上次 run 崩在初始化中途）报 RUN_DIR_UNINITIALIZED（fix 删掉残留目录后同一 run_id 重跑）；
    没定局而工作树不可用时，若当前暂停的回答已在日志里，message 补一句"回答已写进日志，工作树恢复后不带回答 resume 即接着执行"。
  - run：已有日志或 loop 定义不同是 RUN_DIR_EXISTS；workspace/ 非空又证明不了属于本 run（origin.json 不符、pl/ 分支的工作树不是它、
    或它是符号链接）是 RUN_DIR_FOREIGN；运行根本身不可用另报 RUN_ROOT_NOT_DIR / RUN_ROOT_UNWRITABLE / RUN_ROOT_UNUSABLE。
  被占用靠 StoreError 文案"被占用"识别（kernel 没有单独的异常类型）。
  inspect、demo 只读，不拿锁。
- 支线：事件里的 main 对应 git 分支 pl/<loop>/<run_id>，其他支线 pl/<loop>/<run_id>-<支线>。每轮开始 reset --hard、clean -ffdx、
  switch -C 到基线：本支线最近接纳的 commit，没有就是 state.branches 里它的 created_commit。不接纳的轮就此丢掉。
  **工作区里被忽略的产物（build/、.pytest_cache/、*.log 等）不跨轮**：它们不进 tree_hash、候选树和接纳的 commit，
  每轮开始一律双 -f 清掉（含嵌套仓库）；普通整树/按路径恢复均保留 ignored（R31），中断、业务重试、原地重跑和判定程序恢复同此。
  只有轮开始前的 reentry 恢复传 ignored=True，用 clean -ffdX；.gitignore 先恢复再重算，对目标树中不存在的撤回路径强制摘除暂存，再按 lstat 删除挡路类型后取回，最多四轮仍有差异则拒绝认领恢复树。
- 发布（契约"发布不是节点"）：git 层面的发布由 runtime 做，services 只做门禁预演与结果核对（rounds._publish）。
  - services：loop.publish 存在时，round_finished accepted=true 之后先读目标分支当前值（不存在即不可恢复，给手动快进命令），
    把 published 事件交 reducer 预演（轮号、require_human 的动态门禁）；候选树等于本轮基线树（0 改动）的轮不动 git，
    先核对目标分支当前值包含被接纳的提交（merge-base --is-ancestor），包含才记 published(commit=previous=source)；不包含（目标被改写）
    按发布失败处理：run_finished(failure, unrecoverable)，reason 带"不包含本轮接纳的提交"与基于新目标的两条出路，不写 published（D-03）。其余调 runtime.workspace.publish(仓库, 接纳的 commit, to, ff_only)，再核对返回值：
    previous 是 commit 的祖先；快进时 commit 必须等于接纳的提交，允许合并时是以 [previous, 接纳的提交] 为父的合并提交；
    不符或任何失败 → run_finished(failure, unrecoverable)，reason 带手动处理命令（目标已前进时给 rebase 或基于新目标重跑两条路，
    目标已到位而检出未同步时给备份后同步命令）。核对通过才发 published{to, source, commit, previous}。拒收的轮不发布；
    崩在 round_finished 与 published 之间时 resume 补发（再走一遍上面的流程）。
  - runtime（workspace.publish，仓库级锁内，只用 plumbing）：待发布提交已在目标历史里就不再动 ref，按 reflog 推 previous
    （`git reflog show refs/heads/<to>` 里最近一次移到该提交那条的前一条；拿不到时用它的第一父节点，再没有就用它自己），
    目标分支有检出时只在 reflog 证明是本次发布移动的情况下补同步工作树；否则快进（或 ff_only=false 时合并）并以 CAS
    `update-ref <新> <旧>` 移动目标，有检出就先检查目标工作树干净、再同步工作树与 index。细则见 runtime 层细则。
- 节点：params 先 template.expand（失败 → node_failed invalid_output），node_file 换成绝对路径；会碰工作区的种类先算 tree_hash 进 input_digest；
  有外置 node_file 定义（program、check 的 script、reentry 检查）时，本次读入的定义内容的摘要以 node_file_definition 键进 input_digest
  （common.definition_identity），同一路径改了命令 digest 就变；这份已读入的定义交 runtime.program.resolve_argv(ctx, definition)，
  预检与执行不再各读一次文件（C-09）。旧尝试的 digest 原样留在日志里，恢复不重算、不核对；
  env 名单 = params.env ∪ node_file 定义里的 env（program 与 check 的 script），子进程环境来源 = supervisor.baseline_env + 名单里的值，
  值只进 digest。gate 不交 runtime，scheduler.gate_output 直接出结果。
- node_file 加载交接（2026-11-02 L4）：普通节点派发以 _program_def(failures=...) 收集任何加载失败，返回无可预检定义并将首次错误快照经 NodeContext.program_error 交 runtime；先 node_started，再由 runtime 产生 invalid_output 的 node_failed。失败尝试不重新读取文件，即使文件随后变好也不绕过 argv 预检执行，照常消耗 infra_retries 并在耗尽后走 on_failure。定义有效时 env、argv/network 预检照旧；未传 failures 的重入/iteration 调用保留原行为，不改入口预检与 _retry_restore。
- 并发（契约"会写工作区的节点同一时刻只跑一个"）：plan 带 max_parallel_writers（RunOptions，默认 1）；2026-10-29 起写者串行，>1 按 1 处理并在结果 warning 里提醒（WRITERS_SERIAL）；max_parallel 只管其余种类。
- 跑前越界（契约"跑前的 argv/network 越界是定义错误"）：program（含 check 的 script、iteration 用户程序）的 argv 交 check_argv、
  network 交 check_network；节点有违规 → node_failed(error.kind=boundary_violation)，不发 boundary_violation、不裁决，按普通失败分流；
  用户程序有违规 → 不可恢复。
- 跑后越界：agent 用 params.write_paths 为范围；program 用 boundary.write_paths。check/judge 不是写者（§17，2026-10-15）：除 gitlink 非法产出外，它们改了的
  文件（如 unittest 的 __pycache__）在 _finish_node 里按路径回滚到 tree_before（不动被忽略文件），反复回滚直到相对 tree_before 没有残余（回滚 .gitignore 后显露的文件也回滚，最多 READER_ROLLBACK_ROUNDS 轮，不收敛按下面的旧路径交裁决；2026-10-29），记 node_progress note
  "<节点> 留下 N 个文件已回滚：…"，节点结果照用（runtime 不再改判）；不发 boundary_violation、不暂停、不触发重试。
  只有回滚失败才退回旧路径：全部路径记 flagged 越界、按 on_violation 裁决或暂停。
  节点结束时：forbid 命中的先回滚 → boundary_violation → node_finished/node_failed。裁决不在内存里排队，主循环看日志里的
  state.open_violations(支线)：有就停止派活，等在跑的结束后裁决最近一条——只有 forbid 命中 → boundary_resolved(policy, revert_files)；
  on_violation=revert → 回滚其余越界文件，boundary_resolved(policy)；ask → paused(boundary_violation，挂在越界节点上，选项
  allow/revert_files/reject_round/stop)。on_violation 只有 ask/revert（2026-11-01 起 judge 不在 loop.schema 里，validate 就拒）。所以崩在越界之后任何一点，resume 都会补暂停或补裁决。
  回滚幂等（只回滚和 HEAD 还不一样的路径）。人选 reject_round 时本轮以 failure 结束（从日志里的裁决推出来）。
- 暂停：plan 要暂停而还有任务在跑时，先等它们结束再发 paused。发 paused 后立即返回。
- 轮与轮之间全部从日志推：要发布先发布；没有本轮的 decision 就 prune + decide 再发；continue → select_frontier（ask 时发
  select_frontier 暂停，选项 select/stop）→ 下一轮；pause → 按 decision.pause_reason 发 paused（选项 continue/restart/stop），
  人答后按答案走；restart → best、seed 或已验证 commit：新支线 b<N>、剪掉其余支线、轮次不归零；stop → run_finished。
- run_finished.status（2026-10-20 起由 kernel.driver.conclusion 判，rounds._finish_run 与 simulate 共用）：stop_reason=rounds/budget
  看全程——有被接纳的轮即 success，reason 写"轮次用完：N 轮里接纳 M 轮、发布 K 次"（K 只数真改了目标的），0 轮接纳 → failure；
  其余看末轮：human → stopped；最后一轮不成功 → failure；goal_reached → success；其余 → stopped。
  人在 human gate 选 reject（驳回）只让**本轮** failure，不是终止运行：run 由轮间 decide 收尾，轮数用完就是
  stop_reason=rounds，别的轮都没接纳时 status=failure（max_rounds>1 时驳回后照常开下一轮）。stop_reason=human 只留给人选 stop。
  这是设计（§17 只把 human 对应到 stopped，没有"驳回即终止"），bughunt2 realrun D6 核对后不改。
  totals 用 state.run_totals（多币种放 costs）。outcome 是 ends 节点的输出。
- 账本最优（restart from best）：纯函数 rounds.best_round(loop, rounds)，真跑（Rounds._best_commit）与 simulate 共用——被接纳且有提交的轮里
  按 iteration.metrics 第一个指标（goal 缺省 max）取最好的（同值取后者），没有指标或没有一轮带它时取最近接纳的；一轮都没接纳时
  真跑取种子（run 的基线），simulate 取全零占位提交（2026-11-12 Q6 起两边同口径，原 simulate 取最近接纳）。
  simulate 每轮 round_started 的 base 同 Rounds._branch_base（支线最近接纳的提交、否则创建时的提交、main 是基线），restart 新支线的下一轮 base 等于 branch_created 的来源（N 线 D-11）。
  真跑首次开支线要求同名 Git 引用不存在，创建动作也校验该条件。创建已完成但 round_started 尚未落盘时，只认本运行工作树已检出的同一基线。
  新建 detached 工作树时用当次 Git 命令初始化该工作树的 HEAD reflog。续轮先核对引用与本运行的轮历史一致。
  节点自行提交时，将本工作树观察到的 tip 在节点结果落盘前记入与结果事件 id 绑定的 Git 私有引用。
  最近一条碰树节点结果的凭据能证明未接纳轮的 tip 时，续轮按精确旧值更新到最近接纳提交或创建时的基线，再同步工作树。
  同名占用或无法证明引用归属时以不可恢复结束，保留已有引用。
- iteration 用户程序（契约"用户程序受边界约束"）：用 runtime 的 program 节点跑，stdin 的 params 是程序 args，inputs 是 driver 给的上下文
  {branch round metrics baseline usage}；每跑一次发 rule_evaluated{after_seq, slot, key, output, usage, invalidated?}，产物在 programs/。
  - 跑完树变了：**先**把工作区恢复成该程序跑前的树（只动它改的路径，本轮产出保留），**再**记 rule_evaluated(invalidated=true，
    output 是程序原输出)；本轮 round_finished(accepted=false)（若还没结束）、run_finished(failure, unrecoverable)。
  - 失败（退出码、超时、输出不合法）和跑前越界：rule_evaluated(invalidated=true，output={error: kind, message}，usage 照记)，同样不可恢复。
  - 候选树（契约 round_candidate）：本轮节点工作结束、判定开始前发 round_candidate{tree, changed_files(相对 base_tree)}；
    接纳判定程序改树后、回滚前中断：恢复时检测到工作树与候选不符，按漂移以 failure/unrecoverable 定局，保留工作树及其中的文件。
    已回滚到候选、尚未记 rule_evaluated 时中断：恢复核对候选一致后重跑判定。运行目录里的 programs/ 存放各次程序产物，
    origin.json 保存运行来源。
  - 轮记录的 invalidated_rules 非空（崩在记账与 run_finished 之间）：resume 不再重跑程序，直接按不可恢复收尾。
- 崩溃窗口（契约"崩溃窗口"）：resume 在 run_started 之后对每条前沿支线的 scheduler.orphans 发 node_failed(error.kind=interrupted)，
  然后正常 plan，以下一尝试号重跑。被中断并已回滚的尝试名下尚未裁决的越界，由引擎在回滚之后以
  boundary_resolved(resolver=policy, resolution=revert_files) 结案，不再暂停问人；重跑若再越界照常另记另裁（裁定 16，D-09）。
  越界撤回后、候选刷新前中断：revert_window 从已绑定的 revert_files 回答或已落盘的 boundary_resolved 取得撤回路径，用该尝试的
  tree_before 核对计划内所有路径已完整撤回。人工撤回 .gitignore 前，工作树私有 Git 引用保存在对应暂停下观察到的文件身份摘要，
  覆盖原先忽略的文件和候选树中新增的可见文件，以候选树和撤回目标核对凭据。计划外的差异只允许来自可见性转换，两个方向都要验证文件仍在且摘要相同。
  差异为删除时还要确认 Git 当前忽略该路径。恢复也逐项核对原先忽略的凭据清单。现存且仍被 Git 忽略的路径和日志中明确撤回的路径可从清单中扣除，
  其余路径必须在恢复后的树中存在且文件身份相符，即使差异未列出该路径。人工撤回 .gitignore 前，只有完整核验两份清单后才写入版本标识，空清单也适用。
  在上述恢复窗口内，凭据缺失、无版本标识或版本不受支持时按漂移保全。通过核对时补记缺失的裁决、复查并刷新候选。
  部分撤回和外来改动交候选核对。裁决已落盘但复查未完成时，沿用同一凭据（D-04）。确认漂移后的收尾只追加裁决和终态事件，保持工作树原样。
  notify 是至少一次投递（裁定 9，D-07）：重跑一个上一尝试被中断的 notify，在新尝试的 node_progress 里记"上次投递状态未知，本次可能重复"，不去重。
- 取消（CancelledError）不写 run_finished，日志保持可恢复；不可恢复的业务错误写 run_finished(failure, unrecoverable) 后返回；
  其他（未预期）异常尽力写同样的 run_finished，再走与其它定局相同的出口 Runner.conclude（账本补写、开了 cleanup 就清工作树与
  本 run 的 pl/ 分支），最后原样抛出原异常；收尾自己出错只吞掉，不盖住原异常（R40，2026-11-12 Q4）。drive 之外的定局出口（resume 里人选 stop、
  消费已落盘的 stop、恢复时漂移拒收）在 run_finished 之后 hooks 抛异常时同样先走幂等的 conclude 再原样抛出（D-08）。
- resume：暂停中没带 answer 原样返回、不写事件；answer 先在写日志前核对（必须有 action/by、在选项里）。
  日志里有不绑暂停的 human_action(stop) 而没有 run_finished（崩在写下停止与定局之间）：恢复在调度之前先消费它——回收旧进程、
  run_started、在途尝试 interrupted 收尾、同次带来的留言照写，然后 run_finished(stopped, human) 走 conclude；不做候选核对、
  不派节点、不发布（D-01）。
  写回答之前的旧进程回收与漂移核对是 resume._drift_gate，前台 resume 与 record_answer（MCP resume、CLI --detach 的接收点）共用、
  都在持锁时做（D-05）：回答到达前已漂移，两个入口都不写 human_action、都提示"回答未应用"、日志逐条相同；回答已落盘之后才漂移，
  先 resumed 再不可恢复定局，warning 写"回答已应用：第 N 号暂停的回答（…）已写进日志并解除了暂停…"。
  顺序 run_started(resumed_from_seq) → [interrupted 收尾] → human_action → [boundary_resolved(human)] → resumed
  （stop 则 run_finished(stopped, human)）。回答后崩溃：当前暂停已有回答就按日志里的回答补齐；新传的 answer 与已记的相同（action/selection/restart_from）当重复放行、不再写，不同则 ANSWER_CONFLICT 拒绝且不写（2026-10-29 起，原为静默忽略），留言照写；
  缺 boundary_resolved 时它要紧跟 human_action（reducer 要求），所以补在 run_started 之前。
- 业务重试的 note（2026-11-01 定稿，2026-11-26 retry-continue 改最近一次的写法）：给人看，redo 与接着改回退时也原样交给重跑的 agent，三段换行连：
  `人工留言：…`（本轮最近一次重试之后、action ∈ FAILURE_ANSWERS=reject/note 的最新一条留言；批准、放行类不进；单行 500）；
  `<target> 在本运行里已被否决 N 次（更早 K 条略），理由按时间：`；历史条目按时间。更早的每条单行 `第 r 轮第 a 次尝试，<触发节点> 判 block/判 fail/未通过：理由`
  （VERDICT_WORD：judge 判 block，check/gate 判 fail，其余未通过；理由 = judge.reasons / check.findings.message / 非基础设施 error.message 以"；"连，空写"未给理由"），
  经 _clip 折成单行、超过 RETRY_REASON_CHARS=500 截断加"…（已截断）"。最近一次是首行 `第 r 轮第 a 次尝试，<触发节点> 判 block：` 下接全文块（_quote）：
  各条理由按原顺序、保留换行（按 str.splitlines 切），条间空一行，每行前 `> `、空行 `>`；超过 RETRY_LATEST_CHARS=20000 截断并追加
  `> …（已截断，全文 N 字符）`；理由全空白仍是单行"未给理由"。凡不以 `>` 开头的行都是引擎写的。
  收本运行里以 target 为重试目标的全部业务否决（不论哪条边、跨轮跨支线）；基础设施故障、换执行者、被中断的尝试不算条目。
  最多 RETRY_HISTORY=20 条（含最近一次）；"标题行 + 更早条目"超过 RETRY_NOTE_CHARS=4000 从最早的丢、计入 K，最近一次不计入也不丢。
  触发节点本次是基础设施故障时只写 INFRA_NOTE 段，dispatch 截掉它，agent 只收到人工留言段。
  给人看的出口：progress 的"理由："行是 `_one_line(note, 600)`（inspect、MCP、CLI 共用），TUI 只显示 because，都是单行。
  交给 agent：_business_retry 找管着这次尝试的业务 retry_scheduled——只在目标的 node_finished 消费；node_failed 不消费，之后的 infra（trigger==node 且刚 infra 失败）或 switch 的 retry_scheduled 不覆盖，新的业务重试才替换——原地重跑与换执行者沿用原业务 note。
- 接着改（触发节点 retry.mode=continue，_is_continue / _continue_context，2026-11-26）：业务重试不调 _retry_restore，retry_scheduled 不带恢复字段，
  because 加"在原会话里接着改，不撤回改动"（E.retry_scheduled(mode=…)，不进 payload）；原地重跑与换执行者照旧恢复。agent 第 2 次起：
  续接目标本轮最近一次 node_finished 的 output.session_id，任务只有 _continue_message（人工留言行 + `<trigger> 判 block，意见如下：` + 同一个全文块，
  runtime 接"你之前的改动都还在工作区里…不要从头重做"）；回退为新会话 + 全文（runtime 接"此前的改动都还在工作区里…"）并发 node_progress 说明：
  没有带 session_id 的已结束尝试；这次 backend 与那次 call.provider 不同；管着这次的接着改之后目标以基础设施故障失败过。retry_note、retry_mode、
  retry_session 并入 input_digest。只读日志判定，resume 之后与不中断时相同；retry_window 跳过接着改的重试。
- 重试撤回（run.py RetryPlan / _retry_plan / _retry_restore，现状）：retry_scheduled 之前（业务 redo 回到祖先、基础设施原地、
  换执行者；接着改的业务重试除外）先算这次重试要撤回什么并恢复工作树，结果字段进 retry_scheduled。
  - RetryPlan 四个字段：tree（恢复点）、paths（None 整树恢复，否则只把这些路径恢复到 tree）、overlap（路径 → 在恢复点之后也改过它的
    不作废写者；非空即不能安全撤回）、kept（按路径撤回时结果保留的写者）。
  - 被作废的尝试：重试目标在本轮最近一次 node_started 起，目标自己和它的所有后代的尝试。恢复点取其中最早开始、带 tree_before
    （碰树种类）的那次尝试的 tree_before：目标自己碰树就是它自己的，目标是 gate/model/notify 时是它后面第一个碰树后代的；
    没有被作废的碰树尝试 → 不返回计划，不动工作树。恢复点之前结束的写入（含不作废的支路）已在这棵树里，整树恢复保得住。
  - 恢复点之后结束的写者里，不作废的（kept）会被整树恢复抹掉：没有 kept → 整树恢复（paths=None）；有 kept → 按路径恢复，
    被作废尝试的 changed_files 减去 kept 的 changed_files。
  - 交错覆盖：同一路径恢复点之后既被作废尝试、又被 kept 改过（后跑的写者在被否内容上又改了同一个文件），分不清哪个版本是认可的，
    按路径撤回会丢掉 kept 的改动、不撤回会留下被否的内容，所以 overlap 非空时 _retry_restore 抛 Unrecoverable，
    不撤回也不发布，运行按不可恢复收尾。写者串行（2026-10-29）之后只剩这一种 overlap。
  - _retry_restore 恢复后（整树口径同中断回滚，不动被忽略文件）若树与候选树不同就刷新候选，返回 restored_tree，按路径时另带
    restored_paths（计划里的路径，只由日志决定）与 kept_writers。resume 的 retry_window 认"崩在恢复之后、候选刷新之前"的窗口：
    工作树正是某个待重跑目标的计划从候选树做出来的样子才补发候选，其余交给候选核对 fail-closed。
- simulate：结束时（没停在暂停上）发 run_finished(status, rounds) 作模拟终态，设计态不显示"运行中"。事件只在内存折叠；human 暂停默认按 approve 回答（answer=None 遇到暂停就停）；outputs 可覆盖假结果（"fail" 表示失败）；
  每个就绪节点按当前有效输入做 template.expand，引用了没走到的上游输出记进 problems、该节点按失败处理、整体 failure；
  有 publish 时被接纳的轮模拟一次 published（门禁不过也记 problems）。never_reached = 这一遍没跑到的节点 ∪ graph.unreachable。
  轮末与真跑同一套裁定（simulate-fix 起，覆盖 run-backends 的旧写法）：driver.evaluate_accept 定 accepted/accepted_by →
  round_finished（带 ended_by）→ 被接纳且有 publish 才 published → prune → decide；restart 走 rounds._restart 同样的取名与剪枝（起点 best 同 best_round），
  之后在新支线继续；continue 后 select_frontier（ask 暂停、空则 no_progress），下一轮 parent_round 同真跑。终态按
  driver.conclusion（同 rounds._finish_run）：human → stopped；有结构问题 → failure；其余同真跑；conclusion 的 reason 在前、截断说明在后，用"；"连（because 按"原因名："那段去重），Outcome.reason 是同一串（2026-11-01）。
  rounds 是上限，None 表示 min(max_rounds, SIM_ROUNDS=10)（CLI/MCP/TUI 入口都传 None）；没走到 max_rounds 就截断时
  data.truncated={rounds, max_rounds}，run_finished.reason 写"模拟只走到第 N 轮"，不把截断伪装成跑满。data 带 stop_reason。
  iteration 用户程序（accept/exit/pause/restart.when/restart.from/decide）不执行：按槽位给中性返回（accept → {accept:false}、
  restart.from → best、其余 {decision:continue}，reason 写明"模拟不执行"），记 rule_evaluated 并按 key 记一条带 program 的
  problems，再照常判其余规则；这类 problems 不把 status 变 failure。
  answer 只有一个值：节点暂停按 NODE_ANSWER（continue/restart → approve，stop 收尾成 stopped/human），轮间暂停按
  ROUND_ANSWER（approve/reject → continue，restart 从 best 重启），选支线 stop 停、其余选前沿第一条；不在表里的值（含大小写变体）
  返回 invalid BAD_ANSWER，映射后不在暂停选项里也是 BAD_ANSWER，不抛 ReduceError/KeyError。
  N 线（第六轮）：outputs 给的节点输出按种类的结果契约核对（check 过 CheckerResult，judge/gate/agent/notify 过 result 的 out_ 形状），
  不合按 invalid_output 失败、记 problems，模拟发出的每条事件都过事件契约（A-09）。program/model 的默认样本遵守 const、enum、type、required、
  最小最大（含 exclusive）、multipleOf、最小长度、minItems；构造不出合法样本时 problems 写"无法为节点 X 构造样本，请用 outputs 指定"（unverified=true），
  节点按成功的占位输出继续、path 标 unverified，不触发重试、不把终态变 failure（A-02）。iteration.reentry.precondition 在第 2 轮起开轮前做与
  rounds._reentry 等价的假判定（outputs 给了按第 1 项并过契约，列表多于一项时 problems 另记一条未验证"重入判定只用第 1 项"（T7），结论不变；没给按通过、problems 标未验证），记在上一轮的 rule_evaluated，没通过就以
  failure/unrecoverable、同一句 reason 收尾、不开这一轮（D-10）。
- replay / resume(history=True)：先用 demo.feed 把运行目录里已有的事件逐条以 (event, state) 交给 hooks.on_event（feed 只接已严格读过的事件，不再重复过 schema；replay 查过目录后交给 demo 不再查第二遍），
  resume 再接着写新事件；seq 连续，TUI 接管旧运行目录时画面从第 1 条开始。
- select_frontier 暂停：每条候选支线一个选项 {key: 1、2、…、10、11、…（s 留给停止）, label: 支线名, action: select}，再加 stop；
  回答的 selection 就是所选选项的 label。这个暂停由 services 直接发 paused，不经 kernel 的 driver.pause_event，kernel 接口够用。
- explain：仅当前七种节点，what 遇未知 kind 抛 RuntimeError；拓扑波次编号，同波多个加 a b c；boundary、budget、iteration、publish 各一段；verbose 附编译后的边与 retry 原文。
  iteration 段列出重入条件（reentry.precondition）：第 2 轮起开轮前跑哪个检查、没通过就不开轮并以失败收尾（N 线 D-10）。
- demo：等待 = 原始间隔 / speed，speed≤0 不等（speed<0 直接 BAD_ARGS 拒绝）；max_gap 封顶；sleep 可注入。
  普通文件（非运行目录也非 events.jsonl）报 BAD_PATH 点名文件，不落到 RUN_DIR_CORRUPT。
- inspect/progress 只读：用 Store(run_dir).read_events() 折叠，不走 Store.open（那会拿锁、截断半行、fsync）。inspect 只折叠一遍，render 接它折好的 state；wait 轮询（detach.until_stop）用 progress.Follower，目录与 loop.json 只在首轮校验，之后增量读新行、接着折，同一日志前缀的返回与 progress() 逐字相同。
  Follower 每次 poll 核对 loop.json 的身份（设备、inode、大小、修改时间），变了就从头重新校验，结论与新起的 progress 相同（N 线 D-12）；
  日志被截断或替换时只重新核对目录与定义，事件复用 EventReader 这一次已读出、校验过的行，同一次 poll 不校验两遍（B-16）。日志忙碌时保留上次验证视图，首次忙碌时返回 running、seq=0，等待方继续轮询。
  "回答已落盘、运行器未接手"（暂停有 answer、还没 resumed 或定局）是有名字的情形 progress.HANDOFF：status_of 给 running，tail 末行
  "状态：运行中（回答已记录，等运行器接手）"，inspect 的 status/summary.status/lines、Follower、CLI 与 MCP 都出自这同一次计算（F-05）。
  until_stop 的返回带 view（progress.outcome_fields：与 inspect 的 Outcome 同口径的状态字段），MCP wait 用它作答，不再全读第二遍（D-16）。
  按 Store 现有判定，未换行的末段（包括完整 JSON）是可恢复尾巴：只展示完整事件前缀，并提示“日志末行不完整，下次写入时修复”；
  inspect 的 Outcome.warning 与两个入口的 progress.lines/tail 同时带提示。完整行损坏仍为 RUN_DIR_CORRUPT，不改日志或生成 .torn。

### 运维路径（2026-11-02，J 线 ops-fix4）

- 人工回答：resume 与 record_answer 共用 _human；落盘前收集本运行整份 loop 的 params.env 与 node_file.env（含 script check），
  读取当前环境值，按 runtime.support.redact 的长度、宿主基线排除、JSON 解码与 digest 口径处理 note、selection、restart_from、by、via。
  action 保留协议枚举，字段名不脱敏；because 从已脱敏的字段生成。同答比较使用同一脱敏口径。
- Picker：探测锁内重查当前快照与失败退避，成功/失败状态在释放锁前发布；等锁期间发现别人刚记了新快照，也让 choose 重读账本。
- GC：枚举、保护检查或计量失败的路径列 keep（reason 带原因和路径，无法计量时 size=0），不推定为空；引用发现不完整时保留会话。
  apply 的候选分别执行，失败记录 action=error 与带 at 路径的 GC_FAILED，继续其余候选；先前 deleted 项保留在 items。
  枚举后的路径类型和属性读取也逐项保护。不可搜索的子项带具体路径保留，发现范围不完整时保留归属未确认的分支和会话。
  永久文件、暂停/活锁、符号链接与原有分支保护继续生效。锁状态无法确认时，保留关联工作树、分支及可能被引用的会话。
  因漂移保留的工作树要先取走外来改动。GC 核对暂存区、工作树与未跟踪的非忽略文件，状态不明时保留。
  未跟踪且命中 R38 的普通缓存文件可清理。apply 复核后按参数字节预算分批调用 Git，只清除列明的文件并排除同名目录，再由 Git 的清洁检查移除工作树。
  pl/ 分支只有能从某次运行的日志推出完整引用名（Runner.git_branch 规则：loop 名取定义，run_id 与支线取日志）时才可能清理；对不上任何运行、
  或有多次运行推出同名的一律 keep，理由"无法确认归属"（裁定 17，N 线 D-06）。会话最新文件时间恰等于截止时间算未超过、保留（H-08b 有测试）。
- 独立运行器（detach.main）的结果行：AnswerError 报 BAD_ANSWER，其余 Exception 写完整 traceback 到 runner.log，再写 invalid/EXCEPTION 结果行；消息为空只给类型名。
  CLI/MCP 共用 detach.exception_warning：结果只有 EXCEPTION 且日志 seq 超过本次启动前的 seq，按日志返回状态、暂停与 next，异常消息及 runner.log 路径合入 warning。
  resume 的起点在 record_answer 之后采样，回答自己产生的事件不算运行器的新事件。没有新事件或任何其它错误码时原样转述 errors；BaseException 不在此列（smallfix5 T2）。
- spawn 自己起不来（建目录、写 runner.log、Popen 任一步出错）时，在仍持运行根锁时删回这一次新建的东西：新建的 runner.log
  （内容正好是本次写的认领行）、本次 mkdir 的目录（自下而上、已空）、本次写的 .gitignore（仍是 "*\n"；所在根是本次建的就整体移出再删）；
  原来就在的文件与目录一律不动，已存在的共用 runner.log 不截断（本次追加的认领行留着）。然后抛 detach.SpawnError（OSError 子类，
  stage=dirs/log/process、path、hint，message 带原异常类型与原文）；CLI 的 RUNNER_NOT_STARTED 与 MCP 的 SPAWN_FAILED 如实转述
  （2026-11-12 Q2）。
- gc 找会话的隔离家目录与 runtime 后端的 _home 同一口径：kimi、opencode、commandcode 设了 PULSELOOP_<后端>_HOME 就只认它（转绝对路径），
  没设是 <HOME>/.pulseloop/<后端>（共用 runtime.backends.base.backend_home，环境/cwd 显式传入，只算路径不建目录；测试验证两边调用同一个函数，smallfix5 T5）。
- 独立启动与失败清理锁定当前运行根的目录 inode。等锁后重新确认路径身份，旧根已回收时认领新根。运行器日志中的认领标记用于识别同一路径上的后续启动。
  清理自底向上回收本次创建且未被其它运行认领的目录。含本次创建的 .gitignore 的空根整体移入同级临时目录后再回收。父目录不允许移动时，原根与忽略规则均保留。
- 前台 run、独立启动和失败清理使用同一个运行根认领锁。前台认领在根目录和忽略规则准备完成、Store.create 建好本次运行目录后释放锁。工作树物化与节点执行在认领区段之后。
- 人工重启先把显式提交校验成完整 Git ID。ID 命中放行环境值时，事件保存完整目标的摘要，即使只命中 ID 的一部分。人工消费点从当前 Git 对象找回与摘要对应的提交。原值日志按原引用解析。重复回答以规范提交的原值或完整摘要比较，进程环境变化不改变已接收回答的身份。
- 人工 select 先按当前暂停的前沿校验用户提交的原名。若整条支线名或其中一部分命中放行环境值，回答事件保存完整原名的 digest。内核在重放时还原原支线名，重复回答与消费链路共用还原后的状态。
- 停点交接保留最多五秒的收尾窗口（detach.HANDOVER），只在起运行器的 run/resume 路径（含 MCP resume 前的交接）；只观察的 MCP wait 传 handover=0，
  wait=0 立即返回当前快照（裁定 10，N 线 F-08）。暂停事件已落盘后，有进程句柄时等待该进程退出，重新连接时等待运行目录的锁释放。运行中仍按 wait 超时返回。
- 没有进程句柄时"有人在跑"看 detach.dir_locked：runner.lock 或 Store 的 .lock 被活进程持有（前台 run/resume 只持 .lock）。macOS 用 F_GETLK
  不取锁地看 flock，别的平台只看 runner.lock。三种情形：有人持锁（接着等）、无人持锁且已定局、无人持锁且未定局（只有这种才建议 resume）（N 线 D-13）。
- 运行器握手 detach.claimed 返回 Claim：claimed（拿到 runner.lock）、locked（没认领就以 RUN_DIR_LOCKED 退出）、exited（没认领就退出、别的结果或没有结果行）、
  unclaimed（等到超时仍活着且未认领）。CLI 对 unclaimed 在 stderr 说运行器还在启动、用 inspect 查看，不当成功也不当失败（N 线 D-14）。

决定与长期规则映射见 运维路径修复。

## creation-fix4（2026-11-02）

explain.py 只为 I14 读取程序定义，展示 min(步骤时限, 程序时限)，更短时标明来自程序定义；其它回读措辞未改。逐项证据及边界见 fix-verify。

## Model CLI 验收样例

`tests/services/fixtures/model_cli/design.json` 的三个并行入口在检验步骤汇合。`test_model_cli_service.py` 经正式 MCP 目录、设计确认、填空和校验产生 loop。随后经公开运行入口核对启动顺序、每次尝试的提示词、同一检验步骤的三份输入和候选树的唯一新增文件。另以截断 JSON 和违反节点输出 schema 的对象核对各自的原地重试。

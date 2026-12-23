# contracts（L0）

## 职责
整个项目的类型源。八份 JSON Schema 定义 loop、设计稿、节点、事件、结果、check 输出、目录和执行者调度配置。Python 类型（src/pulseloop/kernel/types.py）由 tools/gen_types.py 从这里生成。

## 可以依赖
无。

## 不许做
- 含逻辑、默认值计算、条件校验以外的任何行为。
- 出现领域专有字段（编码、金融、数学）。核心层不带领域假设。
- 引用源码或源码里的常量。

## 关键文件
| 文件 | 定义 |
|---|---|
| design.schema.json | 设计源码 pulseloop.design/1：严格字段、assumed 标注、on_fail.when 与 mode、step.with/timeout/idle/write，model 的 backend 与 provider 互斥 |
| loop.schema.json | loop 定义（碰树节点串行，见 R34）：节点、边、迭代、边界（on_violation 只有 ask/revert）、infra_retries、retry.mode（redo/continue）、publish（快进或合并两种结果）；用户程序返回不许 pause_reason=boundary_violation。model 收 CLI backend 与 effort |
| node.schema.json | .node.yaml 客制化程序节点 |
| event.schema.json | 运行事件，带 because；paused 可选 no_executor/earliest_recovery，选项键可多位，外层 node/attempt 成对；restart 必带 pause_seq；失败轮不许 accepted；boundary_resolved |
| result.schema.json | 7 种可运行节点与兼容保留的子 loop 结果结构 |
| checker.schema.json | check 输出：status pass/warn/fail + findings[] |
| executors.schema.json | 本机执行者配置 pulseloop.executors/1（额度源、池、probe）与账本条目 $defs/ledger_entry |
| catalog.schema.json | 给模型看的目录，backend 可声明布尔 no_tools_capable；$defs/response 是每条 authoring 命令的返回形状 |

## 怎么验证
在仓库根目录，各层分跑：
```
PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/contracts -q
python3 tools/gen_types.py --check
```
- 八份都过 draft 2020-12 元 schema，跨文件 $ref 能解析。
- tests/contracts/examples 下的正例全过、反例全被拒。加字段必须同时加一个正例或反例。合法边界（最小值、上界、minItems、maxLength）补刚好合法与刚好越界两个实例（tests/contracts/test_contracts_fix6.py 的 BOUNDARIES 表）。
- date-time 的格式校验只有一份实现（tools/gen_types.py 生成进 types.py），契约测试直接用它，正反例表独立断言结果，不抄实现。
- 改了 schema 就运行 python3 tools/gen_types.py 重新生成 types.py，再分跑 tests/kernel；--check 无漂移才算改完。内核运行时只读 types.py 内嵌的 schema（R12）。
- evals/fixtures 下的 expected.json 是期望规格不是 loop 定义，格式见 evals/AGENTS.md；评测时由 run_eval.py 把创建层搭出的 loop 过 loop.schema 和 graph.check，再和 expected 比。

## 改动规则
- 加字段：必须同时在 tests/contracts/examples 里有一个正例或反例。
- 删字段：先查 authoring/catalog.py 和 interfaces/tui 有没有用到。
- 改完重新生成 types.py，再跑 tests/kernel。
- 节点种类和连接模式是闭集，加一种要在 docs/decisions/ 记一条（§17 已于 2026-11-01 冻结）。

## 已定的语义（schema 描述里也有，这里集中列）
- 数据传递：参数字符串里用 {{vars.X}}、{{inputs.NODE.field}}、{{workspace}}、{{run_dir}} 模板；模板独占整个字符串时保留原值类型，否则字符串插值；program 的 stdin 收 {params, inputs, vars, workspace, run_dir}。
- 读节点输出的统一层级：条件边、retry.when、metrics.from、模板都读该节点的 output。program/model 的 output 就是 stdout JSON 本身（不再包一层）；check 是 CheckerResult；judge/gate 有 verdict。
- 失败边：条件 {on_failure: true} 表示 from 节点重试耗尽后走这条。branch --fail 对 program/agent/model 编译成它，对 check/judge/gate 编译成 status/verdict 条件。
- 结束：没有 ends 时，所有可达节点成功或被条件跳过即 success；任一节点重试耗尽且无失败边即 failure；needs_human 和 pause 不算完成，暂停优先。
- judge needs_human：固定转换为 reason=blocked 的暂停，人 approve 视为 pass，reject 视为 block。
- 边：普通边不许成环，回边只能由 retry.from 产生，retry.from 必须是祖先（graph.py 查）。
- 输入身份：result.input_digest 覆盖 {node 定义, 展开后的 params, inputs, vars, tree_before, env 值}；program 与 check(script) 带外置 node_file 时，还包括本次执行所用定义内容的摘要（node_file_definition）。
- 预算与用量：金额用 cost + currency（ISO 4217），不再写死 usd。
- 内嵌 schema（model.output_schema、program.output_schema、node 的 params_schema/output_schema）必须本身是合法的 draft 2020-12 schema，由 $ref 元 schema 把关。
- 事件硬约束：decision stop 必带 stop_reason，restart 必带 restart_from；round_finished accepted=true 必带 commit 且 accepted_by≠none；run_finished 必带 stop_reason；human_action 回答暂停的动作必带 pause_seq，select 必带 selection；人可主动发出 stop/note，restart 只能回答暂停（必带 pause_seq）。
- 边界裁决有自己的事件 boundary_resolved：必带 violation_seq 指向被裁决的 boundary_violation，resolver human/judge/policy，resolution allow/revert_files/reject_round。
- node_finished 的 result.status 必为 ok，node_failed 必为 failed，schema 强制；外层 node/attempt 与 result 内一致由 reducer 查。
- 人可主动发出 stop/note；restart 只能回答暂停，必带 pause_seq 与 restart_from；回答暂停的动作必带 pause_seq。human_action 闭集：approve reject stop select allow revert_files reject_round note continue restart。paused、human_action、rule_evaluated 必带 after_seq，参与 id 计算，所以连按两次暂停是两个事件。
- retry_scheduled：payload.trigger 是失败的节点；业务重试的外层 node 是 retry.from 目标，基础设施重试的外层 node 与 trigger 同为失败节点。
- retry.from 可以是节点自己或祖先。
- 入口 = 无入边的节点，孤立节点也是入口；多节点 loop 里的孤立节点由 graph 报 ISOLATED。
- boundary_resolved 的顺序：resolver=human 时在同一暂停内、human_action 之后、resumed 之前（不要求紧邻）。
- 只命中 forbid_paths 的越界：内核直接回滚，services 补发 boundary_resolved(resolver=policy, resolution=revert_files)，不暂停；越出 write_paths 的才按 on_violation 处理。
- round_candidate {tree, changed_files}：本轮节点工作结束、轮末判定开始前记一次候选树；判定程序改树或崩溃重跑都恢复到它。运行目录里不许有日志之外的恢复状态文件。
- rule_evaluated.invalidated=true 表示程序改了树或越界，输出作废但仍记录。
- agent/model/judge 的 result 无论成功失败都必有 call。
- 空 loop（nodes 为空）合法，graph.check 报 EMPTY，validate 不通过；这样 init 的产物总是过 schema。
- 节点级 idle_timeout_seconds（2026-10-15 long-runs；原 agent 300 秒、program 等于 timeout）：agent 与带 backend 的 CLI judge 默认 15 分钟且不超过有效 timeout；check、program（含 node_file 程序，自己声明的优先）、API 型 judge 默认等于有效 timeout。种类默认 timeout：agent 4 小时、judge/check/program 1 小时、其余 120 秒（runtime/nodes/base.py）。loop.schema 两个字段的 description 已按此改写。
- 秘密脱敏：params.env 放行的变量值在产物和 progress 里替换为 digest，长度小于 8 的值不脱敏；宿主注入的 PATH、LANG、TMPDIR 基线不脱敏。
- 挂在节点上的暂停（human gate、judge needs_human、boundary_violation）外层带 node/attempt，轮级暂停不带。
- node_progress 可带 session_id，reducer 记到节点状态。
- result.error.kind 含 boundary_violation：本不该写树的节点改了树。
- iteration 用户程序的返回形状在 loop.schema 的 $defs/user_program_returns，driver 按它校验。
- decision(pause) 必带 pause_reason；rule_evaluated 事件记录 iteration 用户程序的每次运行（slot、key、output）。
- 崩溃窗口：resume 时把日志里 running 但没结束的尝试以 node_failed(error.kind=interrupted) 收尾，不计入重试配额，下一尝试号继续；不伪造结果。
- published 带 source（被接纳的 commit，必须等于该轮 round_finished.commit）和 commit（目标分支实际得到的 commit，快进时等于 source，非快进时是合并 commit）；事件轮号必须等于被发布的轮；require_human 时 reducer 还要求该轮里有 mode=human 的 gate 以 verdict=pass 完成（静态门禁查路径，动态门禁查事实）。
- 发布不是节点：loop 顶层 publish {to, fast_forward_only, require_human}。只在 round_finished accepted=true 之后由 services 发布目标分支并发 published 事件。两种结果：fast_forward_only=true（默认）时目标得到被接纳的 commit；允许非快进时目标得到一个合并 commit，本轮只验证过 source，合并结果没经本轮检查（见下文）。require_human 为 true 时 graph 要求每条成功路径经过 human gate。program 不再有 builtin。
- 跑前的 argv/network 越界是定义错误不是行为越界：node_failed(error.kind=boundary_violation)，不发 boundary_violation 事件，不裁决，按普通失败走重试和失败边。
- 未裁决的越界挡接纳：reducer 记录每条支线上未 resolved 的 boundary_violation，存在时拒绝 round_finished accepted=true。
- 子 loop 节点复用待实现，实现前不进 schema（R74）；用户程序的 decision 可带 pause_reason。
- 运行目录独占：Store 打开时持有目录锁（fcntl.flock），run/resume 全程持锁，第二个进程打不开。
- iteration 用户程序和 program 节点一样受边界约束：跑完树必须没变（变了算 interrupted 之外的 boundary_violation），用量记进 rule_evaluated.usage。
- 碰树的并发：写树节点（agent、program）同一时刻只跑一个，且与读树节点（check、judge）互斥；check/judge 彼此也串行；model、notify、gate 不碰树随时可派。原因：同一 worktree 下并行的 diff 分不清是谁的，读树节点会把写者的改动算到自己头上。
- run_finished.totals.costs 按币种分账。
- program 的 idempotent（默认 true）：false 时中断的尝试不自动重跑，暂停 blocked 等人。
- 预解析的 argv 通过 NodeContext.resolved_argv（可选字段）交给 runtime；有它时 runtime 原样执行，不再改写。
- node_started 带 tree_before；中断恢复把工作树回滚到该尝试的 tree_before，不是整轮 base_tree，前面节点已验证的产出不丢。
- 恢复时所有孤儿尝试都先回收进程（reclaim），不论之后是否重跑。
- 终点冲突：同一轮里只要有 ends=failure 的节点完成，本轮就是 failure，与声明顺序和完成先后无关；round_finished.ended_by 记真正收尾的节点，run_finished.outcome 取它的输出。
- 产物目录带轮号：runs/<loop>/<run_id>/nodes/r<round>/<node>.<attempt>/。
- 发布串行化：同一仓库的 linked worktree 共用 .git/pulseloop-publish.lock（flock）；锁覆盖目标读取、预检、update-ref CAS 和工作树同步。CAS 后目标分支若被别的写者移动，跳过同步、不报错，仍记录本次 published；服务不以锁外的分支新值否定发布。
- 发布恢复：source 已是目标祖先仍要核对检出目标的 HEAD、index、工作树；已同步则只补 published，reflog 确认本次发布更新且旧 index 与文件均完整时安全补同步，有本地改动/无法确认安全则 failure/unrecoverable 并带原因，不能报 success。published.commit 记 source（或已有合并提交）；目标分支额外提交不归本 run。
- 同步不移动分支：快进、非快进均用 plumbing 且禁用 hooks；同步后 index 与工作树必须等于预期树。不覆盖 untracked/ignored；非快进按 merge-tree 实际结果预检，含目录重命名落点。
- 非快进发布用 merge-tree + commit-tree 构造合并提交；合并树不经本轮验证，这是 fast_forward_only=false 的显式后果。接纳/检查只证明 source，不证明合并结果；explain 明示“允许合并，合并结果不经本轮检查”。
- judge 的 diff 以本轮 base_tree 为基线，不以 HEAD（agent 可能自己 commit）。
- 事件内外一致与输入绑定：node_finished/node_failed 必须对应已 node_started 的同一尝试，且 result.input_digest 等于 node_started 登记的值，reducer 强制。
- kernel 允许的阻塞 IO 只有 store：打开、追加、读日志，全是本地小文件；不写快照或缓存文件（R81）；其他文件一律不碰。评测夹具 golden 里的 snapshot.json 是录制时的状态投影，测试回放日志与它比对（见 evals/AGENTS.md），不是 Store 写出的文件。
- commands.allow 与 argv[0] 逐字相等才放行；forbid 是拼接后的子串匹配；路径里的 "." 或 "" 表示 workspace 根。
- 走过失败边的轮默认 failure，到达 ends=success 才翻成 success；failure 轮永不接纳。budget.minutes 是挂钟时间。
- 内核不是沙箱：boundary.commands 和 network 对 program 由内核核对 argv 和声明，对 agent 只能交给 backend 尽力落实，内核事后 diff。
- 业务重试带反馈：services 将触发节点的 judge.reasons、check.findings.message 或非基础设施 error.message 填入 retry_scheduled.note；人工留言存在时放在理由前面。重跑的 agent 把 note 追加进任务，中断恢复也保留；基础设施原地重跑不注入修改理由。
- 失败与重试：backend_error/provider_error/invalid_output/timeout/idle_timeout/killed 只消耗 infra_retries 并原地重跑；check fail、judge block、gate fail、retry.when 命中及其他非基础设施失败才走 retry.from。两类配额独立，对应当前失败的配额耗尽后走 --fail 边，没有则本轮 failure；interrupted 不计数；quota_exhausted（额度用完/限流，可带 reset_at、retry_after_seconds）两类配额都不消耗、不走 retry.from，分三种情形：有池（节点带 params.executors）且调度器选得出下一个候选时，原地换执行者重跑（retry_scheduled.switch=true，另记 switches，上限为候选数）；无池时是终结失败，直接走 --fail 边，没有则本轮 failure；候选耗尽（调度器一个都选不出）时轮级暂停 paused(reason=budget_exceeded, no_executor=true，可带 earliest_recovery)。
- judge：API 型 provider 或 CLI 型 backend 二选一；CLI 型跑完 tree 必须没变。
- iteration：判定顺序固定 accept → exit → pause → restart.when → decide → continue，先命中者生效。accept 单条或列表（全部成立）。iteration 里的用户程序槽位（rule.program、decide、restart.from.program）用 user_program：node_file 或带 timeout_seconds 的 argv，不许 builtin。
- 边界：write_paths 与 forbid_paths 冲突时最长前缀赢。
- 内联 argv 的 program 必须在节点上声明 timeout_seconds。
- catalog：nodes 和 patterns 按 kind/name 索引，每种恰好一条；commands 至少含 init add remove set then branch retry fanout validate explain；installed 列 backends/models/providers/channels 的名字、帮助、参数和能力，programs 列当前目录扫到的 .node.yaml。
- response.errors[].fix 只放可执行命令，解释放 hint。
- response：ok 表示命令本身成功，summary.valid 表示 loop 此刻能否通过 validate，两者独立；ok 与 errors 为空互为充要。
- 事件 id = {run_id, type, round, branch, node, attempt, payload} 规范 JSON 的 sha256，不含 ts 和 seq；重复写入等价于一次。

## 留给 graph.py / doctor 的校验（schema 表达不了）
普通边无环、retry.from 是祖先、条件字段与 from 种类匹配、else 边有兄弟、human_required_before 路径上有 human gate、模板引用的 vars 已声明、agent.write_paths ⊆ boundary.write_paths、内嵌 output_schema 与条件边字段对得上、program/node 的 network 声明与 boundary.network 不矛盾。

## 现状
- cloud-relay（2026-12-17）：`result.schema.json` 的 `out_agent` 新增可选 `remote_ref {origin?, branch, base_sha, commit_sha}`（`additionalProperties: false`），用于纯云端接力模式把远端提交引用直接传给下游云端节点；同步重生成 `kernel/types.py`，正例 `examples/result_agent_remote_ref_ok.json` 与反例见 `tests/contracts/test_cloud_relay_contracts.py`（`tests/contracts` 474 passed）。
- retry-continue（2026-11-26，2026-11-27 合入 main）：loop 节点 retry 加可选 mode（redo/continue），design 的 on_fail 加同名字段（含 assumed 包装）；不写等同 redo。event.schema 不改（方式不进 payload，because 由构造函数写）。新正例 loop_retry_continue.json、design_retry_continue.json 与反例在 tests/contracts/test_retry_continue_contracts.py；tests/contracts 436 passed。证据见 docs/audits/2026-11-26-retry-continue/fix-verify.md。
- openai 联网搜索与强度（2026-11-21）：design 的 with 加 web_search{max_calls}（effort 说明放宽到 provider）；loop 的 params_model 加 web_search（与 backend 互斥），effort 不再只限 backend；result 的 call 加可选 effort（含 default）与 web_search 痕迹；catalog 的 installed.models 加可选 efforts、web_search。
- U 线（model-cli，2026-11-18 合入 main）loop 与设计稿支持 CLI model，正式目录契约接收可选布尔 no_tools_capable。
- 2026-11-13 第五轮（audit5）六线合入 main。本层改动（N 线）：没实现的字段与取值不进契约（R74）——删 loop.schema 的 params_loop、restart.from 的 human、iteration.merge 与 reentry.trigger/args，event.schema 的 human_action skip/retry/pause、accepted_by 与 decision.by 的 human、rule_evaluated slot 的 merge；描述改为 7 种节点、catalog 三段各 ≤2000 token、产物目录带轮号；result.schema 的子 loop 历史结果形状不动。决定见 docs/decisions/2026-11-12-contracts-prune.md。
- 合并树验收：tests/contracts 353 passed，0 failed；生成类型与四份夹具 id 检查通过；证据见 docs/audits/2026-11-12-audit5/contracts/fix-verify.md。
- 待办：event.schema 的 boundary_resolved.resolver 枚举与方向文档 §10 仍含 judge，没有路径写出。
- I 线（2026-11-17 contracts-fix6）：用户程序返回去掉 boundary_violation、restart 必带 pause_seq、失败轮不许 accepted、paused 的 node/attempt 成对（决定 docs/decisions/2026-11-17-contracts-fix6.md）；date-time 校验偏移分量；账本联合五个成员都具名；删 llm_call；七处边界与三条新字段补实例；说明对齐现行生产者。tests/contracts 413 passed；证据见 docs/audits/2026-11-17-audit6/contracts-fix6/fix-verify.md。
- 细则见 docs/architecture/layers/contracts.md；历史见 docs/history/contracts.md。

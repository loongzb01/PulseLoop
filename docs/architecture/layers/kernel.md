# kernel 层内细则

> 2026-11-01 从 src/pulseloop/kernel/AGENTS.md（26ab730）逐字搬来，仍然有效；改本层前读相关节，改了规则在这里改。长期规则见 ARCHITECTURE.md，层的入口见 src/pulseloop/kernel/AGENTS.md。

## 改动规则细则（原"改动规则"下各批语义）

### 第一批定下的语义（2026-10-09，审计后修订）
- 事件 id：缺 node/attempt 时以 null 参与计算；构造时 payload 顶层为 None 的键视为没给。paused、human_action 必带 after_seq（构造时日志最后一个 seq），参与 id；reducer 拒绝 after_seq 超过日志末尾。
- retry_scheduled：payload.trigger 是未通过、触发重试的节点；业务重试的外层 node 是 retry.from，基础设施重试的外层 node 与 trigger 相同；attempt 是目标刚结束的尝试号。
- 结果绑定输入：node_finished/node_failed 必须对应已 node_started、还在跑的同一 (node, attempt)，且 result.input_digest 等于 node_started 登记的值；node_progress 同样要求已开始。夹具缺 node_started 是夹具的错。
- 用量：usage 是该次尝试到此刻的累计值，按字段合并（后报里有的字段覆盖，没有的保留旧值），node_progress 和 result.usage 都这样。节点、支线、运行按尝试位置增量更新小计。从公开账本构造且没有小计索引的 State 按尝试账本顺序重建一次。费用按币种精确累计，投影写入 costs。浮点列保留按账本顺序累加的结果，历史位置的浮点列变化时仅重算受影响的列。run_finished.totals 覆盖总用量和终态费用预算读值，有 per_branch 时覆盖各支线。
- run_finished status=success 必须至少有一轮 round_finished outcome=success。
- 越界裁决顺序：resolver=human 的 boundary_resolved 必须在同一暂停内、回答当前暂停的 human_action 之后（处理相同）、resumed 之前，不要求紧邻（2026-10-09 放宽）；人选了 allow/revert_files/reject_round 的暂停，resumed 前必须已有 boundary_resolved。
- 越界裁决与暂停对应：reason=boundary_violation 的 paused 在 reduce 时记下本支线最近一条未裁决越界的 seq（pause.violation_seq），没有就拒绝。有暂停时 boundary_resolved 的 violation_seq 和 branch 必须与当前暂停一致，否则拒绝；任何裁决都只能在越界所在的支线上发。
- reducer 还拒绝：seq 不连续；首个事件不是 run_started；第二个 run_started 不是 resume（resumed_from_seq 必须等于 last_seq，loop_digest 不许变）；节点事件所在轮没开始或已结束；过期尝试的事件；已结束的尝试再结束；同一时刻第二个暂停；回答不指向当前暂停、不在选项里或重复回答；暂停中 round_finished；选的支线不在前沿；支线重复创建或剪不存在的支线。
- 人工 select 在回答事件对应的暂停前沿中，逐项按原名或完整支线名的 digest 匹配。没有匹配或匹配到多条支线时拒绝事件。状态投影保存还原后的原支线，供同答比较和执行使用。日志事件保留原表示。
- store 读写边界都核对：append 和 replay 都按内容重算 id、过 event schema，再交给 reducer。append 顺序（2026-11-17 J 线按实际改写）：broken 检查 → id 必须是字符串 → 定 seq（已见过的 id 取原 seq）→ 按内容核对 id（同 id 不同内容报错，不静默去重）并过 schema → 查重（重复追加返回旧 seq、不写，但这次传入的事件仍被校验一次）→ run_started.loop_digest 与 loop.json 一致 → reduce（抛则什么都不写）→ 写一行规范 JSON 并 fsync。写盘或 fsync 出错后 store 进入 broken，拒绝后续 append，必须走恢复（Store.open() 或 open_log()）。恢复一开始就置 broken，回放、摘半行、截断、fsync 日志和目录全部成功才清除，任何一步失败都保持 broken。
- store 路径：loop 名和 run_id 必须是单个路径分量（不许空、.、..、/、\、绝对路径）。loop.json 写临时文件、fsync、再 rename。
- 回放时最后一段没有换行符视为崩溃窗口里的半行：摘到 events.jsonl.torn 并截断日志；中间坏行直接报错。
- 改了事件夹具内容后跑 python3 tools/refresh_fixture_ids.py，把 id 换成按内容算的真 id。
- graph 入口：所有没有入边的节点，孤立节点也算入口；多节点 loop 里的孤立节点报 ISOLATED。UNREACHABLE 只剩成环、没有入口能到的节点。
- graph 边：同一 from、to、when 三者全同才报 DUPLICATE_EDGE；相同条件指向不同节点是合法扇出；on_failure 边每个 from 只许一条。retry.from 可以是自己或祖先。从 human gate 出去的边只有无条件或 verdict 只取 pass 时算"经过了人"。条件取值也查（BAD_VALUE）。
- graph 字段检查三态，只有确定不存在才报 BAD_FIELD：布尔 false、type 不含 object/array 却还要往下走、封闭对象（additionalProperties: false）里没有该字段。布尔 true、非本地或带约束性兄弟的 $ref、allOf/anyOf/oneOf/not/if/patternProperties 等、开放对象都判"无法静态确认"不报。本地 $ref 会解析，但解析路径或字段路径上遇到根以外带 $id 的子 schema 就整段判为无法确认（不实现 $id 作用域）。node_file、builtin、没给 output_schema 的 argv 不查；node_file 的 network 留给 doctor。
- graph 的 code 闭集：EMPTY UNKNOWN_NODE SELF_LOOP DUPLICATE_EDGE MIXED_EDGES ORPHAN_ELSE MULTIPLE_ON_FAILURE BAD_FIELD BAD_VALUE BAD_CONDITION CYCLE UNREACHABLE ISOLATED RETRY_NOT_ANCESTOR CONTINUE_NOT_AGENT BAD_SESSION WRITE_PATHS_OUTSIDE NETWORK_CONFLICT UNDECLARED_VAR BAD_INPUT BAD_TEMPLATE SKIPPED_ANCESTOR_REF FAILED_ANCESTOR_REF OUTPUT_NOT_OBJECT NOT_JUDGE UNKNOWN_METRIC DUPLICATE_METRIC BAD_RULE BAD_PRECONDITION MISSING_GATE。字符串 iteration 规则统一交 driver.parse_rule；解析失败报 BAD_RULE，fix 给出可执行的 set iteration.<槽位>.<下标> builtin:no_regress（替换建议，不自动修改定义）。

### 第二批定下的语义（2026-10-09，审计后修订）
- 第二批全是纯函数：输入 loop 定义（已过 schema 和 graph.check）+ State + 运行时交回的数据，输出"下一步做什么"的数据或事件 dict，services 去执行。
- reducer 为调度新增（不改公开签名）：节点字段 since（最近一次 node_started/node_skipped 的 seq）、retry_seq（最近一次被选为重跑目标的 seq）、retries（本轮作为触发者排过几次业务重试）、可选 infra_retries（基础设施原地重跑次数，首次出现才写入）、override（人对挂在本节点的暂停的 approve/reject，带 attempt，只对那次尝试生效）；pause 记下外层 node/attempt；node_progress 的 session_id 记到节点。reduce/fold 提供关键字 loop（第七批起节点开始/结果事件必须给），Store 总会传。
- node_skipped：正在跑的拒绝；已完成或已失败的节点改判跳过，必须有作废依据（某个祖先的 retry_seq 大于它的 since），祖先按 loop 的图找；没给 loop 的 node_skipped 在入口就被拒（2026-11-12 起，见 contracts-prune5 节）。
- Store.loop() 返回深拷贝；store 核对事件用的图只来自 loop.json 的内部缓存，调用方改返回值不影响它。
- 模板：独占整个字符串（两侧可有空白）保留原值类型；插值时非字符串写紧凑 JSON；output_schema 子树不展开；引用缺失抛 TemplateError（带位置）。input_digest 的 env 值只进 digest。
- 作废：祖先的 retry_seq 大于本节点的 since → 作废，重新待跑，尝试号 = attempts + 1；重跑 from 时它的全部后代都作废。作废不能先于运行生命周期：正在跑的节点永远是 running，不重派、不跳过。要排重试而重跑目标或它的后代还有在跑的，Plan 只给 waiting（不派新活），都结束了才给 retry。
- 有效结果视图 scheduler.current_outputs：本轮已结束、未作废节点的有效输出。driver 读指标、读 judge 规则只用它。
- 失败判定按种类：基础设施 node_failed 只消耗 infra_retries 并原地重跑自身；check fail、judge block、gate fail、retry.when 命中及其他非基础设施 node_failed 只消耗 retry.max 并回 retry.from。业务计数 = 触发者自己的 retries，基础设施计数 = infra_retries（都不用会被作废抬高的 attempts）；有对应当前失败的配额时出边不判，同一 target 一次只排一条重试，interrupted 不计数。
- 出边：无条件边要 from 成功；字段条件要 from 有输出且取值相等（布尔只等于布尔，数字按值比较，1 等于 1.0；图推断与调度共用 graph._same_value）；else 要 from 有输出且同源字段条件都不成立；on_failure 要 from 终结于失败；from 被跳过则都不走。
- 轮结果：终结失败的节点没有出边被走 → failure（定局）；ends 节点成功 → 它的 ends（定局）。全部走完时，走过任何失败分流（从终结失败的节点走出去的边：on_failure、check status=fail、judge block、gate fail、else 等）→ failure，只有到达 ends=success 才翻成 success；没走过 → success。默认 accept 永不接纳 failure 轮。
- join=all：入边全部已判且至少一条走了才就绪，全判完一条没走就跳过；join=any：任一条走了就就绪。同一次 plan 内的跳过会向下游传播。
- Plan 优先级：暂停中 → 空；有重试 → waiting 或 retry；有 judge 等人 → pause（blocked）；已定局 → 不再派新活，在跑的都结束才给 round_outcome；否则 ready/skip，human gate 或 all_pass 的 on_warn=needs_human 没人回答时给 pause（reason 用 gate 的 reason，默认 action_permission）。plan 按支线自己的活动轮算，不看 state.round。
- gate 由内核算输出（gate_output）：human 模式用人的回答（by=human，decided_by）；all_pass 看实际走过的上游 check/judge/gate 判决，有 fail/block 即 fail，有 warn 按 on_warn。judge needs_human 被人 approve 视为 pass、reject 视为 block。暂停选项固定为 批准/驳回/停止。
- 接纳：失败的轮永不接纳；没配 accept 时成功即接纳（builtin）；列表全部成立才接纳，先判不需程序的，有一条不成立就不跑程序；有 judge 参与则 accepted_by=judge，否则有程序则 program，否则 builtin。
- improve/no_regress 失败即关：所需指标本轮缺失 → 不成立；上次接纳的那轮缺该指标 → 不成立；本支线没接纳过的轮时，指标齐全才成立。no_regress 要求 iteration.metrics 全部齐全。
- 进展、指标缺失与 stall 的现行口径见 ARCHITECTURE.md R42；比较紧邻上一次接纳轮，不能跳过缺指标的接纳轮。stall n = 本支线最近 n 轮都没进展，prune 用同一定义，可以剪空前沿。
- decide 顺序：exit 规则 → 隐含 max_rounds（stop rounds）→ 隐含预算（stop budget，除非 exit/pause 里显式写了 builtin:budget）→ 前沿为空（pause no_progress）→ pause 规则 → review_every → restart.when → decide 程序 → continue。stop_reason：reached/improve/no_regress/judge → goal_reached，rounds → rounds，budget → budget，stall → no_progress，程序给的值必须合法。pause 原因：stall → no_progress，budget → budget_exceeded，其余 → plan_review。
- 用户程序：返回 [ProgramRequest]，只含按判定顺序第一个没结果的那个（key 是 loop 里的 JSON pointer）。结果按 loop.schema.json#/$defs/user_program_returns 校验并要求合槽位（accept 要 accept、exit/pause/restart/decide 要 decision、restart.from 要 restart_from），不合格抛 RuleError，不替程序编 stop_reason。交给程序的 round 是被评估支线的当前轮号。
- 轮次按跑完的最大轮号算。预算比较总用量，支线账本只用于显示：cost 只比 budget.currency；tokens 逐次尝试取 total_tokens，没有再取 input+output，再求和；minutes 是挂钟时间 now - run_started.ts，配了 minutes 时 decide/evaluate_accept/budget_exceeded 必须给 now；达到即算超。金额累加与阈值比较按十进制（见 kernel-rules6 节）。
- 前沿：best/top 按第一个指标在各支线最近一次被接纳的值排序，没值的排后面；ids 只留前沿里有的；ask 返回 "ask"。
- 边界：按路径分量前缀匹配，"." 和 "" 是 workspace 根（长度 0 的前缀，匹配所有路径）；forbid 与 write 最长前缀赢、同长 forbid 赢；forbid 赢 → reverted；有写范围（boundary.write_paths 或 agent_write_paths）而不在其中 → write_paths flagged；没有写范围只看 forbid。commands.allow：argv[0] 必须与某一项逐字相等，不按 basename 放行；forbid 按拼接后子串匹配。network 默认 true。

### 第三批定下的语义（2026-10-09）
- rule_evaluated：必带 after_seq（参与 id，reducer 要求 ≤ last_seq），同一程序两次相同返回是两条记录、两笔费用，同一事件重放仍幂等。iteration 用户程序每跑一次记一条，记进 (round, branch) 那一轮的 rules 列表（轮已结束也收，因为轮末判定在 round_finished 之后）；带 usage 时进账本。because："iteration 的 <slot> 程序跑了一次，返回 <紧凑 JSON，超 80 字截断>"。
- decision(pause) 必带 pause_reason，reducer 也查。driver：stall → no_progress，budget → budget_exceeded，review_every → plan_review，前沿空 → no_progress，judge 暂停规则 → plan_review，用户程序 → 它返回的 pause_reason（user_program_returns 的正式字段，非法值被 schema 拒成 RuleError），没给则 plan_review。
- interrupted：node_failed 且 error.kind=interrupted 时节点状态记为 interrupted，不算失败、不计 retries、不走失败边；scheduler 以 attempts+1 重派。scheduler.orphans(state, branch=None) 列出 node_started 之后没有结束事件的尝试 (node, attempt)，services 在 resume 时按 state.frontier 逐支线调用，对每个发 node_failed(interrupted)。
- node_progress 的 lines、bytes 是累计值，reducer 记到节点；because 有 lines 时写"已输出 N 行"（note 优先）。
- State.branches[branch] = {created_commit, from_branch, from_round, created_seq}；main 的 created_commit 是 baseline_commit。to_plain 提供可 JSON 序列化的独立投影，修改投影不影响不可变 State。
- 发布不是节点（契约 139db7c）：loop.publish 存在且 require_human 不为 false 时，graph 要求每条成功路径经过 mode=human 的 gate，否则报一条 MISSING_GATE，at=/publish，fix"发布前必须有人批准：add gate approve --mode human 并接在成功路径上"。成功终点（第七批修订）：所有 ends=success 节点，加上所有出度为 0 且不是 ends=failure 的叶节点。终点本身是 human gate 算经过（人驳回则 gate fail，本轮不会 success）。
- published（第七批按 f3b8a73 修订）：payload.source 等于本支线最近 accepted=true 的 round_finished.commit，且事件轮号等于那一轮；fast_forward_only 不为 false 时 payload.commit 必须等于 source，为 false 时允许目标 commit 是另一合并提交。同一轮只发一次；State.published 记 {seq, round, branch, to, source, commit, previous}。
- 发布的动态门禁（静态门禁查路径，动态门禁查事实）：loop.publish.require_human 不为 false 时，published 要求该轮里有 mode=human 的 gate 以 verdict=pass、by=human 完成。reducer 在 node_finished 时把这类 gate 记进轮记录的 human_passes；没给 loop 无法核对，拒绝 published。挡住"human gate 被条件跳过、普通终点 success"这类静态检查看不出的绕过。
- 未裁决越界挡接纳：State.open_violations(branch) 是该支线还没有 boundary_resolved 的越界；非空时 reducer 拒绝 round_finished accepted=true（accepted=false 照收）。forbid 命中的自动回滚也要由 services 发 resolver=policy 的 boundary_resolved。
- 运行目录独占：Store.create/open 用 fcntl.flock 独占锁 run_dir/.lock，持有到 close()（支持 with）；第二个打开者（别的进程或同进程另开的 Store）抛 StoreError("运行目录被占用")；关闭后 append 被拒。重开同一目录前先 close。所有写入与恢复入口（open_log、append、node_dir）都先查锁，没经 create/open 打开或已 close 的对象一律 StoreError；只读的 replay、read_events、read_history 不要求锁。持锁时 read_history 返回独立列表，元素共享深只读的缓存事件（open_log 严格读一次，append 成功逐条接上）；read_events 在交付普通 JSON 时复制容器。broken 后改回严格读盘。T8 在服务释放锁前与磁盘记录逐条对照，并以替换私有缓存行验证它能检出差异。EventReader 在普通文件上分块核对完整旧前缀，匹配时只校验新完整行，变短、换 inode、前缀对不上时重新读完整文件并校验。读期间文件持续变化时报告忙碌，保留上次验证前缀。没有快照文件（R81）。
- 碰树并发：三类节点。写树（agent、program）一次只跑一个（2026-10-29 起，原为最多 max_parallel_writers 个：并行写者共享工作树，changed_files 分不清是谁改的，按路径撤回与中断回滚没有依据，见 §17"写者也串行"；参数保留，只能往下调）。读树（check、judge，不论 provider 还是 backend，跑时核对 tree_before/after）与写树互斥：有写者在跑或本次已放行写者就不派读者，有读者在跑或本次已放行读者就不派写者；读者之间也串行（2026-10-29 起，原为可并行：读者共享工作树，一个读者的临时文件会进另一个读者的 tree_before，回滚与中断恢复没有可信起点，见 §17）。不碰树（model、notify、gate）随时可派。max_parallel 管读树与不碰树的合计。放行按拓扑顺序（同一波按声明顺序），先放的那一类挡住另一类。原因：并行时读者会把写者的 diff 算到自己头上（services 审计实测 program/check 并行，check 被错归越界）。
- run_finished.totals：有 costs 时按 costs 汇总；usage.cost/currency 只在单币种时填，填了必须与 costs 唯一项一致，否则 reducer 拒绝。state.run_totals(state) 按此规则生成 totals。

### 第五批定下的语义（2026-10-09）
- round_candidate {tree, changed_files}：本轮节点工作结束、轮末判定开始前的工作区树，记到轮记录的 candidate_tree / candidate_files；只在该轮还没 round_finished 时接受，同轮重复以后者为准（判定程序改树回滚后可能重记）。because"第 N 轮候选树 <tree 前 7 位>，改了 K 个文件"，没给 changed_files 时不写个数。
- rule_evaluated.invalidated：程序改了树或越界，输出作废但仍记录。构造函数默认 False 时不写进 payload（与 schema 默认一致，旧事件 id 不变）。reducer 把 invalidated 记进轮记录 rules 的每一项，并在轮记录的 invalidated_rules 里列出作废判定的 seq，services 不用自己读日志判断。

### 第六批定下的语义（2026-10-09）
- MIXED_EDGES：同一 from 的出边里，无条件边不能和字段条件边或 else 边并存（字段走"另一边"时无条件边照样走，两边都跑）。每条冲突的无条件边报一条，at=/edges/<i>，message 列出与之冲突的条件边，fix 是 remove <from> <to> 或改成字段条件。无条件扇出到多个目标合法；on_failure 边可以和任何边并存。

### 第七批定下的语义（2026-10-10，fix-kernel）
- node_started/node_finished/node_failed 必须提供 loop，节点必须存在；result.kind 必须等于定义种类（2026-11-12 起 node_skipped/executor_selected/retry_scheduled 同此口径，见 contracts-prune5 节）。Store 与 Sim 显式传 loop；没给定义的生命周期事件一律拒绝。
- 生命周期：running 尝试不能被同节点新 node_started 覆盖，不能成为 retry_scheduled 目标；本轮有 running 时不能 round_finished；failure 轮不能 accepted=true。Store 全部在落盘前拒绝，保持状态和日志不变。
- Store.open/replay 每次读取 loop.json，规范 digest 必须等于日志内所有 run_started.loop_digest，不同抛 StoreError("定义与日志不一致")，在半行恢复写入前拒绝。read_events_strict(path) 只读逐行解析、过 schema、重算 id；不带换行的最后一段一律丢弃，不修改文件。它只校验事件，不替代带定义的 reducer/Store 回放。
- 执行者配置的 max、probe.threshold_pct 必须能无溢出地转为有限 float，非法原值无法格式化时错误消息以类型占位；window、cooldown、probe.every 解析为正秒数且不超过 366d，解析异常按字段返回 BAD_WINDOW/BAD_COOLDOWN/BAD_PROBE。ledger.check_entry 的 kind 必须先判字符串再查分支；非字符串作为坏行记行号与原因，继续读取后续 charge。
- retry.from 指向本轮被条件跳过的祖先时，重试不可执行，触发节点按重试耗尽走失败边或本轮 failure；Plan.reasons 给出原因，不产生 attempt=0 的事件、不消耗重试计数。
- retry.from 没有节点记录或记录的 attempts=0 时均按未开始处理，不排 retry_scheduled、不消耗业务配额，走正常派发。plan 的 max_parallel 显式传非正值时在入口抛 ValueError，消息含参数名和值；None 仍表示缺省。
- Ready.inputs 以节点 id 为键，含本轮所有实际跑过且未作废的祖先输出（含间接祖先与有效失败判决），不含跳过、正在跑、已作废或无输出的节点。all_pass 的判决来源仍为实际走入的直接上游。
- output_schema 的数组字段允许非负整数下标（只认 ASCII 数字，模板、本地 $ref 同此），按 prefixItems/items 继续查字段；布尔 schema、组合/$ref、开放对象仍沿用三态检查，确定不存在才报 BAD_FIELD。
- 发布门禁同时检查全部 ends=success 节点和全部非 ends=failure 的叶节点；每条路径都要经过 human gate 的批准边，终点自身是 human gate 也算。
- gate 暂停的 prompt 先 template.expand，使用 run.vars 与上述祖先 inputs；缺失引用继续抛 TemplateError，不展示未展开模板。published 的 source/commit 采用第三批条目中已修订的语义。

### 第八批定下的语义（2026-10-10，fix3-kernel）
- 终点冲突与声明顺序无关：终结失败的节点没有出边被走 → failure（ended_by 为空）；同一轮只要有 ends=failure 的节点完成就是 failure；多个 ends=success 完成取最先完成的（按结束事件 seq，reducer 记为节点的 finished_seq）。Plan.ended_by 是真正收尾的 ends 节点，services 把它写进 round_finished.ended_by；reducer 校验 ended_by 在本轮已完成且定义里带 ends（没给 loop 无法核对，拒绝），并记进轮记录。
- retry.from 尚未开始（join=any 只跑了一侧，另一侧从未执行）：不排 retry_scheduled（没有可重跑的尝试，attempt=0 的事件非法），该祖先按未开始走正常派发——重试从它的最早未完成前置开始；它跑过之后retry 正常排。若它之后被条件跳过（派不出），由 retry_blocked 按重试不可执行处理，与被跳过祖先同款：reasons 说明、不消耗配额、不产生 attempt=0 事件。
- node_started 可带 tree_before，reducer 记到尝试上；scheduler.orphans 返回 Orphan(node, attempt, tree_before)，services 恢复时先把工作树回滚到该尝试的 tree_before（不是整轮 base_tree），再发 node_failed(interrupted)。
- Store.node_dir(node, attempt, round=None) → nodes/r<round>/<node>.<attempt>/；过渡期 round 可省略，用 state 当前轮。
- run_finished 可带 reason（人话原因，尤其 unrecoverable 时写具体异常），reducer 记进 state.run；because 在 reason 存在时附在后面（2026-10-14 run-backends）。

## creation-fix4（2026-11-02）

types.py 由更新后的 contracts 重新生成，Kind 不再含 loop，Catalog 可带 skipped。

仅 I10/I6 的生成物；没有修改内核逻辑。 逐项证据及边界见 fix-verify。

## contracts-prune5（2026-11-12）

- 节点事件的定义核对（N1）：reduce 的 NODE_EVENTS = node_started、node_finished、node_failed、node_skipped、executor_selected、retry_scheduled。没给 loop 一律拒绝（"没有 loop 定义，不能接受 <type>"，已见 id 也不放行）；外层 node 不在定义里拒绝（"节点 <node> 在 loop 定义中不存在"）；retry_scheduled 的 payload.trigger 同样核对。结果事件还核对 result.kind。
- boundary_violation 不在 NODE_EVENTS 里：services 的轮末候选树漂移（rounds._check_candidate）用定义外的 candidate_<i> 当外层 node 记越界。是否收紧待用户裁定（见 fix-verify 的"需要用户裁定"）。
- 内核不再认识子 loop 节点（N2）：graph.FIXED_OUTPUT、scheduler.WRITERS（只剩 agent、program）、events.result_summary 都没有 loop 分支；历史 loop 结果按通用"输出 N 个字段"摘要。
- 回答暂停的动作 ANSWERS = approve reject select allow revert_files reject_round continue（N5）；HUMAN_ACTION_LABEL、ACCEPTED_BY_LABEL 与 event.schema 闭集一致。
- 基础设施原地重跑留言由 events.infra_retry_note 生成，because 用 events.infra_retry_prefix 识别，两处共用一个开头（N7）。
- retry.mode=continue 时 retry.from 须是 agent（CONTINUE_NOT_AGENT，fix 为 set <节点>.retry.mode null）；events.retry_scheduled(mode="continue") 不许带恢复字段，because 末尾加 CONTINUE_WORDS“在原会话里接着改，不撤回改动”，方式不进 payload、id 不变（2026-11-26 retry-continue）。

逐项证据见 fix-verify。

## kernel-log6（2026-11-17，J 线）

- 定义副本（B-01）：Store.create 写 loop.json 保留传入定义的键序（声明顺序），不再按键名排序；digest 仍与键序无关，修前写的排序副本照旧能打开与恢复。声明顺序是否进入定义身份待拍板。
- 终态投影（B-03）：run 已结束时 scheduler.plan 给空 Plan、scheduler.orphans 给空表；节点的历史状态（含 running）与轮记录原样保留，不改写。终态下节点状态由读者按运行状态解释：finished 运行里的 running 只表示"结束时那次尝试还没交结果"，不是还在跑。
- reducer 封闭清单（B-02②、B-04、B-05、B-06、B-11），全文见 2026-11-17-kernel-log6 决定。要点：success 且 stop_reason 为 rounds/budget 必须有接纳轮；挂节点的 paused 核对定义节点与当前尝试号（借名 candidate_<i> 的越界暂停除外）；retry_scheduled 的触发者本轮要有已结束的尝试、对应类别的配额没用完；带轮号的事件轮号必须是该支线已经开始的轮；attempt 不得跳号；事件 id 必须是字符串。新核对都在事件原有处理之后做，原来就拒绝的形状报原来的错。
- 轮号约定（B-06，J2 修订）：run_finished 严格核对——services 取最近开始的一轮及其支线，reducer 要求有轮时 (round, branch) 是该支线已开始的轮，一轮都没开始时只能记第 1 轮。不回答暂停的 human_action（stop、note）记"当前轮"：services 取最近事件的轮与支线（可能是刚 branch_created、还没开轮的新支线），reducer 只要求它不超过已开始的最大轮号（没有轮时为 1）。回答暂停的 human_action 与 resumed 的轮与支线等于被回答的暂停（沿用 pause_seq 关联）。
- 当时没做的四条已拍板：B-02① 与 B-05①② 由 T 线（smallfix6）做了，见下节；B-05③"基础设施失败只能原地重跑"维持不做（2026-10-16 历史日志 b4320a 把基础设施失败记成回到 retry.from 的业务重试）。

逐项证据见 fix-verify。

## kernel-rules6（2026-11-17，第六轮 K 线）

- 十进制比较（B-07）：state.sum_usage 的 cost 按币种、按最短十进制表示（repr）在本地上下文里累加，结果写回 JSON 数（全整数是 int，有小数是最接近的 float；单个数原样往返，旧日志 totals 不变）；token 计数与 seconds 照旧用 +。driver 的 budget（cost/tokens/minutes）、improve 的改进量与 --min-delta、no_regress、进展、reached 的 --value 都用 Decimal 比较，规则阈值保留原文十进制（Rule.exact_min_delta/exact_value；min_delta/value 的 float 只给显示）。
- 阈值有限（B-19）：--value/--min-delta 写不成有限 float 的（如 10^320）parse_rule 抛 RuleError，graph.check 报 BAD_RULE（沿用原 fix）。
- 指标重名（B-08）：iteration.metrics 第二个及之后的同名指标报 DUPLICATE_METRIC，at=/iteration/metrics/<i>/name，fix 为 set iteration.metrics.<i>.name <名>_<n>（n 从 i 起，取未用过的名字，不超过 64 字符；T3：同一次 check 里前面几条 fix 已提议的名字也算用过，全部 fix 原样执行一遍即无重名）；doctor 原样转交。
- check 固定输出（A-04）：FIXED_OUTPUT["check"] 的字段集合 = checker.schema 顶层 properties（含 schema），测试从 kernel.types 内嵌 schema 读来守。
- 数组下标（B-10）：template.resolve 与 graph._deref 只认 ASCII 数字下标，"²" 等与越界同一口径（模板抛带位置的 TemplateError，graph 判无法确认）。scheduler.get_path 仍是 isdigit（J 线文件，未改）。
- 执行者选择（B-09、B-12、H-08a）：select 与 usage_in_window 在 prec=6000 的本地十进制上下文里算，不受调用方上下文影响。earliest_recovery 是最早可以重新选择的时刻（裁定 5）：探测快照保鲜截止点含右端点，若先到保鲜边界则将边界后的第一个可重选时刻向上取整到秒；快照报的窗口重置时刻在全部不可用时另以 window_resets_at 返回（没有就不带这个键），services 的暂停提示另写"额度窗口 … 重置"。快照年龄恰好等于 probe.every 仍新鲜，多 1 微秒过期。
- charge_id 全局唯一（B-13，裁定 6）：fold 按 charge_id 认身份；同一 id 出现在别的额度源下不计，记进 QuotaState.conflicts（charge_id, 计入的额度源, 没计入的额度源），select 对涉及候选额度源的冲突给一条 warning（executors.conflict_warning）。同源同 id 仍取 sort_key 大的、只计一次；ledger.contains/missing 本来就只按 charge_id。只有冲突时折叠结果与条目顺序有关（先出现的计入）。

决定见 2026-11-17-kernel-rules6；逐项证据见 fix-verify。

## smallfix6（2026-11-18，第六轮后续小线 T）

- 封闭清单加两条（与 J 线其它条同口径：原有处理之后做、没给 loop 不约束），全文见 2026-11-18-smallfix6 决定。T1：round_finished accepted=true 时 scheduler 对该支线本轮的可派发集合（plan(...).ready）必须为空。T2：retry_scheduled 的触发者本轮最近一次已结束的尝试是失败（node_failed，或 node_finished 而业务判决不通过，判定与 scheduler 同一份 _View._verdict，含人对 needs_human 的改判）；不是基础设施错误也不是额度用完时，外层 node 必须是 trigger 的 retry.from。基础设施失败的外层 node 是自身或 retry.from 都照收（B-05③ 维持）。
- golden 夹具（tests/kernel/fixtures/coding_events.jsonl）重写成合法故事：engineer 第 2 次真的跑（越界记在它的 node_finished 之前，暂停与裁决在节点结束之后，同 services/run.py 的 _finish_node 与 _settle），tests 第 2 次通过，review 通过，human gate 先暂停等人、批准后才跑，round_finished 带 ended_by=approve。26 条事件。
- 账本压缩（T5）：compact 对同一 charge_id 的多条 charge（不论是否同一额度源）整组同留同丢——组里有一条在窗口内就整组保留；没有冲突的账本结果与修前逐条相同。压缩前后 select 结果相同的保证不加限定。

## Model CLI

`types.py` 随 model CLI 的 loop、设计稿与目录契约重生成。CLI model 仍按 R34 与非碰树节点并行。各次尝试的上报用量沿用既有 token 汇总与预算判断。

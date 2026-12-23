# contracts 层内细则

入口与详细契约语义见 contracts/AGENTS.md，JSON Schema 是字段真相的唯一拥有者。

## 并发语义（2026-11-02，docs-fix4）

碰树节点（agent、program、check、judge）同一时刻只跑一个；check/judge 彼此也串行，model/notify/gate 不碰树可并行。现行语义由 ARCHITECTURE.md R34 拥有；本层 schema 没有新增行为或字段。

## creation-fix4（2026-11-02）

可运行节点闭集为 agent/model/program/check/judge/gate/notify。子 loop 未实现，不进入 loop.schema 与 catalog.schema 的节点入口；result.schema 里的历史结果形状未变。catalog 可选 skipped 列出程序扫描失败的路径及原因。node.schema 的对象是 .node.yaml 程序，节点 kind 枚举实际位于 loop.schema。新增 I10 支持节点正例与子 loop 反例；内核 types.py 必须由 gen_types 重生成。

## contracts-prune5（2026-11-12）

没实现的字段与取值不进契约（决定 2026-11-12-contracts-prune，先例 R46、R74）：

- loop.schema：删 $defs/params_loop；iteration.restart.from 只剩 best、seed 与 {program}；删 iteration.merge；iteration.reentry 只剩 precondition。
- event.schema：human_action_kind 去掉 skip、retry、pause（暂停选项与人的动作共用此闭集）；round_finished.accepted_by 与 decision.by 去掉 human；rule_evaluated.slot 去掉 merge。删之前全部已入库日志里这些取值出现 0 次。
- result.schema 的子 loop 历史结果形状（kind 的 loop、out_loop）不动，tests/contracts 的 test_subloop_outcome_needs_stop_reason 守它。
- 描述：节点闭集 7 种；catalog 按 R71 三段各 ≤2000 token；result.artifacts 位于 nodes/r<round>/<node>.<attempt>/。

## contracts-fix6（2026-11-17）

第六轮审计的 I 线。三条收窄见决定 2026-11-17-contracts-fix6：

- loop.schema：`$defs/user_program_returns` 的 pause_reason 去掉 boundary_violation（越界暂停只由引擎发出）；删没有引用的 `$defs/llm_call`；publish 与 fast_forward_only 的说明区分快进与合并两种结果。
- event.schema：human_action 的 restart 必带 pause_seq（人只可主动 stop/note）；round_finished 的 outcome=failure 时 accepted 只能是 false；paused 外层 node 与 attempt 用 dependentRequired 成对。because、via、run_finished.outcome、retry_scheduled.switch 的说明对齐现行生产者；node_started.session_id 与 totals.per_branch 标"只读兼容：当前引擎不产生"。收窄前 16 份历史日志 2352 条事件零命中。
- 生成器：date-time 校验偏移小时 00–23、分钟 00–59；账本 snapshot 补 LedgerSnapshot/LedgerSnapshotWindow，LedgerEntry 五个成员都是具名 TypedDict。契约测试改用生产的 FORMAT_CHECKER，不再复制实现。
- 示例与测试：tests/contracts/test_contracts_fix6.py 的 BOUNDARIES 表给七处合法边界各两个实例（H 线变异 61、64、65、66、67、69、70 逐个变红）；events_fix6_fields.jsonl 与 loop_fix6_effort.json 给 charge_id、no_executor/earliest_recovery、params.effort 正例；三条"缺 X"事件反例改成单点变异并断言修回后通过。

验证命令遵循根 AGENTS.md 与 .agent/commands.yaml；验收数字见 contracts/AGENTS.md 现状。

## Model CLI

Model 接受 `params.provider` 或 `params.backend`。CLI 参数可写 `effort`，取 low、medium、high 或 max。`backend` 与 `provider`、`temperature` 互斥。Model 不收 `pool`、`executors`。设计稿的 model 在 `with` 中选择 provider 或 backend。目录的 backend 条目可带布尔 `no_tools_capable`，旧目录可以省略。

# PulseLoop 长期规则

R 编号标识稳定的工程约束。来源列保留设计阶段的索引，公开说明见[设计与扩展](docs/design/pulseloop-v2-direction.md)。

## 定位与不做

| R | 规则 | 来源 | 验证
|-|-|-|-|
| R1 | 可信：只有验证过的产出成为下一轮起点，棘轮不可关闭 | §1、§9 | tests/kernel
| R2 | 看得见：画面是 (loop 定义, 事件日志) 的纯函数 | §1、§12 | tests/interfaces
| R3 | 任何人：便宜模型只靠 catalog 能搭出能跑的 loop | §1、§7、「构建模型」 | evals/run_eval.py
| R4 | 核心层不带领域假设，编码只是一个领域模板 | §1、§2 | 人审
| R5 | 不做 §14 列的五项（多 WP 协议、v1 兼容、通用调度、OS 沙箱、工作区抽象） | §14 | 人审
| R6 | 内核不是沙箱：agent 内部命令与联网只是声明，内核事后 diff；外部链接目标与共享 .git 元数据不在沙箱内 | §10；K 11-02 | 人审
| R7 | 自然语言创建、实际重复使用和跨领域复用分别验证。单次示例不能证明持续复用。 | 产品验收 | 人审

## 层与依赖

| R | 规则 | 来源 | 验证
|-|-|-|-|
| R8 | 依赖只向下：interfaces → services → runtime → kernel → contracts；authoring 旁路只认 kernel.graph/types/events；services 不依赖 authoring | §3；11-01 决定 | check_layers
| R9 | allowed 内的依赖不登记；其外的静态 import 登记 exceptions 并查过期；动态加载与 IO 所有权各登记理由（dynamic_imports、ownership_exceptions），不查过期 | docs-fix4；S 11-17 | test_check_layers.py（M10）
| R10 | kernel/store.py 独占事件日志写入；runtime 只报告事件；events.jsonl 字面量归 store.py，例外须登记 | docs-fix4 | check_layers：events_log_owner、kernel_io_owner
| R11 | interfaces 薄，不含业务逻辑；运行类接口经 services，创建类接口经 authoring；CLI 创建子命令是合法入口 | docs-fix4 | check_layers（依赖方向）；其余人审
| R12 | Python 类型从 contracts 生成，不手改；运行时不读 contracts/ | §3 | gen_types.py --check
| R13 | 插件走 entry point，内核不认识具体名字；AIG 只是可选 provider | §4、§5、「AIG」 | 人审
| R14 | 行数不设上限 | 「行数上限」10-11 | 人审

## 内核不变量

| R | 规则 | 来源 | 验证
|-|-|-|-|
| R15 | 状态只由事件日志折叠得出；日志只追加、写入原子 | §8 | tests/kernel
| R16 | 同一事件重复写入等价于写一次 | §8 | tests/kernel
| R17 | 节点结果绑定输入 digest | §8 | tests/kernel
| R18 | 判决只来自结构化输出；程序与 AIG 的 JSON stdout 严格 UTF-8；无法证明成功就不算成功；终态不可逆 | §8、L 线决定 11-02；P 11-12 | tests/kernel、tests/runtime
| R19 | 同一 run_dir 同时只有一个执行者（flock） | 「运行目录独占」10-09 | tests/kernel
| R20 | 没跑完的尝试以 interrupted 收尾，不计配额、不伪造结果 | 「崩溃窗口」10-09；10-29（见映射） | tests/services
| R21 | 秘密只从环境变量进；日志、产物与人工回答按 JSON 解码语义把放行的环境值换成 digest，没定论就省略；短于 8 字符的值、宿主基线变量（PATH、LANG、TMPDIR、HOME 等）与变更文件名不脱敏 | §10、「秘密」；10-29 脱敏三行（见映射）；J 11-02；S 11-17 | test_redaction_nested.py；test_runtime_integrity.py::test_redact_keeps_short_and_baseline_values_and_structure

## 运行语义

| R | 规则 | 来源 | 验证
|-|-|-|-|
| R22 | 单次 run 是 max_rounds=1 的 loop；iteration.max_rounds 是唯一开关 | 「单次 run 与迭代 loop」「跑几轮」10-11 | tests/kernel
| R23 | 基线是 git commit：状态是工作树文件，支线是 branch；拒绝子模块，节点 gitlink 为 invalid_output | §9；K 11-02 | tests/services
| R24 | 普通边不许成环，回边只由 retry.from 产生 | 「回边」10-09 | tests/kernel
| R25 | 参数模板只有 vars、inputs、workspace、run_dir；output 就是 stdout JSON | 「数据传递」「输出层级」10-09 | tests/kernel
| R26 | 失败按节点种类定义；重试先于失败边，on_failure 在重试耗尽后走 | 「失败与重试」「失败边」10-09 | tests/kernel
| R27 | 基础设施失败（含 runtime 自己的 git 失败）只耗 infra_retries 原地重跑，业务判决走 retry.from，两类配额独立 | 「基础设施失败原地重跑」10-16；P 11-12 | test_infra_retry_kernel.py；test_runtime_fix5.py（P3）
| R28 | quota_exhausted（含限流）是独立终结失败：不原地重跑、不走 retry.from | 「额度用完独立失败类型」10-18 | test_quota_run.py
| R29 | 走过失败边的轮默认 failure，到达 ends=success 才翻成 success；failure 轮不接纳 | 「失败分流」10-09 | tests/kernel
| R30 | 撤回（continue 不撤）按被作废尝试算，回最早碰树者的 tree_before，交错覆盖则 unrecoverable；按 lstat，不追随外链 | §17（见映射）；K 11-02 | test_run_integrity.py
| R31 | 恢复与回滚不动被忽略文件 | 「恢复不动被忽略文件」10-29 | tests/services
| R32 | 恢复认已落盘的恢复树，不符的磁盘按漂移拒收 | 「恢复认已落盘的恢复树」10-29 | tests/services
| R33 | 重试 note 收 target 本运行全部业务否决写明谁否，最近一次全文，有上限；continue 只发最近一次 | 「重试带反馈」等（见映射） | test_memory_fix3.py
| R34 | 碰树节点（写者与 check/judge）一次只跑一个；model/notify/gate 可并行 | 「写工作区的并发」10-09；10-29 两行（见映射） | tests/kernel
| R35 | check/judge 普通改树由 services 回滚到无残余，不判越界、不改判 | 「check/judge 不是写者」10-15、「只读节点回滚到无残余」10-29 | tests/services
| R36 | 发布不是节点：接纳后由 services 推进目标分支；默认只许快进，目标得到的就是接纳过的提交；允许非快进时目标得到未经本轮检查的合并提交；保证只到 ref CAS 与协作锁 | §9；K 11-02；S 11-17 | tests/services
| R37 | 接纳提交只以本轮基线为父；宿主 Git 命令禁钩子并关自动 gc 与维护 | §17；K 11-02；P 11-12 | test_commit_parent.py；test_runtime_fix5.py（P4）
| R38 | 未跟踪的 *.pyc 与 .pytest_cache/ 不算改动，已跟踪 .pyc 的修改仍算 | 「Python 缓存不算改动」等 10-19 | test_cache_excludes.py
| R39 | 有未裁决越界的支线不能接纳 | 「未裁决越界挡接纳」10-09 | tests/kernel
| R40 | 定局后删工作树与本 run 的 pl/ 分支，所有定局路径走同一个幂等出口；保留终态提示引用的分支；因漂移定局时保留工作树并提示路径 | §17（见映射）；K 11-02；M 11-17 | test_terminal_settle.py；test_resume_fix6.py
| R41 | 轮末只能 continue/pause/stop/restart，stop 带闭集原因 | §9、「迭代暂停」10-09 | tests/kernel
| R42 | 进展 = 接纳且 metrics[0] 优于紧邻上一次接纳；任一侧指标缺失不算进展，并计入 stall | 「进展与 stall」「指标缺失」10-09；11-02 决定 | tests/kernel
| R43 | 轮次/预算用完时有一轮接纳即 success | 「轮次/预算用完看全程接纳」10-20 | tests/kernel
| R44 | budget.minutes 是挂钟时间；预算按 cost+currency | 「时间预算口径」「预算币种」10-09 | tests/kernel
| R45 | iteration 用户程序每运行一次记 rule_evaluated | 「判定可见」10-09 | tests/kernel

## 边界与人工

| R | 规则 | 来源 | 验证
|-|-|-|-|
| R46 | 越界暂停交解决者；on_violation 只有 ask/revert | §10、「边界」；10-20、11-01（见映射） | tests/contracts
| R47 | 路径最长前缀赢；命令白名单按 argv[0] 逐字相等 | 「路径冲突」等 10-09 | tests/kernel
| R48 | human_required_before 与发布前审批必须经过 human gate | §10 | tests/kernel
| R49 | claude agent 只预先放行 Bash | 「agent 放行 Bash」10-15 | tests/runtime
| R50 | judge 的 needs_human 转 blocked 暂停 | §11、「needs_human」10-09 | tests/kernel
| R51 | 人工回答在接收时绑定暂停，重复不改绑，冲突 ANSWER_CONFLICT | 「人工回答在接收时绑定暂停」10-29 | test_answer_binding.py
| R52 | 回答落盘前的漂移不发 resumed、提示未应用；回答已落盘后的漂移先 resumed 再不可恢复定局，响应说明回答已应用 | docs-fix4；M 11-17 | test_engine_fix3.py：test_drift_during_pause_with_answer_does_not_fake_resumed、test_drift_after_recorded_answer_still_resumes_before_failing；test_resume_fix6.py：test_d05_drift_after_recorded_answer_says_applied_for_both_entries
| R53 | MCP 与 CLI --detach 由独立运行器跑、不随会话退出，CLI 前台运行随当前进程；resume 先写回答再起运行器；失败启动仅清独占资源 | 「运行独立于会话」10-15、J；S 11-17 | tests/services
| R54 | harness 里 run/resume 跑到停点返回进度；模型不得替人回答审批 | 「harness 里的运行是一次对话轮」10-15 | test_mcp.py

## 执行者与额度

| R | 规则 | 来源 | 验证
|-|-|-|-|
| R55 | agent/judge 的执行者写死在 loop，缺省编译期填默认 | 「route」10-09、「模型由 loop 决定」10-14 | test_compile_models.py
| R56 | 执行者由程序确定性选择；池编译时展开冻结；全部不可用时轮级暂停 | 「执行者调度器」等 10-18 | tests/kernel
| R57 | 额度只看自记账本、冷却和不调模型的探测 | 「执行者调度器」10-18；10-19 | test_probe_select.py
| R58 | 额度用完原地换执行者，不耗重试配额，次数以候选数为上限 | 「额度用完换执行者」10-18 | tests/services
| R59 | 账本打开/追加只许 runtime/ledger_io.py；kernel IO 只许 store.py | docs-fix4 | check_layers：ledger_io_owner、kernel_io_owner
| R60 | 记账按 charge_id（全局唯一）只算一次；恢复入口按日志补记，补不上照实告警，不猜 | 「记账身份与补记」等三行 10-29；K 11-17 | test_executor_accounting.py
| R61 | 强度按模型登记，不支持就报错 | 「推理强度」10-15；10-18 | tests/authoring
| R62 | 默认时限 agent 4h、其余验证类 1h；没有"无限" | 「步骤级超时与默认」10-15 | test_compile_long_runs.py
| R63 | judge 是 API provider 或只读 CLI backend；最终判决不回退到旧对象 | 「judge 形态」10-09；10-29（见映射） | test_runtime_integrity.py
| R64 | commandcode 只在白名单握手成功时运行，版本固定 | 「commandcode 后端的信任边界」10-18 | test_commandcode_backend.py

## 创建层

| R | 规则 | 来源 | 验证
|-|-|-|-|
| R65 | 创建经 authoring；MCP 阶段机守闸；CLI 创建子命令是合法入口；运行经 services | docs-fix4 | test_mcp.py
| R66 | 设计→人确认→代码编译→模型只填 holes→validate→回读→人确认落盘；两次确认是交互流程（MCP、交互式 CLI）的保证，CLI --auto 与非终端输入明示全自动 | 「设计源码编译」等 10-13；S 11-17 | test_compile.py；test_mcp.py（阶段拒绝与 digest）；test_fix4_creator.py（EOF 取消）
| R67 | 确认令牌绑定设计稿、notes 与编出来的有效选择 | 「设计确认绑定确认表」等 10-29 | tests/interfaces
| R68 | verify 有内容就必须有 check/judge/program 步骤 | 「验证必须落成步骤」10-15 | test_stranger_compile.py
| R69 | 审批按全部成功取值接，ask 放行接回原后继；ends=failure 与 ask 互斥 | 「设计执行者与审批」10-13；10-14 两行（见映射） | test_compile.py
| R70 | 步骤级 write 必须在 boundary.write 之内 | 「步骤级 write」10-15 | tests/authoring
| R71 | catalog 是生成物，设计、填空、命令三段各 ≤2000 token | §16、「catalog 分两段」10-15 | tests/authoring
| R72 | 保存在跨进程锁里做；一个响应出自同一个事件前缀；inspect/progress 只读 Store 完整前缀，尾段不完整则提示 | 「保存互斥与一次读日志」等 10-29；J | tests/interfaces
| R73 | .node.yaml 拒绝重复键与合并键，两层同一口径 | 「node_file 的 YAML 口径两层一致」10-29 | test_strict_node_yaml.py
| R74 | loop 名字是文件名，查找顺序固定；没实现的字段与取值不进契约（含 loop 作为节点复用） | 创建层决定11-02；N 11-12 | tests/contracts；tests/interfaces/test_loop_registry.py

## 工程边界

| R | 规则 | 来源 | 验证
|-|-|-|-|
| R75 | Python 3.12、asyncio + 子进程；线程只用于宿主阻塞 IO（run_in_executor），内核与日志写入不跨线程，内核不许阻塞 | docs-fix4 | test_docs_fix4.py::test_m4_kernel_has_no_thread_dispatch（线程入口）；不阻塞人审
| R76 | 不搬 v1 代码，只借想法 | §13、「v1」 | 人审
| R77 | 正常开发，不用 loop 给自己写代码 | §15、「开发方式」 | 人审
| R78 | 命令以 .agent/commands.yaml 为准，文档里的命令与它一致 | §16 | test_services_batch3.py::test_readme_commands_match_ssot（README）；其余人审
| R79 | 改哪层跑 tests/<层>，各层分跑，跑通才算改完 | 旧根 AGENTS.md 规矩 6 | 人审
| R80 | 开发期中文；现状覆盖式，历史进 docs/history | §16；11-01 决定 | check_layers（现状行数）；其余人审
| R81 | 持锁者对自己追加过的事件不再重复校验；每次追加请求校验一次传入的事件（重复追加也校验）；重开日志整份校验一次；不写快照或缓存文件 | O 11-12；S 11-17 | test_store.py：test_o1_holder_reads_do_not_revalidate、test_append_validates_before_writing；其余人审

## 已知偏离

跨层例外与 §3 目录树以 components.yaml 为准，§13 行数预算以 R14 为准。

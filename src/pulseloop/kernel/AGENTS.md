# kernel（L1）

## 职责
事件日志折叠成状态的纯函数，加本地持久化。唯一能写事件日志的层。调度、迭代、边界的决定都在这里做，但不执行。

## 可以依赖
contracts（通过 types.py），标准库。

## 不许做
- 开子进程、联网、读写运行目录以外的文件。
- 阻塞调用。不变量只需在 await 点成立，两个 await 之间不被打断。
- import runtime、services、authoring、interfaces。
- 认识任何 backend、provider、channel 的名字。（executors.py 里的 backend 字符串只是不透明标识，来自配置，不认识任何具体后端。）
- executors.py 不读文件、不读时钟（now 由调用方传入）、不读环境、不随机、不调模型；同样的输入永远同样的输出。

## 关键文件
| 文件 | 做什么 |
|---|---|
| types.py | 生成物（tools/gen_types.py），不手改：闭集枚举、TypedDict、内嵌八份 schema、按需索引离线 Registry、SCHEMA_IDS、validate()，包含 model CLI 的 loop、设计稿与目录约束 |
| graph.py | check(loop) → [{code,message,at,fix}]；字符串规则复用 driver.parse_rule；指标重名报 DUPLICATE_METRIC（同一次 check 的各条 fix 名字互不相同）；retry.mode=continue 回到非 agent 报 CONTINUE_NOT_AGENT；check 固定输出字段 = checker.schema 顶层；_same_value 供调度共用；复用邻接表，线性判环与分波次，波内保留声明顺序；本地 JSON Pointer 保留空键；authoring 也用 |
| events.py | 每种事件的构造函数、canonical_json/digest/event_id、BECAUSE 句式；finished_words 给终态一句；retry_scheduled(mode=continue) 的 because 加 CONTINUE_WORDS、不许带恢复字段 |
| state.py | reduce/fold 折叠不可变 State；事件 ID、轮记录及查找索引结构共享，重复 ID 返回原 State。接纳轮不得仍可派发或已判失败；节点尝试、轮号、重试、暂停、发布与事件类型按 reducer 核对。分组累计用量，从公开账本恢复时一次重建索引；to_plain、run_totals 给独立 JSON 投影 |
| store.py | flock、日志追加、半行恢复；loop.json 保留声明顺序；持锁历史共享深只读事件，交付回调时转为独立 JSON；EventReader 分块核对全前缀，有改写整份重验，读期间持续变化时报忙碌；read_events_strict、node_dir |
| template.py | expand(value, ctx) 展开参数模板（数组下标只认 ASCII 数字）；input_digest(...) 输入身份 |
| scheduler.py | plan(loop, state, …) → Plan；拒绝非正 max_parallel，未开始目标不排 retry，终态给空 Plan；复用图邻接索引，按拓扑传播祖先重试序号；check 节点返回跨模块范围外 `stop_retry=true` 时计入 retry_blocked 熔断重试；_admit 碰树串行（MAX_WRITERS=1）；orphans（终态为空）、current_outputs |
| driver.py | 迭代驱动：decide → Decision、evaluate_accept、select_frontier、prune、conclusion；进展按 R42 比紧邻接纳轮；运行中预算比较各币种尝试费用的精确累计，终态使用最终用量，阈值须能表示成有限数 |
| executors.py | 执行者调度纯函数：check_config（数值有限且可转 float）、fold（有限整值 float 归一为 int；charge_id 全局唯一，冲突进 conflicts）、select（本地十进制上下文；earliest_recovery 取可重新选择的最早整秒，window_resets_at 另给）、compact（charge_id 冲突组整组同留同丢）、probe_configured、iso/iso_exact |
| ledger.py | 额度账本纯函数，零 IO：check_entry（先判 kind 类型）、line_of、parse（整数字段归一）、charge_key/contains/missing（身份全局唯一，旧行按多重集抵消，布尔与数字分开） |
| boundary.py | check_paths、check_argv、check_network、resolve_policy、reverted_paths |

## 怎么验证
在仓库根目录（整棵 tests 可一次收集；验收仍按层分跑、按层记数）：
- PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/kernel -q；改了 contracts 再分跑 tests/contracts
- python3 tools/gen_types.py --check（types.py 与 contracts 无漂移，测试里也查）
- 回放每份夹具的 events.jsonl，得到的状态必须等于录好的 snapshot。

## 改动规则
- 新事件类型：先进 contracts/event.schema.json → 重新生成 types → events.py → state.py → 回放测试。
- reducer 必须幂等：同一事件重复写入等价于写一次（ARCHITECTURE R16）。
- store 写入必须原子；日志只追加，不改不删（R15）。
- 终态不可逆。无法证明成功就不算成功（R18）。
- 节点结果绑定输入 digest；模型调用记录 model、prompt、温度、输入 digest（R17）。
- 改 contracts 后运行 python3 tools/gen_types.py。schema 原文内嵌进 types.py，内核运行时不读 contracts/（R12）。
- 已定的层内语义（事件 id、reducer 拒绝项、store、graph code 闭集、调度、接纳、前沿、边界、发布门禁等）全文在 docs/architecture/layers/kernel.md，按主题分节；改对应行为前先读那一节。

## 现状
- 2026-12-18 排雷加固（含 12-17 跨模块归因熔断）：人工门 `override` 联合核对 `attempt` 与 `seq > invalidated_at` 防祖先重跑绕过门禁；`graph.py` 固定输出补齐 `agent.remote_ref`；`scheduler.py` 严格校验 check 节点 `data.attribution`、`all_pass` 遇失败上游判 fail、`join=any` 按 `pending` 推迟重试、并行重试剔除被祖先覆盖目标、`_skip_already_seen` 消除重复 `node_skipped` 空转；`driver.py` 归一整值浮点与非字符串 gate prompt；`state.py` 归一账本键并校验非金额用量有限性；`ledger.py` 拒非有限 `used_pct`；`store.py` 隔离 `EventReader` 内部缓存；`tests/kernel` 925 passed。
- G 线 fix7-kernel（2026-12-01 合入 main，含 G2/G3 修订）：接纳检查核对同支线调度失败定局（A-01）；非字符串事件类型报 ReduceError（A-13）；持锁内核与服务读取共享深只读事件，公开回调交付独立副本（A-02）；运行中金额预算用各尝试原费用精确十进制和，终态认 run_finished.totals，投影溢出报 ReduceError，公开 State 带账本起点可重建小计续折（A-03/G3）；账本支持有限整值 float 且同时间快照归一后比较（A-04/G2）；earliest_recovery 向上取整至可直接重选整秒（A-15）；本地 JSON Pointer 保留空段（A-12）。
- 本线提速（2026-12-01 合入 main）：引用元模式的校验器共享惰性离线索引（E-05，七文件扫描 ~23ms，导入与校验 event 零主动 crawl）；短事件历史紧凑映射、大历史与轮索引结构共享、用量分组增量更新（A-05/06/07）；EventReader 分块核对完整旧前缀、区分持续追加忙碌与坏日志（A-08/G3）；图邻接、判环、波次和调度共用索引（A-09）；无身份旧账本行多重集对账（A-10）。tests/kernel 912 passed；证据见 fix-verify。
- 已合入：retry-continue（2026-11-27）允许回到 agent 在原会话里接着改，保持事件 id；model-cli 同步生成类型。audit6 与 smallfix6 的回放兼容、终态调度、接纳封闭清单、账本身份和压缩规则继续生效，来源见 docs/architecture/layers/kernel.md。
- 待办：轮级越界的 boundary_violation 仍借用定义外的 candidate_<i>（N1 余项待拍板）；event.schema 的 boundary_resolved.resolver 枚举仍含 judge，没有路径写出。
- 历史见 docs/history/kernel.md 与 docs/audits/。

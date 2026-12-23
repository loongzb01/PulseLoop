# services（L3）

## 职责
用例唯一入口。把 kernel 和 runtime 串起来。一个用例一个文件。

## 可以依赖
contracts、kernel、runtime（登记见 docs/architecture/components.yaml）。不依赖 authoring：旧文写可以，与方向文档 §3（L3 只依赖 L0–L2）冲突、代码里也没有这种 import，2026-11-01 裁定不允许（docs/decisions/2026-11-01-services-no-authoring.md）。

## 不许做
- 解析 argv、处理 HTTP、给终端排版。那是 interfaces 的事。
- 在别处重复业务逻辑。interfaces 只能调这里。

## 关键文件
| 文件 | 用例 |
|---|---|
| common.py | Outcome、final_outcome、Hooks、clock、定义/设计记录摘要、变量与输入校验、运行目录错误（run_dir_problem）；read_loop 拒重复键（DUPLICATE_KEY）；definition_identity（外置定义内容进 input_digest） |
| run.py | Runner：入口形态及作者/提交者身份预检、调度、边界裁决、重试恢复（RetryPlan；接着改不恢复，_is_continue）、重试 note（_retry_note，最近一次全文块 _quote；FAILURE_ANSWERS=reject/note）、接着改的续接与回退（_continue_context，共享持锁只读历史）、终态出口 conclude（未预期异常也经它收尾再抛）；坏 node_file 定义交 runtime 走节点尝试/失败分流；同一份已读入的 node_file 定义交 runtime 预检与执行；中断尝试名下越界 policy 结案（_close_interrupted_violations）；完整撤回窗口 revert_window（裁决落盘前后，核对文件的可见性和身份，人工撤回 .gitignore 时验证完整清单的版本标识）；中断后重跑的 notify 记重复投递告警 |
| rounds.py | 开轮分支创建及续用核对（新工作树 HEAD reflog 和节点结果绑定的 Git tip 凭据）、候选树身份与漂移核对、轮次接纳/发布核对（无改动轮也核对目标包含接纳的提交）、前沿与 restart（best_round 纯函数与 simulate 共用）、lstat 恢复与强制撤回新增路径暂存、按完整引用保留终态提示分支与收尾 cleanup（漂移只记事件并保留工作树与分支，drift_kept） |
| resume.py | _prepare 持锁复验回答（校验失败为 AnswerError）、record_answer/_human 共用整运行 env 脱敏、终态出口与补账；_drift_gate（两个回答入口共用的写回答前漂移核对，回答未应用/已应用）；_pending_stop（已落盘未定局的 stop 先消费）；drive 外定局后回调异常也收尾 |
| executor_run.py | 执行者池 preflight/Picker：锁内发布探测/退避，等锁后刷新账本；每版账本折叠一次并复用到选择、记账与 reconcile；探测与登录检查共用的宿主变量白名单 probe_env；全部不可用的暂停提示另写额度窗口重置时刻 |
| executors.py | executors status/check/pick/reset 用例 |
| inspect.py | 只读一次日志给状态/summary/progress/seq；可恢复尾段一致告警；支持 since_seq |
| progress.py | render 纯函数，从日志前缀算进度文字；status_of（回答已落盘、运行器未接手是 running/HANDOFF）与 outcome_fields；Follower 增量轮询（游标二分、替换只校验一遍、loop.json 身份变了重验、日志忙碌暂用上次验证视图）；不完整尾段与 inspect 共用提示 |
| detach.py | 独立运行器（until_stop 用 Follower 按剩余观察窗口轮询，返回带 view；handover 只给 run/resume）、dir_locked（runner.lock 或 Store .lock）、握手 Claim 四种结果、运行根认领锁、spawn 起不来时自删本次新建的并抛 SpawnError、失败启动回收、runner.lock 与暂停交接；exception_warning 共判新事件后的内部异常；结果行只把 AnswerError 报成 BAD_ANSWER，其余异常 traceback 进 runner.log 并写 EXCEPTION 结果行（带异常类型名） |
| explain.py | 把七种节点的静态 loop 翻成人话（未知 kind 抛内部错误）：失败分流、重试、判决、边界、检查命令、重入条件 |
| simulate.py | 不调真实模型与程序，按内核规则模拟路径、停点与终态；可选 program_dir 定位外置程序契约（无目录或读失败显式记 problems 未验证），单轮循环上限覆盖级联重试/换人配额；调用方输出过结果契约，默认样本守 schema 约束，重入条件假判定，轮 base 同 _branch_base |
| demo.py / replay.py | 从一次读取的事件快照回放，严格拒绝半行，完整状态投影一次 |
| gc.py | 人工 GC，默认 dry-run。pl/ 分支只清能从运行日志推出完整引用名的（_log_refs），分支归属与工作树清理结果先建索引；漂移树有本地改动或状态不明时保留，未跟踪的普通 Python 缓存按 R38 分批清理。会话后端隔离家目录与 runtime 的 _home 共用 runtime.backends.base.backend_home 纯解析；枚举与分类失败逐路径 keep，执行失败逐项 GC_FAILED，保留部分执行记录和永久文件保护 |
| tests/services/test_model_cli_service.py | U7 经正式 MCP 目录和设计确认编译三路 model，假后端运行验证并行、汇合及原地重试 |

公共约定（以各文件签名为准）：
- `async def ... -> Outcome`：run、resume、simulate、explain、inspect、demo、replay 带关键字参数 `clock=None, hooks=None`；
  record_answer 带 clock、不带 hooks，返回 `(Outcome | None, 交给运行器的回答)`；gc 带 clock、不带 hooks；
  executors 的 status/check/pick/reset/command 用 `now=`（datetime）而不是 clock、不带 hooks。
- 不是 async、不返回 Outcome 的：progress.progress / render（同步，返回 dict）；detach 的 spawn/alive 等（运行器管理）；
  explain、inspect 里的若干纯函数（cond_text、budget_ratio 等）。
- Outcome（common.py）：status（success failure stopped paused invalid；inspect/demo 读到没结束的日志时为 running）、run_dir、
  stop_reason、reason（run_finished.reason）、pause（暂停时的 payload）、errors（invalid 时，[{code,message,at,fix}]，可带 hint）、
  data（各用例的结构化结果）、warning（不改结论的提醒）、seq（这份结果出自日志的哪条，run/resume 经 final_outcome 与 inspect 填）。
- hooks：任意带 on_event(event, state)、on_pause(pause) 的对象（common.Hooks），同步异步都行。event 带 seq。
- clock()：返回 ISO-8601 时间串，事件 ts、decide/evaluate_accept 的 now、budget.minutes 都用它。

## 怎么验证
在仓库根目录（各层分跑）：
- `PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/services -q`
- 用 evals/fixtures 的 events.jsonl 做端到端：`PYTHONPATH=src .venv/bin/python evals/run_eval.py --model fake`。

## 改动规则
- 新用例新文件，不往旧文件里塞分支。
- 每个 service 的输入是 (loop 定义, 运行目录, 选项)，输出是事件或结果，不打印。
- 只 import kernel、runtime、标准库。事件只经 store.append 写，写完再调 hooks。
- 已定的运行语义（运行目录与错误码、收尾清理、重试 note 与重试撤回、恢复、发布核对、explain、demo、inspect 等）全文在 docs/architecture/layers/services.md，改对应行为前先读那一节。

## 现状
- 2026-12-18 排雷与云端接力/恢复全面加固：`run.py` 落地无歧义默认云端分支名与 `redo` 分支隔离、串行云端 `agent` 继承上游 `remote_ref`、`judge` 仅从上游 `agent` 选最新 `remote_ref` 且尊重显式关闭、`_is_pure_cloud_loop` 排除本地迭代程序与多轮、`continue` 续接上限（默认 2 次，含自重试计入）与重复取消持锁保护；`resume.py`/`rounds.py` 补齐中断恢复与轮间暂停漂移核对、并发碰树候选刷新、双向祖先路径回滚冲突保护及 `worktree lock` 遵守；`gc.py` 按 `(st_dev, st_ino)` 去重；`executor_run.py`/`executors.py`/`inspect.py`/`simulate.py` 补账本内存保底、`snapshot_fresh`、零预算展示与去 32 次硬上限；`tests/services` 930 passed。
- I 线 fix7-services（2026-12-02 合入 main，含 I2–I6 修订）：漂移保全扩展至人工撤回收尾（不写磁盘）和 GC（保留未取走草稿，仅剩未跟踪 Python 缓存时按字节预算分批清理）；开轮与续轮核对分支冲突与 Git 私有 tip 凭据（detached 工作树初始化 HEAD reflog）；修复 _retry_note 第 11–19 次否决负切片丢历史；补齐完整撤回的两个恢复窗口与 .gitignore 可见性清单版本化凭据（version=1，跨版本缺完整性证据时保全现场）；gc 锁 OSError 保守保留；demo/replay 单快照单投影并按裁定严格拒半行；until_stop 按剩余窗口睡眠，gc 建归属索引并单遍读日志，Picker 同版账本单次折叠，发布预检精简与 Follower 二分游标。tests/services 886 passed；证据见 fix-verify。
- J 线 fix7-authoring-ui（2026-12-02 合入 main）：simulate 接收可选 program_dir 定位外置程序输出契约，无目录或定义读取失败时在 problems 与步骤显式标记未验证（C-01）；单轮调度循环上限按级联业务重试、基础设施重试与换执行者配额收敛，合法高重试不再误抛异常（C-02）。tests/services 816 passed。证据见 docs/audits/2026-12-01-bughunt7/fix7-authoring-ui/fix-verify.md。
- G 线 fix7-kernel（2026-12-01 合入 main）：轮次、重试和补账读取共享的持锁只读历史，resume 历史回调单独取得独立 JSON 防污染缓存（A-02/G2）；日志持续追加时 Follower 暂用上次已验证视图（首次为 running、seq=0），等待方继续轮询不误报损坏（G3）。tests/services 812 passed。证据见 docs/audits/2026-12-01-bughunt7/fix7-kernel/fix-verify.md。
- retry-continue（2026-11-26，2026-11-27 合入 main）：业务重试可选接着改（触发节点 retry.mode=continue：不撤回、续接目标本轮最近一次已结束尝试的会话、只发最近一次否决，三种情形回退新会话并发 node_progress 说明）；note 的最近一次否决改成全文块（RETRY_LATEST_CHARS=20000），RETRY_NOTE_CHARS 只约束标题与更早条目；explain、simulate 念出接着改。既有断言随新口径改的在 test_feedback、test_memory_fix3、test_retry_history（逐条见 fix-verify）。tests/services 809 passed。证据见 docs/audits/2026-11-26-retry-continue/fix-verify.md。
- openai 联网搜索与强度（2026-11-21）：simulate 给开了搜索的 model 步骤记空痕迹 call.web_search（calls 0、actions/cited 空）；explain 的 model 一句念出强度与联网搜索，都没写时与之前相同。
- U 线（model-cli，2026-11-18 合入 main）正式 MCP 设计确认、填空和校验后，使用假后端经服务入口验证并行、原地重试和下游汇合。
- 2026-11-13 smallfix5（T 线）2026-11-17 合入 main。T2 的 detach.exception_warning 共判本次新事件后的内部异常；T4 FAILURE_ANSWERS 仅 reject/note；T5 GC 直接调用 runtime 纯路径函数；T6 清除未实现节点残余、explain 未知 kind 抛 RuntimeError；T7 两份子进程测试用绝对 PYTHONPATH、双读定义按 planner 量测维持；T8 只读缓存约定由公开服务真跑测试守住。
- 本 lane 离线全量（隔离 HOME/TMPDIR、非 external）：tests/services 706 passed，0 failed；证据见 docs/audits/2026-11-12-audit5/smallfix/fix-verify.md。
- 已知计时偶发：test_sigint_persists_interrupted_and_resume_is_idempotent，单跑过即不算。
- 待办：Q4 收尾时 conclude 的 warning 被丢；memory 疑点 S2、S5、S7。
- M 线 resume-fix6（2026-11-18 合入 main）：D-01 已落盘的 stop 先消费；D-02 漂移定局保留工作树与分支（裁定 8）；D-03 无改动轮核对目标包含 source；D-04 撤回窗口；D-05 两个回答入口同一份持锁漂移核对、回答已落盘后的漂移提示"回答已应用"（R52 待补句已实现）；D-07 通知至少一次（裁定 9）；D-08 drive 外定局回调异常照样收尾；D-09 中断尝试的越界 policy 结案（裁定 16）；C-09 外置定义内容进 input_digest；B-14 read_loop 拒重复键。证据见 docs/audits/2026-11-17-audit6/resume-fix6/fix-verify.md。
- N 线 ops-fix6（第六轮，2026-11-18 合入 main）：gc 分支归属按日志推完整引用名（D-06）与截止等号测试（H-08b）；模拟的输出契约、默认样本、重入条件、restart 基线（A-09、A-02、D-10、D-11）；wait/inspect 的 dir_locked、握手 Claim、观察窗口、回答已落盘的命名情形、Follower 替换与定义身份、wait 视图（D-13、D-14、F-08、F-05、B-16、D-12、D-16）。证据见 docs/audits/2026-11-17-audit6/ops-fix6/fix-verify.md。
- T 线（smallfix6，2026-11-18 合入 main）：T7 模拟的重入条件输出是多于一项的列表时，problems 加一条未验证"重入判定只用第 1 项，未验证列表后续项"，结论与状态不变。证据见 docs/audits/2026-11-17-audit6/smallfix6/fix-verify.md。
- 历史见 docs/history/services.md。

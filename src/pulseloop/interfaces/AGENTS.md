# interfaces（L5）

## 职责
薄壳。cli、tui、creator 把 services 和 authoring 暴露给人和模型。不含业务逻辑。

## 可以依赖
services、authoring。cli 的 create 额外用 runtime/models（在 _create 里 import DeepSeek 模型；creator.py 本身不 import runtime）。

## 不许做
- 业务逻辑。
- 运行类接口绕过 services，或创建类接口绕过 authoring 直接碰 kernel 或 runtime。跨层直接 import 的例外登记在 docs/architecture/components.yaml，改动要同时改登记（原例外清单与理由见 docs/history/restructure-2026-11.md）。
- TUI 持有状态。画面只从 (loop 定义, 事件日志) 算出。
- 显示日志里没有的数字。
- cli 输出非 JSON（MCP stdio 与原始配置/提示词输出除外）。

## 关键文件
| 文件 | 做什么 |
|---|---|
| __init__.py | 包标记 |
| cli.py | CLI 薄适配：运行 → services、创建 → authoring，输出一个 JSON；create、run/resume（--wait/--detach，内部异常按本次新日志回答；握手未认领时说明还在启动）、gc、executors；开关 fix 仅向登记且还没给满的位置参数前移；inspect 在回答已落盘、运行器未接手时说 HANDOFF、next 不给再回答；改定义的命令读改写在 _save_lock 里；init 不覆盖已存在的文件（--force 真值才覆盖，假值不覆盖）；tui 解析一次后将结果交内部入口；创建、解释、模拟和重编的 next 统一按实际读写文件生成 --loop |
| commands.py | commands.yaml 驱动的解析 parse(line) → (name, kwargs) 与 dispatch → authoring（catalog、explain 不经 dispatch，由 cli、mcp 自己处理）；位置参数与选项分开记；开关拼法 SWITCH_TRUE/SWITCH_FALSE/SWITCH_WORDS；strict_json 拒重复键；选项取值错的 fix 为空、usage 进 hint；retry 收 --mode redo|continue |
| mcp.py | FastMCP stdio：SSOT 工具（十一个结构命令只给 CLI，不注册）、设计→确认→编译→填空→回读→保存阶段机（程序目录跟会话走，模拟解析同一目录，确认表输入指纹含程序时限，重编本段保存的文件后会话换成新产物，摘要纳入本阶段校验）、run/inspect/resume/wait（内部异常按本次新日志回答；launch 核对本次 PID 认领，回收退出句柄；wait 用 until_stop 的同一前缀作答；running 的 next 按 dir_locked 给 wait 或 resume）和可回答暂停的锁交接；compiler_bug 只停创建类工具 |
| creator.py | 内嵌创建层：设计段与填空段提示词、各段超 2000 先降级；确认表 render_design（MCP 共用；对象键序规范化，步骤行含有效可写范围与时限；on_fail.mode=continue 在“失败与回退”格加“在原会话里接着改，不撤回改动”） |
| creation.py | CLI/MCP 共用：编译调用、填写记录、validate（另核对检查器参数 CHECK_ARGS 与 idle 时限，复用本次程序定义）、verify 回读、设计记录、保存重定位 relocate（只认 programs.reference_holders 的程序引用位置） |
| registry.py | 本机 loop 注册表 scan(cwd)，cli、mcp、tui 共用；is_name 仅判定拼写，读定义及设计记录时才加载 services.common；单条目的 OS 级错误只记成它自己的跳过项；别名没有旁文件时按链接目标找设计记录 |
| pools.py | 把本机执行者配置读成 catalog["executors"] |
| tui/render.py | 从同一事件前缀生成 Frame；交接态复用 progress，祖先重试按拓扑序传播；终态用 finished_words |
| tui/widgets.py | 薄 widget：只把 Frame 的文本放上屏 |
| tui/app.py | Guarded(App) 与 PulseApp(mode=design/run/demo)：回放、运行、应答；设计解释沿定义目录，事件行按序号与专家模式复用 |
| tui/__main__.py | 共享参数解析与 run_parsed：design、run、demo 三个模式 |
| tui/entry.py | 试验入口，待正式入口替换 |

计划：server.py（HTTP + WebSocket，M2 之后）。

## 怎么验证
- 在仓库根目录：`PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/interfaces -q`（与别的层分跑）。
- 每条 cli 命令的输出通过 {result, errors, next} 的 schema。
- TUI 快照测试：同一份日志回放出同一张画面。

## 改动规则
- 加命令：先改 .agent/commands.yaml，再改 cli.py。
- 创建层提示词改了：重新导出 skills/create-loop/SKILL.md，跑 evals。
- 专家模式是同一份数据加 --verbose，不是另一套界面。
- 开关类参数的修正建议见 docs/architecture/layers/interfaces.md。
- 每种 pause 原因在 TUI 上有自己的提示和按键。

## cli 约定（2026-10-09，审计后修订）
- 入口 `pulseloop = "pulseloop.interfaces.cli:main"`（pyproject [project.scripts]），也可 `python3 -m pulseloop.interfaces.cli`。
- 解析只有一套：commands.py 的 parse/dispatch（值的写法见它的文档串）。cli 先从 argv 取出 --loop，再 shlex.join 交给 parse；
  run 组用同一个 parse，commands 参数换成 commands.yaml 里 group=run 的那几条。
- stdout 恰好一行 JSON：catalog.schema 的 $defs/response；commands.yaml 的 returns 只写 result 的形状（键后 ? 为可选，tests/interfaces 逐条核对）。errors[].fix 与 next[].command 只放命令（多步用"，再 "连），
  解释进 errors[].hint / next[].why。路径等参数在分离说明前按引号识别。出口统一 purify，按 authoring 的 fix 约定（命令前缀 + "，；（" 后的解释）拆开，
  开头不是命令名的整段算解释、fix 为空串。
- JSON 严格：commands.strict_json 解析后递归用 math.isfinite 检查数值，拒绝 NaN/Infinity/浮点及整数溢出（命令里的值 → BAD_ARGS；--loop 文件里有 → BAD_LOOP）；任意深度的重复键抛 DuplicateKey（命令里的值 → BAD_ARGS；--loop 文件里有 → DUPLICATE_KEY，与 services.read_loop 同码）；
  输出 json.dumps(allow_nan=False)，结果里混进非有限数时改回 EXCEPTION，绝不输出非法 JSON。
- summary：authoring 组来自 --loop；run/simulate 用 --loop，resume/inspect/demo 用运行目录的 loop.json；参数写错时也尽量读到
  loop 给真实校验结果，读不到才是 {nodes:0, edges:0, valid:false}。失败的 init 文件没动，摘要按磁盘上的文件、与 validate 同一套校验。
- fix 不许是会覆盖用户文件的命令：--loop 文件在但读不成 loop（BAD_LOOP）时 fix 为空，hint 指出 JSON 出错的行列；只有路径不存在才建议 init。
- 退出码：errors 为空 0；errors 非空 1（BAD_ARGS、MISSING_ARG、UNKNOWN_COMMAND、NO_LOOP、BAD_LOOP、READONLY、
  authoring 失败、services 返回 invalid 如 RUN_DIR_MISSING/RUN_DIR_CORRUPT/RUN_DIR_LOCKED/RUN_DIR_EXISTS、BAD_ANSWER）；
  未预期异常 2（errors[0].code=EXCEPTION）。run/resume 的业务结果（success/failure/stopped/paused）都是 ok=true，看 result.status。
- --loop 写回：先查可写（文件可写、目录可写，否则 READONLY，什么都不改）；成功且有改动才写；同目录临时文件 + fsync + rename，
  保留原文件权限；临时文件在 finally 里删除，异常路径也不留残渣。init 不需要已有文件，也只往新路径写：目标已存在（合法、坏或空）
  报 FILE_EXISTS、fix 是只读的 validate，显式 --force（CLI 的文件层选项，同 --loop 不进 commands.yaml 的 args）才覆盖；
  --force 的值按开关拼法（单写、--force=值、--force 值），假值不覆盖，后面跟的词不是开关拼法报 BAD_VALUE（不当名字，目标已存在时 fix 为空）。
- 改定义的命令（init/add/set…）的读、改、写是一个事务：在 _save_lock 里做（flock 文件真实所在目录，进程退出自动放，等不到 FILE_BUSY），
  两个并发的不同编辑都生效；validate、explain 只读不拿锁。
- run 组数值参数在副作用之前校验：--max-parallel 要 1..sys.maxsize 的整数（先限长度再转换）、--var 要 k=v，否则 BAD_ARGS，不建运行目录、不写日志。
- next 按命令生成：run/resume 暂停给可执行的 resume 命令、结束给 inspect；inspect 暂停时给 resume；simulate 成功给
  `run --loop <path> --repo .`、失败给 explain（没有运行目录，不推荐 inspect）；demo 只在来源是运行目录时给 inspect。
- 懒加载：authoring 组只 import authoring（及其依赖的 kernel、yaml、jsonschema），不碰 runtime/services。例外（裁定，含 I11）：
  explain（人话在 services/explain.py；有 node_file 时为 I14 只读其 runtime 程序定义，其余情况不加载 runtime）；catalog（读 runtime 插件类的静态 META，加载插件模块、
  不实例化不运行；不加载 services）；authoring 组的 loop 含 notify 时只读 installed 通道清单（每步摘要与 validate 用同一份），不调用模型。run 组在命令里才 import services。
- catalog 的 installed：只收 pulseloop.runtime.* 入口（本机的 v1 包也注册了入口，v2 加载不了），不为陈旧安装元数据写特判（安装与 pyproject 不一致由 tests/interfaces 的自检报出，在主检出重装 `uv pip install -e .`）；从插件类的 META 读
  help/default_model/models/read_only_capable/no_tools_capable/args。读不到的字符串写"未知"、models 写 ["未知"]、provider args 写一条名为"未知"的
  占位参数；读不到 read_only_capable 的 backend 不能如实填布尔值，不列入，stderr 说明。绝不把未知渲染成 false 或空参数。无工具能力只传递插件声明的布尔值，缺报省略字段。
- tui：`tui design --loop P`、`tui run --loop P --repo R [--var k=v]... [--run-root D]`、`tui demo 来源 [--speed x]`，
  cli 不经 commands.parse：原始 argv 只用 tui/__main__.parse 按模式解析一次（模式在最前；不属于该模式的选项、多余的位置参数、--var 后多出的词都 BAD_ARGS，不进界面），只把 --loop 的注册表名字换成路径后原样交给 interfaces/tui/__main__.main；界面正常退出后照常输出一个
  response {mode, argv, exit_code}（界面期间终端归 TUI）。界面启动即失败时 tui 自己往 stdout 落 ok=false 的 response 并
  以 SystemExit 非 0 退出，cli 不再输出第二个 response，退出码原样透传。
- --loop 名字：值不含 / 且不以 .json 结尾按 registry 解析（run、simulate、recompile、tui design/run、explain、validate）；解析不到 UNKNOWN_LOOP、退出 1、fix 为 `loops`，message 列可用名字；add/set 等改定义的命令不按名字找，免得名字悄悄落成 cwd 下的新文件。
- 清理：run/resume（CLI、MCP、TUI 三个门）都传 RunOptions(cleanup=True)：运行定局后 services 删工作树与本 run 的 pl/ 分支（见 services/rounds.py cleanup），暂停与中断不删，日志不动。
- run/resume：不带 `--wait` 时每条事件 `[seq] because` 打到 stderr，暂停时列选项。带 `--wait` 时改用 services.progress.event_lines(include_started=True) 实时打事件（含 node_started），节点连续 5 分钟无新事件打心跳、之后每 5 分钟一次；停点只补 tail（用量、状态、暂停与选项），result 仍加纯日志渲染的 lines/seq（不含 node_started 与心跳，resume 只列这次之后的事件）；inspect 的 result 总带 lines/seq。MCP run/wait 不接这套实时输出。resume 的 --by 默认 $USER，via=cli（MCP 的回答记 via=mcp）；只给 --note 就是 note。loops、gc、executors 与 loop 无关，响应不带 summary。
  demo 的 stderr 只有事件行（行数等于事件数）。

## 现状
- 2026-12-18/19 排雷加固与后端接入：`mcp.py` 为创建会话工具加 `asyncio.Lock` 且 `readback` 在 `await` 前后核对摘要与阶段快照，`command_line` 跳过非必填 `None` 选项防写字面 `"null"`；`cli.py` 修复 `_detach_run` 同 `run_id` 新旧日志区分、`_detach_run`/`_detach_resume` 统一以 `got["exited"] or sp.exited()` 判死、`--loop` 剥离开关边界，且 `_dsh_configured_model()` 复用 `dsh.find_dsh_binary()` 自动发现 macOS App 内置 `dsh 0.3.0-rc.4`；`commands._int` 校验有限浮点可表示性；`tests/interfaces` 873 passed。
- J 线 fix7-authoring-ui（2026-12-02 合入 main，含 J2–J4 修订）：CLI 的 next 保留显式文件身份（含 explain → validate 与 simulate → explain/run，防同名注册项遮蔽），纯创建命令生成非默认文件下一步时保持懒加载（C-13/J3/J4）；公开命令表与解析器索引隔离且默认命令表每进程只解析一次（C-16/J2），notify 校验只加载 channels（C-15），MCP 配置和提示词打印不加载 FastMCP（C-17）；CLI 握手保留本 PID 异常结果（B-13），MCP launch 只把当前进程认领后的进度作启动结果并在事件循环空闲期间回收退出句柄防僵尸（B-14/E-15/J2），模拟使用正确的会话或保存目录（C-01）；TUI 交接提示与 progress 一致、设计态解释带程序目录、复用事件行、按拓扑序传播作废信息、CLI 子命令只解析一次（C-07..C-10/C-20）。tests/interfaces 821 passed；证据见 docs/audits/2026-12-01-bughunt7/fix7-authoring-ui/fix-verify.md。
- retry-continue（2026-11-26，2026-11-27 合入 main）：CLI retry 收 --mode redo|continue（取值错 BAD_VALUE），commands.yaml 同步 usage、选项、returns；设计确认表念出接着改，redo 与不写逐字不变。tests/interfaces 774 passed。证据见 docs/audits/2026-11-26-retry-continue/fix-verify.md。
- openai 联网搜索与强度（2026-11-21）：插件 META 收 efforts（字符串列表）与 web_search（布尔）进目录；设计确认表把 with.web_search 念成"联网搜索（服务商托管，每次调用最多 N 次）"。
- U 线（model-cli，2026-11-18 合入 main）正式 CLI/MCP 目录共用后端能力采集，design_check 只允许明确支持无工具模式的 CLI model。
- O 线（compile-fix6，2026-11-18 合入 main）：creation.validate 增加检查器参数（CHECK_ARGS）与 idle/生效总时限（IDLE_OVER_TIMEOUT）两项核对；保存重定位只认契约定义的程序引用位置，program 业务参数里叫 node_file 的值原样保留。
- 2026-11-13 smallfix5（T 线）2026-11-17 合入 main。T2 的 CLI detach/MCP 按本次新日志回答内部异常并合入 warning（无新事件或其它 code 仍原样错误）；T3 三处只捕获 AnswerError，resume 逃逸 ValueError 走 EXCEPTION（CLI 退出 2）；删去 planner 误记的 TUI 残余待办。
- P 线 session-fix6（2026-11-18 合入 main）：重编本段保存的文件后 MCP 会话换成磁盘新产物；catalog 不给 dir 沿用会话程序目录，confirm/explain 读程序时限；确认表对象键序规范化、步骤行显示有效可写范围与时限；MCP 摘要纳入本阶段校验；catalog dir 只收字符串；启动只扫一遍；tests/interfaces 606（含已登记偶发单跑过），tests/authoring 597；证据见 docs/audits/2026-11-17-audit6/session-fix6/fix-verify.md。
- 本 lane 离线全量（隔离 HOME/TMPDIR、非 external）：tests/interfaces 589 passed、1 deselected，0 failed；证据见 docs/audits/2026-11-12-audit5/smallfix/fix-verify.md。
- 已知计时偶发：test_sigint_preserves_incremental_transcript；test_run_wait.py 的 wait 超时用例在高负载下偶发；单跑过即不算。
- 待办：MCP 里以 set/add 开头的修复建议不再是可调用工具，只剩 hint 文本；CLI 与 MCP 对空 --loop、空 repo 的错误码不同（待拍板）；creator.py 与 MCP 阶段机仍是两份创建实现；memory S4（CLI 对 status=failure 的 run 仍 ok:true、退出码 0）；正式 TUI 的画面停更与暂停接管（试验 TUI 不再修，2026-10-15 决定）。
- N 线 ops-fix6（第六轮，2026-11-18 合入 main）：MCP wait 是观察窗口（wait=0 即快照、首事件前 seq=0、用同一前缀作答），inspect 保留结构化 warning、回答已落盘的状态与人话一致，running 时有人持锁不建议 resume；CLI 握手未认领时明说还在启动。证据见 docs/audits/2026-11-17-audit6/ops-fix6/fix-verify.md。
- Q 线 cli-fix6（2026-11-17，audit6）：F-01 BAD_LOOP 不再建议 init、init 不覆盖已存在文件（--force 按开关拼法，假值不覆盖，Q2 修订）；F-02 改定义的命令读改写进跨进程锁；F-04 注册表单条目 OS 错误不扩散；E-14 别名按链接目标找设计记录；E-08b 失败 init 的摘要按磁盘文件；A-20 add 写通用节点字段；F-07 写成选项的位置参数报 MISSING_ARG；F-09 tui 参数只解析一次；F-12 开关拼法列全；F-10/A-07 returns 对齐；证据见 docs/audits/2026-11-17-audit6/cli-fix6/fix-verify.md。
- T 线（smallfix6，2026-11-18 合入 main）：T8 strict_json 拒重复键（DUPLICATE_KEY / BAD_ARGS / BAD_RECORD / 模型回复不合法）；T9 选项取值错的 fix 为空、usage 进 hint；T10 位置参数已给满时开关后面的词不再建议挪位、fix 为空；T11 CLI inspect 在回答已落盘、运行器未接手时说 HANDOFF、next 与 MCP 同口径。证据见 docs/audits/2026-11-17-audit6/smallfix6/fix-verify.md。
- 历史见 docs/history/interfaces.md（截至 26ab730 的现状原文）。

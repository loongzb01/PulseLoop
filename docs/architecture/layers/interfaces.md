# interfaces 层内细则

入口、CLI 总约定与当前验收见 src/pulseloop/interfaces/AGENTS.md。运行类接口经 services；创建类接口经 authoring。CLI 的 create 与创建子命令是合法入口，MCP 创建工具由阶段机守闸（R11/R65）。关键文件表只列当前存在的文件；server.py 是 M2 之后的计划，文件监视没有独立模块，不列为当前实现。

## creation-fix4（2026-11-02）

creation.py/MCP 在回读与保存前完整重验外部程序；registry.py 按物理路径与文件名去重；MCP prompt 按 default 是否存在折算必填，注册表/TUI 保留原 required 声明。（当时 cli.py 为旧安装中的 feishu 入口写的跳过已删，见下节。）I2/I4/I6/I7/I11/I13/I14 新增直接 MCP 回归，逐项证据见 fix-verify。

I2 审计修订：公开 CLI 的 validate 回归覆盖带中文标点的路径；修复命令经响应清理与真实解析后保留路径字面值；add 帮助从命令清单读取当前的七种节点。

## 开关类参数修正建议（2026-11-02，J5/F6）

开关单写为真，或跟 true/false、yes/no、1/0、on/off（不分大小写）；这组拼法（commands.SWITCH_TRUE/SWITCH_FALSE）是兼容保留的（裁定 13，见 cli-fix6），commands.py 的写法约定、错误提示与本节列同一组。值不合法时，只有 cli.POSITIONAL 登记了位置参数的子命令、且位置参数还没给满时才建议将值挪到开关前；位置参数已给满（`explain a --verbose b`、`init x --force demo`）或其它子命令的 fix 为空，hint 说明（T10）。分词与等号写法的坏值都提示同一布尔语法。决定见 运维路径修复。

## 暂停交接（2026-11-02，J）

MCP resume 遇到已落盘、尚未回答的暂停和仍持锁的旧运行器时，使用服务层的有界收尾窗口。未显式传暂停序号的回答绑定到等待前看到的暂停。仍在执行或超出收尾窗口的运行保留 RUN_DIR_LOCKED。

## MCP wait 与 inspect（2026-11-17，N 线 ops-fix6）

- wait 是观察窗口（裁定 10）：最多看 wait 秒，到停点就返回；wait=0 立即返回当前快照。等第一条事件与旧运行器放锁只在 run/resume（launch、resume 前的交接），wait 调 until_stop 时 handover=0。服务说明写清 wait 的含义与四种状态：starting、running（含回答已记录、等运行器接手）、paused、结束（success/failure/stopped）；目录坏了返回错误（F-08）。
- launch 只在本次子进程认领后报告共享日志进度；未认领且仍活着报 starting，已退出按该 PID 的结果报错。wait 和 launch 完成观察后按句柄身份摘除已退出者，新 launch 也清理表内旧退出句柄。服务事件循环还按本次 Popen 定期检查退出状态，即使再无请求也会回收子进程，旧句柄只可移除自身。
- seq 是日志里实际可见的事件数：首条事件之前的 wait/run 返回 starting 与 seq=0，不回显调用方的 since_seq（F-06）。
- wait 的返回取等待时 Follower 最后一次读到的同一个前缀（until_stop 的 progress 与 view），不再调 inspect 全读第二遍（D-16）。inspect 仍一次读日志给 status、summary、state、lines。
- "回答已落盘、运行器未接手"的 status 由 services 一次算成 running，lines 末行同一个说法；MCP report 不再自行改写 status（F-05）。
- report 保留 services 给的结构化 warning（如日志末行不完整），与启动器补充的合并（F-11）。
- running 时 next：有活进程持着运行目录（detach.dir_locked：runner.lock 或前台的 Store 锁）给 wait，没人持锁又没定局才给 resume（D-13）。
- CLI 只改了握手调用一处：detach.claimed 返回 Claim，unclaimed 时 stderr 说运行器还在启动、用 inspect 查看，结果行按没有处理（D-14）。

## MCP 工具面与创建停止

- tools/list 正好十八个：catalog、confirm_spec、design_check、design_schema、executors、explain、fill、init、inspect、readback、recompile、resume、revise_spec、run、save、simulate、validate、wait。add、remove、set、var、boundary、iterate、then、branch、retry、fanout、publish 是 CLI 直搭命令，MCP 不注册（结构由设计稿决定，改结构走 revise_spec）；调用它们得到 UNKNOWN_COMMAND。决定见 2026-11-12-mcp-structure-tools。
- 编译核对失败进入 compiler_bug 后只停创建类工具：design_check、revise_spec、confirm_spec、fill、readback、save、simulate、init 与 recompile（属于编译）报 COMPILER_BUG；run、resume、wait、inspect、executors 与只读工具（catalog、validate、explain、design_schema）照常——运行器是独立进程，已有运行的暂停仍要能经 MCP 回答。
- MCP 写进日志的回答 via=mcp，CLI 是 cli，TUI 是 tui；via 只进日志与人话，没有代码按它分支。

## 创建会话与确认表（2026-11-17，P 线 session-fix6）

- 确认表（render_design，MCP design_check 与内嵌 creator 共用）：输入先规范化，对象按键名排序、列表保持原顺序（步骤、notes、池成员的先后有意义），with 按 pool、backend、provider、model、effort 的固定顺序显示。步骤行最后一列"可写与时限"给出有效值：agent 用自己的 write、没写按边界，check/judge 不许写，其余按边界；总时限与空闲时限含种类默认、显式 timeout/idle 与程序定义的值（程序取小），规则与 runtime NodeContext 一致。令牌组成不变（R67）。
- MCP 确认表的输入指纹是 catalog 加程序文件自带时限：design_check 之后程序改了时限，confirm_spec 报 SPEC_STALE 退回设计段，不算 COMPILER_BUG。
- 程序目录跟会话走：catalog 不给 dir 用会话的 program_dir，设计段只有显式给了别的目录才切换并清空设计稿；confirm_spec、explain 与 readback 按 program_dir 读程序定义的时限；simulate 带会话目录，已保存的快照带保存目录及重定位引用；内嵌 creator 的确认后编译与骨架解释也带程序目录。catalog 的 dir 在对外 schema 里是字符串（MCP_TYPES），非字符串 BAD_ARGS。
- 会话记下本段 save 写出的文件与摘要。recompile 重编的正是它、文件与会话 loop 保存后都没改、产物变了：会话换成磁盘新产物（换回 program_dir 拼写、重算 holes、套回填写、validate 与 verify 都过），readback 需重做，next 首条给 readback；套不回就开新一段，next 给 design_check。重编别的文件不动会话。
- 会话响应的 summary 在设计段之后叠加 creation.validate 的结论：洞未填、占位符、程序不过时 valid=false，与同一响应的 validate 一致。
- 服务说明用会话刚建好的 catalog 生成，启动只扫一遍程序目录。CLI 和 MCP 共用静态 META 采集，目录保留 backend 明确声明的 `no_tools_capable` 布尔值。

## 安装自检

cli._installed 不为陈旧安装元数据写特判。tests/interfaces 的自检把已安装的四组 entry point（backends、models、providers、channels）名字集合与 pyproject.toml 逐组比对，不等时失败信息写明在主检出重装 `uv pip install -e .`。决定见 2026-11-12-install-freshness。

## tui 子命令参数

cli 的 tui 不经 commands.parse：原始 argv 只用 tui/__main__.parse 按模式解析一次（F-09），与直接 `python -m pulseloop.interfaces.tui` 同一份校验、同一个结论：模式在最前，不属于该模式的选项、多余的位置参数（含 `--var a=1 b=2` 里的 b=2）报 BAD_ARGS，不进界面。之后把 --loop 的注册表名字换成路径，已解析的结果交给 run_parsed。JSON 回执里的 argv 保留原形式（分开写与 = 写法都只换值）。tui/__main__ 对 services.run 的 import 推迟到 build，只校验参数时不加载运行服务。

设计态解释使用 loop 文件所在目录；交接态标题使用 services.progress 的回答判定。事件前缀的行按序号和专家模式复用；作废提示按拓扑序传递祖先的最大重试序号。

验证命令遵循根 AGENTS.md 与 .agent/commands.yaml；验收数字见 src/pulseloop/interfaces/AGENTS.md 现状与 docs/audits/2026-11-02-bughunt4/ 各线 fix-verify.md。

## smallfix5 运行器内部异常

CLI detach 与 MCP launch 共用 services.detach.exception_warning：只有本次启动后日志前进且结果全为 EXCEPTION 时按日志作正常响应，warning 带异常消息和 runner.log；其它错误原样返回。resume 以回答落盘后的 seq 为起点，日志仍在 running 且没有运行器时提示 resume。

人工回答错误只认 services.resume.AnswerError；CLI 前台、detach 与 MCP 不把其它 ValueError（包括 ReduceError/TerminalError）改报 BAD_ANSWER，交各自未预期异常出口（CLI 退出码 2）。

## cli-fix6（2026-11-17，Q 线）

- fix 不覆盖用户文件（F-01）：--loop 文件在但读不成 loop 时 BAD_LOOP 的 fix 为空，hint 写 JSON 出错的行列与该行；只有路径不存在（且不是读不通的链接）才建议 init。init 只往新路径写，已存在的文件不论合法、坏或空都 FILE_EXISTS、什么都不改，fix 是只读的 validate；显式 `--force` 才覆盖：它的值按开关拼法，单写为真，`--force=值` 与分开写的 `--force 值` 在值是 true/false、yes/no、1/0、on/off（不分大小写）之一时按值算，假值不覆盖、照旧 FILE_EXISTS；分开写时后面跟的词不是开关拼法（`init --force 名字`、`init --force flase`）报 BAD_VALUE，不把它当名字、不覆盖，fix 是把它挪到 --force 前面的命令，目标文件已存在时 fix 为空、该命令只写进 hint。--force 与 --loop 一样是 CLI 的文件层选项，不进 commands.yaml 的 args，MCP 的 init 不变。失败的 init 摘要按磁盘上的文件、与 validate 同一套校验（E-08b）。
- 改定义的命令读改写是一个事务（F-02）：cli._edit_lock 复用保存的 _save_lock，flock 文件真实所在目录（符号链接按目标，别名与真名互斥；init 到还不存在的目录锁最近的已有上级），不留锁文件，进程异常退出锁自动放；validate、explain 不拿锁。
- 注册表（F-04、E-14）：scan 读单个候选时的 OSError/RuntimeError（循环链接、权限）只记成这一条的 UNREADABLE 跳过项，名字照占；别名没有自己的 `.design.json` 时按链接目标找设计记录，有自己的用自己的。
- 解析（F-07、A-20）：parse 按词记下归属，add 收任意选项但与位置参数同名的（--kind、--id）不冒充位置参数，缺位置参数报 MISSING_ARG，能拼出命令时 fix 是可执行的 `add gate x`；登记为选项的同名项（resume 的 --run-dir）照常。add 把目录 COMMON_FIELDS 列的通用节点字段（含 infra_retries、retry）写到节点层。
- 默认命令表每进程解析一次，catalog 与 CLI/MCP 复用；notify 校验只查询 channels。对外的 specs() 返回独立副本。作用于当前定义的 next 带显式的非默认 --loop，按 shell 语法转义，已读写文件的下一步共用同一文件参数生成逻辑。若相对路径看起来像注册名（如 draft），生成 `--loop ./draft`。这也适用于 explain 已带选项的 validate、simulate 返回的 explain 或 run，以及 create、recompile 返回的文件操作。loops 列表按注册名运行的建议沿用名字解析。注册名判定只检查字符串，普通创建命令为显式路径生成下一步时无需加载 services 或 runtime。
- returns（F-10、A-07）：commands.yaml 的 returns 只写成功时 result 的形状，外壳不重复，键后 ? 为可选；tests/interfaces/test_cli_fix6.py 逐条命令跑成功路径核对。决定见 cli-fix6。

## smallfix6（2026-11-18，第六轮后续小线 T）

- 重复键（T8，B-14 余项）：commands.strict_json 以 object_pairs_hook 拒绝任意深度对象里的重复键，抛 commands.DuplicateKey（带 key）。钩子与 services.common 的 DuplicateKey/_unique_pairs 同语义，但不 import 它：创建路径（init、add、set… 与 catalog）不许加载 pulseloop.services（test_cli.py 查 sys.modules）；两份由 T8 的对照用例守住。CLI 读 --loop 文件（读改写命令、validate、explain、recompile、run、simulate）报 DUPLICATE_KEY（与 services.read_loop 同码，message 带文件与键名，fix 为空，文件不动）；命令里的 JSON 值报 BAD_ARGS（fix 是只读的 validate）；设计记录旁文件报 BAD_RECORD；模型回复 parse_reply 走它现有的 ValueError 出口返回"不是合法 JSON"（creator.py 未改，原因文字仍是"数值必须有限"）。
- 选项取值解析错（T9，A-06 跨线余项）：commands._bad 构造的 BAD_VALUE（_int、_num、_bool、_obj 等）fix 为空，usage 写进 hint（"写法：…"），不再把带 <数> 之类占位符的 usage 当 fix。UNKNOWN_OPTION、EXTRA_ARGS、缺必填参数（MISSING_ARG）仍把 usage 当 fix，未在本线处理。
- CLI inspect 的交接状态（T11）：回答已落盘、运行器还没接手（services.progress.awaiting_runner；inspect 的 status 是 running 而 summary.pause 还在）时 stderr 摘要用 HANDOFF 说法、不说"暂停（…）"；next 不给带 --action 的 resume，与 MCP next_after 在 running 下同口径：有活进程持着运行目录（detach.dir_locked）给 inspect（MCP 是 wait），没人持锁给不带回答的 resume <运行目录>。summary.pause 与 result.pause 原样保留。真暂停时不变。

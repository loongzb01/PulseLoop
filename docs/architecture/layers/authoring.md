# authoring 层内细则

覆盖式：只写现在成立的规则，按主题分节；改了行为就改对应一节。长期规则见 [ARCHITECTURE.md](../../../ARCHITECTURE.md)，层的入口见 [src/pulseloop/authoring/AGENTS.md](../../../src/pulseloop/authoring/AGENTS.md)。按日期追加的旧流水原文在 docs/history/authoring.md。

## 命令与响应（mutations.py、patterns.py）

- 每条命令返回 catalog.schema 的 `$defs/response` `{ok, result, errors[], next[], summary}`，原地改 loop。
- ok 与 summary.valid 独立。ISOLATED、UNREACHABLE、MISSING_GATE、UNDECLARED_VAR、EMPTY、UNKNOWN_CHANNEL 这类"还没搭完"的状态不挡命令，只反映在 summary.valid 与 next；本次改动新造成的硬错误（`_FAIL_CODES`：成环、自环、重复边、孤立 else、多条 on_failure、字段/取值/条件错、retry.from 不是祖先、会话引用错、指标重名，以及 schema 错）让命令失败并整体回滚。
- 命令自己的参数错（节点不存在、id 冲突或保留名、kind 不在闭集、字段不认识）返回 ok=false。命令失败或响应生成抛出异常时，原地恢复调用前各层字典与列表。
- 每条错误在创建层构造时就定稿（`mutations._err`、`_respond`、`doctor.translate` 都经 `doctor.finish`）：fix 只留可执行命令，说明进 hint，直接消费 Response 的调用方拿到的 fix 也能原样交给命令解析器；CLI/MCP 输出前的 purify 保留，对已拆好的输入幂等。
- 每步后的全量校验与 validate 是同一套：`types.validate("loop")` → `kernel.graph.check`（经 doctor 翻译）→ notify 通道核对。所以同一个 loop、同一份通道清单下，summary.valid 与 validate 永远同结论。
- 通道清单：调用方有 catalog 时传 `catalog.channel_names(catalog)`；没有 catalog 的纯 authoring 调用用内置默认 `("stdout",)`，本层不读插件。CLI 在 loop 含 notify 时读本机已装通道清单，每步摘要与 validate 用同一份。
- init 不给模板得到空 loop：过 schema，graph 报 EMPTY，next 给可执行的 catalog，作者从目录选择节点种类和参数，再用 add 添加。模板在 templates/，每个非空模板都必须 validate 通过；blank 是空模板，validate 只报 EMPTY（与不给模板的 init 同一状态）。
- next 推断：空图先给 catalog。有节点且存在错误时给第一个错误的 fix。校验通过的单节点无边图给 catalog，由作者选择后续节点。多节点无边且没有错误时给 explain，由作者选择连边方向。已有边且校验通过时给 validate。
- set 是三个参数 `目标 路径 值`（commands.yaml 登记的写法），命令行里 `目标.路径` 也可写成一个词；值为 null 删除该键；路径落在标量或越界下标报 BAD_PATH。
- iterate 的字段闭集：max_rounds metrics accept exit pause decide select review_every prune restart reentry；其余报 UNKNOWN_FIELD。
- 连接模式 then / branch / branch_field / retry / fanout 编译成边与 retry，条件由起点种类推导（check 按 status、judge/gate 按 verdict，其余 pass=无条件边、fail=on_failure），全部走 mutations 的同一套校验与回滚。

## doctor 的 fix

- fix 只放可在响应对应的当前定义上执行的命令；多步命令用"，再 "连接。handler 里仍可写"命令，说明"，`doctor.split_fix` 按与 CLI split_command 同一文法（"，；（"之后是说明）拆开，说明并进 hint；开头不是 authoring 命令的整段说明换成 catalog。
- tests/authoring/test_doctor.py 把 fix 经真实 CLI 入口真跑一遍（每步 `pulseloop <命令> --loop 文件`）：修复命令要求原错误消失，只读查询（catalog、explain）要 ok 且不改文件；23 个图错误样例 10 项修复、13 项查询的划分钉住。tests/authoring/test_compile_fix6.py 遍历全部 authoring 命令的失败响应，fix 都能被命令解析器接受且不夹说明。
- 顶层字段（schema、name、publish 等）的 schema 错误没有能改它的 set、explain 也要先过 schema：fix 是 catalog，hint 写明直接编辑 loop 文件修正哪一项（const 给出要改成的值）。
- 需要作者选择的内容不编造：给可执行查询（catalog、explain 等），要补齐的值写进 errors[].hint（经 next.why 也带出）。禁止编造任务、路径或检查器。
- 失败命令已回滚时，建议只引用回滚后仍存在的对象：重复边给"这条边已经存在"，结构性破坏给原样保持的说明，schema 错给原命令的重试写法；指标重名（T4）的 fix 是只读的 validate，graph 提议的新名字写进 hint（graph 的改名 set 指向命令执行后的下标，回滚后不能照搬）。
- retry 的条件写错（_bad_condition、_retry_when_fix）给完整 retry 命令：保留原 from/max 和有效的 mode=continue，check → `--when status=warn`、judge → `verdict=block`、gate → `verdict=fail`、program/model 取 output_schema 第一个布尔字段 `=false`，都没有就去掉 `--when`；不带占位符。
- BAD_INPUT 中若建议的连边会形成环，fix 给只读 explain，hint 说明可调整引用或反向路径。空图的 next 给 catalog，节点的种类和 id 由作者选择。
- 固定输出种类（agent、check、judge、gate、notify）读了不存在的字段：fix 改成已声明字段并列出；output_schema 写法只给 program、model。
- MISSING_GATE（at=/publish）：处理 message 点名的全部未经人审的终点，逐个接到发布门禁并在需要时清掉 ends。门禁 id 从现有节点里取空闲的：先 approve，再 approve_publish，再递增数字后缀；整条命令序列引用同一个 id。
- 写授权修复从错误位置读回节点申请的原始路径，保留既有路径及其顺序，含标点的参数加引号。条件入边或多路汇合要作者确认，以保留原语义。
- BAD_SESSION 首选 `set <owner>.params.session_from null`，第二选项说明要先拆现有边。

## catalog 与 SKILL.md（catalog.py）

- installed 由调用方传入，本层不读 entry point；BACKEND_MODELS 覆盖同名 backend 的 models/default_model（loop 的行为由 loop 定义决定，不随本机 CLI 配置漂移），清单外的 backend 保留插件 META。
- CONFIGURED_BACKENDS（dsh）没有模型开关：installed 条目带 configured_model 时以它为唯一模型与默认值，没带才退回静态清单；configured_model 是输入字段，不进 catalog。
- DEFAULT_BACKEND=codex；BACKEND_EFFORTS 给各 backend 支持的强度档位，MODEL_EFFORTS 按模型覆盖（空元组 = 该模型没有强度变体），`efforts_for(backend, model)` 是唯一查询口。
- 渲染分三段，各自严口径 ≤2000 token（汉字 1、英文数字每 3 字符 1、标点与空白 1）：
  - 设计段：步骤种类与职责、谁来做（模型清单、默认、强度、本机池名最多列 12 个）、设计稿字段表、失败与收尾、设计规则；不含参数行与模板语法。
  - 填空段：各种类参数行、模板写法、check provider 与 channel 参数、程序契约与参数、填写规则；不含设计稿字段表。
  - 命令段：连接模式、发布与收尾、边界与迭代选项、命令、模板；只给命令直搭的一方（CLI catalog、SKILL.md）。
- 超限的处理：程序列表按 node_file 排序，累计完整条目前缀的计数，省略时准确写出剩余条数并指向 catalog 的 dir；其余正常渲染超限先压 `_compact_help` 登记的 META 重复措辞，不删参数。`installed_details=False` 是调用方的显式降级，省略 installed 参数细节与 backend 模型清单；仍超限抛 CatalogBudgetError（ValueError），普通和优化解释器口径一致。
- 写法约定："=默认"标在默认值前；只有一个模型时它就是默认、不再标；模型名含 "/" 时分隔符用顿号。字符串枚举与默认值里的空格不压。
- 目录与 SKILL.md 里的命令示例必须能照抄执行：规则带空格时整串加引号（`iterate --exit "builtin:rounds 1"`）。tests/authoring 把所有以 iterate 开头的示例用 commands.py 的解析真跑一遍。
- 中英文之间去空格只压说明文字：命令片段（commands.yaml 的 usage、连接模式 usage、节点示例、命令段固定示例）渲染时用 `_cmd` 包住，空格原样保留，usage 与后面的说明之间留一个空格。tests/authoring/test_compile_fix6.py 逐个核对这些片段在三段与 SKILL.md 里原样出现，交给解析器不报 UNKNOWN_COMMAND/EXTRA_ARGS。
- 设计段字段行与 design.schema 一致：`stop.progress` 是单个 builtin 规则字符串，不是数组。设计段的 progress 行只列设计稿能表达的规则（rounds N/stall N/budget/no_regress）；improve/reached 要 iteration.metrics，设计稿没有这个字段，只在命令段（iterate --metric）出现（决定 2026-11-17-compile-fix6 裁定 11）。
- SKILL.md = 生成物头 + 七条规则 + 三段目录，由 `export_skill(catalog)` 从空 installed 生成，总长可以超过单段上限；不手改，改 catalog.py 或 commands.yaml 后重新生成。

## 程序扫描与程序契约（catalog.scan_node_files、programs.py）

- 扫描目录下的 `*.node.yaml`：自顶向下遍历，隐藏目录（名字以 . 开头）遍历时就不进入；隐藏名的文件照常是候选。名字匹配区分大小写，目录、断链等任何类型的同名条目都算候选并在 skipped 里写原因；不跟随指向目录的符号链接；结果按 Path 排序。
- 目录不存在抛 ProgramDirMissing（code=DIR_NOT_FOUND）；目录在但没有程序返回空列表。读不了、YAML 坏、不符合 node.schema 的只跳过该路径，原因进 skipped，不列入 installed。
- 不按目录名排除领域目录（tests、evals 等）：扫描不放领域假设，要换程序目录就用 catalog 的 dir。
- `programs.load_yaml` 与运行层同一规则同一措辞：重复键（true/True、~/null 也算）与合并键拒绝并写行号，不可哈希键按 YAML 无效。两层各留一份解析器（kernel 不许 yaml、authoring 不许依赖 runtime），tests/authoring/test_strict_node_yaml.py 逐例核对两层结论一致。
- `programs.check` 只读 node_file 与 params_schema：校验 required/type/enum/额外字段；整串模板只延迟值检查，不注入 JSON Schema default；全局禁网而程序声明联网报 NETWORK_CONFLICT；output_schema 明确排斥对象报 OUTPUT_NOT_OBJECT；读不了报 NODE_FILE。
- 程序引用只认契约定义的位置（`programs.reference_holders`，与运行层解析 node_file 的位置一致）：program 节点的 params、check 节点的 params.args、iteration 的 decide、accept/exit/pause/restart.when 的 {program} 规则（契约 $defs/rule 的全部使用点）、restart.from.program；测试从 contracts/loop.schema.json 推出这份位置清单与之比对。创建期校验（check_loop）与保存时重定位（interfaces/creation.relocate_programs、relocate_hole）共用它；不递归，program 的 args 是业务参数，里面叫 node_file 的值原样保留（决定 2026-11-17-compile-fix6）。
- `programs.limit_errors`（创建期 validate 调用）：节点的 idle_timeout_seconds 不得超过实际生效的总时限——node_file 程序（program、script 检查器）取节点显式值与程序文件 timeout_seconds 里短的，其余取显式值、没写取种类默认；超过报 IDLE_OVER_TIMEOUT。种类默认值 `programs.DEFAULT_TIMEOUT/OTHER_TIMEOUT` 的口径是 loop.schema timeout_seconds 的描述，authoring 不依赖 runtime，留一份，测试钉住与 runtime/nodes/base.py、services/explain.py 一致。

## 设计编译（compile.py）

- `compile(spec, catalog)` 确定性：同一份设计稿与 catalog 编出同一个 loop；骨架、边、retry、ends、join、审批与边界都由代码定，模型只填 holes。`verify(spec, loop, executors)` 反向核对，结构投影不符报 DESIGN_MISMATCH。
- holes：(node, path, kind, hint, prefill)。程序洞的 hint 带步骤 does 与可用的运行变量模板；发布审批 approve 的 prompt 洞提示"不要断言检查已通过，写是否合并即可"；耗尽求助 ask 的 prompt 洞要写明放行后继续到哪个节点、驳回则本轮失败。程序参数只有独立的必填属性才拆成洞，可省略属性或对象级约束保留整对象。
- check 的 params.args 洞的提示与预填按 catalog 里所选检查器登记的参数说明生成（required=true 的预填占位，help 写"与 X 二选一"的组预填第一个）；fill 换检查器时参数洞跟着换。创建期 validate（`check_args_errors`）核对登记的必填与二选一（恰好一个），不满足报 CHECK_ARGS，位置是洞坐标 `<node>.params.args`，fix=catalog、hint 给参数说明。没有 catalog 或检查器不在清单时不核对。
- fill 只收 holes 里的精确 (node, path)，按节点参数 schema 与原始 params_schema 校验，有 choices 只许选其中值；失败不改 loop。catalog 漂移（程序消失、缺 installed、缺 params_schema）报 PROGRAM_UNAVAILABLE / CATALOG_MISMATCH / PROGRAM_SCHEMA_MISSING，不抛异常。
- 执行者：agent/judge 的执行者不是洞。with 缺 backend 填 DEFAULT_BACKEND，缺 model 填该 backend 清单默认（judge 点名 provider 时取 provider 的 default_model），每个补上的值记进 CompileResult.assumed 并在确认表显示；显式选择对 installed 校验，清单外模型报 UNKNOWN_MODEL 并列出清单。给了安装清单（installed.backends 非空）时，缺省填入的默认 backend 与显式写的走同一个可用性检查，不在清单里报同一个 UNKNOWN_BACKEND（位置 /steps/i/with/backend）；没给清单或清单为空时照旧填默认（裁定 12）。verify 不读 catalog：backend 默认模型按静态清单精确核对，provider 与 CONFIGURED_BACKENDS 的模型只要求写明。
- 直接指定的 judge backend 不可只读时编译期拒绝（READ_ONLY_REQUIRED）；执行者池的成员同口径核对，错误码是 NOT_READ_ONLY（点名池与第几个成员）。
- 强度：CLI backend 按 `efforts_for` 核对 with.effort；model 步骤的 API provider 按目录声明的 efforts 核对，未传安装目录时由运行时核对。不支持的档位报 EFFORT_UNSUPPORTED；步骤顶层写 effort/reasoning_effort 时 schema 错误指向 with。
- 执行者池：with.pool 只给 agent/judge，与 backend/provider/model/effort 互斥（EXECUTOR_FIELD）。按 catalog["executors"] 展开成 params.executors（配置顺序、深拷贝）并记 params.pool，逐成员核对 backend、model、只读、强度，错误点名池与第几个成员、fix 指向配置文件；池不存在或没传池定义报 UNKNOWN_POOL；池定义先按 catalog.schema 的 executors 校验形状，不合规报 EXECUTORS_CONFIG。verify 把设计稿的池展开后与 loop 冻结的成员逐项比，改了池没 recompile 报 DESIGN_MISMATCH。
- 时限与写路径：step.timeout / step.idle（人话时长 2h、15m、90s）编成 timeout_seconds / idle_timeout_seconds；idle 超过实际生效的总时限报 IDLE_OVER_TIMEOUT：两个都写时比 timeout，只写 idle 时编译期比种类默认（agent、judge、非 script 的 check），node_file 程序的时限要读程序文件，由创建期 validate（programs.limit_errors）比；step.write 只给 agent，编成 params.write_paths，须在 boundary.write 之内（STEP_WRITE_OUTSIDE）。loop 上的这三项只能来自设计稿。
- 重试配额：agent/judge/check/program 默认 infra_retries=1；旧设计里 agent 无 when 的 on_fail 迁为原地次数（infra_retries=max），其余 on_fail 编成 retry{from, max, when, mode}（mode 只有 continue 才落字段，redo 与不写编出同一份产物；2026-11-26）。迁移的那种不编 retry、graph.check 看不到 back_to：收集完全部 after 之后按图的可达性核对 back_to 是自己或祖先，否则 RETRY_NOT_ANCESTOR（不看数组位置）。max=0 时写 when 报 WHEN_WITHOUT_RETRY；没编成 retry 的 on_fail（max=0、迁成原地配额）写 mode=continue 报 CONTINUE_WITHOUT_RETRY；back_to 非 agent 的 continue 由 graph 报 CONTINUE_NOT_AGENT 并译成设计稿坐标 on_fail/mode；gate 不带 on_fail（KIND_NO_FAIL）。
- verify 要落成步骤：设计稿 verify 非空、steps 里却没有 check/judge/program 时报 VERIFY_NOT_A_STEP，fix 给可照抄的验证步骤；program 也算验证步骤；verify 为空串不要求。
- stop.progress 只认 builtin 规则，写自然语言或数组报 PROGRESS_NOT_RULE；budget 只收 cost、minutes。
- boundary.on_violation 原样编进 loop（不写时 loop 不带该键）；verify 按缺省 ask 补齐再比。设计稿只开放 ask/revert，写 judge 报 DESIGN_SCHEMA 并说明运行层没有实现。
- 审批与收尾：
  - 成功出口按"全部成功取值都有出路"判定；没覆盖的成功取值用同字段条件边接 approve；agent/model/program/notify 只对部分取值分支时用 else 边接 approve，不产生无条件边与条件边并存。
  - on_fail.when 判失败的取值不算成功出路：after.when 与失败取值部分重叠报 FAIL_WHEN_OVERLAP，按别的字段分支或 else 会漏送失败取值报 FAIL_WHEN_LEAK，全部成功取值都被判失败报 FAIL_WHEN_ALL。
  - 成功终点接到收尾关卡后，与它路径不互斥且不是其祖先的 ends=failure 节点再接一条只在其成功时走的等待边。恢复后继的叶只有在完成时其余节点都是祖先或与它互斥才补 ends=success，否则由 approve 或生成的 all_pass 关卡 round_done 汇合所有终点收尾。
  - exhausted=ask：ask 的 pass 边接回成功后继，不强制 join=any；与 ends=failure 互斥（ASK_FAILURE_END）；步骤成功出边条件不止一种时报 ASK_ON_BRANCH。human_before 指向 gate 步骤时不再插 before_ 关卡。生成节点与步骤重名报 GENERATED_ID_COLLISION。
- 路径枚举按析取范式计数，只在节点可能走失败出口时保留 outcome 约束；超过 256 条报 DESIGN_TOO_BRANCHY，消息点名步骤、条数与沿途分支步骤。遍历按排序进行，错误顺序与 PYTHONHASHSEED 无关。
- graph.check 透出的错误一律经 `_Where` 翻译成设计稿坐标（/steps/i 的 does、after/j、on_fail/back_to、with，/approve_before_publish、/boundary/human_before），fix 改写成设计稿改法，不出现 add/remove/branch 等命令。
- schema 错误给字段写法：required 给可照抄的片段；执行者字段写在步骤顶层报"谁来做写进 with"并给 with 片段；task/prompt/args 写进 does；常见旧名给改名；都给不出时 fix 指向 design_schema。缺 kind 只给一条反馈。每条错误四键（code、message、at、fix）。

## Model CLI

编译器接受 model 的 `with.backend/model/effort`，要求目录条目显式提供 `no_tools_capable: true`。正式目录将插件 META 的布尔声明同时交给编译器和目录渲染。只有 true 会标为无工具，false 或缺报在设计编译时拒绝。使用 OpenCode 的 model 须在 `with.model` 显式选择目录中的 `opencode-go/` 模型。

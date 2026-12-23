# runtime（L2）

## 职责
所有副作用：子进程、git worktree、模型 API、通知。把结果变成事件报告给内核，自己不做决定。

## 可以依赖
标准库、jsonschema（及其引用库 referencing）、httpx、yaml，以及 kernel.events/types/state/ledger（账本纯函数，ledger_io.py 用）；契约通过生成的 types 校验。

## 不许做
- 决定调度、改状态、直接写事件日志。只向内核报告。
- nodes 里 import 具体 backend、model、provider、channel 的名字。全部走 entry point。
- 超时时只杀主进程。必须枚举并回收整个原 session。
- 把秘密写进输出或日志。秘密只从环境变量进节点。
- 阻塞网络或进程等待。小文件 IO、shutil.which 直接同步调用；线程只用于宿主阻塞 IO（run_in_executor，例如文本 sink），避免背压阻塞节点超时；内核调度、状态折叠与日志写入不跨线程。

## 关键文件
| 文件 | 做什么 |
|---|---|
| nodes/base.py | NodeContext、统一结果与产物、累计 progress、取消和 CLI model 超时时保存已捕获的流；NodeContext.program_error 交宿主定义错误快照；输出脱敏 redact_output；keep_reported_model 与增量 model 事件只认非空模型名；call 在公开结果校验前统一脱敏，后端事件产物独立脱敏；run(ctx, on_progress) |
| nodes/agent.py、nodes/judge.py、nodes/model.py | 重试 note 接在任务后（redo 尾句“最近一次的改动已撤回…”；接着改有 retry_session 时续它、任务只有接着改消息加 CONTINUE_TAIL，回退时新会话、FALLBACK_TAIL，都不再续 session_from）；judge 带任务变量与上游输出，CLI judge 只读，CLI model 无工具且每次尝试使用外置临时目录，成功结果以实报模型为准；API model 的 effort、web_search 只交给在 complete 上声明了它们的 provider（META.efforts / web_search），声明了强度的每次记 call.effort（没发送记 default），provider 的 call 痕迹和规范用量进结果，告警进 progress，成功、输出失败和 HTTP 错误均保留已报告的用量 |
| nodes/program.py | resolve_argv(ctx, definition=None) 解析最终 argv（宿主给了已读入的定义就用它，不再读文件）；node_file 与 argv 两种执行方式，YAML 严格读取；程序 JSON stdout 严格 UTF-8 |
| nodes/notify.py | message 转字符串、脱敏后交给通知通道 |
| nodes/ | 7 种节点，一种一个文件：agent model program check judge gate notify |
| supervisor.py | 子进程：baseline_env、总时限与 idle、session 成员回收、process.json 与 reclaim(node_dir)；stdout_errors 可按 JSON 通道选择 strict；reap_on_exit=False 是 workspace git 的轻路径（正常退出不枚举会话）；等退出是 proc.wait() 与 WAIT_TICK（20ms）竞速，回收宽限 RECLAIM_GRACE（5 秒）每次现读；枚举失败时对已持有的子进程组有界 TERM/KILL，再报告错误 |
| workspace.py | git worktree、tree_hash、commit(parent=)（拒绝别的工作树检出的分支、update-ref 带旧值、失败回滚分支与 HEAD）、dirty_paths、changed_files（真实快照相等省 diff，显式引用比较交 Git）、publish（线性覆盖检查、幂等恢复复用同一提交的 reflog 结果）、has_submodules/gitlinks、worktree_for_branch、可指定超时的 Git 调用；所有 Git 禁钩子并关自动 gc/维护/fsmonitor、走轻路径、非零退出报 provider_error；路径保留换行；排除 Python 缓存（没有匹配时不列基线树，无缓存的 tree_hash 4 条 git） |
| support.py | 插件发现、契约校验、check_process、final_json_object（judge/model 共用，model 守住畸形容器边界并识别未加引号的 Unicode 标识符键）、object_output/schema_errors（节点 schema 的 $ref 走 kernel.types 离线注册表，普通子 schema 直接沿用当前校验器，仅显式方言查注册表；含同方言引用资源的标准 JSON 对象数组 uniqueItems 用结构键查重）、usable_number（用量可用数的唯一判定）、用量逐字段规范化与脱敏；redact(value, env, numbers=True) |
| redaction.py | 脱敏引擎：按 JSON 解码语义认秘密，没有定论的整段换成摘要 |
| executors_config.py | 本机执行者配置唯一入口：config_path、load_config（校验异常包装与字段定位）、ledger_path、incapable |
| ledger_io.py | 额度账本文件读写（async、flock、fsync）：append、read |
| usage_probe.py | pty 驱动交互式 CLI 的通用件，目前只给 commandcode 的 /usage 探测，按标记增量去 ANSI 并解码，跨分片保存未闭合的 CSI/OSC 状态 |
| backends/ | CLI 后端（pulseloop.backends entry point）；base.py 有 find_binary、add_usage（先校验候选累计值）、backend_home（纯路径解析，环境/cwd 显式输入）、无工具能力声明与失败口径；codex.py 另支持底层 fast 开关 `PULSELOOP_CODEX_FAST`（仅 fast/priority 并禁 `ultrafast_mode`，rollout 核验拒 `ultrafast`） |
| backends/opencode.py | opencode 2.0.16：隔离 HOME、注入 agent 权限、stdin 任务、session export 取用量；_is_quota 是额度/限流唯一判定，文本等待时间先识别完整数值，再仅采用非负整数；回答以拼接后的有效正文为准。2.3.2 无工具模式识别工具后台任务 |
| backends/kimi.py | Kimi Code 2.1.1：agent 文件、fork 续接、wire.jsonl 取用量与 think 块 |
| backends/commandcode.py | Command Code 1.84.0：--mod 白名单与 ready 握手（结果须握手已确认）、版本按完整 semver 记号固定；同模型重叠调用经 pulseloop/effort-holders.json 共享强度起点，注销写失败重试，恢复写失败保留快照；退出码 5 一律额度失败；quota_status 持实际目录 flock 探测及清目录；经统一 Git 查询项目根 |
| backends/agy.py | Google Antigravity CLI 1.5.24：只经官方二进制的公开参数（stream-json 输出、-p= 连写或 stdin stream-json、--conversation 续在原会话），剥 ANTIGRAVITY_*，不读 ~/.gemini；只读不给自动批准、加 --sandbox；强度按型号后缀只认同档；续接用量按逐步求和；空回答与 finished_reason 非空不算成功；不支持无工具模式 |
| backends/devin.py | Cognition Devin CLI 3000.14.30821：in-process + --config + XDG_CONFIG_HOME 一次性空目录（关九项外部导入与子智能体）、剥 DEVIN_*/ANTIGRAVITY_*、拒跑带项目 .devin 配置的工作区；不传 --sandbox；只读 --permission-mode auto + deny 写与命令加轨迹事后审计；家族型号拼强度后缀并核对实报模型；ATIF-v1.7 export 扣缓存算单轮增量用量与 reasoning.txt；不支持无工具模式 |
| backends/dsh.py | DeepSeek Harness CLI 0.3.0-rc.4：`headless --json --permission-mode (read-only\|workspace-write) --approval-policy never`（`read_only_capable=True`，自动兜底发现 macOS App 内置 `dsh`、worktree 自动附加共享 `.git` 的 `--add-dir`、`thinking` 块进 `reasoning.txt` 不进事件流；无模型与强度开关，按 `--dump-config` 核对本机 `agent-default-model`） |
| backends/cloud_git.py | 云端后端共用 Git 工具：`git_with_retry`（瞬时网络 exit 128/超时自动退避重试并透出阶段名与真实 git stderr）、纯云端接力 `prepare_cloud_start`（基线已在 origin 或续修/下游只读审计时零本地 push）、`remote_branch_sha`、`extract_reported_commit_sha`、受保护分支拒推 |
| backends/claude_cloud.py | Claude Code Cloud（`claude --cloud` / `--cloud <id> -p` / `--teleport`）：异步 PTY 引导新会话（剥 `CLAUDECODE`/`CLAUDE_CODE_*`、默认拒未授权目录信任 `workspace_untrusted`、不读 `~/.claude/`）、无头续接、低频 `ls-remote` + 指数退避 `--teleport` 护栏；支持纯云端接力（零本地拉回与删分支、产出/消费 `remote_ref`）与传统桥接（经 `cloud_git` 重试、拒 gitlink）；支持四档 `effort` |
| backends/codex_cloud.py | OpenAI Codex Cloud 0.177.3（`codex exec --cloud` / `exec resume --cloud`）：走本机 ChatGPT 订阅登录态（零 `~/.codex/` 读写）；要求 `origin` 与 `boundary.network=true`；支持纯云端接力（消费/产出 `remote_ref`、零本地拉回与删分支）及传统本地物化桥接（经 `cloud_git` 重试、拒 gitlink、异常保留未物化远端分支）；云端托管强度与权限，断流自动重连 |
| backends/agy_cloud.py | Google Antigravity Cloud 1.6.0（`agy --remote-agent -i`）：异步 PTY + 东亚宽字符 VT100 虚拟屏 + 流时间序状态机与静默远端 `ls-remote` 复核（零 `~/.gemini/` 读写、剥 `ANTIGRAVITY_*`、清 OSC-8、识别底部后台任务栏 `· N task(s)` / `running` 防提前断开、无标记输出 15s 静默门槛）；支持纯云端接力（零本地拉回与删分支、产出/续接 `remote_ref`、拒交无标记旧 `seed_sha` 及宣称新提交未落远端的旧代码、本地断网可兜底解析 `PULSELOOP_CLOUD_COMMIT_SHA`）及传统物化桥接（经 `cloud_git` 重试）；15 并发上限归 `quota_exhausted`；超时自动收件恢复 |
| models/ | API 客户端（pulseloop.models entry point）；DeepSeek 用异步 httpx；配置预检、402/429 额度分类、响应信封校验、用量先规范化再计价，完全没有可计价用量或输入量不足以解释缓存命中时不写 cost |
| models/openai.py、models/http.py | OpenAI Responses（POST /v1/responses，型号 gpt-6.2-astra、gpt-6.3-astra，默认 gpt-6.2-astra）：json_object 输出、store=false、不传 temperature 与强度、只收错误码不收 error.message、不估 cost；http.py 是 deepseek 与 openai 共用的基址校验与 Retry-After 解析；2026-11-21 起可选 effort（reasoning.effort 原值）与 web_search（只有托管 web_search 工具、json_schema 非严格输出、max_tool_calls 封顶、痕迹经 ModelResult.call 进 result.call.web_search，搜索项 failed 即失败） |
| providers/ | check provider（pulseloop.providers entry point）：tests（附跨模块/范围外失败归因、归一化失败签名与重复受阻 stop_retry 标记）、script、aig |
| channels/ | 通知（pulseloop.channels entry point）：stdout（默认写 stderr，宿主阻塞 IO 用线程）；feishu 占位已删除 |
| tests/runtime/test_*_backend.py 与 fake_*.py | 各后端离线回放（真跑录下的流），不调真实模型 |
| tests/runtime/test_workspace_fix4.py | K1/K4/K6/K7：gitlink、全路径禁钩子、换行路径与身份环境 |
| tests/runtime/test_nodes_fix4.py、test_usage_probe.py | L1–L3/L5–L9 离线回归；API 错误与遥测、通知 sink、严格 JSON 编码、并发探测 |
| tests/runtime/test_openai_search.py | 2026-11-21：联网搜索与强度——请求形状（不开时逐字节不变）、痕迹、失败不降级、节点记 call.effort 与 call.web_search、prompt_digest 不变、不支持的 provider 请求前报错 |
| tests/runtime/test_openai.py | 2026-11-20 openai provider：请求形状、信封与错误分类、密钥只从节点 env、节点期限、脱敏与取消（假服务端）；真调入口在 test_external.py |
| tests/runtime/test_proc_wait.py | 2026-11-18 X 线：X1 退出即发现（相对延迟、后代持管道、瞬间退出、期限与醒来次数）、X2 git 条数、X3 宽限常量 |
| tests/runtime/test_fix7_runtime.py | 第七轮 H 线离线回归，覆盖回收、调用元数据、用量与恢复、产物编码、发布与快照、校验及 PTY 增量 |
| tests/runtime/test_runtime_fix6.py | 2026-11-17 第六轮 L 线：C-01…C-08、A-01、H-05 与 Command Code R64 疑点的离线回归 |
| tests/runtime/test_runtime_fix5.py | 2026-11-12 第五轮 P1–P7：用量可用数、call.model、git 故障归类与调度、git 轻路径、发布覆盖检查、死代码、aig 严格 UTF-8 |
| tests/runtime/test_runtime_integrity.py 等 | 2026-10-29 runtime 审计 R1–R5 回归，含 test_redaction_nested、test_numeric_secrets |

## 怎么加一个
1. 在对应目录实现 base.py 的 Protocol（结构化接口，不要求继承）。模型实现 default_model 与 complete；backend 实现 run；provider 实现 check；channel 实现 send。
2. 在 pyproject.toml 对应 entry point 组注册名字。
3. tests/runtime 下用离线子进程输出或本地 API 响应写测试，不请求真实模型。
4. 更新本文件“关键文件”。backend/provider 自己落实传入的 timeout/idle_timeout；进程回收宽限不计入执行时限。

## 怎么验证
- 仓库根目录：`PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/runtime -q`
- 完整验收按层分开运行：`PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/<层> -q`；<层> 取 contracts、kernel、runtime、services、authoring、interfaces、tools。
- external 手动入口：`PULSELOOP_RUN_EXTERNAL=1 PYTHONPATH=src .venv/bin/python -m pytest -m external tests/runtime/test_external.py -q`；需要 PULSELOOP_DSH 或 PATH、真实 key，默认不运行。
- 命令清单以 .agent/commands.yaml 为准，由 authoring 维护；runtime 不修改。

## 改动规则
- 节点输出形状变了，先改 contracts/result.schema.json。
- 每个节点一个入口一个出口，不许交互输入，不许内部循环等待。
- agent 的 session 续接必须能从事件里恢复。
- program 的 argv 在跑之前交 kernel/boundary 核对。
- agent 跑完的 diff 交 kernel/boundary 核对，越界报 boundary_violation 事件。
- 思考内容只进产物，不进输出：后端拿到的思考字段写到该次尝试产物目录的 reasoning.txt，事件日志只记 digest 和字节数；
  summary、judge 回答等契约输出与 backend.jsonl 以外的事件里都不出现（2026-10-15 executors）。
- 只保存后端正常输出里已有的字段：opencode export 的 reasoning 块、kimi wire 的 think 块；claude/codex 的输出格式里没有，
  不查找、不重建、不加参数去索取。新后端照此办，有就带回 BackendResult.reasoning，没有就留空。
- 宿主交接与自定行为、执行者货架与推理强度、已发现的契约缺口与限制、插件静态描述 META、services 交接签名全文在 docs/architecture/layers/runtime.md，改对应行为前先读那一节。

## 现状
执行者接口见 docs/architecture/layers/runtime.md。AIG 是可选适配器，默认目录与变量见 docs/local.md。运行后端测试使用本地模拟程序。

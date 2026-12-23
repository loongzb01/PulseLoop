# runtime 层内细则

> 2026-11-01 从 src/pulseloop/runtime/AGENTS.md（26ab730）逐字搬来，仍然有效；改本层前读相关节，改了规则在这里改。长期规则见 ARCHITECTURE.md，层的入口见 src/pulseloop/runtime/AGENTS.md。

## 执行者配置错误（2026-11-02 H6/C5）

executors_config.load_config 的文件读取逻辑不变。数值范围与时长规则由 kernel.executors.check_config 判定；校验过程中额外出现的 ValueError、OverflowError、TypeError 统一包装成 ExecutorsConfigError，由服务呈现 EXECUTORS_CONFIG。异常自带 absolute_path 时保留其定位，空路径表示顶层。只有缺少路径时，才遍历已解码内容定位不能转 float 的数值字段。仍无法定位则标顶层。不改变账本、后端调用或读取顺序。

## 宿主交接与自定行为
- 调用 nodes.base.run(ctx, on_progress=None) 或各节点同名入口，得到 (NodeResult, 完整 progress payload 列表)。可选 on_progress 接受同步或异步回调；payload 产生即调度，按产生顺序交付，正常返回前等待交付完成。回调异常向宿主传播并取消节点、回收进程。services 在回调中用 kernel.events.node_progress 包装、store 分配 seq；业务 fail/block 仍为 status=ok。未实现的子 loop 不在入口闭集中。
- ctx.params 已展开，ctx.inputs 是各上游的 output，input_digest 原样绑定。宿主负责 argv 预检和树差异的 boundary 裁决。取消向外传播，先回收整个原 session 的成员，不伪造完成结果。
- 碰树并发由宿主保证：agent/program 写树节点串行（2026-10-29 起 max_parallel_writers>1 也按 1，见 §17"写者也串行"），并与 check/judge 读树节点互斥；check/judge 彼此也串行（2026-10-29），model/notify 不碰树。runtime 不调度，也不在此加锁。workspace.changed_files 是 diff(tree_before, tree_after)，只有串行时才等于"这个节点改了什么"。
- check 或 judge 普通改树（tree_before≠tree_after，gitlink 非法产出除外）不改判：保留节点自己的 status/output，workspace.changed_files 照记，不回滚；回滚由 services 做（§17 check/judge 不是写者，2026-10-15 起；此前改判 failed、error.kind=boundary_violation 并丢掉 output，宿主拿不回 tests 的 pass）。
- ctx.loop 是 loop 定义；node_file 的绝对路径须由宿主按 loop 文件目录解析后传入，未解析的相对路径以 workspace 为基准。宿主先 await resolve_argv(ctx)，再做边界核对，将结果传给 NodeContext.resolved_argv；同一 ctx 未显式传值时也缓存首次解析的 argv/定义。load_node 可供宿主预检；读取失败转换为 ValueError（运行时 invalid_output），服务层普通节点加载失败通过 NodeContext.program_error 传首次错误快照，不重新读文件后跳过预检执行；不跳过 node_started/node_failed 与 infra/on_failure 路径；YAML 使用 PyYAML SafeLoader 子类，拒绝重复键和不安全对象标签。程序的 params_schema 与各节点的 output_schema 里的 $ref 用 kernel.types 的离线注册表解析（八份契约按 $id 与 "<名>.schema.json" 都认，与创建层 authoring/programs.py 同一份，没有远程取），解析不了按 invalid_output（2026-11-17 A-01；此前运行层用 jsonschema 默认注册表，仓库契约解析不了且会尝试远程取）。仅把 node_file 目录下实际存在的文件参数改成绝对路径。
- notify.message 和 model/judge.prompt 的模板展开值若不是字符串，标量用 str，对象/数组用紧凑 JSON；不修改 ctx.params，归一化后再脱敏并交插件。
- 默认 backend=dsh、provider=deepseek、model=deepseek-v4-flash（常量只在 models/deepseek.py）。默认时限（nodes/base.py 的 DEFAULT_TIMEOUT/OTHER_TIMEOUT，2026-10-15 long-runs）agent 4 小时、judge/check/program 1 小时（judge 的 API 与 CLI 同），其余节点 120 秒；program 和 check+script 的 node_file 默认使用自身 timeout，节点显式 timeout_seconds 与之取短者。idle_timeout_seconds 默认只给看输出的模型 CLI 子进程（watches_output：agent、带 backend 的 judge）：DEFAULT_IDLE=15 分钟且不超过有效 timeout；check、program、API 型 judge 默认等于有效 timeout（安静的单测、cargo 编译不当卡死），node_file 程序（program.py）同样等于有效 timeout，node_file 显式声明优先，其次节点级声明。没有"无限"：卡死由 idle 管，整轮总时长由 stop.budget 管。services/explain.py 存同一组数，tests/authoring/test_compile_long_runs.py 钉住一致。按非空白输出重置 idle（空行刷屏不算活跃）。
- 节点 env 名单里宿主没有的变量在启动前记 node_progress note 点名（只记名字不记值）。backend 上报的 usage 宽松解析：适配器累加前就丢弃 bool/字符串/null/负数/非有限数/超出 float 范围的超大整数并发 warning（进 note），累计不倒退，不抛异常；单值可用、但与已有累计相加后溢出（超大整数或无穷）的那一次同样丢弃并告警，先校验候选累计值再提交（2026-11-17 C-05，opencode 的 cost 累加同口径）；"可用的数"只有 support.usable_number 一个判定，add_usage、support.usage 与 claude/opencode 的 cost 都走它（2026-11-12 P1）；节点层再取整、cost 须带合法 currency，不合规只记 note 不否决节点，NaN 摘要不崩。agent/judge 的子进程原始 stdout/stderr 与 program 一样落节点产物目录（成功由 BackendResult 带、任何异常由属性带——RuntimeFailure 与适配器/回调里的其它异常都一样），非 RuntimeFailure 的 message 为类型加前 200 字；call.model 记后端报的实际模型（claude 取 init.model、codex 取 rollout 最后一个 turn_context.model、dsh 事件里没有模型名），没报（空串或没有这个属性）时保留已有值——流里 model 事件报过的，否则是参数里的 model，都没有为 ""（nodes/base.keep_reported_model，2026-11-12 P2）；流里的增量 model 事件也只有非空字符串才更新（2026-11-17 C-06）；事件日志仍只记 digest。agent 的 session_from 指向缺 session_id 的上游时报 BAD_SESSION 并点名节点与上游。
- 节点执行期间的 run_process 启动后原子写 node_dir/process.json（pid、pgid、session、UTC started_at，以及 node/attempt/round：显式 kwargs 优先，缺省按 kernel 布局 nodes/r<round>/<node>.<attempt>/ 从 node_dir 解析，解析不出的字段省略；runtime 只用 ctx.node_dir，不自拼路径）。await reclaim(node_dir) 返回 {"alive": bool, "killed": bool}，alive 是回收前 session 是否存在且身份吻合，killed 表示已执行 TERM/KILL 回收；缺文件/已退出均返回双 false，损坏记录或权限错误向上传播。防 PID 重用误杀：reclaim 先用 ps 核对 pgid 首进程实际启动时间，不晚于 process.json 的 started_at（同一进程）才回收，检测到首进程启动更晚时报 alive=False 不杀；首进程已退出则枚举该 session 的后代。等主进程退出用 proc.wait() 与 WAIT_TICK（20ms）竞速：主进程退出且管道全断即刻发现；后代持管道时 proc.wait() 在 3.12 上不完成，每拍看 returncode，主进程一退出就结束等待；总时限与 idle 每拍重算，触发不晚于期限后一拍（2026-11-18 X1）。正常退出、超时、取消、回调失败均枚举原 session 的成员（含 setpgid 后代）并发 SIGTERM，宽限 5 秒（RECLAIM_GRACE，每次现读）再 SIGKILL（唯一例外是 workspace 自己发起的 git：run_process(reap_on_exit=False) 正常退出时先等管道 EOF，2 秒内等到就不做会话枚举，等不到退回整会话回收；超时/idle/取消/回调失败/信号终止照旧；git_env 用 GIT_CONFIG_COUNT 关 gc.auto、maintenance.auto 与 core.fsmonitor，保证不留后台后代，2026-11-12 P4）；期间继续读管道。然后读取宽限 2 秒，仍无 EOF 就取消 reader、关闭读端。已有超时保留 timeout/idle_timeout；否则管道被迫关闭或负退出码记 killed；持管道时 error.message 为“后代进程持有管道，已强制回收”，指管道读端强制回收。setsid 后代可能逃出原 session，读端关闭保证调用返回，不声称杀死逃逸进程。
- dsh 路径用 PULSELOOP_DSH 或 shutil.which 查 PATH（覆盖变量指向不存在/目录/不可执行时 provider_error 点名变量与路径，三后端同）。argv `headless --json [--session-id <id>] -- <task>`：--session-id 必须在 -- 之前，否则 commander 把它拼进任务正文并静默新开会话（真 dsh 帮助核验）。>64KB 任务 `-- -` 走 stdin（dsh 帮助：`-` 读 stdin）。系统要求前置进 task。已核验的 CLI（0.2.0-rc.2 `dsh headless --help` 只有 --json/--session-id）没有 model/system 开关：指定 model 时先跑 `dsh --profile headless --dump-config`，在组合配置树里取 id=agent-default-model 的 config.model（!!js 标签当字符串读），相等才放行并把它记作实际模型，不等或读不出都 backend_error，message 写"loop 要求 X，本机 dsh 配置是 Y"并给改法（在本机重新编译或改 dsh 配置）；不传 model 不核对。DUMP_CONFIG 与纯函数 parse_configured_model 也给 interfaces 组目录用（catalog 里 dsh 的模型取本机配置，编译填进去的就是会跑的模型）。fixture 是离线协议回放，不代表真实模型请求。step_end usage 累加；session_id 用 progress.session_id。
- codex（0.162.1 / 0.177.3 核验）：新会话 `exec --json <隔离> -C 目录 --skip-git-repo-check -s sandbox -c approval_policy="never"`，续接一律 `exec fork --json <隔离> -c approval_policy -c sandbox_mode=... <session_id> -- <task>`（fork 无 -C/-s，cwd 由进程承担；兄弟节点与重试各自 fork，真跑核验 fork 返回新 thread_id）。底层 fast 开关 `PULSELOOP_CODEX_FAST`（2026-12-12，节点 env 优先于宿主环境，默认关；设 `1`/`true`/`yes`/`on`/`fast`/`priority` 时新会话与 fork 均加 `--enable fast_mode --disable ultrafast_mode -c service_tier="fast"`，严禁 `ultrafast`——传 `ultrafast` 或非法值在启动前报 `backend_error`，收尾亦读 rollout 的 `thread_settings_applied.service_tier`，实报 `ultrafast` 拒收、开启 fast 却回落标准档位时告警）。隔离 = `--ignore-user-config --ignore-rules --disable plugins --disable apps -c skills.include_instructions=false`：`-c mcp_servers={}` 只做表合并、清不掉已配服务，忽略 config.toml + 关 plugins/apps 三者合用 MCP 才为 0；--ignore-rules 不加载 ~/.codex/rules 的 execpolicy（交互会话攒下的 allow 会让命令跑到沙箱外）；skills.include_instructions=false 后开发者消息写"Host skills are not listed automatically"（真跑核验），但显式点名的 skill 仍可解析，codex 没有完全禁用 skills 的开关。auth 仍走 CODEX_HOME，用户 config.toml 的 model/effort 等不再生效，模型取内置默认（真跑 gpt-6.1-sol），要指定走节点 model。network：boundary.network=true 且非只读时加 `-c sandbox_workspace_write.network_access=true`（workspace-write 默认不联网）。事件取 thread.started 的 thread_id 作 session、item.completed 的 agent_message 作总结（text 为 null 当空）；turn.completed.usage 是 thread 累计，新会话即本次，fork 时读 $CODEX_HOME/sessions/*/*/*/rollout-*-<id>.jsonl，按最后一个 turn_context 之后 token_count 的 total 差扣出本次（真跑：stdout 累计 46092、本次 15598），找不到 rollout 照记累计并告警；total_tokens = input（已含缓存）+ output。claude（2.1.293 核验）：`-p --output-format stream-json --verbose --permission-mode acceptEdits <隔离>`，隔离 = `--strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --setting-sources project`，子进程环境加 CLAUDE_CODE_DISABLE_AUTO_MEMORY=1、剥掉 CLAUDECODE；续接 `--resume <id> --fork-session`；只读 `--tools Read,Glob,Grep` 收窄工具集并 `--disallowedTools Write,Edit,NotebookEdit,Bash`（--allowedTools 只预先放行、不收窄，已弃用；只读不放行任何东西）；非只读（agent）加 `--allowedTools Bash`：-p 下 acceptEdits 只自动批准改文件，Bash 不预先放行就被拒，agent 跑不了测试（2026-10-15 long-runs；--allowedTools 只预先放行、不收窄工具集，只放 Bash，WebFetch/WebSearch 不放）；boundary.network=false 时 --disallowedTools 加 WebFetch,WebSearch；>64KB 任务不给位置参数、从 stdin 读。system 走 --append-system-prompt；result 事件的 result 作总结并整行（去 usage）进 backend.jsonl，is_error 时 message 带 result 前 300 字；usage 映射 token，total_tokens = input+output+cache_read+cache_write（与 codex 同口径）；total_cost_usd 是会话累计（真跑 fork 续接也累计），续接时扣掉本进程记下的上游累计，没有记录（跨进程 resume）照记累计并告警。两者 session 都归一成 {"type":"session"} 事件进 progress。
- opencode（2.0.16 核验）：argv `run --standalone --format json --auto --agent <a> [-m provider/model] [--session <id> --fork] --`。--standalone 起私有子服务器（不加时连后台常驻服务，环境与配置是那份服务启动时的，节点 env 和 cwd 都不生效）。任务一律走 stdin、`--` 后不跟位置参数：opencode 把含空格的位置参数加引号并转义内部引号再拼成正文（源码 be()），stdin 才原样；`--` 后跟 "-n" 也当正文（真命令核验）。system 前置进任务（run 没有 system 开关）。隔离：HOME=PULSELOOP_OPENCODE_HOME 或 <HOME>/.pulseloop/opencode（会话库在这里，跨进程 session_from 续得上），用户的 ~/.config/opencode、auth.json、插件、MCP、~/.claude 与 ~/.agents 下的 skills 一并不读；OPENCODE_DISABLE_PROJECT_CONFIG=1 关工作区 opencode.json/.opencode；OPENCODE_DISABLE_AUTOUPDATE=1；子进程环境先摘掉 OPENCODE_*/XDG_*（XDG_CONFIG_HOME 等会把目录指回用户那份），PWD=cwd（opencode 先认 PWD 再认 cwd）。代价：agent 的 shell 工具看到的 HOME 也是隔离目录（~/.gitconfig、~/.npm 等不可见）。凭据只走节点 env：model 的 provider 为 deepseek 时缺 DEEPSEEK_API_KEY 启动前 provider_error 点名；model 不是 provider/model 形状 backend_error。权限：OPENCODE_CONFIG_CONTENT 注入 pulseloop-read（`*` deny 后放行 read/grep/glob）与 pulseloop-write（external_directory 全拒、再放回隔离数据目录与 $TMPDIR/opencode；question、subagent 拒；network=false 时 webfetch/websearch 拒）；规则取最后一条匹配（源码 findLast），整类 deny 的工具不进工具表（真跑：只读 agent 输入 1319 token，写 agent 5415）。--auto 只批准未被显式拒绝的请求（读 .env 等内置 ask）；不加 --auto 时 run 遇到 ask 会拒绝并中断会话、却以 0 退出。事件：每行带 sessionID，取第一条作 session；text 取最后一个 step 的各段文本按换行拼接（空段跳过），拼接后去掉空白为空就是没有回答（裁定 7，2026-11-17 C-04）。error 事件按三件事定结果（2026-11-17 C-03/C-11）：没有回答时任何 error 都失败，按最后一个 error 分类（额度/限流 quota_exhausted、认证与未登录路由 provider_error、其余 backend_error）；有回答且最后一个 error 出现在回答文本之后、并被判为额度/限流（专用类型 provider.quota/provider.rate-limit，或类型缺失/unknown 但文字明确、或 429 加额度说法，与 _failure 共用 _is_quota 一个判定）时，半成品按 quota_exhausted 失败；其余情形（error 先出、随后真正恢复并给出完整回答，或文字后的 error 不是额度/限流）只告警，结果成功。超时与 idle 超时先于这些判定按超时报。run 的 JSON 流在会话转空闲后丢弃 step_finish（真跑只出 step_start/text），所以收尾跑 `session export --standalone <id>`：取最后一条 user 消息之后的 assistant 消息累加 tokens（input 不含缓存，reasoning 并入 output，total=input+output+cache_read+cache_write，与 claude 同口径）与 cost（USD）、实际模型 providerID/id；这些消息的 agent 不是指定的那个、或会话结局不是 succeeded 都 backend_error；export 读不到只告警、用量与实际模型缺省。
- progress 每新增 100 行或 1 秒聚合，结束时刷尾；lines/bytes 是本次尝试的累计输出行数与 UTF-8 日志字节数，不清零。usage/session_id 变化时先 flush 待发行数，再发对应 payload；不再生成 note。宿主可通过 on_progress 实时持久化，结束返回同序完整列表。
- DeepSeek HTTP 使用可取消的 httpx.AsyncClient，采用节点 timeout，不开线程、不自动重试、不跟随重定向。PULSELOOP_DEEPSEEK_BASE_URL 可配置（HTTPS 或本地 HTTP）；PULSELOOP_DEEPSEEK_PRICING 为 JSON：input/output/cache_read 每百万 token 单价及 currency。不配置就不估 cost；配了单价但响应完全没有可计价用量（input/output/cache_read 一个都没有）时不写 cost 与 currency，告警"费用未知"，未知不等于零（2026-11-17 C-07）。key 必须由 env_allow 放行（未传时沿用 params.env）。BASE_URL 与 PRICING 在请求前验证；坏配置 provider_error 并点名变量，不发 HTTP。价格是有限非负数、currency 为三位大写；usage 先按公共规则规范化，非对象为空，非数值及超出有限浮点范围的整数逐字段丢弃并通过 ModelResult.warnings → node_progress.note 告警，再计价；异常遥测不否决合法回答。HTTP 402/429 为 quota_exhausted，Retry-After（秒数或 HTTP 日期）能解析才记录 retry_after_seconds/reset_at；其它 HTTP 错误为 provider_error。响应非 JSON 或 choices/message/content 结构不符统一 invalid_output，不暴露裸 Python 异常名。
- OpenAI HTTP（2026-11-20，models/openai.py）与 DeepSeek 同一套宿主约束（可取消 httpx、节点 timeout、不重试、不跟随重定向、trust_env=false、key 由 env_allow 放行，基址 PULSELOOP_OPENAI_BASE_URL 在请求前验证），请求形状不同：POST <base>/responses，input 为 developer（system、"JSON"字样与 output_schema）加 user 两条，text.format=json_object，store=false；不发 temperature/top_p/reasoning/max_output_tokens，节点 temperature 不是 1 时请求前 provider_error。回答取 output[] 中 message 的 output_text 拼接；status=incomplete 为 invalid_output，其它非 completed 为 provider_error，refusal 与无 output_text 为 invalid_output。usage 记 input/output/total，cached_tokens→cache_read_tokens，不估 cost。HTTP 402/429 为 quota_exhausted（Retry-After 同 DeepSeek，两家共用 models/http.py），其它为 provider_error；错误消息只带状态码与标识符形状的 error.code/type，不带 error.message（401 会回显部分密钥）。依据见 docs/decisions/2026-11-20-openai-provider.md。
- OpenAI 可选能力（2026-11-21）：effort 写了才发 reasoning.effort（low/medium/high/max 原值，不写接口缺省 medium）；web_search 写了才加 tools=[{"type":"web_search"}]、include=["web_search_call.action.sources"]、可选 max_tool_calls，并把 text.format 换成 json_schema（name=output、strict=false、节点 schema 根上补 type=object）——实测 json_object 与网页搜索同用 HTTP 400。都不写时请求体逐字节不变。痕迹由 ModelResult.call / RuntimeFailure.call 交给 nodes/model.py，脱敏后并入 result.call.web_search（actions、cited、calls、requests、max_calls）；任一 web_search_call 的 status=failed 为 provider_error。错误消息另带标识符形状的 error.param。节点：provider 没在 complete 与 META 上声明却写了 effort/web_search，请求前 provider_error。
- tests 的 args.command（字符串用 shlex 拆分，无 shell）或 args.argv；script 的 args.argv/node_file；AIG 用 python -m agent_impact_graph.cli，默认 validate-map；args.check 的 scope/layer/pre_impact 分别映射 run --intent scope-guard/layer-guard/pre-impact，带 --repo-root、node_dir/aig 输出目录及 --working-tree；未知值为 provider_error。args.check 与 args.cli_args/args.argv 互斥，未传 check 时仍可用后两者。META 声明相同枚举。AIG pass/warn/block 转 pass/warn/fail，原报告留 data，不执行建议命令；JSON 报告 stdout 严格 UTF-8，非法字节为 invalid_output（与 program 同口径 R18，2026-11-12 P7）。PULSELOOP_AIG_ROOT 覆盖默认项目目录；PYTHONPATH 不再隐式注入，需要时由宿主设置并经 env_allow 放行。
- tree_hash 使用独立 index 包含未跟踪、非忽略文件，不改原 index。被 .gitignore 忽略且未跟踪的文件不进 diff，边界检查看不见；forbid_paths 若匹配的文件被 ignore，约束形同虚设。已跟踪文件仍进 diff。Python 缓存不算改动（2026-10-19 §17）：add -A 之后把匹配 CACHE_GLOBS 且未跟踪的条目从 index 摘掉（先查匹配，没有匹配就不列基线树，2026-11-18 X2）（不能用 :(exclude) pathspec——它对已跟踪文件的修改同样生效，会把已提交 .pyc 的修改藏起来）；已提交的 .pyc 被修改仍算改动。commit 与 publish 的 _working_tree 走同一排除，候选提交不含缓存；发布预检的"目标工作树干净"对未跟踪缓存同样放行（status --porcelain -uall 过滤 ?? 缓存条目），已跟踪修改照旧算脏。不写 .git/info/exclude（与用户主仓库共享）。
- workspace 自己发起的 git 非零退出报 provider_error（基础设施故障，节点原地重跑耗 infra_retries，不回 retry.from；program 节点自己的命令非零退出仍是 exit_code，2026-11-12 P3）。revert_files 已删除（生产无调用，按路径撤回由 services 自己实现，2026-11-12 P6）。commit 无改动返回 HEAD，不建分支；有改动只在当前同名分支提交，或从 detached HEAD 创建支线，不切走已有分支。给了 parent（services 接纳时总给本轮 base_commit）则不走 git commit：commit-tree 出 (当前 tree_hash, 唯一父 parent) 的提交；目标分支正被另一个工作树检出时拒绝（provider_error，不动别人的 HEAD、index、工作树，2026-11-17 C-01）；update-ref 带预期旧值（分支原来不存在时以空旧值要求仍不存在），symbolic-ref HEAD 到该分支、reset --mixed 对齐 index，最后核验 HEAD 与工作树树身份；update-ref 之后任何一步失败（如 index.lock）都把 HEAD（原符号引用或 detached 提交）与分支引用放回调用前再抛 provider_error，index 与工作树文件不碰，移走锁后可直接重试（2026-11-17 C-02）。commit 使用 --no-verify，返回前核验实际 commit 的 tree 等于提交前 tree_hash；不一致抛 RuntimeFailure，保留现场。publish 检查目标工作树时以实际发布树为准。检出路径由 worktree_for_branch 查得。快进用 merge-base 核验后取接纳提交；非快进用 git merge-tree --write-tree 求合并树（冲突抛 PublishError），再用 commit-tree 构造双父合并提交。求出实际发布树后、更新目标引用前，检查已检出的目标工作树是否干净，并按该发布树检查 ignored/untracked 路径的文件或目录覆盖，冲突抛 PublishError（按路径及其上级目录建集合，线性，2026-11-12 P5）。两条路径均以 update-ref 比较预期旧值（CAS）更新目标引用。若目标已检出，CAS 后核对 HEAD、index 与工作树并复核目标引用；只有 index 与工作树均在预期旧树且通过覆盖检查时，才用无钩子的 read-tree -m -u 同步，再核对 index 与工作树。publish 返回 {"commit", "previous", "tree"}。
- StdoutChannel(sink=...) 接收宿主文本 sink（write/flush），默认 sys.stderr（打印到终端，不占 CLI/MCP 协议 stdout）；write/flush 在 executor 中运行，背压时事件循环与节点超时仍可推进；取消等待不代表撤回已写字节或终止正在写的线程，sink 生命周期由宿主管理。产物目录由调用方提供，必须在工作树外，避免污染树差异。

## 执行者货架（2026-10-15）
各 CLI 后端能做什么。"能只读"指适配器能把工具/沙箱收窄到只读（judge 一律用）；不能的靠公共入口的改树检查兜底。
凭据都由宿主或节点 env 放行进子进程，适配器不读不存。
额度探测（可选方法 quota_status，2026-10-19 usage-probe）：只有 commandcode 实现（交互 /usage 本地浮层，做法与限制见下文）；其余后端没有已核验的免调用查额度办法。

| 后端 | 能跑命令 | 能只读 | 能续接 | 能选模型 | 推理强度 | 凭据变量 | 隔离方式 | 返回思考字段 |
|---|---|---|---|---|---|---|---|---|
| claude | 是（agent 预先放行 Bash） | 是（--tools Read,Glob,Grep） | 是（--resume --fork-session） | 是（--model） | low/medium/high/max（--effort） | 无变量：claude 登录态，按 HOME/USER（或 CLAUDE_CONFIG_DIR）查 | 空 --mcp-config、关斜杠命令、settings 只读 project、关 auto-memory | 否（不处理） |
| codex | 是（workspace-write 沙箱） | 是（sandbox read-only） | 是（exec fork） | 是（-m） | low/medium/high/max（-c model_reasoning_effort） | 无变量：CODEX_HOME（缺省 ~/.codex）的登录 | --ignore-user-config --ignore-rules、关 plugins/apps、不注入 skills | 否（不处理） |
| dsh | 是 | 否 | 是（--session-id，续在原会话上） | 否（只核对本机配置的模型） | 不支持 | DEEPSEEK_API_KEY（节点 env 放行） | 无 | 输出里有 thinking 事件；不在本批范围，未落产物 |
| opencode | 是（bash） | 是（pulseloop-read：read/grep/glob） | 是（--session --fork） | 是（-m provider/model） | 按模型的变体 #档（MODEL_VARIANTS：deepseek-v4.1-flash-free 为 low/high/max；表里没有的模型交给 opencode 裁决） | 按 provider：deepseek 认 DEEPSEEK_API_KEY；`opencode/…-free`（Zen 免费）隔离目录不登录即可；`opencode-go/…` 与付费 Zen 要在隔离目录登录（`HOME=~/.pulseloop/opencode opencode auth login --standalone`，Go 用 Console 新建的 API key） | 换 HOME、摘 OPENCODE_*/XDG_*、关项目配置、注入两个 agent 的权限 | 是（export 的 reasoning 块→reasoning.txt） |
| kimi | 是（Bash） | 是（pulseloop-read：Read/Grep/Glob） | 是（kimi fork + --session，同一工作目录） | 是（-m 配置里的别名） | low/high/max（KIMI_MODEL_THINKING_EFFORT 环境变量） | 隔离目录里 `kimi login` 的 OAuth，或 KIMI_MODEL_NAME + KIMI_MODEL_API_KEY | 换 HOME、摘 KIMI_CODE_HOME/KIMI_SHARE_DIR/XDG_*、空 --skills-dir、agent 文件收窄工具 | 是（wire 的 think 块→reasoning.txt） |
| commandcode | 是（shell_command，须 --yolo） | 是（不加 --yolo：内置闸门只拦写/shell 五个工具，其余全靠 --mod 白名单一层，只留读类工具） | 是（--resume --fork-session，同一工作目录；可只读续接） | 是（-m） | low/high/max（经隔离 config.json 种入；v4.1-flash 无 medium） | 隔离目录里 `HOME=<目录> command-code login`，或节点 env 放行 COMMAND_CODE_API_KEY | 换 HOME、config 关 taste/遥测、摘 COMMANDCODE_*/CMD_*、--no-skills、--mod 白名单、拒跑带项目 MCP/mod 的工作区 | 是（message_end 的 thinking 块→reasoning.txt）。**真跑状态：shared 模式（用户真实家目录）真跑；隔离模式 2026-10-18 真跑核验（effort=high 写 agent、只读 judge、工作区预检）** |
| agy | 是（--mode accept-edits --dangerously-skip-permissions 自动批准全部工具） | 是（不给自动批准：无头模式把要授权的工具自动拒绝，另加 --sandbox 限制终端命令） | 是（--conversation，续在原会话上、不分叉） | 是（--model，档位写在型号名里） | 按型号：gemini-4-neon-high/medium/low 只认同名一档（--effort 同档），xhigh 不能写，没有 max | 无变量：agy 自己的登录态（终端运行 agy 登录；凭据在 ~/.gemini/，适配器不读） | 剥 ANTIGRAVITY_*、--disable-slash-commands；用户 settings、MCP、插件照常加载 | 否（流里只有 thinking_tokens 计数）。**真跑状态：2026-12-04 gemini-4-neon-low 三次（写入并跑命令、只读被拒、续接），其余三档未真跑** |
| devin | 是（--permission-mode dangerous，禁 mcp__*） | 是（--permission-mode auto + config deny edit/exec/Write/Fetch/mcp__* + 导出轨迹事后审计；不传 --sandbox） | 是（-r，续在原会话上、不分叉） | 是（--model，登记八个家族 slug，默认免费 swe-2.1） | 四档拼家族后缀 -low/-medium/-high/-max（gemini-4-carbon/neon 无 max），收尾核对实报模型 | 无变量：devin 自己的登录态（终端 `devin auth login`；凭据在 ~/.local/share/devin/，适配器不读） | XDG_CONFIG_HOME 一次性空目录（空 mcp_config.json + --config 关 9 项外部导入与子智能体）、剥 DEVIN_*/ANTIGRAVITY_*、拒跑带项目 .devin 配置的工作区 | 是（export 当前轮 agent 步的 reasoning_content→reasoning.txt）。**真跑状态：2026-12-10 swe-2.1 / swe-2-1-low 核验家族解析、写入跑命令、只读拒绝、续接与 XDG 隔离** |
| codex-cloud | 是（远程 Linux 容器内 require_escalated 由 auto_review 自动放行，经一次性 `pl-codex-cloud/*` 分支双向快照桥接） | 是（只推送快照供云端只读检出审查，宿主不拉回任何改动） | 是（`exec resume --cloud`，续在原云端容器线程上；不支持 fork） | 是（`-m`，五个家族 slug，默认 gpt-6.3-astra） | 不支持（`--cloud` 拒本地 model_reasoning_effort，由云端环境托管） | 无变量：codex 自己的 ChatGPT 订阅登录态（`codex login`，零 `~/.codex/` 读写）；须 GitHub `origin` 远端与 `boundary.network=true` | `--ignore-user-config`、本地工作树不移 HEAD 物化并拒 gitlink、finally 删远端临时分支、断流自动重连 | 否。**真跑状态：2026-12-11 gpt-6.3-astra / gpt-6-luna 核验容器环境、提权写入、续接、GitHub 推送与断流重连** |
| agy-cloud | 是（远程 Linux 容器 `--remote-agent --mode auto --dangerously-skip-permissions`，经一次性 `pl-agy-cloud/*` 分支双向快照桥接） | 是（只推送快照供云端只读检出审查，宿主不拉回任何改动） | 是（`--remote-agent --conversation <id>`，续在原云端会话上；不支持 fork） | 是（`--model`，四个 gemini-4-neon 档位型号，默认 gemini-4-neon-high） | 同 agy：带档位后缀的型号只认同名一档，xhigh 不可写 effort，无 max | 无变量：agy 自己的账号登录态与云端 `gh`（`GH_TOKEN`）认证（零 `~/.gemini/` 读写）；可选 `PULSELOOP_AGY_CLOUD_PROJECT`；须 GitHub `origin` 远端与 `boundary.network=true` | 剥 `ANTIGRAVITY_*`、独立会话 PTY+VT100、本地工作树不移 HEAD 物化并拒 gitlink、finally 删远端临时分支 | 否（无 token 用量，仅记秒数）。**真跑状态：2026-12-17 agy 1.6.0 gemini-4-neon-low 核验云端容器环境、gh 认证、续接与 VT100 结构化 JSON 提取** |

### 推理强度（2026-10-15 effort）
loop 的 agent/judge 节点 params.effort 只有 low/medium/high/max 四档（设计稿 with.effort 编译来，没写就不传、由后端默认）。
节点层 call_backend 只在写了 effort 时传；backend 的 run 没有 effort 关键字就报 backend_error"<类名> 不支持 effort"，不静默丢掉。

| 四档 | codex（0.162.1） | claude（2.1.293） | opencode（2.0.16，deepseek/deepseek-flash） | kimi（2.1.1） | dsh |
|---|---|---|---|---|---|
| low | `-c model_reasoning_effort="low"` | `--effort low` | `-m deepseek/deepseek-flash#low` | KIMI_MODEL_THINKING_EFFORT=low | backend_error |
| medium | `"medium"` | `--effort medium` | backend_error（变体没有 medium） | backend_error（kimi 模型没有 medium，provider 400） | backend_error |
| high | `"high"` | `--effort high` | `#high` | KIMI_MODEL_THINKING_EFFORT=high | backend_error |
| max | `"max"` | `--effort max` | `#max` | KIMI_MODEL_THINKING_EFFORT=max | backend_error |

- codex：可选值以它自己的报错为准："Supported values are: 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', and 'max'"
  （`-c model_reasoning_effort=bogus` 一次，在请求阶段 400 拒绝）；四档同名直传，none/minimal/xhigh 不用。新会话与 exec fork 都走 -c。
- claude：`claude --help` 的 `--effort <level>`（low, medium, high, xhigh, max）；四档同名直传，xhigh 不用。
- opencode：没有强度开关，`run --help` 的 `-m provider/model#variant`；DeepSeek V4.1 Flash 在 models.dev 的
  reasoning_options 是 toggle 与 effort[low, high, max]，变体名即档名。没写 model 的 effort 报 backend_error。
  变体名写错 opencode 照跑默认变体，所以收尾核对 export 里本回合 assistant 的 model.variant，不是要的那档就否决。
- kimi（2.1.1 真跑核验）：--help 与 agent 文件 frontmatter 都没有强度开关；KIMI_MODEL_THINKING_EFFORT 环境变量映射到全局
  thinking.forcedEffort，对 trait 驱动的 provider（login 的 kimi 类型也是）强制本进程所有请求——不只是在
  KIMI_MODEL_NAME 凭据路径生效。适配器把 low/high/max 写进子进程环境，收尾核对 wire 本回合 llm.request 的
  thinkingEffort（profile.bind 里仍是会话默认，不以它为准），不是要的档就否决；medium 被 provider 400 拒绝
  （support_efforts 只有 low/high/max），适配器提前 backend_error。dsh：headless 只有 --json/--session-id，不支持。
- commandcode（1.84.0 源码 + 真跑核验）：`--effort` 走 applyEffortSetting → setReasoningEffort，**持久写** config.json 的 reasoningEffort[模型]，
  不是会话级；用户真实家目录跑一次就会改用户配置，隔离目录跑则漏给后面没写 effort 的节点。所以适配器不传 --effort，改在隔离 config.json 里种入
  reasoningEffort[模型]=档（没写 effort 就删该条目），配置锁持有到 CLI 报 run_start，收尾核对 model_request_end.effort 全是要的档，否则否决。同模型的重叠调用共享一份起点与恢复权（2026-11-17 C-08）：<隔离 HOME>/pulseloop/effort-holders.json 按模型记调用前的条目、最后种下的值与持有者（nonce、pid），与 config.json 同在 config.lock 下读写；第一个持有者记起点，后来者只登记，最后一个持有者离开时才恢复起点（原来没有就删条目，原来没有 reasoningEffort 段且已空就删段），条目已被外部改成别的值就不动；持有者进程已退出的记录不算数，起点沿用旧记录（崩溃自愈）。
  可选档取模型目录 cache：deepseek/deepseek-v4.1-flash 是 off/low/high/max，无 medium，适配器提前 backend_error；用户真实家目录（核验模式）不支持 effort。
  真跑里 reasoningEffort 缺省时事件的 effort 是 "low"。**effort 已于 2026-10-18 隔离目录真跑核验**（effort=high 写 agent：model_request_end.effort 全为 high，隔离 config 的强度条目跑后恢复；low/max 未单独真跑；证据记录见 docs/history/runtime.md 同日条目）。
- agy（1.5.24，2026-12-04）：档位是型号名的后缀（gemini-4-neon-low/medium/high/xhigh），`--effort` 选同一型号的档位变体。同档照常（真跑 low+low），
  不同档 agy 启动即拒（`--model %s conflicts with --effort=%s`），所以适配器在启动前按型号核对：带四档后缀的只认同名那档，xhigh 什么都不能写，
  没写型号时三档都放给 agy 选；max 一律 backend_error。catalog 用 MODEL_EFFORTS["agy"] 逐型号登记，与 AgyBackend.efforts 一致（tests/authoring/test_agy_catalog.py 核对）。
- devin（3000.14.30821，2026-12-10）：CLI 没有 `--effort` 开关，`devin models` 为各家族提供 `<家族句点换连字符>-<档位>` 型号；写 effort 时适配器拼成具体档位型号并在收尾核对 export 的实报生成模型，gemini-4-carbon 与 gemini-4-neon 无 max（MODEL_EFFORTS["devin"] 与 DevinBackend.efforts 同步登记）。
- 档位表的数据在 authoring catalog.BACKEND_EFFORTS（编译据它报 EFFORT_UNSUPPORTED）；运行层各适配器自己再核一遍，两边改要一起改。

## 已发现的契约缺口与限制
- claude：--setting-sources project 后真跑 init 的 agents 只剩内置（用户 ~/.claude/agents 的 bug-analyzer 等消失）、memory_paths 缺省、instructions 附件只有工作区已提交的 CLAUDE.md（主检出 CLAUDE.local.md 不再进）；但 debug 日志的 settings 监视列表仍列 ~/.claude/settings.json 与两处 settings.local.json（只是监视，内容不加载；未做钩子级核验）。没有单独关内置 agents（Explore/Plan 等）的开关，内置工具里的 Task 仍可用（只读模式除外）。会话仍落 ~/.claude/projects（--no-session-persistence 与 session_from 冲突）。--bare 能全关但不读 OAuth/钥匙串，不可用。
- claude 的 cost 增量账本只在本进程内：宿主崩溃后 resume，续接节点的 cost 是会话累计（有 warning note）。
- codex 不读 rollout 就拿不到实际模型与 fork 增量；CODEX_HOME 布局变了会退回累计值并告警。
- opencode 不支持网络沙箱与文件沙箱：network=false 只拒 webfetch/websearch 两个工具，写 agent 的 bash 照样能联网、能写工作区外（external_directory 只拦它能解析出的路径），靠运行层的改树检查与边界兜底；只读 agent 没有 bash/edit，靠工具表收窄。项目级 AGENTS.md 指令是否随 OPENCODE_DISABLE_PROJECT_CONFIG 一起关掉未核验。隔离 HOME 首次运行会联网拉 models.dev 模型清单（没设 OPENCODE_DISABLE_MODELS_FETCH）。
- kimi 不支持网络沙箱与文件沙箱：network=false 只是写 agent 的工具表去掉 WebSearch/FetchURL，Bash 照样能联网、能写工作区外，
  靠事后的改树检查与边界兜底。kimi 不支持 stdin 任务：只能 --prompt，超过 512KB 拒绝（ARG_MAX 约 1MB，且任务在 ps 里可见）。
  kimi 不支持续接时换工具集：--agent-file 不能与 --session 同用，续接沿用上游创建时的 agent，只读续接直接拒绝。
  kimi 不支持 system 开关（新会话可写进 agent 文件，续接不行），统一前置进任务。kimi 不支持关项目级 AGENTS.md：工作区的 AGENTS.md 照读；
  项目 .mcp.json 只靠隔离目录里没有文件夹信任记录挡住（未真跑核验）。kimi -p 的 stream-json 不带用量与思考（源码里 writeThinkingDelta 为空），
  wire 找不到就只告警、用量缺省。隔离目录首次运行会生成 device_id、区域标记与原生资源缓存。
- kimi 已做真调用核验（2026-10-16，隔离目录 OAuth login，kimi-code/k3，证据 /tmp/kimi-verify-evidence）：stream-json 行形、
  会话目录布局（sessions/<工作区>/<id>/agents/main/wire.jsonl）、profile.bind（带 activeToolNames/thinkingEffort）、
  usage.record（usageScope=turn）、think 块（reasoningKey=reasoning_content）、turn.ended reason=completed、fork 输出
  "Forked to <新id>" 全部与适配器假设一致；只读 agent 真收窄（Write 被拒，工具表只 Read/Grep/Glob）；fork 出的新会话
  wire 带上游记录与绑定，续接用量只算本次。kimi.jsonl 已换成真跑录下的行。新会话找不到绑定记录按"没用上"否决；
  续接时有记录才核对（必须是 pulseloop-write/-offline），没有不否决。走 KIMI_MODEL_NAME/KIMI_MODEL_API_KEY 凭据时 kimi 用环境里那个模型，
  它的别名与 loop 写的 -m 怎么对应未核验，先当作只支持 login 路径的别名（kimi-code/k3）。
- dsh 的模型核对只在本机配置与 loop 写的一致时放行：loop 换到 dsh 配置不同的机器会明确失败，要在那台机器重新编译。
- NodeContext 没有 loop 文件目录、宿主默认配置或同节点续接 session 字段；宿主需显式传绝对 node_file、params 及 session_from 对应的 inputs。
- 子 loop 复用待实现，loop 节点与 feishu 通道占位已删除，不进入可创建目录。iteration 用户程序的调度和返回校验由宿主负责。
- 真实 dsh 与真实 DeepSeek 请求未验证。git tree schema 固定 40 位，仅支持 SHA-1 仓库。
- StreamReader 关闭读端依赖 CPython 3.12/3.13 私有 _transport，缺失显式抛错；升级解释器需重新验证。setsid 逃逸进程不保证被杀死，保证有界关闭读端。
- 脱敏（2026-10-29 R3，复审两轮后）只认 JSON 合法写法：被截成半截的秘密（输出在秘密中间断掉）、base64/URL 等非 JSON 编码、拆在两个 JSON 字符串里拼起来的秘密认不出。能解析的 JSON 按结构一层层拆，嵌套层数只受 256 层递归上限限制，超限的交回兜底；
  解析不了的文本完整扫 8 层视图，到上限还有可解的转义（无法确认）就整段换成带摘要的省略说明——没有秘密的深层转义文本也会被省略（有意的 fail-closed）。超长单行的定位分窗漏掉的由整行复验兜住（整行省略）。改过的 JSON 行会重新序列化（字段与值不变，写法尽量沿用原行，重复的键只留最后一个），不再逐字节原样。多行秘密按段认，短于 8 字符的段不脱敏；短于 8 字符的值与基线变量照旧不脱敏。取消时原始流靠异常属性带回（R5），宿主被 SIGKILL 或取消落在子进程起来之前时没有可落的流。
- 数字型秘密（2026-10-29 R3 复审第三轮）：只认全由数字写法字符（0-9 . e E + - 与 NaN/Infinity 的字母）组成、≥8 字符的秘密；数字按落进日志的写法做子串匹配，所以"写法里含秘密的更长数字"也会被换掉（把秘密嵌在大数里同样是泄漏）。换成摘要后类型由数字变为字符串：没有声明契约的输出照常成功并提示，声明了整数等契约的明确invalid_output（按基础设施失败原地重跑一次后仍失败），下游拿到的是摘要字符串。progress 的行数/字节是本机算的、不来自秘密，不按秘密换；后端上报的用量命中的项整项丢掉。摘要是 sha256：数字 PIN 这类低熵秘密可以从摘要暴力反推，这是"日志只记 digest"既有设计的限制，不在本线改。
- /usage 探测回车前的复核（2026-10-29 R6）沿用启动画面那份宽口径词表，看的是从启动起的整屏文本：真实 1.84.0 打完 /usage 后若弹出的斜杠命令面板文字里
  带 login/trust/update/upgrade，探测会 fail-closed 成 ok:false。本线按约束没有做真实 /usage 核对，下次真实核对时要确认这一点，误拦再收窄。
- reclaim 的身份核对用 ps lstart，分辨率 1 秒：同一秒内死亡并被重用的 pgid 无法区分；首进程已退出时不能再核对其时间，仍按记录的 session 枚举并回收成员。
- commandcode 不支持网络沙箱与文件沙箱：network=false 只是写 agent 的白名单去掉 web_fetch/web_search，shell_command 照样能联网、能写工作区外，
  靠事后的改树检查与边界兜底。不支持关项目级 AGENTS.md；工作区带 .mcp.json、.commandcode/mods、.commandcode/mcp.json、带 mods/hooks/mcp 等键的 settings 时 commandcode 拒跑（provider_error 点名文件，
  每次调用都查）：项目 MCP server（print 模式还等 mcp.ready）与项目 mod（--yolo 时加载）在 CLI 启动时就会执行代码，源码里没有关闭开关。
  内置闸门只拦五个工具，agent/run_command/powershell/activate_skill/web_*/MCP 都不拦，白名单是唯一一层，所以用握手 + 工具审计兜它的 fail-open：run_start 时 ready 文件在场才算握手确认；确认前出现模型请求、tool_queued 或执行类工具事件立刻终止，成功的 result 行没经过握手确认一律 backend_error（缺 result 行仍先按 invalid_output 报，2026-11-17 R64 疑点核实）。版本身份取 --version 输出里最后一个完整 semver 记号（含 -预发行 与 +构建 后缀），1.84.0-beta.1、1.84.0+build.5 不是已核验的 1.84.0，四段号与 v 前缀认不出按读不到版本号报；放行未核验版本要把完整版本串写进 PULSELOOP_COMMANDCODE_ALLOW_VERSION。没有 cost 字段（订阅 credits 不在事件里），只有 token；
  inputTokens 含缓存读（真跑：第二轮 13720 里 13568 缓存读），适配器减掉后与其他后端同口径。会话按工作目录分库，不能跨工作目录续接。
  -p 的 --fork-session 失败只警告、续写原会话、退出码 0，适配器靠启动前核对 + 会话 id 没变否决。单行 / 开头的任务会被当 slash 命令，适配器包一层。
- agy（1.5.24，2026-12-04 L 线）：续接只能续在原会话上（--conversation，没有分叉开关），所以同一会话被续接后原会话也变了；result.usage 在续接时是整会话累计，
  本次用量改取流里各步 step_update.usage 之和（同一步以最后一次为准），续接却没有逐步用量时缺省并告警。没有 system 开关，前置进任务。
  只读靠三层：不给 --dangerously-skip-permissions、无头模式自动拒绝要授权的工具、--sandbox 限制终端命令；`--mode plan` 在 --disable-slash-commands 下不生效（真跑警告），不用。
  被拒后 result 仍是 SUCCESS、response 为空、退出码 0，适配器按 invalid_output 否决。network=false 的写 agent 只加 --sandbox，它与自动批准同用时离开沙箱的请求也会被批准，
  不是系统级断网，靠事后改树检查与边界兜底。用户自己的 settings、MCP、插件照常加载（没有已核验的关闭开关）。流里没有思考文本，不落 reasoning.txt。
  额度、限流与未登录的错误形状来自更新日志与二进制字符串，没有真跑，按文字识别（retryDelay 或"retry in N"能解析才带等待秒数）。会话存在 ~/.gemini/ 下，gc 不清、不读。
- devin（3000.14.30821，2026-12-10）：`--sandbox` 强制 autonomous 模式并忽略 `--permission-mode`（真跑警告并放行写与命令），故不用 OS 沙箱，写与 network=false 靠 `--config` 的 `permissions.deny`（禁 `Fetch` 与 `mcp__*`）及事后改树边界兜底；工作区或上级到 git 根带 `.devin/config*.json` 或 `.devin/mcp_config*.json` 时拒跑（优先级高于 `--config` 且可带 hooks/mcp）。续接 `-r` 续在原会话上，`final_metrics` 为整会话累计，本次用量与思考只取最后一条 `source=user` 之后的 `agent` 步，`prompt_tokens` 含 `cached_tokens` 须扣减。会话存在 `~/.local/share/devin/` 下，gc 不清、不读。

## 插件静态描述 META（2026-10-09，cli 审计裁定的允许小改）
- 每个 backend/model/provider/channel 类带类属性 META（dict），cli 的 catalog 只 import 插件模块读它，不实例化、不运行：
  backend：help、default_model、models、read_only_capable；model：help、default_model、models；provider：help、args[]
  （name required type help）；channel：help、args[]。值要如实：dsh 没有只读模式就写 False，模型由 dsh 自己配置决定就照写。
- 新插件必须带 META；缺字段时 catalog 渲染成"未知"，缺 read_only_capable 的 backend 不列入目录。
- 八个 agent backend（claude/codex/dsh/opencode/kimi/commandcode/agy/devin）的 META help 一律空串、default_model/models 只写"配置决定"（2026-10-14 post-merge）：
  名字即说明，模型清单与默认值由 authoring catalog.BACKEND_MODELS 给；catalog 已贴 2000 token 上限，调用方式、
  续接方式等说明写在这里和代码注释里，不进 META。运行时说明：claude `-p stream-json`，续接 `--resume --fork-session`；
  codex `exec --json`，续接 `exec fork --json`；dsh `headless --json`，`--session-id` 在 `--` 之前；opencode `run --standalone --format json`，续接 `--session --fork`；
  kimi `-p --output-format stream-json`（--prompt= 连写），续接 `kimi fork` 后 `--session`；
  agy `--output-format stream-json --disable-slash-commands`（-p= 连写，超过 64KB 走 --input-format stream-json 的 stdin），续接 `--conversation`；
  devin `--process-model in-process --respect-workspace-trust false --config <cfg> --prompt-file <p> --export <e> -p`，续接 `-r`；
  未传 model 时用 CLI 自身配置/内置默认，实际模型记入 call.model（I12）。

## services 交接签名（2026-10-10 fix-runtime）
- `async nodes.program.resolve_argv(ctx) -> list[str]`：相对 node_file 以 workspace 为基准；只改写 node_file 同目录实际存在的文件参数，返回最终 argv。
- `NodeContext.resolved_argv: list[str] | None = None`：非 None 时 program 原样执行，不调用 resolve_argv、不改写任何参数；node_file 仍提供 schema/cwd/env/timeout。None 时走 resolve_argv 并复用该 ctx 的首次解析快照。
- `NodeContext.base_tree: str | None = None`（2026-10-10 fix3-runtime）：services 传本轮 base_tree；非 None 时 judge 的工作树 diff 以它为基线（含未跟踪、非忽略文件），不再比 HEAD；None 保持比 HEAD。agent 本轮自提交后 judge 仍看到全部改动。
- `async supervisor.reclaim(node_dir) -> {"alive": bool, "killed": bool}`：services 在重跑前调用；探测记录的独立 session，枚举所有成员，TERM 后最多等 5 秒（RECLAIM_GRACE），再 KILL。alive 指回收前 session 存在；首进程仍在时核对启动时间，晚于 process.json 的 started_at 则拒绝回收（防 PID 重用）；首进程不在时仍枚举 session 后代。记录保留供诊断。
- `async workspace.publish(repo, commit, to_branch, ff_only=True) -> {"commit": str, "previous": str, "tree": str}`（2026-10-10 fix3-runtime 起返回 tree）：commit 是选定源提交；返回实际发布 commit（非快进时为 merge commit）、目标发布前 commit 与发布结果的 tree。非快进全程不在工作树 merge：merge-tree --write-tree 求树（冲突 PublishError）、commit-tree 双父提交、update-ref 带旧值比较；post-merge 等钩子不触发。

## creation-fix4（2026-11-02）

nodes/base.py 的入口闭集去掉 loop；删除 nodes/loop.py 与 channels/feishu.py；pyproject 删除 feishu 注册。

I10/I11 仅删除占位实现及其注册，未改执行逻辑；I1 的 META 不在本线修改。 逐项证据及边界见 fix-verify。

## 工作区与 Git（2026-11-02 K 线）
- 子模块不支持：run 入口对基线树或磁盘 .gitmodules/160000 条目报 BAD_REPO；节点新增 gitlink（嵌套仓库）视为 invalid_output，runtime 在返回失败前撤销新增 gitlink 并取回其覆盖路径。没有部分子模块支持。
- PulseLoop 发出的所有 Git 命令经 git_env 禁 core.hooksPath 并关闭 gc.auto、maintenance.auto、core.fsmonitor，包括快照的 read-tree/add 和 CommandCode 的项目根查询（15 秒超时，失败回退）；Git 环境不继承 GIT_CONFIG_GLOBAL/NOSYSTEM，身份取 HOME 的 gitconfig 或仓库配置，run 入口预检作者和提交者身份。
- Git 文本输出只移除恰好一个终止换行，worktree list 使用 --porcelain -z；空格、引号、中文与换行路径按原值解析。
- 大小写改名与 Unicode 归一化跟随 Git/文件系统；需改名时使用显式 git mv。
- 发布保证只到 ref CAS 与协作锁，不协调不守锁的外部写者；CAS 后同步失败如实提示目标 ref 与未同步检出及备份后同步命令。
- 工作区内指向外部的符号链接与共享 .git 元数据不在沙箱内（R6）；恢复不追随符号链接向外写，不声称撤回 agent 在该边界外的副作用。

## L 线补充与失败分类（2026-11-02，R27/R28 验证依据）

program 与 check+script 在调用 supervisor.run_process 时选择 stdout_errors="strict"；非法 UTF-8 报 invalid_output 并说明编码。supervisor 通用文本、agent 转录与 stderr 仍 replace；失败原始流的文本产物仍按既有脱敏路径保存。合法 U+FFFD 不拒绝。

commandcode quota_status 对固定 probe-cwd 的目录描述符加排他 flock。同一实际目录的线程、事件循环和进程共用互斥。开始清空到 finally 收尾均持锁。竞争时异步等待，取消等待会关闭描述符。

B=backend_error，P=provider_error，I=invalid_output，T=timeout，D=idle_timeout，K=killed，Q=quota_exhausted，X=exit_code。B/P/I/T/D/K 消耗 infra_retries；X 和 check fail 走业务 retry.from；Q 两类都不消耗，interrupted 也不消耗。

| 后端/入口 | 非零退出/业务失败 | 坏输出或缺完成 | 总超时 | idle | 执行期 SIGKILL | 额度/限流 |
|---|---|---|---|---|---|---|
| dsh | B | I；turn_end error=B | T | D | K | 未核验的额度协议不猜 |
| codex | B | I；turn.failed/error-only=B；可恢复 error=成功 | T | D | K | 未核验的额度协议不猜 |
| claude | B | I；is_error=B | T | D | K | 未核验的额度协议不猜 |
| opencode | B；认证类 P | I；错误回合 B | T | D | K | Q（包括普通限流） |
| kimi | B | I；wire failed=B | T | D | K | 未核验的额度协议不猜 |
| commandcode | B；auth3/拒绝4=P | I；mod/工具违规=B | T | D | K | credits10/rate5=Q，不依赖措辞；reset 可解析才带 |
| agy | B；未登录=P | I（缺 result 或 conversation_id、空回答）；status 非 SUCCESS 或 finished_reason 非空=B | T | D | K | RESOURCE_EXHAUSTED、配额、429 加限流字样、credits 不足=Q；retryDelay 可解析才带；未真跑 |
| devin | B；未登录与工作区含 .devin 配置=P | I（缺 export/坏 JSON/缺 session_id、空回答）；只读事后审计违规或实报强度不符=B | T | D | K | RESOURCE_EXHAUSTED、配额、ACU/credits 不足、429 加限流字样=Q；retry 秒数可解析才带；未真跑 |
| tests | output.status=fail，result.status=ok | 文本无需 JSON，exit 0 即 pass | T | D | K | 不适用 |
| script | X | I，含非法 UTF-8 | T | D | K | 不适用 |
| aig | block→output.fail；无报告的非零退出=P | 非 JSON=P，JSON 缺 status=I | T | D | K | 不适用 |
| program | X | I，含非法 UTF-8 与坏 node_file | T | D | K | 不适用 |
| DeepSeek API | HTTP 400/401/500/503 等=P | I，含空 choices/缺 message/content/非对象 | T | 非流式无独立 idle | 不适用 | HTTP 402/429=Q |
| OpenAI API | HTTP 3xx（不跟随）与 400/401/404/500 等=P；web_search_call status=failed=P；status 非 completed/incomplete=P | I，含 incomplete、refusal、无 output_text、非对象 | T | 非流式无独立 idle | 不适用 | HTTP 402/429=Q |

H1/H2/S4 现状保持：已放行 task 与 run.vars 仍可能保留明文；baseline 身份目录和代理变量仍传入，非名单秘密不传；数字秘密子串可能连带丢弃巧合相同的用量值，不把缺项视为真实零用量。H1 task 脱敏与 H2 环境允许列表加固仍待办。

- `NodeContext.program_error: str | None = None`（L4）：宿主普通节点派发加载 node_file 失败时填写首次错误；program/check+script 立即返回 invalid_output，不重新解析或执行。缺省 None 保持其它调用路径。

## 线程边界与分层验收（docs-fix4）
- R75 保留宿主阻塞 IO（run_in_executor）的线程例外；内核调度、状态折叠与日志写入不跨线程。既有网络与子进程等待仍采用 asyncio。
- 验收各层独立运行：`PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/<层> -q`；<层> 取 contracts、kernel、runtime、services、authoring、interfaces、tools。不要用一次 pytest 混跑各层。

## smallfix5 后端家目录

kimi/opencode/commandcode 的 _home 与 services.gc 共用 backends.base.backend_home(backend, env, host_env, cwd)。纯函数只算路径；后端随后 makedirs，gc 不建目录。覆盖变量优先，其次 env.HOME/host_env.HOME，缺失时保留原 RuntimeFailure 文案。

## Model CLI

- CLI model 仅把展开、脱敏后的提示词、系统提示和 JSON Schema 交给后端。每次尝试从工作区和运行目录之外的新空目录起一个会话，结束时清理目录。
- Claude、Codex 和 OpenCode 声明 `META.no_tools_capable`。能力字段和 `no_tools` 关键字都须明示。启动参数收窄工具，首条工具调用事件使监督器回收进程并报 `backend_error`。Claude 检查工具进度、摘要、调用关联任务、已知工具后台任务、拒绝记录和内容块，保留 hook 心跳。Codex 检查 `item.*`。OpenCode 检查工具帧和来自工具的后台任务。采纳保证见 model CLI 决定。
- Model 与 judge 共用 `final_json_object`。Model 只从顶层采纳对象。畸形数组或花括号块也按括号和字符串边界整体跳过，无法配对时停止扫描。最后一个明确候选损坏或不符 schema 时按 `invalid_output` 处理。未加引号的数字键和 Unicode 标识符键都属于明确损坏的对象候选。CLI 成功调用缺少实报模型时 `call.model` 为空串。CLI model 外层超时保留取消前已收集的输出。强度暂记入尝试的进度说明。CLI model 记录上报的 token，不记 CLI 报出的名义成本。

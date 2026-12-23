<!-- 生成物：由 authoring/catalog.py 的 export_skill() 生成，不手改。要改就改 catalog.py 或 .agent/commands.yaml 后重新生成。
     installed 为空是有意的：机器相关的 backend/model/provider/channel/program 由创建层运行时用 catalog 命令现生成并注入。
     正文由设计段、填空段、命令段三份目录拼成，给没有阶段机的 harness 看，总长可以超过单段的 2000 token 上限。 -->
---
name: create-loop
description: 把自然语言需求搭成 PulseLoop loop。当用户想把一个重复的 AI 流程变成可信、看得见的 loop 时使用。只看本文件里的目录，不看 schema、不看源码。
---
# create-loop

你有的工具就是下面目录里的命令（installed 由运行时注入）。七条规则：

1. 只能用目录里的命令创建 loop，不许写 JSON 或文件。
2. 系统校验每一步：看返回的 ok 与 errors[].fix，修到 ok 为止；summary.valid=true 前不算完成。
3. 重试与耗尽：重跑的 agent 会收到所有以它为重试目标的否决理由（含来源），作为 note，自身后端/输出/超时失败则由 infra_retries 缺省原地重跑 1 次、不回 back_to、不注入修改理由；task 文本里不用也不能引用 {{inputs.X.reasons}}；要"重试耗尽后停下来问人"（设计稿的 exhausted=ask）：add gate X --mode human --reason …，再对带 retry 的那个节点本身（check/judge，不是它回退到的 agent）branch <该节点> --fail X；失败分流只从真正失败的节点出去；没这样接的耗尽就是整轮 failure。
4. 迭代："接纳一次就停"写 iterate --max-rounds 1（默认），或 iterate --exit "builtin:rounds 1"（规则带空格整串加引号）；每轮被接纳都会发布。
5. 客制化程序节点（.node.yaml）：进 JSON 出 JSON、必须声明超时、不许交互、一个入口一个出口；只能引用目录 installed.programs 里列出的。
6. 开搭之前先弄清四件事：目标、怎么验证、失败怎么办、谁来批准。缺哪件就问人。
7. 节点种类、检查器、模型、通道只能从目录里选，不发明新名字。

## 目录

设计段目录：写设计稿用；参数与模板在填空段
步骤种类
agent AI改目录，出summary/changed_files/session_id
model仅文本无视觉，看图用program+脚本；出合schema的JSON
program跑本目录program列出的.node.yaml，进JSON出JSON
check确定检查，出status:pass/warn/fail
judge AI判决，出verdict:pass/block/needs_human
gate人审/聚合，出verdict:pass/fail；不带on_fail
notify通知，出delivered
设计稿字段（*必填；任何值可写{"value":值,"assumed":true}）
顶层schema*=pulseloop.design/1 goal* verify* steps*[] stop* boundary* approve_before_publish* publish vars[]
step id* kind* does* on_fail after[] ends=success/failure program{node_file} with timeout idle write[]
on_fail means* back_to* max* exhausted*=failure/ask when{field,equals或in} mode=redo/continue
after[{step,when}]；不写按steps顺序；[]为并行入口
with backend/provider/model/effort：agent用backend；judge用provider或backend；model用provider或标无工具的backend；check用provider
CLI model用opencode时须写with.model=opencode-go/…
timeout/idle人话时长2h/15m/90s；write只给agent，须在boundary.write内
stop rounds* stall progress budget{cost,minutes}
boundary write*[] network* human_before*[步骤id或publish] forbid_paths[] forbid_commands[] on_violation=ask/revert（越界暂停等人/只回滚越界文件继续）
publish to* fast_forward_only=true；vars name* required default
失败与收尾
on_fail.back_to为自身或祖先；max=0不做业务重试；exhausted=failure整轮失败，ask生成从该步出发的人工求助
自身后端/输出/超时失败默认原地1次，不占on_fail.max也不回back_to；旧agent无when设计编译时迁入该配额
重跑的agent收到所有以它为重试目标的否决理由；耗尽问人只在用户明确要求时用ask
mode不写即redo：撤回改动新会话重做；continue：不撤回，在agent原会话只发最近一次否决意见接着改，back_to须agent且max>0
ends=failure/success：该步成功完成即本轮以它收尾；重试耗尽的失败不用它；未设须终点全成功
approve_before_publish=true生成发布前人审；发布非步骤，运行时管.git/分支/发布，步骤禁git命令
progress只认builtin:rounds N/stall N/budget/no_regress
规则
开搭前弄清目标、怎么验证、失败怎么办、谁来批准；缺就问人
verify要有check/judge/program步骤真正执行
种类、检查器、模型、通道、程序只从本目录选，不发明名字
接纳一次就停写stop.rounds 1；每轮被接纳都会发布
谁来做
设计with缺backend用codex、缺model用其默认；judge可另选模型
强度with.effort=low/medium/high/max，不写由后端默认；只有标了强度的backend或models支持
填空段目录：填holes用；结构由设计稿定，不能改
通用字段join=all/any timeout_seconds idle_timeout_seconds infra_retries=1 retry ends；id/init：[a-z][a-z0-9_]*；env[]放行变量名；API节点放密钥变量名
模板{{vars.X}}{{inputs.NODE.field}}{{workspace}}{{run_dir}}；整串保类型
节点参数
参数省略string；[]列表{}对象；*必填=默认；n正整数
add agent a --task {{vars.task}}；AI改目录出summary/changed_files/session_id参task* backend model system write_paths[]限boundary内session_from续上游effort强度low/medium/high/max env[]
add model m --prompt sum --output-schema type=object；仅文本无视觉；看图用program+脚本出JSON合schema参prompt* output_schema*(schema) provider:API，见models backend无工具CLI，与provider/temperature互斥model effort:backend或provider须支持档位low/medium/high/max web_search{}支持搜索的provider；max_calls限次system temperature:API的0~2 env[]
add program p --node-file p.node.yaml；stdin={params,inputs,vars,workspace,run_dir}出stdout为JSON对象参node_file见programs argv[]须timeout_seconds args{} output_schema(schema) cwd idempotent env[]仅argv network=false
add check c --provider tests --args command=pytest；出status:pass/warn/fail findings[]参provider*见check args{} cwd env[]
add judge j --prompt review；出verdict:pass/block/needs_human reasons[]参prompt* provider:API或backend互斥backend model system temperature:0~2 effort仅backendlow/medium/high/max env[]
add gate g --mode human；聚合/人审出verdict:pass/fail/needs_human参mode=all_pass/human on_warn=pass/fail/needs_human reason暂停plan_review/=action_permission/merge_review prompt
add notify n --message done；出delivered参message* channel=stdout args{} env[]
规则
每次看ok与errors[].fix，修到ok；validate通过才算完
(node,path)只填holes里的；有choices只从中选；prefill也须明确确认
运行时变化的输入写{{vars.名}}整串模板，不向人要本次运行的值
所有以agent为重试目标的否决理由自动交给它，自身基础设施重跑不注入；task不用也不能引用{{inputs.X.reasons}}
程序节点进JSON出JSON、须声明超时、不许交互、一个入口一个出口
命令段：用命令直接搭loop（CLI）时用
模式
then a b 无条件
branch a --pass b [--fail c] check按status，judge/gate按verdict；其余--pass成功；--fail重试耗尽；勿混无条件/字段边
branch a --on 字段 --equals 值 b [--else c] 按字段
retry fine --from crop --max 1 --when found=false
业务失败才回from：program退出码、check fail、judge block、gate fail或--when命中；后端/输出/超时由infra_retries原地重跑（缺省1，set <id>.infra_retries N改），两份配额独立；--mode continue不撤回改动、在b（须agent）原会话接着改，缺省redo撤回重做
fanout a --to b c... --join j 并行汇合judge=best-of-N
发布非节点；运行时管.git/临时分支/worktree/发布；禁git命令
publish --to 分支 [--no-ff-only] 接纳发布；默认快进require_human=true；免批准才--no-human；--off删除
set <id>.ends failure/success：成功完成即本轮failure/success收尾；重试耗尽的失败不用它；未设须终点全成功
boundary --forbid-paths .agent/ --write-paths src/ .agent/plan.yaml
--write-paths可写相对前缀[]；与禁写并存，最长前缀赢
--forbid-paths禁写相对路径[]回滚；禁X填X勿填.git/
--allow argv[0]逐字相等（非路径）
--forbid命令子串
--network=true/false
--budget-cost金额≥0(cost+currency)
--currency ISO4217=USD
--budget-minutes挂钟分钟≥0
--budget-rounds n轮
--budget-tokens token≥0
--human-required-before须经human gate含自身
--on-violation越界=ask/revert
iterate [选项...]
--max-rounds n轮=1
--metric名=node.field；from=output数值；goal=max/min：set iteration.metrics.0.goal min
--accept全满足improve/no_regress/reached
--exit任一reached/rounds/budget/stall
--pause任一暂停等人stall/budget；exit优先
--select best/all/ask
--review-every n轮人审
--prune-stall n轮无进展剪枝
--restart-from best/seed
--reentry-precondition重进check
规则前缀builtin:：improve --metric m [--min-delta d]；no_regress、reached --metric m --value v、rounds n、budget、stall n；规则带空格整串加引号：iterate --exit "builtin:rounds 1"；更多迭代选项见schema，v1创建不用
命令
init 名字 [--template 模板] 空/模板
add 种类 id [--参数 值]...
remove id [to] 删节点含边；to仅删id→to
set 目标.路径 值 改节点/vars/boundary/iteration，null删
var 名字 [选项]
validate 全量校验
explain [id] [--verbose] loop/节点
catalog [--dir 目录]
模板
analysis并行分析:fetch analyze_a analyze_b summarize sanity approve report
blank
coding编码→发布main:engineer tests review approve
pipeline:extract transform load
已安装
设计with缺backend用codex、缺model用其默认；judge可另选模型

# evals

## 职责
真实 loop 的夹具与评测。夹具同时是创建层的考题、内核的 golden 日志、demo 的回放素材。

## 夹具格式
```
fixtures/<loop>/
  description.md    用户口吻的自然语言描述，创建层的输入
  design.json       M1 确定性编译的设计源码（coding_loop、ui-locate）
  expected.json     期望结构：节点种类、连接模式、边界；不定节点 id。闭合字段（checks.py 的 EXPECTED，多写或写错即"expected 无效"）：
                    supported、milestone、why、nodes{kind:{min,max,human}}（kind 取 kernel.types.Kind 的现行七种，不含 loop）、patterns{then|branch|branch_field|retry|fanout: 数或 {min,max}}、
                    iteration{max_rounds, metrics（数或 {min,max}）, accept:"present", accept_includes, pause_includes, exit_includes}、
                    boundary{write_paths/forbid_paths/commands_forbid/commands_allow_include, network, human_required_before, budget{rounds,tokens,minutes,cost,currency}}、
                    publish{to, require_human}、vars（名字列表或 {min,max}）、must[]（可确定的断言直接检查，少数按 simulate 钉失败路径，其余交审计模型）
  events.jsonl      真实运行录下的事件日志（store 写的规范 JSON 原样复制）
  loop.json         录制时运行目录里的 loop 定义拷贝（回放时核对作废依据）
  snapshot.json     录制结束时的状态快照；回放 events.jsonl 必须等于它
  creator_transcript.jsonl  创建层对话回放：meta 一行（fixture、model、protocol、ok、artifact_digest），之后 creator.create 的 transcript 条目
                    （role=model/system/user），可有 role=audit 记录未能确定性检查的 must 回答。
                    新记录的 meta/audit 都带 artifact_digest。audit 另带 audit_questions_digest，绑定待审断言原文与顺序。
                    fake 核对产物 digest。回答按 assertion/question 原文匹配，位置答案只有问题摘要相同时才能复用。
```

## 不许做
- description.md 出现 DAG、节点、边这类词。用户不会这么说话。
- expected.json 规定节点 id 或参数细节。只定结构。
- 手改 events.jsonl。只能由真实运行录下。
- 重录 coding_loop：`PULSELOOP_RECORD_GOLDEN=1 PYTHONPATH=src .venv/bin/python -m pytest tests/services/test_run_coding.py -k end_to_end`（离线假 dsh、
  假检查脚本、本地假 DeepSeek；不调真实模型）；录完 `python3 tools/refresh_fixture_ids.py --check`（无参即查含它在内的五份夹具）。

## 关键文件
| 夹具或文件 | 领域或用途 | 里程碑 |
|---|---|---|
| coding_loop | AI 编码；events.jsonl 是原始事实，snapshot.json 是可重建投影 | M1 |
| ui-locate | 屏幕视觉定位 | M1 |
| 公告追踪 | 金融公告分析；没有创建回放 | §15 原 M2，未排期（见 M2 决定；expected.json 的 milestone 仍写 M2） |
| general-parallel-change | 并行编码；只做描述，expected.json 写 {"supported": false}，评测跳过 | |
| lean-proof | 数学 + Lean；没有创建回放 | M3 |
| line-tuning | 产线仿真；没有创建回放 | M3 |
| run_eval.py | 夹具准入、创建回放与验证、确定性与语义 must 评分、语义审计的产物及问题绑定 | |
| checks.py | expected 闭合字段校验（节点种类来自 kernel.types.Kind）、路径覆盖与确定性检查，按邻接表查下游可达关系 | |
| fixtures/{coding_loop,ui-locate}/design.json | 设计编译输入；tests/authoring/test_compile.py 直接复用 | M1 |
| ui-locate/creator_transcript.jsonl | I3 整对象洞的 scripted-offline 回放，沿用原填写值，不是新模型验收 | M1 |
| ui-locate/scripts/ | 五个 .node.yaml 与离线假程序，stdin/stdout JSON | M1 |

## 真实运行记录
coding_loop/real_run/：2026-10-10 用真 dsh（deepseek-v4-flash）对一个小计算器仓库跑 coding_loop 的脱敏回放（45 条）：engineer 写 power 函数 → pytest 通过 → judge needs_human → 人批准 → merge_review 暂停 → 人批准 → 接纳 → 发布到 main。`pulseloop demo evals/fixtures/coding_loop/real_run/events.jsonl` 可回放。loop.json 是演示用的变体（engineer 放行密钥、tests 真跑 pytest）。

## 怎么跑
在仓库根目录，用项目的 .venv：
```
PYTHONPATH=src .venv/bin/python evals/run_eval.py --model fake                          # 验收：回放 M1 夹具，不出网（2/2）
PYTHONPATH=src .venv/bin/python evals/run_eval.py --model fake --fixture coding_loop    # 只回放一个夹具
PYTHONPATH=src .venv/bin/python evals/run_eval.py --model fake --milestone all          # 全部 supported 夹具
PYTHONPATH=src .venv/bin/python evals/run_eval.py --model deepseek-v4-flash             # 会真调模型、花钱，需要 DEEPSEEK_API_KEY
PYTHONPATH=src .venv/bin/python evals/run_eval.py --model deepseek-v4-flash --fixture coding_loop --record   # 会真调模型、花钱：录真实对话
```
- 不写 --model 时缺省就是 deepseek-v4-flash，会真调模型；--milestone 缺省 M1（M1/M2/M3 按 expected.json 的 milestone 选，all 不过滤）。
- 有描述、主回放或 expected.json 的目录是候选。先校验 expected.json，再按 supported 与 milestone 过滤。文件缺失、JSON 坏、闭合字段外、supported 缺失或类型错、supported=true 缺 milestone 均计为失败，进入分母与退出码，stderr 点名夹具与错误。
- fake 下没有 creator_transcript.jsonl 的合法夹具标 skipped，不计入成功率与退出码；退出码 0 = 计分夹具全过，1 = 有没过的（含 expected 无效），2 = --fixture 不在所选里程碑。
- 报告是 stdout 的 JSON，最后一行是成功率。
- --record：通过的写 creator_transcript.jsonl，没通过的写 creator_transcript.failed.jsonl（不覆盖好的回放）；*.failed.jsonl 已在 .gitignore 里，只留在本地。
评测的 installed 取 pyproject 注册的真实插件类 META（programs 按夹具目录递归扫描 *.node.yaml），不实例化插件或调用 API。
规则比较（iteration 的 accept/pause/exit_includes）：规则按空白切成词元，名称（第一个词元）必须相等；期望写出的每个参数与实际同位置逐个相等，两边都是十进制数时按数值比（5 与 5.0 相等，98.5 不等于 98.59）；期望省略的尾部参数不比（builtin:stall 接受 builtin:stall 5），期望写了而实际没有的参数算不符；非字符串的实际规则不相符。
模式反推：有 retry 算 retry；check/judge/gate 的 status/verdict 条件与 on_failure 算 branch；其他条件（字段、else）
算 branch_field；同一 from 多条无条件出边算一次 fanout；其余无条件边算 then。

## 改动规则
- 新模板、新节点种类必须带一个夹具。
- M3 的数学和产线两个描述要先写进来，防止词汇偏向代码。

## 现状
发行版使用脱敏后的测试记录。creator_transcript.jsonl 为离线回放样例，省略原始会话与私人工作区，不作为新的模型评测证据。

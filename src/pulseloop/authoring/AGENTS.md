# authoring（L4）

## 职责
改 loop 定义：原子操作、连接模式、模板、人话错误、生成 catalog。设计 loop 不需要能跑它。

## 可以依赖
标准库、jsonschema、yaml（后两个是 contracts/types 层已用的依赖，审计裁定允许）、pulseloop.kernel.{graph, types, events}。仅此。

## 不许做
- import runtime 或 services。
- 执行任何东西。
- 设计段、填空段、命令段目录任一段超过两千 token（skills/create-loop/SKILL.md 是三段拼接给没有阶段机的 harness 看，总长可以超）。
- 错误不带"怎么改"和位置。
- 手改 catalog 的输出。catalog 是生成物。

## 关键文件
| 文件 | 做什么 |
|---|---|
| compile.py | compile(spec, catalog) → CompileResult：设计稿确定性编译、审批、默认执行者（assumed，给了清单就核对可用性）、holes（check 参数洞按所选检查器登记的参数说明）；CLI model 核对无工具能力，OpenCode model 须显式选择 Go 模型；on_fail.mode=continue 编成 retry.mode，没编成 retry 时报 CONTINUE_WITHOUT_RETRY。verify 反向核对；check_args_errors 供创建期 validate 核对检查器参数 |
| mutations.py | add remove set publish；每步后全量校验（schema → graph → 通知通道，与 validate 同一套）；本次新造成的 _FAIL_CODES 错误（含 DUPLICATE_METRIC）与异常出口回滚；空图 next 给 catalog；add 的节点层字段与 COMMON_FIELDS 一致 |
| patterns.py | then branch retry fanout → 边和条件；retry 的 mode 只有 continue 落字段 |
| catalog.py | 生成目录与 SKILL.md，渲染提供无工具能力的后端；render(catalog, part) 分设计、填空、命令三段，各 ≤2000；命令片段（_cmd）渲染保留空格；线性累计程序前缀的严口径 token，优化模式也守上限；scan_node_files 遍历时剪掉隐藏目录；BACKEND_MODELS/BACKEND_EFFORTS/MODEL_EFFORTS 是后端型号与档位的唯一登记（agy 与 devin 按型号覆盖档位，须与各自 Backend.efforts 一致） |
| programs.py | 只读 node_file/params_schema；单次创建校验按实际文件身份共享定义与参数元模式；校验 network 边界、对象输出与参数；reference_holders 是契约定义的程序引用位置（校验与保存重定位共用）；limit_errors 核对 idle 不超过生效的总时限 |
| doctor.py | validate 的人话错误与位置；fix 提供可执行命令，待作者选择的内容放 hint；split_fix/finish 在创建层就把"命令，说明"拆成 fix 与 hint；反向数据依赖给 explain，修复 retry.when 保留有效的 continue |
| ../../../.agent/commands.yaml | 命令 SSOT；authoring 组同时用于 CLI、catalog 与 MCP 参数 schema |
| templates/ | coding analysis pipeline blank |

## 怎么加一个模板
1. templates/<name>.json：过 loop.schema 与 graph.check（空模板只许 EMPTY）。
2. 名字加进 tests/authoring/test_templates.py 的参数表与 test_catalog.py 的模板名集合；命令段的模板行自动渲染，三段 token 上限照过。
3. 更新本文件"关键文件"的 templates 一行。不要求 evals 夹具（现有四个模板只有 coding 在 evals/fixtures/coding_loop 有对应夹具）。

## 怎么验证
在仓库根目录：`PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/authoring -q`（与别的层分跑）。
其中 catalog token 数测试：设计段、填空段、命令段各自上限两千（四种口径 × 三段）。

## 改动规则
- 加节点种类或连接模式：先 contracts → kernel/graph.py → 这里 → catalog 自动变 → 补夹具。
- 每条命令的返回固定为 catalog.schema 的 $defs/response {ok, result, errors[], next[], summary}。
- 命令写法（usage、fix 里的命令、render 的命令段）以 .agent/commands.yaml 为准；改命令先改它。
- catalog 渲染用严口径 token 估计（汉字 1、英文数字每 3 字符 1、标点 1），每段上限两千；程序列表超限按名字排序截断完整条目并准确写出省略数；其它正常渲染超限先压 META help 与重复措辞，不删参数。creator 的显式降级可省略 installed 参数细节；仍超限返回失败并说明。
- doctor 的 fix 必须能在响应对应的当前定义上执行。失败命令回滚后，建议须引用回滚后仍存在的对象。
  需要作者选择时给可执行查询，并在 errors[].hint 说明需要补齐的值。禁止编造任务、路径或检查器。
- validate 不假设领域。human_required_before 里的动作前没有 gate 就拒绝。
- 层内细则（覆盖式，按主题分节）在 docs/architecture/layers/authoring.md，改对应行为前先读那一节，改了行为在同一次改动里改它。

## 现状
安装包读取同目录的 commands.yaml。修改 .agent/commands.yaml 时同步更新包内副本，运行 tests/tools/test_distribution.py 检查内容一致性。

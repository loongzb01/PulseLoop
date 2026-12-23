# tools

## 职责
生成类型、刷新夹具身份、检查仓库架构与文档登记。细则见 [tools.md](../docs/architecture/layers/tools.md)。

## 可以依赖
Python 标准库、yaml；check_layers 的 token 口径复用 authoring.catalog.token_count。

## 不许做
- 改 src 下运行行为、调用真实模型或读用户配置。
- 用宽泛白名单掩盖新违规；例外必须按文件与理由登记。
- 提高预算来绕过超限；动态检查不声称能证明任意数据流。

## 关键文件
| 文件 | 做什么 |
|---|---|
| check_layers.py | 静态依赖、动态加载登记、IO 所有权、预算与链接诊断 |
| gen_types.py | contracts 生成 kernel/types.py，--check 核验；date-time 校验偏移分量；账本联合五个成员全部具名；元模式离线索引惰性生成 |
| refresh_fixture_ids.py | 夹具事件身份刷新与 --check；无参 --check 查五份含事件 id 的夹具 |
| ../tests/tools/test_check_layers.py | 最小骨架种违规；M1–M3、M6–M7、M10 回归 |
| ../tests/tools/test_docs_fix4.py | M4–M5、M8–M9、M11–M12 文档与实现边界 |
| ../tests/tools/test_repo_fix5.py | S1–S13：整棵收集、marker、隔离、标题围栏、登记与覆盖、夹具 id 清单、仓库清理与文档 |
| ../tests/tools/test_evals_tests_fix6.py | R 线 H-01/02/04/15、G-11 评测入口回归；H-12 三类登记的空白理由 |
| ../tests/tools/test_fix7_guards.py | K 线评测准入、语义审计回放、可达遍历与事件夹具清单 |

## 怎么验证
`PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/tools -q`；生成物与 fake 验收见根 AGENTS.md。

## 改动规则
规则解释在 ARCHITECTURE.md；路径、依赖、动态加载与所有权例外在 components.yaml；更改规则同时补直接回归。

## 现状
- K 线 fix7-guards（2026-12-02 合入 main，含 K2–K7 修订）：check_layers 按 AST 子树自底向上单遍合并账本字面量标记（128 层嵌套 ast.walk 130→1 次），一次检查内缓存模块查找且跨根无串扰（E-10）；事件 ID 默认检查纳入 events_fix6_fields.jsonl（五份），动态清单测试覆盖新增正例（F-08）。tests/tools 181 passed；证据见 docs/audits/2026-12-01-bughunt7/fix7-guards/fix-verify.md。
- G 线 fix7-kernel（2026-12-01 合入 main）：gen_types 生成的引用元模式校验器共享惰性离线索引（E-05），导入或单独校验 event 时不提前遍历注册表。tests/tools 152 passed。
- R 线 evals-tests-fix6（2026-11-17）：exceptions、dynamic_imports、ownership_exceptions 共用 _has_reason（去空白后非空）；三类登记是否生效都只看文件（与规则），空或纯空白理由各报恰好一条登记诊断（H-12）。
- I 线（2026-11-17 contracts-fix6）：_rfc3339 核对时区偏移小时 00–23、分钟 00–59；TYPEDDICTS 登记 LedgerSnapshot/LedgerSnapshotWindow。
- S 线 docs-fix6：tests/tools/test_docs_fix6.py 把 README、ARCHITECTURE、local.md 的说法和实现行为对上（F-03、F-13、G-02…G-07、G-13、F-15、归档）。
- 2026-11-03 第四轮六线合入 main（docs-fix4）。check_layers 新增所有权、动态登记、链接与现状预算检查；属性访问按文件内 import 绑定的并集判，流程无关、复杂度线性；M2–M6 修订加的作用域、引用顺序、调用点与分支状态机制已删除（M7 修订）。真实仓库零误报登记。必需标题与现状预算使用同一标题识别逻辑。
- 合并树验收（第五轮）：tests/tools 93 passed，0 failed；三个分支压力形状各 < 2 秒；证据见 docs/audits/2026-11-02-bughunt4/docs/fix-verify.md 与 docs/audits/2026-11-12-audit5/repo/fix-verify.md。
- 2026-11-12 repo-fix5：标题识别跳过代码围栏（与锚点共用 _fenced）；exceptions 必须有理由；src/pulseloop/ 下不属于任何层的 .py 报错；链接核对加 README.md。整仓库一次约 1 秒。

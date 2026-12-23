# tools 层内细则

check_layers.py 执行 components.yaml 登记。依赖检查覆盖静态 import、根包再导出与属性访问；src 下不许符号链接目录。动态导入按文件 + 理由登记；过期静态例外拒绝。IO 所有权规则为 events_log_owner、ledger_io_owner、kernel_io_owner，只认字面量与调用形状，不做数据流分析。只读现有用法必须登记理由。Python 源码只支持 UTF-8/ASCII，其它声明编码定位到第 1 行并继续。

属性访问按文件内可能绑定的并集判。收集文件里每一处静态 import 绑定，不分作用域、分支与先后，不跟踪函数调用；同一名字多次绑定取并集，名字本身（内置或未导入）也算一个可能。属性链整条按每个可能绑定解析成模块路径（沿根包再导出与子包），任一结果落在本层不许依赖的层即违例，定位到访问行；链内前缀不单独判。绑定到非 pulseloop 模块的导入不参与：既不抵消也不掩盖别处的 pulseloop 绑定。动态导入与 IO 所有权的调用形状共用这份绑定，任一展开命中即判。不做流敏感、不看作用域顺序、不枚举分支路径，复杂度与 AST 大小线性（每处访问只乘同名绑定数，绑定已去重）。同一名字既绑 pulseloop 又绑别的模块、属性名碰巧是层名或再导出名时会误报，按文件 + 模块在 components.yaml 的 exceptions 登记理由消掉；属性访问命中的登记不算过期。回归：tests/tools/test_check_layers.py 的 test_m1_union_catches_rebinds、test_m1_union_false_positive_exception、test_m1_union_stress。

必需标题与预算检查共用去除尾随空白后的二级标题；代码围栏里的行不算标题（S5，与链接锚点共用 _fenced：行首至多三个空格后三个以上反引号或波浪号开合，同字符、不短于开栏才算合上）。

登记与覆盖（S6、H-12）：exceptions、dynamic_imports、ownership_exceptions 共用同一个理由判定 _has_reason（去掉空白后非空），空或纯空白理由各报一条登记诊断；三类登记是否生效都只看文件（与规则），不看理由；src/pulseloop/ 下不在任何层根下的 .py 报错，只认两种形状——包根的顶层模块（__init__.py 除外）、没有 __init__.py 的目录里的模块（有 __init__.py 的目录按包报）。dynamic_imports 与 ownership_exceptions 不查过期。链接核对含根 README.md。

ledger_io_owner 在每文件内按 AST 子节点向父节点汇总字符串命中。诊断沿用原来的节点顺序与行号，events_log_owner 直接检查字符串字面量。一次 check_imports 共用模块存在性缓存。

refresh_fixture_ids.py（S7）：无参 --check 查 CHECKED 常量里的五份含事件 id 的夹具（tests/contracts/examples 下的 events_coding.jsonl 与 events_fix6_fields.jsonl、tests/kernel/fixtures/coding_events.jsonl、evals/fixtures/coding_loop/events.jsonl 与 real_run/events.jsonl），不符时点名文件。改写模式默认只处理 events_coding.jsonl；带参数时使用指定文件。test_fix7_guards.py 扫描评测日志与契约事件正例，验证默认清单覆盖。

层 AGENTS 现状正文计到下一二级标题（不含标题、含空行）最多 15 行；整体 token/行预算不变。链接核对尖括号空格路径与 Markdown 标题锚点，支持中文、重复标题后缀，忽略代码围栏。

验证命令遵循根 AGENTS.md 与 .agent/commands.yaml；本线验收数字见对应 AGENTS.md 现状及 docs/audits/2026-11-02-bughunt4/docs/fix-verify.md。

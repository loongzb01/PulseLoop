# tests 层内细则

tests/tools/test_check_layers.py 在最小临时副本中种违规，检查退出码与文件行诊断，含 M1–M3、M6–M7、M10。test_docs_fix4.py 检查 R75 内核线程边界、并发规则、关键文件、R52 验证索引、接口范围与审计索引（M4–M5、M8–M9、M11–M12）。test_repo_fix5.py 是 repo-fix5 的 S1–S13 回归：整棵收集、marker、隔离、检查器形状、夹具 id 清单与仓库清理；其中 S3 在子 pytest 里用 -p 插件真跑该层一个不带参数的用例，读出运行时生效的 PULSELOOP_EXECUTORS/LEDGER 并断言在子进程 basetemp 下（H-06），录制提示按命令词元、注释含义、无无效前缀三条验（H-13）。test_evals_tests_fix6.py 是 R 线（evals-tests-fix6）回归：评测夹具准入、规则词元比较、可创建节点种类、external 用例的最终得分断言与跳过提示、三类登记的空白理由。各层测试目录都是包（S1，2026-11-12），测试辅助一律按 tests.<层>.<模块> 导入，整棵 tests 可一次收集，tests/tools/test_repo_fix5.py 的 S1 用例守住；验收仍按层在独立 pytest 进程运行、按层记数（R79）。interfaces、runtime、services 的 conftest 自动隔离本机执行者配置与账本（S3）。对另一份源码跑测试的入口见 tests/AGENTS.md"怎么跑"（H-10）。

验证命令遵循根 AGENTS.md 与 .agent/commands.yaml；本线验收数字见对应 AGENTS.md 现状及 docs/audits/2026-11-02-bughunt4/docs/fix-verify.md。

## Model CLI

`tests/runtime/test_model_cli_isolation.py` 集中检查工具事件回收、空临时目录、提示词引用与拒绝降级。顶层 JSON 回归包含畸形容器及明确坏掉的末尾对象，并区分未加引号的 Unicode 标识符键、带引号的键和普通花括号注释。接口和服务回归使用正式目录贯穿能力声明。订阅真实调用用例标 `external`，只在手动放行且 CLI 订阅态可确认时调用。先在内存判断标记命中与实报模型，随后脱敏保存协议字段、布尔判定、节点结果和用量。模型白名单与证据规则见 model CLI 决定。

## 并行与夹具（W 线，2026-11-19）

验收仍按层在独立 pytest 进程运行、按层记数（R79）；并行只在层内：`pytest -m "not external" tests/<层> -q -n <路数> --dist loadgroup`，推荐路数 contracts 不加 -n、kernel 4、authoring 8、tools 4、runtime 12、interfaces 12、services 12；串行命令保留作对照，两者结论不一致以串行为准。`-n` 不进 addopts。tests/conftest.py 把 `serial` 标记接到 xdist 分组（loadgroup 下同组落在同一个工作进程里顺序跑），标记在 pyproject 登记。runtime 的 conftest.py 与 services_helpers.py 里的 `repo` 是会话级 `repo_template`（每个进程建一次，会话结束核对 HEAD、分支、工作区、工作树都没被动）的拷贝；interfaces 的 conftest.py 导入 `repo_template` 供直接用 `repo` 的用例。占位程序等放行文件用 services_helpers.py 的 `hold_until_released` 与 `release`，上限 50 秒到了以 3 退出，漏写放行是明确的失败。两条 SIGINT 用例的子进程先恢复默认 SIGINT 处理；起子 pytest 的用例摘掉 PYTEST_XDIST_*。规则与证据见 决定。

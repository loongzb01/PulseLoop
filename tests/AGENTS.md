# tests

## 职责
按层镜像的测试。改哪层跑哪组。

## marker
| marker | 含义 | 什么时候跑 |
|---|---|---|
| fast_contract | 纯函数、schema、回放 | 每次改动 |
| integration | 真实子进程、git worktree | 改 runtime、services |
| external | 真实模型（API 或订阅登录态） | 手动 |

## 不许做
- mock kernel。内核是纯函数，直接测。
- runtime 测试打真实请求。用录好的子进程输出或 API 响应。
- 改一层只跑那一层就提交。下层改了上层也要跑。

## 关键文件
| 文件或目录 | 做什么 |
|---|---|
| tests/__init__.py 与七个层目录的 __init__.py | 各层测试目录都是包：同名测试文件与各层 conftest 按 tests.<层>.<模块> 区分，整棵 tests 可一次收集；测试之间引用辅助模块一律写 from tests.<层>.<模块> import … |
| tests/conftest.py | 全树钩子：把 serial 标记接到 xdist 分组（同组用例落在同一个工作进程里顺序跑，要配 --dist loadgroup）；不带 -n 时无作用 |
| 各层 conftest.py | interfaces、runtime、services 自动把 PULSELOOP_EXECUTORS/PULSELOOP_LEDGER 指到临时空目录，不读本机执行者配置与账本；runtime 另摘宿主代理与 CLI 配置目录 |
| tests/kernel/kernel_helpers.py | 内核测试的 Sim（含 settle：接纳前跑完可派发节点）、INFRA 与事件构造器；authoring、interfaces、tools 也按包路径导入 |
| tests/services/services_helpers.py | 共用构造器与 repo_template（会话级模板仓库）/repo（模板的拷贝）/fake_dsh/registered_plugins/write_loop 夹具，hold_until_released 与 release（放行文件）；services 与 TUI 直接导入 |
| tests/runtime/test_repo_template.py、tests/services/test_repo_template.py | W2：repo 是完整独立的拷贝、在拷贝里建分支与工作树不影响模板与别的拷贝、模板仍在初始提交且干净（会话结束时夹具再核对一遍） |
| tests/contracts | schema 自检、examples 正反例、夹具 expected.json 过 schema |
| tests/kernel | reducer 幂等、回放 golden、boundary、调度与执行者纯函数 |
| tests/runtime | supervisor、真实 git 工作树、节点契约、各后端离线回放、脱敏、model CLI 隔离（test_model_cli_isolation.py）和订阅实测证据（test_model_cli_external.py） |
| tests/authoring | mutation/回滚、pattern、catalog 语义与 token、compile/verify |
| test_smallfix5_*（各层） | smallfix5 T1–T9：Git 环境、运行器异常、回答分类、纯路径解析、死代码与只读缓存回归 |
| tests/services/test_smallfix5_readonly.py | T8：公开服务真跑、持锁缓存只读守卫与故意污染自证 |
| tests/services | 真 git 端到端（假 dsh、假程序、本地假 DeepSeek）、恢复、迭代、额度、gc |
| tests/interfaces | cli 子进程、MCP 内存客户端、创建层协议、TUI render 对 golden |
| tests/tools | test_check_layers.py：植入违规与行定位；test_docs_fix4.py：规则、文档与实现边界；test_repo_fix5.py：S4/T7 扫全树相对 PYTHONPATH 字面量；S1–S13 整棵收集、marker、隔离（S3 在子 pytest 里真跑一个用例读生效路径）、检查器与文档回归；test_evals_tests_fix6.py：H-01/02/04/12/15、G-11 评测入口与检查器回归 |
| tests/fixtures/stranger/ | 陌生人测试原件（草稿与设计记录），供 stranger 系列测试回放 |
| tests/tools/test_fix7_guards.py | K 线评测分母、语义审计绑定、可达遍历次数与正例事件夹具发现 |
| test_creation_fix4*.py（各层） | creation-fix4 直接回归：对象参数、外部文件重验、扫描与 token、通道与节点闭集、回读超时、graph 错误码枚举 |
| test_workspace_fix4.py（runtime/services） | K1–K8 工作区与 Git 直接回归 |
| test_nodes_fix4.py（runtime/services）、test_usage_probe.py | L1–L9：API 分类/遥测/配置、JSON 编码、通知输出口、node_file 交接、并发探测 |
| test_memory_fix3*.py（各层） | bughunt3 memory M1–M12、S1 回归 |
| kernel/test_kernel_fix4.py、runtime/test_kernel_fix4_config.py | H1–H8：重试、规则校验、进展、条件、账本、配置溢出与并发入口回归 |
| test_ops_fix4.py（services/interfaces） | J1–J6：回答脱敏、并发 Picker、GC、共享根、开关修正与日志尾段 |
| test_run_integrity.py、test_answer_binding.py、test_terminal_settle.py | 2026-10-29 运行一致性、回答绑定、终态清理 |
| test_fix4_*.py（kernel、runtime、services、interfaces） | 2026-10-12 的 fix4 批（与第四轮 *_fix4 无关）：收尾与 gate 上下文、发布锁与无钩子同步、恢复窗口与会话归属、创建层重验与人话回读 |

按文件的旧说明全文见 docs/history/restructure-2026-11.md 的"tests/关键文件 旧表"。

## 怎么跑
在仓库根目录，用项目的 .venv（Python 3.12，dev 依赖含 pytest-xdist）；验收按层分跑，层内并行（R79 不变：各层独立进程、按层记数）：
```
PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/<层> -q -n <路数> --dist loadgroup
PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/<层> -q
PYTHONPATH=src .venv/bin/python -m pytest -m fast_contract tests/<层> -q
PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests --collect-only -q
```
第一条是默认验收；推荐路数 contracts 不加 -n、kernel 4、authoring 8、tools 4、runtime 12、interfaces 12、services 12（12 路之后不再变快）。第二条串行，保留作对照：两者结论不一致时以串行为准去查原因，不是把并行重跑到绿。第三条只跑纯函数用例（contracts、kernel、authoring 全部是 fast_contract）；第四条确认整棵可一次收集。`-n` 不写进 addopts，不带 `-n` 时行为不变；`--dist loadgroup` 让标了 serial 的用例落在同一个工作进程里顺序跑。

新写测试照这几条：
- 要一个真 git 仓库：用 `repo` 夹具（runtime 的在 conftest.py，services 的在 services_helpers.py，interfaces 直接导入后者）。它是会话级模板仓库（`repo_template`，每个 pytest 进程建一次、会话结束核对没被动过）的拷贝，用例里怎么改都行，别去动 `repo_template`。不要在用例里自己 `git init` 一份当夹具。
- 要让"运行器还在跑"保持到观察完：占位程序用 `hold_until_released()`（services_helpers.py）等放行文件，观察完再 `release(路径)`；不要写固定秒数的 sleep。
- 子进程要用到信号（SIGINT）：先在子进程里恢复默认处理，从后台 shell 起的 pytest 会让子进程继承"忽略 SIGINT"。
- 起子 pytest：环境里摘掉 PYTEST_XDIST_*（见 tests/tools/test_repo_fix5.py 的 child_env）。
- 必须串行的用例：标 `@pytest.mark.serial`（pyproject 登记，tests/conftest.py 把它接到 xdist 分组）；先看能不能改成不靠时序、不抢共用资源，加入条件与清单见 docs/decisions/2026-11-18-test-speed.md。

只设 PYTHONPATH 指向另一份源码（变异副本、别的检出）不够（H-10）：pyproject.toml 的 `[tool.pytest.ini_options] pythonpath = ["src"]` 会把本仓库的 src 排到前面，interfaces 的 `cli` 夹具也按测试文件所在仓库重设子进程的 PYTHONPATH。要对另一份源码跑测试，用含 pyproject.toml 与 tests 的完整副本、在副本根目录跑；或显式加 `-o pythonpath=<那份 src>`（只管 pytest 进程本身，管不到 cli 子进程）。两种都要核对实际导入位置（例如用一个 `-p` 插件在 pytest_sessionstart 打印 `pulseloop.kernel.state.__file__`）。

## 改动规则
- 夹具 events.jsonl 是 golden，改了内核导致回放结果变化要说明原因。
- tools/refresh_fixture_ids.py --check 只比 id，不比排版（store 写规范 JSON，工具写带空格 JSON，两者都算一致）。

## 现状
发行版保留引擎回归测试，剥离私人归档的索引核验，新增发行清单和文档检查。终端示例兼容中文路径。

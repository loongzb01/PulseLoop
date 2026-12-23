# PulseLoop

给任何模型看的入口，厂商中立。PulseLoop 是通用迭代 loop 引擎：得到一个可信的、看得见的 loop，任何人都可以设计；编码只是一个领域模板。

## 开发入口

从 [架构约束](ARCHITECTURE.md)、[分层登记](docs/architecture/components.yaml) 和目标层的 AGENTS.md 开始。贡献方式见 [CONTRIBUTING.md](CONTRIBUTING.md)。
内部设计决策、审计报告和运行现场不随发行版分发，文件中提及的历史编号只用于标识回归场景。

## 规则

1. 保留事件日志、输入与输出契约以及人工批准的语义。
2. 改动命令时同步 .agent/commands.yaml 和安装包中的命令清单。
3. 不在源码里写入登录信息、个人目录或真实项目数据。
4. 保持分层，使用 tools/check_layers.py 检查。
5. 发布前对照 README 在空目录中安装并回放示例。
6. 按层运行 tests，真实模型测试需要单独授权。
7. 秘密只从环境变量进；日志与产物里放行的环境值只记 digest，边界（短值、宿主基线变量、变更文件名不脱敏）见 ARCHITECTURE R21。

## 验证

在仓库根目录（整棵 tests 可一次收集；验收按层分跑、按层记数，层内并行）：

```
PYTHONPATH=src .venv/bin/python -m pytest -m "not external" tests/<层> -q -n <路数> --dist loadgroup
python3 tools/gen_types.py --check
python3 tools/refresh_fixture_ids.py --check
PYTHONPATH=src python3 tools/check_layers.py
PYTHONPATH=src .venv/bin/python evals/run_eval.py --model fake
git diff --check
```

`<层>` 取 contracts、kernel、runtime、services、authoring、interfaces、tools。推荐路数：contracts 不加 -n，kernel、tools 4，authoring 8，runtime、interfaces、services 12。去掉 `-n <路数> --dist loadgroup` 是串行，留作对照；两者结论不一致以串行为准。

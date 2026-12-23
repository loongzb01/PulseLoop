# Local state / 本地状态

| 位置 | 用途 | 生命周期 |
| --- | --- | --- |
| `~/.pulseloop/loops/` | 个人工作流和设计记录 | 由用户维护 |
| `<repo>/.pulseloop/runs/` | 事件、状态和运行产物 | 不要直接发布 |
| `~/.pulseloop/kimi/`、`~/.pulseloop/opencode/`、`~/.pulseloop/commandcode/` | 三个后端的隔离家目录：凭据与会话记录。位置可分别用 `PULSELOOP_KIMI_HOME`、`PULSELOOP_OPENCODE_HOME`、`PULSELOOP_COMMANDCODE_HOME` 覆盖（相对路径按当前目录解析），运行器与 gc 同口径（runtime/backends/base.py 的 backend_home） | 后端 CLI | 凭据不碰。gc 删除未被任何 events.jsonl 引用、原运行已结束或不存在、修改超过 `--days` 的会话目录；gc 要在设了同样覆盖变量的环境里跑，否则找的是默认位置。会话目录：kimi 在 `<家目录>/sessions/` 与 `<家目录>/.kimi-code/sessions/<项目>/` 下，opencode 在 `<家目录>/sessions/`、`<家目录>/.local/share/opencode/sessions/` 与 `…/opencode/storage/session/<项目>/` 下，commandcode 是 `<家目录>/.commandcode/projects/<项目>/*.jsonl`；opencode 的共享会话数据库（`.db`、`.sqlite`）只提示人工处理 |
| `~/.pulseloop/executors.json` | 可选的执行者配置 | 使用[模板](plans/2026-10-18-executors/executors.example.json)作为参考 |

这些目录可能包含敏感数据，不要将原始日志、会话或本地工作目录附在公开 issue 中。

## 可选 AIG 检查器

如需使用外部 Agent Impact Graph，设置 `PULSELOOP_AIG_ROOT` 指向单独安装的工具目录。默认查找 `~/.pulseloop/agent-impact-graph`。内置离线回放、普通命令检查和测试无需它。

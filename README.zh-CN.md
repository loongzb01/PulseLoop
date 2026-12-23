# PulseLoop · 通用智能体迭代引擎

[English](README.md) · [交互演示](https://loongzb01.github.io/PulseLoop/) · [架构说明](ARCHITECTURE.md)

用自然语言描述目标，选择不同模型执行和复核。程序负责检查可验证的条件，审批节点决定是否放行。每轮只有通过验收的候选结果才会成为下一轮的起点。

**快速体验**　需要 Python 3.12 和 Git。以下示例只回放测试事件，无需模型或 API 密钥。

```bash
git clone https://github.com/loongzb01/PulseLoop.git
cd PulseLoop
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
pulseloop demo evals/fixtures/coding_loop --speed 0
```

成功时最后一行 JSON 包含 `"status": "success"` 和 `"events": 27`。回放中的批准和发布来自测试记录，不修改你的分支。

以下是使用真实模型的进阶示例。实际运行可能产生费用。Git 工作区不提供系统级隔离，只在经过检查的仓库运行受信任的流程。参阅[使用边界](SECURITY.md)。

## 1. 前提

- git
- [uv](https://docs.astral.sh/uv/)（它会挑 Python 3.12+）
- Claude Code，已登录：用它来搭 loop
- loop 里的 AI 步骤要有人来做：默认交给 Codex（gpt-6.1-sol），要求 Codex 已登录；
  只有 Claude Code 也行，搭的时候说"AI 步骤用 claude"（见第 4 步）
- 还能换成 codex-cloud（OpenAI Codex Cloud 远程容器）、agy-cloud（Google Antigravity Cloud 远程智能体）、dsh、opencode、kimi、commandcode、agy（Google Antigravity CLI）、devin（Cognition Devin CLI）；各家能不能跑命令、只读、续接、选模型，凭据怎么给，
  见 [docs/architecture/layers/runtime.md](docs/architecture/layers/runtime.md) 的"执行者货架"表

## 2. 克隆与安装

```bash
git clone https://github.com/loongzb01/PulseLoop.git PulseLoop
```

```bash
cd PulseLoop && uv venv && uv pip install -e .
```

```bash
source .venv/bin/activate
```

**之后每开一个新终端都要先激活**：`source <你的克隆>/.venv/bin/activate`。确认用的是这一份：

```bash
which pulseloop
```

输出应以 `PulseLoop/.venv/bin/pulseloop` 结尾。如果是别的路径（比如 PATH 上装过旧版），
说明没激活；激活后再看，或者直接写全路径 `PulseLoop/.venv/bin/pulseloop`。

## 3. 接到 Claude Code

在 PulseLoop 目录里注册一次，用户级，所有项目都能用：

```bash
claude mcp add --scope user pulseloop -- "$PWD/.venv/bin/pulseloop" mcp
```

```bash
claude mcp list
```

应看到 `pulseloop: … - ✔ Connected`。不要往项目里放 `.mcp.json`。
注册写的是这份克隆的绝对路径；克隆挪了位置，先 `claude mcp remove --scope user pulseloop` 再重新注册。

只在你信任的目录里授权执行工具。运行前检查工作范围、审批要求与所选模型。

## 4. 在 Claude Code 里搭第一个 loop

准备一个要让 loop 改的 git 仓库（至少一次提交，目标分支如 `main` 的工作树是干净的）。
在这个仓库里打开 Claude Code，会话开始后直接发一条普通消息，例如：

> 用 pulseloop 这个 MCP 的工具，按它的说明走设计→确认→编译→填空→回读→保存的流程，帮我搭一个叫 calc_power 的 loop：给 calc 加 power 函数并补测试；AI 步骤用 claude；用 `python3 -m unittest` 验证，不过就带着原因回去重改，最多 2 次，还不过就问我；只许改 calc.py 和 test_calc.py，不联网；跑 1 轮；我批准后发布到 main；存到 ~/.pulseloop/loops/calc_power.json

把 `calc_power` 和冒号后的描述换成你的需求即可。create 提示词本身就是"服务器说明 + 你的描述"，
所以这条普通消息与斜杠入口等价，都会让 Claude Code 按同一套 MCP 说明走下面的流程。
斜杠写法仍可作为备选：输入 `/pulseloop` 后选 create（Tab 补全后是 `/mcp__pulseloop__create`）。
但桌面应用里的 chip 可能发不出去，斜杠参数也不能多行；遇到这些限制就使用上面的普通消息。

它会按这个顺序走，中间两次要你点头：

1. `design_check`：把描述整理成设计表给你看（步骤、谁来做、失败怎么办、边界、发布）
2. **你确认设计表**。核对两处：每一步的"谁来做"，写了"用 claude"就应显示 `backend=claude`
   （这是设计稿里每一步的 `with`，没写就是默认 codex）；"验证"一行要有对应的检查步骤，否则测试不会真的跑
3. `confirm_spec`：代码把设计编译成 loop，列出要填的空
4. `fill`：逐个填空（任务文字、检查命令、提问文字）
5. `validate`：校验
6. `readback`：逐步说明这个 loop 会怎么跑，**你再确认一次**
7. `save`：存到 `~/.pulseloop/loops/calc_power.json`，旁边是设计记录 `calc_power.json.design.json`

要改结构就让它 `revise_spec`，会回到第 1 步重新确认。
存到 `~/.pulseloop/loops/` 而不是仓库里，仓库保持干净，下一步才能发布。
保存后别手改 loop 文件。手改过的 loop 运行时会提醒：
"这个 loop 保存后被改过（与设计记录不一致），用 recompile 重编或在 Claude Code 里 revise_spec"；
没有设计记录的 loop 提醒"这个 loop 没走过设计和回读"。两种都照样能跑。

## 5. 跑

三种跑法任选其一：终端里的 TUI、终端里按名字起、在 Claude Code 里。

**终端**：在要改的仓库里（venv 已激活）

```bash
pulseloop tui
```

输入 `/` 回车列出 `~/.pulseloop/loops` 里的 loop，输入名字（`calc_power`）回车选中。
选中后屏幕列出这个 loop 声明的变量和当前值：要改哪一项就照表里的名字输入 `名字=值` 回车，改完输入空行起跑；
屏幕显示"这个 loop 没有变量"时（比如上面的 calc_power，需求已经写进步骤）直接输入空行起跑。
暂停时屏幕上有提问和按键：`y` 批准、`n` 驳回、`s` 停止运行。运行画面里 `q` 与 Ctrl+Q 都回入口；入口画面里 Ctrl+Q 退出。

**按名字**：存在 `~/.pulseloop/loops/` 里的 loop 可以按文件名（去掉 `.json`）起，不用写路径。`pulseloop loops` 列出全部。终端里（loop 声明了变量就每项加一个 `--var 名字=值`）：

```bash
pulseloop run --loop calc_power --repo . --wait
```

**Claude Code 里**：直接发普通消息：

> 用 pulseloop 的 run 工具跑 calc_power

loop 声明了变量时，在同一条消息里按变量名给出值。

它跑到暂停就停下，把进度和问题转述给你；你回答后它用 `resume` 接着跑。批准只能由你来答。
也可以输入 `/pulseloop` 后选 run-calc_power（Tab 补全后是 `/mcp__pulseloop__run-calc_power`）作为备选；
与 create 一样，桌面应用的 chip 可能发不出去，斜杠参数也不能多行。

## 6. 跑的时候看什么

- `run` 或 `resume` 带 `--wait` 时，运行期间会实时把事件转述行打到 stderr，包括节点开始；
  某个节点连续 5 分钟没有新事件时会打一行心跳，之后每 5 分钟重复。
- 到暂停或结束后，stderr 会给出状态、暂停问题和选项；返回的 JSON 里，`result.lines` 是这份日志的进度，
  `next` 给出可以直接执行的 `resume` 命令。
- 想另开终端看进度，把 `RUN_DIR` 换成返回的 `result.run_dir`：

```bash
pulseloop inspect RUN_DIR
```

- 进程中断后，从同一个运行目录接着跑：

```bash
pulseloop resume RUN_DIR --wait
```

- 不想占着终端：`run` 或 `resume` 带 `--detach`（不能与 `--wait` 同用），交给独立进程跑，起跑就返回运行目录，
  关掉终端也照跑；输出在 `RUN_DIR/runner.log`，进度用 `inspect` 看。回答暂停也可以这样交出去：

```bash
pulseloop resume RUN_DIR --action approve --pause-seq N --detach
```

## 7. 批准前看改动

暂停在"合并审阅"时，进度里有一行 `第 1 轮候选树 ce73d32，改了 2 个文件`。
在仓库里（TUI 开着就另开一个终端）：

```bash
git diff HEAD ce73d32
```

把 `ce73d32` 换成你看到的候选树。看过没问题再批准。

## 8. 跑完仓库里留下什么、怎么清

- 目标分支上多了发布提交，如 `pulseloop 20261015-024855-5b28b7 第 1 轮（builtin 接纳）`。这是结果，保留。
- `.pulseloop/`：运行日志，自带 `.gitignore`，`git status` 看不见。
- 运行定局后，工作树和本次运行的 `pl/` 分支自动清掉。两种情况会留着：
  - 暂停或中断、还没定局的运行：`.pulseloop/runs/…/workspace` 下的 git worktree 和分支 `pl/<loop 名>/<运行 id>`，接着跑要用；
  - 发布失败或 loop 没有发布目标：分支上有没发布出去的成果，引擎保留这个分支，并在终态提示里写明保留了哪个分支、为什么。

平时清理用 `gc`。先看清单，这一步什么都不删：

```bash
pulseloop gc --repo .
```

清单每一项写了处理方式和理由：过期的节点产物、已结束运行的工作树、提交已进入目标分支的 `pl/` 分支和没人引用的过期会话目录会删；
日志、loop 定义、活着的和暂停的运行都保留；带着未发布成果的分支列为"需手动处理"，并给出处理命令。看过没问题再真删：

```bash
pulseloop gc --repo . --apply
```

如果要删除全部痕迹，请先备份未发布成果和需要保留的运行记录。

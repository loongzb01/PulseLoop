#!/usr/bin/env python3
"""离线 kimi 回放：-p 吐真跑录下的 stream-json（kimi.jsonl，2026-10-16 从真跑 backend.jsonl 抄下的行），
按调用在隔离 HOME 里写会话的 wire.jsonl（事件形状对照真跑 wire：profile.bind/llm.request/usage.record/think/turn.ended）；
fork 子命令照真 kimi 的一行输出；命令参数与环境同时验证 adapter 的请求（隔离、agent 文件、续接、任务入口、effort 环境变量）。"""
import json
import os
import pathlib
import re
import sys
import time

args = sys.argv[1:]
home = pathlib.Path(os.environ["HOME"])
sessions = home / ".kimi-code" / "sessions" / "wd_fake_0123456789ab"
# 与创建层隔离：HOME 不是用户的家目录（由 adapter 换成 PulseLoop 专用目录），数据目录不许被变量指回去
assert home.name == "kimi-home", home
assert os.environ.get("KIMI_DISABLE_TELEMETRY") == "1" and os.environ.get("KIMI_CODE_NO_AUTO_UPDATE") == "1"
assert not [n for n in os.environ if n.startswith("XDG_") or n in ("KIMI_CODE_HOME", "KIMI_SHARE_DIR")], sorted(os.environ)
assert os.path.realpath(os.environ["PWD"]) == os.path.realpath(os.getcwd())


def wire(session):
    path = sessions / session / "agents" / "main" / "wire.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def record(path, *items):
    with path.open("a") as out:
        for item in items:
            out.write(json.dumps(item, ensure_ascii=False) + "\n")


def think(text):
    return {"type": "agent.message.appended", "message": {"message": {"role": "assistant", "content": [
        {"type": "think", "think": text, "reasoningKey": "reasoning_content"}]}}}


if args[:1] == ["fork"]:
    assert args[1:] == ["old-kimi-session"], args  # 续接一律先 fork，兄弟节点与重试互不看见
    # 上游会话：写 agent 创建，有一次带思考与用量的旧回合
    record(wire("session_forked"),
           {"type": "profile.bind", "profileName": "pulseloop-write", "modelAlias": "kimi-code/k3",
            "thinkingEffort": "high"},
           {"type": "turn.prompt", "turnId": 0},
           {"type": "llm.request", "model": "k3", "modelAlias": "kimi-code/k3", "thinkingEffort": "high"},
           think("上游的思考"),
           {"type": "usage.record", "model": "kimi-code/k3", "usageScope": "turn",
            "usage": {"inputOther": 9000, "output": 900, "inputCacheRead": 0, "inputCacheCreation": 0}},
           {"type": "turn.ended", "turnId": 0, "reason": "completed"})
    print("Forked to session_forked in 12ms")
    sys.exit(0)

assert args[-5:-1] == ["--output-format", "stream-json", "--skills-dir", args[-2]], args
skills = pathlib.Path(args[-2])
assert skills.is_dir() and not list(skills.iterdir()) and home in skills.parents, skills  # 空目录替掉 skills 自动发现
assert args[-1].startswith("--prompt="), args  # 连写：- 开头的任务不会被当成选项
task = args[-1][len("--prompt="):]
effort = os.environ.get("KIMI_MODEL_THINKING_EFFORT")
if "EFFORT=" in task:
    want = task.split("EFFORT=", 1)[1].split()[0]
    assert effort == want, (effort, task)  # 节点写了 effort 就必须经环境变量带进子进程
else:
    assert effort is None, effort  # 没写 effort 就不传这个变量
assert "--auto" not in args and "--yolo" not in args, args  # -p 不接受这两个
model = args[args.index("-m") + 1] if "-m" in args else ""
if args[0] == "--session":
    session, agent = args[1], "pulseloop-write"
    assert session == "session_forked", args
    assert "--agent-file" not in args, args  # kimi 不许 --agent-file 与 --session 同用
else:
    assert args[0] == "--agent-file", args
    text = pathlib.Path(args[1]).read_text()
    agent = re.search(r"^name: (\S+)$", text, re.M).group(1)
    tools = re.search(r"^tools: \[(.*)\]$", text, re.M).group(1).split(", ")
    assert "${base_prompt}" in text and "subagents: []" in text, text
    assert not {"Agent", "AgentSwarm", "AskUserQuestion", "Skill"} & set(tools), tools
    if task == "readonly" or "只返回 JSON" in task:
        assert agent == "pulseloop-read" and tools == ["Read", "Grep", "Glob"], (agent, tools)
    elif task == "offline":
        assert agent == "pulseloop-write-offline" and "WebSearch" not in tools and "Bash" in tools, (agent, tools)
    else:
        assert agent == "pulseloop-write" and {"Bash", "Edit", "Write", "WebSearch", "FetchURL"} <= set(tools), tools
    session = "session_fixture"
if task == "model":
    assert model == "kimi-code/k3", args
if task.startswith("任务：\n/goal"):
    task = "write"  # /goal 开头的任务已被 adapter 包了一层，不会触发建目标
if task == "timeout":
    time.sleep(60)
if task == "exit":
    print("Error: Session \"x\" was created under a different directory.", file=sys.stderr)
    sys.exit(1)
if task == "invalid":
    print("这不是 JSON")
    sys.exit(0)
if task in ("write", "judge_write") or task.startswith("-"):
    pathlib.Path("new.txt").write_text("hi")
if task != "nowire":
    path = wire(session)
    if args[0] == "--agent-file":
        record(path, {"type": "profile.bind", "profileName": "agent" if task == "wrongagent" else agent,
                      "modelAlias": model or "kimi-code/k3", "thinkingEffort": effort or "high"})
    # EFFORT_IGNORED 模拟环境变量没生效：请求仍按会话默认强度发出
    applied = "high" if "EFFORT_IGNORED" in task else (effort or "high")
    record(path, {"type": "turn.prompt", "turnId": 1},
           {"type": "llm.request", "model": "k3", "modelAlias": model or "kimi-code/k3", "thinkingEffort": applied},
           think("先看看目录"),
           {"type": "usage.record", "model": model or "kimi-code/k3", "usageScope": "turn",
            "usage": {"inputOther": 5000, "output": 40, "inputCacheRead": 300, "inputCacheCreation": 7}},
           think("用户只要 ok"),
           {"type": "usage.record", "model": model or "kimi-code/k3", "usageScope": "turn",
            "usage": {"inputOther": 400, "output": 2, "inputCacheRead": 5000, "inputCacheCreation": 0}},
           {"type": "turn.ended", "turnId": 1, "reason": "failed" if task == "failedturn" else "completed"})
fixture = pathlib.Path(__file__).resolve().with_name("kimi.jsonl").read_text()
for raw in fixture.splitlines():
    event = json.loads(raw)
    if event.get("type") == "session.resume_hint":
        event["session_id"] = session
        event["command"] = f"kimi -r {session}"
    if event["role"] == "assistant" and not event.get("tool_calls"):
        if task == "notext":
            continue
        if "只返回 JSON" in task or task == "judge_write":
            event["content"] = '{"verdict":"pass","reasons":["已核对"]}'
    print(json.dumps(event, ensure_ascii=False), flush=True)
if task == "noisy":
    print("kimi 插件警告：这不是 JSON")

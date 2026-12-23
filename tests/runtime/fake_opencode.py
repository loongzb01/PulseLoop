#!/usr/bin/env python3
"""离线 opencode 回放：run 吐真跑录下的 JSONL（opencode.jsonl），session export 按记下的调用拼会话记录；
命令参数与环境同时验证 adapter 的请求（隔离、只读、断网、续接、stdin）。"""
import json
import os
import pathlib
import re
import sys
import time

args = sys.argv[1:]
home = pathlib.Path(os.environ["HOME"])
sessions = home / "fake-sessions"
# 与创建层隔离：HOME 不是用户的家目录（由 adapter 换成 PulseLoop 专用目录），项目配置关掉，不认 XDG_*
assert home.name == "oc-home", home
assert os.environ.get("OPENCODE_DISABLE_PROJECT_CONFIG") == "1"
assert os.environ.get("OPENCODE_DISABLE_AUTOUPDATE") == "1"
assert not [name for name in os.environ if name.startswith("XDG_")], sorted(os.environ)
assert os.environ.get("OPENCODE_CONFIG") is None
assert os.path.realpath(os.environ["PWD"]) == os.path.realpath(os.getcwd())

if args[:3] == ["session", "export", "--standalone"]:
    session = args[3]
    record = json.loads((sessions / f"{session}.json").read_text())
    if record["task"] == "noexport":
        print("Error: Session not found", file=sys.stderr)
        sys.exit(1)
    messages = []
    if record["parent"]:  # fork 带着上游的旧消息：adapter 只能算最后一条 user 之后的
        parent = json.loads((sessions / f"{record['parent']}.json").read_text())
        messages += [{"type": "user"}, {"type": "assistant", "agent": parent["agent"],
                     "model": {"providerID": "deepseek", "id": "deepseek-flash"}, "cost": 9.0,
                     "content": [{"type": "reasoning", "text": "上游的思考"}, {"type": "text", "text": "ok"}],
                     "tokens": {"input": 9000, "output": 900, "reasoning": 90, "cache": {"read": 0, "write": 0}}},
                     {"type": "idle", "outcome": "succeeded"}]
    agent = "build" if record["task"] == "wrongagent" else record["agent"]
    provider, _, model = (record["model"] or "deepseek/deepseek-flash").partition("/")
    messages += [{"type": "agent-switched", "agent": agent}, {"type": "user"},
                 {"type": "assistant", "agent": agent, "model": {"providerID": provider, "id": model,
                                                                  "variant": record.get("variant", "default")},
                  # 真 export 的形状（DeepSeek 经 opencode 2.0.16）：思考是 content 里 type=reasoning 的块
                  "content": [{"type": "reasoning", "text": "The user says: only reply \"ok\", don't call any tools.",
                               "state": {"reasoningField": "reasoning_content"}}, {"type": "text", "text": "ok"}],
                  "cost": 0.00082245, "tokens": {"input": 5415, "output": 2, "reasoning": 15,
                                                 "cache": {"read": 300, "write": 7}}},
                 {"type": "idle", "outcome": "interrupted" if record["task"] == "interrupted" else "succeeded"}]
    print(json.dumps({"info": {"id": session, "agent": agent}, "messages": messages}))
    sys.exit(0)

assert args[:6] == ["run", "--standalone", "--format", "json", "--auto", "--agent"], args
agent = args[6]
assert agent in ("pulseloop-read", "pulseloop-write"), args
assert args[-1] == "--", args  # 后面没有位置参数：任务一律走 stdin，- 开头的任务也不会被当成选项
task = sys.stdin.read()
assert task, "任务必须从 stdin 来"
config = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
rules = {name: [(r["action"], r["resource"], r["effect"]) for r in spec["permissions"]]
         for name, spec in config["agents"].items()}
# 只读：先拒绝一切，再只放行读类工具（规则取最后一条匹配）
assert rules["pulseloop-read"] == [("*", "*", "deny"), ("read", "*", "allow"), ("grep", "*", "allow"),
                                   ("glob", "*", "allow")], rules
write_rules = rules["pulseloop-write"]
assert write_rules[0] == ("external_directory", "*", "deny") and ("subagent", "*", "deny") in write_rules
offline = ("webfetch", "*", "deny") in write_rules and ("websearch", "*", "deny") in write_rules
if task == "readonly" or "只返回 JSON" in task:
    assert agent == "pulseloop-read", args
else:
    assert agent == "pulseloop-write", args
if task == "online":
    assert not offline, write_rules
if task == "offline":
    assert offline, write_rules
model = args[args.index("-m") + 1] if "-m" in args else ""
# 强度是模型变体：任务里写 EFFORT=<档> 才带 #<档>；没写就不带
wanted = re.search(r"EFFORT=(\w+)", task)
model, _, variant = model.partition("#")
assert variant == (wanted.group(1) if wanted else ""), args
if "EFFORT_IGNORED" in task:
    variant = ""  # 模拟 opencode 认不出变体、照跑默认
if task == "model":
    assert model == "deepseek/deepseek-flash", args
parent = None
if "--session" in args:
    parent = args[args.index("--session") + 1]
    assert parent == "old-opencode-session", args
    assert "--fork" in args, args  # 续接一律 fork，兄弟节点与重试互不看见
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f"{parent}.json").write_text(json.dumps({"agent": "pulseloop-write", "model": "", "task": "", "parent": None}))
if task == "timeout":
    time.sleep(60)
if task == "exit":
    sys.exit(7)
if task == "invalid":
    print("这不是 JSON")
    sys.exit(0)
if task in ("write", "judge_write") or task.startswith("-"):
    pathlib.Path("new.txt").write_text("hi")
session = "forked-opencode-session" if parent else "fixture-opencode-session"
if task == "error":
    print(json.dumps({"type": "error", "timestamp": 1, "sessionID": session,
                      "error": {"type": "provider.no-route", "message": "Model unavailable: deepseek/x"}}))
    sys.exit(1)
# 额度用完：形状取自 opencode 源码的错误分类（provider.quota），未真实触发。OC_QUOTA 带恢复信息，OC_QUOTA_BARE 不带
quota_on = re.search(r"OC_QUOTA_ON=(\S+)", task)   # 只在这个模型上额度用完：同一任务换模型就能成功，测执行者切换用
if "OC_QUOTA" in task and not (quota_on and quota_on.group(1) != model):
    error = {"type": "provider.quota", "message": "Free usage exceeded, subscribe to Go", "status": 429}
    if "OC_QUOTA_BARE" not in task:
        error.update(resetAt="2026-10-19T16:53:20+08:00", retryAfter=90)
    print(json.dumps({"type": "step_start", "timestamp": 1, "sessionID": session, "part": {}}), flush=True)
    print(json.dumps({"type": "error", "timestamp": 2, "sessionID": session, "error": error}), flush=True)
    sys.exit(1)
# 真跑录下的失败流（2026-10-18）：Go key 过期（provider.auth 401）、隔离目录没登录 Go（provider.no-route）
REPLAYS = {"auth_expired": "opencode-auth-expired.jsonl", "unlogged": "opencode-unlogged.jsonl"}
if task in REPLAYS:
    if task == "unlogged":
        assert model.startswith("opencode-go/"), args
    for raw in pathlib.Path(__file__).resolve().with_name(REPLAYS[task]).read_text().splitlines():
        event = json.loads(raw)
        event["sessionID"] = session
        print(json.dumps(event, ensure_ascii=False), flush=True)
    sys.exit(1)
sessions.mkdir(parents=True, exist_ok=True)
(sessions / f"{session}.json").write_text(json.dumps({"agent": agent, "model": model, "task": task, "parent": parent,
                                                      "variant": variant or "default"}))
fixture = pathlib.Path(__file__).resolve().with_name("opencode.jsonl").read_text()
for raw in fixture.splitlines():
    event = json.loads(raw)
    event["sessionID"] = event["part"]["sessionID"] = session
    if event["type"] == "text":
        if task == "notext":
            continue
        if "只返回 JSON" in task or task == "judge_write":
            event["part"]["text"] = '{"verdict":"pass","reasons":["已核对"]}'
    print(json.dumps(event, ensure_ascii=False), flush=True)
if task == "noisy":
    print("opencode 插件警告：这不是 JSON")

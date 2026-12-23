#!/usr/bin/env python3
"""离线 codex JSONL 回放，命令参数同时验证 adapter 的请求。"""
import json
import os
import pathlib
import re
import sys
import time

args = sys.argv[1:]
assert args[0] == "exec"
# 与创建层隔离：新会话与 resume 都不读用户 config.toml，并关掉 plugins/apps
assert "--ignore-user-config" in args, args
assert {args[i + 1] for i, a in enumerate(args) if a == "--disable"} >= {"plugins", "apps"}, args
assert "mcp_servers" not in " ".join(args), args  # -c mcp_servers={} 清不掉已配服务，不许拿它冒充隔离
assert "--ignore-rules" in args, args  # 交互会话攒下的 allow 规则会让命令跑到沙箱外（I3）
configs = [args[i + 1] for i, a in enumerate(args) if a == "-c"]
assert "skills.include_instructions=false" in configs, args  # 不注入用户 skills 清单（I9）
assert 'approval_policy="never"' in configs
assert args[-2] == "--" and args[-1]  # task 前必须有 -- 分隔，- 开头的任务不能被当成选项
assert args[1] != "resume", args  # 续接一律 fork，兄弟节点与重试互不看见（I6）
task = args[-1]
if task == "-":  # 长任务走 stdin
    task = sys.stdin.read()
network = "sandbox_workspace_write.network_access=true" in configs
# 强度：任务里写 EFFORT=<档> 才带 model_reasoning_effort，且同名直传；没写就一条都不带
wanted = re.search(r"EFFORT=(\w+)", task)
efforts = [c for c in configs if c.startswith("model_reasoning_effort=")]
assert efforts == ([f'model_reasoning_effort="{wanted.group(1)}"'] if wanted else []), args
if args[1] == "fork":
    assert args[2] == "--json"
    session = args[-3]
    assert session == "old-codex-session", args
    if task == "readonly" or "只返回 JSON" in task:
        assert 'sandbox_mode="read-only"' in configs, args
else:
    assert args[1] == "--json"
    assert args[args.index("-C") + 1]  # 新会话必须带工作目录
    assert "--skip-git-repo-check" in args
    if task == "readonly" or "只返回 JSON" in task:
        assert args[args.index("-s") + 1] == "read-only", args
        assert not network, args
    elif task == "model":
        assert args[args.index("-m") + 1] == "some-model", args
if task == "online":
    assert network, args
if task == "offline":
    assert not network, args
if task == "timeout":
    time.sleep(60)
if task == "exit":
    sys.exit(7)
if task == "invalid":
    print("这不是 JSON")
    sys.exit(0)
if task in ("write", "judge_write") or task.startswith("-"):
    pathlib.Path("new.txt").write_text("hi")
if task == "turnfailed":
    print('{"type":"thread.started","thread_id":"fixture-codex-session"}')
    print('{"type":"turn.failed","error":{"message":"模型内部失败"}}')
    sys.exit(0)
noisy = task == "noisy"
forked = args[1] == "fork"
thread = "forked-codex-session" if forked else "fixture-codex-session"
fixture_name = "codex-error-recovery.jsonl" if task in ("recovered_error", "error_only") else "codex.jsonl"
fixture = pathlib.Path(__file__).resolve().with_name(fixture_name).read_text()
for raw in fixture.splitlines():
    event = json.loads(raw)
    if task == "error_only" and event["type"] not in ("thread.started", "error"):
        continue
    if event["type"] == "thread.started":
        event["thread_id"] = thread  # fork 得到新 thread
    if event["type"] == "item.completed" and event["item"].get("type") == "agent_message" and ('只返回 JSON' in task or task == "judge_write"):
        event["item"]["text"] = '{"verdict":"pass","reasons":["已核对"]}'
    if event["type"] == "item.completed" and event["item"].get("type") == "agent_message" and task == "nulltext":
        event["item"]["text"] = None
    if event["type"] == "turn.completed" and forked:
        # 真 codex：fork/resume 的 turn.completed.usage 是 thread 累计，含上游那一轮
        event["usage"] = {k: v * 2 for k, v in event["usage"].items()}
    print(json.dumps(event), flush=True)
home = os.environ.get("CODEX_HOME")
if home:  # 仿真 rollout：上游那轮的 turn_context/token_count 在前，本次的在最后一个 turn_context 之后
    day = pathlib.Path(home, "sessions/2026/10/14")
    day.mkdir(parents=True, exist_ok=True)
    one = {"input_tokens": 100, "cached_input_tokens": 40, "cache_write_input_tokens": 0, "output_tokens": 20}
    two = {k: v * 2 for k, v in one.items()}
    records = [{"type": "turn_context", "payload": {"model": "gpt-parent"}},
               {"type": "event_msg", "payload": {"type": "token_count",
                                                 "info": {"total_token_usage": one, "last_token_usage": one}}}]
    if forked:
        records += [{"type": "turn_context", "payload": {"model": "gpt-fake"}},
                    {"type": "event_msg", "payload": {"type": "token_count",
                                                      "info": {"total_token_usage": two, "last_token_usage": one}}}]
    else:
        records[0]["payload"]["model"] = "gpt-fake"
    day.joinpath(f"rollout-2026-10-14T00-00-00-{thread}.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records))
if noisy:
    print("codex 插件警告：这不是 JSON")

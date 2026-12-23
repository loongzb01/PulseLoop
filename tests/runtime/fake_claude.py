#!/usr/bin/env python3
"""离线 claude stream-json 回放，命令参数与环境同时验证 adapter 的请求。"""
import json
import os
import pathlib
import re
import sys
import time

assert "CLAUDECODE" not in os.environ  # 嵌套拒绝：adapter 必须剥掉
args = sys.argv[1:]
assert args[:5] == ["-p", "--output-format", "stream-json", "--verbose", "--permission-mode"]
assert args[5] == "acceptEdits"
# 与创建层隔离：每次调用（含 resume/只读）都只认空 MCP 配置、关斜杠命令
assert "--strict-mcp-config" in args, args
assert json.loads(args[args.index("--mcp-config") + 1]) == {"mcpServers": {}}, args
assert "--disable-slash-commands" in args, args
# settings 只读 project，不读 user/local；auto-memory 关掉（I4/I5）
assert args[args.index("--setting-sources") + 1] == "project", args
assert os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY") == "1"
if "--" in args:
    assert args[-2] == "--" and args[-1]  # task 前必须有 -- 分隔，- 开头的任务不能被当成选项
    task = args[-1]
else:  # 长任务不给位置参数，从 stdin 读
    task = sys.stdin.read()
denied = args[args.index("--disallowedTools") + 1].split(",") if "--disallowedTools" in args else []
# 只读（judge）收窄工具集、不放行任何东西；agent 只预先放行 Bash（long-runs），联网工具从不放行
if "--tools" in args:
    assert "--allowedTools" not in args, args
else:
    assert args[args.index("--allowedTools") + 1] == "Bash", args
    assert "Bash" not in denied, args
if "--resume" in args:
    assert args[args.index("--resume") + 2] == "--fork-session", args  # 续接一律 fork（I6）
if "只返回 JSON" in task:  # judge 一律只读（I11）
    assert args[args.index("--tools") + 1] == "Read,Glob,Grep", args
if task == "readonly":
    assert args[args.index("--tools") + 1] == "Read,Glob,Grep", args
    assert {"Write", "Edit", "NotebookEdit", "Bash"} <= set(denied), args
if task == "offline":
    assert {"WebFetch", "WebSearch"} <= set(denied), args
if task == "online":
    assert "WebFetch" not in denied, args
if task == "model":
    assert args[args.index("--model") + 1] == "some-model", args
# 强度：任务里写 EFFORT=<档> 才带 --effort，且同名直传；没写就不带
wanted = re.search(r"EFFORT=(\w+)", task)
assert (args[args.index("--effort") + 1] if "--effort" in args else None) == (wanted and wanted.group(1)), args
if task == "resume":
    assert args[args.index("--resume") + 1] == "old-claude-session", args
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
    print('{"type":"system","subtype":"init","session_id":"fixture-claude-session"}')
    print('{"type":"result","subtype":"error_during_execution","is_error":true,'
          '"session_id":"fixture-claude-session","result":"失败"}')
    sys.exit(0)
if task == "overloaded":
    print('{"type":"system","subtype":"init","session_id":"fixture-claude-session"}')
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "session_id": "fixture-claude-session",
                      "result": "API Error: overloaded " + "x" * 400}))
    sys.exit(0)
if task == "drift":
    print('{"type":"system","subtype":"init","session_id":"fixture-claude-session","model":"claude-test"}')
    # 类型漂移：字符串、bool、null、NaN 的 token 与字符串 cost 都要丢弃记 note，不否决节点（BK2/BK5）
    usage = {"input_tokens": "12", "output_tokens": True, "cache_read_input_tokens": None,
             "cache_creation_input_tokens": float("nan")}
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "fixture-claude-session",
                      "result": "done", "usage": usage, "total_cost_usd": "0.5"}))
    sys.exit(0)
if task == "float":
    pathlib.Path("new.txt").write_text("hi")
    print('{"type":"system","subtype":"init","session_id":"fixture-claude-session"}')
    print('{"type":"result","subtype":"success","is_error":false,"session_id":"fixture-claude-session",'
          '"result":"done","usage":{"input_tokens":1.5,"output_tokens":2}}')
    sys.exit(0)
noisy = task == "noisy"
fixture = pathlib.Path(__file__).resolve().with_name("claude.jsonl").read_text()
for raw in fixture.splitlines():
    event = json.loads(raw)
    if event["type"] == "result" and ('只返回 JSON' in task or task == "judge_write"):
        event["result"] = '{"verdict":"pass","reasons":["已核对"]}'
    print(json.dumps(event), flush=True)
if noisy:
    print("claude 插件警告：这不是 JSON")

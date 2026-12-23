#!/usr/bin/env python3
"""离线 command-code 回放：-p --output-format json 吐真跑录下的 NDJSON（commandcode.jsonl，2026-10-18 从真跑 call2 抄下，
去掉流式碎片与 nextState）；按任务文本触发各类失败；同时验证 adapter 的请求（隔离 HOME、config 种入、
工具白名单 mod、权限旗标、任务走 stdin、续接 fork、强度条目）。"""
import json
import os
import pathlib
import re
import sys
import time

args = sys.argv[1:]
if args[:1] == ["--version"]:
    assert "--no-auto-update" in args, args  # 查版本也不许触发 CLI 自带的后台升级
    print(os.environ.get("FAKE_CC_VERSION", "1.84.0"))
    sys.exit(int(os.environ.get("FAKE_CC_VERSION_EXIT", "0")))
home = pathlib.Path(os.environ["HOME"])
task = sys.stdin.read()
HEAD = args[:4]
assert HEAD == ["-p", "--output-format", "json", "--no-auto-update"], args
assert "--skip-onboarding" in args and "--no-skills" in args and "--max-turns" in args, args
# 隔离：HOME 不是用户的家目录；遥测/更新/定时器关；会把 CLI 指回别处的变量被摘掉
assert home.name == "cc-home", home
for name, value in (("DO_NOT_TRACK", "1"), ("OTEL_SDK_DISABLED", "true"), ("COMMANDCODE_SKIP_UPDATES", "1"),
                    ("COMMANDCODE_DISABLE_CRON", "1")):
    assert os.environ.get(name) == value, (name, os.environ.get(name))
leaked = [n for n in os.environ if n.startswith(("COMMANDCODE_", "COMMAND_CODE_", "CMD_"))
          and n not in ("COMMANDCODE_SKIP_UPDATES", "COMMANDCODE_DISABLE_CRON", "COMMAND_CODE_API_KEY")]
assert not leaked, leaked
assert os.path.realpath(os.environ["PWD"]) == os.path.realpath(os.getcwd())
# config 种入：taste 学习与遥测关
config = json.loads((home / ".commandcode/config.json").read_text())
assert config["tasteLearning"] is False and config["telemetry"] is False, config

mod = pathlib.Path(args[args.index("--mod") + 1])
assert mod.is_file() and "beforeToolCall" in mod.read_text() and home in mod.parents, mod
assert "--mod-option" not in args, args  # 工厂执行时选项还没生效：白名单与 ready 路径走环境变量
tools = os.environ["PULSELOOP_ALLOW"].split(",")
assert not {"agent", "ask_user_question", "taste", "vision", "activate_skill", "run_command"} & set(tools), tools
model = args[args.index("-m") + 1] if "-m" in args else ""
read_only = "--yolo" not in args
if task.strip().startswith("readonly") or "只返回 JSON" in task:
    assert read_only and set(tools) == {"read_file", "read_multiple_files", "read_directory", "glob", "grep",
                                         "get_diagnostics", "search_tools"}, (args, tools)
else:
    assert not read_only and {"edit_file", "write_file", "shell_command"} <= set(tools), (args, tools)
if task.strip().startswith("offline"):
    assert not {"web_fetch", "web_search"} & set(tools), tools
elif not read_only:
    assert {"web_fetch", "web_search"} <= set(tools), tools
assert "--dangerously-skip-permissions" not in args and "--permission-mode" not in args, args
assert "--effort" not in args and "--config" not in args, args  # 强度只经 config 种入；--effort/--config 会持久改配置

first = task.strip().split()[0] if task.strip() else ""
if first != "nomod":  # nomod 模拟 mod 导入失败：CLI 照常运行但不写 ready（fail-open 的真实表现）
    pathlib.Path(os.environ["PULSELOOP_READY"]).write_text("ready")

efforts = config.get("reasoningEffort", {})
want_effort = re.search(r"EFFORT=(\w+)", task)
if want_effort:
    assert efforts.get(model) == want_effort.group(1), (efforts, model)
else:
    assert model not in efforts, efforts  # 没写 effort 就清掉该模型的条目，上个节点的强度不漏过来
applied = "high" if "EFFORT_IGNORED" in task else (want_effort.group(1) if want_effort else "low")

session = "sess-new-0001"
if "--resume" in args:
    old = args[args.index("--resume") + 1]
    assert args[args.index("--resume") + 2] == "--fork-session", args
    assert old == "sess-old-0001", old
    session = old if task.strip().startswith("forkfail") else "sess-forked-0002"
    if task.strip().startswith("forkfail"):
        print("--fork-session failed: Source session not found. Resuming the original session.", file=sys.stderr)
else:
    assert "--fork-session" not in args, args


def result_line(subtype="error", error="", final="", code=1):
    print(json.dumps({"type": "result", "subtype": subtype, "usage": {"inputTokens": 0, "outputTokens": 0,
                      "cacheReadTokens": 0, "cacheWriteTokens": 0}, "durationMs": 3, "finalText": final,
                      "error": error}))
    sys.exit(code)


if first == "auth3":
    result_line(error='Error: Authentication failed. Please run "command-code login" first.', code=3)
if first == "credits10":
    result_line(error="Error: Insufficient credits for Command Code.\nBuy extra usage (https://x) or upgrade: https://y", code=10)
if first == "window5":
    result_line(error="Error: You've reached your 5-hour usage limit. Resets in 2h 30m (14:00).\nUpgrade for more.", code=5)
if first == "daily5":
    result_line(error="Error: You've reached today's limit on deepseek/deepseek-v4.1-flash. Resets in 1d 3h (Mon 09:00).", code=5)
if first == "nowindow5":
    result_line(error="Error: You've reached your weekly usage limit.\nUpgrade for more.", code=5)
if first == "rate5":
    result_line(error="Error: Rate limit exceeded. Please wait a moment and try again.", code=5)
if first == "spend4":
    result_line(error="Error: Your organization spend limit has been reached.", code=4)
if first == "loose5":  # 含 usage limit 字样但不是完整句式：是普通限流，不是额度
    result_line(error="Error: Rate limit exceeded. See your usage limit settings.", code=5)
if first == "loose5b":
    result_line(error="Error: You've reached the maximum number of requests per minute.", code=5)
if first == "cap4":
    result_line(error="Error: Tool usage cap reached for this plan.", code=4)
if first == "plan4":
    result_line(error="Error: deepseek/deepseek-v4.1-flash is no longer available. Pass -m <model> to pick another.", code=4)
if first == "conn6":
    result_line(error="Error: Unable to connect to the API. Please check your network connection.", code=6)
if first == "server7":
    result_line(error="Error: The API server encountered an error. Please try again later.", code=7)
if first == "max8":
    result_line(subtype="max_turns", final="partial", code=8)
if first == "nores9":
    result_line(error="Error: The model returned no response.", code=9)
if first == "boom1":
    print("some stderr", file=sys.stderr)
    sys.exit(1)
if first == "timeout":
    time.sleep(60)
if first == "invalid":
    print("这不是 JSON")
    sys.exit(0)
if first == "noresult":
    print(json.dumps({"type": "event", "event": {"type": "run_start", "sessionId": session}}))
    sys.exit(0)

if first in ("write", "bigcheck") or first.startswith("-") or first.startswith("任务："):
    pathlib.Path("new.txt").write_text("hi")
if first == "bigcheck":
    assert len(task.encode()) > 64 * 1024, len(task)  # 长任务也走 stdin，不进 argv
    assert all(len(a) < 4096 for a in args), "argv 不该带任务"

fixture = pathlib.Path(__file__).resolve().with_name("commandcode.jsonl").read_text()
final = '{"verdict":"pass","reasons":["已核对"]}' if "只返回 JSON" in task else "ok"
for raw in fixture.splitlines():
    obj = json.loads(raw)
    event = obj.get("event")
    text = raw
    if obj["type"] == "result":
        obj.update(sessionId=session, finalText=final)
        if first == "nousage":
            obj["usage"] = {"inputTokens": -5, "outputTokens": "x", "cacheReadTokens": 2, "cacheWriteTokens": 0}
        if first == "emptyfinal":
            obj["finalText"] = ""
        if first == "badsubtype":
            obj["subtype"] = "error"
        print(json.dumps(obj, ensure_ascii=False), flush=True)
        continue
    if event["type"] in ("tool_running", "tool_completed", "tool_update", "tool_errored") and event.get("toolName") not in tools:
        continue  # 录的是写 agent；白名单外的工具在真 CLI 里被 mod block（不会 running），回放时跳过
    if event["type"] == "run_start":
        event["sessionId"] = session
        print(json.dumps(obj, ensure_ascii=False), flush=True)
        if first == "badtool":  # mod 没拦住的白名单外工具：真的执行了
            print(json.dumps({"type": "event", "event": {"type": "tool_running", "toolCallId": "x", "toolName": "agent"}}), flush=True)
        continue
    if event["type"] == "model_request_end":
        event["effort"] = applied
        if first == "wrongmodel":
            event["model"] = "deepseek/deepseek-v4-pro"
        elif model:
            event["model"] = model
    if event["type"] == "run_end":
        event["result"]["finalText"] = final
    if event["type"] == "message_end" and event.get("content") and first == "noisy":
        print("command-code 插件警告：这不是 JSON", flush=True)
    print(json.dumps(obj, ensure_ascii=False), flush=True)

#!/usr/bin/env python3
"""离线 JSONL 回放，命令参数同时验证 adapter 的请求。"""
import json
import os
import pathlib
import sys
import time

args = sys.argv[1:]
if args == ["--profile", "headless", "--dump-config"]:  # 指定 model 时 adapter 先核对 dsh 自己配置的模型
    model = os.environ.get("FAKE_DSH_MODEL", "deepseek-flash")
    if model == "broken":
        print("- id: [未闭合")
        sys.exit(0)
    print("# == @deepseek-ai/dsh-base\n- id: plugin-manager\n  disabled: !!js '!ctx.get(''profileContext'')'")
    print(f"- id: agent-default-model\n  name: '@deepseek-ai/dsh-agent-default-model'\n  config:\n"
          f"    provider: deepseek-official\n    model: {model}")
    sys.exit(0)
assert args[:2] == ["headless", "--json"], args
# 选项（--permission-mode / --approval-policy / --add-dir / --session-id）都必须在 -- 之前（BK1/I1）
options = args[2:args.index("--")]
parsed_opts = {}
i = 0
while i < len(options):
    flag = options[i]
    assert flag in ("--permission-mode", "--approval-policy", "--add-dir", "--session-id"), args
    assert i + 1 < len(options), args
    parsed_opts.setdefault(flag, []).append(options[i + 1])
    i += 2
assert parsed_opts.get("--permission-mode") in (["read-only"], ["workspace-write"]), args
assert parsed_opts.get("--approval-policy") == ["never"], args
assert len(args) == args.index("--") + 2, args  # task 前必须有 -- 分隔，- 开头的任务不能被当成选项
task = args[-1]
if task == "-":  # 长任务走 stdin
    task = sys.stdin.read()
if "只返回 JSON" in task:
    assert parsed_opts["--permission-mode"] == ["read-only"], args
if task == "timeout":
    time.sleep(60)
if task == "exit":
    sys.exit(7)
if task == "invalid":
    print("这不是 JSON")
    sys.exit(0)
if task in ("write", "judge_write") or task.startswith("-"):
    pathlib.Path("new.txt").write_text("hi")
if task == "resume":
    assert parsed_opts.get("--session-id") == ["old-session"], args
if task == "turnfailed":
    print('{"type":"session","session_id":"old-session"}')
    print('{"type":"status","phase":"turn_end","reason":{"kind":"error"}}')
    print('{"type":"final","summary":"没干成"}')
    sys.exit(0)
noisy = task == "noisy"
fixture = pathlib.Path(__file__).resolve().with_name("dsh.jsonl").read_text()
for raw in fixture.splitlines():
    event = json.loads(raw)
    if event["type"] == "final" and ('只返回 JSON' in task or task == "judge_write"):
        event["text"] = '{"verdict":"pass","reasons":["已核对"]}'
    print(json.dumps(event), flush=True)
if noisy:
    print("dsh 插件警告：这不是 JSON")

#!/usr/bin/env python3
"""离线 agy stream-json 回放：agy*.jsonl 是 2026-12-04 三次真跑的 stdout（会话 id 与路径已脱敏）；同时核对 adapter 的命令行、环境与 stdin。"""
import json
import os
import pathlib
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
assert not [name for name in os.environ if name.startswith("ANTIGRAVITY_")], "外层 Antigravity 会话变量必须剥掉"
assert args[:3] == ["--output-format", "stream-json", "--disable-slash-commands"], args
read_only = "--dangerously-skip-permissions" not in args
if read_only:  # 只读：只加 --sandbox，不给自动批准，也不用 --mode
    assert args[3] == "--sandbox" and "--mode" not in args, args
else:
    assert args[3:6] == ["--mode", "accept-edits", "--dangerously-skip-permissions"], args
assert not [a for a in args[:-1] if a in ("-p", "--print", "--prompt") or a.startswith(("-p=", "--print", "--prompt"))], args
if args[-1].startswith("-p="):  # 2026-12-04 真跑核验过的连写形式（-p 是 --print 的短别名）
    task, stdin = args[-1][len("-p="):], None
    assert "--input-format" not in args, args
else:  # 长任务：stdin 一行 user 消息，不能再给 -p
    assert args[-2:] == ["--input-format", "stream-json"], args
    stdin = sys.stdin.read()
    [line] = stdin.splitlines()
    message = json.loads(line)
    assert message["event"] == "user" and message["message"]["role"] == "user", message
    task = message["message"]["content"]


def value(flag):
    return args[args.index(flag) + 1] if flag in args else None


model, effort, conversation = value("--model"), value("--effort"), value("--conversation")
if log := os.environ.get("AGY_FAKE_LOG"):
    pathlib.Path(log).write_text(json.dumps({"argv": args, "env": dict(os.environ), "cwd": os.getcwd(),
                                             "stdin": stdin, "task": task}, ensure_ascii=False))
if effort and model and model.rsplit("-", 1)[1] != effort:  # 真 agy 的启动期拒绝（二进制里的报错文字）
    print(f"--model {model} conflicts with --effort={effort}", file=sys.stderr)
    sys.exit(2)
if "只返回 JSON" in task:  # judge 一律只读
    assert read_only, args
key = task.split("\n", 1)[0]   # 特殊用例按首行认：judge 的提示词后面还拼着任务变量与上游输出


def events(name):
    return [json.loads(raw) for raw in (HERE / name).read_text(encoding="utf-8").splitlines()]


def replay(items, conv=None, response=None, reported=None):
    for event in items:
        body = event.get(event["event"], {})
        for holder in (event, body):
            if conv is not None and "conversation_id" in holder:
                holder["conversation_id"] = conv
        if event["event"] == "init" and (reported or model):
            body["model"] = reported or model
        if event["event"] == "result" and response is not None:
            body["response"] = response
        print(json.dumps(event, ensure_ascii=False), flush=True)


def fail(result, code=3, stderr=""):
    replay(events("agy.jsonl")[:3])
    print(json.dumps({"event": "result", "result": {"conversation_id": "00000000-0000-4000-8000-00000000a9e2",
                                                    "status": "ERROR", **result}}), flush=True)
    print("AGY_ERROR " + result.get("error", ""), flush=True)
    if stderr:
        print(stderr, file=sys.stderr)
    sys.exit(code)


if key in ("write", "-n write"):
    pathlib.Path("new.txt").write_text("hi")
if key == "timeout":
    time.sleep(60)
if key == "descendant":  # 后代留在同一 session 里拿着管道：超时要整会话回收
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    pathlib.Path(os.environ["AGY_FAKE_PID"]).write_text(str(child.pid))
    time.sleep(60)
if key == "exit":
    sys.exit(7)
if key == "invalid":
    print("这不是 JSON")
    sys.exit(0)
if key == "auth":
    print("Error: authentication required. Run 'agy' to log in.", file=sys.stderr)
    sys.exit(1)
if key == "quota":
    fail({"error": "RESOURCE_EXHAUSTED: You have exhausted your quota on this model. Please retry in 34s.",
          "finished_reason": "error", "usage": {"input_tokens": 10, "output_tokens": 2}})
if key == "quota-negative":
    fail({"error": "429 Too Many Requests: rate limit exceeded, retry in -5 seconds", "finished_reason": "error"})
if key == "quota-delay":
    fail({"error": 'RESOURCE_EXHAUSTED {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "120s"}',
          "finished_reason": "error"})
if key == "quota-stderr":  # 没有 result，只有退出码与 stderr
    print("Your AI credits balance is too low to continue.", file=sys.stderr)
    sys.exit(3)
if key == "failed":
    fail({"error": "the model request failed with an unspecified error", "finished_reason": "error"})
if key == "unknown-conversation":
    print(f'conversation "{conversation}" not found', file=sys.stderr)
    sys.exit(1)
if key == "readonly-denied":  # 真跑：只读时写文件被自动拒绝，result 仍是 SUCCESS 但 response 为空，退出 0
    replay(events("agy-readonly-denied.jsonl"))
    print('jetski: no output produced — a tool required the "write_file" permission that headless mode cannot prompt '
          "for, so it was auto-denied.", file=sys.stderr)
    sys.exit(0)
if key == "denied-but-answered":
    items = events("agy-readonly-denied.jsonl")
    replay(items, response='{"verdict":"pass","reasons":["只读了文件"]}')
    sys.exit(0)
if key == "empty":
    replay(events("agy.jsonl"), response="  \n")
    sys.exit(0)
if key == "partial":  # 回答被截断：finished_reason 非空即不是正常结束
    items = events("agy.jsonl")
    items[-1]["result"]["finished_reason"] = "print_timeout"
    replay(items)
    sys.exit(0)
if key == "noresult":
    replay(events("agy.jsonl")[:-1])
    sys.exit(0)
if key == "nosession":
    items = events("agy.jsonl")
    for event in items:
        event.pop("conversation_id", None)
        event.get(event["event"], {}).pop("conversation_id", None)
    replay(items)
    sys.exit(0)
if key == "noisy":
    print("Fetching available models...", flush=True)
if key == "badusage":
    items = events("agy.jsonl")
    items[-1]["result"]["usage"] = {"input_tokens": -1, "output_tokens": True, "cache_read_tokens": 10 ** 400,
                                    "total_tokens": 5}
    replay(items)
    sys.exit(0)
if key == "othermodel":
    replay(events("agy.jsonl"), reported="gemini-4-neon-medium")
    sys.exit(0)
if conversation:  # 续接：同一会话往下走（真跑 conversation_id 不变），result.usage 是整会话累计
    replay(events("agy-resume.jsonl"), conv=conversation)
    sys.exit(0)
replay(events("agy.jsonl"), response=f"收到 {len(task.encode('utf-8'))} 字节" if task.startswith("LONG") else None)

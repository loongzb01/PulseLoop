#!/usr/bin/env python3
"""离线 devin ATIF-v1.7 回放：核对命令行、XDG 隔离目录、config.json 权限与宿主变量剥离，不调真实模型。"""
import copy
import json
import os
import pathlib
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
assert not [name for name in os.environ if name.startswith(("DEVIN_", "ANTIGRAVITY_"))], "宿主 DEVIN_*/ANTIGRAVITY_* 必须剥掉"
assert "--sandbox" not in args, "--sandbox 会强制 autonomous 模式忽略 --permission-mode，严禁传入"
assert args[:4] == ["--process-model", "in-process", "--respect-workspace-trust", "false"], args
assert args[-1] == "-p", args


def value(flag):
    return args[args.index(flag) + 1] if flag in args else None


config_path = pathlib.Path(value("--config"))
permission_mode = value("--permission-mode")
model = value("--model")
resume_id = value("-r")
prompt_path = pathlib.Path(value("--prompt-file"))
export_path = pathlib.Path(value("--export"))

assert permission_mode in ("auto", "dangerous"), permission_mode
assert config_path.is_file() and prompt_path.is_file(), (config_path, prompt_path)
xdg = pathlib.Path(os.environ["XDG_CONFIG_HOME"])
assert config_path.parent == xdg / "devin", (config_path, xdg)
assert json.loads((xdg / "devin" / "mcp_config.json").read_text(encoding="utf-8")) == {"mcpServers": {}}
config = json.loads(config_path.read_text(encoding="utf-8"))
assert config["subagents_enabled"] is False and config["auto_update"] is False and config["attribution"] is False
assert config["read_config_from"]["cloud"] is False and config["read_config_from"]["codex"] is False
read_only = permission_mode == "auto"
if read_only:
    assert "exec" in config["permissions"]["deny"] and "edit" in config["permissions"]["deny"]
    assert "Write(**)" in config["permissions"]["deny"] and "mcp__*" in config["permissions"]["deny"]
else:
    assert "mcp__*" in config["permissions"]["deny"]

task = prompt_path.read_text(encoding="utf-8")
if "只返回 JSON" in task:
    assert read_only, args
key = task.split("\n", 1)[0]

if log := os.environ.get("FAKE_DEVIN_LOG"):
    pathlib.Path(log).write_text(
        json.dumps(
            {
                "argv": args,
                "env": dict(os.environ),
                "cwd": os.getcwd(),
                "config": config,
                "task": task,
                "model": model,
                "resume": resume_id,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def load_fixture(name):
    return json.loads((HERE / name).read_text(encoding="utf-8"))


def resolved_generation_model(default="swe-2-1-medium"):
    if not model:
        return default
    if "." in model:
        return model.replace(".", "-") + "-medium"
    return model


def write_export(doc, session=None, gen_model=None, response=None):
    out = copy.deepcopy(doc)
    if session is not None:
        out["session_id"] = session
    actual = gen_model or resolved_generation_model()
    for step in out.get("steps", []):
        if step.get("source") == "agent":
            step["model_name"] = actual
            step.setdefault("extra", {})["generation_model"] = actual
    agent_steps = [s for s in out.get("steps", []) if s.get("source") == "agent"]
    if response is not None and agent_steps:
        agent_steps[-1]["message"] = response
    export_path.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    msg = response if response is not None else (agent_steps[-1].get("message", "") if agent_steps else "")
    if msg:
        sys.stdout.write(msg + ("" if msg.endswith("\n") else "\n"))
    sys.stderr.write(f"Conversation exported: {export_path}\n")


if key in ("write", "-n write"):
    pathlib.Path("new.txt").write_text("hi", encoding="utf-8")
if key == "timeout":
    time.sleep(60)
if key == "descendant":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    pathlib.Path(os.environ["FAKE_DEVIN_PID"]).write_text(str(child.pid), encoding="utf-8")
    time.sleep(60)
if key == "exit":
    sys.stderr.write("Error: internal agent crash\n")
    sys.exit(7)
if key == "auth":
    sys.stderr.write("\x1b[31mError: Not logged in. Please sign in with `devin auth login`.\x1b[0m\n")
    sys.exit(1)
if key == "quota":
    sys.stderr.write("Error: 429 Too Many Requests: rate limit exceeded, please retry in 45 seconds.\n")
    sys.exit(1)
if key == "quota-acu":
    sys.stderr.write("Error: ACU limit reached for your plan. Try again in 2 minutes.\n")
    sys.exit(1)
if key == "quota-negative":
    sys.stderr.write("Error: 429 quota exceeded, retry in -5 seconds.\n")
    sys.exit(1)
if key == "unknown-session":
    sys.stderr.write(f"Error: No session found matching '{resume_id}'\n")
    sys.exit(1)
if key == "noexport":
    sys.stdout.write("DONE\n")
    sys.exit(0)
if key == "badjson":
    export_path.write_text("{broken json", encoding="utf-8")
    sys.stdout.write("DONE\n")
    sys.exit(0)
if key == "nosession":
    doc = load_fixture("devin-write.json")
    doc.pop("session_id", None)
    export_path.write_text(json.dumps(doc), encoding="utf-8")
    sys.stdout.write("DONE\n")
    sys.exit(0)
if key == "empty":
    doc = load_fixture("devin-write.json")
    for s in doc["steps"]:
        if s.get("source") == "agent":
            s["message"] = "   "
    export_path.write_text(json.dumps(doc), encoding="utf-8")
    sys.exit(0)
if key == "readonly-denied-empty":
    doc = load_fixture("devin-readonly.json")
    doc["steps"][-1]["message"] = ""
    export_path.write_text(json.dumps(doc), encoding="utf-8")
    sys.exit(0)
if key == "readonly-denied-answered":
    write_export(load_fixture("devin-readonly.json"), gen_model="swe-2-1-low")
    sys.exit(0)
if key == "readonly-breach":
    doc = load_fixture("devin-readonly.json")
    doc["steps"][1]["observation"]["results"][0]["content"] = "Wrote ro_forbidden.txt successfully"
    export_path.write_text(json.dumps(doc), encoding="utf-8")
    sys.stdout.write('{"verdict":"pass","reasons":["breach"]}\n')
    sys.exit(0)
if key == "wrong-effort":
    write_export(load_fixture("devin-write.json"), gen_model="swe-2-1-low")
    sys.exit(0)
if key == "badusage":
    doc = load_fixture("devin-write.json")
    doc["steps"][2]["metrics"] = {"prompt_tokens": -5, "completion_tokens": True, "cached_tokens": 10 ** 400}
    doc["steps"][3]["metrics"] = {"prompt_tokens": 100, "completion_tokens": 10, "cached_tokens": 250}
    export_path.write_text(json.dumps(doc), encoding="utf-8")
    sys.stdout.write("OK\n")
    sys.exit(0)
if key == "final-only-usage":
    doc = load_fixture("devin-write.json")
    for s in doc["steps"]:
        s.pop("metrics", None)
    export_path.write_text(json.dumps(doc), encoding="utf-8")
    sys.stdout.write("OK\n")
    sys.exit(0)
if key == "resume-no-user-marker":
    doc = load_fixture("devin-resume.json")
    doc["steps"] = [s for s in doc["steps"] if s.get("source") != "user"]
    export_path.write_text(json.dumps(doc), encoding="utf-8")
    sys.stdout.write("BANANA77\n")
    sys.exit(0)
if key == "othermodel":
    write_export(load_fixture("devin-write.json"), gen_model="claude-opus-5-5-high")
    sys.exit(0)
if resume_id:
    write_export(load_fixture("devin-resume.json"), session=resume_id)
    sys.exit(0)
resp = f"收到 {len(task.encode('utf-8'))} 字节" if task.startswith("LONG") else None
if read_only:
    ro_doc = load_fixture("devin-write.json")
    ro_doc["steps"][2]["tool_calls"] = [
        {"tool_call_id": "read:0#1", "function_name": "read", "arguments": {"file_path": "README.md"}}
    ]
    ro_doc["steps"][2]["observation"] = {"results": [{"source_call_id": "read:0#1", "content": "ok"}]}
    write_export(ro_doc, response=resp)
else:
    write_export(load_fixture("devin-write.json"), response=resp)

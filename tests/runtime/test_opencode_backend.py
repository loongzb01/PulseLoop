"""opencode backend 的离线回放与 dsh 的 model 核对：假可执行吐真跑录下的 JSONL，不发真实请求。"""
import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from pulseloop.kernel import events, types
from pulseloop.runtime.backends import opencode as opencode_module
from pulseloop.runtime.backends.dsh import DshBackend
from pulseloop.runtime.backends.opencode import OpencodeBackend
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.supervisor import ProcResult
from pulseloop.runtime.support import RuntimeFailure

ROOT = Path(__file__).resolve().parents[2]
KEY = "sk-fake-deepseek-value"


@pytest.fixture
def oc_home(monkeypatch, tmp_path):
    home = tmp_path / "oc-home"
    monkeypatch.setenv("PULSELOOP_OPENCODE", str(ROOT / "tests/runtime/fake_opencode.py"))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(home))
    monkeypatch.setenv("DEEPSEEK_API_KEY", KEY)
    return home


def node(context, kind, params, inputs=None, network=True):
    params = {"backend": "opencode", "model": "deepseek/deepseek-flash", "env": ["DEEPSEEK_API_KEY"], **params}
    ctx = context(kind, params, inputs)
    ctx.env = {"DEEPSEEK_API_KEY": KEY}
    return replace(ctx, loop={"nodes": {}, "boundary": {"network": network}})


def checked(ctx):
    result, progress = asyncio.run(run(ctx))
    assert types.validate("result", result) == []
    for payload in progress:
        event = events.make("node_progress", run_id="test", ts=result["started_at"], round=1,
                            branch="main", node=ctx.node_id, attempt=ctx.attempt, payload=payload)
        event["seq"] = 1
        assert types.validate("event", event) == []
    return result, progress


def capture(monkeypatch, stdout_lines, export=None):
    """替身 run_process：记下每次调用的 argv/env/stdin；run 喂给定 stdout 行，session export 回给定记录。"""
    calls = []

    async def fake(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
        calls.append({"argv": argv, "env": env, "stdin_text": stdin_text, "cwd": cwd})
        if argv[1:3] == ["session", "export"]:
            body = json.dumps(export) if export is not None else ""
            return ProcResult(0 if export is not None else 1, body, "", False, False, 0.1)
        for line in stdout_lines:
            await on_line("stdout", json.dumps(line))
        return ProcResult(0, "", "", False, False, 0.1)
    monkeypatch.setattr(opencode_module, "run_process", fake)
    monkeypatch.setenv("PULSELOOP_OPENCODE", sys.executable)
    return calls


OK = [{"type": "step_start", "sessionID": "s-new", "part": {}},
      {"type": "text", "sessionID": "s-new", "part": {"text": "ok"}}]


def record(agent="pulseloop-write", outcome="succeeded"):
    return {"info": {"id": "s-new"}, "messages": [
        {"type": "user"}, {"type": "assistant", "agent": agent, "model": {"providerID": "deepseek", "id": "deepseek-flash"},
                           "cost": 0.5, "tokens": {"input": 10, "output": 2, "reasoning": 3, "cache": {"read": 100, "write": 1}}},
        {"type": "idle", "outcome": outcome}]}


# ---- 新会话：回放、用量取会话记录、实际模型 ----

def test_agent_new_session(context, oc_home, repo, tmp_path):
    result, progress = checked(node(context, "agent", {"task": "write"}))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["session_id"] == "fixture-opencode-session"
    assert result["output"]["summary"] == "ok"
    assert (repo / "new.txt").read_text() == "hi"
    assert result["call"]["model"] == "deepseek/deepseek-flash"
    usage = result["usage"]
    # input 不含缓存；reasoning 并入 output；total 四项相加（与 claude 同口径）
    assert usage["input_tokens"] == 5415 and usage["output_tokens"] == 17
    assert usage["cache_read_tokens"] == 300 and usage["cache_write_tokens"] == 7
    assert usage["total_tokens"] == 5415 + 17 + 300 + 7 and usage["currency"] == "USD"
    assert {"session_id": "fixture-opencode-session"} in progress
    assert (oc_home / "fake-sessions/fixture-opencode-session.json").exists()  # 会话库在隔离 HOME 里
    # export 里 type=reasoning 的块原样进 reasoning.txt；事件只记 digest 与字节数，summary 不含它
    reasoning = (tmp_path / "run/nodes/r1/test.1/reasoning.txt").read_text()
    assert reasoning == 'The user says: only reply "ok", don\'t call any tools.'
    assert f"思考内容落产物 reasoning.txt：{events.digest(reasoning)}，{len(reasoning.encode())} 字节" in \
        [p.get("note") for p in progress]
    assert "only reply" not in json.dumps(progress) and "only reply" not in json.dumps(result)


def test_argv_env_and_stdin(monkeypatch, tmp_path):
    calls = capture(monkeypatch, OK, record())
    home = tmp_path / "iso"
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(home))
    env = {"PATH": "/usr/bin", "HOME": "/Users/someone", "TMPDIR": "/tmp", "DEEPSEEK_API_KEY": KEY,
           "XDG_CONFIG_HOME": "/Users/someone/.config", "OPENCODE_CONFIG": "/Users/someone/oc.json"}
    result = asyncio.run(OpencodeBackend().run("-n 带 \"引号\" 的任务", tmp_path, env, model="deepseek/deepseek-flash",
                                               system="系统话"))
    run_call, export_call = calls
    assert run_call["argv"][1:] == ["run", "--standalone", "--format", "json", "--auto", "--agent", "pulseloop-write",
                                    "-m", "deepseek/deepseek-flash", "--"]
    # 任务原样走 stdin（位置参数含空格时 opencode 会加引号转义），system 前置进任务
    assert run_call["stdin_text"] == "系统要求：\n系统话\n\n任务：\n-n 带 \"引号\" 的任务"
    child = run_call["env"]
    assert child["HOME"] == str(home) and home.is_dir()
    assert child["DEEPSEEK_API_KEY"] == KEY and child["PWD"] == str(tmp_path)
    assert child["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1" and child["OPENCODE_DISABLE_AUTOUPDATE"] == "1"
    assert "XDG_CONFIG_HOME" not in child and "OPENCODE_CONFIG" not in child
    assert export_call["argv"][1:] == ["session", "export", "--standalone", "s-new"] and export_call["env"] == child
    assert result.session_id == "s-new" and result.summary == "ok" and result.model == "deepseek/deepseek-flash"
    assert result.reasoning == ""  # 会话记录里没有 reasoning 块就是空，不另造
    assert result.usage["cost"] == 0.5 and result.usage["output_tokens"] == 5


def test_default_home_under_user_home(monkeypatch, tmp_path):
    calls = capture(monkeypatch, OK, record())
    monkeypatch.delenv("PULSELOOP_OPENCODE_HOME", raising=False)
    asyncio.run(OpencodeBackend().run("任务", tmp_path, {"HOME": str(tmp_path / "user")}))
    assert calls[0]["env"]["HOME"] == str(tmp_path / "user/.pulseloop/opencode")
    assert "-m" not in calls[0]["argv"]  # 不传 model 就用 opencode 自己的默认


@pytest.mark.parametrize("read_only,network", [(False, True), (False, False), (True, True)])
def test_permission_rules(monkeypatch, tmp_path, read_only, network):
    calls = capture(monkeypatch, OK, record("pulseloop-read" if read_only else "pulseloop-write"))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "iso"))
    asyncio.run(OpencodeBackend().run("任务", tmp_path, {"TMPDIR": "/tmp"}, read_only=read_only, network=network))
    argv, env = calls[0]["argv"], calls[0]["env"]
    assert argv[argv.index("--agent") + 1] == ("pulseloop-read" if read_only else "pulseloop-write")
    agents = json.loads(env["OPENCODE_CONFIG_CONTENT"])["agents"]
    write = [(r["action"], r["resource"], r["effect"]) for r in agents["pulseloop-write"]["permissions"]]
    assert write[0] == ("external_directory", "*", "deny")
    assert ("external_directory", str(tmp_path / "iso/.local/share/opencode/*"), "allow") in write
    assert ("question", "*", "deny") in write and ("subagent", "*", "deny") in write
    assert (("webfetch", "*", "deny") in write) == (not network)
    read = [(r["action"], r["effect"]) for r in agents["pulseloop-read"]["permissions"]]
    assert read == [("*", "deny"), ("read", "allow"), ("grep", "allow"), ("glob", "allow")]


@pytest.mark.parametrize("network,task", [(True, "online"), (False, "offline")])
def test_agent_passes_boundary_network(context, oc_home, network, task):
    result, _ = checked(node(context, "agent", {"task": task}, network=network))
    assert result["status"] == "ok", result.get("error")


# ---- judge 只读 ----

def test_cli_judge_is_read_only(context, oc_home, repo):
    result, _ = checked(node(context, "judge", {"prompt": "审查"}))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["verdict"] == "pass"
    assert result["call"]["model"] == "deepseek/deepseek-flash"


# ---- 续接：fork，用量只算本次 ----

def test_resume_forks_and_counts_this_turn(context, oc_home, tmp_path):
    result, _ = checked(node(context, "agent", {"task": "resume", "session_from": "plan"},
                             {"plan": {"session_id": "old-opencode-session"}}))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["session_id"] == "forked-opencode-session"
    assert result["usage"]["input_tokens"] == 5415 and result["usage"]["cost"] < 1  # 上游旧消息的 9000/9.0 不计
    assert "上游的思考" not in (tmp_path / "run/nodes/r1/test.1/reasoning.txt").read_text()  # 思考也只算本次


# ---- 失败分类 ----

def test_missing_credential_named(context, oc_home):
    ctx = node(context, "agent", {"task": "write", "env": []})
    result, _ = checked(ctx)
    assert result["status"] == "failed" and result["error"]["kind"] == "provider_error"
    assert "DEEPSEEK_API_KEY" in result["error"]["message"]


def test_model_must_name_provider(oc_home, tmp_path):
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, model="deepseek-flash"))
    assert caught.value.error["kind"] == "backend_error" and "provider/model" in caught.value.error["message"]


@pytest.mark.parametrize("task,kind,fragment", [
    ("error", "backend_error", "Model unavailable"),
    ("exit", "backend_error", ""),
    ("invalid", "invalid_output", "非 JSON"),
    ("notext", "invalid_output", "缺回答文本"),
    ("wrongagent", "backend_error", "没用上 pulseloop-write"),
    ("interrupted", "backend_error", "interrupted"),
])
def test_failures_classified(context, oc_home, task, kind, fragment):
    result, _ = checked(node(context, "agent", {"task": task}))
    assert result["status"] == "failed", result
    assert result["error"]["kind"] == kind and fragment in result["error"]["message"], result["error"]


def test_rejected_agent_still_keeps_reasoning(context, oc_home, tmp_path):
    result, _ = checked(node(context, "agent", {"task": "wrongagent"}))
    assert result["status"] == "failed"
    assert (tmp_path / "run/nodes/r1/test.1/reasoning.txt").read_text().startswith("The user says")


def test_export_unavailable_only_warns(context, oc_home):
    result, progress = checked(node(context, "agent", {"task": "noexport"}))
    assert result["status"] == "ok", result.get("error")
    assert any("session export" in p.get("note", "") for p in progress)
    assert result["call"]["model"] == "deepseek/deepseek-flash"  # 读不到会话记录：后端没报实际模型，保留参数里的 model（P2）


def test_noise_after_result_only_warns(context, oc_home):
    result, progress = checked(node(context, "agent", {"task": "noisy"}))
    assert result["status"] == "ok", result.get("error")
    assert any("非 JSON 杂音" in p.get("note", "") for p in progress)


def test_error_then_completed_step_warns_and_returns(monkeypatch, tmp_path):
    message = "Reconnecting... 2/5 (request timed out)"
    error = {"type": "error", "sessionID": "s-new", "error": {"message": message}}
    capture(monkeypatch, [error, *OK], record())
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "iso"))
    seen = []
    result = asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, on_event=seen.append))
    assert result.summary == "ok"
    warning = f"opencode 途中报告 1 次 error，已恢复：{events.digest(message)}"
    assert {"type": "warning", "message": warning} in seen
    assert all(message not in e.get("message", "") for e in seen if e.get("type") == "warning")


def test_timeout_reclaims(context, oc_home):
    ctx = node(context, "agent", {"task": "timeout"})
    ctx = replace(ctx, node_def={**ctx.node_def, "timeout_seconds": 1})
    result, _ = checked(ctx)
    assert result["status"] == "failed" and result["error"]["kind"] == "timeout"


def test_long_task_and_dash_task_through_stdin(context, oc_home, repo):
    ctx = replace(node(context, "agent", {"task": "-n write"}), retry_note="理由" * 40_000)
    result, _ = checked(ctx)
    assert result["status"] == "ok", result.get("error")
    assert (repo / "new.txt").exists()


def test_usage_drift_not_fatal(monkeypatch, tmp_path):
    bad = record()
    bad["messages"][1]["tokens"] = {"input": "many", "output": 2, "reasoning": True, "cache": {"read": -1}}
    bad["messages"][1]["cost"] = float("nan")
    capture(monkeypatch, OK, bad)
    seen = []
    result = asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, on_event=seen.append))
    assert result.usage["output_tokens"] == 2 and "cost" not in result.usage
    assert any(e.get("type") == "warning" and "input" in e["message"] for e in seen)


# ---- dsh：没有模型开关，只放行它自己配置的模型 ----

def test_dsh_model_equal_to_configured_runs(fake_dsh, repo):
    result = asyncio.run(DshBackend().run("write", repo, {"FAKE_DSH_MODEL": "deepseek-flash"}, model="deepseek-flash"))
    assert result.summary and result.model == "deepseek-flash"


def test_dsh_model_mismatch_names_both(fake_dsh, repo):
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(DshBackend().run("write", repo, {"FAKE_DSH_MODEL": "deepseek-flash"}, model="deepseek-v4-flash"))
    assert caught.value.error["kind"] == "backend_error"
    assert "deepseek-v4-flash" in caught.value.error["message"] and "deepseek-flash" in caught.value.error["message"]
    assert not (repo / "new.txt").exists()  # 核对在跑任务之前


def test_dsh_unreadable_config_refuses(fake_dsh, repo):
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(DshBackend().run("write", repo, {"FAKE_DSH_MODEL": "broken"}, model="deepseek-flash"))
    assert "读不出本机 dsh 配置的模型" in caught.value.error["message"]


def test_dsh_without_model_skips_check(fake_dsh, repo):
    result = asyncio.run(DshBackend().run("write", repo, {"FAKE_DSH_MODEL": "broken"}))
    assert result.model == ""

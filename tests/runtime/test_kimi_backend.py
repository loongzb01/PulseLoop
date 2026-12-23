"""kimi backend 的离线回放：假可执行吐真跑录下的 stream-json（kimi.jsonl 是真跑 backend.jsonl 的抄写）、按调用写 wire.jsonl，不发真实请求。"""
import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from pulseloop.kernel import events, types
from pulseloop.kernel.events import digest
from pulseloop.runtime.backends import kimi as kimi_module
from pulseloop.runtime.backends.kimi import KimiBackend
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.supervisor import ProcResult
from pulseloop.runtime.support import RuntimeFailure

ROOT = Path(__file__).resolve().parents[2]


def logged_in(home):
    (home / ".kimi-code").mkdir(parents=True, exist_ok=True)
    (home / ".kimi-code/config.toml").write_text('default_model = "kimi-code/k3"\n')
    return home


@pytest.fixture
def kimi_home(monkeypatch, tmp_path):
    home = logged_in(tmp_path / "kimi-home")
    monkeypatch.setenv("PULSELOOP_KIMI", str(ROOT / "tests/runtime/fake_kimi.py"))
    monkeypatch.setenv("PULSELOOP_KIMI_HOME", str(home))
    return home


def node(context, kind, params, inputs=None, network=True):
    params = {"backend": "kimi", "model": "kimi-code/k3", **params}
    ctx = context(kind, params, inputs)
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


def capture(monkeypatch, tmp_path, stdout_lines, fork_stdout="Forked to session_new in 5ms\n"):
    """替身 run_process：记下每次调用的 argv/env；fork 回给定一行，-p 喂给定 stdout 行。"""
    calls = []

    async def fake(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
        calls.append({"argv": argv, "env": env, "stdin_text": stdin_text})
        if argv[1] == "fork":
            return ProcResult(0, fork_stdout, "", False, False, 0.1)
        for line in stdout_lines:
            await on_line("stdout", json.dumps(line))
        return ProcResult(0, "", "", False, False, 0.1)
    monkeypatch.setattr(kimi_module, "run_process", fake)
    monkeypatch.setenv("PULSELOOP_KIMI", sys.executable)
    monkeypatch.setenv("PULSELOOP_KIMI_HOME", str(logged_in(tmp_path / "iso")))
    return calls


OK = [{"role": "assistant", "content": "ok"},
      {"role": "meta", "type": "session.resume_hint", "session_id": "session_new"}]


# ---- 新会话：回放、用量取 wire、实际模型、思考落产物 ----

def test_agent_new_session(context, kimi_home, repo, tmp_path):
    result, progress = checked(node(context, "agent", {"task": "write"}))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["session_id"] == "session_fixture"
    assert result["output"]["summary"] == "ok"  # 带工具调用的那条 assistant 不算回答
    assert (repo / "new.txt").read_text() == "hi"
    assert result["call"]["model"] == "kimi-code/k3"
    usage = result["usage"]
    # inputOther 不含缓存；两次请求累加；total 四项相加
    assert usage["input_tokens"] == 5400 and usage["output_tokens"] == 42
    assert usage["cache_read_tokens"] == 5300 and usage["cache_write_tokens"] == 7
    assert usage["total_tokens"] == 5400 + 42 + 5300 + 7 and "cost" not in usage
    assert {"session_id": "session_fixture"} in progress
    # 思考内容原样进 reasoning.txt；事件只记 digest 与字节数，输出里没有
    reasoning = (tmp_path / "run/nodes/r1/test.1/reasoning.txt").read_text()
    assert reasoning == "先看看目录\n\n用户只要 ok" and "reasoning.txt" in result["artifacts"]
    notes = [p["note"] for p in progress if "note" in p]
    assert f"思考内容落产物 reasoning.txt：{digest(reasoning)}，{len(reasoning.encode())} 字节" in notes
    assert "先看看目录" not in json.dumps(progress, ensure_ascii=False)
    assert "先看看目录" not in json.dumps(result, ensure_ascii=False)
    assert (kimi_home / ".kimi-code/sessions/wd_fake_0123456789ab/session_fixture").is_dir()  # 会话库在隔离 HOME 里


def test_argv_env_and_agent_files(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    home = tmp_path / "iso"
    env = {"PATH": "/usr/bin", "HOME": "/Users/someone", "KIMI_CODE_HOME": "/Users/someone/.kimi-code",
           "KIMI_SHARE_DIR": "/Users/someone/.kimi", "XDG_CONFIG_HOME": "/Users/someone/.config"}
    result = asyncio.run(KimiBackend().run("-n 带 \"引号\" 的任务", tmp_path, env, model="kimi-code/k3", system="系统话"))
    (call,) = calls
    agent_file = home / "pulseloop/pulseloop-write.md"
    assert call["argv"][1:] == ["--agent-file", str(agent_file), "-m", "kimi-code/k3", "--output-format", "stream-json",
                                "--skills-dir", str(home / "pulseloop/no-skills"),
                                "--prompt=系统要求：\n系统话\n\n任务：\n-n 带 \"引号\" 的任务"]
    assert call["stdin_text"] is None
    child = call["env"]
    assert child["HOME"] == str(home) and child["PWD"] == str(tmp_path)
    assert child["KIMI_DISABLE_TELEMETRY"] == "1" and child["KIMI_CODE_NO_AUTO_UPDATE"] == "1"
    assert not {"KIMI_CODE_HOME", "KIMI_SHARE_DIR", "XDG_CONFIG_HOME"} & set(child)
    text = agent_file.read_text()
    assert text.startswith("---\nname: pulseloop-write\n") and text.endswith("---\n${base_prompt}\n")
    assert "tools: [Read, Write, Edit, Grep, Glob, Bash, ReadMediaFile, TodoList, TaskList, TaskOutput, TaskStop, " \
           "WaitFor, WebSearch, FetchURL]" in text
    assert result.session_id == "session_new" and result.summary == "ok"
    assert result.reasoning == "" and result.model == ""  # 没有 wire 就只告警


@pytest.mark.parametrize("read_only,network,name,tools", [
    (True, True, "pulseloop-read", "Read, Grep, Glob"),
    (False, False, "pulseloop-write-offline",
     "Read, Write, Edit, Grep, Glob, Bash, ReadMediaFile, TodoList, TaskList, TaskOutput, TaskStop, WaitFor"),
])
def test_read_only_and_offline_agent_files(monkeypatch, tmp_path, read_only, network, name, tools):
    calls = capture(monkeypatch, tmp_path, OK)
    asyncio.run(KimiBackend().run("任务", tmp_path, {}, read_only=read_only, network=network))
    path = Path(calls[0]["argv"][2])
    assert path.name == f"{name}.md" and f"tools: [{tools}]" in path.read_text()
    assert "-m" not in calls[0]["argv"]  # 不传 model 就用隔离目录配置的默认


def test_goal_prefix_is_wrapped(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    asyncio.run(KimiBackend().run("/goal 写完", tmp_path, {}))
    assert calls[0]["argv"][-1] == "--prompt=任务：\n/goal 写完"


def test_default_home_under_user_home(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    monkeypatch.delenv("PULSELOOP_KIMI_HOME")
    logged_in(tmp_path / "user/.pulseloop/kimi")
    asyncio.run(KimiBackend().run("任务", tmp_path, {"HOME": str(tmp_path / "user")}))
    assert calls[0]["env"]["HOME"] == str(tmp_path / "user/.pulseloop/kimi")


@pytest.mark.parametrize("network,task", [(True, "online"), (False, "offline")])
def test_agent_passes_boundary_network(context, kimi_home, network, task):
    result, _ = checked(node(context, "agent", {"task": task}, network=network))
    assert result["status"] == "ok", result.get("error")


# ---- judge 只读 ----

def test_cli_judge_is_read_only(context, kimi_home, tmp_path):
    result, _ = checked(node(context, "judge", {"prompt": "审查"}))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["verdict"] == "pass"
    assert result["call"]["model"] == "kimi-code/k3"
    assert (tmp_path / "run/nodes/r1/test.1/reasoning.txt").exists()  # judge 也落思考


# ---- 续接：先 fork，用量与思考只算本次 ----

def test_resume_forks_and_counts_this_turn(context, kimi_home, tmp_path):
    result, progress = checked(node(context, "agent", {"task": "resume", "session_from": "plan"},
                                    {"plan": {"session_id": "old-kimi-session"}}))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["session_id"] == "session_forked"
    assert result["usage"]["input_tokens"] == 5400  # 上游旧回合的 9000 不计
    assert progress.count({"session_id": "session_forked"}) == 1
    reasoning = (tmp_path / "run/nodes/r1/test.1/reasoning.txt").read_text()
    assert "上游的思考" not in reasoning and "用户只要 ok" in reasoning


def test_resume_argv(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    asyncio.run(KimiBackend().run("任务", tmp_path, {}, session_id="session_up", model="kimi-code/k3"))
    fork, prompt = calls
    assert fork["argv"][1:] == ["fork", "session_up"]
    assert prompt["argv"][1:4] == ["--session", "session_new", "-m"] and "--agent-file" not in prompt["argv"]


def test_resume_read_only_refused(monkeypatch, tmp_path):
    capture(monkeypatch, tmp_path, OK)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(KimiBackend().run("任务", tmp_path, {}, session_id="session_up", read_only=True))
    assert caught.value.error["kind"] == "backend_error" and "不能只读续接" in caught.value.error["message"]


@pytest.mark.parametrize("bound,ok", [(None, True), ("pulseloop-write-offline", True), ("agent", False)])
def test_resume_profile_check(monkeypatch, tmp_path, bound, ok):
    """续接：fork 出的 wire 没有绑定记录不否决；有就必须是 PulseLoop 的写 agent。"""
    capture(monkeypatch, tmp_path, OK)
    path = tmp_path / "iso/.kimi-code/sessions/wd_x/session_new/agents/main/wire.jsonl"
    path.parent.mkdir(parents=True)
    records = ([{"type": "profile.bind", "profileName": bound}] if bound else []) + [
        {"type": "turn.prompt"}, {"type": "turn.ended", "reason": "completed"}]
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    run_ = KimiBackend().run("任务", tmp_path, {}, session_id="session_up")
    if ok:
        assert asyncio.run(run_).session_id == "session_new"
    else:
        with pytest.raises(RuntimeFailure) as caught:
            asyncio.run(run_)
        assert "实际 agent agent" in caught.value.error["message"]


def test_new_session_without_binding_refused(monkeypatch, tmp_path):
    capture(monkeypatch, tmp_path, OK)
    path = tmp_path / "iso/.kimi-code/sessions/wd_x/session_new/agents/main/wire.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"type": "turn.prompt"}) + "\n")
    with pytest.raises(RuntimeFailure) as caught:  # 新会话找不到绑定记录就当没用上只读/禁网工具表
        asyncio.run(KimiBackend().run("任务", tmp_path, {}, read_only=True))
    assert "没用上 pulseloop-read，实际 agent 未知" in caught.value.error["message"]


def test_fork_failure_named(monkeypatch, tmp_path):
    capture(monkeypatch, tmp_path, OK, fork_stdout="")
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(KimiBackend().run("任务", tmp_path, {}, session_id="session_up"))
    assert "kimi fork session_up 失败" in caught.value.error["message"]


# ---- 失败分类 ----

def test_not_logged_in_named(monkeypatch, tmp_path):
    monkeypatch.setenv("PULSELOOP_KIMI", sys.executable)
    monkeypatch.setenv("PULSELOOP_KIMI_HOME", str(tmp_path / "empty"))
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(KimiBackend().run("任务", tmp_path, {}))
    assert caught.value.error["kind"] == "provider_error"
    assert "kimi login" in caught.value.error["message"] and "KIMI_MODEL_API_KEY" in caught.value.error["message"]


def test_env_credentials_skip_login_check(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    monkeypatch.setenv("PULSELOOP_KIMI_HOME", str(tmp_path / "fresh"))
    asyncio.run(KimiBackend().run("任务", tmp_path, {"KIMI_MODEL_NAME": "k3", "KIMI_MODEL_API_KEY": "sk-x"}))
    assert calls[0]["env"]["KIMI_MODEL_API_KEY"] == "sk-x"  # 节点放行的凭据原样交给 kimi


def test_task_over_argv_limit(monkeypatch, tmp_path):
    capture(monkeypatch, tmp_path, OK)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(KimiBackend().run("字" * 200_000, tmp_path, {}))
    assert "超过" in caught.value.error["message"]


@pytest.mark.parametrize("task,kind,fragment", [
    ("exit", "backend_error", "created under a different directory"),
    ("invalid", "invalid_output", "非 JSON"),
    ("notext", "invalid_output", "缺回答文本"),
    ("wrongagent", "backend_error", "没用上 pulseloop-write"),
    ("failedturn", "backend_error", "回合结局 failed"),
])
def test_failures_classified(context, kimi_home, task, kind, fragment):
    result, _ = checked(node(context, "agent", {"task": task}))
    assert result["status"] == "failed", result
    assert result["error"]["kind"] == kind and fragment in result["error"]["message"], result["error"]


def test_failed_turn_still_keeps_reasoning(context, kimi_home, tmp_path):
    result, _ = checked(node(context, "agent", {"task": "failedturn"}))
    assert result["status"] == "failed"
    assert (tmp_path / "run/nodes/r1/test.1/reasoning.txt").read_text().endswith("用户只要 ok")


def test_wire_missing_only_warns(context, kimi_home):
    result, progress = checked(node(context, "agent", {"task": "nowire"}))
    assert result["status"] == "ok", result.get("error")
    assert any("wire.jsonl" in p.get("note", "") for p in progress)
    # P2（2026-11-12）：wire 读不到时后端没报实际模型，call.model 保留参数里的 model
    assert result["call"]["model"] == "kimi-code/k3" and "reasoning.txt" not in result["artifacts"]


def test_noise_after_result_only_warns(context, kimi_home):
    result, progress = checked(node(context, "agent", {"task": "noisy"}))
    assert result["status"] == "ok", result.get("error")
    assert any("非 JSON 杂音" in p.get("note", "") for p in progress)


def test_timeout_reclaims(context, kimi_home):
    ctx = node(context, "agent", {"task": "timeout"})
    ctx = replace(ctx, node_def={**ctx.node_def, "timeout_seconds": 1})
    result, _ = checked(ctx)
    assert result["status"] == "failed" and result["error"]["kind"] == "timeout"


def test_dash_and_goal_tasks(context, kimi_home, repo):
    for task in ("-n write", "/goal x"):
        (repo / "new.txt").unlink(missing_ok=True)
        result, _ = checked(node(context, "agent", {"task": task}))
        assert result["status"] == "ok", result.get("error")
        assert (repo / "new.txt").exists()


def test_usage_drift_not_fatal(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    path = tmp_path / "iso/.kimi-code/sessions/wd_x/session_new/agents/main/wire.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(json.dumps(r) for r in [
        {"type": "profile.bind", "profileName": "pulseloop-write"}, {"type": "turn.prompt"},
        {"type": "usage.record", "usage": {"inputOther": "many", "output": 2, "inputCacheRead": -1}},
        "不是对象", {"type": "turn.ended", "reason": "completed"}]) + "\n坏行\n")
    seen = []
    result = asyncio.run(KimiBackend().run("任务", tmp_path, {}, on_event=seen.append))
    assert calls and result.usage["output_tokens"] == 2 and "input_tokens" not in result.usage
    assert any(e.get("type") == "warning" and "inputOther" in e["message"] for e in seen)

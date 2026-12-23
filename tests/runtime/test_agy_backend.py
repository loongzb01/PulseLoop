"""agy backend（2026-12-04 L 线）的离线回放：假 agy 吐真跑录下的脱敏 stream-json（agy*.jsonl），零真实模型调用。
(a) 找二进制；(b) 剥外层 ANTIGRAVITY_*；(c) 只读/写的命令行、system 前置、长任务 stdin、型号与强度、续接、无工具拒绝；
(d) 会话/型号/用量/思考、杂音与缺终态、额度/认证/其它失败、超时与后代回收；(e) agent（含接着改续接）与 judge 节点联调。"""
import asyncio
import json
import os
import signal
import time
from dataclasses import replace
from pathlib import Path

import pytest

from pulseloop.kernel import events, types
from pulseloop.runtime.backends import agy as agy_module
from pulseloop.runtime.backends.agy import AgyBackend
from pulseloop.runtime.backends.base import ARGV_TASK_LIMIT
from pulseloop.runtime.nodes import agent
from pulseloop.runtime.nodes.base import call_backend, run
from pulseloop.runtime.support import RuntimeFailure

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
FAKE = ROOT / "tests/runtime/fake_agy.py"
BASE = ["--output-format", "stream-json", "--disable-slash-commands"]
WRITE = ["--mode", "accept-edits", "--dangerously-skip-permissions"]
SESSION = "00000000-0000-4000-8000-00000000a9e2"   # agy.jsonl 里脱敏后的会话 id


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("PULSELOOP_AGY", str(FAKE))
    return FAKE


def call(tmp_path, task="write", log=True, **kwargs):
    """直接调 AgyBackend.run：返回 (结果或异常, 假 agy 记下的 argv/env/cwd/stdin, on_event 收到的事件)。"""
    seen = []
    path = tmp_path / "agy-log.json"
    path.unlink(missing_ok=True)   # 没启动 agy 时不能读到上一次的记录
    env = {**kwargs.pop("env", {}), **({"AGY_FAKE_LOG": str(path)} if log else {})}
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    try:
        outcome = asyncio.run(AgyBackend().run(task, workspace, env, on_event=seen.append, **kwargs))
    except RuntimeFailure as exc:
        outcome = exc
    record = json.loads(path.read_text()) if path.exists() else None
    return outcome, record, seen


def checked(ctx):
    result, progress = asyncio.run(run(ctx))
    assert types.validate("result", result) == []
    for payload in progress:
        event = events.make("node_progress", run_id="test", ts=result["started_at"], round=1,
                            branch="main", node=ctx.node_id, attempt=ctx.attempt, payload=payload)
        event["seq"] = 1
        assert types.validate("event", event) == []
    return result, progress


def node(context, kind, params, inputs=None, network=True, **kwargs):
    ctx = context(kind, {"backend": "agy", "model": "gemini-4-neon-high", **params}, inputs)
    return replace(ctx, loop={"nodes": {}, "boundary": {"network": network}}, **kwargs)


# ---- (a) 找二进制 ----

def test_find_binary_override_and_path(monkeypatch, tmp_path, fake):
    outcome, record, _ = call(tmp_path)
    assert outcome.summary and record["argv"][:3] == BASE
    bad = tmp_path / "plain"
    bad.write_text("#!/bin/sh\n")
    bad.chmod(0o644)
    for path, reason in ((tmp_path / "missing", "不存在"), (tmp_path, "是目录"), (bad, "不可执行")):
        monkeypatch.setenv("PULSELOOP_AGY", str(path))
        outcome, record, _ = call(tmp_path)
        assert isinstance(outcome, RuntimeFailure) and record is None
        assert outcome.error["kind"] == "provider_error"
        assert f"PULSELOOP_AGY={path} {reason}" in outcome.error["message"]
    monkeypatch.delenv("PULSELOOP_AGY")
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    outcome, _, _ = call(tmp_path)
    assert outcome.error == {"kind": "provider_error", "message": "找不到 agy；安装 Antigravity CLI 或设置 PULSELOOP_AGY"}


# ---- (b) 剥掉外层 Antigravity 会话变量 ----

def test_host_antigravity_variables_are_stripped(monkeypatch, tmp_path, fake):
    outer = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:4100", "ANTIGRAVITY_CSRF_TOKEN": "csrf-secret-value",
             "ANTIGRAVITY_CONVERSATION_ID": "outer-conversation", "ANTIGRAVITY_PROJECT_ID": "outer-project"}
    for name, value in outer.items():
        monkeypatch.setenv(name, value)   # 宿主进程里有，基线也不会传
    outcome, record, _ = call(tmp_path, env={**outer, "KEEP_ME": "kept-value"})
    assert outcome.summary, outcome
    env = record["env"]
    assert not [name for name in env if name.startswith("ANTIGRAVITY_")]
    assert env["KEEP_ME"] == "kept-value" and env["HOME"] == os.environ["HOME"] and env["PATH"]
    assert record["cwd"] == os.path.realpath(tmp_path / "ws")


# ---- (c) 命令行 ----

def test_agent_write_argv(tmp_path, fake):
    outcome, record, _ = call(tmp_path, "do it", model="gemini-4-neon-high", effort="high")
    assert record["argv"] == [*BASE, *WRITE, "--model", "gemini-4-neon-high", "--effort", "high", "-p=do it"]
    assert record["stdin"] is None and outcome.session_id == SESSION


def test_read_only_argv_never_auto_approves(tmp_path, fake):
    _, record, _ = call(tmp_path, "look", read_only=True, model="gemini-4-neon-low")
    assert record["argv"] == [*BASE, "--sandbox", "--model", "gemini-4-neon-low", "-p=look"]
    _, record, _ = call(tmp_path, "look", read_only=True, network=False)
    assert record["argv"] == [*BASE, "--sandbox", "-p=look"]   # 只读本来就加沙箱，不重复


@pytest.mark.parametrize("network,tail", [(True, []), (False, ["--sandbox"])])
def test_write_network_flag(tmp_path, fake, network, tail):
    _, record, _ = call(tmp_path, "x", network=network)
    assert record["argv"] == [*BASE, *WRITE, *tail, "-p=x"]


def test_system_prefix_dash_task_and_conversation(tmp_path, fake):
    _, record, _ = call(tmp_path, "-n 任务", system="只说中文", session_id="sess-9")
    assert record["argv"][-3:-1] == ["--conversation", "sess-9"]
    assert record["task"] == "系统要求：\n只说中文\n\n任务：\n-n 任务"
    assert record["argv"][-1] == "-p=" + record["task"]   # 连写：- 开头的任务不会被当成选项


def test_long_task_goes_through_stdin(tmp_path, fake):
    task = "LONG" + "字" * (ARGV_TASK_LIMIT // 3)
    outcome, record, _ = call(tmp_path, task)
    assert record["argv"] == [*BASE, *WRITE, "--input-format", "stream-json"]
    assert json.loads(record["stdin"]) == {"event": "user", "message": {"role": "user", "content": task}}
    assert outcome.summary == f"收到 {len(task.encode('utf-8'))} 字节"
    edge = "LONG" + "x" * (ARGV_TASK_LIMIT - 4)   # 恰好 64KB 仍走 argv
    _, record, _ = call(tmp_path, edge)
    assert record["argv"][-1] == "-p=" + edge and record["stdin"] is None


def test_efforts_follow_model_tier():
    assert AgyBackend.efforts() == AgyBackend.efforts("gemini-4-neon") == ("low", "medium", "high")
    assert AgyBackend.efforts("gemini-4-neon-high") == ("high",)
    assert AgyBackend.efforts("gemini-4-neon-low") == ("low",)
    assert AgyBackend.efforts("gemini-4-neon-xhigh") == ()


@pytest.mark.parametrize("model,effort,fragment", [
    ("gemini-4-neon-high", "low", "改用 gemini-4-neon-low"),
    ("gemini-4-neon-xhigh", "high", "不在四档里"),
    (None, "max", "可选 low/medium/high"),
    ("gemini-4-neon-high", "max", "agy 不支持 effort=max；可选 low/medium/high"),
])
def test_illegal_effort_refused_before_start(tmp_path, fake, model, effort, fragment):
    outcome, record, _ = call(tmp_path, model=model, effort=effort)
    assert record is None, "非法强度不能启动 agy"
    assert outcome.error["kind"] == "backend_error" and fragment in outcome.error["message"], outcome.error


def test_effort_without_model_passes_through(tmp_path, fake):
    _, record, _ = call(tmp_path, "x", effort="medium")
    assert record["argv"] == [*BASE, *WRITE, "--effort", "medium", "-p=x"]


def test_no_tools_refused(tmp_path, fake):
    outcome, record, _ = call(tmp_path, no_tools=True)
    assert record is None and outcome.error == {"kind": "backend_error", "message": "agy 不支持无工具模式"}
    assert AgyBackend.META["no_tools_capable"] is False and AgyBackend.META["read_only_capable"] is True
    with pytest.raises(RuntimeFailure) as caught:   # 节点公共入口按 META 先拦
        asyncio.run(call_backend(AgyBackend(), "x", tmp_path, {}, no_tools=True))
    assert caught.value.error == {"kind": "provider_error", "message": "AgyBackend 不支持无工具模式"}


# ---- (d) 流式解析与遥测 ----

def test_session_reported_live_model_usage_and_no_reasoning(tmp_path, fake):
    outcome, _, seen = call(tmp_path, "x", model="gemini-4-neon-high")
    session_at = seen.index({"type": "session", "session_id": SESSION})
    result_at = next(i for i, e in enumerate(seen) if e.get("event") == "result")
    assert session_at < result_at, "会话 id 要在 init 时就交给节点落盘"
    assert {"type": "model", "model": "gemini-4-neon-high"} in seen and outcome.model == "gemini-4-neon-high"
    # 新会话：result.usage 就是本次；total 按 claude 口径含缓存读（agy 自报的 total 不含）
    assert outcome.usage == {"input_tokens": 14032, "output_tokens": 234, "cache_read_tokens": 15395,
                             "total_tokens": 29661, "seconds": outcome.usage["seconds"]}
    assert outcome.summary == '{"verdict":"pass","reasons":["ok"]}\n'
    assert outcome.reasoning == "" and "thinking" not in outcome.summary   # 流里只有 thinking_tokens 计数
    assert not any("usage" in event for event in seen if "event" in event)   # 原样事件不带顶层 usage


def test_resume_counts_only_this_invocation(tmp_path, fake):
    outcome, record, seen = call(tmp_path, "again", session_id="old-agy-session")
    assert record["argv"][-3:-1] == ["--conversation", "old-agy-session"]
    assert outcome.session_id == "old-agy-session"   # 真跑：续在原会话上，id 不变
    # result.usage 是两次之和（16324/272/23272）；本次取流里各步之和
    assert {k: v for k, v in outcome.usage.items() if k != "seconds"} == {
        "input_tokens": 2292, "output_tokens": 38, "cache_read_tokens": 7877, "total_tokens": 10207}
    assert {"type": "session", "session_id": "old-agy-session"} in seen


def test_bad_usage_dropped_with_warning(tmp_path, fake):
    outcome, _, seen = call(tmp_path, "badusage")
    assert outcome.summary and {k for k in outcome.usage if k != "seconds"} == set()
    warning = next(e["message"] for e in seen if e.get("type") == "warning")
    assert "input_tokens、output_tokens、cache_read_tokens" in warning


def test_noise_only_warns(tmp_path, fake):
    outcome, _, seen = call(tmp_path, "noisy")
    assert outcome.summary
    assert any("1 行非 JSON 杂音" in e.get("message", "") for e in seen)


def test_denied_actions_warn_when_answered(tmp_path, fake):
    outcome, _, seen = call(tmp_path, "denied-but-answered", read_only=True)
    assert "只读了文件" in outcome.summary
    assert any("自动拒绝了 1 个操作：write_file" in e.get("message", "") for e in seen)


@pytest.mark.parametrize("task,kind,fragment", [
    ("invalid", "invalid_output", "缺 result 或 conversation_id（另有 1 行非 JSON 输出）"),
    ("noresult", "invalid_output", "缺 result"),
    ("nosession", "invalid_output", "conversation_id"),
    ("empty", "invalid_output", "没有给出回答"),
    ("readonly-denied", "invalid_output", "被拒绝的操作：write_file"),
    ("partial", "backend_error", "print_timeout"),
    ("failed", "backend_error", "unspecified error"),
    ("exit", "backend_error", "退出码 7"),
    ("unknown-conversation", "backend_error", "not found"),
    ("auth", "provider_error", "agy 未登录或登录失效"),
    ("quota-stderr", "quota_exhausted", "credits balance is too low"),
])
def test_failures_classified(tmp_path, fake, task, kind, fragment):
    outcome, _, _ = call(tmp_path, task, read_only=task == "readonly-denied", session_id="s" if "conv" in task else None)
    assert isinstance(outcome, RuntimeFailure), outcome
    assert outcome.error["kind"] == kind and fragment in outcome.error["message"], outcome.error
    assert outcome.stdout is not None and outcome.stderr is not None   # 原始流随异常带回


@pytest.mark.parametrize("task,seconds", [("quota", 34), ("quota-delay", 120), ("quota-negative", None)])
def test_quota_exhausted_keeps_only_nonnegative_wait(tmp_path, fake, task, seconds):
    outcome, _, seen = call(tmp_path, task, model="gemini-4-neon-high")
    assert outcome.error["kind"] == "quota_exhausted" and "gemini-4-neon-high" in outcome.error["message"]
    assert outcome.error.get("retry_after_seconds") == seconds
    if task == "quota":   # 失败的 result 也先把已报用量交给节点
        assert {"type": "usage", "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}} in seen


def test_timeout_reclaims_whole_session(tmp_path, fake):
    pid_file = tmp_path / "child.pid"
    outcome, _, _ = call(tmp_path, "descendant", timeout=1, env={"AGY_FAKE_PID": str(pid_file)})
    assert outcome.error["kind"] == "timeout"
    child = int(pid_file.read_text())
    for _ in range(100):   # 孤儿由 launchd/init 收尸，最多等 5 秒
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(child, signal.SIGKILL)
        pytest.fail(f"超时后后代 {child} 还活着")
    outcome, _, _ = call(tmp_path, "timeout", idle_timeout=1)
    assert outcome.error["kind"] == "idle_timeout"


# ---- (e) 节点联调 ----

def test_agent_node_writes_and_records(context, fake, tmp_path):
    result, progress = checked(node(context, "agent", {"task": "write"}))
    assert result["status"] == "ok", result.get("error")
    assert result["call"]["provider"] == "agy" and result["call"]["model"] == "gemini-4-neon-high"
    assert result["output"] == {"summary": '{"verdict":"pass","reasons":["ok"]}\n', "session_id": SESSION,
                                "changed_files": ["new.txt"]}
    assert any(p.get("session_id") == SESSION for p in progress)
    assert result["usage"]["total_tokens"] == 29661 and result["usage"]["cache_read_tokens"] == 15395
    assert "reasoning.txt" not in result["artifacts"]
    assert not (tmp_path / "run/nodes/r1/test.1/reasoning.txt").exists()


def test_agent_node_keeps_reported_model(context, fake):
    result, _ = checked(node(context, "agent", {"task": "othermodel"}))
    assert result["status"] == "ok" and result["call"]["model"] == "gemini-4-neon-medium"


def test_agent_node_effort_and_offline(context, fake, tmp_path):
    ctx = node(context, "agent", {"task": "x", "effort": "high", "env": ["AGY_FAKE_LOG"]}, network=False,
               env={"AGY_FAKE_LOG": str(tmp_path / "log.json")})
    result, _ = checked(ctx)
    assert result["status"] == "ok", result.get("error")
    argv = json.loads((tmp_path / "log.json").read_text())["argv"]
    assert argv == [*BASE, *WRITE, "--sandbox", "--model", "gemini-4-neon-high", "--effort", "high", "-p=x"]
    bad = node(context, "agent", {"task": "x", "effort": "low"})
    result, _ = checked(bad)
    assert result["status"] == "failed" and result["error"]["kind"] == "backend_error"


def test_agent_session_from_and_continue_retry(context, fake, tmp_path):
    log = tmp_path / "log.json"
    env = {"env": ["AGY_FAKE_LOG"]}
    ctx = node(context, "agent", {"task": "继续", "session_from": "up", **env}, {"up": {"session_id": "up-session"}},
               env={"AGY_FAKE_LOG": str(log)})
    result, _ = checked(ctx)
    assert result["output"]["session_id"] == "up-session"
    assert json.loads(log.read_text())["argv"][-3:-1] == ["--conversation", "up-session"]
    # 接着改：续被否的那次会话，只发最近一次否决意见与尾句，不重发原任务
    retry = replace(node(context, "agent", {"task": "原任务", **env}, env={"AGY_FAKE_LOG": str(log)}),
                    retry_note="judge 判 block：\n> 缺测试", retry_mode="continue", retry_session="sess-1")
    result, _ = checked(retry)
    record = json.loads(log.read_text())
    assert record["argv"][-3:-1] == ["--conversation", "sess-1"]
    assert record["task"] == f"judge 判 block：\n> 缺测试\n{agent.CONTINUE_TAIL}"
    assert result["status"] == "ok" and result["output"]["session_id"] == "sess-1"
    assert result["usage"]["input_tokens"] == 2292   # 续接只记本次


def test_judge_node_is_read_only_and_returns_verdict(context, fake, tmp_path, repo):
    log = tmp_path / "log.json"
    ctx = node(context, "judge", {"prompt": "看看改动", "effort": "high", "env": ["AGY_FAKE_LOG"]},
               env={"AGY_FAKE_LOG": str(log)})
    result, _ = checked(ctx)
    assert result["status"] == "ok", result.get("error")
    assert result["output"] == {"verdict": "pass", "reasons": ["ok"]}
    record = json.loads(log.read_text())
    assert record["argv"][:4] == [*BASE, "--sandbox"] and "--dangerously-skip-permissions" not in record["argv"]
    assert "只返回 JSON 对象" in record["task"] and result["call"]["model"] == "gemini-4-neon-high"
    assert not (repo / "new.txt").exists()


def test_judge_node_empty_answer_is_invalid_output(context, fake):
    result, _ = checked(node(context, "judge", {"prompt": "readonly-denied"}))
    assert result["status"] == "failed" and result["error"]["kind"] == "invalid_output"

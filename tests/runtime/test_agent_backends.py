"""codex/claude 两个 CLI backend 的离线回放：假可执行吐录好的 JSONL，不发真实请求。"""
import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from pulseloop.kernel import events, types
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.backends.claude import ClaudeBackend
from pulseloop.runtime.backends.codex import CodexBackend
from pulseloop.runtime.support import RuntimeFailure

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def fake_codex(monkeypatch):
    path = ROOT / "tests/runtime/fake_codex.py"
    monkeypatch.setenv("PULSELOOP_CODEX", str(path))
    return path


@pytest.fixture
def fake_claude(monkeypatch):
    path = ROOT / "tests/runtime/fake_claude.py"
    monkeypatch.setenv("PULSELOOP_CLAUDE", str(path))
    return path


def checked(ctx):
    result, progress = asyncio.run(run(ctx))
    assert types.validate("result", result) == []
    for payload in progress:
        event = events.make("node_progress", run_id="test", ts=result["started_at"], round=1,
                            branch="main", node=ctx.node_id, attempt=ctx.attempt, payload=payload)
        event["seq"] = 1
        assert types.validate("event", event) == []
    return result, progress


@pytest.mark.parametrize("backend,session", [("codex", "fixture-codex-session"), ("claude", "fixture-claude-session")])
def test_agent_write(context, fake_codex, fake_claude, backend, session):
    result, progress = checked(context("agent", {"task": "write", "backend": backend}))
    assert result["status"] == "ok"
    assert result["call"]["provider"] == backend
    assert result["output"]["changed_files"] == ["new.txt"]
    assert result["output"]["session_id"] == session
    assert result["output"]["summary"]
    assert any(p.get("session_id") == session for p in progress)
    usages = [p["usage"] for p in progress if "usage" in p]
    assert usages and all(u["input_tokens"] > 0 and u["output_tokens"] > 0 for u in usages)
    # claude/codex 的输出格式里没有思考字段：不查找、不重建，也就没有 reasoning.txt
    assert "reasoning.txt" not in result["artifacts"]
    assert not any("reasoning.txt" in p.get("note", "") for p in progress)


def test_agent_usage_totals(context, fake_codex):
    result, _ = checked(context("agent", {"task": "write", "backend": "codex"}))
    assert result["usage"]["input_tokens"] == 100
    assert result["usage"]["output_tokens"] == 20
    assert result["usage"]["cache_read_tokens"] == 40


def test_agent_claude_cost(context, fake_claude):
    result, _ = checked(context("agent", {"task": "write", "backend": "claude"}))
    assert result["usage"]["cost"] == 0.01
    assert result["usage"]["currency"] == "USD"
    assert result["usage"]["cache_write_tokens"] == 100


@pytest.mark.parametrize("backend,session", [("codex", "old-codex-session"), ("claude", "old-claude-session")])
def test_session_resume(context, fake_codex, fake_claude, backend, session):
    ctx = context("agent", {"task": "resume", "backend": backend, "session_from": "previous"},
                  {"previous": {"session_id": session}})
    assert checked(ctx)[0]["status"] == "ok"


@pytest.mark.parametrize("backend", ["codex", "claude"])
@pytest.mark.parametrize("task,kind", [("exit", "backend_error"), ("invalid", "invalid_output"), ("timeout", "timeout")])
def test_failures(context, fake_codex, fake_claude, backend, task, kind):
    ctx = context("agent", {"task": task, "backend": backend}, timeout_seconds=.3 if task == "timeout" else 10)
    result, _ = checked(ctx)
    assert result["status"] == "failed"
    assert result["error"]["kind"] == kind


@pytest.mark.parametrize("cls", [CodexBackend, ClaudeBackend])
def test_read_only_argv(fake_codex, fake_claude, tmp_path, cls):
    # read_only 是 backend 级扩展点（judge 只读审查用），节点层不传；fake 在 readonly 任务里核对 argv。
    result = asyncio.run(cls().run("readonly", tmp_path, {}, read_only=True))
    assert result.exit_code == 0


def test_model_flag(context, fake_codex, fake_claude):
    for backend in ("codex", "claude"):
        result, _ = checked(context("agent", {"task": "model", "backend": backend, "model": "some-model"}))
        assert result["status"] == "ok"


@pytest.mark.parametrize("cls,variable,binary", [(CodexBackend, "PULSELOOP_CODEX", "codex"),
                                                 (ClaudeBackend, "PULSELOOP_CLAUDE", "claude")])
def test_missing_binary(monkeypatch, tmp_path, cls, variable, binary):
    monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(cls().run("t", tmp_path, {}))
    assert caught.value.error["kind"] == "provider_error"
    assert binary in caught.value.error["message"]


def test_claude_strips_claudecode_env(fake_claude, tmp_path):
    result = asyncio.run(ClaudeBackend().run("write", tmp_path, {"CLAUDECODE": "1"}))
    assert result.session_id == "fixture-claude-session"
    assert (tmp_path / "new.txt").exists()


def test_direct_backend_result(fake_codex, tmp_path):
    events = []
    result = asyncio.run(CodexBackend().run("write", tmp_path, {}, on_event=events.append))
    assert result.session_id == "fixture-codex-session"
    assert result.summary == "已写好 new.txt。"
    assert result.exit_code == 0
    assert any(e.get("type") == "session" for e in events)
    assert any(e.get("type") == "usage" for e in events)


def test_codex_error_then_completed_returns_result_with_digest_warning(fake_codex, tmp_path):
    seen = []
    result = asyncio.run(CodexBackend().run("recovered_error", tmp_path, {}, on_event=seen.append))
    assert result.exit_code == 0
    assert json.loads(result.summary)["verdict"] == "block"
    message = "Reconnecting... 2/5 (request timed out)"
    warning = f"codex 途中报告 1 次 error，已恢复：{events.digest(message)}"
    assert {"type": "warning", "message": warning} in seen
    assert all(message not in e.get("message", "") for e in seen if e.get("type") == "warning")


def test_codex_error_without_completion_is_backend_error(fake_codex, tmp_path):
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(CodexBackend().run("error_only", tmp_path, {}))
    assert caught.value.error["kind"] == "backend_error"
    assert "1 次 error" in caught.value.error["message"]


def test_direct_read_only_resume(fake_codex, tmp_path):
    # resume 没有 -s 开关，只读经 -c sandbox_mode 覆盖；fake 在 readonly 任务里核对。
    result = asyncio.run(CodexBackend().run("readonly", tmp_path, {}, session_id="old-codex-session", read_only=True))
    assert result.session_id == "forked-codex-session"  # 续接一律 fork：新 thread

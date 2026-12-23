"""推理强度透传：params.effort 按各后端自家开关映射；不支持的后端报 backend_error，不静默忽略。
假后端在任务里见到 EFFORT=<档> 才认强度开关，没写就断言一条都不带。"""
import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from pulseloop.runtime.backends.dsh import DshBackend
from pulseloop.runtime.backends.kimi import KimiBackend
from pulseloop.runtime.backends.opencode import OpencodeBackend
from pulseloop.runtime.nodes.base import call_backend, run
from pulseloop.runtime.support import RuntimeFailure

ROOT = Path(__file__).resolve().parents[2]
KEY = "sk-fake-deepseek-value"


@pytest.fixture
def fakes(monkeypatch, tmp_path):
    for name, fake in (("CODEX", "codex"), ("CLAUDE", "claude"), ("OPENCODE", "opencode"), ("DSH", "dsh"), ("KIMI", "kimi")):
        monkeypatch.setenv(f"PULSELOOP_{name}", str(ROOT / f"tests/runtime/fake_{fake}.py"))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "oc-home"))
    monkeypatch.setenv("PULSELOOP_KIMI_HOME", str(tmp_path / "kimi-home"))
    (tmp_path / "kimi-home/.kimi-code").mkdir(parents=True)
    (tmp_path / "kimi-home/.kimi-code/config.toml").write_text('default_model = "kimi-code/k3"\n')
    monkeypatch.setenv("DEEPSEEK_API_KEY", KEY)


def agent(context, backend, effort, task=None, **params):
    ctx = context("agent", {"task": task or f"write EFFORT={effort}", "backend": backend, "effort": effort, **params})
    if backend == "opencode":
        ctx = replace(ctx, params={**ctx.params, "model": "deepseek/deepseek-flash", "env": ["DEEPSEEK_API_KEY"]},
                      env={"DEEPSEEK_API_KEY": KEY})
    return asyncio.run(run(ctx))[0]


@pytest.mark.parametrize("backend", ["codex", "claude", "opencode", "kimi"])
@pytest.mark.parametrize("effort", ["low", "high", "max"])
def test_supported_backends_pass_effort(context, fakes, backend, effort):
    result = agent(context, backend, effort)
    assert result["status"] == "ok", result.get("error")


@pytest.mark.parametrize("backend", ["codex", "claude"])
def test_medium_maps_by_name(context, fakes, backend):
    assert agent(context, backend, "medium")["status"] == "ok"


@pytest.mark.parametrize("backend", ["codex", "claude", "kimi"])
def test_judge_passes_effort(context, fakes, backend):
    ctx = context("judge", {"prompt": "审查 EFFORT=high", "backend": backend, "effort": "high"})
    result = asyncio.run(run(ctx))[0]
    assert result["status"] == "ok", result.get("error")


def test_codex_fork_keeps_effort(context, fakes):
    """续接走 exec fork，强度照样经 -c 带上（假 codex 断言 fork 的 argv）。"""
    ctx = context("agent", {"task": "resume EFFORT=high", "backend": "codex", "effort": "high", "session_from": "plan"},
                  {"plan": {"session_id": "old-codex-session"}})
    assert asyncio.run(run(ctx))[0]["status"] == "ok"


def test_dsh_refuses_effort(context, fakes, repo):
    result = agent(context, "dsh", "high", task="write")
    assert result["status"] == "failed" and result["error"]["kind"] == "backend_error"
    assert "dsh 不支持 effort" in result["error"]["message"]
    assert not (repo / "new.txt").exists()  # 拒绝在启动之前


def test_kimi_medium_refused_before_spawn(context, fakes, repo):
    """kimi 模型只有 low/high/max；medium 真跑被 provider 400 拒绝，这里提前拦。"""
    result = agent(context, "kimi", "medium", task="write")
    assert result["status"] == "failed" and result["error"]["kind"] == "backend_error"
    assert "没有 medium" in result["error"]["message"]
    assert not (repo / "new.txt").exists()


def test_kimi_effort_not_applied_is_rejected(context, fakes):
    """环境变量没生效时 wire 里本回合请求的 thinkingEffort 不是要的档，否决。"""
    result = agent(context, "kimi", "low", task="write EFFORT=low EFFORT_IGNORED")
    assert result["status"] == "failed" and "没用上强度 low" in result["error"]["message"]


def test_opencode_medium_refused(context, fakes):
    result = agent(context, "opencode", "medium", task="write")
    assert result["error"]["kind"] == "backend_error" and "effort=medium" in result["error"]["message"]


def test_opencode_effort_needs_model(tmp_path, fakes):
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, effort="high"))
    assert "要和 model" in caught.value.error["message"]


def test_opencode_variant_not_applied_is_rejected(context, fakes):
    """opencode 认不出变体会照跑默认：会话记录里的 variant 不是要的那档就否决。"""
    result = agent(context, "opencode", "high", task="write EFFORT=high EFFORT_IGNORED")
    assert result["status"] == "failed" and "没用上变体 high" in result["error"]["message"]


def test_backend_without_effort_keyword_refused():
    class Plain:
        async def run(self, task, cwd, env, session_id=None, system=None, model=None, on_event=None,
                      timeout=1800, idle_timeout=300):
            raise AssertionError("不该被调用")
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(call_backend(Plain(), "任务", ".", {}, effort="high"))
    assert caught.value.error["kind"] == "backend_error" and "Plain 不支持 effort" in caught.value.error["message"]


def test_direct_unsupported_raise_before_spawn(tmp_path, monkeypatch):
    monkeypatch.setenv("PULSELOOP_DSH", "/nonexistent")
    with pytest.raises(RuntimeFailure) as caught:  # 先报不支持，不去找可执行文件
        asyncio.run(DshBackend().run("任务", tmp_path, {}, effort="low"))
    assert "不支持 effort" in caught.value.error["message"]


def test_kimi_medium_raise_before_spawn(tmp_path, monkeypatch):
    monkeypatch.setenv("PULSELOOP_KIMI", "/nonexistent")
    with pytest.raises(RuntimeFailure) as caught:  # medium 在找可执行文件之前就报
        asyncio.run(KimiBackend().run("任务", tmp_path, {}, effort="medium"))
    assert "没有 medium" in caught.value.error["message"]

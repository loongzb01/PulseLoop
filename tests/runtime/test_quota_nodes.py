"""opencode / commandcode 的额度用完经节点层：agent 与 judge 各走一遍，结果过 result schema，
error 带恢复信息、call 记着执行者。后端层的识别口径见 test_opencode_zen.py / test_commandcode_backend.py；
这里用 fake_opencode / fake_commandcode 回放（形状取自源码与帮助文案，未真实触发），不做真实调用。"""
import asyncio
import re
from dataclasses import replace
from pathlib import Path

import pytest

from pulseloop.kernel import events, types
from pulseloop.runtime.nodes.base import run

ROOT = Path(__file__).resolve().parents[2]
OC_MODEL = "deepseek/deepseek-flash"
CC_MODEL = "deepseek/deepseek-v4.1-flash"
Z_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


@pytest.fixture
def oc_home(monkeypatch, tmp_path):
    monkeypatch.setenv("PULSELOOP_OPENCODE", str(ROOT / "tests/runtime/fake_opencode.py"))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "oc-home"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-fake-deepseek-value")


@pytest.fixture
def cc_home(monkeypatch, tmp_path):
    home = tmp_path / "cc-home"
    (home / ".commandcode").mkdir(parents=True)
    (home / ".commandcode/auth.json").write_text("{}")
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", str(ROOT / "tests/runtime/fake_commandcode.py"))
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(home))


def failed(context, kind, backend, model, text):
    key = "task" if kind == "agent" else "prompt"
    params = {"backend": backend, "model": model, key: text}
    if backend == "opencode":
        params["env"] = ["DEEPSEEK_API_KEY"]
    ctx = context(kind, params)
    if backend == "opencode":
        ctx.env = {"DEEPSEEK_API_KEY": "sk-fake-deepseek-value"}
    ctx = replace(ctx, loop={"nodes": {}, "boundary": {"network": True}})
    result, progress = asyncio.run(run(ctx))
    assert types.validate("result", result) == [], result
    for payload in progress:   # 进度事件同样要过 event schema
        event = events.make("node_progress", run_id="test", ts=result["started_at"], round=1,
                            branch="main", node=ctx.node_id, attempt=ctx.attempt, payload=payload)
        event["seq"] = 1
        assert types.validate("event", event) == []
    assert result["status"] == "failed" and "output" not in result
    return result


# ---- opencode ----

@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_opencode_quota_with_reset_through_node(context, oc_home, kind):
    result = failed(context, kind, "opencode", OC_MODEL, "OC_QUOTA 做事")
    error = result["error"]
    assert error["kind"] == "quota_exhausted" and "额度用完或被限流" in error["message"]
    assert error["reset_at"] == "2026-10-19T08:53:20Z" and Z_TIME.fullmatch(error["reset_at"])  # +08:00 换成 UTC Z
    assert error["retry_after_seconds"] == 90
    assert result["call"]["provider"] == "opencode" and result["call"]["model"] == OC_MODEL


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_opencode_quota_without_recovery_info_has_only_kind_and_message(context, oc_home, kind):
    result = failed(context, kind, "opencode", OC_MODEL, "OC_QUOTA_BARE 做事")
    assert set(result["error"]) == {"kind", "message"} and result["error"]["kind"] == "quota_exhausted"
    assert result["call"]["provider"] == "opencode" and result["call"]["model"] == OC_MODEL


# ---- commandcode ----

@pytest.mark.parametrize("kind", ["agent", "judge"])
@pytest.mark.parametrize("task,seconds", [("window5", 2 * 3600 + 30 * 60), ("daily5", 86400 + 3 * 3600)])
def test_commandcode_exit5_window_with_reset_through_node(context, cc_home, kind, task, seconds):
    result = failed(context, kind, "commandcode", CC_MODEL, f"{task} 做事")
    error = result["error"]
    assert error["kind"] == "quota_exhausted" and error["retry_after_seconds"] == seconds
    assert Z_TIME.fullmatch(error["reset_at"])
    assert result["call"]["provider"] == "commandcode" and result["call"]["model"] == CC_MODEL


@pytest.mark.parametrize("kind", ["agent", "judge"])
@pytest.mark.parametrize("task", ["credits10", "nowindow5"])
def test_commandcode_without_recovery_time_omits_both_fields(context, cc_home, kind, task):
    # 退出码 10（积分不足）与没写恢复时间的 5：节点层不得编出 reset_at / retry_after_seconds
    result = failed(context, kind, "commandcode", CC_MODEL, f"{task} 做事")
    error = result["error"]
    assert error["kind"] == "quota_exhausted"
    assert "reset_at" not in error and "retry_after_seconds" not in error
    assert result["call"]["provider"] == "commandcode"

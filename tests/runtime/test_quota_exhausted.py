"""quota_exhausted：后端抛出的 reset_at / retry_after_seconds 原样进 result.error 并过 schema，节点层不吞。"""
import asyncio

import pytest

from pulseloop.kernel import types
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.support import RuntimeFailure


def _backend(**details):
    class QuotaBackend:
        async def run(self, task, cwd, env, **kwargs):
            raise RuntimeFailure("quota_exhausted", "订阅额度用完", **details)
    return QuotaBackend()


@pytest.mark.parametrize("kind,params", [
    ("agent", {"task": "做事", "backend": "fake"}),
    ("judge", {"prompt": "审阅", "backend": "fake"}),
])
@pytest.mark.parametrize("details", [
    {}, {"reset_at": "2026-10-18T09:30:00Z"}, {"retry_after_seconds": 90},
    {"reset_at": "2026-10-18T09:30:00+08:00", "retry_after_seconds": 0},
])
def test_quota_details_pass_through_to_validated_result(context, monkeypatch, kind, params, details):
    monkeypatch.setattr(f"pulseloop.runtime.nodes.{kind}.plugin", lambda *args: _backend(**details))
    result, _ = asyncio.run(run(context(kind, params)))
    assert types.validate("result", result) == []
    assert result["status"] == "failed"
    assert result["error"] == {"kind": "quota_exhausted", "message": "订阅额度用完", **details}
    assert "output" not in result


def test_quota_failure_keeps_executor_in_call_for_human_text(context, monkeypatch):
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: _backend(retry_after_seconds=5))
    result, _ = asyncio.run(run(context("agent", {"task": "做事", "backend": "fake", "model": "m-1"})))
    assert result["call"]["provider"] == "fake" and result["call"]["model"] == "m-1"


@pytest.mark.parametrize("details,kept,dropped", [
    ({"reset_at": "tomorrow"}, {}, ["reset_at"]),
    ({"retry_after_seconds": -5}, {}, ["retry_after_seconds"]),
    ({"reset_at": "2026-10-18T09:30:00Z", "retry_after_seconds": "soon"}, {"reset_at": "2026-10-18T09:30:00Z"},
     ["retry_after_seconds"]),
])
def test_malformed_quota_details_are_dropped_with_note_and_kind_survives(context, monkeypatch, details, kept, dropped):
    # 格式不合格的恢复信息不能把"额度用完"改写成 invalid_output（会被当基础设施故障原地重跑）
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: _backend(**details))
    result, _ = asyncio.run(run(context("agent", {"task": "做事", "backend": "fake"})))
    assert types.validate("result", result) == []
    error = result["error"]
    assert error["kind"] == "quota_exhausted"
    assert {k: v for k, v in error.items() if k not in ("kind", "message")} == kept
    assert all(k in error["message"] for k in dropped) and "已丢弃" in error["message"]


def test_unrelated_result_error_does_not_make_valid_reset_at_look_malformed():
    from pulseloop.runtime.nodes.base import _keep_valid_quota_details
    result = {"node": "a", "kind": "agent", "attempt": 1, "status": "failed",
              "started_at": "2026-10-18T09:00:00Z", "finished_at": "2026-10-18T09:01:00Z",
              "input_digest": "sha256:" + "0" * 64, "usage": {"input_tokens": -1},
              "error": {"kind": "quota_exhausted", "message": "额度用完", "reset_at": "2026-10-18T09:30:00Z"}}
    assert types.validate("result", result)   # usage 为负确实违约（外加缺 call）
    _keep_valid_quota_details(result)
    assert result["error"] == {"kind": "quota_exhausted", "message": "额度用完", "reset_at": "2026-10-18T09:30:00Z"}
    result["error"]["retry_after_seconds"] = -1
    _keep_valid_quota_details(result)
    assert "reset_at" in result["error"] and "retry_after_seconds" not in result["error"]
    assert "retry_after_seconds" in result["error"]["message"] and "reset_at" not in result["error"]["message"]

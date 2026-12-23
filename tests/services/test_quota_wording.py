"""quota_exhausted 的人话：<节点> 的 <backend>（<model>）额度用完；有 reset_at 时加"预计 <时间> 恢复"。"""
import pytest

from pulseloop.kernel import events as E, types
from pulseloop.services.progress import event_lines

pytestmark = pytest.mark.fast_contract

D0 = "sha256:" + "0" * 64


def _failed(*, call=True, **error):
    r = {"node": "implement", "kind": "agent", "attempt": 2, "status": "failed",
         "started_at": "2026-10-18T09:00:00Z", "finished_at": "2026-10-18T09:01:00Z", "input_digest": D0,
         "error": {"kind": "quota_exhausted", "message": "Usage limit reached", **error}}
    if call:
        r["call"] = {"provider": "codex", "model": "gpt-6.1-sol", "temperature": None, "prompt_digest": D0}
    ev = E.node_failed(run_id="r1", ts="2026-10-18T09:01:00Z", round=1, branch="main", result=r)
    return {**ev, "seq": 7}


def test_because_names_executor_and_reset_time():
    ev = _failed(reset_at="2026-10-18T14:30:00Z")
    assert ev["because"] == "implement 的 codex（gpt-6.1-sol）额度用完（第 2 次尝试），预计 2026-10-18T14:30:00Z 恢复"
    assert types.validate("event", ev) == []


def test_because_without_reset_time():
    assert _failed()["because"] == "implement 的 codex（gpt-6.1-sol）额度用完（第 2 次尝试）"


def test_because_with_only_retry_after():
    assert _failed(retry_after_seconds=1800)["because"].endswith("，建议 1800 秒后再试")


def test_because_without_call_record_falls_back_to_generic_executor():
    assert _failed(call=False)["because"] == "implement 的 执行者额度用完（第 2 次尝试）"


def test_progress_line_uses_the_same_wording_not_the_generic_failure_sentence():
    ev = _failed(reset_at="2026-10-18T14:30:00Z")
    lines = event_lines(ev)
    assert lines[0].startswith("[7] implement 的 codex（gpt-6.1-sol）额度用完")
    assert "quota_exhausted" not in lines[0] and "失败（" not in lines[0]


def test_other_failures_keep_the_generic_sentence():
    ev = E.node_failed(run_id="r1", ts="2026-10-18T09:01:00Z", round=1, branch="main", result={
        "node": "implement", "kind": "agent", "attempt": 1, "status": "failed",
        "started_at": "2026-10-18T09:00:00Z", "finished_at": "2026-10-18T09:01:00Z", "input_digest": D0,
        "error": {"kind": "backend_error", "message": "boom"}})
    assert ev["because"] == "implement 第 1 次尝试失败（backend_error）：boom"


def test_retry_after_is_shown_as_integer():
    assert _failed(retry_after_seconds=60.0)["because"].endswith("，建议 60 秒后再试")


def test_provider_without_model_is_not_glued_to_the_word_quota():
    ev = _failed()
    r = {**ev["payload"]["result"], "call": {"provider": "codex", "model": "", "temperature": None, "prompt_digest": D0}}
    r["call"].pop("model")
    again = E.node_failed(run_id="r1", ts="2026-10-18T09:01:00Z", round=1, branch="main", result=r)
    assert again["because"] == "implement 的 codex 额度用完（第 2 次尝试）"

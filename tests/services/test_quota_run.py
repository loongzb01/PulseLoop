"""quota_exhausted 经完整 run：agent 用 opencode（假可执行）额度用完，节点不原地重跑、不走 retry.from，本轮 failure，
进度里写"额度用完"。对照：同一 loop 里普通 backend_error 会按 infra_retries 原地重跑（证明这里的不重跑不是 loop 写错）。"""
import asyncio

import pytest

from tests.services.services_helpers import ROOT, coding_loop, read_events
from pulseloop.kernel import types
from pulseloop.services.progress import progress
from pulseloop.services.run import RunOptions, run

pytestmark = pytest.mark.integration


@pytest.fixture
def fake_opencode(monkeypatch, tmp_path):
    monkeypatch.setenv("PULSELOOP_OPENCODE", str(ROOT / "tests/runtime/fake_opencode.py"))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "oc-home"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-fake-deepseek-value")


def _loop(task):
    loop, variables = coding_loop(task="{{vars.task}}")
    engineer = loop["nodes"]["engineer"]
    engineer["params"] = {"task": "{{vars.task}}", "backend": "opencode", "model": "deepseek/deepseek-flash",
                          "env": ["DEEPSEEK_API_KEY"], "write_paths": ["src/", "tests/"]}
    engineer["retry"] = {"from": "engineer", "max": 2}   # 连指向自身的业务重试也不许为额度用完触发
    engineer["infra_retries"] = 2
    return loop, {"task": task}


def _run(tmp_path, write_loop, task):
    loop, variables = _loop(task)
    opts = RunOptions(repo=tmp_path / "repo", run_root=tmp_path / "pl", run_id="r1", vars=variables)
    out = asyncio.run(run(write_loop(loop), opts))
    return out, read_events(out.run_dir)


def test_quota_exhausted_fails_round_without_rerun_or_retry(tmp_path, repo, write_loop, fake_opencode):
    out, events = _run(tmp_path, write_loop, "OC_QUOTA 做事")
    assert out.status == "failure"
    assert all(types.validate("event", e) == [] for e in events)
    started = [e for e in events if e["type"] == "node_started" and e["node"] == "engineer"]
    assert len(started) == 1                                        # 没有原地重跑
    assert not [e for e in events if e["type"] == "retry_scheduled"]  # 没有 retry.from
    failed = [e for e in events if e["type"] == "node_failed" and e["node"] == "engineer"]
    assert len(failed) == 1 and failed[0]["payload"]["result"]["error"]["kind"] == "quota_exhausted"
    assert failed[0]["payload"]["result"]["error"]["reset_at"] == "2026-10-19T08:53:20Z"
    assert not [e for e in events if e["type"] == "node_started" and e["node"] in ("tests", "review", "approve")]
    assert [e["payload"]["outcome"] for e in events if e["type"] == "round_finished"] == ["failure"]
    assert [e["payload"]["status"] for e in events if e["type"] == "run_finished"] == ["failure"]
    lines = progress(out.run_dir)["lines"]
    quota = [line for line in lines if "额度用完" in line]
    assert quota and "engineer 的 opencode（deepseek/deepseek-flash）额度用完" in quota[0]
    assert "2026-10-19T08:53:20Z" in quota[0]                       # 恢复时间一并给人看


def test_ordinary_backend_error_is_rerun_in_place_unlike_quota(tmp_path, repo, write_loop, fake_opencode):
    out, events = _run(tmp_path, write_loop, "error")   # fake_opencode 的 provider.no-route：backend_error
    assert out.status == "failure"
    started = [e for e in events if e["type"] == "node_started" and e["node"] == "engineer"]
    assert len(started) == 3                                         # 1 次 + infra_retries=2 次原地重跑
    kinds = [e["payload"]["result"]["error"]["kind"] for e in events if e["type"] == "node_failed"]
    assert kinds == ["backend_error"] * 3

"""真实 Store/调度/节点入口：反馈改变下一次 agent 任务，而非只改事件展示。"""
import asyncio
import json

import pytest

from pulseloop.kernel import types
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.models.base import ModelResult
from pulseloop.runtime.support import RuntimeFailure
from pulseloop.services.common import Hooks
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import read_events

pytestmark = pytest.mark.integration
REASONS = ["缺少负指数测试", "保持已有 add 行为"]
TASK = "给 src/calc.py 加一个 power(a, b) 函数并在 tests/test_calc.py 补测试"


def feedback_loop(kind):
    params = {"judge": {"prompt": "审阅", "backend": "fake"},
              "check": {"provider": "fake"},
              "program": {"argv": ["fake-check"]},
              "model": {"prompt": "审阅", "provider": "fake", "output_schema": {"type": "object"}}}[kind]
    return {"schema": "pulseloop.loop/2", "name": "feedback", "vars": {"task": {"default": "默认任务"}},
            "nodes": {"engineer": {"kind": "agent", "params": {"task": "{{vars.task}}"}},
                      "verify": {"kind": kind, "params": params, "timeout_seconds": 10,
                                 "retry": {"from": "engineer", "max": 1}}},
            "edges": [{"from": "engineer", "to": "verify"}]}


def install_feedback_plugins(monkeypatch):
    tasks = []
    class Agent:
        async def run(self, task, *args, **kwargs):
            tasks.append(task)
            return BackendResult("session", "已完成" if len(tasks) == 1 else "修改了负指数测试", {}, 0)
    def fixed():
        return all(reason in tasks[-1] for reason in REASONS)
    class Judge:
        async def run(self, *args, **kwargs):
            return BackendResult("judge", json.dumps({"verdict": "pass" if fixed() else "block",
                                                       "reasons": [] if fixed() else REASONS}), {}, 0)
    class Check:
        async def check(self, *args):
            return {"status": "pass" if fixed() else "fail",
                    "findings": [] if fixed() else [{"severity": "error", "message": r} for r in REASONS]}
    async def program(*args):
        if not fixed():
            raise RuntimeFailure("exit_code", "；".join(REASONS), exit_code=1)
        return {}
    class Model:
        default_model = "offline"
        async def complete(self, *args, **kwargs):
            return ModelResult(await program(), {})
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Agent())
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Judge())
    monkeypatch.setattr("pulseloop.runtime.nodes.check.plugin", lambda *args: Check())
    monkeypatch.setattr("pulseloop.runtime.nodes.program.execute_program", program)
    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *args: Model())
    return tasks


@pytest.mark.parametrize("kind", ["judge", "check", "program", "model"])
@pytest.mark.parametrize("human", [None, "请先保留接口"])
def test_retry_feedback_reaches_agent_and_converges(tmp_path, repo, write_loop, monkeypatch, kind, human):
    tasks = install_feedback_plugins(monkeypatch)
    path = write_loop(feedback_loop(kind))
    opts = RunOptions(repo=repo, run_root=tmp_path / "root", run_id="test", vars={"task": TASK})
    def stop_after_verdict(event, state):
        if event["type"] in ("node_finished", "node_failed") and event.get("node") == "verify":
            raise asyncio.CancelledError()
    if human:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run(path, opts, hooks=Hooks(on_event=stop_after_verdict)))
        out = asyncio.run(resume(tmp_path / "root/runs/feedback/test", {"action": "note", "by": "tester", "note": human}))
    else:
        out = asyncio.run(run(path, opts))
    assert out.status == "success"
    events = read_events(out.run_dir)
    word = {"judge": "判 block", "check": "判 fail"}.get(kind, "未通过")   # 2026-11-01 note 格式：标明谁否的
    # 2026-11-26 retry-continue：最近一次否决写成全文块，各条理由一条一段（program/model 的理由是失败 message 一条）
    block = ("> 缺少负指数测试；保持已有 add 行为" if kind in ("program", "model")
             else "> 缺少负指数测试\n>\n> 保持已有 add 行为")
    note = "\n".join(([f"人工留言：{human}"] if human else []) + ["engineer 在本运行里已被否决 1 次，理由按时间：",
                                                               f"第 1 轮第 1 次尝试，verify {word}：", block])
    assert [e["payload"].get("note") for e in events if e["type"] == "retry_scheduled"] == [note]
    assert tasks == [TASK, TASK + "\n" + note + "\n最近一次的改动已撤回，工作区是它开始前的样子，请避开这些问题重新做"]
    results = [e["payload"]["result"] for e in events if e["type"] == "node_finished" and e["node"] == "engineer"]
    assert results[0]["input_digest"] != results[1]["input_digest"]  # 树和任务本体未变，反馈也是输入身份
    assert all(not types.validate("event", e) for e in events)


@pytest.mark.parametrize("window", ["retry_scheduled", "node_started"])
def test_retry_feedback_survives_crash(tmp_path, repo, write_loop, monkeypatch, window):
    tasks = install_feedback_plugins(monkeypatch)
    opts = RunOptions(repo=repo, run_root=tmp_path / "root", run_id="crash", vars={"task": TASK})
    def crash(event, state):
        if event["type"] == window and event.get("node") == "engineer" and (window == "retry_scheduled" or event["attempt"] == 2):
            raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(feedback_loop("judge")), opts, hooks=Hooks(on_event=crash)))
    out = asyncio.run(resume(tmp_path / "root/runs/feedback/crash"))
    assert out.status == "success" and len(tasks) == 2
    assert "> 缺少负指数测试\n>\n> 保持已有 add 行为" in tasks[-1]   # 2026-11-26：最近一次否决是全文块
    assert sum(e["type"] == "retry_scheduled" for e in read_events(out.run_dir)) == 1


@pytest.mark.parametrize("transport", ["provider", "backend"])
def test_judge_gets_task_and_indirect_current_agent_summary(tmp_path, repo, write_loop, monkeypatch, transport):
    from tests.services.services_helpers import check_pass
    seen = []
    class Agent:
        async def run(self, *args, **kwargs):
            return BackendResult("agent", "新增 power，负指数测试通过", {}, 0)
    def judge(prompt):
        seen.append(prompt)
        ok = TASK in prompt and "新增 power，负指数测试通过" in prompt
        return {"verdict": "pass" if ok else "needs_human", "reasons": [] if ok else ["未提供任务或 agent 总结"]}
    class Backend:
        async def run(self, prompt, *args, **kwargs):
            return BackendResult("judge", json.dumps(judge(prompt)), {}, 0)
    class Model:
        default_model = "offline"
        async def complete(self, prompt, **kwargs):
            return ModelResult(judge(prompt), {})
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Agent())
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Backend())
    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *args: Model())
    loop = feedback_loop("judge")
    loop["nodes"]["tests"] = {"kind": "check", "params": check_pass()}
    loop["nodes"]["verify"] = {"kind": "judge", "params": {"prompt": "审查是否符合任务", transport: "fake"}}
    loop["edges"] = [{"from": "engineer", "to": "tests"}, {"from": "tests", "to": "verify"}]
    out = asyncio.run(run(write_loop(loop), RunOptions(repo=repo, run_root=tmp_path / "root", vars={"task": TASK})))
    assert out.status == "success"  # 修前会像真实 seq 30 一样 needs_human
    assert len(seen) == 1 and '"status": "pass"' in seen[0]
    assert seen[0].index(TASK) < seen[0].index("新增 power")
    # 契约（loop.schema.json judge.prompt）：API 型 provider 附工作树 diff；CLI 型 backend 自己看工作区，不附。
    if transport == "provider":
        assert seen[0].index("新增 power") < seen[0].index("工作树 diff")
    else:
        assert "工作树 diff" not in seen[0]


@pytest.mark.parametrize("explicit", [False, True])
def test_run_root_is_parent_of_store_runs(tmp_path, repo, write_loop, explicit):
    loop = {"schema": "pulseloop.loop/2", "name": "layout", "nodes": {"g": {"kind": "gate", "params": {}}}, "edges": []}
    root = tmp_path / "custom root" if explicit else repo / ".pulseloop"
    out = asyncio.run(run(write_loop(loop), RunOptions(repo=repo, run_root=root if explicit else None, run_id="r1")))
    assert out.status == "success" and out.run_dir == root / "runs/layout/r1"
    assert not (root / "runs/runs").exists()

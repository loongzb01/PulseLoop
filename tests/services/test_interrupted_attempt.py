"""被中断的尝试记真实开始时间与已落盘产物（bughunt 第一次真跑 #8）：
本进程被取消时当场写"运行被取消"，进程没了由 resume 补记"运行进程在它结束前退出"；started_at 都取该尝试的 node_started。"""
import asyncio

import pytest

from pulseloop.kernel import types
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.services.resume import resume
from pulseloop.services.run import INTERRUPTED_CANCELLED, INTERRUPTED_EXITED, RunOptions, Runner, run
from tests.services.services_helpers import read_events

pytestmark = pytest.mark.integration


def agent_loop():
    return {"schema": "pulseloop.loop/2", "name": "hold", "nodes": {
        "work": {"kind": "agent", "params": {"task": "work"}, "ends": "success"}}, "edges": [],
        "iteration": {"max_rounds": 1}}


def install(monkeypatch):
    """第 1 次：先从流里报两条事件，然后卡住等被取消；之后的尝试正常完成。"""
    calls = []
    class Agent:
        async def run(self, task, cwd, *args, on_event=None, **kwargs):
            calls.append(task)
            if len(calls) == 1:
                on_event({"type": "session", "session_id": "s1"})
                on_event({"type": "tool", "name": "pytest"})
                await asyncio.sleep(3600)
            return BackendResult("s2", "做完了", {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Agent())
    return calls


def _streaming(run_dir):
    """后端已把会话 id 报上来（node_progress.session_id 落盘）：流里的事件已进了 runtime 的收集。"""
    try:
        return any(e["type"] == "node_progress" and "session_id" in e["payload"] for e in read_events(run_dir))
    except (OSError, ValueError):   # 文件还没建或正写到半行
        return False


async def cancel_once_started(path, opts):
    task = asyncio.create_task(run(path, opts))
    for _ in range(400):
        if _streaming(opts.run_root / "runs/hold/r1"):
            break
        await asyncio.sleep(0.05)
    else:
        task.cancel()
        raise AssertionError("后端 20 秒内没开始出流")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def interrupted(events):
    failed = [e for e in events if e["type"] == "node_failed"]
    assert len(failed) == 1 and failed[0]["payload"]["result"]["error"]["kind"] == "interrupted"
    return failed[0]["payload"]["result"]


def opts(tmp_path):
    return RunOptions(repo=tmp_path / "repo", run_root=tmp_path / "pl", run_id="r1")


def test_cancelled_attempt_keeps_start_time_and_backend_log(tmp_path, repo, write_loop, monkeypatch):
    install(monkeypatch)
    o = opts(tmp_path)
    asyncio.run(cancel_once_started(write_loop(agent_loop()), o))
    run_dir = o.run_root / "runs/hold/r1"
    events = read_events(run_dir)
    result = interrupted(events)
    start = next(e for e in events if e["type"] == "node_started" and e["attempt"] == 1)
    assert result["error"]["message"] == INTERRUPTED_CANCELLED
    assert result["started_at"] == start["ts"] and result["finished_at"] >= start["ts"]
    assert "backend.jsonl" in result["artifacts"] and "process.json" not in result["artifacts"]
    lines = (run_dir / "nodes/r1/work.1/backend.jsonl").read_text(encoding="utf-8").splitlines()
    assert [l for l in lines if '"tool"' in l]   # 取消前流里已有的事件落了盘
    assert "上次运行" not in events[-1]["because"]

    done = asyncio.run(resume(run_dir))
    assert done.status == "success"
    assert all(not types.validate("event", e) for e in read_events(run_dir))


def test_process_gone_is_backfilled_by_resume_with_real_start(tmp_path, repo, write_loop, monkeypatch):
    """进程被 SIGKILL 一类：当场收尾没写成（这里让它什么也不做），resume 补记；内存里的流拿不回来，产物列表为空。"""
    install(monkeypatch)
    async def gone(self):
        await self._cancel_tasks()
    monkeypatch.setattr(Runner, "_cancel_and_interrupt", gone)
    o = opts(tmp_path)
    asyncio.run(cancel_once_started(write_loop(agent_loop()), o))
    run_dir = o.run_root / "runs/hold/r1"
    assert not [e for e in read_events(run_dir) if e["type"] == "node_failed"]
    (run_dir / "nodes/r1/work.1/backend.jsonl").unlink(missing_ok=True)   # SIGKILL 时 runtime 来不及写

    done = asyncio.run(resume(run_dir))
    assert done.status == "success"
    events = read_events(run_dir)
    result = interrupted(events)
    start = next(e for e in events if e["type"] == "node_started" and e["attempt"] == 1)
    assert result["error"]["message"] == INTERRUPTED_EXITED
    assert result["started_at"] == start["ts"]
    assert result["artifacts"] == []
    assert all(not types.validate("event", e) for e in events)

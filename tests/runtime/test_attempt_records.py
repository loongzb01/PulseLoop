"""一次尝试的记录（bughunt 第一次真跑 #8、#12）：被取消时已收集的 backend.jsonl 落盘再抛；
usage 不合规的提醒每次尝试只说一次，之后静默规范化。"""
import asyncio

import pytest

from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.nodes.base import run

BAD = {"input_tokens": 10.7, "output_tokens": -1}   # 取整 + 负数丢弃：规范化后与原值不同


def test_cancelled_attempt_writes_collected_backend_log(context, monkeypatch):
    streamed = asyncio.Event()
    class Backend:
        async def run(self, task, cwd, *args, on_event=None, **kwargs):
            on_event({"type": "tool", "name": "pytest"})
            on_event({"type": "tool", "name": "grep"})
            streamed.set()
            await asyncio.sleep(3600)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Backend())
    ctx = context("agent", {"task": "找 bug"})

    async def main():
        task = asyncio.create_task(run(ctx))
        await asyncio.wait_for(streamed.wait(), 20)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    lines = (ctx.node_dir / "backend.jsonl").read_text(encoding="utf-8").splitlines()
    assert ['"pytest"' in lines[0], '"grep"' in lines[1]] == [True, True] and len(lines) == 2


def test_usage_normalized_note_once_per_attempt(context, monkeypatch):
    class Backend:
        async def run(self, task, cwd, *args, on_event=None, **kwargs):
            for n in range(5):
                on_event({"type": "turn", "usage": {**BAD, "input_tokens": 10.7 + n}})
            return BackendResult("s", "完成", {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Backend())
    result, progress = asyncio.run(run(context("agent", {"task": "找 bug"})))
    assert result["status"] == "ok"
    notes = [p["note"] for p in progress if "已规范化" in p.get("note", "")]
    assert len(notes) == 1 and notes[0].startswith("backend 上报的 usage 不合规，已规范化")
    assert [p["usage"]["input_tokens"] for p in progress if "usage" in p] == [10, 11, 12, 13, 14]  # 规范化照做
    # 下一次尝试是新的 Attempt，再遇到会再提醒一次
    _, again = asyncio.run(run(context("agent", {"task": "找 bug"})))
    assert len([p for p in again if "已规范化" in p.get("note", "")]) == 1

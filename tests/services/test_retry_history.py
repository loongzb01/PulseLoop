"""重试 note 带同一个重试目标的全部业务否决（bughunt 首跑 #4；2026-11-01 S1 由按边改为按目标）：真实 Store/调度/节点入口，假后端。"""
import asyncio
import json

import pytest

from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.support import RuntimeFailure
from pulseloop.services import run as run_mod
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import read_events

pytestmark = pytest.mark.integration
BLOCKS = [["候选 A 是重复的"], ["候选 B 入参越界", "换一个函数"], ["候选 C 不可复现"]]


def history_loop(max_retry=3, rounds=1):
    loop = {"schema": "pulseloop.loop/2", "name": "history",
            "nodes": {"hunt": {"kind": "agent", "params": {"task": "找 bug"}},
                      "judge": {"kind": "judge", "params": {"prompt": "审阅", "backend": "fake"}, "timeout_seconds": 10,
                                "retry": {"from": "hunt", "max": max_retry}}},
            "edges": [{"from": "hunt", "to": "judge"}]}
    if rounds > 1:
        loop["iteration"] = {"max_rounds": rounds}
    return loop


def install(monkeypatch, verdicts):
    """verdicts 按 judge 调用顺序：reasons 列表 = block，"pass" = 通过，"infra" = 后端故障。"""
    tasks, calls = [], iter(verdicts)

    class Agent:
        async def run(self, task, *args, **kwargs):
            tasks.append(task)
            return BackendResult("session", f"第 {len(tasks)} 个候选", {}, 0)

    class Judge:
        async def run(self, *args, **kwargs):
            v = next(calls)
            if v == "infra":
                raise RuntimeFailure("backend_error", "连接被重置")
            return BackendResult("judge", json.dumps({"verdict": "pass" if v == "pass" else "block",
                                                       "reasons": [] if v == "pass" else v}), {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Agent())
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Judge())
    return tasks


def notes(out):
    return [e["payload"]["note"] for e in read_events(out.run_dir)
            if e["type"] == "retry_scheduled" and e["node"] == "hunt"]


def test_third_retry_note_carries_all_earlier_rejections(tmp_path, repo, write_loop, monkeypatch):
    """三次 block：第三次重跑的 note 按时间列出前两次否决和这一次，尝试号是被否的 hunt 尝试；中间一次后端故障不算理由。"""
    tasks = install(monkeypatch, [BLOCKS[0], "infra", BLOCKS[1], BLOCKS[2], "pass"])
    out = asyncio.run(run(write_loop(history_loop()), RunOptions(repo=repo, run_root=tmp_path / "root", run_id="t")))
    assert out.status == "success" and len(tasks) == 4
    third = notes(out)[2]
    assert third.split("\n") == ["hunt 在本运行里已被否决 3 次，理由按时间：",
                                 "第 1 轮第 1 次尝试，judge 判 block：候选 A 是重复的",
                                 "第 1 轮第 2 次尝试，judge 判 block：候选 B 入参越界；换一个函数",
                                 "第 1 轮第 3 次尝试，judge 判 block：", "> 候选 C 不可复现"]   # 2026-11-26：最近一次全文块
    assert "连接被重置" not in third and "后端" not in third
    assert all(r in tasks[3] for b in BLOCKS for r in b)   # 真交到第四次 hunt 的任务里
    assert notes(out)[0] == "hunt 在本运行里已被否决 1 次，理由按时间：\n第 1 轮第 1 次尝试，judge 判 block：\n> 候选 A 是重复的"


def test_history_capped_with_omitted_count(tmp_path, repo, write_loop, monkeypatch):
    """超过上限只留最新的并写"更早 N 条略"。"""
    monkeypatch.setattr(run_mod, "RETRY_HISTORY", 2)
    install(monkeypatch, [*BLOCKS, "pass"])
    out = asyncio.run(run(write_loop(history_loop()), RunOptions(repo=repo, run_root=tmp_path / "root", run_id="t")))
    assert out.status == "success"
    assert notes(out)[2].split("\n") == ["hunt 在本运行里已被否决 3 次（更早 1 条略），理由按时间：",
                                         "第 1 轮第 2 次尝试，judge 判 block：候选 B 入参越界；换一个函数",
                                         "第 1 轮第 3 次尝试，judge 判 block：", "> 候选 C 不可复现"]


def test_history_spans_rounds(tmp_path, repo, write_loop, monkeypatch):
    """跨轮：第 2 轮的重跑也记得第 1 轮被否的候选。"""
    install(monkeypatch, [BLOCKS[0], "pass", BLOCKS[1], "pass"])
    out = asyncio.run(run(write_loop(history_loop(rounds=2)), RunOptions(repo=repo, run_root=tmp_path / "root", run_id="t")))
    assert out.status == "success"
    assert notes(out)[1].split("\n") == ["hunt 在本运行里已被否决 2 次，理由按时间：",
                                         "第 1 轮第 1 次尝试，judge 判 block：候选 A 是重复的",
                                         "第 2 轮第 1 次尝试，judge 判 block：", "> 候选 B 入参越界", ">", "> 换一个函数"]

"""第六轮 J 线（kernel-log6）在公开用例上的回归：定义副本保留声明顺序（B-01）。
全部离线：本地 program、临时 git 仓库、固定时钟。"""
import asyncio
import json
import sys

import pytest

from pulseloop.kernel.events import digest
from pulseloop.kernel.store import Store
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run
from pulseloop.services.simulate import simulate
from tests.services.services_helpers import read_events

pytestmark = pytest.mark.integration

NOW = "2026-11-17T12:00:00Z"
OK = "print('{}')"


def clock():
    return NOW


def _prog(**extra):
    return {"kind": "program", "timeout_seconds": 30, "params": {"argv": [sys.executable, "-B", "-c", OK]}, **extra}


def _split():
    """声明顺序 z、a：z 带 ends=success，a 带 ends=failure，汇入同一末节点。按键名排序会变成 a 先跑。"""
    return {"schema": "pulseloop.loop/2", "name": "order",
            "nodes": {"z": _prog(ends="success"), "a": _prog(ends="failure"),
                      "tail": {"kind": "notify", "params": {"message": "x"}}},
            "edges": [{"from": "a", "to": "tail"}, {"from": "z", "to": "tail"}]}


def test_b01_simulate_and_run_agree_with_authored_order(tmp_path, repo, write_loop):
    """公开 simulate 对原定义与运行目录副本结果相同；真跑（用副本）与 simulate 原定义一致。"""
    loop = _split()
    authored = asyncio.run(simulate(loop))
    with Store.create(tmp_path / "s", loop, "r") as st:
        stored = asyncio.run(simulate(st.loop()))
    assert (authored.status, authored.data.get("path")) == (stored.status, stored.data.get("path"))
    assert authored.status == "success"
    out = asyncio.run(run(write_loop(loop), RunOptions(repo=repo, run_root=tmp_path / "pl", run_id="r1"), clock=clock))
    assert out.status == "success", out
    assert list(json.loads((out.run_dir / "loop.json").read_text(encoding="utf-8"))["nodes"]) == ["z", "a", "tail"]
    finished = [e for e in read_events(out.run_dir) if e["type"] == "round_finished"]
    assert finished[-1]["payload"]["ended_by"] == "z"


def test_b01_old_sorted_copy_resumes(tmp_path, repo, write_loop):
    """修前建的运行目录（副本按键名排序）：修后照旧 open、digest 核对通过、能 resume 到结束。"""
    loop = {"schema": "pulseloop.loop/2", "name": "sorted",
            "nodes": {"zgate": {"kind": "gate", "params": {"mode": "human", "prompt": "批准吗"}},
                      "awork": _prog(ends="success")},
            "edges": [{"from": "zgate", "to": "awork"}]}
    out = asyncio.run(run(write_loop(loop), RunOptions(repo=repo, run_root=tmp_path / "pl", run_id="r1"), clock=clock))
    assert out.status == "paused" and out.pause["node"] == "zgate", out
    path = out.run_dir / "loop.json"
    path.write_text(json.dumps(loop, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert list(json.loads(path.read_text(encoding="utf-8"))["nodes"]) == ["awork", "zgate"]
    done = asyncio.run(resume(out.run_dir, {"action": "approve", "by": "t"}, clock=clock))
    assert done.status == "success", done
    assert read_events(out.run_dir)[0]["payload"]["loop_digest"] == digest(loop)

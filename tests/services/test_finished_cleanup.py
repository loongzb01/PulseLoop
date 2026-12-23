"""定局并清理（RunOptions.cleanup）后的运行目录：resume、inspect、wait（progress）只读日志，不要工作树；
没定局的运行仍要求工作树在。"""
import asyncio
import shutil
from pathlib import Path

import pytest

from tests.services.services_helpers import emit_params, git
from pulseloop.services.inspect import inspect
from pulseloop.services.progress import progress
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run

pytestmark = pytest.mark.integration

PUB = {"schema": "pulseloop.loop/2", "name": "pub", "publish": {"to": "main"},
       "nodes": {"w": {"kind": "program", "timeout_seconds": 30, "params": {"argv": [
           "python3", "-c", "import json,sys; json.load(sys.stdin); open('out.txt','w').write('x'); "
                            "print(json.dumps({'done': True}))"]}},
                 "approve": {"kind": "gate", "ends": "success",
                             "params": {"mode": "human", "reason": "merge_review", "prompt": "发布吗"}}},
       "edges": [{"from": "w", "to": "approve"}]}


def _opts(tmp_path, repo, run_id):
    return RunOptions(repo=repo, run_root=tmp_path / "runs", run_id=run_id, cleanup=True)


def test_finished_and_cleaned_run_reads_log_only(tmp_path, repo, write_loop):
    loop = {"schema": "pulseloop.loop/2", "name": "hello",
            "nodes": {"step": {"kind": "program", "params": emit_params([{"done": True}]), "timeout_seconds": 30}},
            "edges": []}
    done = asyncio.run(run(write_loop(loop), _opts(tmp_path, repo, "r1")))
    assert done.status == "success" and "保留分支" not in (done.warning or "")
    run_dir = Path(done.run_dir)
    assert not (run_dir / "workspace").exists() and git(repo, "branch", "--list", "pl/*") == ""
    log = (run_dir / "events.jsonl").read_bytes()

    again = asyncio.run(resume(run_dir))
    assert (again.status, again.stop_reason, again.reason, again.run_dir) == \
        (done.status, done.stop_reason, done.reason, run_dir)
    seen = []
    replayed = asyncio.run(resume(run_dir, None, history=True, options=RunOptions(cleanup=True),
                                  hooks=type("H", (), {"on_event": lambda self, ev, st: seen.append(ev["type"])})()))
    assert replayed.status == "success" and replayed.errors == []
    assert seen and seen[-1] == "run_finished"                # history 交付的是旧日志
    # 定局后再带回答：没有去处，报 RUN_FINISHED 而不是 ok 原样返回终态（2026-10-29 审计 C18）
    answered = asyncio.run(resume(run_dir, {"action": "approve", "by": "demo-user"}, options=RunOptions(cleanup=True)))
    assert answered.status == "invalid" and answered.errors[0]["code"] == "RUN_FINISHED"
    assert "回答 approve未记录" in answered.errors[0]["message"] and answered.errors[0]["fix"] == f"inspect {run_dir}"
    looked = asyncio.run(inspect(run_dir))
    assert looked.status == "success" and looked.errors == []
    waited = progress(run_dir)
    assert waited["status"] == "success" and waited["pause"] is None and waited["lines"]
    assert (run_dir / "events.jsonl").read_bytes() == log      # 一条事件都没加
    assert not (run_dir / "workspace").exists()


def test_published_run_resumes_as_is_after_cleanup(tmp_path, repo, write_loop):
    """人批准、发布后定局才清；再 resume 原样返回终态。"""
    paused = asyncio.run(run(write_loop(PUB), _opts(tmp_path, repo, "p1")))
    assert paused.status == "paused" and (Path(paused.run_dir) / "workspace" / "out.txt").is_file()
    done = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "demo-user", "pause_seq": paused.pause["seq"]},
                              options=RunOptions(cleanup=True)))
    assert done.status == "success" and not (Path(done.run_dir) / "workspace").exists()
    assert git(repo, "show", "main:out.txt") == "x"
    stale = asyncio.run(resume(done.run_dir, {"action": "approve", "by": "demo-user", "pause_seq": paused.pause["seq"]}))
    assert stale.status == "invalid" and stale.errors[0]["code"] == "STALE_ANSWER"   # 过期回答照旧拒绝
    assert asyncio.run(resume(done.run_dir)).status == "success"


def test_resume_keeps_cleanup_and_design_warnings(tmp_path, repo, write_loop):
    """resume 定局时清理提醒与设计提醒并列，和 run 一样不互吞。"""
    keep = {**PUB, "name": "keep", "publish": None}
    del keep["publish"]
    paused = asyncio.run(run(write_loop(keep), _opts(tmp_path, repo, "k1")))
    done = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "demo-user"}, options=RunOptions(cleanup=True)))
    assert done.status == "success"
    assert "保留分支 pl/keep/k1" in done.warning and "没走过设计和回读" in done.warning
    assert git(repo, "show", "pl/keep/k1:out.txt") == "x"


def test_unfinished_run_still_needs_workspace(tmp_path, repo, write_loop):
    """暂停中（可恢复）的运行不清；工作树被人删了仍报 WORKSPACE_MISSING，不写日志。"""
    paused = asyncio.run(run(write_loop(PUB), _opts(tmp_path, repo, "p2")))
    assert paused.status == "paused"
    run_dir = Path(paused.run_dir)
    log = (run_dir / "events.jsonl").read_bytes()
    shutil.rmtree(run_dir / "workspace")
    for answer in (None, {"action": "approve", "by": "demo-user"}):
        out = asyncio.run(resume(run_dir, answer))
        assert out.status == "invalid" and out.errors[0]["code"] == "WORKSPACE_MISSING"
    assert (run_dir / "events.jsonl").read_bytes() == log
    assert asyncio.run(inspect(run_dir)).status == "paused" and progress(run_dir)["status"] == "paused"

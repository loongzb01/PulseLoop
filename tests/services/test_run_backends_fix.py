"""run-backends 批 services 回归：R1 simulate 接轮间 decide、R2 环境前置分类、R3 run_finished because、
CLI-B5 run_id 消息不连坐、CLI-B8 demo 普通文件 BAD_PATH、CLI-B10 demo 拒绝负 speed。"""
import asyncio
import json
import os
import stat
from pathlib import Path

import pytest

from pulseloop.kernel import events as E
from pulseloop.services.demo import demo
from pulseloop.services.run import RunOptions, run
from pulseloop.services.simulate import simulate

from tests.services.services_helpers import example, git

ROOT = Path(__file__).resolve().parents[2]
CODING_LOOP = ROOT / "evals" / "fixtures" / "coding_loop" / "loop.json"


def _coding_variant(**iteration):
    """bughunt-run q5b 的 coding_loop 变体：去掉 budget.rounds，换上指定 iteration。"""
    loop = json.loads(CODING_LOOP.read_text(encoding="utf-8"))
    loop["boundary"]["budget"].pop("rounds", None)
    loop["iteration"] = iteration
    return loop


# R1：轮间决策进 simulate——review_every=1 必须报 plan_review 暂停（回读靠它）
def test_simulate_review_every_reports_plan_review():
    out = asyncio.run(simulate(_coding_variant(max_rounds=3, review_every=1), rounds=3))
    assert [p["reason"] for p in out.data["pauses"]].count("plan_review") == 2  # 第 1、2 轮后各一次
    decisions = [s for s in out.data["path"] if s["step"] == "decision"]
    assert [d["action"] for d in decisions] == ["pause", "pause", "stop"]
    assert out.status == "success" and out.stop_reason == "rounds"
    assert len(out.data["rounds"]) == 3


def test_simulate_plan_review_is_terminal_pause_without_answer():
    loop = example("loop_iterative.json")
    loop["iteration"]["review_every"] = 1
    out = asyncio.run(simulate(loop, rounds=3, answer=None))
    assert out.status == "paused" and out.pause["reason"] == "plan_review"
    assert len(out.data["rounds"]) == 1


def test_simulate_select_ask_reports_select_frontier():
    loop = example("loop_iterative.json")
    loop["iteration"]["select"] = "ask"
    out = asyncio.run(simulate(loop, rounds=2))
    assert "select_frontier" in [p["reason"] for p in out.data["pauses"]]
    # 模拟输出不带指标，improve 接纳不成立：轮次用完时一轮都没接纳 → failure（2026-10-20 起看全程接纳）
    assert out.status == "failure"


def test_simulate_exit_and_budget_stop():
    loop = example("loop_iterative.json")
    loop["boundary"] = {"budget": {"rounds": 2}}
    out = asyncio.run(simulate(loop, rounds=5))  # exit 里的 builtin:budget 命中
    assert len(out.data["rounds"]) == 2 and out.stop_reason == "budget" and out.status == "failure"  # 两轮都没接纳
    reached = example("loop_iterative.json")
    out = asyncio.run(simulate(reached, rounds=5, outputs={"backtest": {"sharpe": 2.5}}))
    assert out.stop_reason == "goal_reached" and len(out.data["rounds"]) == 1


def test_simulate_decide_program_not_executed():
    loop = example("loop_iterative.json")
    loop["iteration"] = {"max_rounds": 2, "decide": {"argv": ["python3", "decide.py"], "timeout_seconds": 5}}
    out = asyncio.run(simulate(loop, rounds=3))
    assert any("不在模拟中执行" in p["message"] for p in out.data["problems"])
    assert len(out.data["rounds"]) == 2  # 记 problems 后按继续处理


# R2：环境性前置失败分类为带 fix 的错误，不落"多半是 bug"通道
def _loop_file(tmp_path):
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(example("loop_coding.json"), ensure_ascii=False), encoding="utf-8")
    return path


def test_run_non_git_repo_is_bad_repo(tmp_path):
    notgit = tmp_path / "notgit"
    notgit.mkdir()
    out = asyncio.run(run(_loop_file(tmp_path), RunOptions(repo=notgit, run_root=tmp_path / "rr", vars={"task": "t"})))
    assert out.status == "invalid"
    assert out.errors[0]["code"] == "BAD_REPO" and out.errors[0]["fix"]


def test_run_root_is_file(tmp_path, repo):
    afile = tmp_path / "afile"
    afile.write_text("x")
    out = asyncio.run(run(_loop_file(tmp_path), RunOptions(repo=repo, run_root=afile, vars={"task": "t"})))
    assert out.status == "invalid"
    assert out.errors[0]["code"] == "RUN_ROOT_NOT_DIR" and out.errors[0]["fix"]


def test_run_root_readonly(tmp_path, repo):
    readonly = tmp_path / "readonly"
    readonly.mkdir()
    readonly.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        out = asyncio.run(run(_loop_file(tmp_path), RunOptions(repo=repo, run_root=readonly / "sub", vars={"task": "t"})))
    finally:
        readonly.chmod(stat.S_IRWXU)
    assert out.status == "invalid"
    assert out.errors[0]["code"] == "RUN_ROOT_UNWRITABLE" and out.errors[0]["fix"]


# CLI-B5：run_id 非法只报 run_id，不连坐 repo
def test_bad_run_id_names_only_run_id(tmp_path, repo):
    out = asyncio.run(run(_loop_file(tmp_path), RunOptions(repo=repo, run_id="!!bad", vars={"task": "t"})))
    assert out.status == "invalid"
    assert "run_id" in out.errors[0]["message"] and "repo" not in out.errors[0]["message"]


def test_empty_repo_names_only_repo(tmp_path):
    out = asyncio.run(run(_loop_file(tmp_path), RunOptions(repo="  ", run_id="fine", vars={"task": "t"})))
    assert out.status == "invalid"
    assert "repo 不可为空" in out.errors[0]["message"] and "run_id" not in out.errors[0]["message"]


# CLI-B8：demo 给普通文件报 BAD_PATH 点名文件本身
def test_demo_plain_file_is_bad_path(tmp_path):
    notes = tmp_path / "notes.txt"
    notes.write_text("hello\n", encoding="utf-8")
    out = asyncio.run(demo(notes))
    assert out.status == "invalid"
    assert out.errors[0]["code"] == "BAD_PATH" and "notes.txt" in out.errors[0]["message"]


# CLI-B10：demo 拒绝负 speed
def test_demo_negative_speed_rejected(tmp_path):
    out = asyncio.run(demo(tmp_path, speed=-1))
    assert out.status == "invalid"
    assert out.errors[0]["code"] == "BAD_ARGS" and "speed" in out.errors[0]["message"]


# R3：run_finished 的 because 带 payload.reason；无 reason 时句式不变
def test_run_finished_because_carries_reason():
    c = {"run_id": "r", "ts": "2026-10-14T10:00:00Z", "round": 1, "branch": "main"}
    ev = E.run_finished(**c, status="failure", stop_reason="unrecoverable", totals={},
                        reason="目标分支 nosuch 不存在")
    assert ev["because"] == "运行结束：失败，原因：不可恢复的错误；目标分支 nosuch 不存在"
    plain = E.run_finished(**c, status="success", stop_reason="rounds", totals={})
    assert plain["because"] == "运行结束：成功，原因：轮次用完"

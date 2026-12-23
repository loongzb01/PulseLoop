"""人工回答在持锁接收时绑定暂停身份（2026-10-29 run-integrity，interfaces 审计 F1）。
record_answer 是 MCP/CLI --detach 的接收点：回答写进日志后由运行器 resume(run_dir, 交出的回答) 接着跑。
两个客户端都在第一关回答时，第二个请求不能落到第一个运行器跑到的下一关；冲突回答明确拒绝；显式过期拒绝；
回答落盘后运行器崩溃，不带回答的恢复照日志接续。全部离线：本地 program、临时 git 仓库、固定时钟、不起子进程。"""
import asyncio
import sys

import pytest

from pulseloop.services.common import Hooks
from pulseloop.services.resume import record_answer, resume
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import git, read_events

pytestmark = pytest.mark.integration

NOW = "2026-10-29T12:00:00Z"
EFFECT = "from pathlib import Path; Path('effect.txt').write_text('EXECUTED'); print('{}')"


def clock():
    return NOW


class Crash(BaseException):
    """运行器在这里死掉：不走优雅中断收尾。"""


def crash_after(kind):
    def on_event(ev, state):
        if ev["type"] == kind:
            raise Crash(kind)
    return Hooks(on_event=on_event)


def gate(prompt):
    return {"kind": "gate", "params": {"mode": "human", "reason": "merge_review", "prompt": prompt}}


def two_gates():
    return {"schema": "pulseloop.loop/2", "name": "twogates",
            "nodes": {"first": gate("只批准第一关？"), "second": gate("批准第二关？"),
                      "work": {"kind": "program", "timeout_seconds": 30, "ends": "success",
                               "params": {"argv": [sys.executable, "-B", "-c", EFFECT]}}},
            "edges": [{"from": "first", "to": "second"}, {"from": "second", "to": "work"}],
            "publish": {"to": "main"}}


def start(tmp_path, repo, write_loop, loop=None):
    out = asyncio.run(run(write_loop(loop or two_gates()), RunOptions(repo=repo, run_root=tmp_path / "pl", run_id="r1"),
                          clock=clock))
    assert out.status == "paused" and out.pause["node"] == "first", out
    return out.run_dir, out.pause["seq"]


def answers(run_dir):
    return [(e["payload"]["action"], e["payload"].get("pause_seq")) for e in read_events(run_dir) if e["type"] == "human_action"]


def receive(run_dir, answer):
    return asyncio.run(record_answer(run_dir, answer, clock=clock))


def runner(run_dir, answer=None):
    return asyncio.run(resume(run_dir, answer, clock=clock))


APPROVE = {"action": "approve", "by": "a"}


def test_duplicate_approval_does_not_rebind_to_next_gate(tmp_path, repo, write_loop):
    """两个请求都在第一关时到达（都没带 pause_seq）：第一个写进日志；第二个是同一个回答，不再写、不把动作交给运行器。
    第一个运行器跑到第二关后，第二个运行器只照日志接续：停在第二关，不批准它，program 不执行。"""
    d, first = start(tmp_path, repo, write_loop)
    assert receive(d, APPROVE) == (None, None)
    log = (d / "events.jsonl").read_bytes()
    assert receive(d, {**APPROVE, "by": "b"}) == (None, None)
    assert (d / "events.jsonl").read_bytes() == log
    a = runner(d)
    assert a.status == "paused" and a.pause["node"] == "second"
    b = runner(d)
    assert b.status == "paused" and b.pause["seq"] == a.pause["seq"]
    assert answers(d) == [("approve", first)]
    assert not (d / "workspace" / "effect.txt").exists() and git(repo, "ls-tree", "--name-only", "main", "effect.txt") == ""


def test_duplicate_with_explicit_pause_seq_is_idempotent(tmp_path, repo, write_loop):
    d, first = start(tmp_path, repo, write_loop)
    assert receive(d, {**APPROVE, "pause_seq": first}) == (None, None)
    assert receive(d, {**APPROVE, "pause_seq": first, "note": "再发一次"}) == (None, None)
    assert answers(d) == [("approve", first)]


def test_conflicting_answer_is_rejected_not_ignored(tmp_path, repo, write_loop):
    """第一关的批准已落盘、运行器还没接上：同一关的驳回明确拒绝（record_answer 与前台 resume 都是），日志不动；
    不带回答的恢复照已记的批准接着跑。"""
    d, first = start(tmp_path, repo, write_loop)
    assert receive(d, {**APPROVE, "pause_seq": first}) == (None, None)
    log = (d / "events.jsonl").read_bytes()
    for out in (receive(d, {"action": "reject", "by": "b", "pause_seq": first})[0],
                runner(d, {"action": "reject", "by": "b"})):
        assert out.status == "invalid" and out.errors[0]["code"] == "ANSWER_CONFLICT", out
        assert "已经回答过" in out.errors[0]["message"] and out.errors[0]["fix"].startswith("resume ")
    assert (d / "events.jsonl").read_bytes() == log
    after = runner(d)
    assert after.status == "paused" and after.pause["node"] == "second"
    assert answers(d) == [("approve", first)]


def test_explicitly_stale_answer_is_rejected(tmp_path, repo, write_loop):
    """运行已到第二关，带第一关 pause_seq 的批准是过期回答：拒绝且不写；不带 pause_seq 的回答才属于第二关。"""
    d, first = start(tmp_path, repo, write_loop)
    receive(d, {**APPROVE, "pause_seq": first})
    second = runner(d).pause["seq"]
    log = (d / "events.jsonl").read_bytes()
    for out in (receive(d, {**APPROVE, "pause_seq": first})[0], runner(d, {**APPROVE, "pause_seq": first})):
        assert out.status == "invalid" and out.errors[0]["code"] == "STALE_ANSWER"
    assert (d / "events.jsonl").read_bytes() == log
    assert receive(d, {**APPROVE, "pause_seq": second}) == (None, None)
    done = runner(d)
    assert done.status == "success" and answers(d) == [("approve", first), ("approve", second)]
    assert git(repo, "show", "main:effect.txt") == "EXECUTED"


def test_runner_crash_after_recorded_answer_resumes_from_log(tmp_path, repo, write_loop):
    """回答已落盘，运行器在 run_started 之后就死了：不带回答的恢复按日志里的批准接续，只记一条回答。"""
    d, first = start(tmp_path, repo, write_loop)
    assert receive(d, APPROVE) == (None, None)
    with pytest.raises(Crash):
        asyncio.run(resume(d, clock=clock, hooks=crash_after("run_started")))
    after = runner(d)
    assert after.status == "paused" and after.pause["node"] == "second", after
    assert answers(d) == [("approve", first)]


def test_note_on_half_answered_pause_is_written(tmp_path, repo, write_loop):
    d, first = start(tmp_path, repo, write_loop)
    receive(d, APPROVE)
    assert receive(d, {"action": "note", "by": "b", "note": "我也看过了"}) == (None, None)
    assert answers(d) == [("approve", first), ("note", None)]
    assert runner(d).pause["node"] == "second"


def crashed_mid_run(tmp_path, repo, write_loop):
    """work（program）开始后运行器死掉：没有暂停，也没定局；work 之后还有一道人工关卡。"""
    loop = {"schema": "pulseloop.loop/2", "name": "midrun",
            "nodes": {"work": {"kind": "program", "timeout_seconds": 30, "params": {"argv": [sys.executable, "-B", "-c", EFFECT]}},
                      "approve": {**gate("发布吗？"), "ends": "success"}},
            "edges": [{"from": "work", "to": "approve"}], "publish": {"to": "main"}}
    with pytest.raises(Crash):
        asyncio.run(run(write_loop(loop), RunOptions(repo=repo, run_root=tmp_path / "pl", run_id="r1"), clock=clock,
                        hooks=crash_after("node_started")))
    return tmp_path / "pl/runs/midrun/r1"


def test_answer_without_pause_is_bound_to_receipt_position(tmp_path, repo, write_loop):
    """没有暂停时收到的 stop 带着接收时的 after_seq 交给运行器：日志没动就照常停止。"""
    d = crashed_mid_run(tmp_path, repo, write_loop)
    out, passed = receive(d, {"action": "stop", "by": "t"})
    assert out is None and passed["after_seq"] == read_events(d)[-1]["seq"]
    done = runner(d, passed)
    assert (done.status, done.stop_reason) == ("stopped", "human")


def test_answer_without_pause_does_not_bind_to_later_pause(tmp_path, repo, write_loop):
    """同样收到 stop，但在它的运行器开锁之前另一个运行器已把运行推进到人工关卡：这个 stop 作废（STALE_ANSWER），
    不能被当成对新关卡的回答。"""
    d = crashed_mid_run(tmp_path, repo, write_loop)
    _, passed = receive(d, {"action": "stop", "by": "t"})
    other = runner(d)
    assert other.status == "paused" and other.pause["node"] == "approve"
    log = (d / "events.jsonl").read_bytes()
    late = runner(d, passed)
    assert late.status == "invalid" and late.errors[0]["code"] == "STALE_ANSWER"
    assert (d / "events.jsonl").read_bytes() == log and answers(d) == []

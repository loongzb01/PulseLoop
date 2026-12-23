"""simulate-fix 批回归（bughunt2-refix simulate 报告 SIM1–SIM6）：入口按 max_rounds 模拟、按 iteration.accept 接纳、
用户程序只跳过本条规则、restart 后在新支线继续、answer 按暂停种类映射、stopped 带 stop_reason。
另有五种形状与真跑（program 节点用假程序 emit.py）逐事件对比：review_every、accept 程序、exit 程序、restart、budget。"""
import asyncio
import copy
import json
import re

import pytest

from pulseloop.interfaces import cli
from pulseloop.services.common import Hooks
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run
from pulseloop.services.simulate import NODE_ANSWER, ROUND_ANSWER, SIM_ROUNDS, simulate

from tests.services.services_helpers import EMIT, read_events

METRICS = [{"name": "score", "from": "step.score"}]
STEP_OUT = {"score": 1}
# 真跑里假程序的返回 = simulate 对不执行的程序假定的中性返回
ACCEPT_FALSE = {"program": {"argv": ["python3", EMIT], "args": {"outputs": [{"accept": False}]}, "timeout_seconds": 30}}
CONTINUE = {"program": {"argv": ["python3", EMIT], "args": {"outputs": [{"decision": "continue"}]}, "timeout_seconds": 30}}


def base_loop(iteration=None, *, human_gate=False, **extra):
    loop = {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"step": {"kind": "program", "timeout_seconds": 30,
                               "params": {"argv": ["python3", EMIT], "args": {"outputs": [STEP_OUT]},
                                          "output_schema": {"type": "object", "required": ["score"]}}},
                      "ok": {"kind": "gate"}},
            "edges": [{"from": "step", "to": "ok"}]}
    if human_gate:
        loop["nodes"]["ok"] = {"kind": "gate", "params": {"mode": "human", "prompt": "合并吗", "reason": "merge_review"},
                               "ends": "success"}
    if iteration is not None:
        loop["iteration"] = iteration
    loop.update(extra)
    return loop


def sim(loop, answer="approve", rounds=None, **kw):
    seen = []
    out = asyncio.run(simulate(copy.deepcopy(loop), answer=answer, rounds=rounds, outputs={"step": STEP_OUT},
                               hooks=Hooks(on_event=lambda e, s: seen.append(e)), **kw))
    return out, seen


def real_answer(pause, answer):
    """simulate 的单一 answer 在真跑里对应的那次回答（同 simulate 的映射表）。"""
    if pause.get("node"):
        return {"action": NODE_ANSWER[answer], "by": "t"}
    action = ROUND_ANSWER[answer]
    if pause["reason"] == "select_frontier":
        return {"action": "stop", "by": "t"} if action == "stop" else {
            "action": "select", "by": "t", "selection": [pause["frontier"][0]]}
    return {"action": action, "by": "t", **({"restart_from": "best"} if action == "restart" else {})}


def real(tmp_path, repo, loop, answer="approve"):
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    out = asyncio.run(run(path, RunOptions(repo=repo, run_root=tmp_path / "rr", run_id="r1")))
    for _ in range(40):
        if out.status != "paused":
            break
        out = asyncio.run(resume(out.run_dir, {**real_answer(out.pause, answer), "pause_seq": out.pause["seq"]}))
    return out, read_events(out.run_dir)


def shape(events):
    """逐事件比较的投影：去掉真跑才有的 node_progress/round_candidate 与 resume 的 run_started，只留标量结构字段
    （run_finished.outcome 里的回答人名两边不同，不比；run_finished.reason 的"发布 K 次"只数真改了目标的发布，
    simulate 不模拟改动、假后端真跑 0 改动，次数抹掉不比）。"""
    rows = []
    for e in events:
        p = e["payload"]
        if e["type"] == "run_finished" and isinstance(p.get("reason"), str):
            p = {**p, "reason": re.sub(r"发布 \d+ 次", "发布 K 次", p["reason"])}
        if e["type"] in ("node_progress", "round_candidate") or (e["type"] == "run_started" and rows):
            continue
        fields = {k: p.get(k) for k in ("action", "reason", "outcome", "accepted", "accepted_by", "status",
                                        "stop_reason", "pause_reason", "slot", "key", "rule", "to", "from_branch",
                                        "parent_round", "ended_by") if isinstance(p.get(k), (str, int))}
        rows.append((e["round"], e["branch"], e["type"], e.get("node"), e.get("attempt"), fields))
    return rows


PARITY = {
    "review_every": (base_loop({"max_rounds": 4, "review_every": 2}, human_gate=True, publish={"to": "main"}), "approve"),
    "accept_program": (base_loop({"max_rounds": 5, "metrics": METRICS, "accept": [ACCEPT_FALSE],
                                  "exit": ["builtin:stall 2"]}, human_gate=True,
                     publish={"to": "main"}), "approve"),
    "exit_program": (base_loop({"max_rounds": 2, "exit": [CONTINUE], "review_every": 1}), "approve"),
    "restart": (base_loop({"max_rounds": 4, "metrics": METRICS, "restart": {"when": ["builtin:stall 1"], "from": "best"}}),
                "approve"),
    "restart_answer": (base_loop({"max_rounds": 3, "review_every": 1}), "restart"),
    "budget": (base_loop({"max_rounds": 3, "pause": ["builtin:budget"]}, boundary={"budget": {"rounds": 1}}), "approve"),
}


@pytest.mark.parametrize("name", PARITY)
def test_simulate_matches_real_run_event_by_event(tmp_path, repo, name):
    loop, answer = PARITY[name]
    real_out, real_events = real(tmp_path, repo, loop, answer)
    sim_out, sim_events = sim(loop, answer)
    assert shape(sim_events) == shape(real_events)
    assert (sim_out.status, sim_out.stop_reason) == (real_out.status, real_out.stop_reason)


# SIM1：入口默认按 iteration.max_rounds 模拟，第 2 轮起的轮末暂停要出现；超过上限明确标出截断
def test_cli_simulate_walks_to_max_rounds(tmp_path):
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(base_loop({"max_rounds": 5, "review_every": 2})), encoding="utf-8")
    result = cli.dispatch(["simulate", "--loop", str(path)])["result"]
    assert [p["reason"] for p in result["pauses"]] == ["plan_review", "plan_review"]
    assert len(result["rounds"]) == 5 and result["status"] == "success" and result["truncated"] is None


def test_simulate_caps_rounds_and_marks_truncation():
    out, seen = sim(base_loop({"max_rounds": 20}))
    assert len(out.data["rounds"]) == SIM_ROUNDS == 10
    assert out.data["truncated"] == {"rounds": 10, "max_rounds": 20}
    assert "模拟只走到第 10 轮（max_rounds=20）" in seen[-1]["payload"]["reason"]
    full, seen = sim(base_loop({"max_rounds": 3}))
    # 没截断：reason 只有轮次用完的全程统计；loop 没配 publish 不写发布次数
    assert full.data["truncated"] is None and seen[-1]["payload"].get("reason") == "轮次用完：3 轮里接纳 3 轮"
    # 配了 publish：写发布次数
    _, seen = sim(base_loop({"max_rounds": 3}, publish={"to": "main", "require_human": False}))
    assert seen[-1]["payload"].get("reason") == "轮次用完：3 轮里接纳 3 轮、发布 3 次"


# SIM2：按 iteration.accept 判接纳；accept 程序不执行时记 problems、按不接纳处理，不模拟发布
def test_simulate_accept_program_is_not_accepted():
    loop = base_loop({"max_rounds": 5, "accept": [ACCEPT_FALSE], "exit": ["builtin:stall 2"]}, human_gate=True,
                     publish={"to": "main"})
    out, seen = sim(loop)
    rounds = [e["payload"]["accepted"] for e in seen if e["type"] == "round_finished"]
    assert rounds == [False, False] and not any(e["type"] == "published" for e in seen)
    assert (out.status, out.stop_reason) == ("stopped", "no_progress")
    assert [p["program"] for p in out.data["problems"]] == ["/iteration/accept/0"]  # 同一程序只记一次
    assert "按不接纳处理" in out.data["problems"][0]["message"]


def test_simulate_accept_builtin_fail_closed_on_missing_metric():
    loop = base_loop({"max_rounds": 1, "metrics": [{"name": "nosuch", "from": "step.nosuch"}],
                      "accept": "builtin:improve --metric nosuch"}, human_gate=True, publish={"to": "main"})
    out, seen = sim(loop)
    assert not any(s["step"] == "publish" for s in out.data["path"])
    assert [e["payload"]["accepted"] for e in seen if e["type"] == "round_finished"] == [False]
    assert out.data["problems"] == []


# SIM3：exit 里的用户程序只跳过这一条，max_rounds、review_every 照判；不因跳过程序变 failure
def test_simulate_exit_program_skips_only_that_rule():
    loop = base_loop({"max_rounds": 1, "exit": [CONTINUE], "review_every": 1})
    out, seen = sim(loop, rounds=5)
    assert len(out.data["rounds"]) == 1 and (out.status, out.stop_reason) == ("success", "rounds")
    assert [(e["payload"]["action"], e["payload"]["by"]) for e in seen if e["type"] == "decision"] == [("stop", "builtin")]
    two, seen = sim(base_loop({"max_rounds": 3, "exit": [CONTINUE], "review_every": 1}), rounds=5)
    assert [s["reason"] for s in two.data["pauses"]] == ["plan_review", "plan_review"] and two.status == "success"
    assert sum(e["type"] == "rule_evaluated" for e in seen) == 3 and len(two.data["problems"]) == 1


# SIM4：restart 之后在新支线上继续模拟
@pytest.mark.parametrize("iteration,answer,branches", [
    ({"max_rounds": 4, "metrics": METRICS, "restart": {"when": ["builtin:stall 1"], "from": "best"}}, "approve",
     ["main", "main", "b2", "b2"]),
    ({"max_rounds": 3, "review_every": 1}, "restart", ["main", "b2", "b3"]),
    ({"max_rounds": 5, "metrics": METRICS, "prune": {"stall": 1}}, "restart", ["main", "main", "b2", "b2", "b3"]),
])
def test_simulate_continues_on_restarted_branch(iteration, answer, branches):
    out, seen = sim(base_loop(iteration), answer)
    assert [e["branch"] for e in seen if e["type"] == "round_finished"] == branches
    assert out.status == "success" and len(out.data["rounds"]) == len(branches)


# SIM5：answer 按暂停种类映射；不认识的回答 invalid，不抛异常
def test_simulate_answer_maps_per_pause_kind():
    loop = base_loop({"max_rounds": 2, "review_every": 1}, human_gate=True)
    stop, _ = sim(loop, "stop")
    assert (stop.status, stop.stop_reason) == ("stopped", "human")
    for answer in ("continue", "restart"):
        out, seen = sim(loop, answer)
        assert out.status == "success" and len(out.data["rounds"]) == 2
        gate = [e["payload"]["action"] for e in seen if e["type"] == "human_action" and e["payload"]["pause_seq"]
                and next(p for p in seen if p["seq"] == e["payload"]["pause_seq"]).get("node")]
        assert gate == ["approve", "approve"]
    for bad in ("Continue", "yes"):
        out, _ = sim(loop, bad)
        assert out.status == "invalid" and out.errors[0]["code"] == "BAD_ANSWER"


# SIM6：decide 带来的 stopped 终态带 stop_reason，CLI 的 next 不引导去"看哪条路走不通"
def test_simulate_stopped_carries_stop_reason(tmp_path):
    loop = base_loop({"max_rounds": 3}, boundary={"budget": {"rounds": 1}})
    out, _ = sim(loop)
    # 预算用完看全程：第 1 轮被接纳即 success（2026-10-20 起，原为 stopped）
    assert (out.status, out.stop_reason, out.data["stop_reason"]) == ("success", "budget", "budget")
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(loop), encoding="utf-8")
    resp = cli.dispatch(["simulate", "--loop", str(path)])
    assert resp["result"]["stop_reason"] == "budget"
    assert all("走不通" not in n["why"] for n in resp["next"]) and resp["next"][0]["command"].startswith("run ")

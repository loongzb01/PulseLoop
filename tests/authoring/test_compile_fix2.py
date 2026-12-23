"""compile-fix2 回归：审批成功取值覆盖、ask 续接保持汇合、分支源审批、分支路径上限、
fill 的 catalog 漂移、ask 与 ends=failure 互斥、human_before 目标是 gate、错误顺序确定性。
每条对应 /private/tmp/bughunt-compile 的一份复现（p13/p1/p2/p4/p10/p12/p8b/p3b）。"""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from pulseloop.authoring.compile import compile, verify, fill
from pulseloop.kernel import graph, scheduler, types
from tests.kernel.kernel_helpers import Sim, AGENT_OK, FAIL

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.fast_contract

COMMAND_WORDS = ("add ", "remove ", "branch ", "then ", "retry ", "set ", "publish --")


def step(nid, kind="agent", *, maximum=0, back=None, exhausted="failure", **kw):
    s = {"id": nid, "kind": kind, "does": nid}
    if kind != "gate":
        s["on_fail"] = {"means": "未通过", "back_to": back or nid, "max": maximum, "exhausted": exhausted}
    return dict(s, **kw)


def spec(*steps, **kw):
    base = dict(schema="pulseloop.design/1", goal="完成任务", verify="", steps=list(steps),
                stop={"rounds": 1}, boundary={"write": ["."], "network": False, "human_before": []},
                approve_before_publish=False)
    base.update(kw)
    return base


def built(source, catalog=None):
    result = compile(source, catalog or {})
    assert not result.errors, result.errors
    assert not types.validate("loop", result.loop)
    assert not graph.check(result.loop)
    assert not verify(source, result.loop)
    return result


def codes(result):
    assert result.loop is None
    assert all(set(e) == {"code", "message", "at", "fix"} and e["fix"] for e in result.errors)
    return {e["code"] for e in result.errors}


# C1（p13、p14 C 段）：部分成功取值被分支覆盖时，没覆盖的取值也要接 approve。
def test_uncovered_success_values_route_to_approve():
    source = spec(step("exam", "check", maximum=1),
                  step("report", "notify",
                       after=[{"step": "exam", "when": {"field": "status", "in": ["warn", "fail"]}}]),
                  approve_before_publish=True)
    loop = built(source).loop
    assert {"from": "exam", "to": "approve", "when": {"field": "status", "equals": "pass"}} in loop["edges"]
    assert {"from": "report", "to": "approve"} in loop["edges"]
    for status in ("pass", "warn"):
        sim = Sim(loop).start()
        p = sim.drive({"exam": {"status": status, "findings": []}, "report": {"delivered": True}})
        assert p.round_outcome == "success"
        assert ("pause", "merge_review", "approve") in sim.trace
    sim = Sim(loop).start()
    sim.drive({"exam": {"status": "pass", "findings": []}, "report": {"delivered": True}})
    assert not any(t[:2] == ("run", "report") for t in sim.trace)


def test_single_success_value_branch_leaves_the_rest_to_approve():
    source = spec(step("exam", "check"),
                  step("report", "notify",
                       after=[{"step": "exam", "when": {"field": "status", "equals": "pass"}}]),
                  approve_before_publish=True)
    loop = built(source).loop
    assert {"from": "exam", "to": "approve", "when": {"field": "status", "equals": "warn"}} in loop["edges"]
    sim = Sim(loop).start()
    p = sim.drive({"exam": {"status": "warn", "findings": []}, "report": {"delivered": True}})
    assert p.round_outcome == "success"
    assert ("pause", "merge_review", "approve") in sim.trace
    assert not any(t[:2] == ("run", "report") for t in sim.trace)


# C2（p1）：exhausted=ask 的成功后继有其他父节点时，后继保持 join=all，不再强制 any。
def test_ask_continuation_keeps_successor_join_all():
    source = spec(step("a", maximum=1, exhausted="ask"), step("b", after=[]),
                  step("c", "notify", after=[{"step": "a"}, {"step": "b"}]))
    loop = built(source).loop
    assert loop["nodes"]["c"].get("join", "all") == "all"
    assert {"from": "ask_a", "to": "c", "when": {"field": "verdict", "equals": "pass"}} in loop["edges"]

    # a 成功、b 未跑：c 不就绪（等 b；ask_a 的入边由 skip 传播满足）
    sim = Sim(loop).start()
    plan = scheduler.plan(loop, sim.s)
    ready_a = next(r for r in plan.ready if r.node == "a")
    sim.run_node("a", ready_a.attempt, AGENT_OK)
    assert "c" not in [r.node for r in scheduler.plan(loop, sim.s).ready]
    p = sim.drive({"b": AGENT_OK, "c": {"delivered": True}})
    assert p.round_outcome == "success"
    assert not any(t[:2] == ("run", "ask_a") for t in sim.trace)

    # a 失败 → ask 批准 → b 完成后 c 才跑
    sim = Sim(loop).start()
    p = sim.drive({"a": FAIL, "b": AGENT_OK, "c": {"delivered": True}}, answer="approve")
    assert p.round_outcome == "success"
    assert ("pause", "plan_review", "ask_a") in sim.trace
    runs = [t[1] for t in sim.trace if t[0] == "run"]
    assert runs.index("b") < runs.index("c") and runs.index("ask_a") < runs.index("c")

    # 人驳回：c 不跑，本轮 failure
    sim = Sim(loop).start()
    p = sim.drive({"a": FAIL, "b": AGENT_OK, "c": {"delivered": True}}, answer="reject")
    assert p.round_outcome == "failure"
    assert not any(t[:2] == ("run", "c") for t in sim.trace)


# C3（p2、p2b）：分支源带 retry.when（字段≠分支字段）。compile-fix3 CC1：耗尽后失败输出仍会按 choice 走分支、
# 单条边表达不了"choice=l 且 found≠false"，改为编译期拒绝（FAIL_WHEN_LEAK），不再编出会错跑的骨架。
def test_branch_source_with_unrelated_retry_condition_rejected():
    source = spec(step("choose", "model", maximum=2,
                       on_fail={"means": "输出不合", "back_to": "choose", "max": 2, "exhausted": "failure",
                                "when": {"field": "found", "equals": False}}),
                  step("left", after=[{"step": "choose", "when": {"field": "choice", "equals": "l"}}]),
                  step("right", after=[{"step": "choose", "when": {"field": "choice", "equals": "r"}}]),
                  approve_before_publish=True)
    result = compile(source, {})
    assert codes(result) == {"FAIL_WHEN_LEAK"}
    assert {e["at"] for e in result.errors} == {"/steps/1/after/0/when/field", "/steps/2/after/0/when/field"}


def test_failure_only_branch_edges_get_else_route_to_approve():
    source = spec(step("m", "model", maximum=1,
                       on_fail={"means": "没找到", "back_to": "m", "max": 1, "exhausted": "failure",
                                "when": {"field": "found", "equals": False}}),
                  step("report", "notify", ends="failure",
                       after=[{"step": "m", "when": {"field": "found", "equals": False}}]),
                  approve_before_publish=True)
    loop = built(source).loop
    assert {"from": "m", "to": "approve", "when": {"else": True}} in loop["edges"]
    sim = Sim(loop).start()
    p = sim.drive({"m": {"found": True}, "report": {"delivered": True}})
    assert p.round_outcome == "success"
    assert ("pause", "merge_review", "approve") in sim.trace
    assert not any(t[:2] == ("run", "report") for t in sim.trace)


# C4（p4）：链式互斥菱形分支的路径枚举有上限，超限报设计层错误而不是挂死。
def diamond_spec(n):
    steps = [step("a0", "model")]
    for i in range(n):
        a, b, c, d, na = f"a{i}", f"b{i}", f"c{i}", f"d{i}", f"a{i+1}"
        steps.append(step(b, after=[{"step": a, "when": {"field": "c", "equals": "l"}}], ends="success"))
        steps.append(step(c, after=[{"step": a, "when": {"field": "c", "equals": "r"}}], ends="success"))
        steps.append(step(d, "notify", after=[{"step": b}, {"step": c}]))
        steps.append(step(na, "model", after=[{"step": d}]))
    return spec(*steps)


def test_branchy_design_hits_path_limit_instead_of_hanging():
    # compile-fix3 CC6：汇合回来的互斥菱形化简为一条路径，不再计数；每支自带失败分流的菱形才真正翻倍。
    steps = [step("a0", "model")]
    for i in range(14):
        kids = []
        for w, value in enumerate(("l", "r")):
            k = f"b{i}_{w}"
            kids.append(k)
            steps.append(step(k, "check", after=[{"step": f"a{i}", "when": {"field": "c", "equals": value}}]))
            steps.append(step(f"f{i}_{w}", "notify", ends="failure",
                              after=[{"step": k, "when": {"field": "status", "equals": "fail"}}]))
        steps.append(step(f"d{i}", "notify", after=[{"step": k} for k in kids]))
        steps.append(step(f"a{i + 1}", "model", after=[{"step": f"d{i}"}]))
    t0 = time.monotonic()
    result = compile(spec(*steps, approve_before_publish=True), {})
    assert time.monotonic() - t0 < 1.0
    assert "DESIGN_TOO_BRANCHY" in codes(result)
    assert codes(compile(diamond_spec(14), {})) == {"BRANCH_END_UNDECIDED"}


def test_moderate_branches_still_compile():
    source = diamond_spec(7)
    source["steps"][-1]["ends"] = "success"
    loop = built(source).loop
    assert loop["nodes"]["d0"]["join"] == "any"


# C5（p10）：fill 遇到的 catalog 与编译时不一致时报错，不抛异常、不改 loop/holes。
def test_fill_reports_catalog_drift_without_crashing():
    schema = {"type": "object", "additionalProperties": False,
              "properties": {"n": {"type": "integer"}}}
    catalog = {"installed": {"programs": [{"node_file": "p.node.yaml", "params_schema": schema}]}}
    result = built(spec(step("p", "program", program={"node_file": "p.node.yaml"})), catalog)
    hole = next(h for h in result.holes if h["path"] == "params.args")
    before_loop, before_holes = deepcopy(result.loop), deepcopy(result.holes)
    gone = fill(result.loop, result.holes, "p", hole["path"], {"n": 5}, {"installed": {"programs": []}})
    assert [e["code"] for e in gone] == ["PROGRAM_UNAVAILABLE"]
    mismatched = fill(result.loop, result.holes, "p", hole["path"], {"n": 5}, {})
    assert [e["code"] for e in mismatched] == ["CATALOG_MISMATCH"]
    no_schema = {"installed": {"programs": [{"node_file": "p.node.yaml"}]}}
    missing = fill(result.loop, result.holes, "p", hole["path"], {"n": 5}, no_schema)
    assert [e["code"] for e in missing] == ["PROGRAM_SCHEMA_MISSING"]
    assert result.loop == before_loop and result.holes == before_holes
    assert not fill(result.loop, result.holes, "p", hole["path"], {"n": 5}, catalog)


# C6（p12）：ends=failure 与 exhausted=ask 互斥，编译期拒绝。
def test_ask_with_failure_end_rejected():
    result = compile(spec(step("a", maximum=1, exhausted="ask", ends="failure")), {})
    assert "ASK_FAILURE_END" in codes(result)
    err = next(e for e in result.errors if e["code"] == "ASK_FAILURE_END")
    assert err["at"] == "/steps/0/on_fail/exhausted"
    assert "二选一" in err["fix"]


# C7（p8b）：human_before 指向本身是人工关卡的步骤时不再插 before_ 关卡。
def test_human_before_gate_target_needs_no_extra_gate():
    source = spec(step("g", "gate"), step("a"),
                  boundary={"write": ["."], "network": False, "human_before": ["g"]})
    loop = built(source).loop
    assert "before_g" not in loop["nodes"]
    assert loop["boundary"]["human_required_before"] == ["g"]
    assert {"from": "g", "to": "a", "when": {"field": "verdict", "equals": "pass"}} in loop["edges"]


# C8（p3b）：同一失败设计在不同 PYTHONHASHSEED 下错误顺序逐字节相同。
_DETERMINISM_PROGRAM = """
import json
from pulseloop.authoring.compile import compile

def step(nid, **kw):
    return dict({"id": nid, "kind": "model", "does": nid,
                 "on_fail": {"means": "x", "back_to": nid, "max": 0, "exhausted": "failure"}}, **kw)

steps = [step("root")]
steps += [step(f"leaf{i}", after=[{"step": "root", "when": {"field": "c", "equals": i}}]) for i in range(6)]
steps.append(step("root2", after=[]))
steps += [step(f"leafb{i}", after=[{"step": "root2", "when": {"field": "c", "equals": i}}]) for i in range(6)]
source = dict(schema="pulseloop.design/1", goal="g", verify="", steps=steps,
              stop={"rounds": 1}, boundary={"write": ["."], "network": False, "human_before": []},
              approve_before_publish=False)
r = compile(source, {})
print(json.dumps({"errors": r.errors, "loop": r.loop, "holes": r.holes}, sort_keys=True, ensure_ascii=False))
"""


def test_error_order_deterministic_across_hash_seeds():
    outputs = []
    for seed in ("1", "42"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(ROOT / "src")}
        proc = subprocess.run([sys.executable, "-c", _DETERMINISM_PROGRAM],
                              capture_output=True, check=True, env=env)
        outputs.append(proc.stdout)
    assert outputs[0] == outputs[1]
    assert json.loads(outputs[0])["errors"]


# 编译错误的 fix 面向设计段：不许出现内核命令写法。
def test_compile_error_fixes_are_design_facing():
    sources = [
        diamond_spec(14),                                                   # BRANCH_END_UNDECIDED
        spec(step("a", maximum=1, exhausted="ask", ends="failure")),        # ASK_FAILURE_END
        spec(step("a", after=[{"step": "b"}]), step("b", after=[{"step": "a"}])),  # CYCLE
        spec(step("a", "check"), step("b", after=[{"step": "a", "when": {"field": "status", "equals": "bad"}}])),  # BAD_VALUE
    ]
    for source in sources:
        result = compile(source, {})
        assert result.errors
        for e in result.errors:
            assert not any(w in e["fix"] for w in COMMAND_WORDS), e

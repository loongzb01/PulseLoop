"""compile-fix3 回归：on_fail.when 的取值不当成功出路（CC1）、审批等并行失败收尾（CC2）、
ask 补收尾不截断并行支（CC3）、分支源上的 ask 拒绝（CC4）、非固定种类部分分支经 else 接审批（D0/CC5）、
路径上限只数条件路径（CC6）、图校验错误的设计稿坐标（CC7）。
每条对应 /private/tmp/bughunt2-refix/compile 的一份复现（f1–f7），用内核 Sim 驱动核对执行与 explain 文字一致。"""
import time

import pytest

from pulseloop.authoring.compile import compile, verify
from pulseloop.kernel import events as E, graph, types
from pulseloop.kernel.state import reduce
from pulseloop.services.explain import node_line
from tests.kernel.kernel_helpers import Sim, AGENT_OK, FAIL, OID

pytestmark = pytest.mark.fast_contract

COMMAND_WORDS = ("add ", "remove ", "branch ", "then ", "retry ", "set ", "publish --")
CHECK_WARN = {"status": "warn", "findings": []}
CHECK_PASS = {"status": "pass", "findings": []}
CHECK_FAIL = {"status": "fail", "findings": []}
CATALOG = {"installed": {"programs": [{"node_file": "p.node.yaml", "params_schema": {
    "type": "object", "additionalProperties": False, "properties": {"n": {"type": "integer", "default": 1}}}}]}}


def step(nid, kind="agent", *, maximum=0, back=None, exhausted="failure", when=None, **kw):
    s = {"id": nid, "kind": kind, "does": nid}
    if kind != "gate":
        s["on_fail"] = {"means": "未通过", "back_to": back or nid, "max": maximum, "exhausted": exhausted}
        if when is not None:
            s["on_fail"]["when"] = when
    if kind == "program":
        s.setdefault("program", {"node_file": "p.node.yaml"})
    return dict(s, **kw)


def spec(*steps, **kw):
    base = dict(schema="pulseloop.design/1", goal="完成任务", verify="", steps=list(steps),
                stop={"rounds": 1}, boundary={"write": ["."], "network": False, "human_before": []},
                approve_before_publish=False)
    base.update(kw)
    return base


def built(source):
    result = compile(source, {})
    assert not result.errors, result.errors
    assert not types.validate("loop", result.loop)
    assert not graph.check(result.loop)
    assert not verify(source, result.loop)
    return result.loop


def rejected(source, catalog=None):
    result = compile(source, catalog or {})
    assert result.loop is None and result.errors
    for e in result.errors:
        assert set(e) == {"code", "message", "at", "fix"} and e["fix"]
        assert not any(w in e["fix"] for w in COMMAND_WORDS), e
    return result.errors


def ran(sim, node):
    return any(t[:2] == ("run", node) for t in sim.trace)


def asked(sim, node):
    return any(t[0] == "pause" and t[2] == node for t in sim.trace)


def publishes(loop, sim):
    """本轮按 sim 的结局收尾后，发布 reducer 是否接受（发布要人批准时没过 human gate 会抛错）。"""
    sim.finish_round("success")
    c = {**sim.c, "round": sim.s.round}
    reduce(sim.s, {**E.published(**c, to="main", source=OID["d"], commit=OID["d"], previous=OID["a"]),
                   "seq": sim.s.last_seq + 1}, loop=loop)
    return True


# CC1 (a)(b)（f1）：on_fail.when 把 warn 算失败，耗尽后不得经 status∈{pass,warn} 的边继续。
def test_fail_when_value_is_not_a_success_route():
    loop = built(spec(step("exam", "check", maximum=1, when={"field": "status", "equals": "warn"}),
                      approve_before_publish=True))
    assert {"from": "exam", "to": "approve", "when": {"field": "status", "equals": "pass"}} in loop["edges"]
    assert "重试配额用完仍失败则本轮失败" in node_line(loop, "exam")
    sim = Sim(loop).start()
    assert sim.drive({"exam": CHECK_WARN}).round_outcome == "failure"
    assert not asked(sim, "approve")
    sim = Sim(loop).start()
    assert sim.drive({"exam": [CHECK_WARN, CHECK_PASS]}).round_outcome == "success"
    assert asked(sim, "approve") and publishes(loop, sim)

    loop = built(spec(step("exam", "check", maximum=1, when={"field": "status", "equals": "warn"}),
                      step("fix")))
    assert {"from": "exam", "to": "fix", "when": {"field": "status", "equals": "pass"}} in loop["edges"]
    assert "重试配额用完仍失败则本轮失败" in node_line(loop, "exam")
    sim = Sim(loop).start()
    assert sim.drive({"exam": CHECK_WARN, "fix": AGENT_OK}).round_outcome == "failure"
    assert not ran(sim, "fix")


# CC1 (c)（f1、原 C3）：失败按 found 判、分支按 choice 走，耗尽后失败输出仍会走分支，单条边表达不了，编译期拒绝。
def test_fail_when_on_other_field_than_branch_rejected():
    errors = rejected(spec(step("probe", "program", maximum=1, when={"field": "found", "equals": False}),
                           step("left", after=[{"step": "probe", "when": {"field": "choice", "equals": "l"}}]),
                           step("right", after=[{"step": "probe", "when": {"field": "choice", "equals": "r"}}]),
                           approve_before_publish=True), CATALOG)
    assert [(e["code"], e["at"]) for e in errors] == [
        ("FAIL_WHEN_LEAK", "/steps/1/after/0/when/field"), ("FAIL_WHEN_LEAK", "/steps/2/after/0/when/field")]
    assert "同一个字段" in errors[0]["fix"]


# CC1 (d)（f1）：model 以 score∈{0,1} 为失败、只接 score=0 的失败分支，开审批时 score=1 会经 else 送审，拒绝；
# 失败分支覆盖全部失败取值后能编过，score=1 耗尽本轮失败，其余取值经 else 送审。
def test_fail_when_values_left_to_else_rejected_until_covered():
    when = {"field": "score", "in": [0, 1]}
    errors = rejected(spec(step("rate", "model", maximum=1, when=when),
                           step("report", "notify", ends="failure",
                                after=[{"step": "rate", "when": {"field": "score", "equals": 0}}]),
                           approve_before_publish=True))
    assert [(e["code"], e["at"]) for e in errors] == [("FAIL_WHEN_LEAK", "/steps/0/on_fail/when")]
    assert "score=[1]" in errors[0]["message"]

    loop = built(spec(step("rate", "model", maximum=1, when=when),
                      step("report", "notify", ends="failure",
                           after=[{"step": "rate", "when": {"field": "score", "in": [0, 1]}}]),
                      approve_before_publish=True))
    sim = Sim(loop).start()
    assert sim.drive({"rate": {"score": 1}, "report": {"delivered": True}}).round_outcome == "failure"
    assert ran(sim, "report") and not asked(sim, "approve")
    sim = Sim(loop).start()
    assert sim.drive({"rate": {"score": 5}, "report": {"delivered": True}}).round_outcome == "success"
    assert asked(sim, "approve") and not ran(sim, "report")


def test_branch_values_overlapping_fail_when_or_all_success_values_rejected():
    errors = rejected(spec(step("exam", "check", maximum=1, when={"field": "status", "equals": "warn"}),
                           step("ship", ends="success",
                                after=[{"step": "exam", "when": {"field": "status", "in": ["pass", "warn"]}}])))
    assert [(e["code"], e["at"]) for e in errors] == [("FAIL_WHEN_OVERLAP", "/steps/1/after/0/when")]
    errors = rejected(spec(step("exam", "check", maximum=1, when={"field": "status", "in": ["pass", "warn"]})))
    assert [(e["code"], e["at"]) for e in errors] == [("FAIL_WHEN_ALL", "/steps/0/on_fail/when")]


# CC2（f7）：lint 失败分流到 cleanup(ends=failure) 时，approve 等它定局，不抢先收成 success。
def test_approve_waits_for_parallel_failure_end():
    loop = built(spec(step("fix"), step("tests", "check", after=[{"step": "fix"}]),
                      step("lint", "check", after=[{"step": "fix"}]),
                      step("report", after=[{"step": "lint", "when": {"field": "status", "equals": "fail"}}]),
                      step("cleanup", "notify", ends="failure", after=[{"step": "report"}]),
                      approve_before_publish=True))
    assert {"from": "cleanup", "to": "approve"} in loop["edges"]
    assert loop["nodes"]["approve"]["join"] == "all"
    assert "成功即本轮失败" in node_line(loop, "cleanup")
    outs = {"fix": AGENT_OK, "tests": CHECK_PASS, "report": AGENT_OK, "cleanup": {"delivered": True}}
    sim = Sim(loop).start()
    assert sim.drive({**outs, "lint": CHECK_FAIL}).round_outcome == "failure"
    assert ran(sim, "cleanup") and not asked(sim, "approve")
    sim = Sim(loop).start()
    assert sim.drive({**outs, "lint": CHECK_PASS}).round_outcome == "success"
    assert asked(sim, "approve") and not ran(sim, "cleanup") and publishes(loop, sim)


# CC2 补充（fuzz）：ends=failure 节点自己带分支时，等待边只在它成功时走，judge 判 block 不能经等待边送审。
def test_failure_end_wait_edge_never_opens_on_failure():
    loop = built(spec(step("s0", "judge", ends="failure"),
                      step("s1", "notify", ends="failure", after=[{"step": "s0"}]),
                      step("s2", after=[]),
                      approve_before_publish=True))
    assert {"from": "s0", "to": "approve", "when": {"field": "verdict", "equals": "pass"}} in loop["edges"]
    sim = Sim(loop).start()
    assert sim.drive({"s0": {"verdict": "block", "reasons": []}, "s1": {"delivered": True},
                      "s2": AGENT_OK}).round_outcome == "failure"
    assert not asked(sim, "approve")


# CC3（f3）：ask 恢复后继与别的步骤并行时，不给叶补 ends=success，改由生成的收尾关卡等全部分支。
@pytest.mark.parametrize("source,leaves,outs", [
    (spec(step("exam", "check", maximum=1, exhausted="ask"), step("notes", after=[{"step": "exam"}]),
          step("docs", after=[{"step": "exam"}])),
     ("notes", "docs"), {"notes": AGENT_OK, "docs": AGENT_OK}),
    (spec(step("a", maximum=1, exhausted="ask"), step("b", after=[]),
          step("c", "notify", after=[{"step": "a"}]), step("d", "notify", after=[{"step": "b"}])),
     ("c", "d"), {"b": AGENT_OK, "c": {"delivered": True}, "d": {"delivered": True}}),
])
def test_ask_recovery_does_not_cut_parallel_branches(source, leaves, outs):
    loop = built(source)
    src = source["steps"][0]["id"]
    assert loop["nodes"]["round_done"] == {"kind": "gate", "params": {"mode": "all_pass"}, "ends": "success",
                                           "join": "all"}
    assert not any(loop["nodes"][n].get("ends") for n in leaves)
    assert "成功即本轮成功" in node_line(loop, "round_done")
    ok = CHECK_PASS if source["steps"][0]["kind"] == "check" else AGENT_OK
    bad = CHECK_FAIL if source["steps"][0]["kind"] == "check" else FAIL
    sim = Sim(loop).start()
    assert sim.drive({src: ok, **outs}).round_outcome == "success"
    assert all(ran(sim, n) for n in leaves) and not ran(sim, "ask_" + src)
    sim = Sim(loop).start()
    assert sim.drive({src: bad, **outs}, answer="approve").round_outcome == "success"
    assert all(ran(sim, n) for n in leaves) and asked(sim, "ask_" + src)
    sim = Sim(loop).start()
    assert sim.drive({src: bad, **outs}, answer="reject").round_outcome == "failure"
    assert not any(ran(sim, n) for n in leaves if n in ("notes", "docs", "c"))


# CC3 同族（基线即有）：README 无审批时 purpose 只有通往自己求助关卡的 on_failure 出边，也是恢复后继的叶；
# lines 耗尽经人批准后 purpose 通过，本轮须 success。唯一收尾点安全，仍补在叶上，不生成收尾关卡。
def test_ask_recovery_single_sink_keeps_leaf_end():
    loop = built(spec(step("write"), step("lines", "check", maximum=2, back="write", exhausted="ask"),
                      step("purpose", "judge", maximum=2, back="write", exhausted="ask")))
    assert "round_done" not in loop["nodes"]
    assert loop["nodes"]["purpose"]["ends"] == "success" and loop["nodes"]["ask_purpose"]["ends"] == "success"
    outs = {"write": AGENT_OK, "lines": CHECK_FAIL, "purpose": {"verdict": "pass", "reasons": []}}
    sim = Sim(loop).start()
    assert sim.drive(outs, answer="approve").round_outcome == "success"
    assert asked(sim, "ask_lines") and ran(sim, "purpose")
    sim = Sim(loop).start()
    assert sim.drive(outs, answer="reject").round_outcome == "failure" and not ran(sim, "purpose")


# CC3 补充（fuzz）：生成的收尾关卡也等设计里显式 ends=success 的并行步骤，不抢在它前面收尾。
def test_generated_sink_waits_for_explicit_success_end():
    loop = built(spec(step("a", maximum=1, exhausted="ask"), step("b", after=[]),
                      step("c", "notify", after=[{"step": "a"}]),
                      step("d", "notify", ends="success", after=[{"step": "b"}])))
    assert {"from": "d", "to": "round_done"} in loop["edges"]
    sim = Sim(loop).start()
    p = sim.drive({"a": FAIL, "b": AGENT_OK, "c": {"delivered": True}, "d": {"delivered": True}}, answer="approve")
    assert p.round_outcome == "success" and ran(sim, "c") and ran(sim, "d")


# CC4（f2）：exhausted=ask 的步骤按输出走互斥分支时，人批准选不了分支，编译期拒绝；单个条件后继照常续接。
@pytest.mark.parametrize("source", [
    spec(step("exam", "check", maximum=1, exhausted="ask"),
         step("ship", "notify", after=[{"step": "exam", "when": {"field": "status", "equals": "pass"}}]),
         step("polish", "notify", after=[{"step": "exam", "when": {"field": "status", "equals": "warn"}}]),
         approve_before_publish=True),
    spec(step("route", "model", maximum=1, exhausted="ask"),
         step("good", "notify", ends="success", after=[{"step": "route", "when": {"field": "choice", "equals": "l"}}]),
         step("bad", "notify", ends="failure", after=[{"step": "route", "when": {"field": "choice", "equals": "r"}}])),
])
def test_ask_on_branch_source_rejected(source):
    errors = rejected(source)
    assert [(e["code"], e["at"]) for e in errors] == [("ASK_ON_BRANCH", "/steps/0/on_fail/exhausted")]
    assert "二选一" in errors[0]["fix"]


def test_ask_with_single_conditional_successor_still_continues():
    loop = built(spec(step("write"), step("lines", "check", maximum=1, back="write", exhausted="ask"),
                      step("purpose", "judge", after=[{"step": "lines", "when": {"field": "status", "equals": "pass"}}]),
                      approve_before_publish=True))
    assert {"from": "ask_lines", "to": "purpose", "when": {"field": "verdict", "equals": "pass"}} in loop["edges"]
    sim = Sim(loop).start()
    p = sim.drive({"write": AGENT_OK, "lines": CHECK_FAIL, "purpose": {"verdict": "pass"}}, answer="approve")
    assert p.round_outcome == "success" and ran(sim, "purpose") and asked(sim, "approve")


# D0/CC5（f4）：agent/model/program 只对部分取值分支时，没覆盖的取值经 else 接 approve，与 check/judge 同口径。
def test_nonfixed_partial_branch_routes_rest_to_approve():
    loop = built(spec(step("scan", "model"),
                      step("fix", after=[{"step": "scan", "when": {"field": "found", "equals": True}}]),
                      approve_before_publish=True))
    assert {"from": "scan", "to": "approve", "when": {"else": True}} in loop["edges"]
    assert "其余情况 → approve" in node_line(loop, "scan")
    sim = Sim(loop).start()
    assert sim.drive({"scan": {"found": False}, "fix": AGENT_OK}).round_outcome == "success"
    assert not ran(sim, "fix") and asked(sim, "approve") and publishes(loop, sim)
    sim = Sim(loop).start()
    assert sim.drive({"scan": {"found": True}, "fix": AGENT_OK}).round_outcome == "success"
    assert ran(sim, "fix") and asked(sim, "approve")


# CC6（f5）：无条件扇出/汇合不计入路径上限；真正超限时报出哪一步、几条路径。
def diamonds(n, width=2, cond=False, kind="notify"):
    steps = [step("a0", "model")]
    for i in range(n):
        kids = [f"b{i}_{w}" for w in range(width)]
        for w, k in enumerate(kids):
            after = {"step": f"a{i}", **({"when": {"field": "c", "equals": f"v{w}"}} if cond else {})}
            steps.append(step(k, kind, after=[after]))
            if kind == "check":  # 每支自带失败分流，路径无法合并
                steps.append(step(f"f{i}_{w}", "notify", ends="failure",
                                  after=[{"step": k, "when": {"field": "status", "equals": "fail"}}]))
        steps.append(step(f"d{i}", "notify", after=[{"step": k} for k in kids]))
        steps.append(step(f"a{i + 1}", "model", after=[{"step": f"d{i}"}]))
    return steps


@pytest.mark.parametrize("n,width", [(9, 2), (5, 4), (6, 3)])
def test_unconditional_fanout_is_not_counted_as_branches(n, width):
    built(spec(*diamonds(n, width)))


def test_conditional_diamonds_and_ask_on_approve_compile():
    steps = diamonds(8, cond=True)
    steps[-1]["on_fail"].update(max=1, exhausted="ask")
    loop = built(spec(*steps, approve_before_publish=True))
    assert loop["nodes"]["d7"]["join"] == "any"


def test_path_limit_names_step_and_count():
    t0 = time.monotonic()
    errors = rejected(spec(*diamonds(9, cond=True, kind="check"), approve_before_publish=True))
    assert time.monotonic() - t0 < 2.0
    err = next(e for e in errors if e["code"] == "DESIGN_TOO_BRANCHY")
    assert err["at"].startswith("/steps/")
    d = graph.ptr("steps", int(err["at"].split("/")[2]))
    assert "条件路径组合已有" in err["message"] and "超过上限 256" in err["message"]
    assert "a0" in err["message"] and d in err["at"]


# CC7（f6）：graph.check 透出的错误一律给设计稿坐标、设计说法与设计段改法。
@pytest.mark.parametrize("source,code,at", [
    (spec(step("a"), step("b", after=[{"step": "a"}]), step("c", "notify", after=[])), "ISOLATED", "/steps/2"),
    (spec(step("a"), step("b", after=[{"step": "a"}, {"step": "a"}])), "DUPLICATE_EDGE", "/steps/1/after/1"),
    (spec(step("a", does="处理 {{vars.task}}")), "UNDECLARED_VAR", "/steps/0/does"),
    (spec(step("a"), step("b", does="看 {{inputs.zz.summary}}")), "BAD_INPUT", "/steps/1/does"),
    # x/y 不设 ends：设了 ends=success 时 x 或 y 一成功本轮就收尾，z 永不就绪，引用没有炸点（穷举 0 次）。
    (spec(step("m", "model"),
          step("x", after=[{"step": "m", "when": {"field": "c", "equals": "l"}}]),
          step("y", after=[{"step": "m", "when": {"field": "c", "equals": "r"}}]),
          step("z", "notify", does="汇总 {{inputs.x.summary}}", after=[{"step": "x"}, {"step": "y"}], ends="success")),
     "SKIPPED_ANCESTOR_REF", "/steps/3/does"),
    (spec(step("a", maximum=1, exhausted="ask"), step("b", maximum=1, back="c"), step("c")),
     "RETRY_NOT_ANCESTOR", "/steps/1/on_fail/back_to"),
    (spec(step("m", "model"), step("x", after=[{"step": "m", "when": {"field": "c", "equals": "l"}}], ends="success"),
          step("y", after=[{"step": "m"}], ends="success")), "MIXED_EDGES", "/steps/2/after/0"),
])
def test_graph_errors_use_design_coordinates(source, code, at):
    errors = rejected(source)
    err = next(e for e in errors if e["code"] == code)
    assert err["at"] == at
    assert not err["at"].startswith(("/nodes", "/edges"))
    assert "/edges/" not in err["message"] and "ask_" not in err["message"]
    assert err["fix"] != "修改设计稿中对应的步骤定义后重新编译"
    assert verify(source, {}) and all(e["code"] != code or e["at"] == at for e in verify(source, {}))

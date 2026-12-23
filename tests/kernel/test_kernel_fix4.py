"""H 线 kernel-fix4：H1–H8 的直接回归；纯事件与纯函数，无真实模型。"""
import json
import sys

import pytest

from tests.kernel.kernel_helpers import D0, E, Sim, result
from pulseloop.kernel import driver as D, executors as X, graph as G, ledger as L, scheduler as Q, types

pytestmark = pytest.mark.fast_contract


def prog(**extra):
    return {"kind": "program", "params": {"argv": ["fake-program"]}, **extra}


def edge(a, b, when=None):
    return {"from": a, "to": b, **({"when": when} if when is not None else {})}


def loop(nodes=None, edges=None, **extra):
    return {"schema": "pulseloop.loop/2", "name": "h", "nodes": nodes or {"p": prog()},
            "edges": edges or [], **extra}


def test_h1_a1_approved_unstarted_retry_target_dispatches_without_spending_retry():
    lp = loop({"a": prog(), "slow": {"kind": "notify", "params": {"message": "x"}},
               "g": {"kind": "gate", "params": {"mode": "human"}},
               "b": prog(join="any", retry={"from": "g", "max": 1,
                                              "when": {"field": "ok", "equals": False}})},
              [edge("a", "b"), edge("slow", "g"), edge("g", "b")])
    sim = Sim(lp).start()
    ctx = {**sim.c, "round": 1}
    sim.add(E.node_started(**ctx, node="slow", attempt=1, input_digest=D0))
    sim.run_node("a", 1, {"ok": True})
    sim.run_node("b", 1, {"ok": False})
    assert sim.s.node("g") is None and not Q.plan(lp, sim.s).retry
    sim.add(E.node_finished(**ctx, result=result("slow", "notify",
                                                 output={"delivered": True, "channel": "stdout"})))
    pause = Q.plan(lp, sim.s).pause
    seq = sim.add(D.pause_event(pause, run_id=sim.c["run_id"], ts=sim.c["ts"], round=1,
                               after_seq=sim.s.last_seq))
    sim.add(E.human_action(**ctx, after_seq=seq, action="approve", by="fixture-human", pause_seq=seq))
    sim.add(E.resumed(**ctx, pause_seq=seq))
    assert sim.s.node("g")["attempts"] == 0
    plan = Q.plan(lp, sim.s)
    assert not plan.retry and [(r.node, r.attempt) for r in plan.ready] == [("g", 1)]
    assert sim.s.node("b")["retries"] == 0
    sim.run_node("g", 1, Q.gate_output(lp, sim.s, "g"))
    assert [(r.target, r.next_attempt, r.remaining) for r in Q.plan(lp, sim.s).retry] == [("g", 2, 0)]
    assert all(not types.validate("event", event) for event in sim.events)


INVALID_RULES = ["improve --metric score --min-delta -0.1", "rounds -1", "stall 0", "improve",
                 "reached --value 1", "reached --metric score --value text", "rounds 1 extra",
                 "Rounds 1", "improve --metric Score", "improve --metric score --min-delta abc"]


@pytest.mark.parametrize("body", INVALID_RULES)
@pytest.mark.parametrize("slot", ["accept", "accept_list", "exit", "pause", "restart"])
def test_h2_a2_validation_uses_driver_parser_for_every_rule_slot(body, slot):
    rule = "builtin:" + body
    it = {"metrics": [{"name": "score", "from": "p.score"}]}
    if slot == "restart":
        it["restart"] = {"when": [rule]}
        at = "/iteration/restart/when/0"
    elif slot == "accept":
        it[slot], at = rule, "/iteration/accept"
    else:
        key = "accept" if slot == "accept_list" else slot
        it[key], at = [rule], f"/iteration/{key}/0"
    with pytest.raises(D.RuleError):
        D.parse_rule(rule)
    errors = G.check(loop(iteration=it))
    assert [(e["code"], e["at"]) for e in errors] == [("BAD_RULE", at)]
    assert errors[0]["fix"] == f"set {at[1:].replace('/', '.')} builtin:no_regress"
    D.parse_rule(errors[0]["fix"].split(" ", 2)[2])


@pytest.mark.parametrize("rule", ["builtin:improve --metric score --min-delta 0", "builtin:no_regress",
                                  "builtin:reached --metric score --value -2", "builtin:rounds 1",
                                  "builtin:budget", "builtin:stall 1"])
def test_h2_a2_valid_rules_still_validate(rule):
    assert D.parse_rule(rule)
    assert G.check(loop(iteration={"accept": rule, "metrics": [{"name": "score", "from": "p.score"}]})) == []


def test_h2_a2_parser_integer_conversion_failure_is_bad_rule():
    limit = sys.get_int_max_str_digits()
    if not limit:
        pytest.skip("解释器关闭了整数位数限制")
    rule = "builtin:rounds " + "9" * (limit + 1)
    with pytest.raises(ValueError):
        D.parse_rule(rule)
    errors = G.check(loop(iteration={"exit": [rule]}))
    assert [(e["code"], e["at"]) for e in errors] == [("BAD_RULE", "/iteration/exit/0")]
    assert errors[0]["fix"] == "set iteration.exit.0 builtin:no_regress"


@pytest.mark.parametrize("values,expected", [([1, None, 2], [True, False, False]),
                                             ([None, 2], [False, False]),
                                             ([3, 2, 2.5], [True, False, True])])
def test_h3_a3_progress_compares_adjacent_accepted_rounds(values, expected):
    lp = loop(iteration={"metrics": [{"name": "score", "from": "p.score"}]})
    sim = Sim(lp)
    for i, value in enumerate(values, 1):
        sim.start(round=i)
        sim.settle({"p": {} if value is None else {"score": value}})   # T1：接纳的轮先跑完可派发节点
        sim.finish_round(metrics={} if value is None else {"score": value})
    assert D._progress(lp, sim.s, "main") == expected


@pytest.mark.parametrize("a,b,equal", [(1, 1.0, True), (1.0, 1, True), (True, 1, False),
                                      (1, True, False), (False, 0.0, False), (True, True, True)])
def test_h4_a4_graph_and_scheduler_share_condition_equality(a, b, equal):
    lp = loop({"r": prog(), "src": prog(), "t": prog(params={"argv": ["fake-program"],
                                                               "args": {"v": "{{inputs.src}}"}})},
              [edge("r", "src", {"field": "n", "equals": a}),
               edge("r", "t", {"field": "n", "equals": b}), edge("src", "t")])
    assert Q.cond_holds({"field": "n", "equals": a}, {"n": b}) is equal
    assert (not any(e["code"] == "SKIPPED_ANCESTOR_REF" for e in G.check(lp))) is equal


@pytest.mark.parametrize("kind", [[], {}, ["charge"], {"x": "charge"}, None, 1, True])
def test_h5_a5_non_string_kind_reports_line_and_preserves_later_charge(kind):
    good = {"schema": "pulseloop.ledger/1", "kind": "charge", "at": "2026-11-02T12:00:00Z",
            "subscription": "a", "executor": {"backend": "fake", "model": "m"}, "calls": 1, "usage": {}}
    parsed = L.parse((json.dumps({"kind": kind}) + "\n" + json.dumps(good) + "\n").encode())
    assert parsed.entries == [good]
    assert len(parsed.problems) == 1
    assert parsed.problems[0]["line"] == 1 and "kind" in parsed.problems[0]["detail"]
    assert "字符串" in parsed.problems[0]["detail"]


def config():
    return {"schema": "pulseloop.executors/1", "subscriptions": {
        "a": {"backend": "fake", "models": ["m"], "limits": [{"window": "5h", "unit": "calls", "max": 1}]}},
        "pools": {"p": [{"backend": "fake", "model": "m"}]}}


@pytest.mark.parametrize("field,code", [("max", "BAD_LIMIT_MAX"), ("window", "BAD_WINDOW"),
                                       ("cooldown", "BAD_COOLDOWN"), ("every", "BAD_PROBE"),
                                       ("threshold_pct", "BAD_PROBE")])
def test_h6_c5_every_numeric_config_field_rejects_overflow_with_path(field, code):
    cfg = config()
    sub = cfg["subscriptions"]["a"]
    if field in ("max", "window"):
        sub["limits"][0][field] = 10**400 if field == "max" else str(10**400) + "d"
        path = f"subscriptions.a.limits[0].{field}"
    elif field == "cooldown":
        sub[field] = str(10**400) + "d"
        path = "subscriptions.a.cooldown"
    else:
        sub["probe"] = {field: 10**400 if field == "threshold_pct" else str(10**400) + "d"}
        path = f"subscriptions.a.probe.{field}"
    assert [(e["code"], e["path"]) for e in X.check_config(cfg)] == [(code, path)]


@pytest.mark.parametrize(("field", "code", "path"), [
    ("max", "BAD_LIMIT_MAX", "subscriptions.a.limits[0].max"),
    ("threshold_pct", "BAD_PROBE", "subscriptions.a.probe.threshold_pct"),
])
def test_h6_c5_numbers_too_large_to_render_return_field_errors(field, code, path):
    cfg = config()
    sub = cfg["subscriptions"]["a"]
    if field == "max":
        sub["limits"][0]["max"] = 10**5000
    else:
        sub["probe"] = {"threshold_pct": 10**5000}
    problems = X.check_config(cfg)
    assert [(p["code"], p["path"]) for p in problems] == [(code, path)]
    assert problems[0]["message"]


def test_h6_c5_large_representable_max_is_valid():
    cfg = config()
    cfg["subscriptions"]["a"]["limits"][0]["max"] = 10**300
    assert X.check_config(cfg) == []


def test_h7_s1_missing_metrics_count_toward_stall_prune_and_pause():
    lp = loop(iteration={"max_rounds": 9, "metrics": [{"name": "score", "from": "p.score"}],
                         "pause": ["builtin:stall 2"], "prune": {"stall": 2}})
    sim = Sim(lp)
    for i in (1, 2):
        sim.start(round=i)
        sim.settle()   # T1：接纳的轮先跑完可派发节点
        sim.finish_round(metrics={})
    assert D._progress(lp, sim.s, "main") == [False, False]
    assert D.stalled(lp, sim.s, "main", 2)
    assert D.prune(lp, sim.s) == ["main"]
    decision = D.decide(lp, sim.s, sim.s.rounds[-1])
    assert (decision.action, decision.pause_reason) == ("pause", "no_progress")
    sim.add(E.branch_pruned(**{**sim.c, "round": 2}))
    assert not sim.s.frontier
    decision = D.decide(lp, sim.s, sim.s.rounds[-1])
    assert (decision.action, decision.pause_reason) == ("pause", "no_progress")


@pytest.mark.parametrize("value", [0, -1, -10])
@pytest.mark.parametrize("started", [False, True])
def test_h8_s2_nonpositive_parallelism_is_rejected_at_entry(value, started):
    lp = loop()
    sim = Sim(lp)
    if started:
        sim.start()
    with pytest.raises(ValueError, match=f"max_parallel.*{value}"):
        Q.plan(lp, sim.s, value)


def test_h8_s2_default_and_positive_parallelism_dispatch():
    lp = loop()
    sim = Sim(lp).start()
    for value in (None, 1, 2):
        assert [r.node for r in Q.plan(lp, sim.s, value).ready] == ["p"]

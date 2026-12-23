"""driver.py：六种 builtin 正反、accept 列表与接纳者、判定顺序先命中、预算停、程序请求往返、前沿选择、剪枝。"""
import copy

import pytest

from tests.kernel.kernel_helpers import AGENT_OK, D0, E, Sim, example, result
from pulseloop.kernel import driver, types
from pulseloop.kernel.driver import Decision, ProgramRequest, RuleError, parse_rule

pytestmark = pytest.mark.fast_contract

NOW = "2026-10-09T10:30:00Z"   # Sim 的 run_started 在 10:00，挂钟 30 分钟


def iterative(**it):
    loop = copy.deepcopy(example("loop_iterative.json"))
    loop["iteration"].update(it)
    return loop


def history(loop, rounds, branch="main"):
    """rounds: [(accepted, metrics)]，每轮只发 round_started/round_finished。"""
    sim = Sim(loop, branch=branch)
    for i, (acc, m) in enumerate(rounds, 1):
        sim.start(round=i)
        if acc:
            sim.settle()   # T1：接纳的轮先跑完可派发节点
        sim.finish_round("success", accepted=acc, metrics=m)
    return sim


def spend(sim, usage):
    c = {**sim.c, "round": sim.s.round}
    sim.add(E.round_started(**c | {"round": sim.s.round + 1}, base_commit="a" * 40, base_tree="b" * 40))
    c["round"] += 1
    sim.add(E.node_started(**c, node="tune", attempt=1, input_digest=D0))
    sim.add(E.node_finished(**c, result=result("tune", "agent", output=AGENT_OK, usage=usage)))
    sim.finish_round("success", accepted=False)
    return sim


@pytest.mark.parametrize("text,kind,field,value", [
    ("builtin:improve --metric sharpe", "improve", "min_delta", 0.0),
    ("builtin:improve --metric sharpe --min-delta 0.01", "improve", "min_delta", 0.01),
    ("builtin:no_regress", "no_regress", "kind", "no_regress"),
    ("builtin:reached --metric sharpe --value 2.0", "reached", "value", 2.0),
    ("builtin:rounds 5", "rounds", "n", 5),
    ("builtin:budget", "budget", "kind", "budget"),
    ("builtin:stall 3", "stall", "n", 3),
])
def test_parse_rule(text, kind, field, value):
    r = parse_rule(text)
    assert r.kind == kind and getattr(r, field) == value and r.text == text


@pytest.mark.parametrize("text", ["improve --metric x", "builtin:improve", "builtin:rounds 0", "builtin:stall -1",
                                  "builtin:improve --metric x --min-delta -0.5", "builtin:magic", {"judge": "j"}])
def test_parse_rule_rejects(text):
    with pytest.raises(RuleError):
        parse_rule(text)


def _accept(loop, sim, metrics, **kw):
    return driver.evaluate_accept(loop, sim.s, metrics, **kw)


@pytest.mark.parametrize("rule,base,cur,ok", [
    ("builtin:improve --metric sharpe --min-delta 0.01", {"sharpe": 1.0}, {"sharpe": 1.02}, True),
    ("builtin:improve --metric sharpe --min-delta 0.01", {"sharpe": 1.0}, {"sharpe": 1.005}, False),
    ("builtin:improve --metric sharpe", {"sharpe": 1.0}, {"sharpe": 1.0}, False),
    ("builtin:improve --metric sharpe", None, {"sharpe": 0.1}, True),
    ("builtin:improve --metric sharpe", {"sharpe": 1.0}, {}, False),
    ("builtin:no_regress", {"sharpe": 1.0, "dd": 0.2}, {"sharpe": 1.0, "dd": 0.1}, True),
    ("builtin:no_regress", {"sharpe": 1.0, "dd": 0.2}, {"sharpe": 1.1, "dd": 0.3}, False),
    ("builtin:no_regress", {"sharpe": 1.0}, {}, False),
    ("builtin:reached --metric sharpe --value 2", None, {"sharpe": 2.0}, True),
    ("builtin:reached --metric sharpe --value 2", None, {"sharpe": 1.9}, False),
    ("builtin:reached --metric dd --value 0.1", None, {"dd": 0.05}, True),
])
def test_metric_builtins(rule, base, cur, ok):
    loop = iterative(accept=rule, metrics=[{"name": "sharpe", "from": "backtest.sharpe"},
                                           {"name": "dd", "from": "backtest.dd", "goal": "min"}])
    sim = history(loop, [(True, base)] if base is not None else [])
    got = _accept(loop, sim, cur)
    assert got[0] is ok and got[1] == ("builtin" if ok else "none")


def test_accept_defaults_and_failure():
    loop = example("loop_coding.json")
    sim = history(loop, [])
    assert _accept(loop, sim, {}) == (True, "builtin", "所有节点成功")
    assert _accept(loop, sim, {}, outcome="failure")[:2] == (False, "none")


def test_accept_list_all_must_hold_and_baseline_is_last_accepted():
    loop = iterative()  # accept = [improve sharpe ≥0.01, no_regress]
    sim = history(loop, [(True, {"sharpe": 1.0}), (False, {"sharpe": 5.0})])
    assert _accept(loop, sim, {"sharpe": 1.5})[0] is True    # 对比的是被接纳的 1.0，不是没接纳的 5.0
    assert _accept(loop, sim, {"sharpe": 1.001})[0] is False
    assert "improve" in _accept(loop, sim, {"sharpe": 1.001})[2]


def test_accept_judge_is_model_acceptance():
    loop = iterative(accept=["builtin:no_regress", {"judge": "j"}])
    loop["nodes"]["j"] = {"kind": "judge", "params": {"prompt": "收不收"}}
    sim = Sim(loop).start()
    c = {**sim.c, "round": 1}
    sim.add(E.node_started(**c, node="j", attempt=1, input_digest=D0))
    out = {"verdict": "pass", "reasons": [], "decision": {"accept": True, "exit": False, "reason": "涨了"}}
    sim.add(E.node_finished(**c, result=result("j", "judge", output=out)))
    assert _accept(loop, sim, {"sharpe": 1.0}) == (True, "judge", "满足：builtin:no_regress、judge")


def test_accept_program_round_trip():
    prog = {"argv": ["python3", "acc.py"], "timeout_seconds": 5}
    loop = iterative(accept=[{"program": prog}, "builtin:improve --metric sharpe"])
    sim = history(loop, [(True, {"sharpe": 1.0})])
    assert _accept(loop, sim, {"sharpe": 0.5})[0] is False      # builtin 已不成立，不必跑程序
    reqs = _accept(loop, sim, {"sharpe": 2.0})
    assert [r.key for r in reqs] == ["/iteration/accept/0"] and isinstance(reqs[0], ProgramRequest)
    assert reqs[0].stdin["metrics"] == {"sharpe": 2.0} and reqs[0].stdin["baseline"] == {"sharpe": 1.0}
    assert _accept(loop, sim, {"sharpe": 2.0}, program_results={"/iteration/accept/0": {"accept": True}})[:2] == \
        (True, "program")
    assert _accept(loop, sim, {"sharpe": 2.0}, program_results={"/iteration/accept/0": {"accept": False}})[0] is False


def _decide(loop, sim, results=None, now=NOW):
    return driver.decide(loop, sim.s, sim.s.rounds[-1], results, now=now)


def test_decide_order_first_hit_wins():
    loop = iterative(exit=["builtin:reached --metric sharpe --value 2.0"], pause=["builtin:stall 1"],
                     restart={"from": "seed", "when": ["builtin:stall 1"]})
    sim = history(loop, [(False, {"sharpe": 2.5})])
    d = _decide(loop, sim)
    assert (d.action, d.stop_reason, d.rule) == ("stop", "goal_reached", "builtin:reached --metric sharpe --value 2.0")
    sim = history(loop, [(False, {"sharpe": 1.0})])
    d = _decide(loop, sim)
    assert (d.action, d.pause_reason) == ("pause", "no_progress")       # pause 先于 restart
    loop["iteration"]["pause"] = []
    d = _decide(loop, sim)
    assert (d.action, d.restart_from) == ("restart", "seed")
    sim = history(loop, [(True, {"sharpe": 1.0})])
    assert _decide(loop, sim).action == "continue"


def test_decide_implicit_max_rounds_and_rounds_rule():
    loop = example("loop_coding.json")
    d = _decide(loop, history(loop, [(True, None)]))
    assert (d.action, d.stop_reason, d.rule) == ("stop", "rounds", "builtin:rounds 1")
    loop = iterative(exit=["builtin:rounds 2"])
    assert _decide(loop, history(loop, [(True, None)])).action == "continue"
    assert _decide(loop, history(loop, [(True, None), (True, None)])).stop_reason == "rounds"


@pytest.mark.parametrize("usage,now,over", [
    ({"cost": 50, "currency": "USD"}, NOW, "cost"), ({"cost": 99, "currency": "CNY"}, NOW, None),
    ({"seconds": 36000}, NOW, None),                       # 节点 seconds 之和不算挂钟
    ({}, "2026-10-09T20:00:00Z", "minutes"), ({}, "2026-10-09T19:59:00Z", None),
])
def test_budget_stop(usage, now, over):
    loop = iterative(exit=[])
    sim = spend(history(loop, [(True, None)]), usage)
    assert driver.budget_exceeded(loop, sim.s, now) == over
    d = _decide(loop, sim, now=now)
    assert (d.action == "stop" and d.stop_reason == "budget") is (over is not None)


def test_minutes_budget_needs_now():
    loop = iterative(exit=[])
    with pytest.raises(ValueError, match="now"):
        driver.budget_exceeded(loop, history(loop, [(True, None)]).s)


def test_budget_rule_pauses_with_budget_exceeded():
    loop = iterative(exit=[], pause=["builtin:budget"])
    loop["boundary"]["budget"]["tokens"] = 100
    sim = spend(history(loop, [(True, None)]), {"input_tokens": 80, "output_tokens": 30})
    assert driver.budget_exceeded(loop, sim.s, NOW) == "tokens"
    d = _decide(loop, sim)                   # 显式写在 pause 里：暂停而不是隐含硬停
    assert (d.action, d.pause_reason, d.rule) == ("pause", "budget_exceeded", "builtin:budget")
    loop["iteration"]["pause"] = []
    assert _decide(loop, sim).stop_reason == "budget"


def test_review_every_and_stall_pause():
    loop = iterative(exit=[], pause=[], review_every=2)
    assert _decide(loop, history(loop, [(True, None)])).action == "continue"
    d = _decide(loop, history(loop, [(True, None), (True, None)]))
    assert (d.action, d.pause_reason) == ("pause", "plan_review")


def test_decide_program_round_trip():
    prog = {"node_file": "d.node.yaml"}
    loop = iterative(exit=[], pause=[], decide=prog)
    sim = history(loop, [(True, {"sharpe": 1})])
    reqs = _decide(loop, sim)
    assert [r.key for r in reqs] == ["/iteration/decide"]
    d = _decide(loop, sim, {"/iteration/decide": {"decision": "stop", "stop_reason": "no_progress", "reason": "平了"}})
    assert (d.action, d.by, d.stop_reason) == ("stop", "program", "no_progress")
    d = _decide(loop, sim, {"/iteration/decide": {"decision": "restart", "restart_from": "seed"}})
    assert (d.action, d.restart_from) == ("restart", "seed")
    with pytest.raises(RuleError):          # 过 $defs/user_program_returns：restart 必带 restart_from
        _decide(loop, sim, {"/iteration/decide": {"decision": "restart"}})
    with pytest.raises(RuleError):
        _decide(loop, sim, {"/iteration/decide": {"decision": "stop"}})
    with pytest.raises(RuleError):
        _decide(loop, sim, {"/iteration/decide": {"decision": "dance"}})


def test_decision_and_pause_events_are_valid():
    d = Decision("stop", "builtin", "builtin:rounds 1", stop_reason="rounds")
    ev = {**d.event(run_id="r", ts="2026-10-09T10:00:00Z", round=1, branch="main"), "seq": 1}
    assert types.validate("event", ev) == []
    from pulseloop.kernel.scheduler import HUMAN_OPTIONS, PauseRequest
    req = PauseRequest("merge_review", "合并吗", HUMAN_OPTIONS, "approve", 1, "main")
    ev = {**driver.pause_event(req, run_id="r", ts="2026-10-09T10:00:00Z", round=1, after_seq=3), "seq": 4}
    assert types.validate("event", ev) == [] and ev["node"] == "approve" and ev["attempt"] == 1


def _branches(loop, per_branch):
    """per_branch: {branch: [(accepted, metrics)]}，按支线依次跑完。"""
    sim = Sim(loop)
    sim.start(round=1)
    sim.finish_round("success", accepted=False)
    rnd = 1
    for b, rounds in per_branch.items():
        c = {**sim.c, "branch": b}
        if b != "main":
            sim.add(E.branch_created(**c, round=rnd, from_branch="main", commit="d" * 40))
        for acc, m in rounds:
            rnd += 1
            sim.add(E.round_started(**c, round=rnd, base_commit="a" * 40, base_tree="b" * 40))
            if acc:
                sim.settle(branch=b, round=rnd)   # T1：接纳的轮先跑完可派发节点
            sim.add(E.round_finished(**c, round=rnd, outcome="success", tree="c" * 40, accepted=acc,
                                     accepted_by="builtin" if acc else "none", commit="d" * 40 if acc else None,
                                     metrics=m))
    return sim


def test_select_frontier_strategies():
    loop = iterative()
    sim = _branches(loop, {"main": [(True, {"sharpe": 1.0})], "b1": [(True, {"sharpe": 3.0})],
                           "b2": [(True, {"sharpe": 2.0})], "b3": [(False, {"sharpe": 9.0})]})
    assert driver.select_frontier(loop, sim.s) == ["b1"]
    loop["iteration"]["select"] = {"top": 2}
    assert driver.select_frontier(loop, sim.s) == ["b1", "b2"]
    loop["iteration"]["select"] = "all"
    assert driver.select_frontier(loop, sim.s) == ["main", "b1", "b2", "b3"]
    loop["iteration"]["select"] = {"ids": ["b3", "ghost", "main"]}
    assert driver.select_frontier(loop, sim.s) == ["b3", "main"]
    loop["iteration"]["select"] = "ask"
    assert driver.select_frontier(loop, sim.s) == "ask"
    loop["iteration"]["select"] = "best"
    loop["iteration"]["metrics"][0]["goal"] = "min"
    assert driver.select_frontier(loop, sim.s) == ["main"]


def test_prune_stalled_branches_may_empty_the_frontier():
    loop = iterative(prune={"stall": 2})
    sim = _branches(loop, {"main": [(True, {"sharpe": 1.0}), (False, None), (False, None)],
                           "b1": [(True, {"sharpe": 2.0})]})
    assert driver.prune(loop, sim.s) == ["main"]
    sim = _branches(loop, {"main": [(True, {"sharpe": 1.0}), (False, None), (False, None)],
                           "b1": [(True, {"sharpe": 2.0}), (False, None), (False, None)]})
    assert driver.prune(loop, sim.s) == ["main", "b1"]
    assert driver.prune(iterative(prune={}), sim.s) == []


def test_empty_frontier_pauses_no_progress():
    loop = iterative(exit=[], pause=[], prune={"stall": 1})
    sim = history(loop, [(False, None)])
    assert driver.prune(loop, sim.s) == ["main"]
    sim.add(E.branch_pruned(**sim.c, round=1))
    d = _decide(loop, sim)
    assert (d.action, d.pause_reason) == ("pause", "no_progress")


def test_collect_metrics_reads_outputs_only():
    loop = iterative(metrics=[{"name": "sharpe", "from": "backtest.sharpe"}, {"name": "n", "from": "sanity.data.n"},
                              {"name": "flag", "from": "backtest.flag"}])
    sim = Sim(loop).start()
    sim.run_node("backtest", 1, {"sharpe": 1.5, "flag": True})
    sim.run_node("sanity", 1, {"status": "pass", "findings": [], "data": {"n": 7}})
    assert driver.collect_metrics(loop, sim.s) == {"sharpe": 1.5, "n": 7}   # 布尔不算数


def _retry_loop():
    loop = iterative(accept={"judge": "j"})
    loop["nodes"]["sanity"]["retry"] = {"from": "tune", "max": 1}
    loop["nodes"]["j"] = {"kind": "judge", "params": {"prompt": "收不收"}}
    loop["edges"].append({"from": "backtest", "to": "j"})
    return loop


def test_stale_metrics_and_judge_are_not_read():
    """审计 1：tune 被安排重跑后，backtest 和 j 的旧结果作废，不能拿来算指标或接纳。"""
    loop = _retry_loop()
    sim = Sim(loop).start()
    sim.run_node("tune", 1, AGENT_OK)
    sim.run_node("backtest", 1, {"sharpe": 9.9})
    sim.run_node("j", 1, {"verdict": "pass", "reasons": [], "decision": {"accept": True, "exit": True, "reason": "好"}})
    assert driver.collect_metrics(loop, sim.s) == {"sharpe": 9.9}
    assert driver.evaluate_accept(loop, sim.s, {})[:2] == (True, "judge")
    sim.run_node("sanity", 1, {"status": "fail", "findings": []})
    sim.add(E.retry_scheduled(**sim.c, round=1, node="tune", attempt=1, trigger="sanity", remaining=0))
    assert driver.collect_metrics(loop, sim.s) == {}
    assert driver.evaluate_accept(loop, sim.s, {})[0] is False


def test_mixed_token_accounting_per_attempt():
    """审计 5：有 total_tokens 的尝试用它，没有的用 input+output，再求和。"""
    loop = iterative(exit=[])
    loop["boundary"]["budget"] = {"tokens": 150}
    sim = spend(history(loop, [(True, None)]), {"total_tokens": 100, "input_tokens": 60, "output_tokens": 40})
    sim = spend(sim, {"input_tokens": 30, "output_tokens": 20})
    assert driver._tokens(sim.s) == 150 and driver.budget_exceeded(loop, sim.s) == "tokens"
    loop["boundary"]["budget"] = {"tokens": 151}
    assert driver.budget_exceeded(loop, sim.s) is None


@pytest.mark.parametrize("rule,cur", [
    ("builtin:improve --metric sharpe", {}),
    ("builtin:no_regress", {"sharpe": 1.0}),            # 缺 dd
])
def test_first_round_with_missing_metrics_is_not_accepted(rule, cur):
    """审计 6：没有基准时也要指标齐全才成立。"""
    loop = iterative(accept=rule, metrics=[{"name": "sharpe", "from": "backtest.sharpe"},
                                           {"name": "dd", "from": "backtest.dd", "goal": "min"}])
    assert _accept(loop, history(loop, []), cur)[0] is False
    assert _accept(loop, history(loop, []), {"sharpe": 1.0, "dd": 0.1})[0] is True


def test_baseline_missing_metric_fails_closed():
    loop = iterative(accept="builtin:improve --metric sharpe")
    assert _accept(loop, history(loop, [(True, {"other": 1})]), {"sharpe": 5.0})[0] is False


def test_only_first_missing_program_is_requested():
    """审计 12：两个程序都没结果时只要第一个；第一个给了再要第二个。审计 13：round 是本支线当前轮号。"""
    p1, p2 = {"argv": ["a"], "timeout_seconds": 5}, {"argv": ["b"], "timeout_seconds": 5}
    loop = iterative(accept=[{"program": p1}, {"program": p2}])
    sim = history(loop, [(True, {"sharpe": 1.0}), (False, None)])
    sim.start(round=3)
    reqs = _accept(loop, sim, {"sharpe": 2.0})
    assert [r.key for r in reqs] == ["/iteration/accept/0"] and reqs[0].stdin["round"] == 3
    reqs = _accept(loop, sim, {"sharpe": 2.0}, program_results={"/iteration/accept/0": {"accept": True}})
    assert [r.key for r in reqs] == ["/iteration/accept/1"]
    with pytest.raises(RuleError):
        _accept(loop, sim, {}, program_results={"/iteration/accept/0": {"accept": "yes"}})


@pytest.mark.parametrize("res", [{"decision": "stop", "stop_reason": "bored"}, {"decision": "stop"}])
def test_exit_program_with_bad_stop_reason_raises(res):
    """审计 14：程序给的 stop_reason 不合法或没给，抛错，不改写成 goal_reached。"""
    loop = iterative(exit=[{"program": {"argv": ["e"], "timeout_seconds": 5}}], pause=[])
    sim = history(loop, [(True, {"sharpe": 1})])
    assert [r.key for r in _decide(loop, sim)] == ["/iteration/exit/0"]
    with pytest.raises(RuleError):
        _decide(loop, sim, {"/iteration/exit/0": res})
    d = _decide(loop, sim, {"/iteration/exit/0": {"decision": "stop", "stop_reason": "no_progress"}})
    assert (d.action, d.by, d.stop_reason) == ("stop", "program", "no_progress")


def test_stall_means_no_progress_not_just_no_acceptance():
    """审计 11：被接纳但 metrics[0] 没比上次接纳的好，也算没进展；没有 metrics 时被接纳就是进展。"""
    loop = iterative()
    sim = history(loop, [(True, {"sharpe": 1.0}), (True, {"sharpe": 1.0}), (True, {"sharpe": 0.9})])
    assert driver.stalled(loop, sim.s, "main", 2) and not driver.stalled(loop, sim.s, "main", 3)
    bare = example("loop_coding.json")
    sim = history(bare, [(True, None), (True, None)])
    assert not driver.stalled(bare, sim.s, "main", 1)


def test_progress_compares_with_last_accepted_not_best():
    """复审 2：接纳 8 → 4 → 6，6 比上一次接纳的 4 好，是进展；不是与历史最好 8 比。"""
    loop = iterative(prune={"stall": 2})
    sim = history(loop, [(True, {"sharpe": 8.0}), (True, {"sharpe": 4.0}), (True, {"sharpe": 6.0})])
    assert driver._progress(loop, sim.s, "main") == [True, False, True]
    assert not driver.stalled(loop, sim.s, "main", 1) and not driver.stalled(loop, sim.s, "main", 2)
    assert driver.prune(loop, sim.s) == []


def test_pause_decisions_carry_pause_reason():
    """decision(pause) 必带 pause_reason：各条暂停路径都填上，事件过 schema。"""
    cases = [
        (iterative(exit=[], pause=["builtin:stall 1"]), [(False, None)], None, "no_progress"),
        (iterative(exit=[], pause=[], review_every=1), [(True, None)], None, "plan_review"),
        (iterative(exit=[], pause=[], decide={"node_file": "d.node.yaml"}), [(True, None)],
         {"/iteration/decide": {"decision": "pause", "pause_reason": "budget_exceeded"}}, "budget_exceeded"),
        (iterative(exit=[], pause=[], decide={"node_file": "d.node.yaml"}), [(True, None)],
         {"/iteration/decide": {"decision": "pause", "data": {"pause_reason": "no_progress"}}}, "plan_review"),
    ]
    bad = iterative(exit=[], pause=[], decide={"node_file": "d.node.yaml"})
    with pytest.raises(RuleError):          # pause_reason 是正式字段，非法值被 schema 拒
        _decide(bad, history(bad, [(True, None)]), {"/iteration/decide": {"decision": "pause", "pause_reason": "coffee"}})
    for loop, rounds, results, want in cases:
        d = _decide(loop, history(loop, rounds), results)
        assert (d.action, d.pause_reason) == ("pause", want)
        ev = {**d.event(run_id="r", ts=NOW, round=1, branch="main"), "seq": 1}
        assert ev["payload"]["pause_reason"] == want and types.validate("event", ev) == []


def _hunt_log(accepted_rounds, last_outcome="failure", rounds=5):
    """bughunt 首跑形状：5 轮，accepted_rounds 被接纳并真发布到 findings，末轮 last_outcome 且不接纳。"""
    from tests.kernel.kernel_helpers import OID
    loop = iterative(max_rounds=rounds)
    loop["publish"] = {"to": "findings", "require_human": False}
    sim, prev = Sim(loop), OID["e"]
    for i in range(1, rounds + 1):
        sim.start(round=i)
        acc, commit = i in accepted_rounds, str(i) * 40   # 每轮被接纳的提交不同，发布真改了目标
        if acc:
            sim.settle()   # T1：接纳的轮先跑完可派发节点
        sim.add(E.round_finished(**sim.c, round=i, outcome="success" if acc or i < rounds else last_outcome,
                                 tree=OID["c"], accepted=acc, accepted_by="builtin" if acc else "none",
                                 commit=commit if acc else None, metrics=None))
        if acc:
            sim.add(E.published(**sim.c, round=i, to="findings", commit=commit, previous=prev))
            prev = commit
    return sim


def test_rounds_exhausted_with_accepted_rounds_is_success():
    """轮次用完看全程：5 轮接纳 2 轮即 success，reason 写接纳与发布次数；不按末轮失败判。"""
    from pulseloop.kernel.state import run_totals
    sim = _hunt_log({2, 3})
    status, reason = driver.conclusion(sim.loop, sim.s, "rounds")
    assert (status, reason) == ("success", "轮次用完：5 轮里接纳 2 轮、发布 2 次")
    sim.add(E.run_finished(**sim.c, round=5, status=status, stop_reason="rounds", totals=run_totals(sim.s), reason=reason))
    assert sim.s.result["status"] == "success" and sim.s.run["reason"] == reason
    assert sim.events[-1]["because"] == "运行结束：成功，原因：轮次用完：5 轮里接纳 2 轮、发布 2 次"
    assert driver.conclusion(sim.loop, sim.s, "budget") == ("success", "预算用完：5 轮里接纳 2 轮、发布 2 次")


def test_rounds_exhausted_without_acceptance_is_failure_and_others_follow_last_round():
    sim = _hunt_log(set(), last_outcome="success")
    assert driver.conclusion(sim.loop, sim.s, "rounds") == ("failure", None)
    assert driver.conclusion(sim.loop, sim.s, "budget") == ("failure", None)
    assert driver.conclusion(sim.loop, sim.s, "goal_reached") == ("success", None)
    assert driver.conclusion(sim.loop, sim.s, "human") == ("stopped", None)
    assert driver.conclusion(sim.loop, sim.s, "no_progress") == ("stopped", None)
    one = _hunt_log({2})
    assert driver.conclusion(one.loop, one.s, "goal_reached") == ("failure", None)   # 非轮次/预算仍看末轮


def test_unchanged_publish_is_not_counted():
    from tests.kernel.kernel_helpers import OID
    sim = _hunt_log({1})
    sim.start(round=6)
    sim.settle()   # T1：接纳的轮先跑完可派发节点
    sim.finish_round("success", accepted=True)
    sim.add(E.published(**sim.c, round=6, to="findings", commit=OID["d"], previous=OID["d"]))   # 0 改动：目标未变
    assert sim.s.published[-1]["commit"] == sim.s.published[-1]["previous"]
    assert driver.conclusion(sim.loop, sim.s, "rounds") == ("success", "轮次用完：6 轮里接纳 2 轮、发布 1 次")


def test_rounds_exhausted_without_publish_omits_publish_count():
    """loop 没配 publish：reason 只写接纳，不写"、发布 K 次"；配了 publish 哪怕 0 次也写。"""
    sim = _hunt_log({2, 3})
    bare = {k: v for k, v in sim.loop.items() if k != "publish"}
    assert driver.conclusion(bare, sim.s, "rounds") == ("success", "轮次用完：5 轮里接纳 2 轮")
    assert driver.conclusion(bare, sim.s, "budget") == ("success", "预算用完：5 轮里接纳 2 轮")
    assert driver.conclusion(sim.loop, sim.s, "rounds") == ("success", "轮次用完：5 轮里接纳 2 轮、发布 2 次")
    assert driver.conclusion(bare, _hunt_log(set()).s, "rounds") == ("failure", None)

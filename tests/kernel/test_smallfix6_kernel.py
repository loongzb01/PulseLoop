"""第六轮后续小线 T（smallfix6）内核部分：T1 接纳时不得还有可派发节点；T2 重试的依据（触发者那次是失败、
业务重试回 retry.from）；T3 指标重名的 fix 不撞名；T5 账本压缩对 charge_id 冲突组整组同留同丢。
测试名以 T 编号开头；规则全文见 docs/decisions/2026-11-18-smallfix6.md。"""
import pytest

from tests.kernel.kernel_helpers import FAIL, INFRA, OID, Sim, example, fixture_events
from pulseloop.kernel import events as E
from pulseloop.kernel import scheduler
from pulseloop.kernel.state import ReduceError, fold, reduce

pytestmark = pytest.mark.fast_contract


def _base(nodes, edges, **extra):
    return {"schema": "pulseloop.loop/2", "name": "probe", "nodes": nodes, "edges": edges, **extra}


def _prog(**extra):
    return {"kind": "program", "params": {"argv": ["noop"], "network": False}, "timeout_seconds": 5, **extra}


def _model_loop():
    return _base({"a": {"kind": "model", "params": {"prompt": "x", "output_schema": {"type": "object"}}}}, [])


def _accept(sim, **kw):
    return E.round_finished(**{**sim.c, "round": sim.s.round}, outcome="success", tree=OID["c"], accepted=True,
                            accepted_by="builtin", commit=OID["d"], **kw)


# ---- T1 ----

def test_t1_accept_before_any_node_ran_is_rejected():
    """B 线 crosschecks 的形状："节点还没跑就接纳"（outstanding ready ['a']、zero completed 0 accepted True）。"""
    sim = Sim(_model_loop()).start()
    assert [r.node for r in scheduler.plan(sim.loop, sim.s).ready] == ["a"]
    with pytest.raises(ReduceError, match=r"还有可派发的节点 \['a'\]"):
        sim.add(_accept(sim))
    assert sim.s.rounds[-1]["finished"] is False


def test_t1_accept_after_nodes_ran_is_accepted():
    sim = Sim(_model_loop()).start()
    sim.run_node("a", 1, {"v": 1})
    sim.add(_accept(sim))
    assert sim.s.rounds[-1]["accepted"] is True


def test_t1_unaccepted_round_end_is_not_constrained():
    """只约束 accepted=true：不接纳的作结（拒收、按失败收）照旧不看可派发集合。"""
    sim = Sim(_model_loop()).start()
    sim.finish_round("success", accepted=False)
    assert sim.s.rounds[-1]["finished"] and not sim.s.rounds[-1]["accepted"]


def test_t1_without_loop_definition_no_constraint():
    """没给 loop 定义时不加约束（与 J 线封闭清单其它条相同）；不能靠这个绕开核对——给了定义就拒。"""
    loop = _model_loop()
    sim = Sim(loop).start()
    ev = {**_accept(sim), "seq": sim.s.last_seq + 1}
    assert reduce(sim.s, ev).rounds[-1]["accepted"] is True
    with pytest.raises(ReduceError, match="可派发"):
        reduce(sim.s, ev, loop=loop)


def test_t1_old_golden_shape_retry_not_rerun_then_accepted_is_rejected():
    """重写前的 golden：seq 7 给 engineer 排了重试，engineer 没重跑就接纳。"""
    loop = example("loop_coding.json")
    evs = fixture_events()
    assert evs[6]["type"] == "retry_scheduled" and evs[6]["node"] == "engineer"
    s = fold(evs[:7], loop=loop)
    rf = {**E.round_finished(run_id="r1", ts="2026-10-08T14:30:00Z", round=1, branch="main", outcome="success",
                             tree=OID["c"], accepted=True, accepted_by="builtin", commit=OID["d"]), "seq": 8}
    with pytest.raises(ReduceError, match=r"还有可派发的节点 \['engineer'\]"):
        reduce(s, rf, loop=loop)


def test_t1_rewritten_golden_replays_with_engine_order():
    """重写后的 golden：engineer 第 2 次真的跑（越界记在它结束之前），tests 第 2 次通过，review、approve 之后才接纳。"""
    loop = example("loop_coding.json")
    evs = fixture_events()
    order = [(e["type"], e.get("node"), e.get("attempt")) for e in evs]
    i = order.index(("node_started", "engineer", 2))
    assert order[i + 1:i + 3] == [("boundary_violation", "engineer", 2), ("node_finished", "engineer", 2)]
    assert order.index(("node_finished", "tests", 2)) < order.index(("round_finished", None, None))
    s = fold(evs, loop=loop)
    assert s.status == "finished" and s.round_record(1, "main")["accepted"]
    assert s.round_record(1, "main")["ended_by"] == "approve"


def test_t1_other_branch_round_is_checked_on_its_own_branch():
    """接纳的核对按事件所在支线的本轮算，不看别的支线。"""
    loop = _model_loop()
    sim = Sim(loop).start()
    sim.run_node("a", 1, {"v": 1})
    c2 = {**sim.c, "branch": "b1", "round": 2}
    sim.add(E.branch_created(**{**sim.c, "round": 1, "branch": "b1"}, from_branch="main", commit=OID["d"]))
    sim.add(E.round_started(**c2, base_commit=OID["d"], base_tree=OID["e"]))
    with pytest.raises(ReduceError, match="支线 b1 本轮还有可派发的节点"):
        sim.add(E.round_finished(**c2, outcome="success", tree=OID["c"], accepted=True, accepted_by="builtin",
                                 commit=OID["d"]))


# ---- T2 ----

def _retry_loop():
    return _base({"a": _prog(), "b": _prog(retry={"from": "a", "max": 2})}, [{"from": "a", "to": "b"}])


def test_t2_trigger_that_passed_cannot_cause_retry():
    """"触发者已通过却被排重试"。"""
    sim = Sim(_retry_loop()).start()
    sim.run_node("a", 1, {})
    sim.run_node("b", 1, {})
    with pytest.raises(ReduceError, match="没有失败"):
        sim.add(E.retry_scheduled(**sim.c, round=1, node="a", attempt=1, trigger="b", remaining=1))


def test_t2_business_failure_retry_must_go_to_retry_from():
    """"业务失败却以判决节点自身为目标"：check fail 的业务重试只能回 retry.from。"""
    loop = _base({"a": _prog(), "t": {"kind": "check", "params": {"provider": "tests"}, "retry": {"from": "a", "max": 1}}},
                 [{"from": "a", "to": "t"}])
    sim = Sim(loop).start()
    sim.run_node("a", 1, {})
    sim.run_node("t", 1, {"status": "fail", "findings": []})
    with pytest.raises(ReduceError, match="retry.from=a"):
        sim.add(E.retry_scheduled(**sim.c, round=1, node="t", attempt=1, trigger="t", remaining=0))
    sim.add(E.retry_scheduled(**sim.c, round=1, node="a", attempt=1, trigger="t", remaining=0))
    assert sim.s.node("t")["retries"] == 1


def test_t2_business_failure_without_retry_config_cannot_retry():
    sim = Sim(_base({"a": _prog()}, [])).start()
    sim.run_node("a", 1, FAIL)
    with pytest.raises(ReduceError, match="retry.from=None"):
        sim.add(E.retry_scheduled(**sim.c, round=1, node="a", attempt=1, trigger="a", remaining=0))


def test_t2_judge_needs_human_unanswered_is_not_a_failure():
    loop = _base({"a": _prog(), "j": {"kind": "judge", "params": {"prompt": "x"}, "retry": {"from": "a", "max": 1}}},
                 [{"from": "a", "to": "j"}])
    sim = Sim(loop).start()
    sim.run_node("a", 1, {})
    sim.run_node("j", 1, {"verdict": "needs_human", "reasons": ["拿不准"]})
    with pytest.raises(ReduceError, match="判定 human"):
        sim.add(E.retry_scheduled(**sim.c, round=1, node="a", attempt=1, trigger="j", remaining=0))


@pytest.mark.parametrize("answer,ok", [("reject", True), ("approve", False)])
def test_t2_human_override_decides_the_failure(answer, ok):
    """人对 needs_human 的改判与 scheduler 同一份：驳回算失败，可以回 retry.from 重跑；批准算通过，不能排重试。"""
    loop = _base({"a": _prog(), "j": {"kind": "judge", "params": {"prompt": "x"}, "retry": {"from": "a", "max": 1}}},
                 [{"from": "a", "to": "j"}])
    sim = Sim(loop).start()
    sim.run_node("a", 1, {})
    sim.run_node("j", 1, {"verdict": "needs_human", "reasons": ["拿不准"]})
    sim.step({}, answer=answer)
    retry = E.retry_scheduled(**sim.c, round=1, node="a", attempt=1, trigger="j", remaining=0)
    if ok:
        sim.add(retry)
        assert sim.s.node("j")["retries"] == 1
    else:
        with pytest.raises(ReduceError, match="没有失败"):
            sim.add(retry)


@pytest.mark.parametrize("target", ["b", "a"])
def test_t2_infra_failure_may_rerun_in_place_or_go_to_retry_from(target):
    """基础设施失败：原地重跑（记 infra_retries）与回 retry.from 的旧形状（记业务计数，B-05③ 维持）都照收。"""
    sim = Sim(_retry_loop()).start()
    sim.run_node("a", 1, {})
    sim.run_node("b", 1, FAIL, error=INFRA)
    sim.add(E.retry_scheduled(**sim.c, round=1, node=target, attempt=1, trigger="b", remaining=0))
    b = sim.s.node("b")
    assert (b["retries"], b.get("infra_retries", 0)) == ((0, 1) if target == "b" else (1, 0))


def test_t2_retry_from_self_is_a_business_retry():
    """retry.from 指向自身（on_fail.back_to 自身）的业务重试：外层 node 等于 trigger 也合法。"""
    sim = Sim(_base({"a": _prog(retry={"from": "a", "max": 1})}, [])).start()
    sim.run_node("a", 1, FAIL)
    sim.add(E.retry_scheduled(**sim.c, round=1, node="a", attempt=1, trigger="a", remaining=0))
    assert sim.s.node("a")["retries"] == 1


def test_t2_scheduler_retries_still_accepted():
    """scheduler 自己排的重试（业务回 retry.from、基础设施原地）全部照收：Sim 按 plan 发事件跑完一轮。"""
    loop = _retry_loop()
    loop["nodes"]["c"] = {"kind": "check", "params": {"provider": "tests"}, "retry": {"from": "a", "max": 1}}
    loop["edges"].append({"from": "b", "to": "c"})
    sim = Sim(loop).start()
    p = sim.drive({"a": [{}, {}], "b": [FAIL, {}, {}], "c": [{"status": "fail", "findings": []},
                                                            {"status": "pass", "findings": []}]})
    assert p.round_outcome == "success"
    assert [t for t in sim.trace if t[0] == "retry"] == [("retry", "a", "b", 1), ("retry", "a", "c", 0)]


# ---- T3 ----

def _metric_loop(names):
    return _base({"p": {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["x"], "output_schema": {
                     "type": "object", "properties": {"s": {"type": "number"}}}}}}, [],
                 iteration={"metrics": [{"name": n, "from": "p.s"} for n in names]})


def test_t3_duplicate_metric_fixes_in_one_check_never_share_a_name():
    """指标名 v、v、v、v_1：各条 fix 提议的名字互不相同，也不与已有名字相同。"""
    from pulseloop.kernel import graph
    errs = [e for e in graph.check(_metric_loop(["v", "v", "v", "v_1"])) if e["code"] == "DUPLICATE_METRIC"]
    fixes = [e["fix"] for e in errs]
    assert fixes == ["set iteration.metrics.1.name v_2", "set iteration.metrics.2.name v_3"]
    proposed = [f.rsplit(" ", 1)[-1] for f in fixes]
    assert len(set(proposed)) == len(proposed) and not set(proposed) & {"v", "v_1"}


def test_t3_applying_every_fix_converges_in_one_round():
    from pulseloop.kernel import graph
    for names in (["v", "v", "v", "v_1"], ["v", "v", "v_2", "v", "v_3"], ["a", "a", "b", "b", "a_1", "b_1"]):
        loop = _metric_loop(names)
        for e in [e for e in graph.check(loop) if e["code"] == "DUPLICATE_METRIC"]:
            _, path, value = e["fix"].split(" ", 2)
            loop["iteration"]["metrics"][int(path.split(".")[2])]["name"] = value
        assert [e["code"] for e in graph.check(loop)] == [], names


# ---- T5 ----

def _k_shape():
    """K 线审计者的形状：zen 窗口 1h、second 窗口 5h，同一 charge_id 先记 zen 再记 second，2 小时后压缩。"""
    from datetime import datetime, timedelta, timezone
    from pulseloop.kernel import executors as X
    noon = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
    zen, sec = {"backend": "opencode", "model": "opencode/m"}, {"backend": "opencode", "model": "opencode/n"}
    cfg = {"schema": "pulseloop.executors/1", "subscriptions": {
        "zen": {"backend": "opencode", "models": ["opencode/m"], "limits": [{"unit": "calls", "window": "1h", "max": 5}]},
        "second": {"backend": "opencode", "models": ["opencode/n"], "limits": [{"unit": "calls", "window": "5h", "max": 1}]}}}

    def ch(sub, ex):
        return {"schema": "pulseloop.ledger/1", "kind": "charge", "at": X.iso_exact(noon), "subscription": sub,
                "executor": dict(ex), "usage": {}, "calls": 1, "run_id": "r", "node": "n", "branch": "main", "round": 1,
                "attempt": 1, "charge_id": "sha256:" + "a" * 64}
    return cfg, [ch("zen", zen), ch("second", sec)], noon + timedelta(hours=2), sec


def test_t5_conflict_group_is_kept_or_dropped_as_a_whole():
    from pulseloop.kernel import executors as X
    cfg, es, now, sec = _k_shape()
    kept = X.compact(es, now, X.keep_windows(cfg))
    assert kept == es                      # zen 那条单看该丢，但同组的 second 该留：整组留
    need = {"read_only": False, "effort": None}
    full, small = X.fold(es), X.fold(kept)
    assert len(full.conflicts) == len(small.conflicts) == 1
    a, b = (X.select([sec], cfg, st, now, need) for st in (full, small))
    assert (a["chosen"], a["subscription"], a["skipped"], a["earliest_recovery"]) == \
           (b["chosen"], b["subscription"], b["skipped"], b["earliest_recovery"])
    assert X.compact(es, now, 60) == []    # 组里没有一条该留：整组丢


def _k_config():
    """两个都有上限、窗口不同的额度源（K 线形状的放大版）：zen 1 小时 3 次，second 5 小时 2 次。"""
    return {"schema": "pulseloop.executors/1", "subscriptions": {
        "zen": {"backend": "opencode", "models": ["opencode/m"], "limits": [{"unit": "calls", "window": "1h", "max": 3}]},
        "second": {"backend": "opencode", "models": ["opencode/n"], "limits": [{"unit": "calls", "window": "5h", "max": 2}]}}}


def _random_k_ledger(rng, now):
    """6 小时内的若干条 charge，额度源随机，charge_id 从 4 个的小池子里抽（约两成不带）：同一 id 常落在两个额度源，
    且一条在 zen 窗口外、一条在 second 窗口内——压缩逐条丢会让计入的额度源换人。"""
    from datetime import timedelta
    from pulseloop.kernel import executors as X
    ex = {"zen": {"backend": "opencode", "model": "opencode/m"}, "second": {"backend": "opencode", "model": "opencode/n"}}
    out = []
    for _ in range(rng.randrange(2, 12)):
        sub = rng.choice(["zen", "second"])
        e = {"schema": "pulseloop.ledger/1", "kind": "charge", "subscription": sub, "executor": dict(ex[sub]),
             "at": X.iso_exact(now - timedelta(seconds=rng.randrange(0, 6 * 3600, 60))), "usage": {}, "calls": 1,
             "run_id": "r", "node": "n", "branch": "main", "round": 1, "attempt": 1}
        if rng.random() < 0.8:
            e["charge_id"] = "sha256:" + format(rng.randrange(4), "064x")
        out.append(e)
    return out, [ex["zen"], ex["second"]]


def test_t5_random_ledgers_with_conflicts_select_the_same_before_and_after():
    """带冲突的随机账本（固定种子）：压缩前后，对若干个 t ≥ now 的 select 决定与理由相同；压缩后的冲突是压缩前的子集
    （整组滑出窗口的冲突组整组丢，它的告警随之消失；留下的组告警照旧）。
    修前（逐条按窗口丢）这一条会失败：同一 id 先记在 zen、再记在 second 时，丢了 zen 那条 second 就多计一次。"""
    import random
    from datetime import datetime, timedelta, timezone
    from pulseloop.kernel import executors as X
    cfg, rng = _k_config(), random.Random(20261118)
    keep, now0 = X.keep_windows(cfg), datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
    need, groups = {"read_only": False, "effort": None}, 0
    for _ in range(300):
        es, (zen, sec) = _random_k_ledger(rng, now0)
        small = X.compact(es, now0, keep)
        full_state, small_state = X.fold(es), X.fold(small)
        groups += len(full_state.conflicts)
        assert set(small_state.conflicts) <= set(full_state.conflicts)
        for later in (0, 60, 1800, 3600, 3 * 3600, 5 * 3600, 6 * 3600):
            now = now0 + timedelta(seconds=later)
            for cands in ([sec], [zen], [zen, sec], [sec, zen]):
                a = X.select(cands, cfg, full_state, now, need)
                b = X.select(cands, cfg, small_state, now, need)
                assert (a["chosen"], a["subscription"], a["skipped"], a["earliest_recovery"]) == \
                       (b["chosen"], b["subscription"], b["skipped"], b["earliest_recovery"])
    assert groups > 100   # 随机账本里真有跨额度源冲突


def test_t5_ledgers_without_conflicts_compact_exactly_as_before():
    """charge_id 各不相同（或不带）的账本：charge 的去留仍逐条按窗口判，与修前逐条相同。"""
    from datetime import timedelta
    from pulseloop.kernel import executors as X
    from tests.kernel.test_executors import NOW, config, random_entries
    import random
    cfg, rng = config(), random.Random(7)
    keep = X.keep_windows(cfg)
    for i in range(60):
        es = random_entries(rng, rng.randrange(1, 120))
        es = [{**e, "charge_id": "sha256:" + format(j, "064x")} if e["kind"] == "charge" and j % 3 else e
              for j, e in enumerate(es)]
        got = X.compact(es, NOW, keep)
        want_charges = [e for e in es if e["kind"] == "charge"
                        and (keep.get(e["subscription"]) is None
                             or X.parse_time(e["at"]) > NOW - timedelta(seconds=keep[e["subscription"]]))]
        assert [e for e in got if e["kind"] == "charge"] == want_charges

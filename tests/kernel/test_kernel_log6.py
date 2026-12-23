"""第六轮 J 线（kernel-log6）：定义副本的声明顺序、reducer 对日志的核对（封闭清单）、终态投影。
每个测试名以审计编号开头；封闭清单全文见 docs/decisions/2026-11-17-kernel-log6.md。"""
import json

import pytest

from tests.kernel.kernel_helpers import D0, OID, Sim, coding_run, example, numbered, result
from pulseloop.kernel import events as E
from pulseloop.kernel import graph, scheduler
from pulseloop.kernel.events import digest
from pulseloop.kernel.state import ReduceError, State, fold, reduce, run_totals
from pulseloop.kernel.store import Store, StoreError

pytestmark = pytest.mark.fast_contract


def _base(nodes, edges, **extra):
    return {"schema": "pulseloop.loop/2", "name": "probe", "nodes": nodes, "edges": edges, **extra}


def _prog(**extra):
    return {"kind": "program", "params": {"argv": ["noop"], "network": False}, "timeout_seconds": 5, **extra}


def _split():
    """声明顺序 z、a：z 带 ends=success，a 带 ends=failure，汇入同一末节点。键名排序后变成 a、z。"""
    return _base({"z": _prog(ends="success"), "a": _prog(ends="failure"),
                  "tail": {"kind": "notify", "params": {"message": "x"}}},
                 [{"from": "a", "to": "tail"}, {"from": "z", "to": "tail"}])


def _outcome(loop):
    p = Sim(loop).start().drive({})
    return p.round_outcome, p.ended_by


# ---- B-01 ----

def test_b01_store_copy_keeps_declaration_order(tmp_path):
    loop = _split()
    with Store.create(tmp_path, loop, "r") as st:
        stored = st.loop()
        assert list(stored["nodes"]) == ["z", "a", "tail"]
        assert list(json.loads((st.dir / "loop.json").read_text(encoding="utf-8"))["nodes"]) == ["z", "a", "tail"]
        assert graph.topological_waves(stored) == graph.topological_waves(loop) == [["z", "a"], ["tail"]]
        assert _outcome(stored) == _outcome(loop) == ("success", "z")
        assert st.loop_digest() == digest(loop)


def test_b01_old_sorted_copy_still_opens_and_appends(tmp_path):
    """修前写的副本按键名排序：digest 与键序无关，修后照旧能 open、核对通过、继续追加。"""
    loop = _split()
    sim = Sim(loop).start()
    sim.drive({})
    with Store.create(tmp_path, loop, "r") as st:
        for ev in sim.events[:4]:
            st.append(ev)
        run_dir = st.dir
    (run_dir / "loop.json").write_text(json.dumps(loop, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                                       encoding="utf-8")
    with Store.open(run_dir) as st:
        assert list(st.loop()["nodes"]) == ["a", "tail", "z"]
        assert st.loop_digest() == digest(loop) and st.state.last_seq == 4
        for ev in sim.events[4:]:
            st.append(ev)
        assert st.state.last_seq == len(sim.events)


# ---- B-11 ----

@pytest.mark.parametrize("bad", [[], ["x"], {"a": 1}, 7, 1.5, None])
def test_b11_non_string_id_is_a_kernel_rejection(tmp_path, bad):
    loop = _base({"a": {"kind": "model", "params": {"prompt": "x", "output_schema": {"type": "object"}}}}, [])
    ev = E.run_started(run_id="r", ts="2026-10-09T10:00:00Z", loop_name="probe", loop_digest=digest(loop), vars={},
                       workspace="/w", baseline_commit=OID["a"])
    with pytest.raises(ReduceError, match="id 必须是字符串"):
        fold([dict(ev, id=bad, seq=1)], loop=loop)
    with Store.create(tmp_path, loop, "r") as st:
        with pytest.raises(StoreError, match="id 必须是字符串"):
            st.append(dict(ev, id=bad))
        assert st.events_path.read_bytes() == b"" and st.state.last_seq == 0


# ---- G-07 ----

def test_g07_duplicate_append_returns_old_seq_but_is_still_validated(tmp_path):
    """文档写的顺序：先定 seq、核对 id 与 schema，再查重。重复追加返回旧 seq；同 id 但 ts 非法（id 不含 ts）照样被 schema 拒。"""
    loop = example("loop_coding.json")
    first = coding_run(loop)[0]
    with Store.create(tmp_path, loop, "r9") as st:
        assert st.append(first) == 1 and st.append(first) == 1
        with pytest.raises(StoreError, match="schema"):
            st.append(dict(first, ts="不是时间"))
        assert len(st.events_path.read_bytes().splitlines()) == 1


# ---- B-03 ----

def _model_loop():
    loop = _base({"a": {"kind": "model", "params": {"prompt": "x", "output_schema": {"type": "object"}}}}, [])
    loop.update(iteration={"max_rounds": 2}, publish={"to": "main", "require_human": False})
    return loop


def _stop(sim):
    sim.add(E.run_finished(**sim.c, round=1, status="stopped", stop_reason="human", totals=run_totals(sim.s)))


def test_b03_stopped_while_running_has_no_orphans_and_no_plan():
    """终止正在运行的样本：节点历史状态原样保留（running），孤儿与可派发集合都为空。"""
    loop = _model_loop()
    sim = Sim(loop).start()
    sim.add(E.node_started(**sim.c, round=1, node="a", attempt=1, input_digest=D0))
    assert scheduler.orphans(sim.s) == [scheduler.Orphan("a", 1, None)]
    _stop(sim)
    assert sim.s.status == "finished" and sim.s.node("a")["status"] == "running"
    assert scheduler.orphans(sim.s) == [] and scheduler.orphans(sim.s, "main") == []
    assert scheduler.plan(loop, sim.s) == scheduler.Plan()


def test_b03_stopped_before_dispatch_plans_nothing():
    """终止尚未派发的活动轮：修前 plan 仍给 ready=['a']。"""
    loop = _model_loop()
    sim = Sim(loop).start()
    assert [r.node for r in scheduler.plan(loop, sim.s).ready] == ["a"]
    _stop(sim)
    assert scheduler.plan(loop, sim.s) == scheduler.Plan()
    assert scheduler.active_round(sim.s, "main") is not None   # 轮记录也原样保留，不改写


# ---- B-02 ----
# ①（接纳时不得还有可派发节点）由 T 线（smallfix6）做了，回归在 tests/kernel/test_smallfix6_kernel.py。

@pytest.mark.parametrize("stop_reason", ["rounds", "budget"])
def test_b02_success_without_any_accepted_round_is_rejected(stop_reason):
    loop = _model_loop()
    sim = Sim(loop).start()
    sim.drive({"a": {"v": 1}})
    sim.finish_round("success", accepted=False)
    with pytest.raises(ReduceError, match="没有任何一轮被接纳"):
        sim.add(E.run_finished(**sim.c, round=1, status="success", stop_reason=stop_reason, totals=run_totals(sim.s)))
    sim.add(E.run_finished(**sim.c, round=1, status="failure", stop_reason=stop_reason, totals=run_totals(sim.s)))


@pytest.mark.parametrize("stop_reason", ["goal_reached", "human"])
def test_b02_other_stop_reasons_get_no_new_constraint(stop_reason):
    loop = _model_loop()
    sim = Sim(loop).start()
    sim.drive({"a": {"v": 1}})
    sim.finish_round("success", accepted=False)
    sim.add(E.run_finished(**sim.c, round=1, status="success", stop_reason=stop_reason, totals=run_totals(sim.s)))
    assert sim.s.result["status"] == "success"


# ---- 共用：按内容重算 id 的变异 ----

def _eid(e):
    return E.event_id(*(e.get(k) for k in ("run_id", "type", "round", "branch", "node", "attempt", "payload")))


def _mutate(e, **changes):
    m = {**e, **changes}
    m["id"] = _eid(m)
    return m


def _human_gate_loop():
    return _base({"g": {"kind": "gate", "params": {"mode": "human"}}}, [])


def _gate_paused(answer=None):
    """跑到 human gate 的暂停（不回答）；返回 (sim, 暂停事件)。"""
    loop = _human_gate_loop()
    sim = Sim(loop).start()
    sim.drive({}, answer=answer)
    pause = next(e for e in sim.events if e["type"] == "paused")
    return sim, pause


# ---- B-04 ----

def test_b04_node_pause_on_unknown_node_is_rejected():
    """B 线形状：只改暂停的外层节点名，随后正常回答。修前回答后 nodes['main'] 出现定义外的 'unknown'。"""
    sim, pause = _gate_paused()
    before = sim.events[:pause["seq"] - 1]
    bad = _mutate(pause, node="unknown")
    with pytest.raises(ReduceError, match="节点 unknown 在 loop 定义中不存在"):
        fold(before + [bad], loop=sim.loop)


def test_b04_node_pause_attempt_must_be_the_current_attempt():
    sim, pause = _gate_paused()
    before = sim.events[:pause["seq"] - 1]
    assert pause["node"] == "g" and pause["attempt"] == 1   # gate 等人的暂停在它的 node_started 之前，挂下一次尝试
    for attempt in (2, 4):
        with pytest.raises(ReduceError, match="当前的尝试号"):
            fold(before + [_mutate(pause, attempt=attempt)], loop=sim.loop)
    with pytest.raises(ReduceError, match="当前的尝试号"):
        fold(before + [_mutate(pause, attempt=None)], loop=sim.loop)


def test_b04_round_level_and_normal_node_pauses_unchanged():
    sim, pause = _gate_paused(answer="approve")
    assert sim.s.status == "running" and set(sim.s.nodes["main"]) == {"g"}
    loop = _model_loop()
    s = Sim(loop).start()
    s.add(E.paused(**s.c, round=1, after_seq=s.s.last_seq, reason="plan_review", prompt="看一下",
                   options=[{"key": "c", "label": "继续", "action": "continue"}]))
    assert s.s.pause["node"] is None


def test_b04_borrowed_candidate_name_is_the_only_exception():
    """轮末候选树漂移的越界借用定义外的 candidate_<i>：随后挂在它上面的 boundary_violation 暂停照收。"""
    loop = _model_loop()
    sim = Sim(loop).start()
    c = {**sim.c, "round": 1}
    sim.add(E.boundary_violation(**c, node="candidate_0", attempt=1, diff_digest=D0,
                                 violations=[{"rule": "write_paths", "path": "x", "action": "flagged"}]))
    opts = [{"key": "a", "label": "允许", "action": "allow"}]
    sim.add(E.paused(**c, after_seq=sim.s.last_seq, reason="boundary_violation", prompt="越界",
                     options=opts, node="candidate_0", attempt=1))
    assert sim.s.pause["node"] == "candidate_0"
    other = Sim(loop).start()
    with pytest.raises(ReduceError, match="不存在"):
        other.add(E.paused(**c, after_seq=other.s.last_seq, reason="blocked", prompt="x", options=opts,
                           node="candidate_0", attempt=1))


# ---- B-05 ----
# 本线做了：触发者本轮有已结束的尝试、对应类别的配额。"那次尝试必须是失败、业务重试的外层 node 必须是 retry.from"
# 由 T 线（smallfix6）做了（tests/kernel/test_smallfix6_kernel.py）；"基础设施失败只能原地重跑"维持不做
# （B-05③，历史日志 b4320a 是另一种形状，docs/decisions/2026-11-18-smallfix6.md）。

def _retry_loop(**b_extra):
    return _base({"a": _prog(), "b": _prog(retry={"from": "a", "max": 1}, **b_extra)}, [{"from": "a", "to": "b"}])


def _infra_failed_b():
    loop = _retry_loop()
    sim = Sim(loop).start()
    sim.run_node("a", 1, {})
    c = {**sim.c, "round": 1}
    sim.add(E.node_started(**c, node="b", attempt=1, input_digest=D0))
    sim.add(E.node_failed(**c, result=result("b", "program", status="failed",
                                             error={"kind": "backend_error", "message": "x"})))
    return sim, c


def test_b05_retry_for_never_started_node_is_rejected():
    """B 线形状：从未开始的节点被记成"已试 8 次，下次 9，业务重试 1"。"""
    loop = _model_loop()
    sim = Sim(loop).start()
    with pytest.raises(ReduceError, match="没有已结束的尝试"):
        sim.add(E.retry_scheduled(**sim.c, round=1, node="a", trigger="a", attempt=8, remaining=0))


def test_b05_in_place_infra_retry_counts_infra_quota():
    """基础设施失败原地重跑记 infra_retries，不记业务计数（"回到 retry.from"的旧形状照收，B-05③ 维持，见决定文档）。"""
    sim, c = _infra_failed_b()
    assert [(r.target, r.infrastructure) for r in scheduler.plan(sim.loop, sim.s).retry] == [("b", True)]
    sim.add(E.retry_scheduled(**c, node="b", attempt=1, trigger="b", remaining=0))
    assert (sim.s.node("b")["retries"], sim.s.node("b")["infra_retries"]) == (0, 1)


def test_b05_infra_quota_is_checked():
    sim, c = _infra_failed_b()
    sim.add(E.retry_scheduled(**c, node="b", attempt=1, trigger="b", remaining=0))
    sim.add(E.node_started(**c, node="b", attempt=2, input_digest=D0))
    sim.add(E.node_failed(**c, result=result("b", "program", 2, status="failed",
                                             error={"kind": "timeout", "message": "x"})))
    assert scheduler.plan(sim.loop, sim.s).retry == ()
    with pytest.raises(ReduceError, match="基础设施重试已用 1 次"):
        sim.add(E.retry_scheduled(**c, node="b", attempt=2, trigger="b", remaining=0))


def test_b05_business_quota_is_checked():
    loop = _retry_loop()
    sim = Sim(loop).start()
    from tests.kernel.kernel_helpers import FAIL
    sim.run_node("a", 1, {})
    sim.run_node("b", 1, FAIL)
    c = {**sim.c, "round": 1}
    sim.add(E.retry_scheduled(**c, node="a", attempt=1, trigger="b", remaining=0))
    sim.run_node("a", 2, {})
    sim.run_node("b", 2, FAIL)
    assert scheduler.plan(sim.loop, sim.s).retry == ()
    with pytest.raises(ReduceError, match="retry.max=1"):
        sim.add(E.retry_scheduled(**c, node="a", attempt=2, trigger="b", remaining=0))


def test_b05_trigger_still_running_is_rejected():
    """B 线变异"把 retry_scheduled 换到触发者结束之前"（coding 8、boundary 6 的 swap）：触发者还在跑，没有依据。"""
    loop = _retry_loop()
    sim = Sim(loop).start()
    sim.run_node("a", 1, {})
    c = {**sim.c, "round": 1}
    sim.add(E.node_started(**c, node="b", attempt=1, input_digest=D0))
    with pytest.raises(ReduceError, match="没有已结束的尝试（running）"):
        sim.add(E.retry_scheduled(**c, node="a", attempt=1, trigger="b", remaining=0))


def test_b05_business_verdict_failure_counts_as_failure():
    """check fail 是 node_finished 也是失败：业务重试照收（与 scheduler 同一份判定）。"""
    loop = _base({"a": _prog(), "t": {"kind": "check", "params": {"provider": "tests"}, "retry": {"from": "a", "max": 1}}},
                 [{"from": "a", "to": "t"}])
    sim = Sim(loop).start()
    sim.run_node("a", 1, {})
    sim.run_node("t", 1, {"status": "fail", "findings": []})
    sim.add(E.retry_scheduled(**sim.c, round=1, node="a", attempt=1, trigger="t", remaining=0))
    assert sim.s.node("t")["retries"] == 1


# ---- B-06 ----

CODING = example("loop_coding.json")


def _coding():
    return numbered(coding_run(CODING))


@pytest.mark.parametrize("seq", [16, 17, 18, 22, 23])   # paused human_action resumed decision run_finished
def test_b06_round_87_in_a_one_round_log_is_rejected(seq):
    es = _coding()
    i = seq - 1
    bad = _mutate(es[i], round=87)
    with pytest.raises(ReduceError, match="第 87 轮|第 1 轮"):
        fold(es[:i] + [bad] + es[i + 1:], loop=CODING)
    assert fold(es, loop=CODING).round == 1


def test_b06_round_87_boundary_resolved_is_rejected():
    from tests.kernel.kernel_helpers import fixture_events
    es = fixture_events()
    i = next(k for k, e in enumerate(es) if e["type"] == "boundary_resolved")
    with pytest.raises(ReduceError, match="第 87 轮"):
        fold(es[:i] + [_mutate(es[i], round=87)] + es[i + 1:], loop=CODING)


def test_b06_run_level_events_use_the_current_round():
    """run 级事件（不回答暂停的 stop/note、run_finished）记当前轮：不超过已开始的最大轮号；一轮都没开始时为 1。"""
    loop = _model_loop()
    s = Sim(loop)
    s.add(E.run_started(run_id="r", ts=s.c["ts"], loop_name="probe", loop_digest=digest(loop), vars={},
                        workspace="/w", baseline_commit=OID["a"]))
    note = E.human_action(**s.c, round=1, after_seq=1, action="note", by="t", note="先记一句")
    with pytest.raises(ReduceError, match="当前轮是第 1 轮"):
        s.add(_mutate(note, round=2))
    s.add(note)
    s.add(E.run_finished(**s.c, round=1, status="stopped", stop_reason="human", totals=run_totals(s.s)))
    assert s.s.status == "finished"


def test_b06_answer_and_resume_follow_the_pause_round():
    sim, pause = _gate_paused()
    c = {**sim.c, "round": 1}
    answer = E.human_action(**c, after_seq=sim.s.last_seq, action="approve", by="t", pause_seq=pause["seq"])
    sim2, _ = _gate_paused()
    sim2.add(answer)
    with pytest.raises(ReduceError, match="第 1 轮"):
        sim2.add(_mutate(E.resumed(**c, pause_seq=pause["seq"]), round=2))


def test_b06_attempt_gaps_are_rejected():
    """B 线形状：switch 的 executor_selected、node_skipped 与 gate 的 paused 跳号 attempt=4。"""
    loop = _retry_loop()
    sim = Sim(loop).start()
    c = {**sim.c, "round": 1}
    sel = E.executor_selected(**c, node="a", attempt=4, executor={"backend": "b", "model": "m"}, subscription="s", skipped=[])
    with pytest.raises(ReduceError, match="不能记第 4 次"):
        sim.add(sel)
    with pytest.raises(ReduceError, match="不能记第 4 次"):
        sim.add(E.node_skipped(**c, node="b", attempt=4))
    sim.add(_mutate(sel, attempt=1))   # 下一次将开始的尝试：选执行者在 node_started 之前，照收
    sim.add(E.node_skipped(**c, node="b", attempt=1))


# ---- J2（审计修订）----

def test_j2_1_run_finished_must_name_a_started_round_on_its_branch():
    """B-06 / J2-1：run_finished 严格核对 (round, branch)：已经有轮时必须是该支线已开始的轮。"""
    es = _coding()
    assert fold(es, loop=CODING).status == "finished"   # 原日志照收
    with pytest.raises(ReduceError, match="支线 ghost 上第 1 轮没有开始"):
        fold(es[:-1] + [_mutate(es[-1], branch="ghost")], loop=CODING)


def test_j2_1_run_finished_before_any_round_must_be_round_1():
    loop = _model_loop()
    s = Sim(loop)
    s.add(E.run_started(run_id="r", ts=s.c["ts"], loop_name="probe", loop_digest=digest(loop), vars={},
                        workspace="/w", baseline_commit=OID["a"]))
    stop = E.run_finished(**s.c, round=1, status="stopped", stop_reason="human", totals=run_totals(s.s))
    with pytest.raises(ReduceError, match="一轮都没开始.*第 2 轮"):
        s.add(_mutate(stop, round=2))
    s.add(stop)
    assert s.s.status == "finished"


def test_j2_2_retry_scheduled_attempt_may_not_pass_the_last_started_attempt():
    """B-06 / J2-2：retry_scheduled 的 attempt 是目标刚结束的尝试，不得大于已开始的最大尝试号（其余种类允许下一次）。"""
    from tests.kernel.kernel_helpers import FAIL
    loop = _retry_loop()
    sim = Sim(loop).start()
    sim.run_node("a", 1, {})
    sim.run_node("b", 1, FAIL)
    c = {**sim.c, "round": 1}
    with pytest.raises(ReduceError, match="不能记第 2 次"):
        sim.add(E.retry_scheduled(**c, node="a", attempt=2, trigger="b", remaining=0))
    sim.add(E.retry_scheduled(**c, node="a", attempt=1, trigger="b", remaining=0))
    assert sim.s.node("a")["next_attempt"] == 2

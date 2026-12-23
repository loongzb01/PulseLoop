"""state.py：回放 golden 日志、幂等、终态不可逆、外层与 result 一致、用量只来自日志。"""
import json

import pytest

from tests.kernel.kernel_helpers import D0, OID, coding_run, example, fixture_events, numbered, result
from pulseloop.kernel import events as E
from pulseloop.kernel import types
from pulseloop.kernel.state import ReduceError, State, TerminalError, fold, reduce, to_plain

pytestmark = pytest.mark.fast_contract

CODING_LOOP = example("loop_coding.json")

C = {"run_id": "r9", "ts": "2026-10-09T10:00:00Z", "round": 1, "branch": "main"}


def test_replay_golden_log():
    s = fold(fixture_events(), loop=CODING_LOOP)
    assert s.status == "finished" and s.stop_reason == "rounds"
    assert s.result["status"] == "success" and s.result["rounds"] == 1
    assert s.last_seq == 26 and len(s.seen) == 26
    assert s.run["loop_name"] == "coding_loop" and s.run["baseline_commit"] == "a" * 40
    assert (s.round, s.branch, s.frontier) == (1, "main", ("main",))
    r = s.round_record(1, "main")
    assert r["finished"] and r["accepted"] and r["accepted_by"] == "builtin" and r["commit"] == "d" * 40
    assert r["outcome"] == "success" and r["base_tree"] == "b" * 40
    eng, tests = s.node("engineer"), s.node("tests")
    assert eng["status"] == "finished" and eng["attempts"] == 2 and eng["next_attempt"] is None
    assert eng["usage"] == {"input_tokens": 12000, "output_tokens": 900}
    assert tests["status"] == "finished" and tests["last_result"]["output"]["status"] == "pass"
    assert s.pause is None
    assert [h["action"] for h in s.human] == ["revert_files", "approve"]
    v = s.violations[0]
    assert v["seq"] == 9 and v["resolution"] == "revert_files" and v["resolver"] == "human" and v["resolved_seq"] == 13
    assert s.usage_by_branch["main"] == {"input_tokens": 12000, "output_tokens": 900}
    # run_finished 的 totals 是最终权威
    assert thaw(s.usage) == {"total_tokens": 38100, "seconds": 1680, "costs": {"USD": 0.09}}
    assert s.last_decision["action"] == "stop" and s.last_decision["stop_reason"] == "rounds"


def thaw(x):
    return json.loads(json.dumps(to_plain(State(usage=x))["usage"]))


def test_replay_golden_log_midway():
    evs = fixture_events()
    s = fold(evs[:4], loop=CODING_LOOP)
    assert s.status == "running" and s.usage == {"input_tokens": 12000, "output_tokens": 900}
    s = fold(evs[:11], loop=CODING_LOOP)
    assert s.status == "paused" and s.pause["seq"] == 11 and s.pause["reason"] == "boundary_violation"
    assert [o["action"] for o in s.pause["options"]] == ["allow", "revert_files", "reject_round"]
    assert s.pause["answer"] is None
    s = fold(evs[:12], loop=CODING_LOOP)
    assert s.pause["answer"] == "revert_files" and s.pause["answer_seq"] == 12 and not s.pause["resolved"]
    s = fold(evs[:13], loop=CODING_LOOP)
    assert s.pause["resolved"]


@pytest.mark.parametrize("log", ["golden", "built"])
def test_reduce_is_idempotent(log):
    evs = fixture_events() if log == "golden" else numbered(coding_run(example("loop_coding.json")))
    s = State()
    for ev in evs:
        once = reduce(s, ev, loop=CODING_LOOP)
        assert reduce(once, ev, loop=CODING_LOOP) == once
        assert reduce(once, ev, loop=CODING_LOOP) is once
        s = once
    assert s.status == "finished"


def test_terminal_is_irreversible():
    evs = fixture_events()
    s = fold(evs, loop=CODING_LOOP)
    late = E.node_started(**C | {"run_id": "r1"}, node="engineer", attempt=3, input_digest="sha256:" + "0" * 64)
    with pytest.raises(TerminalError):
        reduce(s, {**late, "seq": 27}, loop=CODING_LOOP)
    # 重放已有的 run_finished 不算新事件
    assert reduce(s, evs[-1], loop=CODING_LOOP) is s


def test_outer_and_result_must_agree():
    evs = fixture_events()
    s = fold(evs[:5], loop=CODING_LOOP)
    bad = json.loads(json.dumps(evs[5]))
    bad["attempt"] = 2
    with pytest.raises(ReduceError):
        reduce(s, bad, loop=CODING_LOOP)
    bad = json.loads(json.dumps(evs[5]))
    bad["payload"]["result"]["node"] = "engineer"
    with pytest.raises(ReduceError):
        reduce(s, bad, loop=CODING_LOOP)


def _built():
    return numbered(coding_run(example("loop_coding.json")))


def test_built_run_state():
    s = fold(_built(), loop=CODING_LOOP)
    eng = s.node("engineer")
    assert eng["attempts"] == 2 and eng["status"] == "finished"
    # 第 1 次尝试：两次累计上报被 result.usage 覆盖为 400/40/0.5USD；第 2 次：50/2CNY
    assert thaw(eng["usage"]) == {"input_tokens": 450, "output_tokens": 40, "costs": {"USD": 0.5, "CNY": 2}}
    assert s.human[0]["action"] == "approve" and s.human[0]["pause_seq"] == 16
    assert thaw(s.usage) == {"input_tokens": 450, "output_tokens": 40}


def test_progress_usage_is_cumulative_not_additive():
    evs = _built()
    s = fold(evs[:5], loop=CODING_LOOP)
    assert s.node("engineer")["usage"] == {"input_tokens": 300, "output_tokens": 30}
    assert s.usage == {"input_tokens": 300, "output_tokens": 30}


@pytest.mark.parametrize("why,cut,mutate", [
    ("seq 跳号", 3, lambda e: e.update(seq=9)),
    ("别的 run 的事件", 3, lambda e: e.update(run_id="other")),
    ("未知事件类型", 3, lambda e: e.update(type="node_crashed")),
    ("回答不是当前暂停", 16, lambda e: e["payload"].update(pause_seq=3)),
    ("回答不在选项里", 16, lambda e: e["payload"].update(action="allow")),
    ("回答不带 pause_seq", 16, lambda e: e["payload"].pop("pause_seq")),
    ("解除不是当前暂停", 17, lambda e: e["payload"].update(pause_seq=5)),
    ("过期尝试的进度", 10, lambda e: e.update(type="node_progress", node="engineer", attempt=1,
                                       payload={"note": "x"})),
    ("重试号不连续", 8, lambda e: e["payload"].update(next_attempt=3)),
    ("重试后起错了尝试号", 9, lambda e: e.update(attempt=3)),
    ("未开始的轮次", 2, lambda e: e.update(round=2)),
])
def test_rejects_incompatible_events(why, cut, mutate):
    evs = _built()
    s = fold(evs[:cut], loop=CODING_LOOP)
    bad = json.loads(json.dumps(evs[cut]))
    mutate(bad)
    with pytest.raises(ReduceError):
        reduce(s, bad, loop=CODING_LOOP)


def test_first_event_must_be_run_started():
    with pytest.raises(ReduceError):
        reduce(State(), _built()[1] | {"seq": 1}, loop=CODING_LOOP)


def test_double_answer_rejected():
    evs = _built()
    s = fold(evs[:17], loop=CODING_LOOP)
    again = E.human_action(**C, after_seq=17, action="reject", by="feishu:bob", via="feishu", pause_seq=16)
    with pytest.raises(ReduceError):
        reduce(s, {**again, "seq": 18}, loop=CODING_LOOP)


def test_round_cannot_finish_while_paused():
    evs = _built()
    s = fold(evs[:16], loop=CODING_LOOP)
    fin = E.round_finished(**C, outcome="success", tree=OID["c"], accepted=True, accepted_by="builtin", commit=OID["d"])
    with pytest.raises(ReduceError):
        reduce(s, {**fin, "seq": 17}, loop=CODING_LOOP)


def test_finished_attempt_is_final():
    evs = _built()
    s = fold(evs[:8], loop=CODING_LOOP)
    again = E.node_finished(**C, result=result("tests", "check", output={"status": "pass", "findings": []}))
    with pytest.raises(ReduceError):
        reduce(s, {**again, "seq": 9}, loop=CODING_LOOP)


def test_human_resolution_needs_matching_answer():
    s = fold(fixture_events()[:11], loop=CODING_LOOP)
    bad = E.boundary_resolved(**C | {"run_id": "r1"}, violation_seq=9, resolver="human", resolution="allow",
                              reasons=["x"], pause_seq=11)
    with pytest.raises(ReduceError):
        reduce(s, {**bad, "seq": 12}, loop=CODING_LOOP)


def test_branches_and_frontier():
    evs = _built()[:3]
    c2 = C | {"branch": "b1"}
    evs += [E.branch_created(**c2, from_branch="main", commit=OID["d"]),
            E.round_started(**c2, base_commit=OID["d"], base_tree=OID["e"]),
            E.paused(**C, after_seq=5, reason="select_frontier", prompt="选哪条", frontier=["main", "b1"],
                     options=[{"key": "s", "label": "选", "action": "select"}]),
            E.human_action(**C, after_seq=6, action="select", by="demo-user", pause_seq=6, selection=["b1"]),
            E.resumed(**C, pause_seq=6),
            E.branch_pruned(**C)]
    s = fold(numbered(evs), loop=CODING_LOOP)
    assert s.frontier == ("b1",) and s.pruned == ("main",) and s.selection == ("b1",)
    with pytest.raises(ReduceError):
        reduce(s, {**E.branch_created(**c2, from_branch="main", commit=OID["e"]), "seq": 10}, loop=CODING_LOOP)


def test_state_is_immutable():
    s = fold(_built(), loop=CODING_LOOP)
    with pytest.raises(TypeError):
        s.nodes["main"]["engineer"]["status"] = "x"
    with pytest.raises(AttributeError):
        s.status = "running"


def test_result_needs_matching_node_started():
    evs = _built()
    s = fold(evs[:6], loop=CODING_LOOP)  # engineer 1 已开始已完成；tests 还没开始
    early = E.node_finished(**C, result=result("tests", "check", output={"status": "pass", "findings": []}))
    with pytest.raises(ReduceError, match="node_started"):
        reduce(s, {**early, "seq": 7}, loop=CODING_LOOP)
    s = fold(evs[:7], loop=CODING_LOOP)  # tests 1 已开始，登记的 input_digest 是 D0
    r = result("tests", "check", output={"status": "pass", "findings": []})
    r["input_digest"] = "sha256:" + "9" * 64
    with pytest.raises(ReduceError, match="输入"):
        reduce(s, {**E.node_finished(**C, result=r), "seq": 8}, loop=CODING_LOOP)


def test_golden_fixture_binds_results_to_started_inputs():
    s = fold(fixture_events(), loop=CODING_LOOP)
    tests = s.node("tests")
    assert tests["input_digest"] == tests["last_result"]["input_digest"]


def test_usage_merges_field_by_field():
    evs = _built()[:4]
    evs.append(E.node_progress(**C, node="engineer", attempt=1, usage={"input_tokens": 300, "seconds": 5}))
    s = fold(numbered(evs), loop=CODING_LOOP)
    # 后报没有 output_tokens，保留前报的 10
    assert thaw(s.node("engineer")["usage"]) == {"input_tokens": 300, "output_tokens": 10, "seconds": 5}
    fin = E.node_finished(**C, result=result("engineer", "agent", output={"summary": "", "changed_files": [],
                                                                          "session_id": "s"}, usage={"seconds": 9}))
    s = reduce(s, {**fin, "seq": 6}, loop=CODING_LOOP)
    assert thaw(s.usage) == {"input_tokens": 300, "output_tokens": 10, "seconds": 9}


def test_success_needs_a_successful_round():
    evs = _built()
    i = next(i for i, e in enumerate(evs) if e["type"] == "round_finished")
    failed = E.round_finished(**C, outcome="failure", tree=OID["c"], accepted=False, accepted_by="none")
    s = fold(evs[:i] + [{**failed, "seq": i + 1}], loop=CODING_LOOP)
    done = E.run_finished(**C, status="success", stop_reason="rounds", totals={"rounds": 1, "usage": {}})
    with pytest.raises(ReduceError, match="成功"):
        reduce(s, {**done, "seq": i + 2}, loop=CODING_LOOP)
    ok = E.run_finished(**C, status="failure", stop_reason="rounds", totals={"rounds": 1, "usage": {}})
    assert reduce(s, {**ok, "seq": i + 2}, loop=CODING_LOOP).result["status"] == "failure"


def test_human_resolution_order():
    """resolver=human 的 boundary_resolved：同一暂停内、human_action 之后、resumed 之前，不要求紧邻。"""
    evs = fixture_events()
    assert [e["type"] for e in evs[11:14]] == ["human_action", "boundary_resolved", "resumed"]
    s = fold(evs[:12], loop=CODING_LOOP)
    note = E.human_action(**C | {"run_id": "r1"}, after_seq=12, action="note", by="demo-user", note="等等")
    s2 = reduce(s, {**note, "seq": 13}, loop=CODING_LOOP)
    s3 = reduce(s2, {**evs[12], "seq": 14}, loop=CODING_LOOP)                       # 中间隔了一条 note，照样接受
    assert s3.violations[0]["resolution"] == "revert_files" and s3.pause["resolved"]
    with pytest.raises(ReduceError, match="resumed 之前"):
        reduce(s, {**evs[13], "seq": 13}, loop=CODING_LOOP)                         # 没裁决就解除：拒绝
    with pytest.raises(ReduceError, match="human_action 之后"):
        reduce(fold(evs[:11], loop=CODING_LOOP), {**evs[12], "seq": 12}, loop=CODING_LOOP)            # 人还没回答：拒绝


def test_after_seq_cannot_point_past_the_log():
    s = fold(_built()[:3], loop=CODING_LOOP)
    bad = E.human_action(**C, after_seq=9, action="stop", by="demo-user")
    with pytest.raises(ReduceError, match="after_seq"):
        reduce(s, {**bad, "seq": 4}, loop=CODING_LOOP)


def test_resolution_must_match_the_current_pause():
    """复审 2：main 和 b1 各有越界；main 暂停时，用 b1 的裁决解锁 main 的暂停被拒。"""
    d = "sha256:" + "3" * 64
    flagged = [{"rule": "write_paths", "path": "docs/x.md", "action": "flagged"}]
    c2 = C | {"branch": "b1"}
    evs = _built()[:3] + [
        E.branch_created(**c2, from_branch="main", commit=OID["d"]),                      # 4
        E.round_started(**c2, base_commit=OID["d"], base_tree=OID["e"]),                  # 5
        E.node_started(**c2, node="engineer", attempt=1, input_digest=D0),               # 6
        E.boundary_violation(**C, node="engineer", attempt=1, diff_digest=d, violations=flagged),   # 7 main
        E.boundary_violation(**c2, node="engineer", attempt=1, diff_digest=d, violations=flagged),  # 8 b1
        E.paused(**C, after_seq=8, reason="boundary_violation", prompt="main 越界",
                 options=[{"key": "1", "label": "放行", "action": "allow"}]),             # 9 main
    ]
    s = fold(numbered(evs), loop=CODING_LOOP)
    assert s.pause["violation_seq"] == 7 and s.pause["branch"] == "main"
    for branch, vseq in (("b1", 8), ("main", 8)):
        steal = E.boundary_resolved(**C | {"branch": branch}, violation_seq=vseq, resolver="policy",
                                    resolution="revert_files", reasons=["自动回滚"])
        with pytest.raises(ReduceError):
            reduce(s, {**steal, "seq": 10}, loop=CODING_LOOP)
    # 对应的裁决可以；之后才能解除
    ok = E.boundary_resolved(**C, violation_seq=7, resolver="policy", resolution="allow", reasons=["放行"], pause_seq=9)
    s = reduce(s, {**ok, "seq": 10}, loop=CODING_LOOP)
    assert s.pause["resolved"] and s.violations[0]["resolution"] == "allow" and s.violations[1]["resolution"] is None


def test_boundary_pause_needs_an_open_violation():
    bad = E.paused(**C, after_seq=3, reason="boundary_violation", prompt="x",
                   options=[{"key": "1", "label": "放行", "action": "allow"}])
    with pytest.raises(ReduceError, match="未裁决"):
        reduce(fold(_built()[:3], loop=CODING_LOOP), {**bad, "seq": 4}, loop=CODING_LOOP)


def test_skip_of_finished_node_needs_invalidation_basis():
    """审计 3：已完成的节点改判跳过，必须有祖先在它之后被安排重跑。"""
    loop = {"schema": "pulseloop.loop/2", "name": "t", "edges": [{"from": "f", "to": "x"}, {"from": "g", "to": "y"}],
            "nodes": {k: {"kind": "program", "timeout_seconds": 5, "params": {"argv": [k]}} for k in "fxgy"}}
    # T2 造数：重试的触发者要真的失败、目标是它的 retry.from。x 以 retry.when 判失败（仍是已完成的节点），y 退出码失败
    loop["nodes"]["x"]["retry"] = {"from": "f", "max": 1, "when": {"field": "ok", "equals": False}}
    loop["nodes"]["y"]["retry"] = {"from": "g", "max": 1}
    from tests.kernel.kernel_helpers import FAIL, Sim
    sim = Sim(loop).start()
    for n, out in zip("fxgy", ({}, {"ok": False}, {}, FAIL)):
        sim.run_node(n, 1, out)
    skip = E.node_skipped(**C | {"run_id": "r"}, node="x")
    with pytest.raises(ReduceError, match="作废"):
        reduce(sim.s, {**skip, "seq": sim.s.last_seq + 1}, loop=loop)
    # 非祖先 g 被重跑不算依据
    sim.add(E.retry_scheduled(**C | {"run_id": "r"}, node="g", attempt=1, trigger="y", remaining=0))
    with pytest.raises(ReduceError, match="作废"):
        reduce(sim.s, {**skip, "seq": sim.s.last_seq + 1}, loop=loop)
    sim.add(E.retry_scheduled(**C | {"run_id": "r"}, node="f", attempt=1, trigger="x", remaining=0))
    assert reduce(sim.s, {**skip, "seq": sim.s.last_seq + 1}, loop=loop).node("x")["status"] == "skipped"


def test_progress_records_session_id():
    s = fold(_built()[:3], loop=CODING_LOOP)
    ev = E.node_progress(**C, node="engineer", attempt=1, note="开了会话", session_id="sess-9")
    assert reduce(s, {**ev, "seq": 4}).node("engineer")["session_id"] == "sess-9"


def test_skip_without_loop_never_overrides_a_result():
    """复审 1：没给 loop 无法证明祖先关系，无关节点的重试不能把已失败的节点改判跳过。
    N1 起没给 loop 的 node_skipped 在 reduce 入口就被拒（与 node_started 同口径）。"""
    loop = {"schema": "pulseloop.loop/2", "name": "t", "edges": [],
            "nodes": {k: {"kind": "program", "timeout_seconds": 5, "params": {"argv": [k]}} for k in "xg"}}
    from tests.kernel.kernel_helpers import FAIL, INFRA, Sim
    sim = Sim(loop).start()
    sim.run_node("x", 1, FAIL)
    sim.run_node("g", 1, FAIL, error=INFRA)   # T2 造数：原地重跑要求触发者是基础设施失败
    sim.add(E.retry_scheduled(**C | {"run_id": "r"}, node="g", attempt=1, trigger="g", remaining=0))
    skip = {**E.node_skipped(**C | {"run_id": "r"}, node="x"), "seq": sim.s.last_seq + 1}
    with pytest.raises(ReduceError, match="没有 loop 定义，不能接受 node_skipped"):
        reduce(sim.s, skip)
    with pytest.raises(ReduceError, match="作废"):
        reduce(sim.s, skip, loop=loop)


# ---- 第三批 ----

def _round_done():
    from tests.kernel.kernel_helpers import Sim
    sim = Sim(example("loop_coding.json")).start()
    sim.finish_round("failure")
    return sim


def test_rule_evaluated_is_recorded_on_its_round():
    sim = _round_done()
    c = {**sim.c, "round": 1}
    sim.add(E.rule_evaluated(**c, after_seq=sim.s.last_seq, slot="decide", key="/iteration/decide", output={"decision": "continue"},
                             usage={"seconds": 2, "cost": 0.1, "currency": "USD"}))
    rules = sim.s.round_record(1, "main")["rules"]
    assert [(r["slot"], r["key"], r["output"]["decision"]) for r in rules] == [("decide", "/iteration/decide", "continue")]
    assert sim.s.usage == {"seconds": 2, "costs": {"USD": 0.1}}
    bad = E.rule_evaluated(**c | {"round": 7}, after_seq=0, slot="decide", key="/iteration/decide", output={"decision": "continue"})
    with pytest.raises(ReduceError):
        reduce(sim.s, {**bad, "seq": sim.s.last_seq + 1})


def test_decision_pause_needs_reason():
    sim = _round_done()
    c = {**sim.c, "round": 1}
    bare = E.make("decision", **c, payload={"action": "pause", "by": "builtin"})
    with pytest.raises(ReduceError, match="pause_reason"):
        reduce(sim.s, {**bare, "seq": sim.s.last_seq + 1})
    ok = E.decision(**c, action="pause", by="builtin", pause_reason="plan_review")
    assert reduce(sim.s, {**ok, "seq": sim.s.last_seq + 1}).last_decision["pause_reason"] == "plan_review"


def test_branch_records_created_commit():
    sim = _round_done()
    sim.add(E.branch_created(**sim.c | {"branch": "b1"}, round=1, from_branch="main", commit="d" * 40, from_round=1))
    assert sim.s.branches["main"]["created_commit"] == "a" * 40
    b1 = sim.s.branches["b1"]
    assert (b1["created_commit"], b1["from_branch"], b1["from_round"]) == ("d" * 40, "main", 1)


def test_progress_records_lines_and_bytes():
    s = fold(_built()[:3], loop=CODING_LOOP)
    ev = E.node_progress(**C, node="engineer", attempt=1, lines=10, bytes=300)
    ns = reduce(s, {**ev, "seq": 4}).node("engineer")
    assert (ns["lines"], ns["bytes"]) == (10, 300)


def test_run_finished_multi_currency_costs():
    from pulseloop.kernel.state import run_totals
    sim = _round_done()
    sim.s = replace_usage(sim.s, {"input_tokens": 5, "costs": {"CNY": 2.0, "USD": 0.5}})
    totals = run_totals(sim.s)
    assert totals["costs"] == {"CNY": 2.0, "USD": 0.5} and "cost" not in totals["usage"]
    c = {**sim.c, "round": 1}
    fin = E.run_finished(**c, status="failure", stop_reason="rounds", totals=totals)
    assert types.validate("event", {**fin, "seq": 99}) == []
    done = reduce(sim.s, {**fin, "seq": sim.s.last_seq + 1})
    assert thaw(done.usage) == {"input_tokens": 5, "costs": {"CNY": 2.0, "USD": 0.5}}
    # 单币种：usage 里带 cost/currency
    one = replace_usage(sim.s, {"costs": {"USD": 0.5}})
    assert run_totals(one)["usage"] == {"cost": 0.5, "currency": "USD"}
    # 多币种却在 usage 里填了 cost：拒绝
    bad = E.run_finished(**c, status="failure", stop_reason="rounds",
                         totals={"rounds": 1, "usage": {"cost": 0.5, "currency": "USD"}, "costs": {"CNY": 2.0, "USD": 0.5}})
    with pytest.raises(ReduceError, match="单币种"):
        reduce(sim.s, {**bad, "seq": sim.s.last_seq + 1})


def replace_usage(s, usage):
    from dataclasses import replace as dc_replace
    from pulseloop.kernel.state import freeze
    return dc_replace(s, usage=freeze(usage))


CODING_PASS = {"engineer": {"summary": "", "changed_files": [], "session_id": "s"},
               "tests": {"status": "pass", "findings": []}, "review": {"verdict": "pass", "reasons": []}}


def test_published_only_after_accepted_round_with_same_commit():
    from tests.kernel.kernel_helpers import Sim
    c = {**C, "run_id": "r"}
    sim = Sim(example("loop_coding.json")).start()
    pub = lambda commit: {**E.published(**c, to="main", commit=commit, previous="a" * 40), "seq": sim.s.last_seq + 1}  # noqa: E731
    with pytest.raises(ReduceError, match="不能发布"):          # 轮还没结束
        reduce(sim.s, pub("d" * 40))
    sim.drive(CODING_PASS)                                      # approve 由人批准通过
    sim.finish_round("success", accepted=True)                  # commit = d*40
    with pytest.raises(ReduceError, match="不能发布"):
        reduce(sim.s, pub("e" * 40))
    sim.add(pub("d" * 40))
    assert [(p["round"], p["to"], p["commit"]) for p in sim.s.published] == [(1, "main", "d" * 40)]
    again = {**E.published(**c, to="main", commit="d" * 40, previous="d" * 40), "seq": sim.s.last_seq + 1}
    with pytest.raises(ReduceError, match="已经发布过"):
        reduce(sim.s, again)
    assert reduce(sim.s, pub("d" * 40)) is sim.s                # 同一事件重放：幂等，不是新发布
    sim.start(round=2)
    sim.finish_round("failure")
    late = {**E.published(**c | {"round": 2}, to="main", commit="d" * 40, previous="b" * 40), "seq": sim.s.last_seq + 1}
    with pytest.raises(ReduceError, match="第 1 轮.*第 2 轮"):  # source 属于最近接纳的第 1 轮
        reduce(sim.s, late)


def test_open_violation_blocks_acceptance():
    from tests.kernel.kernel_helpers import Sim
    c = {**C, "run_id": "r"}
    sim = Sim(example("loop_coding.json")).start()
    sim.run_node("engineer", 1, {"summary": "", "changed_files": [], "session_id": "s"})
    sim.add(E.boundary_violation(**c, node="engineer", attempt=1, diff_digest="sha256:" + "3" * 64,
                                 violations=[{"rule": "forbid_paths", "path": ".agent/x", "action": "reverted"}]))
    vseq = sim.s.last_seq
    assert sim.s.open_violations("main") == (vseq,)
    accept = {**E.round_finished(**c, outcome="success", tree="c" * 40, accepted=True, accepted_by="builtin",
                                 commit="d" * 40), "seq": vseq + 1}
    with pytest.raises(ReduceError, match="未裁决的越界"):
        reduce(sim.s, accept)
    reject = {**E.round_finished(**c, outcome="success", tree="c" * 40, accepted=False, accepted_by="none"), "seq": vseq + 1}
    assert reduce(sim.s, reject).round_record(1, "main")["finished"]
    sim.add(E.boundary_resolved(**c, violation_seq=vseq, resolver="policy", resolution="revert_files",
                                reasons=["硬禁区自动回滚"], reverted=[".agent/x"]))
    assert sim.s.open_violations("main") == ()
    assert reduce(sim.s, {**accept, "seq": sim.s.last_seq + 1}).round_record(1, "main")["accepted"]


def _gate_bypass_loop(require_human=True):
    """显式终点经过 human gate，但普通成功叶节点 x 可绕过；静态与动态门禁都要拒绝。"""
    p = {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["a"]}}
    loop = {"schema": "pulseloop.loop/2", "name": "t", "publish": {"to": "main", "require_human": require_human},
            "nodes": {"a": p, "g": {"kind": "gate", "params": {"mode": "human"}},
                      "s": {"kind": "notify", "params": {"message": "发"}, "ends": "success"},
                      "x": {"kind": "notify", "params": {"message": "旁路"}}},
            "edges": [{"from": "a", "to": "g", "when": {"field": "ok", "equals": True}}, {"from": "g", "to": "s"},
                      {"from": "a", "to": "x", "when": {"else": True}}]}
    return loop


def test_publish_needs_a_human_pass_in_that_round():
    """审计 1：静态门禁之外的动态门禁。human gate 被条件跳过、普通终点 success 的轮，到 published 被挡住。"""
    from tests.kernel.kernel_helpers import Sim
    from pulseloop.kernel import graph
    loop = _gate_bypass_loop()
    assert [e["code"] for e in graph.check(loop)] == ["MISSING_GATE"]  # 静态门禁也挡住隐式成功路径
    sim = Sim(loop, run_id="r").start()
    assert sim.drive({"a": {"ok": False}, "x": {"delivered": True, "channel": "stdout"}}).round_outcome == "success"
    assert ("skip", "g") in sim.trace
    sim.finish_round("success", accepted=True)
    c = {**C, "run_id": "r"}
    pub = {**E.published(**c, to="main", commit="d" * 40, previous="a" * 40), "seq": sim.s.last_seq + 1}
    with pytest.raises(ReduceError, match="人批准"):
        reduce(sim.s, pub, loop=loop)
    with pytest.raises(ReduceError, match="没有 loop"):
        reduce(sim.s, pub)
    loose = _gate_bypass_loop(require_human=False)
    assert reduce(sim.s, pub, loop=loose).published[0]["commit"] == "d" * 40
    # 走 gate 且人批准的轮可以发布
    sim = Sim(loop, run_id="r").start()
    sim.drive({"a": {"ok": True}, "s": {"delivered": True, "channel": "stdout"}})
    sim.finish_round("success", accepted=True)
    assert [h["node"] for h in sim.s.round_record(1, "main")["human_passes"]] == ["g"]
    assert reduce(sim.s, {**pub, "seq": sim.s.last_seq + 1}, loop=loop).published


def test_published_round_must_be_the_published_round():
    """审计 3：事件轮号必须等于被发布的那轮。"""
    from tests.kernel.kernel_helpers import Sim
    sim = Sim(example("loop_coding.json")).start()
    sim.drive(CODING_PASS)
    sim.finish_round("success", accepted=True)
    wrong = {**E.published(**C | {"run_id": "r", "round": 2}, to="main", commit="d" * 40, previous="a" * 40),
             "seq": sim.s.last_seq + 1}
    with pytest.raises(ReduceError, match="第 1 轮.*第 2 轮"):
        reduce(sim.s, wrong, loop=sim.loop)


def test_rule_evaluated_after_seq_separates_identical_runs():
    """审计 4：同一程序两次相同返回因 after_seq 不同都记录、费用都入账；同一次重放仍幂等；after_seq 不能超过日志末尾。"""
    sim = _round_done()
    c = {**sim.c, "round": 1}
    args = dict(slot="decide", key="/iteration/decide", output={"decision": "continue"},
                usage={"cost": 0.1, "currency": "USD"})
    first = E.rule_evaluated(**c, after_seq=sim.s.last_seq, **args)
    sim.add(first)
    second = E.rule_evaluated(**c, after_seq=sim.s.last_seq, **args)
    assert first["id"] != second["id"]
    sim.add(second)
    assert len(sim.s.round_record(1, "main")["rules"]) == 2 and sim.s.usage["costs"]["USD"] == pytest.approx(0.2)
    assert reduce(sim.s, {**second, "seq": 99}) is sim.s
    ahead = E.rule_evaluated(**c, after_seq=sim.s.last_seq + 5, **args)
    with pytest.raises(ReduceError, match="after_seq"):
        reduce(sim.s, {**ahead, "seq": sim.s.last_seq + 1})


def test_round_candidate_recorded_until_round_finishes():
    """候选树记到轮记录；同轮重复以后者为准；轮结束后不再接受。"""
    from tests.kernel.kernel_helpers import Sim
    sim = Sim(example("loop_coding.json")).start()
    c = {**sim.c, "round": 1}
    sim.add(E.round_candidate(**c, tree="c" * 40, changed_files=["src/a.py"]))
    sim.add(E.round_candidate(**c, tree="e" * 40, changed_files=["src/a.py", "src/b.py"]))
    rec = sim.s.round_record(1, "main")
    assert rec["candidate_tree"] == "e" * 40 and rec["candidate_files"] == ("src/a.py", "src/b.py")
    sim.finish_round("failure")
    late = E.round_candidate(**c, tree="f" * 40)
    with pytest.raises(ReduceError, match="不在进行中"):
        reduce(sim.s, {**late, "seq": sim.s.last_seq + 1})


def test_invalidated_rules_are_visible_on_the_round():
    """rule_evaluated.invalidated 记进 rules 项，轮记录的 invalidated_rules 直接列出作废判定的 seq。"""
    sim = _round_done()
    c = {**sim.c, "round": 1}
    args = dict(slot="accept", key="/iteration/accept", output={"accept": True})
    sim.add(E.rule_evaluated(**c, after_seq=sim.s.last_seq, invalidated=True, **args))
    bad_seq = sim.s.last_seq
    sim.add(E.rule_evaluated(**c, after_seq=sim.s.last_seq, **args))
    rec = sim.s.round_record(1, "main")
    assert [r["invalidated"] for r in rec["rules"]] == [True, False]
    assert rec["invalidated_rules"] == (bad_seq,)


@pytest.mark.parametrize("ambiguous", [False, True])
def test_select_replay_rejects_unresolvable_digest(ambiguous):
    branch = "long_frontier_branch"
    reference = E.digest(branch if ambiguous else "missing_frontier_branch")
    frontier = ["main", branch]
    if ambiguous:
        # The token is both an exact name and the digest of another frontier name.
        frontier.append(reference)
    events = _built()[:3]
    events.extend(E.branch_created(**(C | {"branch": name}), from_branch="main", commit=OID["d"])
                  for name in frontier[1:])
    events.append(E.paused(**C, after_seq=len(events), reason="select_frontier", prompt="选哪条",
                           frontier=frontier, options=[{"key": "s", "label": "选", "action": "select"}]))
    state = fold(numbered(events), loop=CODING_LOOP)
    answer = E.human_action(**C, after_seq=state.last_seq, pause_seq=state.last_seq,
                            action="select", by="human", selection=[reference])
    message = "无法在前沿中唯一匹配" if ambiguous else "选的支线不在前沿里"
    with pytest.raises(ReduceError, match=message):
        reduce(state, {**answer, "seq": state.last_seq + 1}, loop=CODING_LOOP)

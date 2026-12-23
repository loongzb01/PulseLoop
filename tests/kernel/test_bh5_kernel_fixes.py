"""离线回归测试：P0-9、P1-1/2/3 与内核高价值 P2 缺陷修复。"""
from __future__ import annotations

import copy
import json

import pytest

from pulseloop.kernel import driver, events as E, executors, graph, ledger, scheduler, state, store, types
from pulseloop.kernel.state import ReduceError, reduce
from tests.kernel.kernel_helpers import AGENT_OK, D0, FAIL, INFRA, OID, Sim, result

pytestmark = pytest.mark.fast_contract


def _prog(**extra):
    return {"kind": "program", "timeout_seconds": 30, "params": {"argv": ["true"]}, **extra}


def _check(**extra):
    return {"kind": "check", "params": {"provider": "tests"}, **extra}


def _gate(mode="all_pass", **extra):
    params = {"mode": mode}
    if "params" in extra:
        params = {**params, **extra.pop("params")}
    return {"kind": "gate", "params": params, **extra}


def _loop(nodes, edges=None, **extra):
    return {"schema": "pulseloop.loop/2", "name": "bh5_kernel", "nodes": nodes, "edges": edges or [], **extra}


# ---- [P0-9] override seq 校验 ----

def test_p0_9_stale_human_gate_override_cannot_bypass_after_ancestor_retry():
    """祖先重跑后，旧批准虽然 attempt 仍匹配（gate 尚未开始 attempts=0），但 seq <= retry_seq 必须失效。"""
    loop = _loop(
        {
            "a": _prog(),
            "g": _gate("human", params={"prompt": "批准发布？"}),
            "b": _check(retry={"from": "a", "max": 1}),
        },
        [{"from": "a", "to": "g"}, {"from": "a", "to": "b"}],
    )
    sim = Sim(loop).start()
    c = {**sim.c, "round": 1}
    sim.run_node("a", 1, {})
    # 模拟 g 在 attempt=1 暂停并获人批准（seq=p_ans），但尚未 node_started；随后并行分支 b 失败触发 a 重试
    p_seq = sim.add(E.paused(**c, after_seq=sim.s.last_seq, reason="action_permission",
                             prompt="批准发布？", options=list(scheduler.HUMAN_OPTIONS), node="g", attempt=1))
    ans_seq = sim.add(E.human_action(**c, after_seq=p_seq, action="approve", by="alice", pause_seq=p_seq))
    sim.add(E.resumed(**c, pause_seq=p_seq))
    # b 失败并排 a 的重试（retry_seq > ans_seq）
    sim.run_node("b", 1, {"status": "fail", "findings": []})
    retry_seq = sim.add(E.retry_scheduled(**c, node="a", attempt=1, trigger="b", remaining=0))
    assert retry_seq > ans_seq
    # a 重跑第 2 次完成
    sim.run_node("a", 2, {})
    # g 仍是 attempts=0 / next_attempt=1，但旧 override 已失效，不能自动放行
    assert scheduler.gate_output(loop, sim.s, "g") is None
    p = scheduler.plan(loop, sim.s)
    assert p.pause is not None and p.pause.node == "g" and p.pause.attempt == 1
    assert not any(r.node == "g" for r in p.ready)
    # 重新暂停并获得新批准（seq > retry_seq）后才能放行
    p2_seq = sim.add(driver.pause_event(p.pause, run_id=sim.c["run_id"], ts=sim.c["ts"],
                                        round=1, after_seq=sim.s.last_seq))
    sim.add(E.human_action(**c, after_seq=p2_seq, action="approve", by="bob", pause_seq=p2_seq))
    sim.add(E.resumed(**c, pause_seq=p2_seq))
    out = scheduler.gate_output(loop, sim.s, "g")
    assert out == {"verdict": "pass", "by": "human", "decided_by": "bob"}


def test_p0_9_stale_judge_override_ignored_after_ancestor_retry():
    """judge 的 needs_human 回答在祖先重试后（seq <= invalidated_at）不再改写输出。"""
    loop = _loop(
        {
            "a": _prog(),
            "j": {"kind": "judge", "params": {"prompt": "审"}, "retry": {"from": "a", "max": 1}},
        },
        [{"from": "a", "to": "j"}],
    )
    sim = Sim(loop).start()
    sim.run_node("a", 1, {})
    sim.run_node("j", 1, {"verdict": "needs_human", "reasons": ["不确定"]})
    sim.step({}, answer="reject")
    # 触发对 a 的重试，a.retry_seq 晚于 j.override.seq
    sim.add(E.retry_scheduled(**sim.c, round=1, node="a", attempt=1, trigger="j", remaining=0))
    v = scheduler._View(loop, sim.s, "main")
    assert v.override("j", 1) is None


# ---- [P1-2] graph.py remote_ref ----

def test_graph_agent_fixed_output_allows_remote_ref_fields():
    """agent 固定输出补齐 remote_ref 及其嵌套字段，非法子字段仍报 BAD_FIELD。"""
    loop = _loop(
        {
            "a": {"kind": "agent", "params": {"task": "做改动"}},
            "b": {
                "kind": "agent",
                "params": {
                    "task": "{{inputs.a.remote_ref.origin}} {{inputs.a.remote_ref.branch}} "
                            "{{inputs.a.remote_ref.base_sha}} {{inputs.a.remote_ref.commit_sha}}"
                },
            },
        },
        [{"from": "a", "to": "b"}],
    )
    assert graph.check(loop) == []

    bad = copy.deepcopy(loop)
    bad["nodes"]["b"]["params"]["task"] = "{{inputs.a.remote_ref.nonexistent}}"
    errs = graph.check(bad)
    assert [e["code"] for e in errs] == ["BAD_FIELD"]


# ---- [P1-1] scheduler.py 跨模块归因 ----

def test_cross_module_attribution_only_applies_to_check_with_strict_bool_and_safe_files():
    """非 check 节点、非真 bool stop_retry 不触发停止重试；非法 out_of_scope_files 不抛 TypeError。"""
    # 1. program 节点带 data.attribution 不应阻断重试
    prog_loop = _loop(
        {"a": _prog(), "p": _prog(retry={"from": "a", "max": 1, "when": {"field": "ok", "equals": False}})},
        [{"from": "a", "to": "p"}],
    )
    sim = Sim(prog_loop).start()
    sim.run_node("a", 1, {})
    sim.run_node("p", 1, {"ok": False, "data": {"attribution": {"scope": "out_of_scope", "stop_retry": True}}})
    p = scheduler.plan(prog_loop, sim.s)
    assert len(p.retry) == 1 and p.retry[0].target == "a"

    # 2. check 节点 stop_retry="false" 不应判真
    chk_loop = _loop(
        {"a": _prog(), "c": _check(retry={"from": "a", "max": 1})},
        [{"from": "a", "to": "c"}],
    )
    for falsy_or_non_bool in ("false", "true", 1, 0, None):
        sim = Sim(chk_loop).start()
        sim.run_node("a", 1, {})
        sim.run_node("c", 1, {"status": "fail", "findings": [],
                              "data": {"attribution": {"scope": "out_of_scope", "stop_retry": falsy_or_non_bool}}})
        p = scheduler.plan(chk_loop, sim.s)
        assert len(p.retry) == 1, f"stop_retry={falsy_or_non_bool!r} should not block retry"

    # 3. check 节点 stop_retry=True 且 out_of_scope_files 为 null / 非字符串列表时不抛 TypeError
    for bad_files in (None, 123, "foo.py", [1, None], ["a.py", 2]):
        sim = Sim(chk_loop).start()
        sim.run_node("a", 1, {})
        sim.run_node("c", 1, {"status": "fail", "findings": [],
                              "data": {"attribution": {"scope": "out_of_scope", "stop_retry": True,
                                                       "out_of_scope_files": bad_files}}})
        p = scheduler.plan(chk_loop, sim.s)
        assert not p.retry and p.round_outcome == "failure"
        assert any("范围外模块" in r for r in p.reasons)

    # 4. 合法字符串列表正常拼接
    sim = Sim(chk_loop).start()
    sim.run_node("a", 1, {})
    sim.run_node("c", 1, {"status": "fail", "findings": [],
                          "data": {"attribution": {"scope": "out_of_scope", "stop_retry": True,
                                                   "out_of_scope_files": ["pkg/x.py", "pkg/y.py"]}}})
    p = scheduler.plan(chk_loop, sim.s)
    assert not p.retry and any("pkg/x.py、pkg/y.py" in r for r in p.reasons)


# ---- [P1-3] all_pass 遇到经 on_failure 进入的无判决失败上游 ----

@pytest.mark.parametrize("up_node", [_check(infra_retries=0), _prog(infra_retries=0)])
def test_all_pass_gate_fails_on_verdictless_failed_upstream_via_on_failure(up_node):
    """经 on_failure 进入 all_pass gate 的失败上游（无输出 / [None]）必须判 fail，不能自动 pass。"""
    loop = _loop(
        {"u": up_node, "g": _gate("all_pass")},
        [{"from": "u", "to": "g", "when": {"on_failure": True}}],
    )
    sim = Sim(loop).start()
    sim.run_node("u", 1, FAIL)
    out = scheduler.gate_output(loop, sim.s, "g")
    assert out == {"verdict": "fail", "by": "auto"}


# ---- [NEW-P1] join=any 依据目标当前有效状态处理重试 ----

def test_join_any_does_not_retry_stale_target_or_burn_quota():
    """祖先重跑使 retry.from 作废为 pending 时，join=any 另一侧失败不得把旧尝试当可重试目标扣配额。"""
    loop = _loop(
        {
            "root": _prog(),
            "left": _prog(),
            "right": _prog(),
            "j": _check(join="any", retry={"from": "left", "max": 2}),
            "v": _check(retry={"from": "root", "max": 1}),
        },
        [
            {"from": "root", "to": "left"},
            {"from": "root", "to": "right"},
            {"from": "left", "to": "j"},
            {"from": "right", "to": "j"},
            {"from": "j", "to": "v"},
        ],
    )
    sim = Sim(loop).start()
    sim.run_node("root", 1, {})
    sim.run_node("left", 1, {})
    sim.run_node("right", 1, {})
    sim.run_node("j", 1, {"status": "pass", "findings": []})
    sim.run_node("v", 1, {"status": "fail", "findings": []})
    # v 触发 root 重试 -> left/right/j 全部作废（pending），但 left.attempts 仍是 1
    sim.add(E.retry_scheduled(**sim.c, round=1, node="root", attempt=1, trigger="v", remaining=0))
    sim.run_node("root", 2, {})
    # right 先跑完，j 通过 join=any 先跑并失败，此时 left 还是 pending（stale）
    sim.run_node("right", 2, {})
    sim.run_node("j", 2, {"status": "fail", "findings": []})
    p = scheduler.plan(loop, sim.s)
    assert not p.retry, f"不得对已作废的 pending 目标提前排重试：{p}"
    assert any(r.node == "left" and r.attempt == 2 for r in p.ready)
    assert sim.s.node("j")["retries"] == 0


# ---- [NEW-P1] 并行失败消除被祖先覆盖的后代基础设施重试 ----

def test_parallel_ancestor_business_retry_subsumes_descendant_infra_retry():
    """并行失败同时触发祖先业务重试与后代基础设施重试时，只保留祖先重试，不白扣后代 infra_retries。"""
    loop = _loop(
        {
            "a": _prog(),
            "b": _prog(infra_retries=1),
            "c": _check(retry={"from": "a", "max": 1}),
        },
        [{"from": "a", "to": "b"}, {"from": "a", "to": "c"}],
    )
    sim = Sim(loop).start()
    sim.run_node("a", 1, {})
    sim.run_node("b", 1, FAIL, error=INFRA)
    sim.run_node("c", 1, {"status": "fail", "findings": []})
    p = scheduler.plan(loop, sim.s)
    assert len(p.retry) == 1
    assert p.retry[0].target == "a" and p.retry[0].trigger == "c" and not p.retry[0].infrastructure
    assert sim.s.node("b").get("infra_retries", 0) == 0


# ---- [NEW-P1] 重复 node_skipped 不再导致调度永久空转 ----

def test_repeated_node_skipped_after_ancestor_retry_does_not_spin():
    """同一轮祖先重试后下游节点再次不满足入边条件时，不会因 node_skipped 去重而永久空转。"""
    loop = _loop(
        {
            "a": _prog(),
            "b": _prog(),
            "c": _check(retry={"from": "a", "max": 2}),
        },
        [
            {"from": "a", "to": "b", "when": {"field": "go", "equals": True}},
            {"from": "a", "to": "c", "when": {"field": "go", "equals": False}},
        ],
    )
    # 场景 1：首次跳过 b -> c 失败重跑 a -> a 仍不走 b -> 正常推进不空转
    sim = Sim(loop).start()
    res = sim.drive({
        "a": [{"go": False}, {"go": False}],
        "c": [{"status": "fail", "findings": []}, {"status": "pass", "findings": []}],
    }, limit=20)
    assert res.round_outcome == "success"

    # 场景 2：首次跳过 b(attempt=1) -> 重跑走 b(attempt=1) -> 再重跑不走 b -> 不因 seen 中已有 attempt=1 而空转
    loop2 = _loop(
        {
            "a": _prog(),
            "b": _prog(),
            "c": _check(retry={"from": "a", "max": 2}),
        },
        [
            {"from": "a", "to": "b", "when": {"field": "go", "equals": True}},
            {"from": "a", "to": "c"},
        ],
    )
    sim2 = Sim(loop2).start()
    res2 = sim2.drive({
        "a": [{"go": False}, {"go": True}, {"go": False}],
        "b": {},
        "c": [
            {"status": "fail", "findings": []},
            {"status": "fail", "findings": []},
            {"status": "pass", "findings": []},
        ],
    }, limit=30)
    assert res2.round_outcome == "success"
    assert sim2.s.node("b")["attempts"] == 1


# ---- driver.py / scheduler.py 整值浮点归一与非字符串 gate prompt ----

def test_driver_normalizes_integral_floats_and_non_string_gate_prompt():
    """select.top、prune.stall、token 整值浮点归一为 int；整段模板生成的非字符串 gate prompt 规范转 JSON。"""
    loop = _loop(
        {"p": _prog()},
        iteration={
            "max_rounds": 5,
            "metrics": [{"name": "score", "from": "p.score"}],
            "select": {"top": 2.0},
            "prune": {"stall": 2.0},
        },
        boundary={"budget": {"tokens": 100}},
    )
    sim = Sim(loop).start()
    c1 = {**sim.c, "round": 1}
    sim.add(E.node_started(**c1, node="p", attempt=1, input_digest=D0))
    sim.add(E.node_finished(**c1, result=result("p", "program", attempt=1, output={"score": 1.0},
                                                usage={"total_tokens": 100.0})))
    sim.finish_round("success", accepted=True, metrics={"score": 1.0})
    sim.start(round=2)
    sim.run_node("p", 1, {"score": 1.0})
    sim.finish_round("success", accepted=False, metrics={"score": 1.0})
    sim.start(round=3)
    sim.run_node("p", 1, {"score": 1.0})
    sim.finish_round("success", accepted=False, metrics={"score": 1.0})

    assert driver.select_frontier(loop, sim.s) == ["main"]
    assert driver.prune(loop, sim.s) == ["main"]
    assert driver.stalled(loop, sim.s, "main", 2.0) is True
    toks = driver._tokens(sim.s)
    assert type(toks) is int and toks == 100
    assert driver.budget_exceeded(loop, sim.s) == "tokens"

    # gate prompt 整段模板返回对象/数字时，自动规范转为 JSON 文本且过 event schema
    gloop = _loop(
        {"g": _gate("human", params={"prompt": "{{vars.payload}}"})},
        vars={"payload": {"required": True}},
    )
    gsim = Sim(gloop).start(vars={"payload": {"k": 1, "ok": True}})
    plan = scheduler.plan(gloop, gsim.s)
    assert plan.pause is not None
    assert plan.pause.prompt == '{"k":1,"ok":true}'
    ev = driver.pause_event(plan.pause, run_id=gsim.c["run_id"], ts=gsim.c["ts"],
                            round=1, after_seq=gsim.s.last_seq)
    ev["seq"] = gsim.s.last_seq + 1
    assert types.validate("event", ev) == []
    # 直接传入非字符串 PauseRequest 给 pause_event 同样安全转换
    raw_req = scheduler.PauseRequest("action_permission", {"n": 42}, scheduler.HUMAN_OPTIONS, "g", 1, "main")
    ev2 = driver.pause_event(raw_req, run_id=gsim.c["run_id"], ts=gsim.c["ts"],
                             round=1, after_seq=gsim.s.last_seq)
    assert ev2["payload"]["prompt"] == '{"n":42}'


# ---- state.py 账本键归一与非金额用量有限性 ----

def test_state_normalizes_ledger_key_and_rejects_non_finite_usage():
    """round/attempt 的 1 与 1.0 共享同一账本键不重复计费；累计 seconds 溢出 Infinity 被拒绝。"""
    loop = _loop({"a": _prog(), "b": _prog()})
    sim = Sim(loop).start()
    c = {**sim.c, "round": 1}
    sim.add(E.node_started(**c, node="a", attempt=1, input_digest=D0))
    sim.add(E.node_progress(**c, node="a", attempt=1, usage={"input_tokens": 10, "cost": 0.5, "currency": "USD"}))
    # 构造 round=1.0, attempt=1.0 的 node_finished（JSON 合法整数写法）
    fin = E.node_finished(**{**sim.c, "round": 1.0},
                          result=result("a", "program", attempt=1.0, output={},
                                        usage={"input_tokens": 10, "cost": 0.5, "currency": "USD"}))
    sim.s = reduce(sim.s, {**fin, "seq": sim.s.last_seq + 1}, loop=loop)
    assert list(sim.s.ledger["main"].keys()) == ["1/a/1"]
    assert sim.s.usage["input_tokens"] == 10
    assert sim.s.usage["costs"]["USD"] == 0.5

    # 非金额用量 seconds 累计溢出 Infinity 必须抛 ReduceError
    with pytest.raises(ReduceError, match="seconds"):
        state.sum_usage([{"seconds": 1e308}, {"seconds": 1e308}])
    sim2 = Sim(loop).start()
    sim2.add(E.node_started(**c, node="a", attempt=1, input_digest=D0))
    sim2.add(E.node_finished(**c, result=result("a", "program", attempt=1, output={}, usage={"seconds": 1e308})))
    sim2.add(E.node_started(**c, node="b", attempt=1, input_digest=D0))
    overflow_ev = E.node_finished(**c, result=result("b", "program", attempt=1, output={}, usage={"seconds": 1e308}))
    with pytest.raises(ReduceError, match="seconds"):
        reduce(sim2.s, {**overflow_ev, "seq": sim2.s.last_seq + 1}, loop=loop)


# ---- ledger.py & executors.py 拒绝 used_pct=10**400 ----

def test_ledger_parse_and_fold_reject_huge_non_finite_used_pct():
    """used_pct=10**400 等超出有限浮点的整数在 ledger.parse / check_entry / executors.fold 均被拒绝。"""
    entry = {
        "schema": ledger.SCHEMA,
        "kind": "snapshot",
        "at": "2026-10-09T10:00:00Z",
        "subscription": "cc",
        "source": "usage_probe",
        "windows": [{"window": "5h", "used_pct": 10**400}],
    }
    assert ledger.check_entry(entry)
    parsed = ledger.parse((json.dumps(entry) + "\n").encode("utf-8"))
    assert parsed.entries == []
    assert len(parsed.problems) == 1 and parsed.problems[0]["kind"] == "invalid"
    with pytest.raises(executors.ExecutorsError, match="有限数"):
        executors.fold([entry])


# ---- store.py EventReader 返回独立副本 ----

def test_event_reader_returns_independent_copies(tmp_path):
    """调用方修改 EventReader.read() / events() 返回的对象不会污染内部事件缓存。"""
    loop = _loop({"a": _prog()})
    sim = Sim(loop).start(vars={"nested": [{"k": "v"}]})
    with store.Store.create(tmp_path, loop, sim.c["run_id"]) as st:
        for ev in sim.events:
            st.append(ev)
        path = st.events_path

    reader = store.EventReader(path)
    batch, reset = reader.read()
    assert reset is True and len(batch) == len(sim.events)
    batch[0]["payload"]["vars"]["nested"][0]["k"] = "mutated_read"
    batch[0]["injected"] = True

    all_events = reader.events()
    assert all_events[0]["payload"]["vars"]["nested"][0]["k"] == "v"
    assert "injected" not in all_events[0]

    all_events[0]["payload"]["vars"]["nested"][0]["k"] = "mutated_events"
    assert reader.events()[0]["payload"]["vars"]["nested"][0]["k"] == "v"

"""八项内核修复的直接反例：Sim 驱动真实 reducer/scheduler，Store 验证落盘边界。"""
import json

import pytest

from tests.kernel.kernel_helpers import D0, E, FAIL, OID, Sim, result
from pulseloop.kernel import graph, scheduler, store as store_module, template, types
from pulseloop.kernel.state import ReduceError, reduce
from pulseloop.kernel.store import Store, StoreError

pytestmark = pytest.mark.fast_contract


def program(**extra):
    return {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["x"]}, **extra}


def edge(a, b, when=None):
    return {"from": a, "to": b, **({"when": when} if when else {})}


def loop(nodes=None, edges=None, **extra):
    return {"schema": "pulseloop.loop/2", "name": "fixes", "nodes": nodes or {"a": program()},
            "edges": edges or [], **extra}


def persist(tmp_path, sim):
    st = Store.create(tmp_path, sim.loop, sim.c["run_id"])
    for ev in sim.events:
        st.append(ev)
    assert st.state == sim.s
    return st


def rejected_before_write(sim, st, ev, match):
    before, raw = sim.s, st.events_path.read_bytes()
    assert types.validate("event", {**ev, "seq": before.last_seq + 1}) == []
    with pytest.raises(ReduceError, match=match):
        sim.add(ev)
    with pytest.raises(ReduceError, match=match):
        st.append(ev)
    assert sim.s is before and st.state == before
    assert st.events_path.read_bytes() == raw and not st.broken
    assert st.replay() == before


@pytest.mark.parametrize("etype", ["node_started", "node_finished", "node_failed"])
def test_node_events_require_defined_node_before_write(tmp_path, etype):
    sim = Sim(loop()).start()
    c = {**sim.c, "round": 1}
    if etype == "node_started":
        ev = E.node_started(**c, node="ghost", attempt=1, input_digest=D0)
    else:
        ev = getattr(E, etype)(**c, result=result("ghost", "program",
                                                status="failed" if etype == "node_failed" else "ok"))
    with persist(tmp_path, sim) as st:
        rejected_before_write(sim, st, ev, "不存在")


@pytest.mark.parametrize("etype", ["node_finished", "node_failed"])
def test_result_kind_cannot_impersonate_gate_before_write(tmp_path, etype):
    sim = Sim(loop()).start()
    c = {**sim.c, "round": 1}
    sim.add(E.node_started(**c, node="a", attempt=1, input_digest=D0))
    ev = getattr(E, etype)(**c, result=result("a", "gate", output={"verdict": "pass", "by": "human", "decided_by": "tester"},
                                            status="failed" if etype == "node_failed" else "ok"))
    with persist(tmp_path, sim) as st:
        rejected_before_write(sim, st, ev, "kind")
    assert sim.s.round_record(1, "main")["human_passes"] == ()


@pytest.mark.parametrize("etype", ["node_started", "node_finished", "node_failed"])
def test_node_lifecycle_requires_loop(etype):
    sim = Sim(loop()).start()
    c = {**sim.c, "round": 1}
    start = E.node_started(**c, node="a", attempt=1, input_digest=D0)
    if etype == "node_started":
        ev = start
    else:
        sim.add(start)
        ev = getattr(E, etype)(**c, result=result("a", "program",
                                                status="failed" if etype == "node_failed" else "ok"))
    with pytest.raises(ReduceError, match="没有 loop"):
        reduce(sim.s, {**ev, "seq": sim.s.last_seq + 1})
    sim.add(ev)
    assert reduce(sim.s, ev, loop=sim.loop) is sim.s
    with pytest.raises(ReduceError, match="没有 loop"):
        reduce(sim.s, ev)  # 已见 id 也不能让无定义的调用绕过要求


@pytest.mark.parametrize("violation", ["accepted_failure", "overwrite_running", "retry_running", "finish_running"])
def test_lifecycle_guards_reject_before_write(tmp_path, violation):
    sim = Sim(loop()).start()
    c = {**sim.c, "round": 1}
    if violation != "accepted_failure":
        sim.add(E.node_started(**c, node="a", attempt=1, input_digest=D0))
    if violation == "overwrite_running":
        ev = E.node_started(**c, node="a", attempt=2, input_digest=D0)
    elif violation == "retry_running":
        ev = E.retry_scheduled(**c, node="a", attempt=1, trigger="a", remaining=0)
    else:
        ev = E.round_finished(**c, outcome="failure", accepted=True, accepted_by="builtin",
                              tree=OID["c"], commit=OID["d"]) if violation == "accepted_failure" else E.round_finished(
                                  **c, outcome="success", accepted=False, accepted_by="none", tree=OID["c"])
    with persist(tmp_path, sim) as st:
        if violation == "accepted_failure":
            # A-16（2026-11-17 contracts-fix6）起 schema 先拒这个形状；reducer 的守卫仍在，直接 reduce 照样拒
            before, raw = sim.s, st.events_path.read_bytes()
            assert types.validate("event", {**ev, "seq": before.last_seq + 1}) != []
            with pytest.raises(ReduceError, match="失败.*接纳"):
                sim.add(ev)
            with pytest.raises(StoreError, match="不合 schema"):
                st.append(ev)
            assert sim.s is before and st.state == before
            assert st.events_path.read_bytes() == raw and not st.broken
            assert st.replay() == before
        else:
            rejected_before_write(sim, st, ev, "正在跑")
        # 拒绝不损坏 store；真实尝试收尾后可以继续落盘和回放。
        if violation != "accepted_failure":
            fin = E.node_failed(**c, result=result("a", "program", status="failed"))
            sim.add(fin)
            st.append(fin)
        sim.finish_round("failure")
        st.append(sim.events[-1])
        assert st.replay() == sim.s


def test_other_branch_running_does_not_block_finished_round(tmp_path):
    sim = Sim(loop()).start()
    c = {**sim.c, "round": 1}
    sim.add(E.node_started(**c, node="a", attempt=1, input_digest=D0))
    other = {**c, "branch": "other"}
    sim.add(E.branch_created(**other, from_branch="main", commit=OID["a"]))
    sim.add(E.round_started(**other, base_commit=OID["a"], base_tree=OID["b"]))
    sim.add(E.round_finished(**other, outcome="failure", accepted=False, accepted_by="none", tree=OID["c"]))
    with persist(tmp_path, sim) as st:
        assert st.replay().round_record(1, "other")["finished"]
        assert st.state.node("a", "main")["status"] == "running"


@pytest.mark.parametrize("entry", ["open", "replay", "cached_replay"])
def test_definition_digest_checked_before_recovery(tmp_path, entry):
    sim = Sim(loop()).start()
    sim.run_node("a", 1, {"value": 1})
    with persist(tmp_path, sim) as st:
        assert st.loop_digest() == sim.s.run["loop_digest"]  # 已填缓存也不能掩盖磁盘篡改
        st.events_path.write_bytes(st.events_path.read_bytes() + b'{"torn":')
        raw = st.events_path.read_bytes()
        (st.dir / "loop.json").write_text(json.dumps({**sim.loop, "title": "被改的定义"}))
        if entry == "open":
            st.close()
            call = lambda: Store.open(st.dir)
        elif entry == "replay":
            call = Store(st.dir).replay
        else:
            call = st.replay
        with pytest.raises(StoreError, match="^定义与日志不一致$"):
            call()
        assert st.events_path.read_bytes() == raw
        assert not (st.dir / "events.jsonl.torn").exists()
        # 只改排版不改变规范 digest；失败的 open 也释放锁。
        (st.dir / "loop.json").write_text(json.dumps(sim.loop, indent=4, sort_keys=True))
        st.close()
        with Store.open(st.dir) as restored:
            assert restored.state == sim.s


@pytest.mark.parametrize("bad", [b'{broken}\n', b'[]\n', b'null\n', b'\xff\n', b'\n', "schema", "id"])
def test_read_events_strict_rejects_bad_complete_lines_without_writes(tmp_path, bad):
    sim = Sim(loop()).start()
    good = b"".join(E.canonical_json(ev) + b"\n" for ev in sim.events)
    if isinstance(bad, str):
        ev = dict(sim.events[-1])
        ev["because" if bad == "schema" else "id"] = "" if bad == "schema" else D0
        bad = E.canonical_json(ev) + b"\n"
    path = tmp_path / "events.jsonl"
    path.write_bytes(good + bad + good)
    before = path.read_bytes()
    with pytest.raises(StoreError, match="第 3 行"):
        store_module.read_events_strict(path)
    assert path.read_bytes() == before and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("tail", [b'{"broken":', b'\xff', "valid_without_newline"])
def test_read_events_strict_discards_only_unterminated_tail(tmp_path, tail):
    sim = Sim(loop()).start()
    sim.run_node("a", 1, {"x": 1})
    prefix = b"".join(E.canonical_json(ev) + b"\n" for ev in sim.events)
    if isinstance(tail, str):
        tail = E.canonical_json(sim.events[-1])
    path = tmp_path / "events.jsonl"
    path.write_bytes(prefix + tail)
    assert store_module.read_events_strict(path) == sim.events
    assert path.read_bytes() == prefix + tail
    assert list(tmp_path.iterdir()) == [path]


def branched_retry(failure_edge):
    nodes = {n: program() for n in ("root", "a", "b", "join")}
    nodes["join"].update(join="any", retry={"from": "a", "max": 2})
    edges = [edge("root", "a", {"field": "left", "equals": True}),
             edge("root", "b", {"else": True}), edge("a", "join"), edge("b", "join")]
    if failure_edge:
        nodes["recover"] = program(ends="success")
        edges.append(edge("join", "recover", {"on_failure": True}))
    return loop(nodes, edges)


@pytest.mark.parametrize("failure_edge", [False, True])
def test_retry_from_skipped_ancestor_is_exhausted(tmp_path, failure_edge):
    sim = Sim(branched_retry(failure_edge)).start()
    assert graph.check(sim.loop) == [] and types.validate("loop", sim.loop) == []
    outputs = {"root": {"left": False}, "join": FAIL}
    while sim.s.node("join") is None:
        sim.step(outputs)
    assert sim.s.node("a")["status"] == "skipped" and sim.s.node("a")["attempts"] == 0
    p = scheduler.plan(sim.loop, sim.s)
    assert p.retry == ()
    assert any("join" in reason and "a" in reason and "跳过" in reason for reason in p.reasons)
    assert [r.node for r in p.ready] == (["recover"] if failure_edge else [])
    assert sim.drive(outputs).round_outcome == ("success" if failure_edge else "failure")
    with persist(tmp_path, sim) as st:
        assert st.replay() == sim.s
        assert all(ev.get("attempt", 1) >= 1 for ev in st.read_events())
        assert not any(ev["type"] == "retry_scheduled" for ev in sim.events)


def test_inputs_include_transitive_live_ancestors_and_exclude_skipped():
    definition = branched_retry(False)
    definition["nodes"]["join"].pop("retry")
    sim = Sim(definition).start()
    sim.step({"root": {"left": False, "v": 7}})
    sim.step({"b": {"v": 8}})
    rd, = scheduler.plan(sim.loop, sim.s).ready
    assert rd.node == "join" and rd.inputs == {"root": {"left": False, "v": 7}, "b": {"v": 8}}
    assert template.expand("{{inputs.root.v}}", {"inputs": rd.inputs}) == 7


def test_inputs_exclude_invalidated_and_unrelated_outputs():
    nodes = {n: program() for n in ("root", "a", "b", "join", "other")}
    nodes["join"] = {"kind": "notify", "params": {"message": "m"}, "join": "any"}   # 写者串行：join 不占写树名额，与待重跑的 a 同时 ready
    nodes["b"] = program(retry={"from": "root", "max": 1})   # T2 造数：b 业务失败，重试回它的 retry.from=root
    sim = Sim(loop(nodes, [edge("root", "a"), edge("root", "b"), edge("a", "join"), edge("b", "join")])).start()
    for n in ("root", "a", "b", "other"):
        sim.run_node(n, 1, FAIL if n == "b" else {"v": "old"})
    sim.add(E.retry_scheduled(**sim.c, round=1, node="root", attempt=1, trigger="b", remaining=0))
    sim.run_node("root", 2, {"v": "new"})
    sim.run_node("b", 2, {"v": "new b"})
    rd = next(r for r in scheduler.plan(sim.loop, sim.s).ready if r.node == "join")
    assert rd.inputs == {"root": {"v": "new"}, "b": {"v": "new b"}}


def test_array_index_template_and_condition_are_valid():
    a = program()
    a["params"]["output_schema"] = {"type": "object", "properties": {
        "coords": {"type": "array", "items": {"type": "number"}}}, "additionalProperties": False}
    b = program()
    b["params"]["argv"] = ["x", "{{inputs.a.coords.0}}"]
    sim = Sim(loop({"a": a, "b": b}, [edge("a", "b", {"field": "coords.0", "equals": 12})])).start()
    assert graph.check(sim.loop) == []
    sim.run_node("a", 1, {"coords": [12, 34]})
    rd, = scheduler.plan(sim.loop, sim.s).ready
    assert template.expand(b["params"], {"inputs": rd.inputs})["argv"] == ["x", 12]
    b["params"]["argv"][-1] = "{{inputs.a.coords.0.nope}}"
    assert [e["code"] for e in graph.check(sim.loop)] == ["BAD_FIELD"]


@pytest.mark.parametrize("gated", [False, True])
def test_publish_checks_explicit_and_implicit_success_paths(gated):
    nodes = {"root": program(), "gate": {"kind": "gate", "params": {"mode": "human"}},
             "marked": program(ends="success"), "leaf": program()}
    edges = [edge("root", "gate", {"field": "left", "equals": True}), edge("gate", "marked")]
    if gated:
        nodes["other_gate"] = {"kind": "gate", "params": {"mode": "human"}}
        edges += [edge("root", "other_gate", {"else": True}), edge("other_gate", "leaf")]
    else:
        edges.append(edge("root", "leaf", {"else": True}))
    sim = Sim(loop(nodes, edges, publish={"to": "main"})).start()
    errors = graph.check(sim.loop)
    assert [e["code"] for e in errors] == ([] if gated else ["MISSING_GATE"])
    if errors:
        assert errors[0]["at"] == "/publish" and "leaf" in errors[0]["message"]
    assert sim.drive({"root": {"left": False}}).round_outcome == "success"
    assert any(t[0] == "pause" for t in sim.trace) is gated


def test_gate_prompt_expands_runtime_vars_and_transitive_inputs():
    nodes = {"a": program(), "b": program(), "g": {"kind": "gate", "params": {
        "mode": "human", "prompt": "任务 {{vars.task}}：{{inputs.a.coords.0}} / {{inputs.b.ok}}"}}}
    sim = Sim(loop(nodes, [edge("a", "b"), edge("b", "g")], vars={"task": {"required": True}})).start(vars={"task": "定位"})
    sim.run_node("a", 1, {"coords": [12, 34]})
    sim.run_node("b", 1, {"ok": True})
    p = sim.step({}, answer=None)
    assert p.pause.prompt == "任务 定位：12 / true"
    assert sim.s.pause["prompt"] == p.pause.prompt


def test_gate_prompt_missing_input_remains_an_explicit_template_error():
    definition = branched_retry(False)
    definition["nodes"]["join"] = {"kind": "gate", "join": "any", "params": {
        "mode": "human", "prompt": "确认 {{inputs.a.x}}"}}
    sim = Sim(definition).start()
    sim.step({"root": {"left": False}})
    sim.step({"b": {}})
    with pytest.raises(template.TemplateError, match="a 没有输出"):
        scheduler.plan(sim.loop, sim.s)


@pytest.mark.parametrize("ff_only,source,commit,allowed", [
    (None, "d", "d", True),
    (True, "d", "d", True),
    (False, "d", "e", True),
    (False, "e", "d", False),
    (True, "e", "d", False),
    (None, "d", "e", False),
    (True, "d", "e", False),
])
def test_published_source_and_actual_commit(tmp_path, ff_only, source, commit, allowed):
    publish = {"to": "main", "require_human": False}
    if ff_only is not None:
        publish["fast_forward_only"] = ff_only
    sim = Sim(loop(publish=publish)).start()
    sim.run_node("a", 1, {})
    sim.finish_round()
    ev = E.published(**sim.c, round=1, to="main", source=OID[source], commit=OID[commit], previous=OID["a"])
    with persist(tmp_path, sim) as st:
        if not allowed:
            rejected_before_write(sim, st, ev, "source" if source != "d" else "快进")
        else:
            sim.add(ev)
            st.append(ev)
            assert st.replay() == sim.s
            assert dict(sim.s.published[-1]) == {"seq": sim.s.last_seq,
                "round": 1, "branch": "main", "to": "main", "source": OID[source],
                "commit": OID[commit], "previous": OID["a"]}


def test_publish_uses_latest_accepted_round_on_same_branch(tmp_path):
    sim = Sim(loop(publish={"to": "main", "require_human": False})).start()
    sim.run_node("a", 1, {})
    sim.finish_round()
    sim.start(round=2)
    sim.finish_round("failure")
    ev = E.published(**sim.c, round=1, to="main", source=OID["d"], commit=OID["d"], previous=OID["a"])
    with persist(tmp_path, sim) as st:
        sim.add(ev)
        st.append(ev)
        assert st.replay().published[-1]["round"] == 1


def test_retry_reason_survives_judge_pause():
    definition = branched_retry(True)
    definition["nodes"]["judge"] = {"kind": "judge", "params": {"prompt": "审查"}}
    definition["edges"].append(edge("b", "judge"))
    sim = Sim(definition).start()
    sim.run_node("root", 1, {"left": False})
    sim.add(E.node_skipped(**sim.c, round=1, node="a"))
    sim.run_node("b", 1, {})
    sim.run_node("join", 1, FAIL)
    sim.run_node("judge", 1, {"verdict": "needs_human", "reasons": ["需确认范围"]})
    p = scheduler.plan(sim.loop, sim.s)
    assert p.pause.prompt == "judge 拿不准：需确认范围" and p.retry == ()
    assert isinstance(p.reasons, tuple) and len(p.reasons) == 1
    assert "retry.from=a" in p.reasons[0] and "耗尽" in p.reasons[0]


@pytest.mark.parametrize("array,path,valid", [
    ({"type": "array", "items": {"type": "number"}}, "coords.x", False),
    ({"type": "array", "items": {"type": "number"}}, "coords.0.x", False),
    ({"type": "array", "items": True}, "coords.0.x", True),
    ({"type": "array", "items": False}, "coords.0", False),
    ({"type": "array", "prefixItems": [{"type": "number"}], "items": False}, "coords.0", True),
    ({"type": "array", "prefixItems": [{"type": "number"}], "items": False}, "coords.1", False),
    ({"type": "array", "maxItems": 1, "items": {"type": "number"}}, "coords.1", False),
    ({"type": ["array", "object"], "additionalProperties": False}, "coords.x", True),
])
def test_array_field_check_preserves_unknown_and_missing(array, path, valid):
    a = program()
    a["params"]["output_schema"] = {"type": "object", "properties": {"coords": array}}
    b = program()
    b["params"]["argv"] = ["x", "{{inputs.a." + path + "}}"]
    definition = loop({"a": a, "b": b}, [edge("a", "b")])
    assert types.validate("loop", definition) == []
    assert [e["code"] for e in graph.check(definition)] == ([] if valid else ["BAD_FIELD"])


# ---- fix3：终点冲突、join=any 祖先重试、tree_before、产物目录轮号、run_finished.reason ----

def notify(**extra):
    return {"kind": "notify", "params": {"message": "m"}, **extra}


def ends_loop(decl, ends):
    """entry 之后并行两个终点；decl 控制声明顺序，ends 给出每个节点的 ends。"""
    nodes = {"entry": notify()}
    nodes.update({k: notify(ends=ends[k]) for k in decl})
    return loop(nodes, [edge("entry", k) for k in decl])


@pytest.mark.parametrize("decl", [("s", "f"), ("f", "s")])
@pytest.mark.parametrize("first", ["s", "f"])
def test_ends_conflict_failure_dominates_regardless_of_order(tmp_path, decl, first):
    """成功终点和失败终点并行：交换声明顺序、交换完成先后，只要 ends=failure 完成就是 failure。"""
    sim = Sim(ends_loop(decl, {"s": "success", "f": "failure"})).start()
    assert graph.check(sim.loop) == [] and types.validate("loop", sim.loop) == []
    sim.run_node("entry", 1, {"delivered": True, "channel": "stdout"})
    sim.run_node(first, 1, {"delivered": True, "channel": "stdout"})
    sim.run_node("f" if first == "s" else "s", 1, {"delivered": True, "channel": "stdout"})
    p = scheduler.plan(sim.loop, sim.s)
    assert p.round_outcome == "failure" and p.ended_by == "f"
    sim.finish_round("failure", ended_by=p.ended_by)
    assert sim.s.round_record(1, "main")["ended_by"] == "f"
    with persist(tmp_path, sim) as st:
        assert st.replay() == sim.s


@pytest.mark.parametrize("decl", [("s1", "s2"), ("s2", "s1")])
@pytest.mark.parametrize("first", ["s1", "s2"])
def test_multiple_success_ends_first_completed_wins(tmp_path, decl, first):
    """多个 ends=success 完成：取最先完成的（按结束事件 seq），与声明顺序无关。"""
    sim = Sim(ends_loop(decl, {"s1": "success", "s2": "success"})).start()
    sim.run_node("entry", 1, {"delivered": True, "channel": "stdout"})
    sim.run_node(first, 1, {"delivered": True, "channel": "stdout"})
    sim.run_node("s2" if first == "s1" else "s1", 1, {"delivered": True, "channel": "stdout"})
    p = scheduler.plan(sim.loop, sim.s)
    assert p.round_outcome == "success" and p.ended_by == first
    sim.finish_round("success", ended_by=p.ended_by)
    assert sim.s.round_record(1, "main")["ended_by"] == first
    with persist(tmp_path, sim) as st:
        assert st.replay() == sim.s


@pytest.mark.parametrize("bad,match", [("pending", "本轮没有完成"), ("no_ends", "没有 ends"), ("ghost", "没有 ends")])
def test_round_finished_ended_by_must_be_finished_ends_node(tmp_path, bad, match):
    nodes = {"entry": notify(), "s": notify(ends="success"), "w": notify(ends="success"), "x": notify()}
    sim = Sim(loop(nodes, [edge("entry", "s"), edge("entry", "w"), edge("entry", "x")])).start()
    sim.run_node("entry", 1, {"delivered": True, "channel": "stdout"})
    sim.run_node("s", 1, {"delivered": True, "channel": "stdout"})
    target = {"pending": "w", "no_ends": "x", "ghost": "ghost"}[bad]  # pending：带 ends 但本轮没跑完
    if bad == "no_ends":
        sim.run_node("x", 1, {"delivered": True, "channel": "stdout"})
    ev = E.round_finished(**sim.c, round=1, outcome="success", tree=OID["c"], accepted=True,
                          accepted_by="builtin", commit=OID["d"], ended_by=target)
    with persist(tmp_path, sim) as st:
        rejected_before_write(sim, st, ev, match)


def test_round_finished_ended_by_requires_loop():
    nodes = {"entry": notify(), "s": notify(ends="success")}
    sim = Sim(loop(nodes, [edge("entry", "s")])).start()
    sim.run_node("entry", 1, {"delivered": True, "channel": "stdout"})
    sim.run_node("s", 1, {"delivered": True, "channel": "stdout"})
    ev = E.round_finished(**sim.c, round=1, outcome="success", tree=OID["c"], accepted=True,
                          accepted_by="builtin", commit=OID["d"], ended_by="s")
    with pytest.raises(ReduceError, match="没有 loop"):
        reduce(sim.s, {**ev, "seq": sim.s.last_seq + 1})
    sim.add(ev)
    assert sim.s.round_record(1, "main")["ended_by"] == "s"


def join_any_retry_loop(slow_edge_when=None):
    """join=any：a 侧先就绪即可跑 join；b 在 slow 之后。join 的 retry.from 指向 b。
    slow 用 model（不碰树）：它还在跑时不挡 program 写者的派发。"""
    nodes = {n: program() for n in ("a", "b", "join")}
    nodes["slow"] = {"kind": "model", "params": {"prompt": "p", "output_schema": {"type": "object"}}}
    nodes["join"].update(join="any", retry={"from": "b", "max": 1})
    edges = [edge("slow", "b", slow_edge_when), edge("a", "join"), edge("b", "join")]
    return loop(nodes, edges)


def test_retry_from_not_started_ancestor_is_deferred_then_runs(tmp_path):
    """join=any 另一侧还没跑：retry.from 按未开始处理，不许抛 TypeError；先派发它，再正常排重试。"""
    sim = Sim(join_any_retry_loop()).start()
    assert graph.check(sim.loop) == [] and types.validate("loop", sim.loop) == []
    c = {**sim.c, "round": 1}
    sim.run_node("a", 1, {"v": 1})
    sim.add(E.node_started(**c, node="slow", attempt=1, input_digest=D0))  # slow 还在跑，b 不会就绪
    p = scheduler.plan(sim.loop, sim.s)
    assert [r.node for r in p.ready] == ["join"]  # join=any：a 侧先就绪，b 尚未执行
    sim.run_node("join", 1, FAIL)
    p = scheduler.plan(sim.loop, sim.s)  # 旧实现在这里对 raw(b)=None 抛 TypeError
    assert p.retry == () and p.ready == () and p.round_outcome is None
    sim.run_node("slow", 1, {"v": 2})
    p = scheduler.plan(sim.loop, sim.s)
    assert [r.node for r in p.ready] == ["b"]  # 重试从最早未完成的前置 b 开始派发
    sim.run_node("b", 1, {"v": 3})
    p = scheduler.plan(sim.loop, sim.s)
    assert [(r.target, r.trigger, r.next_attempt, r.remaining) for r in p.retry] == [("b", "join", 2, 0)]
    sim.step({})  # 落 retry_scheduled(b, attempt=1)：b 已有可重跑的尝试
    assert [t for t in sim.trace if t[0] == "retry"] == [("retry", "b", "join", 0)]
    sim.run_node("b", 2, {"v": 4})     # retry.from 的语义：从 b 重跑，join 随之作废
    sim.run_node("join", 2, {"v": 5})
    p = scheduler.plan(sim.loop, sim.s)
    assert p.round_outcome == "success" and p.ended_by is None
    assert sim.s.node("join")["retries"] == 1
    with persist(tmp_path, sim) as st:
        assert st.replay() == sim.s
        assert all(ev.get("attempt", 1) >= 1 for ev in st.read_events())


def test_retry_from_pending_ancestor_that_gets_skipped_is_exhausted(tmp_path):
    """尚未执行的 retry.from 之后被条件跳过：派不出，按重试不可执行处理（第四批语义）。"""
    sim = Sim(join_any_retry_loop({"field": "go", "equals": True})).start()
    assert graph.check(sim.loop) == []
    c = {**sim.c, "round": 1}
    sim.run_node("a", 1, {})
    sim.add(E.node_started(**c, node="slow", attempt=1, input_digest=D0))
    assert [r.node for r in scheduler.plan(sim.loop, sim.s).ready] == ["join"]
    sim.run_node("join", 1, FAIL)
    p = scheduler.plan(sim.loop, sim.s)  # b 尚未执行：推迟，不抛 TypeError
    assert p.retry == () and p.round_outcome is None
    sim.run_node("slow", 1, {"go": False})  # b 的条件边不走
    p = scheduler.plan(sim.loop, sim.s)
    assert [sk.node for sk in p.skip] == ["b"] and p.retry == ()
    sim.step({})  # 落 node_skipped(b)
    p = scheduler.plan(sim.loop, sim.s)
    assert p.round_outcome == "failure"  # join 按重试耗尽处理：无失败边，本轮 failure
    assert any("join" in r and "retry.from=b" in r and "跳过" in r for r in p.reasons)
    assert sim.s.node("join")["retries"] == 0  # 不消耗重试计数
    sim.finish_round("failure")
    with persist(tmp_path, sim) as st:
        assert st.replay() == sim.s
        assert not any(ev["type"] == "retry_scheduled" for ev in st.read_events())
        assert all(ev.get("attempt", 1) >= 1 for ev in st.read_events())


def test_node_started_tree_before_recorded_and_orphans_carry_it(tmp_path):
    sim = Sim(loop()).start()
    c = {**sim.c, "round": 1}
    sim.add(E.node_started(**c, node="a", attempt=1, input_digest=D0, tree_before=OID["b"]))
    assert sim.s.node("a")["tree_before"] == OID["b"]
    assert scheduler.orphans(sim.s) == [("a", 1, OID["b"])]  # services 按它回滚到尝试起点
    sim.add(E.node_failed(**c, result=result("a", "program", status="failed",
                                             error={"kind": "interrupted", "message": "宿主重启"})))
    assert scheduler.orphans(sim.s) == []
    sim.add(E.node_started(**c, node="a", attempt=2, input_digest=D0))  # 旧式事件：不带 tree_before
    assert sim.s.node("a")["tree_before"] is None
    assert scheduler.orphans(sim.s) == [("a", 2, None)]
    sim.add(E.node_finished(**c, result=result("a", "program", 2, output={"v": 1})))
    assert scheduler.orphans(sim.s) == []
    with persist(tmp_path, sim) as st:
        assert st.replay() == sim.s


def test_node_dir_scoped_by_round(tmp_path):
    sim = Sim(loop()).start()
    sim.run_node("a", 1, {"v": 1})
    with persist(tmp_path, sim) as st:
        assert st.node_dir("a", 1) == st.dir / "nodes" / "r1" / "a.1"  # round 省略 → state 当前轮
        assert st.node_dir("a", 1).is_dir()
        assert st.node_dir("a", 2, 3) == st.dir / "nodes" / "r3" / "a.2"
        assert st.node_dir("a", 2, 3).is_dir()
    with pytest.raises(StoreError, match="锁"):
        st.node_dir("a", 1)


def test_run_finished_reason_recorded_in_run(tmp_path):
    sim = Sim(loop()).start()
    sim.run_node("a", 1, {})
    sim.finish_round()
    sim.add(E.run_finished(**sim.c, round=1, status="success", stop_reason="rounds",
                           totals={"rounds": 1, "usage": {}}, reason="人话：跑到头了"))
    assert sim.s.run["reason"] == "人话：跑到头了"
    with persist(tmp_path, sim) as st:
        assert st.replay() == sim.s


def test_run_finished_without_reason_leaves_run_untouched(tmp_path):
    sim = Sim(loop()).start()
    sim.run_node("a", 1, FAIL)
    sim.finish_round("failure")
    sim.add(E.run_finished(**sim.c, round=1, status="failure", stop_reason="unrecoverable",
                           totals={"rounds": 1, "usage": {}}))
    assert "reason" not in sim.s.run
    with persist(tmp_path, sim) as st:
        assert st.replay() == sim.s

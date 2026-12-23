"""fix4：收尾、gate 上下文及静态输出/输入拒绝（含 K4 失败分流祖先引用）。"""
import copy

import pytest

from tests.kernel.kernel_helpers import E, FAIL, INFRA, OID, Sim
from pulseloop.authoring.mutations import validate
from pulseloop.kernel import graph, scheduler, types
from pulseloop.kernel.state import ReduceError

pytestmark = pytest.mark.fast_contract


def program(**kw):
    return {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["true"]}, **kw}


def loop(nodes, edges=()):
    return {"schema": "pulseloop.loop/2", "name": "fix4", "nodes": nodes, "edges": list(edges)}


def edge(a, b, when=None):
    return {"from": a, "to": b, **({"when": when} if when else {})}


@pytest.mark.parametrize("ends", [None, "success", "failure"])
def test_rejected_human_gate_has_no_ended_by(ends):
    node = {"kind": "gate", "params": {"mode": "human"}}
    if ends:
        node["ends"] = ends
    sim = Sim(loop({"human": node})).start()
    p = sim.drive({}, answer="reject")
    assert (p.round_outcome, p.ended_by) == ("failure", None)
    sim.finish_round("failure", ended_by=p.ended_by)
    assert sim.s.rounds[-1]["ended_by"] is None


@pytest.mark.parametrize("case", ["wrong_outcome", "business_fail", "stale", "later_end"])
def test_reducer_rejects_non_scheduler_end(case):
    definition = loop({"a": program(ends="success"), "b": program(ends="success")}, [edge("a", "b")])
    if case == "business_fail":
        definition["nodes"]["a"] = {"kind": "gate", "params": {"mode": "human"}, "ends": "success"}
    sim = Sim(definition).start()
    if case == "stale":   # T2 造数：触发者先以基础设施错误失败，再原地重跑
        sim.run_node("a", 1, FAIL, error=INFRA)
    else:
        sim.run_node("a", 1, {"verdict": "fail", "by": "human", "decided_by": "test"} if case == "business_fail" else {})
    if case == "stale":
        sim.add(E.retry_scheduled(**sim.c, round=1, node="a", attempt=1, trigger="a", remaining=0))
    if case == "later_end":
        sim.run_node("b", 1, {})
    with pytest.raises(ReduceError, match="收尾判定|本轮没有完成"):
        sim.finish_round("failure" if case in ("wrong_outcome", "business_fail") else "success",
                         ended_by="b" if case == "later_end" else "a")


def test_gate_prompt_has_all_node_context_keys():
    sim = Sim(loop({"a": program(), "gate": {"kind": "gate", "params": {"mode": "human",
        "prompt": "{{vars.task}} / {{inputs.a.value}} / {{workspace}} / {{run_dir}}"}}}, [edge("a", "gate")])).start(vars={"task": "review"})
    sim.run_node("a", 1, {"value": 7})
    assert scheduler.plan(sim.loop, sim.s).pause.prompt == "review / 7 / /w / /"


@pytest.mark.parametrize("kind", ["program", "model"])
@pytest.mark.parametrize("typ", ["array", "string", "number", "integer", "boolean", "null", ["array", "null"]])
def test_validate_rejects_output_type_excluding_objects(kind, typ):
    node = program() if kind == "program" else {"kind": "model", "params": {"prompt": "test"}}
    node["params"]["output_schema"] = {"type": typ}
    res = validate(loop({"work": node}))
    assert not res["ok"]
    assert any(e["code"] == "OUTPUT_NOT_OBJECT" and e["at"] == "/nodes/work/params/output_schema/type" for e in res["errors"])


@pytest.mark.parametrize("schema", [{}, {"type": "object"}, {"type": ["null", "object"]}, {"anyOf": [{"type": "object"}, {"type": "array"}]}])
def test_object_capable_or_unknown_output_is_not_rejected(schema):
    node = program(); node["params"]["output_schema"] = schema
    assert validate(loop({"work": node}))["ok"]


@pytest.mark.parametrize("join", ["all", "any"])
def test_conditional_ancestor_template_is_rejected_before_execution(join):
    node = program(); node["params"]["args"] = {"value": "{{inputs.data.value}}"}; node["join"] = join
    definition = loop({"route": program(), "data": program(), "use": node}, [
        edge("route", "data", {"field": "found", "equals": True}),
        edge("route", "use", {"else": True}), edge("data", "use")])
    errors = graph.check(definition)
    assert [(e["code"], e["at"]) for e in errors] == [("SKIPPED_ANCESTOR_REF", "/nodes/use/params/args/value")]
    safe = copy.deepcopy(definition); safe["edges"].pop(1)
    assert graph.check(safe) == []


def test_unconditional_all_fanout_can_read_completed_sibling():
    use = program(); use["params"]["args"] = {"value": "{{inputs.left.value}}"}
    definition = loop({"root": program(), "left": program(), "right": program(), "use": use}, [
        edge("root", "left"), edge("root", "right"), edge("left", "use"), edge("right", "use")])
    assert graph.check(definition) == []


@pytest.mark.parametrize("join", ["all", "any"])
def test_conditional_subgraph_unconditional_fanout(join):
    use = program(); use["join"] = join; use["params"]["args"] = {"value": "{{inputs.left.value}}"}
    definition = loop({n: program() for n in ("root", "start", "left", "right") } | {"use": use}, [
        edge("root", "start", {"field": "found", "equals": True}), edge("start", "left"),
        edge("start", "right"), edge("left", "use"), edge("right", "use")])
    assert [e["code"] for e in graph.check(definition)] == ([] if join == "all" else ["SKIPPED_ANCESTOR_REF"])


# ---- K4：必经祖先带失败分流（on_failure）时，引用它的下游仍可能就绪，模板运行期才炸 ----

def k4_loop(join="all", escape=True, retry=None):
    """probe6 拓扑：e 无条件扇出 src/o，src→o；src 有 on_failure 分流到 h 时轮不终结。"""
    src = program()
    if retry:
        src["retry"] = {"from": "src", "max": retry}
    o = program(join=join) if join != "all" else program()
    o["params"]["args"] = {"value": "{{inputs.src.value}}"}
    edges = [edge("e", "src"), edge("e", "o"), edge("src", "o")]
    nodes = {"e": program(), "src": src, "o": o}
    if escape:
        nodes["h"] = {"kind": "notify", "params": {"message": "m"}}
        edges.append(edge("src", "h", {"on_failure": True}))
    return loop(nodes, edges)


def test_failed_ancestor_with_failure_branch_is_rejected_statically():
    """K4 复现：原来 validate 干净，运行时 src 失败走分流、o 经 e→o 就绪，模板展开炸 TemplateError。"""
    errors = graph.check(k4_loop())
    assert [(e["code"], e["at"]) for e in errors] == [("FAILED_ANCESTOR_REF", "/nodes/o/params/args/value")]
    err = errors[0]
    assert "src" in err["message"] and "h" in err["message"]
    assert err["fix"].startswith("explain o，") and "remove" not in err["fix"]   # G3–G5：不再建议删失败分流
    assert types.validate("catalog#/$defs/response/properties/errors/items", err) == []


def test_failed_ancestor_caught_by_sim_runtime_but_now_static():
    """同一 loop 用 Sim 走到 src 失败：o 就绪且 inputs 没有 src（运行期炸点），静态检查先于它拒绝。"""
    definition = k4_loop()
    sim = Sim(definition).start()
    sim.run_node("e", 1, {"value": 1})
    sim.run_node("src", 1, FAIL)
    ready = {r.node: r.inputs for r in scheduler.plan(sim.loop, sim.s).ready}
    assert "o" in ready and "src" not in ready["o"]   # 运行期确实会炸；静态已报 FAILED_ANCESTOR_REF


def test_failed_ancestor_without_escape_is_legal():
    """没有失败分流：src 终结失败即整轮定局，o 不会就绪——合法，零误报。"""
    assert graph.check(k4_loop(escape=False)) == []


def test_failed_ancestor_retry_does_not_excuse():
    """有重试配额时出边不判，但配额耗尽后分流照样走：仍然报。"""
    errors = graph.check(k4_loop(retry=2))
    assert [e["code"] for e in errors] == ["FAILED_ANCESTOR_REF"]


def test_failed_ancestor_dead_end_branch_on_unavoidable_ancestor_is_legal():
    """失败分流到不了引用者、祖先又不可绕开：src 失败时 o 被跳过——合法。"""
    o = program(); o["params"]["args"] = {"value": "{{inputs.src.value}}"}
    definition = loop({"e": program(), "src": program(), "h": {"kind": "notify", "params": {"message": "m"}}, "o": o},
                      [edge("e", "src"), edge("src", "o"), edge("src", "h", {"on_failure": True})])
    assert graph.check(definition) == []


@pytest.mark.parametrize("join", ["all", "any"])
def test_failed_ancestor_branch_reaching_owner_is_rejected(join):
    """exhausted=ask 形状：失败分流（经人批准）本身让 owner 就绪，绕不绕开 src 都要报。"""
    use = program(join=join) if join != "all" else program()
    use["params"]["args"] = {"value": "{{inputs.write.value}}"}
    definition = loop({"write": program(),
                       "ask": {"kind": "gate", "params": {"mode": "human"}},
                       "use": use},
                      [edge("write", "use"), edge("write", "ask", {"on_failure": True}),
                       edge("ask", "use", {"field": "verdict", "equals": "pass"})])
    assert [e["code"] for e in graph.check(definition)] == ["FAILED_ANCESTOR_REF"]


def test_failed_entry_ancestor_with_bypass_is_rejected():
    """引用入口祖先：它失败有分流、另一入口可让 owner 就绪——入口必跑不等于必有输出。"""
    o = program(); o["params"]["args"] = {"value": "{{inputs.b.value}}"}
    definition = loop({"a": program(), "b": program(), "h": {"kind": "notify", "params": {"message": "m"}}, "o": o},
                      [edge("a", "o"), edge("b", "o"), edge("b", "h", {"on_failure": True})])
    assert [e["code"] for e in graph.check(definition)] == ["FAILED_ANCESTOR_REF"]
    # 同一入口无分流：失败即整轮定局，合法
    clean = loop({"a": program(), "b": program(), "o": o}, [edge("a", "o"), edge("b", "o")])
    assert graph.check(clean) == []

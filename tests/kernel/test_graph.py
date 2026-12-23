"""graph.py：正例零错误，反例各命中一个 code，错误形状与 response.errors 一致，拓扑函数。"""
import copy

import pytest

from tests.kernel.kernel_helpers import example
from pulseloop.kernel import graph, types

pytestmark = pytest.mark.fast_contract

EXAMPLES = ["loop_coding.json", "loop_iterative.json", "loop_ui_locate.json"]


@pytest.mark.parametrize("fname", EXAMPLES)
def test_examples_have_no_errors(fname):
    assert graph.check(example(fname)) == []


def _mut(fname, fn):
    loop = copy.deepcopy(example(fname))
    fn(loop)
    assert types.validate("loop", loop) == [], "反例本身必须过 schema，才说明是 graph 层的错"
    return loop


def _set(path, value):
    def f(o):
        *head, last = path
        for k in head:
            o = o[k]
        o[last] = value
    return f


def _many(*fns):
    def f(o):
        for fn in fns:
            fn(o)
    return f


def _edge(a, b, when=None):
    return lambda o: o["edges"].append({"from": a, "to": b, **({"when": when} if when else {})})


def _node(name, spec):
    return lambda o: o["nodes"].__setitem__(name, spec)


C, I, U = "loop_coding.json", "loop_iterative.json", "loop_ui_locate.json"
CLOSED_BACKTEST = _set(["nodes", "backtest", "params", "output_schema"],
                       {"type": "object", "properties": {"sharpe": {"type": "number"}}, "additionalProperties": False})
NO_ENDS = lambda o: o["nodes"]["approve"].pop("ends")  # noqa: E731
CASES = [
    ("UNKNOWN_NODE", C, _edge("engineer", "ghost"), "/edges/3/to"),
    ("SELF_LOOP", C, _edge("tests", "tests"), "/edges/3"),
    ("DUPLICATE_EDGE", C, _edge("engineer", "tests"), "/edges/3"),
    ("CYCLE", C, _edge("approve", "engineer"), None),
    ("CYCLE", C, _many(_node("x", {"kind": "notify", "params": {"message": "m"}}),
                       _node("y", {"kind": "notify", "params": {"message": "m"}}), _edge("x", "y"), _edge("y", "x")), None),
    ("ISOLATED", C, _node("orphan", {"kind": "notify", "params": {"message": "m"}}), "/nodes/orphan"),
    ("UNREACHABLE", C, _many(_node("x", {"kind": "notify", "params": {"message": "m"}}),
                             _node("y", {"kind": "notify", "params": {"message": "m"}}), _edge("x", "y"), _edge("y", "x")),
     "/nodes/x"),
    ("MISSING_GATE", C, _many(_node("ship", {"kind": "notify", "params": {"message": "m"}}), _edge("approve", "ship"),
                              _set(["boundary", "human_required_before"], ["ship"]),
                              _edge("review", "ship", {"field": "verdict", "equals": "pass"})),
     "/boundary/human_required_before/0"),
    ("MISSING_GATE", C, _set(["nodes", "approve", "params", "mode"], "all_pass"), "/publish"),
    # 去掉 approve 的 ends=success，成功路径就是到所有终点
    ("MISSING_GATE", C, _many(NO_ENDS, _node("ship", {"kind": "notify", "params": {"message": "m"}}),
                              _edge("approve", "ship", {"field": "verdict", "in": ["pass", "fail"]})), "/publish"),
    ("MISSING_GATE", C, _many(NO_ENDS, _node("done", {"kind": "notify", "params": {"message": "m"}}),
                              _edge("review", "done", {"field": "verdict", "equals": "pass"})), "/publish"),
    ("MISSING_GATE", C, _set(["boundary", "human_required_before"], ["engineer"]), "/boundary/human_required_before/0"),
    ("BAD_FIELD", C, _set(["edges", 1, "when"], {"field": "verdict", "equals": "pass"}), "/edges/1/when/field"),
    ("BAD_FIELD", C, _set(["edges", 2, "when"], {"field": "status", "equals": "pass"}), "/edges/2/when/field"),
    ("BAD_FIELD", I, _many(CLOSED_BACKTEST, _set(["edges", 1, "when"], {"field": "ok", "equals": True})),
     "/edges/1/when/field"),
    ("BAD_FIELD", I, _many(CLOSED_BACKTEST, _set(["iteration", "metrics", 0, "from"], "backtest.sortino")),
     "/iteration/metrics/0/from"),
    ("BAD_FIELD", I, _many(CLOSED_BACKTEST, _set(["iteration", "metrics", 0, "from"], "backtest.sharpe.x")),
     "/iteration/metrics/0/from"),
    ("BAD_FIELD", C, _many(_node("cls", {"kind": "model", "params": {
        "prompt": "x", "output_schema": {"type": "object", "properties": {"label": {"type": "string"}},
                                         "additionalProperties": False}}}),
        _edge("review", "cls"), _edge("cls", "approve", {"field": "score", "equals": 1})), "/edges/4/when/field"),
    ("BAD_VALUE", C, _set(["edges", 1, "when"], {"field": "status", "equals": "passed"}), "/edges/1/when"),
    ("UNDECLARED_VAR", C, _set(["nodes", "engineer", "params", "task"], "做 {{vars.goal}}"), "/nodes/engineer/params/task"),
    ("UNDECLARED_VAR", I, _set(["iteration", "decide"], {"argv": ["python3", "d.py", "{{vars.k}}"], "timeout_seconds": 5}),
     "/iteration/decide/argv/2"),
    ("BAD_INPUT", C, _set(["nodes", "engineer", "params", "task"], "{{inputs.review.verdict}}"), None),
    ("BAD_INPUT", C, _set(["nodes", "review", "params", "prompt"], "{{inputs.ghost}}"), None),
    ("BAD_TEMPLATE", C, _set(["nodes", "review", "params", "prompt"], "看 {{secrets.KEY}}"), None),
    ("RETRY_NOT_ANCESTOR", C, _set(["nodes", "tests", "retry", "from"], "review"), "/nodes/tests/retry/from"),
    ("UNKNOWN_NODE", C, _set(["nodes", "tests", "retry", "from"], "ghost"), "/nodes/tests/retry/from"),
    ("BAD_CONDITION", C, _set(["nodes", "tests", "retry", "when"], {"else": True}), "/nodes/tests/retry/when"),
    ("ORPHAN_ELSE", C, _edge("engineer", "approve", {"else": True}), "/edges/3/when"),
    ("MULTIPLE_ON_FAILURE", C, _many(_edge("engineer", "review", {"on_failure": True}),
                                     _edge("engineer", "approve", {"on_failure": True})), "/edges/4/when"),
    ("DUPLICATE_EDGE", C, _edge("tests", "review", {"field": "status", "in": ["pass", "warn"]}), "/edges/3"),
    ("WRITE_PATHS_OUTSIDE", C, _set(["nodes", "engineer", "params", "write_paths"], ["src/", "docs/"]),
     "/nodes/engineer/params/write_paths/1"),
    ("NETWORK_CONFLICT", C, _many(_node("fetch", {"kind": "program", "timeout_seconds": 5,
                                                  "params": {"argv": ["python3", "f.py"], "network": True}}),
                                  _edge("fetch", "engineer")), "/nodes/fetch/params/network"),
    ("NOT_JUDGE", I, _set(["iteration", "exit"], [{"judge": "sanity"}]), "/iteration/exit/0/judge"),
    ("UNKNOWN_METRIC", I, _set(["iteration", "accept"], "builtin:improve --metric pnl"), "/iteration/accept"),
    ("BAD_SESSION", C, _many(_node("fixer", {"kind": "agent", "params": {"task": "修", "session_from": "review"}}),
                             _edge("review", "fixer"), _edge("fixer", "approve")), "/nodes/fixer/params/session_from"),
    ("BAD_PRECONDITION", I, _set(["iteration", "reentry"], {"precondition": "tune"}), None),
]


@pytest.mark.parametrize("code,fname,mutate,at", CASES, ids=[f"{c[0]}-{i}" for i, c in enumerate(CASES)])
def test_rejects(code, fname, mutate, at):
    errs = graph.check(_mut(fname, mutate))
    hits = [e for e in errs if e["code"] == code]
    assert hits, f"期望 {code}，实际 {[e['code'] for e in errs]}"
    if at is not None:
        assert at in [e["at"] for e in hits], hits
    for e in errs:
        assert types.validate("catalog#/$defs/response/properties/errors/items", e) == []
        assert e["message"] and e["fix"]


def test_allowed_shapes():
    # retry 回到自己、条件扇出到不同取值、human gate 之后再分叉都合法
    ok = [
        _set(["nodes", "tests", "retry", "from"], "tests"),
        _edge("tests", "approve", {"field": "status", "equals": "fail"}),
        _many(_node("note", {"kind": "notify", "params": {"message": "已批准 {{inputs.approve.decided_by}}"}}),
              _edge("approve", "note")),
        _set(["nodes", "engineer", "params", "task"], "{{vars.task}} 在 {{workspace}}，结果写 {{ run_dir }}"),
        _set(["nodes", "engineer", "params", "write_paths"], ["src/pkg", "tests"]),
        # 相同条件指向不同节点是合法扇出；同一对节点、不同条件也合法
        _edge("tests", "approve", {"field": "status", "in": ["pass", "warn"]}),
        _edge("tests", "review", {"field": "status", "equals": "fail"}),
    ]
    for fn in ok:
        assert graph.check(_mut(C, fn)) == []


def test_waves_and_ancestors():
    ui = example(U)
    assert graph.topological_waves(ui) == [["capture"], ["ground_coarse"], ["crop"], ["ground_fine"],
                                           ["convert", "not_found"]]
    assert graph.ancestors(ui, "ground_fine") == {"capture", "ground_coarse", "crop"}
    assert graph.ancestors(ui, "capture") == set()
    assert graph.entries(ui) == ["capture"]
    fan = {"nodes": {k: {"kind": "notify", "params": {"message": "m"}} for k in "abcde"},
           "edges": [{"from": "a", "to": x} for x in "bcd"] + [{"from": x, "to": "e"} for x in "bcd"]}
    assert graph.topological_waves(fan) == [["a"], ["b", "c", "d"], ["e"]]


def test_waves_refuse_cycles():
    loop = _mut(C, _edge("approve", "engineer"))
    with pytest.raises(ValueError):
        graph.topological_waves(loop)


def test_unreachable_list():
    loop = _mut(C, _many(_node("x", {"kind": "notify", "params": {"message": "m"}}),
                         _node("y", {"kind": "notify", "params": {"message": "m"}}), _edge("x", "y"), _edge("y", "x")))
    assert graph.unreachable(loop) == ["x", "y"]
    assert graph.unreachable(example(C)) == []


def test_isolated_node_is_an_entry():
    loop = _mut(C, _node("orphan", {"kind": "notify", "params": {"message": "m"}}))
    assert graph.entries(loop) == ["engineer", "orphan"]
    assert graph.unreachable(loop) == []
    single = {"nodes": {"only": {"kind": "notify", "params": {"message": "m"}}}, "edges": []}
    assert graph.check(single) == [] and graph.entries(single) == ["only"]


SCHEMA_SHAPES = {
    "type": "object", "additionalProperties": False,
    "$defs": {"pt": {"type": "object", "properties": {"x": {"type": "number"}}, "additionalProperties": False},
              # 与 scoped 里的 $defs/n 同名但形状不同：忽略 $id 作用域就会解析错
              "n": {"type": "object", "properties": {"other": {}}, "additionalProperties": False}},
    "properties": {"anything": True, "never": False, "point": {"$ref": "#/$defs/pt"},
                   "far": {"$ref": "other.json#/x"}, "mixed": {"allOf": [{"type": "object"}]},
                   "open": {"type": "object"}, "label": {"type": "string"},
                   # 复审 3：带 $id 的子 schema 改变 $ref 的解析基准，整段判为无法确认
                   "scoped": {"$id": "https://example.test/scoped", "type": "object",
                              "properties": {"a": {"$ref": "#/$defs/n"}}, "additionalProperties": False,
                              "$defs": {"n": {"type": "object", "properties": {"k": {}}, "additionalProperties": False}}},
                   "via_scoped": {"$ref": "#/properties/scoped/properties/a"}},
}


@pytest.mark.parametrize("field,ok", [
    ("anything.deep.path", True), ("never", False), ("never.x", False), ("point.x", True), ("point.y", False),
    ("far.x", True), ("mixed.x", True), ("open.x", True), ("label", True), ("label.x", False), ("ghost", False),
    ("scoped.a.k", True), ("scoped.zzz", True), ("via_scoped.k", True), ("via_scoped.zzz", True),
])
def test_output_schema_field_is_three_state(field, ok):
    """确定不存在才报；布尔子 schema、$ref、组合、开放对象不崩、不误报。"""
    loop = _mut(C, _many(_node("cls", {"kind": "model", "params": {"prompt": "x", "output_schema": SCHEMA_SHAPES}}),
                         _edge("review", "cls"), _edge("cls", "approve", {"field": field, "equals": 1})))
    codes = [e["code"] for e in graph.check(loop)]
    assert ("BAD_FIELD" not in codes) == ok, codes


def test_empty_loop_reports_empty():
    loop = {"schema": "pulseloop.loop/2", "name": "t", "nodes": {}, "edges": []}
    assert types.validate("loop", loop) == []
    assert graph.check(loop) == [{"code": "EMPTY", "message": "loop 还没有节点", "at": "/nodes",
                                  "fix": "add <kind> <id> ..."}]
    assert graph.topological_waves(loop) == [] and graph.entries(loop) == []


def test_publish_requires_human_on_every_success_path():
    """发布不是节点：loop.publish 要人批准时，每条成功路径都要经过 human gate；终点就是 human gate 也算。"""
    ok = example(C)
    assert "publish" in ok and graph.check(ok) == []              # 唯一终点 approve 本身就是 human gate
    bad = _mut(C, _set(["nodes", "approve", "params", "mode"], "all_pass"))
    errs = [e for e in graph.check(bad) if e["code"] == "MISSING_GATE"]
    assert errs == [{"code": "MISSING_GATE", "at": "/publish",
                     "message": "发布到 main 要人批准，但到 approve 的成功路径没经过 mode=human 的 gate",
                     "fix": "发布前必须有人批准：add gate approve --mode human 并接在成功路径上"}]
    assert graph.check(_mut(C, _many(_set(["nodes", "approve", "params", "mode"], "all_pass"),
                                     _set(["publish", "require_human"], False)))) == []
    nopub = _mut(C, _many(_set(["nodes", "approve", "params", "mode"], "all_pass"), lambda o: o.pop("publish")))
    assert graph.check(nopub) == []
    # 显式成功终点和隐式成功叶节点都要查；ends=failure 的旁路不算成功路径
    ends = _mut(C, _many(_node("ship", {"kind": "notify", "params": {"message": "m"}, "ends": "success"}),
                         _edge("approve", "ship"),
                         _node("cry", {"kind": "notify", "params": {"message": "m"}, "ends": "failure"}),
                         _edge("tests", "cry", {"field": "status", "equals": "fail"})))
    assert graph.check(ends) == []
    # approve 带 ends=success 时，review 旁边的普通叶节点仍构成成功路径
    side = _mut(C, _many(_node("done", {"kind": "notify", "params": {"message": "m"}}),
                         _edge("review", "done", {"field": "verdict", "equals": "pass"})))
    assert [(e["code"], e["at"]) for e in graph.check(side)] == [("MISSING_GATE", "/publish")]


def test_mixed_unconditional_and_field_edges():
    """同一 from 的无条件边不能和字段条件/else 边并存；纯扇出、字段分支加 on_failure 都合法。"""
    m = {"kind": "model", "params": {"prompt": "找", "output_schema": {"type": "object",
                                                                    "properties": {"found": {"type": "boolean"}}}}}
    n = {"kind": "notify", "params": {"message": "m"}}
    base = {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"coarse": m, "crop": n, "notfound": n, "fix": n}}
    fanout = {**base, "nodes": {k: base["nodes"][k] for k in ("coarse", "crop", "notfound")},
              "edges": [{"from": "coarse", "to": "crop"}, {"from": "coarse", "to": "notfound"}]}
    assert graph.check(fanout) == []
    branch_fail = {**base, "edges": [{"from": "coarse", "to": "crop", "when": {"field": "found", "equals": True}},
                                     {"from": "coarse", "to": "notfound", "when": {"else": True}},
                                     {"from": "coarse", "to": "fix", "when": {"on_failure": True}}]}
    assert graph.check(branch_fail) == []
    plain_fail = {**base, "nodes": {k: base["nodes"][k] for k in ("coarse", "crop", "fix")},
                  "edges": [{"from": "coarse", "to": "crop"},
                                    {"from": "coarse", "to": "fix", "when": {"on_failure": True}}]}
    assert graph.check(plain_fail) == []
    mixed = {**base, "edges": [{"from": "coarse", "to": "crop"},
                               {"from": "coarse", "to": "fix", "when": {"field": "found", "equals": True}},
                               {"from": "coarse", "to": "notfound", "when": {"else": True}}]}
    assert types.validate("loop", mixed) == []
    errs = graph.check(mixed)
    assert [(e["code"], e["at"]) for e in errs] == [("MIXED_EDGES", "/edges/0")]
    assert "/edges/1" in errs[0]["message"] and "/edges/2" in errs[0]["message"]
    assert errs[0]["fix"].startswith("remove coarse crop")
    assert types.validate("catalog#/$defs/response/properties/errors/items", errs[0]) == []


@pytest.mark.parametrize("mode, missing", [("human", False), ("all_pass", True)])
def test_human_required_target_gate_counts_itself(mode, missing):
    loop = {"schema": "pulseloop.loop/2", "name": "self_gate",
            "nodes": {"approval": {"kind": "gate", "params": {"mode": mode}}},
            "edges": [], "boundary": {"human_required_before": ["approval"]}}
    assert not types.validate("loop", loop)
    errors = graph.check(loop)
    assert any(e["code"] == "MISSING_GATE" for e in errors) is missing

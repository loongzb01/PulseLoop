import copy
import json
import subprocess
import sys
from unittest.mock import patch

import pytest

from pulseloop.authoring import catalog, mutations, patterns
from pulseloop.interfaces import commands

pytestmark = pytest.mark.fast_contract


def test_remove_reports_bad_edge_and_preserves_loop():
    loop = {"schema": "pulseloop.loop/2", "name": "draft",
            "nodes": {"a": {"kind": "agent", "params": {"task": "a"}}}, "edges": [{}]}
    before = copy.deepcopy(loop)
    response = mutations.remove(loop, "a")
    assert not response["ok"] and response["errors"][0]["at"] == "/edges/0"
    assert loop == before


def test_mutation_rolls_back_even_if_final_response_raises(monkeypatch):
    loop = mutations.init("draft", "pipeline")["result"]
    before = copy.deepcopy(loop)

    def fail(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(mutations, "_respond", fail)
    with pytest.raises(KeyboardInterrupt):
        mutations.remove(loop, "extract")
    assert loop == before


def test_doctor_avoids_cycle_in_multihop_path():
    loop = {"schema": "pulseloop.loop/2", "name": "draft", "edges": [
        {"from": "a", "to": "b"}, {"from": "b", "to": "c"}],
        "nodes": {n: {"kind": "agent", "params": {"task": n}} for n in "abc"}}
    loop["nodes"]["a"]["params"]["task"] = "{{inputs.c.summary}}"
    error = next(e for e in mutations.validate(loop)["errors"] if e["code"] == "BAD_INPUT")
    assert error["fix"] == "explain"
    assert "方向冲突" in error["hint"] and "改引用" in error["hint"]


def test_doctor_repairs_retry_condition_without_dropping_continue():
    loop = {"schema": "pulseloop.loop/2", "name": "draft", "edges": [{"from": "a", "to": "j"}],
            "nodes": {"a": {"kind": "agent", "params": {"task": "改稿"}},
                      "j": {"kind": "judge", "params": {"prompt": "复核"},
                            "retry": {"mode": "continue", "from": "a", "max": 2,
                                      "when": {"field": "bad", "equals": "pass"}}}}}
    error = next(e for e in mutations.validate(loop)["errors"] if e["at"].startswith("/nodes/j/retry/when"))
    assert commands.run(loop, error["fix"])["ok"]
    assert loop["nodes"]["j"]["retry"] == {"from": "a", "max": 2, "mode": "continue",
                                          "when": {"field": "verdict", "equals": "block"}}
    assert mutations.validate(loop)["ok"]


@pytest.mark.parametrize("n", [1, 40, 98, 99, 100, 101, 160, 500])
def test_program_prefix_matches_exact_legacy_search(n):
    lines = ["元数据 与 ASCII 字符 ab", catalog._cmd("then a b")]
    blocks = [[f"program p{i:03}.node.yaml 名字 出flag", '值="甲 乙" ab'] for i in range(n)]
    for count in range(n, -1, -1):
        candidate = lines + [line for block in blocks[:count] for line in block]
        if remaining := n - count:
            candidate.append(f"另有 {remaining} 个程序未列出，用 catalog 的 dir 指向子目录")
        try:
            reference = catalog._finish(candidate, "测试")
        except (ValueError, AssertionError):
            continue
        break
    with patch.object(catalog, "_finish", wraps=catalog._finish) as finish:
        actual = catalog._finish_programs(lines, blocks, "测试")
    assert actual == reference
    assert finish.call_count <= 2


def test_catalog_prefix_counts_preserve_cross_line_quotes_and_command_markers():
    chunks = ["标题", '\nprogram "中文 空格', '\nprogram xyz"',
              '\n\x02then a b', '\nend\x03 结果', '\nprogram 一 二']
    expected = []
    text = ""
    for chunk in chunks:
        text += chunk
        rendered = catalog._render_lines([text])
        expected.append(catalog._token_units(rendered))
    assert [(a, b) for a, b, _ in catalog._prefix_units(chunks)] == expected

    lines = ["\x02标题a"]
    blocks = [["program 甲 乙 " * 30], ["program b"]]
    parsed = catalog._render_lines(lines + ["另有 2 个程序未列出，用 catalog 的 dir 指向子目录"])
    with patch.object(catalog, "TOKEN_LIMIT", catalog.token_count(parsed)):
        assert catalog._finish_programs(lines, blocks, "测试") == parsed


def test_budget_is_enforced_under_python_optimized_mode():
    script = """
import json
from pulseloop.authoring import catalog as C
entries = [
    {"node_file": f"p{i:03}.node.yaml", "description": "检验单个记录的状态并转换格式",
     "params": [], "params_schema": {"type": "object"}, "output_fields": ["value"]}
    for i in range(160)
]
def measure(catalog):
    result = {}
    for part in C.PARTS:
        try:
            text = C.render(catalog, part)
            result[part] = [C.token_count(text), text.count("个程序未列出")]
        except (ValueError, AssertionError) as exc:
            result[part] = type(exc).__name__, str(exc)
    return result
print(json.dumps([measure(C.build({}, entries)), measure(C.build({
    "channels": [{"name": "long", "help": "说明" * 1200}],
    "backends": [{"name": "local", "help": "说明" * 1200, "models": ["one"],
                  "default_model": "one", "read_only_capable": True}],
}, []))]))
"""
    def measure(*flags):
        return json.loads(subprocess.check_output([sys.executable, *flags, "-c", script], text=True))

    normal = measure()
    optimized = measure("-O")
    assert optimized == normal
    programs, large_meta = optimized
    assert all(0 < size <= 2000 for size, _ in programs.values())
    assert programs["design"][1] == programs["fill"][1] == 1
    assert all(kind.endswith("Error") and kind != "AssertionError" and "超过 2000" in msg
               for kind, msg in large_meta.values())


@pytest.mark.parametrize("change", [
    lambda l: mutations.add(l, "gate", "new"),
    lambda l: mutations.remove(l, "a"),
    lambda l: mutations.set(l, "a", "params.task", "updated"),
    lambda l: mutations.set_publish(l, to="other"),
    lambda l: mutations.declare_var(l, "v"),
    lambda l: patterns.then(l, "a", "b"),
    lambda l: patterns.branch(l, "a", "b", "c"),
    lambda l: patterns.retry(l, "a", "a", 1),
    lambda l: patterns.fanout(l, "a", ["b", "c"], "d"),
    lambda l: mutations.set(l, "iteration", "max_rounds", 2),
    lambda l: mutations.set(l, "boundary", "network", True),
    lambda l: mutations.set_iteration(l, max_rounds=2),
    lambda l: mutations.set_boundary(l, network=True),
], ids=["add", "remove", "set", "publish", "var", "then", "branch", "retry", "fanout",
        "set-iteration", "set-boundary", "iterate", "boundary"])
def test_j2_failure_after_write_restores_existing_references(change, monkeypatch):
    loop = {"schema": "pulseloop.loop/2", "name": "test",
            "nodes": {n: {"kind": "agent", "params": {"task": n}} for n in "abcd"},
            "edges": [], "vars": {}, "publish": {"to": "main"}, "iteration": {"max_rounds": 1},
            "boundary": {"network": False}}
    held = {k: obj for k, obj in loop.items() if isinstance(obj, (dict, list))}
    node, params = loop["nodes"]["a"], loop["nodes"]["a"]["params"]
    before = copy.deepcopy(loop)
    respond = mutations._respond

    def fail_after_write(current, result, errors=None):
        if current != before:
            assert errors is None
            raise ArithmeticError("after write")
        return respond(current, result, errors)  # fanout 先检查参数

    monkeypatch.setattr(mutations, "_respond", fail_after_write)
    with pytest.raises(ArithmeticError, match="after write"):
        change(loop)
    assert loop == before
    assert all(loop[key] is obj and obj == before[key] for key, obj in held.items())
    assert loop["nodes"]["a"] is node and node["params"] is params


def test_j2_structured_failure_and_success_retain_aliases():
    loop = mutations.init("draft", "pipeline")["result"]
    edges, nodes = loop["edges"], loop["nodes"]
    before = copy.deepcopy(loop)
    undo = patterns.then(loop, edges[0]["to"], edges[0]["from"])
    assert not undo["ok"] and any(e["code"] == "CYCLE" for e in undo["errors"])
    assert loop == before and loop["edges"] is edges
    assert mutations.add(loop, "gate", "review")["ok"]
    assert nodes is loop["nodes"] and "review" in nodes

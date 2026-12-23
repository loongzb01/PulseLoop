"""doctor：每个 graph 错误码至少一条用例，message 是中文人话，fix 以命令名开头且该命令在
.agent/commands.yaml 里。schema 错误同样形状，at 用 JSON pointer。
"""
import copy
import json
import re
from pathlib import Path

import pytest

from pulseloop.authoring import doctor, mutations as M
from pulseloop.kernel import graph, types

pytestmark = pytest.mark.fast_contract

ROOT = Path(__file__).resolve().parents[2]
import yaml

COMMANDS = {c["name"] for c in yaml.safe_load((ROOT / ".agent" / "commands.yaml").read_text())["commands"]}


def _chinese(s):
    return re.search(r"[一-鿿]", s)


def _gate(**params):
    return {"kind": "gate", "params": params} if params else {"kind": "gate"}


def _program(**params):
    return {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["ls"], **params}}


# 每个 graph 错误码一个触发 loop（只需过 graph.check 的输入假设，不必整体合法）
CASES = {
    "EMPTY": {"nodes": {}, "edges": []},
    "UNKNOWN_NODE": {"nodes": {"a": _gate()}, "edges": [{"from": "a", "to": "b"}]},
    "SELF_LOOP": {"nodes": {"a": _gate()}, "edges": [{"from": "a", "to": "a"}]},
    "DUPLICATE_EDGE": {"nodes": {"a": _gate(), "b": _gate()},
                       "edges": [{"from": "a", "to": "b"}, {"from": "a", "to": "b"}]},
    "ORPHAN_ELSE": {"nodes": {"a": _gate(), "b": _gate()},
                    "edges": [{"from": "a", "to": "b", "when": {"else": True}}]},
    "MULTIPLE_ON_FAILURE": {"nodes": {"a": _program(), "b": _gate(), "c": _gate()},
                            "edges": [{"from": "a", "to": "b", "when": {"on_failure": True}},
                                      {"from": "a", "to": "c", "when": {"on_failure": True}}]},
    "BAD_FIELD": {"nodes": {"a": {"kind": "check", "params": {"provider": "tests"}}, "b": _gate()},
                  "edges": [{"from": "a", "to": "b", "when": {"field": "verdict", "equals": "pass"}}]},
    "BAD_VALUE": {"nodes": {"a": {"kind": "check", "params": {"provider": "tests"}}, "b": _gate()},
                  "edges": [{"from": "a", "to": "b", "when": {"field": "status", "equals": "maybe"}}]},
    "BAD_CONDITION": {"nodes": {"a": _program(), "b": {**_program(), "retry": {"from": "a", "max": 1, "when": {"else": True}}}},
                      "edges": [{"from": "a", "to": "b"}]},
    "CYCLE": {"nodes": {"a": _gate(), "b": _gate()},
              "edges": [{"from": "a", "to": "b"}, {"from": "b", "to": "a"}]},
    "UNREACHABLE": {"nodes": {"a": _gate(), "b": _gate(), "c": _gate(), "d": _gate()},
                    "edges": [{"from": "a", "to": "b"}, {"from": "c", "to": "d"}, {"from": "d", "to": "c"}]},
    "ISOLATED": {"nodes": {"a": _gate(), "b": _gate()}, "edges": []},
    "RETRY_NOT_ANCESTOR": {"nodes": {"a": _program(), "b": _program(),
                                     "c": {**_program(), "retry": {"from": "a", "max": 1}}},
                           "edges": [{"from": "a", "to": "b"}]},
    "BAD_SESSION": {"nodes": {"src": _program(),
                              "n": {"kind": "agent", "params": {"task": "t", "session_from": "src"}}},
                    "edges": [{"from": "src", "to": "n"}]},
    # A1-2（retry-continue）：接着改只能回到 agent
    "CONTINUE_NOT_AGENT": {"nodes": {"a": _program(), "b": {**_program(), "retry": {"from": "a", "max": 1, "mode": "continue"}}},
                           "edges": [{"from": "a", "to": "b"}]},
    "WRITE_PATHS_OUTSIDE": {"nodes": {"a": {"kind": "agent", "params": {"task": "t", "write_paths": ["etc/"]}}},
                            "edges": [], "boundary": {"write_paths": ["src/"]}},
    "NETWORK_CONFLICT": {"nodes": {"a": _program(network=True)}, "edges": [],
                         "boundary": {"network": False}},
    "UNDECLARED_VAR": {"nodes": {"a": {"kind": "agent", "params": {"task": "{{vars.x}}"}}}, "edges": []},
    "BAD_INPUT": {"nodes": {"a": _gate(), "b": _gate(prompt="{{inputs.zz}}")},
                  "edges": [{"from": "a", "to": "b"}]},
    "BAD_TEMPLATE": {"nodes": {"a": _gate(prompt="{{foo}}")}, "edges": []},
    "NOT_JUDGE": {"nodes": {"a": _program()}, "edges": [], "iteration": {"accept": {"judge": "a"}}},
    "UNKNOWN_METRIC": {"nodes": {"a": _gate()}, "edges": [],
                       "iteration": {"accept": "builtin:improve --metric m"}},
    "BAD_PRECONDITION": {"nodes": {"a": _program()}, "edges": [],
                         "iteration": {"reentry": {"precondition": "a"}}},
    "MISSING_GATE": {"nodes": {"a": _program(), "b": {**_program(), "retry": {"from": "a", "max": 1}}},
                     "edges": [{"from": "a", "to": "b"}],
                     "boundary": {"human_required_before": ["b"]}},
    # K 线 B-08：指标重名
    "DUPLICATE_METRIC": {"nodes": {"a": _program()}, "edges": [],
                         "iteration": {"metrics": [{"name": "v", "from": "a.x"}, {"name": "v", "from": "a.y", "goal": "min"}]}},
}


@pytest.mark.parametrize("code", sorted(CASES))
def test_every_graph_code_gets_human_message_and_command_fix(code):
    loop = {"schema": "pulseloop.loop/2", "name": "t", **CASES[code]}
    errs = [e for e in graph.check(loop) if e["code"] == code]
    assert errs, f"构造的 loop 没触发 {code}"
    t = doctor.translate(loop, errs[0])
    assert set(t) - {"hint"} == {"code", "message", "at", "fix"}
    assert _chinese(t["message"]), t["message"]
    assert t["fix"].split(" ")[0] in COMMANDS, t["fix"]


def test_graph_code_set_is_closed_under_doctor():
    """graph 能出的每个 code 都要有翻译（以防 kernel 加了新码这里没跟上）。"""
    known = set(doctor._FIX)
    for code in CASES:
        assert code in known


def test_schema_errors_same_shape_with_json_pointer():
    loop = {"schema": "pulseloop.loop/2", "name": "x", "edges": [],
            "nodes": {"a": {"kind": "agent", "params": {}}}}
    errs = doctor.schema_errors(types.validate("loop", loop))
    assert errs
    for e in errs:
        assert set(e) == {"code", "message", "at", "fix", "hint"}
        assert e["code"].startswith("SCHEMA_")
        assert e["at"] == "" or e["at"].startswith("/")
        assert _chinese(e["message"]), e["message"]
    assert any(e["at"] == "/nodes/a/params" and "task" in e["message"] for e in errs)


def test_validate_command_returns_translated_errors():
    loop = M.init("t")["result"]
    M.add(loop, "check", "a", params={"provider": "tests"})
    M.add(loop, "gate", "b")
    resp = M.validate(loop)
    assert not resp["ok"]
    iso = [e for e in resp["errors"] if e["code"] == "ISOLATED"]
    assert iso and _chinese(iso[0]["message"])
    assert iso[0]["fix"].split(" ")[0] in COMMANDS
    assert not types.validate("response", resp)


@pytest.fixture(autouse=True)
def _isolated_cli(tmp_path, monkeypatch):
    """fix 经真实 CLI 入口执行：组目录时不去跑本机 dsh、HOME 指到临时目录。"""
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "no-dsh"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _cli(words):
    import io
    from contextlib import redirect_stderr, redirect_stdout

    from pulseloop.interfaces import cli

    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        cli.main(words)
    return json.loads(out.getvalue())


def _run_full_fix(loop, fix):
    """E-10：照 fix 真跑——loop 落盘，每一步（"，再 " 连接的多步）交给真实 CLI 入口 `pulseloop <命令> --loop 文件`，
    每步都要 ok；只读查询（catalog、explain）不许改文件。跑完把文件读回 loop。"""
    import shlex
    import tempfile

    from pulseloop.interfaces import cli, commands

    command, _ = cli.split_command(fix, set(commands.specs()))
    assert command, fix
    path = Path(tempfile.mkdtemp()) / "loop.json"
    path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    for step in command.split("，再 "):
        before = path.read_bytes()
        response = _cli(shlex.split(step) + ["--loop", str(path)])
        assert response["ok"], (step, response)
        if step.split()[0] in {"catalog", "explain"}:
            assert path.read_bytes() == before, step
    loop.clear()
    loop.update(json.loads(path.read_text(encoding="utf-8")))
    return response


# 24 个图错误样例里 fix 是修复命令的 11 个、是只读查询的 13 个（E-10 改成真跑之后结论不变；
# DUPLICATE_METRIC 是 K 线 B-08 的新码，fix 是可执行的改名 set，合并 K、O 两线时补进来；
# CONTINUE_NOT_AGENT 是 retry-continue 的新码，fix 是去掉 mode 的 set，补进修复一边）
REPAIRS = {"BAD_CONDITION", "BAD_SESSION", "CONTINUE_NOT_AGENT", "CYCLE", "DUPLICATE_EDGE", "DUPLICATE_METRIC", "MISSING_GATE",
           "MULTIPLE_ON_FAILURE", "NETWORK_CONFLICT", "SELF_LOOP", "UNDECLARED_VAR", "WRITE_PATHS_OUTSIDE"}


def test_fix_partition_into_repairs_and_queries_is_unchanged():
    kinds = {}
    for code in CASES:
        loop = {"schema": "pulseloop.loop/2", "name": "t", **copy.deepcopy(CASES[code])}
        fix = doctor.translate(loop, next(e for e in graph.check(loop) if e["code"] == code))["fix"]
        kinds[code] = "query" if fix.split()[0] in {"catalog", "explain"} else "repair"
    assert {c for c, k in kinds.items() if k == "repair"} == REPAIRS
    assert sum(k == "query" for k in kinds.values()) == 13


def test_E10_top_level_schema_fix_runs_through_the_real_cli(tmp_path):
    """E 线 edges.py 的形状：schema 版本错的文件，validate 给的 fix 照做（经真实 CLI）不再得到 SCHEMA 错误；
    hint 写明要改成的值。"""
    loop = M.init("demo", "coding")["result"]
    loop["schema"] = "pulseloop.loop/1"
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(loop), encoding="utf-8")
    import shlex

    errors = _cli(["validate", "--loop", str(path)])["errors"]
    assert [e["code"] for e in errors] == ["SCHEMA_CONST"]
    assert '"pulseloop.loop/2"' in errors[0]["hint"]
    for error in errors:
        response = _cli(shlex.split(error["fix"]) + ["--loop", str(path)])
        assert response["ok"] and not any(e["code"].startswith("SCHEMA") for e in response["errors"]), response


@pytest.mark.parametrize("code", sorted(CASES))
def test_fix_is_executable_and_never_makes_it_worse(code):
    """审计要求：照 fix 执行一次，loop 必须变合法或至少不变差（valid 不从真变假、错误不变多）。"""
    loop = {"schema": "pulseloop.loop/2", "name": "t", **copy.deepcopy(CASES[code])}
    before = graph.check(loop)
    err = next(e for e in before if e["code"] == code)
    fix = doctor.translate(loop, err)["fix"]
    from pulseloop.interfaces import commands

    _run_full_fix(loop, fix)
    validated = commands.run(loop, "validate")
    if fix.split()[0] not in {"catalog", "explain"}:
        assert code not in {error["code"] for error in validated["errors"]}
    after = graph.check(loop)
    valid_before = not before
    assert not (valid_before and after), "summary.valid 不许从真变假"
    assert len(after) <= len(before), f"{code}: {fix} 执行后错误变多了：{[e['code'] for e in after]}"


def test_missing_gate_at_publish_fix_is_executable():
    """publish.require_human 的 MISSING_GATE（at=/publish，kernel 支线加的检查）：
    fix 是在末端节点后加 human gate 并接上，照着执行后图保持合法。"""
    loop = {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"a": _program(), "b": {**_program(), "ends": "success"}},
            "edges": [{"from": "a", "to": "b"}],
            "publish": {"to": "main"}}
    err = {"code": "MISSING_GATE", "at": "/publish",
           "message": "publish 要求每条成功路径经过 mode=human 的 gate", "fix": ""}
    fix = doctor.translate(loop, err)["fix"]
    assert fix.split(" ")[0] in COMMANDS
    assert fix.startswith("add gate approve --mode human")
    assert "then b approve" in fix and "set b.ends null" in fix and "set approve.ends success" in fix
    _run_full_fix(loop, fix)
    from pulseloop.interfaces import commands

    assert commands.run(loop, "validate")["ok"]
    assert not graph.check(loop), [e["code"] for e in graph.check(loop)]
    assert loop["nodes"]["approve"].get("ends") == "success" and "ends" not in loop["nodes"]["b"]
    # 已有 approve 节点时换个不冲突的 id
    loop2 = {"schema": "pulseloop.loop/2", "name": "t",
             "nodes": {"a": _program(), "approve": _gate(mode="human")},
             "edges": [], "publish": {"to": "main"}}
    fix2 = doctor.translate(loop2, err)["fix"]
    assert fix2.startswith("add gate approve_publish --mode human")


def test_bad_session_fix_uses_params_path_and_null_delete():
    """审计场景：session_from 的 fix 要给出合法路径 params.session_from，且说明怎么删。"""
    loop = {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"src": _program(),
                      "n": {"kind": "agent", "params": {"task": "t", "session_from": "src"}}},
            "edges": [{"from": "src", "to": "n"}]}
    err = next(e for e in graph.check(loop) if e["code"] == "BAD_SESSION")
    fix = doctor.translate(loop, err)["fix"]
    assert "set n.params.session_from null" in fix
    from pulseloop.interfaces import commands

    _run_full_fix(loop, fix)
    assert commands.run(loop, "validate")["ok"]
    assert not graph.check(loop)


@pytest.mark.parametrize("mode, missing", [("human", False), ("all_pass", True)])
def test_human_required_target_can_itself_be_human_gate(mode, missing):
    loop = M.init("gates")["result"]
    assert M.add(loop, "gate", "approval", params={"mode": mode})["ok"]
    response = M.set_boundary(loop, human_required_before=["approval"])
    assert response["ok"]
    errors = M.validate(loop)["errors"]
    assert any(e["code"] == "MISSING_GATE" for e in errors) is missing
    assert response["summary"]["valid"] is not missing


@pytest.mark.parametrize("command, expected", [
    ("boundary --on-violation ignore", {"on_violation": "ask"}),
    ("iterate --max-rounds 0", {"max_rounds": 1}),
    ("set a.params.mode unknown", {"mode": "all_pass"}),
])
def test_schema_fix_runs_through_real_command_parser(command, expected):
    from pulseloop.interfaces import commands

    loop = M.init("fixes")["result"]
    assert M.add(loop, "gate", "a")["ok"]
    before = copy.deepcopy(loop)
    response = commands.run(loop, command)
    assert not response["ok"] and loop == before
    assert not types.validate("response", response)
    for error in response["errors"]:
        assert error["code"].startswith("SCHEMA_")
        assert error["hint"] and "<" not in error["fix"]
        fixed = commands.run(loop, error["fix"])
        assert fixed["ok"] and fixed["summary"]["valid"], (error, fixed)
    target = (loop["boundary"] if command.startswith("boundary") else
              loop["iteration"] if command.startswith("iterate") else loop["nodes"]["a"]["params"])
    assert all(target[k] == v for k, v in expected.items())


def test_schema_fix_removes_unknown_key_without_prose():
    from pulseloop.interfaces import commands

    loop = M.init("fixes")["result"]
    M.add(loop, "gate", "a")
    loop["boundary"] = {"bogus": 1}
    error = M.validate(loop)["errors"][0]
    assert error["fix"] == "set boundary.bogus null"
    assert error["hint"]
    assert commands.run(loop, error["fix"])["ok"]
    assert M.validate(loop)["ok"]


def test_schema_ambiguous_value_uses_executable_lookup_with_hint():
    from pulseloop.interfaces import commands

    loop = M.init("fixes")["result"]
    M.add(loop, "gate", "a")
    response = commands.run(loop, "boundary --write-paths /absolute")
    error = response["errors"][0]
    before = copy.deepcopy(loop)
    assert error["fix"] == "catalog"
    assert "/boundary/write_paths/0" in error["hint"]
    assert commands.parse(error["fix"])[0] == "catalog"   # R4：catalog 由 cli/mcp 执行，这里只核对可解析
    assert loop == before


def _check_node(retry=None):
    node = {"kind": "check", "params": {"provider": "tests"}}
    if retry:
        node["retry"] = retry
    return node


def _agent(task="t", **params):
    return {"kind": "agent", "params": {"task": task, **params}}


def _retry_chain(when):
    return {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"engineer": _agent(), "tests": _check_node({"from": "engineer", "max": 2, "when": when})},
            "edges": [{"from": "engineer", "to": "tests"}]}


@pytest.mark.parametrize("when", [{"field": "verdict", "equals": "block"}, {"field": "status", "equals": "super"}])
def test_retry_when_bad_field_and_value_fix_is_full_retry_command(when):
    """D1：retry.when 的字段/取值不合法时，fix 不是 branch（不碰 retry.when），而是保留
    原 from/max 的完整 retry 命令；照做后原错误消失。"""
    from pulseloop.interfaces import commands

    loop = _retry_chain(when)
    err = next(e for e in graph.check(loop) if e["code"] in ("BAD_FIELD", "BAD_VALUE") and "/retry/when" in e["at"])
    fix = doctor.translate(loop, err)["fix"]
    assert fix.startswith("retry tests --from engineer --max 2 --when status=warn"), fix
    assert not fix.startswith("branch")
    resp = commands.run(loop, re.split(r"[，；（]", fix)[0].strip())
    assert resp["ok"], resp
    assert not [e for e in graph.check(loop) if e["code"] in ("BAD_FIELD", "BAD_VALUE") and "/retry/when" in e["at"]]


def test_bad_field_on_fixed_output_kind_lists_declared_fields():
    """D2：agent/check/judge/gate/notify 的输出形状固定、没有 output_schema 可声明；
    fix 列出已声明字段并给可执行的换字段命令，不再建议声明 output_schema。"""
    from pulseloop.interfaces import commands

    loop = {"schema": "pulseloop.loop/2", "name": "t", "nodes": {"engineer": _agent()}, "edges": [],
            "iteration": {"max_rounds": 2, "metrics": [{"name": "m", "from": "engineer.nope_field"}]}}
    err = next(e for e in graph.check(loop) if e["code"] == "BAD_FIELD")
    translated = doctor.translate(loop, err)
    fix, hint = translated["fix"], translated["hint"]      # A-06：说明在 hint，fix 只留命令
    assert "output_schema.properties" not in fix + hint and "里声明" not in fix + hint, translated
    assert fix == "set iteration.metrics.0.from engineer.summary", fix
    assert "没有 output_schema 可声明" in hint, hint
    assert "summary、changed_files、session_id" in hint, hint
    resp = commands.run(loop, re.split(r"[，；（]", fix)[0].strip())
    assert resp["ok"], resp
    assert not [e for e in graph.check(loop) if e["code"] == "BAD_FIELD"]


def test_bad_field_edge_condition_on_fixed_kind_suggests_declared_field():
    """D2：条件边引用 agent 未声明字段时，fix 是换已声明字段的 branch，不是 output_schema。"""
    loop = {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"engineer": _agent(), "b": _gate()},
            "edges": [{"from": "engineer", "to": "b", "when": {"field": "nope", "equals": 1}}]}
    err = next(e for e in graph.check(loop) if e["code"] == "BAD_FIELD")
    fix = doctor.translate(loop, err)["fix"]
    assert fix == "catalog"
    hint = doctor.translate(loop, err)["hint"]
    assert "没有 output_schema 可声明" in hint
    assert "session_id" in hint
    assert "summary" in hint


def test_bad_field_on_program_keeps_output_schema_hint():
    """D2：program/model 的输出由 params.output_schema 决定，声明写法仍然有效。"""
    loop = {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"p": {**_program(), "params": {"argv": ["ls"], "output_schema": {
                "type": "object", "properties": {"found": {"type": "boolean"}},
                "additionalProperties": False}}}},
            "edges": [], "iteration": {"metrics": [{"name": "m", "from": "p.missing"}]}}
    err = next(e for e in graph.check(loop) if e["code"] == "BAD_FIELD")
    translated = doctor.translate(loop, err)
    assert translated["fix"] == "catalog"
    assert "output_schema" in translated["hint"]


def _publish_chain(extra_nodes=None):
    nodes = {"engineer": _agent(), "tests": _check_node({"from": "engineer", "max": 2}),
             "review": {"kind": "judge", "params": {"prompt": "p"}},
             "approve": {**_gate(mode="human"), "ends": "success"}}
    nodes.update(extra_nodes or {})
    return {"schema": "pulseloop.loop/2", "name": "t", "nodes": nodes,
            "edges": [{"from": "engineer", "to": "tests"},
                      {"from": "tests", "to": "review", "when": {"field": "status", "in": ["pass", "warn"]}},
                      {"from": "review", "to": "approve", "when": {"field": "verdict", "equals": "pass"}}],
            "publish": {"to": "main"}}


def test_missing_gate_at_publish_fix_covers_message_named_bare_nodes():
    """D3：at=/publish 的 MISSING_GATE，message 点名的 bare 节点（孤立/不可达的成功叶）必须
    被 fix 逐一接住，照做后错误消失。"""
    loop = _publish_chain({"lonely": _agent("x")})
    err = next(e for e in graph.check(loop) if e["code"] == "MISSING_GATE" and e["at"] == "/publish")
    assert "lonely" in err["message"] and "approve" not in err["message"].split("成功路径")[0].split("到")[-1]
    fix = doctor.translate(loop, err)["fix"]
    gate = "approve_publish" if "approve" in loop["nodes"] else "approve"
    assert f"then lonely {gate}" in fix, fix
    _run_full_fix(loop, fix)
    from pulseloop.interfaces import commands

    assert "MISSING_GATE" not in {e["code"] for e in commands.run(loop, "validate")["errors"]}
    assert not [e for e in graph.check(loop) if e["code"] == "MISSING_GATE"]


def test_missing_gate_at_publish_fix_covers_all_named_bare_nodes():
    """D3：多个 bare 终点时 message 全列、fix 全部接上。"""
    loop = _publish_chain({"lonely": _agent("x"), "ghost": _agent("y")})
    err = next(e for e in graph.check(loop) if e["code"] == "MISSING_GATE" and e["at"] == "/publish")
    assert "lonely、ghost" in err["message"], err["message"]
    fix = doctor.translate(loop, err)["fix"]
    assert "then lonely approve_publish" in fix and "then ghost approve_publish" in fix, fix
    _run_full_fix(loop, fix)
    from pulseloop.interfaces import commands

    assert "MISSING_GATE" not in {e["code"] for e in commands.run(loop, "validate")["errors"]}
    assert not [e for e in graph.check(loop) if e["code"] == "MISSING_GATE"]


def test_bad_input_fix_uses_punctuation_separator_and_executes():
    """D4：BAD_INPUT 的 fix 用 "，" 分隔命令与解释，切出的前缀可被真实解析器执行且错误消失。"""
    from pulseloop.interfaces import commands

    loop = {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"zz": _gate(), "a": _gate(), "b": _gate(prompt="{{inputs.zz}}")},
            "edges": [{"from": "a", "to": "b"}]}
    err = next(e for e in graph.check(loop) if e["code"] == "BAD_INPUT")
    translated = doctor.translate(loop, err)
    fix = translated["fix"]
    assert fix == "then zz b" and translated["hint"] == "让 b 读得到 zz 的输出", translated   # A-06：创建层就拆好
    resp = commands.run(loop, re.split(r"[，；（]", fix)[0].strip())
    assert resp["ok"], resp
    assert not [e for e in graph.check(loop) if e["code"] == "BAD_INPUT"]


def test_mixed_edges_fix_prefix_is_executable():
    """D4：MIXED_EDGES 的 fix（graph 原文透传）用 "，" 分隔，第一条命令照做后冲突消失。"""
    from pulseloop.interfaces import commands

    loop = {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"coarse": _program(), "crop": _program(), "fix": _program()},
            "edges": [{"from": "coarse", "to": "crop"},
                      {"from": "coarse", "to": "fix", "when": {"field": "found", "equals": True}}]}
    err = next(e for e in graph.check(loop) if e["code"] == "MIXED_EDGES")
    translated = doctor.translate(loop, err)
    fix = translated["fix"]
    assert fix == "remove coarse crop" and translated["hint"], translated   # A-06：说明在 hint
    resp = commands.run(loop, re.split(r"[，；（]", fix)[0].strip())
    assert resp["ok"], resp
    assert not [e for e in graph.check(loop) if e["code"] == "MIXED_EDGES"]


def test_bad_session_fix_prefers_null_delete():
    """D5：session_from 指向下游节点时，直接 then 必成环；首选 fix 是可执行的撤销写法。"""
    from pulseloop.interfaces import commands

    loop = {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"engineer": _agent(session_from="review"), "tests": _check_node({"from": "engineer", "max": 2}),
                      "review": {"kind": "judge", "params": {"prompt": "p"}}},
            "edges": [{"from": "engineer", "to": "tests"},
                      {"from": "tests", "to": "review", "when": {"field": "status", "in": ["pass", "warn"]}}]}
    err = next(e for e in graph.check(loop) if e["code"] == "BAD_SESSION")
    fix = doctor.translate(loop, err)["fix"]
    assert fix.startswith("set engineer.params.session_from null"), fix
    assert "then review engineer" not in re.split(r"[，；（]", fix)[0]
    resp = commands.run(loop, re.split(r"[，；（]", fix)[0].strip())
    assert resp["ok"], resp
    assert not [e for e in graph.check(loop) if e["code"] == "BAD_SESSION"]

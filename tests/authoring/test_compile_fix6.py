"""第六轮 O 线（compile-fix6）在 authoring 层的回归：每条测试名带审计编号。"""
from copy import deepcopy

import pytest

from pulseloop.authoring import catalog as C
from pulseloop.authoring.compile import UNDECIDED, check_args_errors, compile, fill
from tests.authoring.test_catalog import _real_installed
from tests.authoring.test_compile import spec, step

pytestmark = pytest.mark.fast_contract


def real_catalog():
    return C.build(_real_installed(), [])


def check_step(provider):
    return step("a", "check", **{"with": {"provider": provider}})


def design(*steps, verify="检查"):
    source = spec(*steps)
    source["verify"] = verify
    return source


def args_hole(result):
    return next(h for h in result.holes if h["path"] == "params.args")


# ---- E-01 check 的参数洞与创建期校验按所选检查器登记的参数说明 ----

def test_E01_check_hole_hint_and_prefill_follow_the_selected_provider():
    cat = real_catalog()
    tests = args_hole(compile(design(check_step("tests")), cat))
    assert tests["prefill"] == {"command": UNDECIDED}
    assert "command" in tests["hint"] and "argv" in tests["hint"] and "只填一个" in tests["hint"]
    script = args_hole(compile(design(check_step("script")), cat))
    assert script["prefill"] == {"argv": [UNDECIDED]}
    assert "node_file" in script["hint"] and "command" not in script["hint"] and "command" not in script["prefill"]
    aig = args_hole(compile(design(check_step("aig")), cat))
    assert aig["prefill"] == {}        # 登记里没有必填与二选一：什么都不预填


@pytest.mark.parametrize("provider,args,ok", [
    ("tests", {}, False), ("tests", {"command": "pytest -q"}, True), ("tests", {"argv": ["pytest"]}, True),
    ("tests", {"command": "pytest", "argv": ["pytest"]}, False),
    ("script", {}, False), ("script", {"node_file": "c.node.yaml"}, True), ("script", {"argv": ["./c"]}, True),
    ("script", {"argv": ["./c"], "node_file": "c.node.yaml"}, False), ("aig", {}, True),
])
def test_E01_check_args_required_and_one_of_are_checked_at_creation(provider, args, ok):
    cat = real_catalog()
    result = compile(design(check_step(provider)), cat)
    loop = result.loop
    assert fill(loop, result.holes, "a", "params.args", args, cat) == []
    errors = check_args_errors(loop, cat)
    assert (errors == []) is ok, errors
    if not ok:
        assert [(e["code"], e["at"], e["fix"]) for e in errors] == [("CHECK_ARGS", "a.params.args", "catalog")]
        assert provider in errors[0]["message"] and errors[0]["hint"]


def test_E01_required_flag_from_registration_is_enforced():
    """登记 required=true 的参数缺了也拒绝（测试夹具里的 tests 只有必填 command）。"""
    cat = C.build({"providers": [{"name": "tests", "help": "跑测试命令",
                                  "args": [{"name": "command", "required": True, "type": "string", "help": "测试命令"}]}]}, [])
    result = compile(design(check_step("tests")), cat)
    assert args_hole(result)["prefill"] == {"command": UNDECIDED}
    loop = deepcopy(result.loop)
    loop["nodes"]["a"]["params"]["args"] = {}
    assert [e["code"] for e in check_args_errors(loop, cat)] == ["CHECK_ARGS"]
    assert check_args_errors(loop, None) == []          # 没有 catalog（没有登记）就不核对


def test_E01_switching_provider_in_fill_switches_the_args_hole():
    cat = real_catalog()
    result = compile(design(step("a", "check")), cat)   # provider 是洞，预填 tests
    assert args_hole(result)["prefill"] == {"command": UNDECIDED}
    assert fill(result.loop, result.holes, "a", "params.provider", "script", cat) == []
    hole = args_hole(result)
    assert hole["prefill"] == {"argv": [UNDECIDED]} and "command" not in hole["hint"]
    assert result.loop["nodes"]["a"]["params"]["args"] == {"argv": [UNDECIDED]}


# ---- E-04 程序引用只认契约定义的位置 ----

def _contract_program_positions():
    """从 contracts/loop.schema.json 推出 iteration 里的程序引用位置（JSON pointer 模板，数组下标写 *）：
    枚举 $defs/user_program 的全部 $ref 使用点（含经 $defs/rule 的间接使用），properties/X → /X，items → /*，
    oneOf/anyOf/allOf 分支不占路径；使用点在别的 $defs 里时接上那个 $def 自己的使用位置。"""
    import json as _json
    from pathlib import Path as _Path
    schema = _json.loads((_Path(__file__).parents[2] / "contracts" / "loop.schema.json").read_text())
    uses = {}

    def walk(node, path):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                uses.setdefault(ref.split("/")[-1], []).append(path)
            for key, value in node.items():
                walk(value, path + [key])
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, path + [str(i)])

    walk(schema, [])

    def pointer(parts):
        out, i = "", 0
        while i < len(parts):
            if parts[i] == "properties":
                out += "/" + parts[i + 1]; i += 2
            elif parts[i] == "items":
                out += "/*"; i += 1
            elif parts[i] in ("oneOf", "anyOf", "allOf"):
                i += 2
            else:
                raise AssertionError(f"推不出的 schema 路径段 {parts[i]!r}：{parts}")
        return out

    def positions(name, seen=()):
        assert name not in seen, f"$defs 循环引用 {name}"
        found = set()
        for path in uses.get(name, []):
            if path[:1] == ["$defs"]:
                found |= {outer + pointer(path[2:]) for outer in positions(path[1], seen + (name,))}
            else:
                found.add(pointer(path))
        return found

    return positions("user_program")


def test_E04_reference_holders_are_exactly_the_contract_positions():
    """reference_holders 与契约一致：iteration 部分从 loop.schema.json 推出（契约加了规则槽位这里就红），
    节点部分是 program 的 params 与 check 的 params.args 两个节点位置。"""
    import re
    from pulseloop.authoring import programs
    expected = _contract_program_positions() | {"/nodes/*/params", "/nodes/*/params/args"}
    assert "/iteration/restart/when/*/program" in expected          # O2：漏过的槽位
    ref = {"node_file": "r.node.yaml"}
    nodes = {
        "p": {"kind": "program", "params": {"node_file": "p.node.yaml", "args": {"node_file": "illustration.svg"}}},
        "c": {"kind": "check", "params": {"provider": "script", "args": {"node_file": "c.node.yaml",
                                                                         "args": {"node_file": "x.svg"}}}},
        "t": {"kind": "check", "params": {"provider": "tests", "args": {"command": "pytest"}}},
        "m": {"kind": "model", "params": {"prompt": "p", "output_schema": {"properties": {"node_file": {"type": "string"}}}}}}
    vars_ = {"node_file": {"default": "v.svg"}}

    def fill_every(accept):
        return {"nodes": deepcopy(nodes), "vars": deepcopy(vars_),
                "iteration": {"decide": dict(ref), "accept": accept, "exit": ["builtin:budget", {"program": dict(ref)}],
                              "pause": [{"program": dict(ref)}],
                              "restart": {"from": {"program": dict(ref)}, "when": ["builtin:stall 2", {"program": dict(ref)}]}}}

    single, listed = fill_every({"program": dict(ref)}), fill_every([{"program": dict(ref)}])
    got = {re.sub(r"/(?:\d+|[pc])(?=/|$)", "/*", at) for loop in (single, listed) for at, _ in programs.reference_holders(loop)}
    assert got == expected
    assert [at for at, _ in programs.reference_holders(single)] == [
        "/nodes/p/params", "/nodes/c/params/args", "/iteration/decide", "/iteration/accept/program",
        "/iteration/exit/1/program", "/iteration/pause/0/program", "/iteration/restart/when/1/program",
        "/iteration/restart/from/program"]
    assert [h["node_file"] for _, h in programs.reference_holders(single)][:2] == ["p.node.yaml", "c.node.yaml"]


def test_E04_restart_when_program_is_checked(tmp_path):
    """O2：restart.when 的 {program} 规则（运行层 driver 逐条求值）缺文件，创建期 check_loop 报 NODE_FILE。"""
    from pulseloop.authoring import programs
    loop = {"nodes": {}, "iteration": {"restart": {"when": [{"program": {"node_file": "missing.node.yaml"}}]}}}
    assert [(e["code"], e["at"]) for e in programs.check_loop(loop, tmp_path)] == [
        ("NODE_FILE", "/iteration/restart/when/0/program/node_file")]


def test_E04_business_param_named_node_file_is_not_checked_as_a_program(tmp_path):
    import json as _json
    from pulseloop.authoring import programs
    doc = {"node_id": "report", "command": {"argv": ["true"]}, "input": "json_stdin", "output": "json_stdout",
           "timeout_seconds": 5, "output_schema": {"type": "object"},
           "params_schema": {"type": "object", "properties": {"node_file": {"type": "string"}},
                             "required": ["node_file"], "additionalProperties": False}}
    (tmp_path / "report.node.yaml").write_text(_json.dumps(doc))
    loop = {"nodes": {"a": {"kind": "program", "params": {"node_file": "report.node.yaml",
                                                         "args": {"node_file": "illustration.svg"}}}}}
    assert programs.check_loop(loop, tmp_path) == []
    loop["nodes"]["a"]["params"]["node_file"] = "missing.node.yaml"        # 真正的引用位置照旧校验
    assert [(e["code"], e["at"]) for e in programs.check_loop(loop, tmp_path)] == [("NODE_FILE", "/nodes/a/params/node_file")]
    check = {"nodes": {"c": {"kind": "check", "params": {"provider": "script", "args": {"node_file": "missing.node.yaml"}}}}}
    assert [e["at"] for e in programs.check_loop(check, tmp_path)] == ["/nodes/c/params/args/node_file"]


# ---- E-09 设计段只列设计稿能表达的进展规则（裁定 11） ----

def _design_progress_rules(text):
    import re
    line = next(l for l in text.splitlines() if l.startswith("progress只认"))
    return [r.strip() for r in re.split(r"/(?=[a-z_]+\b)", line.split("只认builtin:", 1)[1])]


@pytest.mark.parametrize("cat", [C.build({}, []), "real"], ids=["empty", "real"])
def test_E09_every_progress_rule_in_the_design_section_compiles(cat):
    cat = real_catalog() if cat == "real" else cat
    rules = _design_progress_rules(C.render(cat, "design"))
    assert rules == ["rounds N", "stall N", "budget", "no_regress"]
    for rule in rules:
        source = spec(step("a", "agent"))
        source["stop"] = {"rounds": 3, "progress": "builtin:" + rule.replace(" N", " 2")}
        result = compile(source, cat)
        assert result.errors == [], (rule, result.errors)
    assert "improve" not in C.render(cat, "design") and "reached" not in C.render(cat, "design")
    commands = C.render(cat, "commands")      # 要 iteration.metrics 的规则只在命令段
    assert "improve --metric m" in commands and "reached --metric m --value v" in commands


# ---- E-11 只写 idle 时与实际生效的总时限比 ----

def test_E11_default_timeouts_match_runtime_and_explain():
    """authoring 不依赖 runtime：种类默认总时限在 programs 里留一份，与 runtime、services/explain 的两份逐值一致。"""
    from pulseloop.authoring import programs
    from pulseloop.runtime.nodes import base
    from pulseloop.services import explain
    assert programs.DEFAULT_TIMEOUT == base.DEFAULT_TIMEOUT == explain.DEFAULT_TIMEOUT
    assert programs.OTHER_TIMEOUT == base.OTHER_TIMEOUT == explain.OTHER_TIMEOUT


@pytest.mark.parametrize("kind,idle,bad", [
    ("agent", "5h", True), ("agent", "4h1s", True), ("agent", "4h", False), ("agent", "10m", False),
    ("judge", "2h", True), ("judge", "1h", False), ("check", "90m", True), ("check", "1h", False),
])
def test_E11_idle_alone_is_compared_with_the_kind_default_total(kind, idle, bad):
    extra = {"with": {"provider": "tests"}} if kind == "check" else {}
    result = compile(spec(step("a", kind, idle=idle, **extra)), real_catalog())
    found = [(e["code"], e["at"]) for e in result.errors]
    assert found == ([("IDLE_OVER_TIMEOUT", "/steps/0/idle")] if bad else []), found


def test_E11_explicit_timeout_still_decides_when_written():
    assert compile(spec(step("a", "agent", idle="5h", timeout="6h")), real_catalog()).errors == []
    errors = compile(spec(step("a", "agent", idle="2h", timeout="1h")), real_catalog()).errors
    assert [e["code"] for e in errors] == ["IDLE_OVER_TIMEOUT"]


@pytest.mark.parametrize("node,program_timeout,bad", [
    ({"kind": "program", "idle_timeout_seconds": 600, "params": {"node_file": "p.node.yaml"}}, 300, True),
    ({"kind": "program", "idle_timeout_seconds": 240, "params": {"node_file": "p.node.yaml"}}, 300, False),
    ({"kind": "program", "idle_timeout_seconds": 600, "timeout_seconds": 3600, "params": {"node_file": "p.node.yaml"}}, 300, True),
    ({"kind": "program", "idle_timeout_seconds": 600, "params": {"node_file": "p.node.yaml"}}, 7200, False),
    ({"kind": "check", "idle_timeout_seconds": 600, "params": {"provider": "script", "args": {"node_file": "p.node.yaml"}}}, 300, True),
    ({"kind": "agent", "idle_timeout_seconds": 18000, "params": {"task": "t"}}, None, True),
    ({"kind": "check", "idle_timeout_seconds": 5400, "params": {"provider": "tests", "args": {"command": "x"}}}, None, True),
])
def test_E11_validate_uses_the_program_defined_total(tmp_path, node, program_timeout, bad):
    import json as _json
    from pulseloop.authoring import programs
    if program_timeout is not None:
        (tmp_path / "p.node.yaml").write_text(_json.dumps(
            {"node_id": "p", "command": {"argv": ["true"]}, "input": "json_stdin", "output": "json_stdout",
             "timeout_seconds": program_timeout, "output_schema": {"type": "object"}}))
    errors = programs.limit_errors({"nodes": {"a": node}}, tmp_path)
    assert [(e["code"], e["at"]) for e in errors] == ([("IDLE_OVER_TIMEOUT", "/nodes/a/idle_timeout_seconds")] if bad else [])


# ---- E-12 默认执行者与显式执行者走同一个可用性检查（裁定 12） ----

def without_codex():
    cat = real_catalog()
    cat["installed"]["backends"] = [b for b in cat["installed"]["backends"] if b["name"] != "codex"]
    return cat


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_E12_omitted_backend_is_rejected_like_an_explicit_one_when_not_installed(kind):
    """E 线 choices.py 的形状：安装清单里没有 codex，显式选它与省略 backend 报同一个错。"""
    cat = without_codex()
    implicit = compile(spec(step("a", kind)), cat)
    explicit = compile(spec(step("a", kind, **{"with": {"backend": "codex"}})), cat)
    assert [(e["code"], e["at"]) for e in implicit.errors] == [("UNKNOWN_BACKEND", "/steps/0/with/backend")]
    assert [e["code"] for e in explicit.errors] == ["UNKNOWN_BACKEND"]
    assert implicit.loop is None and implicit.assumed == []
    assert "claude" in implicit.errors[0]["fix"] and "默认" in implicit.errors[0]["message"]


def test_E12_default_backend_unchanged_when_installed_or_no_list_given():
    for cat in (real_catalog(), C.build({}, []), {}):
        result = compile(spec(step("a", "agent")), cat)
        assert result.errors == [] and result.loop["nodes"]["a"]["params"]["backend"] == C.DEFAULT_BACKEND
        assert {"node": "a", "path": "params.backend", "value": C.DEFAULT_BACKEND, "at": "/steps/0/with/backend"} in result.assumed


def test_E12_judge_with_provider_and_explicit_installed_backend_are_unaffected():
    cat = without_codex()
    assert compile(spec(step("a", "judge", **{"with": {"provider": "deepseek"}})), cat).errors == []
    assert compile(spec(step("a", "agent", **{"with": {"backend": "claude"}})), cat).errors == []


# ---- A-06 创建层原始响应的 fix 只放命令，说明进 hint ----

def _base_loop():
    from pulseloop.authoring import mutations as M, patterns as P
    loop = M.init("demo")["result"]
    for kind, nid, params in (("gate", "a", {"mode": "all_pass"}), ("gate", "b", {"mode": "all_pass"}),
                              ("check", "c", {"provider": "tests"}), ("agent", "e", {"task": "t"})):
        assert M.add(loop, kind, nid, params=params)["ok"]
    assert P.then(loop, "a", "b")["ok"] and P.then(loop, "b", "c")["ok"]
    return loop


def _failing_calls():
    """全部 authoring 命令（commands.yaml 的 authoring 组，除只读的 explain/catalog 由接口层执行）各取几个失败场景，
    直接调创建层函数，拿原始 Response。"""
    from pulseloop.authoring import mutations as M, patterns as P
    return {
        "init": [lambda l: M.init("9bad"), lambda l: M.init("demo", "missing")],
        "add": [lambda l: M.add(l, "gate", "a"), lambda l: M.add(l, "bogus", "z"), lambda l: M.add(l, "gate", "vars"),
                lambda l: M.add(l, "gate", "z", nope=1), lambda l: M.add(l, "gate", "9z"),
                lambda l: M.add(l, "gate", "z", params={"mode": "nope"}), lambda l: M.add(l, "agent", "z", params={})],
        "remove": [lambda l: M.remove(l, "absent"), lambda l: M.remove(l, "a", "absent"), lambda l: M.remove(l, "a", "e")],
        "set": [lambda l: M.set(l, "absent", "params.mode", "human"), lambda l: M.set(l, "a", "params.mode", "unknown"),
                lambda l: M.set(l, "a", "params.mode.x", 1), lambda l: M.set(l, "e", "params.session_from", "a")],
        "var": [lambda l: M.declare_var(l, "9bad")],
        "boundary": [lambda l: M.set_boundary(l, bogus=1), lambda l: M.set_boundary(l, on_violation="ignore"),
                     lambda l: M.set_boundary(l, write_paths=["/absolute"]), lambda l: M.set_boundary(l, human_required_before=["zz"])],
        "iterate": [lambda l: M.set_iteration(l, bogus=1), lambda l: M.set_iteration(l, max_rounds=0),
                    lambda l: M.set_iteration(l, exit=["builtin:bogus"]),
                    lambda l: M.set_iteration(l, metrics=[{"name": "m", "from": "zz.x"}])],
        "then": [lambda l: P.then(l, "a", "absent"), lambda l: P.then(l, "a", "b"), lambda l: P.then(l, "b", "a"),
                 lambda l: P.then(l, "a", "a")],
        "branch": [lambda l: P.branch(l, "absent", pass_to="b"), lambda l: P.branch(l, "c"),
                   lambda l: P.branch_field(l, "c", "verdict", "pass", "e"), lambda l: P.branch_field(l, "c", "status", "maybe", "e")],
        "retry": [lambda l: P.retry(l, "absent", "a", 1), lambda l: P.retry(l, "c", "e", 1),
                  lambda l: P.retry(l, "c", "b", 1, {"field": "verdict", "equals": "block"})],
        "fanout": [lambda l: P.fanout(l, "a", [], "b"), lambda l: P.fanout(l, "a", ["b", "c"], "absent")],
        "publish": [lambda l: M.set_publish(l, bogus=1), lambda l: M.set_publish(l, require_human=False),
                    lambda l: M.set_publish(l, off=True, to="x"), lambda l: M.set_publish(l, to="")],
        "validate": [lambda l: M.validate(l)],
    }


def _responses():
    import copy as _copy
    from pulseloop.authoring import mutations as M
    from tests.authoring.test_doctor import CASES
    for name, calls in _failing_calls().items():
        for call in calls:
            yield name, call(_base_loop())
    for code, case in sorted(CASES.items()):
        yield "validate:" + code, M.validate({"schema": "pulseloop.loop/2", "name": "t", **_copy.deepcopy(case)})
    wrong = M.init("demo", "coding")["result"]
    wrong["schema"] = "pulseloop.loop/1"
    yield "validate:schema", M.validate(wrong)


def _outside_quotes(text):
    import re
    return re.sub(r"'[^']*'|\"(?:\\\\.|[^\"\\\\])*\"", "", text)


def test_A06_every_raw_authoring_failure_fix_is_accepted_by_the_command_parser():
    import re
    from pulseloop.authoring import catalog as _C, doctor
    from pulseloop.interfaces import cli, commands
    seen, names = set(), {c["name"] for c in _C.load_commands()}
    assert set(_failing_calls()) | {"explain", "catalog"} == names      # 每条 authoring 命令都扫到
    for name, response in _responses():
        assert response["errors"], name
        for error in response["errors"]:
            fix = error["fix"]
            for step in fix.split("，再 "):
                commands.parse(step)                                   # 不抛 UNKNOWN_COMMAND / EXTRA_ARGS 等
            assert doctor.split_fix(fix) == (fix, ""), (name, error)   # 没有夹带说明
            assert not re.search(r"[一-鿿（），；]", _outside_quotes(fix).replace("，再 ", " ")), (name, error)
            assert cli.purify({"errors": [error], "next": []}, set(commands.specs()))["errors"][0] == error   # 拆分幂等
            seen.add(error["code"])
    assert {"DUPLICATE_EDGE", "CYCLE", "DUPLICATE_NODE", "UNKNOWN_NODE", "SCHEMA_CONST", "BAD_SESSION"} <= seen


def test_A06_duplicate_edge_raw_fix_parses_and_keeps_the_explanation_in_hint():
    from pulseloop.authoring import patterns as P
    from pulseloop.interfaces import commands
    loop = _base_loop()
    error = P.then(loop, "a", "b")["errors"][0]
    assert (error["code"], error["fix"]) == ("DUPLICATE_EDGE", "validate")
    assert commands.parse(error["fix"])[0] == "validate" and "这条边已经存在" in error["hint"]


# ---- H-07 branch --fail 的条件与失败输出的去向 ----

def _branched(kind):
    from pulseloop.authoring import mutations as M, patterns as P
    loop = M.init("h07")["result"]
    params = {"provider": "tests"} if kind == "check" else {"prompt": "评审", "provider": "deepseek", "model": "m"}
    assert M.add(loop, kind, "x", params=params)["ok"]
    for nid in ("ok", "bad"):
        assert M.add(loop, "agent", nid, params={"task": nid})["ok"]
    assert P.branch(loop, "x", pass_to="ok", fail_to="bad")["ok"]
    return loop


@pytest.mark.parametrize("kind,condition", [("check", {"field": "status", "equals": "fail"}),
                                            ("judge", {"field": "verdict", "equals": "block"})])
def test_H07_branch_fail_condition_for_check_and_judge(kind, condition):
    loop = _branched(kind)
    assert [e for e in loop["edges"] if e["to"] == "bad"] == [{"from": "x", "to": "bad", "when": condition}]


@pytest.mark.parametrize("kind,output,runs,skipped", [
    ("check", {"status": "fail", "findings": []}, "bad", "ok"),
    ("check", {"status": "warn", "findings": []}, "ok", "bad"),
    ("judge", {"verdict": "block", "reasons": ["不行"]}, "bad", "ok"),
    ("judge", {"verdict": "pass", "reasons": []}, "ok", "bad"),
])
def test_H07_failing_output_goes_to_the_fail_successor(kind, output, runs, skipped):
    from tests.kernel.kernel_helpers import AGENT_OK, Sim
    sim = Sim(_branched(kind)).start()
    sim.drive({"x": output, "ok": AGENT_OK, "bad": AGENT_OK})
    assert ("run", runs, 1) in sim.trace and ("skip", skipped) in sim.trace, sim.trace
    assert not any(t[:2] == ("run", skipped) for t in sim.trace), sim.trace


# ---- E-03 旧式 agent 重试按图的可达性判祖先 ----

def _legacy(order, after_source):
    source = step("source", "notify", after=[])
    writer = step("writer", "agent", maximum=2, back="source", after=[{"step": "source"}] if after_source else [])
    end = step("end", "gate", after=[{"step": "writer"}] + ([] if after_source else [{"step": "source"}]))
    steps = {"source": source, "writer": writer, "end": end}
    return spec(*[steps[n] for n in order])


@pytest.mark.parametrize("order,after_source,ok", [
    (("writer", "source", "end"), True, True),     # 真祖先写在数组后面：通过
    (("source", "writer", "end"), True, True),     # 真祖先写在前面：通过
    (("source", "writer", "end"), False, False),   # 写在前面的并行兄弟：拒绝
    (("writer", "source", "end"), False, False),
])
def test_E03_legacy_agent_retry_ancestor_follows_the_graph_not_the_array(order, after_source, ok):
    result = compile(_legacy(order, after_source), {})
    if ok:
        assert result.errors == [] and result.loop["nodes"]["writer"]["infra_retries"] == 2
        assert "retry" not in result.loop["nodes"]["writer"]          # 迁成原地配额的约定不变
    else:
        at = f"/steps/{order.index('writer')}/on_fail/back_to"
        assert [(e["code"], e["at"]) for e in result.errors] == [("RETRY_NOT_ANCESTOR", at)]


# ---- E-13 目录渲染只压缩说明文字，命令片段的空格保留 ----

def _command_fragments(cat):
    """目录里照抄执行的命令片段：commands.yaml 的 authoring 组 usage、连接模式 usage、节点示例、命令段的固定示例。"""
    publish = next(c for c in cat["commands"] if c["name"] == "publish")["usage"]
    return ([c["usage"] for c in cat["commands"] if c["name"] not in ("then", "branch", "retry", "fanout", "publish", "boundary")]
            + [p["usage"] for name, p in cat["patterns"].items() if name != "retry"]
            + [n["example"] for n in cat["nodes"].values()]
            + ["retry fine --from crop --max 1 --when found=false", "set <id>.ends failure/success",
               "boundary --forbid-paths .agent/ --write-paths src/ .agent/plan.yaml", 'iterate --exit "builtin:rounds 1"',
               publish.replace(" [--no-human]", "").replace("；publish --off", "")])


def _texts():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for label, cat in (("empty", C.build({}, [])), ("real", real_catalog())):
        for part in ("design", "fill", "commands"):
            yield f"{label}/{part}", cat, C.render(cat, part)
    yield "SKILL.md", C.build({}, []), (root / "skills" / "create-loop" / "SKILL.md").read_text(encoding="utf-8")


def test_E13_every_command_example_survives_rendering_and_parses():
    import re
    from pulseloop.interfaces import commands
    names = {c["name"] for c in C.load_commands()}
    checked = 0
    for label, cat, text in _texts():
        assert "\x02" not in text and "\x03" not in text, label
        for line in text.splitlines():          # 行首命令名不许和后面的中文粘在一起（init名字）
            head = re.match(r"[a-z_]+", line)
            if head and line.split(" ")[0] not in names and any(line.startswith(n) for n in names):
                assert not re.match(r"(%s)[^\sa-z_]" % "|".join(sorted(names)), line), (label, line)
        if label.endswith("/design"):
            continue
        for fragment in _command_fragments(cat):
            if label.endswith("/fill") and fragment not in [n["example"] for n in cat["nodes"].values()]:
                continue                        # 填空段只列节点示例
            if label.endswith("/commands") and fragment in [n["example"] for n in cat["nodes"].values()]:
                continue
            assert fragment in text, (label, fragment)
            line = re.sub(r"\s*\[[^\[\]]*\]", "", fragment).replace("...", "").replace("…", "")
            try:
                commands.parse(line)
            except commands.CommandError as exc:
                assert exc.code not in ("UNKNOWN_COMMAND", "EXTRA_ARGS"), (label, fragment, exc.code)
            checked += 1
    assert checked > 40


@pytest.mark.parametrize("case", ["empty", "real", "fixture", "ui-locate"])
def test_E13_three_parts_stay_within_the_token_limit(case):
    from evals.run_eval import FIXTURES, catalog_for
    cat = {"empty": lambda: C.build({}, []), "real": real_catalog,
           "fixture": lambda: C.build({"providers": []}, []), "ui-locate": lambda: catalog_for(FIXTURES / "ui-locate")}[case]()
    for part in ("design", "fill", "commands"):
        assert C.token_count(C.render(cat, part)) <= C.TOKEN_LIMIT, (case, part)

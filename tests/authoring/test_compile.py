"""编译规则、反向核对和执行反例；直接复用内核与 M1 的 must 检查。"""
import asyncio
from copy import deepcopy
import json
from pathlib import Path

import pytest

from pulseloop.authoring.catalog import scan_node_files
from pulseloop.authoring.compile import compile, verify
from pulseloop.kernel import graph, types
from tests.kernel.kernel_helpers import Sim, AGENT_OK, FAIL

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.fast_contract


def step(nid, kind="agent", *, maximum=0, back=None, exhausted="failure", **kw):
    s = {"id": nid, "kind": kind, "does": nid}
    if kind != "gate":
        s["on_fail"] = {"means": "未通过", "back_to": back or nid, "max": maximum, "exhausted": exhausted}
    return dict(s, **kw)


def spec(*steps, **kw):
    return {"schema": "pulseloop.design/1", "goal": "完成任务", "verify": "", "steps": list(steps),
            "stop": {"rounds": 1}, "boundary": {"write": ["."], "network": False, "human_before": []},
            "approve_before_publish": False, **kw}


def built(source, catalog=None):
    result = compile(source, catalog or {})
    assert not result.errors, result.errors
    assert not types.validate("loop", result.loop)
    assert not graph.check(result.loop)
    assert not verify(source, result.loop)
    return result


def codes(result):
    assert result.loop is None
    assert all(set(e) == {"code", "message", "at", "fix"} and e["fix"] for e in result.errors)
    return {e["code"] for e in result.errors}


@pytest.mark.parametrize("kind,when", [
    ("agent", None), ("model", None), ("notify", None),
    ("check", {"field": "status", "in": ["pass", "warn"]}),
    ("judge", {"field": "verdict", "equals": "pass"}),
    ("gate", {"field": "verdict", "equals": "pass"}),
])
def test_default_success_edges_and_reverse_check(kind, when):
    source = spec(step("first", kind), step("second"))
    loop = built(source).loop
    assert list(loop["nodes"]) == ["first", "second"]
    assert loop["edges"] == [{"from": "first", "to": "second", **({"when": when} if when else {})}]
    loop["edges"] = []
    assert verify(source, loop)


def branch_spec(overlap=False, parallel=False):
    def after(values):
        return [{"step": "choose", **({} if parallel else {"when": {"field": "choice", "in": values}})}]
    return spec(step("choose", "model"),
                step("left", after=after(["left", "both"] if overlap else ["left"])),
                step("right", after=after(["right", "both"] if overlap else ["right"])),
                step("finish", "notify", after=[{"step": "left"}, {"step": "right"}], ends="success"))


@pytest.mark.parametrize("overlap,parallel,join", [(False, False, "any"), (True, False, "all"), (False, True, "all")])
def test_join_only_for_proven_exclusive_branches(overlap, parallel, join):
    source = branch_spec(overlap, parallel)
    loop = built(source).loop
    assert loop["nodes"]["finish"]["join"] == join
    loop["nodes"]["finish"]["join"] = "all" if join == "any" else "any"
    assert verify(source, loop)


def test_join_through_deep_branches_and_strict_json_values():
    source = branch_spec()
    source["steps"].insert(3, step("deeper", after=[{"step": "left"}]))
    source["steps"][-1]["after"][0]["step"] = "deeper"
    source["steps"][1]["after"][0]["when"] = {"field": "choice", "equals": True}
    source["steps"][2]["after"][0]["when"] = {"field": "choice", "equals": 1}
    assert built(source).loop["nodes"]["finish"]["join"] == "any"
    source["steps"][2]["after"][0]["when"] = {"field": "other", "equals": 1}
    assert built(source).loop["nodes"]["finish"]["join"] == "all"


def test_independent_branches_do_not_share_predicate_identity():
    source = spec(step("a", "model", after=[]), step("b", "model", after=[]),
                  step("finish", "notify", ends="success", after=[
                      {"step": "a", "when": {"field": "choice", "equals": True}},
                      {"step": "b", "when": {"field": "choice", "equals": False}}]))
    assert built(source).loop["nodes"]["finish"]["join"] == "all"


@pytest.mark.parametrize("maximum", [0, 2])
def test_retry_zero_or_from_current_and_ancestor(maximum):
    source = spec(step("write", maximum=maximum), step("test", "check", maximum=maximum, back="write"))
    loop = built(source).loop
    assert "retry" not in loop["nodes"]["write"]
    assert loop["nodes"]["write"]["infra_retries"] == (maximum or 1)
    if maximum:
        assert loop["nodes"]["test"]["retry"] == {"from": "write", "max": maximum}
    else:
        assert "retry" not in loop["nodes"]["test"]
    loop["nodes"]["test"]["retry"] = {"from": "test", "max": 5}
    assert verify(source, loop)


@pytest.mark.parametrize("change,code", [
    (lambda s: s["steps"][0]["on_fail"].update(back_to="missing"), "UNKNOWN_STEP"),
    (lambda s: s["steps"][1].update(after=[{"step": "missing"}]), "UNKNOWN_STEP"),
    (lambda s: s["steps"][0]["on_fail"].update(back_to="b", max=1), "RETRY_NOT_ANCESTOR"),
    (lambda s: s["steps"][0].update(after=[{"step": "b"}]), "CYCLE"),
    (lambda s: s["steps"][0].update(kind="gate"), "KIND_NO_FAIL"),
    (lambda s: s["steps"][1].update(id="a"), "DUPLICATE_STEP"),
    (lambda s: s["steps"][0]["on_fail"].update(when={"field": "summary", "equals": "bad"}), "WHEN_WITHOUT_RETRY"),
    (lambda s: s["steps"][0].update(after=[{"step": "a"}]), "SELF_LOOP"),
])
def test_compile_rejects_invalid_source_with_no_partial_loop(change, code):
    source = spec(step("a"), step("b"))
    change(source)
    assert code in codes(compile(source, {}))


@pytest.mark.parametrize("maximum", [0, 2])
def test_ask_routes_from_failed_step_and_resumes_successor(maximum):
    source = spec(step("write"), step("lines", "check", maximum=maximum, back="write", exhausted="ask"),
                  step("purpose", "judge"))
    loop = built(source).loop
    assert {"from": "lines", "to": "ask_lines", "when": {"on_failure": True}} in loop["edges"]
    assert {"from": "ask_lines", "to": "purpose", "when": {"field": "verdict", "equals": "pass"}} in loop["edges"]
    assert loop["nodes"]["purpose"]["join"] == "any"
    assert loop["nodes"]["ask_lines"]["params"]["reason"] == "plan_review"
    outputs = {"write": AGENT_OK, "lines": {"status": "fail", "findings": []},
               "purpose": {"verdict": "pass", "reasons": []}}
    sim = Sim(loop).start()
    assert sim.drive(outputs).round_outcome == "success"
    assert sum(t[0] == "retry" for t in sim.trace) == maximum
    assert ("pause", "plan_review", "ask_lines") in sim.trace
    reject = Sim(loop).start()
    assert reject.drive(outputs, answer="reject").round_outcome == "failure"
    assert not any(t[:2] == ("run", "purpose") for t in reject.trace)
    bad = deepcopy(loop)
    next(e for e in bad["edges"] if e.get("when", {}).get("on_failure"))["from"] = "write"
    assert verify(source, bad)


def test_ask_prompt_hole_requires_continue_target_and_reject_outcome():
    source = spec(step("write"), step("lines", "check", maximum=2, back="write", exhausted="ask"),
                  step("purpose", "judge"))
    result = built(source)
    hole = next(h for h in result.holes if h["node"] == "ask_lines")
    assert hole["path"] == "params.prompt"
    assert "放行后继续到哪个节点" in hole["hint"] and "驳回则本轮失败" in hole["hint"]


def test_readme_both_failures_ask_at_their_own_nodes():
    source = json.loads((ROOT / "tests/contracts/examples/design_readme.json").read_text())
    loop = built(source).loop
    assert {(e["from"], e["to"]) for e in loop["edges"] if e.get("when", {}).get("on_failure")} == {
        ("lines", "ask_lines"), ("purpose", "ask_purpose")}
    sim = Sim(loop).start()
    assert sim.drive({"write": AGENT_OK, "lines": {"status": "pass", "findings": []},
                      "purpose": {"verdict": "block", "reasons": ["用途不清"]}}).round_outcome == "success"
    assert ("pause", "plan_review", "ask_purpose") in sim.trace


def test_failure_exhaustion_does_not_generate_gate():
    source = spec(step("a", maximum=1))
    loop = built(source).loop
    assert list(loop["nodes"]) == ["a"] and loop["edges"] == []
    assert Sim(loop).start().drive({"a": FAIL}).round_outcome == "failure"
    source["steps"][0]["on_fail"]["exhausted"] = "ask"
    source["steps"].append(step("ask_a"))
    assert "GENERATED_ID_COLLISION" in codes(compile(source, {}))


@pytest.mark.parametrize("ending", ["success", "failure"])
def test_explicit_branch_end_required_and_preserved(ending):
    source = branch_spec()
    source["steps"][-1]["ends"] = ending
    assert built(source).loop["nodes"]["finish"]["ends"] == ending
    source["steps"][-1].pop("ends")
    assert "BRANCH_END_UNDECIDED" in codes(compile(source, {}))


def test_stop_boundary_and_vars_mapping_and_reverse_check():
    source = spec(step("a"))
    source.update(stop={"rounds": 8, "progress": "builtin:rounds 3", "stall": 2,
                        "budget": {"cost": 4.5, "minutes": 10}},
                  boundary={"write": ["src/"], "forbid_paths": [".agent/"],
                            "forbid_commands": ["git commit"], "network": True, "human_before": []},
                  vars=[{"name": "task", "required": True}, {"name": "limit", "default": 5}])
    loop = built(source).loop
    assert loop["iteration"] == {"max_rounds": 8, "exit": ["builtin:rounds 3", "builtin:budget"],
                                  "pause": ["builtin:stall 2"]}
    assert loop["boundary"] == {"write_paths": ["src/"], "forbid_paths": [".agent/"],
                                "commands": {"forbid": ["git commit"]}, "network": True,
                                "budget": {"cost": 4.5, "currency": "USD", "minutes": 10}}
    assert loop["vars"] == {"task": {"required": True}, "limit": {"default": 5}}
    for key in ("iteration", "boundary", "vars"):
        bad = deepcopy(loop)
        bad.pop(key)
        assert verify(source, bad)


def test_human_before_redirects_all_incoming_edges_and_guards_start():
    for target in ("left", "finish", "choose"):
        source = branch_spec()
        source["boundary"]["human_before"] = [target]
        loop = built(source).loop
        assert [e for e in loop["edges"] if e["to"] == target] == [
            {"from": "before_" + target, "to": target, "when": {"field": "verdict", "equals": "pass"}}]
        assert loop["nodes"]["before_" + target]["params"]["reason"] == "action_permission"
        if target == "finish":
            assert loop["nodes"]["before_finish"]["join"] == "any"
        assert verify(source, built(branch_spec()).loop)
    source["boundary"]["human_before"] = ["unknown"]
    assert "UNKNOWN_STEP" in codes(compile(source, {}))


@pytest.mark.parametrize("via_boundary", [False, True])
def test_publish_approval_defaults_and_pass_reject(via_boundary):
    source = spec(step("write"))
    if via_boundary:
        source["boundary"]["human_before"] = ["publish"]
    else:
        source["approve_before_publish"] = True
    loop = built(source).loop
    assert loop["publish"] == {"to": "main", "require_human": True}
    assert loop["nodes"]["approve"]["params"]["reason"] == "merge_review"
    assert loop["nodes"]["approve"]["ends"] == "success"
    assert Sim(loop).start().drive({"write": AGENT_OK}).round_outcome == "success"
    assert Sim(loop).start().drive({"write": AGENT_OK}, answer="reject").round_outcome == "failure"
    loop["publish"]["require_human"] = False
    assert verify(source, loop)
    source["steps"][0]["ends"] = "success"
    assert "EARLY_SUCCESS_END" in codes(compile(source, {}))


def test_publish_optional_and_explicit_settings():
    source = spec(step("write"))
    assert "publish" not in built(source).loop
    source["publish"] = {"to": "release", "fast_forward_only": False}
    assert built(source).loop["publish"] == {"to": "release", "fast_forward_only": False, "require_human": False}
    source["approve_before_publish"] = True
    source["steps"][0]["id"] = "approve"
    source["steps"][0]["on_fail"]["back_to"] = "approve"
    assert "GENERATED_ID_COLLISION" in codes(compile(source, {}))


def test_program_catalog_binding_holes_and_no_io(monkeypatch):
    schema = {"type": "object", "properties": {"count": {"type": "integer", "minimum": 2, "default": 3},
              "input": {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}}},
              "required": ["input"], "additionalProperties": False}
    source = spec(step("p", "program", program={"node_file": "p.node.yaml"}))
    catalog = {"installed": {"programs": [{"node_file": "p.node.yaml", "params_schema": schema}]}}
    monkeypatch.setattr("builtins.open", lambda *a, **k: pytest.fail("compile 必须无 IO"))
    result = built(source, catalog)
    assert result.loop["nodes"]["p"]["params"]["args"] == {"count": 3, "input": {"text": "<待填写>"}}
    assert {h["path"] for h in result.holes} == {"params.args"}
    assert {h["kind"] for h in result.holes} == {"object"}
    assert json.loads(result.holes[0]["hint"].split("：", 1)[1]) == schema
    assert "PROGRAM_UNAVAILABLE" in codes(compile(source, {}))
    catalog["installed"]["programs"][0].pop("params_schema")
    assert "PROGRAM_SCHEMA_MISSING" in codes(compile(source, catalog))


def test_all_holes_and_only_free_text_can_change():
    source = spec(*(step(n, k) for n, k in [("a", "agent"), ("m", "model"), ("c", "check"),
                                                           ("j", "judge"), ("g", "gate"), ("n", "notify")]))
    result = built(source)
    # agent/judge 的执行者由设计决定（默认值记 assumed），不是洞。
    assert {(h["node"], h["path"]) for h in result.holes} == {
        ("a", "params.task"), ("m", "params.provider"), ("m", "params.model"), ("m", "params.prompt"), ("c", "params.provider"), ("c", "params.args"),
        ("j", "params.prompt"), ("g", "params.prompt"), ("n", "params.message")}
    for nid in ("a", "j"):
        assert {k: result.loop["nodes"][nid]["params"][k] for k in ("backend", "model")} == {
            "backend": "codex", "model": "gpt-6.1-sol"}
    for hole in result.holes:
        assert set(hole) == {"node", "path", "kind", "hint", "prefill"} | ({"choices"} if hole["kind"] in {"backend", "provider", "model"} else set())
        assert result.loop["nodes"][hole["node"]]["params"][hole["path"].split(".")[1]] == hole["prefill"]
    result.loop["nodes"]["a"]["params"]["task"] = "具体任务"
    result.loop["nodes"]["g"]["params"].pop("prompt")
    result.loop["nodes"]["c"]["params"]["args"] = {"command": "pytest -q"}
    assert not verify(source, result.loop)
    result.loop["nodes"]["g"]["params"]["mode"] = "all_pass"
    assert verify(source, result.loop)


def test_pure_deterministic_annotated_and_no_mutation():
    from tests.contracts.test_design import wrap
    source = branch_spec()
    before = deepcopy(source)
    catalog = {"installed": {"programs": []}}
    snapshot = deepcopy(catalog)
    assert compile(source, catalog) == compile(source, catalog) == compile(wrap(source), catalog)
    assert source == before and catalog == snapshot
    loop = built(source).loop
    loop["edges"].reverse()
    loop["nodes"] = dict(reversed(list(loop["nodes"].items())))
    assert not verify(wrap(source), loop)


@pytest.mark.parametrize("fixture", ["coding_loop", "ui-locate"])
def test_m1_structure_and_every_must_with_counterexamples(fixture):
    from evals.checks import deterministic
    from evals.run_eval import SIMULATED_MUST, structure
    directory = ROOT / "evals/fixtures" / fixture
    source = json.loads((directory / "design.json").read_text())
    expected = json.loads((directory / "expected.json").read_text())
    result = built(source, {"installed": {"programs": scan_node_files(directory)}})
    loop = result.loop
    assert all(item["ok"] for item in structure(loop, expected))
    for must in expected["must"]:
        verdict = deterministic(loop, must)
        if verdict is None:
            verdict = asyncio.run(SIMULATED_MUST[must](loop, directory))
        assert verdict is True, must
    bad = deepcopy(loop)
    if fixture == "coding_loop":
        next(e for e in bad["edges"] if e["to"] == "approve")["when"]["equals"] = "block"
        assert not asyncio.run(SIMULATED_MUST[expected["must"][-1]](bad, directory))
    else:
        bad["edges"] = [e for e in bad["edges"] if not (e["from"] == "ground_fine" and e["to"] == "not_found")]
        assert not asyncio.run(SIMULATED_MUST[expected["must"][-1]](bad, directory))
    assert verify(source, bad)


def test_structured_retry_condition_is_never_inferred_from_prose():
    source = spec(step("m", "model", maximum=2))
    source["steps"][0]["on_fail"]["means"] = "found=false"
    assert "when" not in built(source).loop["nodes"]["m"]["retry"]
    source["steps"][0]["on_fail"]["when"] = {"field": "found", "equals": False}
    loop = built(source).loop
    assert loop["nodes"]["m"]["retry"]["when"] == {"field": "found", "equals": False}
    loop["nodes"]["m"]["retry"].pop("when")
    assert verify(source, loop)


def test_three_way_join_with_two_concurrent_inputs_waits_for_all():
    source = branch_spec()
    source["steps"].insert(3, step("also_left", after=deepcopy(source["steps"][1]["after"])))
    source["steps"][-1]["after"].append({"step": "also_left"})
    assert built(source).loop["nodes"]["finish"]["join"] == "all"


def test_human_before_preserves_recovery_join_and_publication_order():
    source = spec(step("write"), step("test", "check", exhausted="ask"), step("review", "judge"))
    source["boundary"]["human_before"] = ["review", "publish"]
    loop = built(source).loop
    assert loop["nodes"]["before_review"]["join"] == "any"
    sim = Sim(loop).start()
    assert sim.drive({"write": AGENT_OK, "test": {"status": "fail", "findings": []},
                      "review": {"verdict": "pass", "reasons": []}}).round_outcome == "success"
    assert [t[2] for t in sim.trace if t[0] == "pause"] == ["ask_test", "before_review", "approve"]


def test_verify_rejects_extra_edges_nodes_and_changed_node_file_or_output_contract():
    source = spec(step("m", "model"), step("finish", "notify"))
    loop = built(source).loop
    for mutate in [lambda l: l["edges"].append(deepcopy(l["edges"][0])),
                   lambda l: l["nodes"].update(extra={"kind": "gate"}),
                   lambda l: l["nodes"]["m"]["params"].update(output_schema={"type": "object", "required": ["x"]})]:
        bad = deepcopy(loop)
        mutate(bad)
        assert verify(source, bad)
    directory = ROOT / "evals/fixtures/ui-locate"
    source = json.loads((directory / "design.json").read_text())
    loop = built(source, {"installed": {"programs": scan_node_files(directory)}}).loop
    loop["nodes"]["ground_fine"]["params"]["node_file"] = "scripts/ground_coarse.node.yaml"
    assert verify(source, loop)


def test_verify_returns_source_and_loop_schema_errors():
    source = spec(step("a"))
    assert verify(source, {})[0]["code"] == "LOOP_SCHEMA"
    source["stop"]["rounds"] = 0
    assert verify(source, {})[0]["code"] == "DESIGN_SCHEMA"
    assert "DESIGN_SCHEMA" in codes(compile(source, {}))


def test_empty_program_needs_no_holes_and_complex_schema_stays_whole():
    source = spec(step("p", "program", program={"node_file": "p.node.yaml"}))
    entry = {"node_file": "p.node.yaml", "params_schema": {"type": "object", "properties": {},
                                                          "additionalProperties": False}}
    catalog = {"installed": {"programs": [entry]}}
    assert built(source, catalog).holes == []
    entry["params_schema"] = {"type": "object", "oneOf": [{"required": ["a"]}, {"required": ["b"]}]}
    result = built(source, catalog)
    assert len(result.holes) == 1 and result.holes[0]["path"] == "params.args"
    assert json.loads(result.holes[0]["hint"].split("：", 1)[1]) == entry["params_schema"]


@pytest.mark.parametrize("left,right,join", [(1, 1.0, "all"), (True, 1, "any"),
                                             ({"x": True}, {"x": 1}, "all"), ([1], [1.0], "all"),
                                             ({"x": 1}, {"x": 2}, "any")])
def test_join_uses_kernel_condition_equality(left, right, join):
    from pulseloop.kernel.scheduler import cond_holds
    source = branch_spec()
    source["steps"][1]["after"][0]["when"] = {"field": "choice", "equals": left}
    source["steps"][2]["after"][0]["when"] = {"field": "choice", "equals": right}
    if isinstance(left, (dict, list)):
        # loop 契约只接受 string/number/bool；设计阶段即拒绝复合值，不留到运行时。
        assert "DESIGN_SCHEMA" in codes(compile(source, {}))
    else:
        assert cond_holds(source["steps"][2]["after"][0]["when"], {"choice": left}) == (join == "all")
        assert built(source).loop["nodes"]["finish"]["join"] == join


@pytest.mark.parametrize("fixture", ["readme", "coding_loop", "ui-locate"])
def test_all_success_terminals_reach_publish_approval(fixture):
    if fixture == "readme":
        source = json.loads((ROOT / "tests/contracts/examples/design_readme.json").read_text())
        catalog = {}
    else:
        directory = ROOT / "evals/fixtures" / fixture
        source = json.loads((directory / "design.json").read_text())
        catalog = {"installed": {"programs": scan_node_files(directory)}}
    # 同一设计增加发布审批时，成功收尾交给 approve；失败收尾保持原样。
    for s in source["steps"]:
        if s.get("ends") == "success":
            s.pop("ends")
    source["approve_before_publish"] = True
    loop = built(source, catalog).loop
    success = deepcopy(loop)
    def succeeds(e):
        when = e.get("when", {})
        if when.get("on_failure") or when.get("else"):
            return False
        kind = loop["nodes"][e["from"]]["kind"]
        values = when.get("in", [when.get("equals")])
        if not when:
            return True
        if kind == "check":
            return when.get("field") == "status" and bool(set(values) & {"pass", "warn"})
        if kind in ("judge", "gate"):
            return when.get("field") == "verdict" and "pass" in values
        retry = loop["nodes"][e["from"]].get("retry", {}).get("when")
        return not retry or when != retry
    success["edges"] = [e for e in loop["edges"] if succeeds(e)]
    reaches = graph.ancestors(success, "approve")
    assert all(n in reaches for n, node in loop["nodes"].items()
               if n != "approve" and node.get("ends") != "failure")
    assert all(n == "approve" or node.get("ends") == "failure" for n, node in loop["nodes"].items()
               if not any(e["from"] == n for e in success["edges"]))
    if fixture == "readme":
        assert {"from": "purpose", "to": "approve", "when": {"field": "verdict", "equals": "pass"}} in loop["edges"]
        for nid in ("lines", "purpose"):
            expected = {e["to"] for e in success["edges"] if e["from"] == nid}
            assert {e["to"] for e in success["edges"] if e["from"] == "ask_" + nid} == expected
        for status, verdict in [("pass", "pass"), ("warn", "pass"), ("fail", "pass"), ("pass", "block")]:
            sim = Sim(loop).start()
            assert sim.drive({"write": AGENT_OK, "lines": {"status": status, "findings": []},
                              "purpose": {"verdict": verdict, "reasons": []}}).round_outcome == "success"
            assert ("pause", "merge_review", "approve") in sim.trace


def executor_catalog():
    from tests.authoring.test_catalog import INSTALLED
    installed = deepcopy(INSTALLED)
    installed["backends"].append({"name": "claude", "help": "CLI", "models": ["sonnet"],
                                  "default_model": "sonnet", "read_only_capable": True})
    installed["models"].append({"name": "other", "help": "API", "models": ["other-model"],
                                "default_model": "other-model"})
    return {"installed": installed}


@pytest.mark.parametrize("kind,selected", [
    ("agent", {"backend": "claude"}), ("judge", {"backend": "claude"}),
    ("judge", {"provider": "deepseek", "model": "deepseek-v4-pro"}),
    ("model", {"provider": "other", "model": "other-model"}),
    ("check", {"provider": "script"}),
])
def test_design_executor_choice_is_fixed_and_verified(kind, selected):
    from pulseloop.authoring.compile import fill
    source = spec(step("worker", kind, **{"with": selected}))
    result = built(source, executor_catalog())
    assert all(result.loop["nodes"]["worker"]["params"][k] == v for k, v in selected.items())
    for key in selected:
        assert not any(h["path"] == "params." + key for h in result.holes)
        assert fill(result.loop, result.holes, "worker", "params." + key, "other", executor_catalog())[0]["code"] == "HOLE_ONLY"
        changed = deepcopy(result.loop)
        changed["nodes"]["worker"]["params"][key] = "changed"
        assert verify(source, changed)


@pytest.mark.parametrize("kind,selection,code", [
    ("agent", {"backend": "invented"}, "UNKNOWN_BACKEND"),
    ("judge", {"backend": "invented"}, "UNKNOWN_BACKEND"),
    ("judge", {"provider": "tests"}, "UNKNOWN_PROVIDER"),
    ("model", {"provider": "tests"}, "UNKNOWN_PROVIDER"),
    ("check", {"provider": "deepseek"}, "UNKNOWN_PROVIDER"),
    ("model", {"provider": "other", "model": "deepseek-v4-pro"}, "UNKNOWN_MODEL"),
    ("agent", {"provider": "deepseek"}, "EXECUTOR_FIELD"),
    ("gate", {"backend": "claude"}, "EXECUTOR_FIELD"),
    ("judge", {"provider": "deepseek", "backend": "claude"}, "EXECUTOR_CONFLICT"),
])
def test_unknown_or_incompatible_executor_rejected_at_design(kind, selection, code):
    result = compile(spec(step("worker", kind, **{"with": selection})), executor_catalog())
    assert code in codes(result)
    err = next(e for e in result.errors if e["code"] == code)
    assert err["at"].startswith("/steps/0/with")
    if code.startswith("UNKNOWN_"):
        assert "可选：" in err["message"]


@pytest.mark.parametrize("kind,key,default,choices", [
    ("model", "provider", "deepseek", ["deepseek", "other"]),
    ("model", "model", "deepseek-v4-flash", ["deepseek-v4-flash", "deepseek-v4-pro"]),
    ("check", "provider", "tests", ["tests", "script", "aig"]),
])
def test_executor_holes_use_catalog_choices_and_reject_unknown_without_mutation(kind, key, default, choices):
    from pulseloop.authoring.compile import fill
    catalog = executor_catalog()
    result = built(spec(step("worker", kind)), catalog)
    hole = next(h for h in result.holes if h["path"] == "params." + key)
    assert hole["choices"] == choices and hole["prefill"] == default
    before = deepcopy(result)
    assert fill(result.loop, result.holes, "worker", hole["path"], "invented", catalog)
    assert result == before
    assert not fill(result.loop, result.holes, "worker", hole["path"], choices[-1], catalog)
    assert result.loop["nodes"]["worker"]["params"][key] == choices[-1]


def test_model_default_comes_from_selected_provider():
    result = built(spec(step("m", "model", **{"with": {"provider": "other"}})), executor_catalog())
    hole = next(h for h in result.holes if h["path"] == "params.model")
    assert hole["choices"] == ["other-model"] and hole["prefill"] == "other-model"


def test_empty_catalog_does_not_invent_installed_choices():
    from pulseloop.authoring.compile import fill
    source = spec(step("m", "model"))
    result = built(source)
    hole = next(h for h in result.holes if h["path"] == "params.provider")
    assert hole["choices"] == [] and hole["prefill"] == "deepseek"
    assert fill(result.loop, result.holes, "m", "params.provider", "deepseek", {})[0]["code"] == "UNKNOWN_PROVIDER"
    # agent 的执行者默认来自 catalog 清单本身，不依赖本机装了哪些插件。
    agent = built(spec(step("a"))).loop["nodes"]["a"]["params"]
    assert (agent["backend"], agent["model"]) == ("codex", "gpt-6.1-sol")


@pytest.mark.parametrize("kind,field,failed,passed", [
    ("check", "status", "fail", "warn"), ("judge", "verdict", "block", "pass")])
def test_failure_only_field_edge_still_leaves_success_route_to_approve(kind, field, failed, passed):
    source = spec(step("check_result", kind), step("report", "notify", ends="failure",
                  after=[{"step": "check_result", "when": {"field": field, "equals": failed}}]))
    source["approve_before_publish"] = True
    loop = built(source).loop
    assert {"from": "check_result", "to": "approve", "when": (
        {"field": "status", "in": ["pass", "warn"]} if kind == "check" else
        {"field": "verdict", "equals": "pass"})} in loop["edges"]
    sim = Sim(loop).start()
    assert sim.drive({"check_result": {field: passed}, "report": {"delivered": True}}).round_outcome == "success"
    assert ("pause", "merge_review", "approve") in sim.trace
    sim = Sim(loop).start()
    assert sim.drive({"check_result": {field: failed}, "report": {"delivered": True}}).round_outcome == "failure"
    assert not any(t[:3] == ("pause", "merge_review", "approve") for t in sim.trace)

"""K 线评测入口、可达遍历与事件夹具清单回归。"""
import asyncio
import json
import shutil
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from evals import checks, run_eval
from tools import refresh_fixture_ids

pytestmark = pytest.mark.fast_contract


@pytest.mark.parametrize("marker", ["description.md", run_eval.TRANSCRIPT, "bad-json"])
def test_f04_invalid_expected_stays_in_denominator(tmp_path, monkeypatch, capsys, marker):
    shutil.copytree(run_eval.FIXTURES / "coding_loop", tmp_path / "coding_loop")
    broken = tmp_path / "broken"
    broken.mkdir()
    if marker == "bad-json":
        (broken / "expected.json").write_text("{", encoding="utf-8")
    else:
        (broken / marker).touch()
    monkeypatch.setattr(run_eval, "FIXTURES", tmp_path)

    assert run_eval.main(["--model", "fake"]) == 1
    capture = capsys.readouterr()
    report, summary = capture.out.rstrip().rsplit("\n", 1)
    assert summary == "成功率 1/2"
    report = json.loads(report)
    assert {case["fixture"]: case["ok"] for case in report["fixtures"]} == {"broken": False, "coding_loop": True}
    assert "broken" in capture.err and "expected.json" in capture.err
    assert run_eval.main(["--model", "fake", "--fixture", "broken"]) == 1


@pytest.mark.parametrize("invalid", ["graph", "schema"])
def test_f06_fake_batch_scores_fixtures_after_invalid_loop(tmp_path, monkeypatch, capsys, invalid):
    shutil.copytree(run_eval.FIXTURES / "coding_loop", tmp_path / "coding_loop")
    broken = tmp_path / "aa-bad"
    broken.mkdir()
    assertion = "四个分析 model 并行"
    (broken / "expected.json").write_text(json.dumps({"supported": True, "milestone": "M1", "must": [assertion]}),
                                          encoding="utf-8")
    (broken / "description.md").write_text("injected", encoding="utf-8")
    (broken / run_eval.TRANSCRIPT).touch()
    model = {"kind": "model", "params": {"prompt": "local", "output_schema": {"type": "object"}}}
    edges = [{"from": "absent", "to": node} for node in "abcd"] if invalid == "graph" else [{"to": "a"}]
    loop = {"schema": "pulseloop.loop/2", "name": "broken", "nodes": dict.fromkeys("abcd", model), "edges": edges}
    create = run_eval.creator.create

    async def replay(description, **kwargs):
        if description == "injected":
            return SimpleNamespace(loop=loop, ok=True, reason="injected", usage={}, turns=0, prompt_tokens={})
        return await create(description, **kwargs)

    monkeypatch.setattr(run_eval, "FIXTURES", tmp_path)
    monkeypatch.setattr(run_eval.creator, "create", replay)
    assert run_eval.main(["--model", "fake"]) == 1
    report, summary = capsys.readouterr().out.rstrip().rsplit("\n", 1)
    report = json.loads(report)
    assert summary == "成功率 1/2" and (report["passed"], report["total"]) == (1, 2)
    bad, good = report["fixtures"]
    assert (bad["fixture"], bad["ok"], good["fixture"], good["ok"]) == ("aa-bad", False, "coding_loop", True)
    diagnostic = "UNKNOWN_NODE" if invalid == "graph" else "'from' is a required property"
    assert any(diagnostic in message for message in bad["validate"])
    assert bad["must"] == [{"assertion": assertion, "ok": False, "reason": "定义未通过验证"}]


@pytest.mark.parametrize("leaf, expected", [
    ({"enum": ["STOP", "GO"]}, True),
    ({"enum": ["GO", "STOP"]}, True),
    (None, True),
    ({"const": "STOP"}, False),
    ({"type": "integer", "minimum": 2, "maximum": 1}, False),
    ({"type": "string", "pattern": "^[AB]$"}, None),
], ids=["stop-go", "go-stop", "open-object", "forced-stop", "impossible", "no-witness"])
def test_f06_parallel_verdict_requires_legal_output_evidence(leaf, expected):
    model = {"kind": "model", "params": {"prompt": "local", "output_schema": {"type": "object"}}}
    schema = {"type": "object"}
    if leaf is not None:
        schema.update(required=["route"], properties={"route": leaf})
    prior = {"kind": "model", "params": {"prompt": "local", "output_schema": schema}}
    nodes = {"prior": prior, "source": model, **dict.fromkeys("abcd", model)}
    route = {"from": "prior", "to": "source"}
    if leaf is None or "minimum" not in leaf:
        route["when"] = {"field": "route", "equals": "GO"}
    loop = {"schema": "pulseloop.loop/2", "name": "analysis", "nodes": nodes,
            "edges": [route, *({"from": "source", "to": node} for node in "abcd")]}
    assert checks.deterministic(loop, "四个分析 model 并行") is expected


@pytest.mark.parametrize("width, valid_last", [
    (1, False), (32, False), (256, False), (512, False), (1024, False), (1024, True),
])
def test_f06_coalesces_outputs_with_same_route_and_template_input(width, valid_last, monkeypatch):
    from jsonschema import _keywords
    from pulseloop.kernel import graph, scheduler, types

    schema = {"type": "object", "properties": {"route": {"type": "string"}},
              "enum": [{"route": "GO", "ignored": index} for index in range(width)]}
    if valid_last:
        schema["properties"]["ignored"] = {"minimum": width - 1}
    model = {"kind": "model", "params": {"prompt": "offline", "output_schema": {"type": "object"}}}
    nodes = {**dict.fromkeys(("source", *"abcd"), model),
             "prior": {"kind": "model", "params": {**model["params"], "output_schema": schema}},
             "next": {"kind": "model", "params": {"prompt": "{{inputs.prior.route}}", "output_schema": schema}},
             "end": {"kind": "notify", "params": {"channel": "stdout", "message": "完"}, "ends": "success"}}
    edges = [{"from": "prior", "to": "next"},
             {"from": "next", "to": "end", "when": {"field": "route", "equals": "GO"}},
             {"from": "end", "to": "source"}, *({"from": "source", "to": n} for n in "abcd")]
    loop = {"schema": "pulseloop.loop/2", "name": "analysis", "nodes": nodes, "edges": edges}
    assert not types.validate("loop", loop) and not graph.check(loop)
    calls = []
    plan = scheduler.plan
    comparisons = []
    equal = _keywords.equal

    def counted(*args, **kwargs):
        calls.append(None)
        return plan(*args, **kwargs)

    def compare(left, right):
        comparisons.append(None)
        return equal(left, right)

    monkeypatch.setattr(scheduler, "plan", counted)
    monkeypatch.setattr(_keywords, "equal", compare)
    assert checks.deterministic(loop, "四个分析 model 并行") is False
    assert len(calls) == 4  # prior、next、end 和整轮结束
    assert len(comparisons) <= 4  # 每节点最多一次默认采样及一次外带样本的枚举核验


@pytest.mark.parametrize("key, array_read", [("0", (True, "ok")), ("²", (False, None)), ("０", (False, None))])
def test_f06_template_projection_uses_runtime_indices(key, array_read):
    from pulseloop.kernel import template

    array, mapping = {"values": ["ok"]}, {"values": {key: "ok"}}
    field = f"values.{key}"

    def read(output):
        try:
            return True, template.resolve(f"inputs.prior.{field}", {"inputs": {"prior": output}})
        except template.TemplateError:
            return False, None

    assert read(array) == array_read
    assert read(mapping) == (True, "ok")
    options, complete = checks._output_options({"enum": [array, mapping]}, array, (), read_fields=[field])
    assert complete
    assert len(options) == (1 if array_read[0] else 2)
    assert {read(output) for output in options} == {read(array), read(mapping)}

    null, missing = {"values": {key: None}}, {"values": {}}
    options, complete = checks._output_options({"enum": [null, missing]}, missing, (), read_fields=[field])
    assert complete and len(options) == 2
    assert {read(output) for output in options} == {(False, None), (True, None)}


def test_f06_enum_representative_still_satisfies_referenced_constraints(monkeypatch):
    from jsonschema import _keywords

    # 根内引用刻意落在 enum 下，检查其余约束时仍须解析原根。
    policy = {"required": ["verified"], "properties": {"verified": {"enum": [True]}}}
    invalid = [{"route": "GO", "policy": policy, "ignored": i} for i in range(256)]
    valid = {"route": "GO", "policy": policy, "verified": True}
    schema = {"type": "object", "enum": [*invalid, valid], "$ref": "#/enum/0/policy"}
    comparisons = []
    equal = _keywords.equal

    def compare(left, right):
        comparisons.append(None)
        return equal(left, right)

    monkeypatch.setattr(_keywords, "equal", compare)
    options, complete = checks._output_options(schema, invalid[0], (), read_fields=["route"])
    assert complete and options == [valid]
    assert len(comparisons) == 2  # 外带样本检查根 enum，合法代表检查嵌套 enum


def test_f06_partial_enum_validation_preserves_runtime_dialect():
    invalid = {"route": "GO", "items": ["invalid"]}
    valid = {"route": "GO", "items": [1]}
    schema = {"$schema": "http://json-schema.org/draft-07/schema#", "enum": [invalid, valid],
              "properties": {"items": {"prefixItems": [{"type": "integer"}]}}}
    options, complete = checks._output_options(schema, invalid, (), read_fields=["route"])
    assert complete and options == [valid]


def _replay_audit(items, questions, recorded_questions=None):
    loop = {"nodes": {}, "edges": []}
    entry = {"role": "audit", "artifact_digest": run_eval.artifact_digest(loop),
             "content": json.dumps({"results": items})}
    if recorded_questions is not None:
        entry["audit_questions_digest"] = run_eval.audit_questions_digest(recorded_questions)
    verdicts, _, _ = asyncio.run(run_eval.audit(run_eval.ReplayModel([entry]), loop, questions, model=None))
    return [verdict["ok"] for verdict in verdicts]


def test_f05_positional_replay_requires_exact_ordered_questions():
    items = [{"ok": True}, {"ok": True}]
    questions = ["第一个问题", "第二个问题"]
    assert _replay_audit(items, questions) == [False, False]
    assert _replay_audit(items, questions, questions) == [True, True]
    assert _replay_audit(items, ["另一个问题", questions[1]], questions) == [False, False]
    assert _replay_audit(items, questions[::-1], questions) == [False, False]


@pytest.mark.parametrize("field", ["assertion", "question"])
def test_f05_named_replay_requires_matching_original_text(field):
    items = [{field: "录制问题", "ok": True}]
    assert _replay_audit(items, ["录制问题"]) == [True]
    assert _replay_audit(items, ["修改后"]) == [False]
    assert _replay_audit(items, ["修改后"], ["修改后"]) == [False]


def test_f08_check_list_covers_discovered_positive_event_fixtures():
    root = Path(__file__).resolve().parents[2]
    discovered = set((root / "evals" / "fixtures").rglob("events.jsonl"))
    discovered.update((root / "tests" / "contracts" / "examples").glob("*event*.jsonl"))
    # 故意构造坏 ID 的文件按路径在此排除，目前反例均在测试中临时生成。
    intentionally_invalid = set()
    missing = discovered - intentionally_invalid - set(refresh_fixture_ids.CHECKED)
    assert not missing, sorted(path.relative_to(root).as_posix() for path in missing)


@pytest.mark.parametrize("cycle", [False, True], ids=["chain", "cycle"])
def test_f12_descendants_only_scans_edge_input_once(cycle, monkeypatch):
    visits = Counter()

    def counted_edges(counter):
        class CountedEdges(list):
            def __iter__(self):
                for edge in super().__iter__():
                    visits[counter] += 1
                    yield edge
        return CountedEdges

    input_edges, buckets = counted_edges("input"), counted_edges("adjacent")
    monkeypatch.setattr(checks, "defaultdict", lambda _: defaultdict(buckets))
    size = 512
    edges = input_edges({"from": str(i), "to": str(i + 1)} for i in range(size - 1))
    if cycle:
        edges.append({"from": str(size - 1), "to": "0"})
    nodes = {str(i): {"kind": "model"} for i in range(size)}
    nodes["0"] = {"kind": "check"}
    nodes[str(size - 1)] = {"kind": "judge"}
    loop = {"nodes": nodes, "edges": edges, "publish": {"to": "main"}}
    publish = "有顶层 publish 且 require_human 不为 false（描述说合并前要人确认）"
    downstream = "judge 在 check 之后"
    parallel = "四个分析 model 并行"

    assert checks.deterministic(loop, publish)
    assert not visits
    assert checks.deterministic(loop, downstream)
    assert visits == {"input": len(edges), "adjacent": len(edges)}

    visits.clear()
    assert checks.deterministic_checks(loop, [publish, downstream, parallel]) == {
        publish: True, downstream: True, parallel: False,
    }
    assert visits["input"] == len(edges)

"""N 线 ops-fix6（第六轮）模拟回归：A-09 调用方输出过结果契约、A-02 默认样本遵守 schema 约束、
D-10 重入条件的假判定与 explain、D-11 restart 新支线的下一轮基线。只在内存里折叠，不跑程序、不调模型。"""
import asyncio

import pytest

from pulseloop.kernel import types
from pulseloop.services.common import Hooks
from pulseloop.services.explain import explain
from pulseloop.services.simulate import ZERO, sample, simulate
from tests.services.test_services_fix5 import SCORES, _PerRound, _q6_loop

pytestmark = pytest.mark.fast_contract


def loop(nodes, edges=(), **extra):
    return {"schema": "pulseloop.loop/2", "name": "probe", "nodes": nodes, "edges": list(edges), **extra}


def sim(lp, **kw):
    seen = []
    out = asyncio.run(simulate(lp, hooks=Hooks(on_event=lambda e, s: seen.append(e)), **kw))
    bad = [(e["seq"], e["type"], [er.message for er in types.validate("event", e)]) for e in seen if types.validate("event", e)]
    assert bad == [], bad   # A-09：模拟发出的每一条事件都过事件契约
    return out, seen


CHECK = {"kind": "check", "params": {"provider": "tests"}}


@pytest.mark.parametrize("given", [{"status": "pass"}, {"status": "pass", "findings": [], "extra_sample": True}],
                         ids=["missing_findings", "undeclared_field"])
def test_a09_caller_check_output_must_pass_checker_contract(given):
    """A-09：outputs 给的 check 输出缺 findings、或带未声明字段，都按 invalid_output 失败（与真跑同一条路），记进 problems，不接纳。"""
    out, seen = sim(loop({"c": CHECK}), outputs={"c": given})
    failed = [e["payload"]["result"]["error"]["kind"] for e in seen if e["type"] == "node_failed"]
    assert failed and set(failed) == {"invalid_output"}
    assert not any(e["type"] == "node_finished" and e["node"] == "c" for e in seen)
    assert not any(e["payload"]["accepted"] for e in seen if e["type"] == "round_finished")
    assert out.status == "failure" and any("checker 契约" in p["message"] for p in out.data["problems"])


@pytest.mark.parametrize("kind,given", [("judge", {"verdict": "maybe", "reasons": []}), ("judge", {"verdict": "pass"}),
                                        ("notify", {"delivered": True})])
def test_a09_caller_judge_and_notify_outputs_checked_against_their_shapes(kind, given):
    """A-09：judge、notify 等种类同样按各自的结果形状核对调用方给的输出。"""
    params = {"prompt": "p", "provider": "deepseek"} if kind == "judge" else {"message": "m"}
    out, seen = sim(loop({"n": {"kind": kind, "params": params}}), outputs={"n": given})
    assert any(e["type"] == "node_failed" and e["payload"]["result"]["error"]["kind"] == "invalid_output" for e in seen)
    assert out.status == "failure"


def test_a09_valid_caller_check_output_still_accepted():
    out, seen = sim(loop({"c": CHECK}), outputs={"c": {"status": "warn", "findings": [{"severity": "warn", "message": "m"}]}})
    assert out.status == "success" and out.data["problems"] == []


def test_a02_default_sample_respects_bounds_and_reaches_successor():
    """A-02：必填整数 score 上下限都是 1 的 model 节点，默认样本给 1，模拟成功并跑到条件后继。"""
    schema = {"type": "object", "required": ["score"], "properties": {"score": {"type": "integer", "minimum": 1, "maximum": 1}}}
    lp = loop({"measure": {"kind": "model", "params": {"prompt": "m", "output_schema": schema}},
               "accept": {"kind": "notify", "params": {"message": "ok"}}},
              [{"from": "measure", "to": "accept", "when": {"field": "score", "equals": 1}}])
    out, seen = sim(lp)
    assert out.status == "success" and out.data["problems"] == []
    assert not any(e["type"] == "node_failed" for e in seen)
    assert any(e["type"] == "node_finished" and e["node"] == "accept" for e in seen)


def test_a02_sample_keywords():
    """A-02：const、enum、最小最大（含 exclusive）、multipleOf、最小长度、minItems、required、类型都遵守。"""
    schema = {"type": "object", "required": ["a", "b", "c", "d", "e", "f"], "properties": {
        "a": {"const": 3}, "b": {"enum": ["x", "y"]}, "c": {"type": "number", "exclusiveMinimum": 0.5, "maximum": 0.9},
        "d": {"type": "integer", "multipleOf": 7, "minimum": 10}, "e": {"type": "string", "minLength": 3},
        "f": {"type": "array", "minItems": 2, "items": {"type": "integer", "minimum": -3, "maximum": -2}}}}
    got, ok = sample(schema)
    assert ok and got["a"] == 3 and got["b"] == "x" and 0.5 < got["c"] <= 0.9 and got["d"] == 14 and len(got["e"]) == 3
    assert got["f"] == [-2, -2]


def test_a02_unsatisfiable_schema_reports_instead_of_failing():
    """A-02：构造不出的 schema（最小值大于最大值）不走失败路径：problems 写"无法为节点 X 构造样本，请用 outputs 指定"，
    节点按成功的占位输出继续（path 标 unverified），不触发重试，终态不因此变 failure。"""
    schema = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer", "minimum": 5, "maximum": 1}}}
    out, seen = sim(loop({"m": {"kind": "model", "params": {"prompt": "x", "output_schema": schema}}}))
    assert not any(e["type"] in ("node_failed", "retry_scheduled") for e in seen)
    assert [p["message"].split("（")[0] for p in out.data["problems"]] == ["无法为节点 m 构造样本，请用 outputs 指定"]
    assert out.data["problems"][0]["unverified"] is True
    assert any(step.get("unverified") for step in out.data["path"] if step["step"] == "run")
    assert out.status == "success"


REENTRY = loop({"check": CHECK, "done": {"kind": "notify", "params": {"message": "ok"}, "ends": "success"}},
               [{"from": "check", "to": "done", "when": {"field": "status", "in": ["pass", "fail"]}}],
               iteration={"max_rounds": 2, "reentry": {"precondition": "check"}})


def test_d10_failing_reentry_check_ends_before_round_two_like_real_run():
    """D-10：outputs 给重入条件 check 失败时，模拟在第 2 轮开始前以与真跑相同的结果结束：failure / unrecoverable，
    reason 同 rounds._reentry 的句子，判定记在第 1 轮的 rule_evaluated，没有第 2 条 round_started。"""
    out, seen = sim(REENTRY, rounds=None, outputs={"check": {"status": "fail", "findings": []}})
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    assert out.reason == "reentry.precondition check 未通过：fail；第 2 轮未开始"
    assert [e["round"] for e in seen if e["type"] == "round_started"] == [1]
    rule = next(e for e in seen if e["type"] == "rule_evaluated")
    assert rule["round"] == 1 and rule["payload"]["key"] == "/iteration/reentry/precondition"
    assert rule["payload"]["output"]["passed"] is False and rule["payload"]["output"]["round"] == 2
    assert seen[-1]["type"] == "run_finished" and seen[-1]["payload"]["reason"] == out.reason


def test_d10_reentry_without_outputs_passes_and_is_marked_unverified():
    """D-10：没给输出时按通过处理，跑满两轮，并在结果里标明"未验证"。"""
    out, seen = sim(REENTRY, rounds=None)
    assert out.status == "success" and [e["round"] for e in seen if e["type"] == "round_started"] == [1, 2]
    assert [p for p in out.data["problems"] if p.get("unverified") and "未验证" in p["message"] and p["node"] == "check"]
    assert any(step["step"] == "reentry" and step.get("unverified") for step in out.data["path"])


def test_d10_explain_lists_reentry_precondition():
    """D-10：explain 的迭代段列出重入条件。"""
    lines = asyncio.run(explain(REENTRY)).data["iteration"]
    assert any("重入条件" in x and "check" in x for x in lines)
    plain = dict(REENTRY, iteration={"max_rounds": 2})
    assert not any("重入条件" in x for x in asyncio.run(explain(plain)).data["iteration"])


def _created_and_next_base(seen):
    created = next(e for e in seen if e["type"] == "branch_created")
    start = next(e for e in seen if e["type"] == "round_started" and e["seq"] > created["seq"])
    return created["payload"]["commit"], start["payload"]["base_commit"]


def test_d11_restart_best_next_round_base_is_the_created_commit():
    """D-11（Q6 形状）：restart best 选中第 1 轮，branch_created 的来源提交等于下一条 round_started 的 base。"""
    _, seen = sim(_q6_loop(), answer="restart", rounds=None, outputs=_PerRound({"score": v} for v in SCORES))
    created, base = _created_and_next_base(seen)
    assert created == f"{1:040x}" and base == created


def test_d11_restart_from_seed_unchanged():
    """D-11：restart 从 seed 出发时新支线来源与下一轮 base 仍是基线。"""
    lp = _q6_loop()
    lp["iteration"] = {"max_rounds": 3, "metrics": lp["iteration"]["metrics"],
                       "restart": {"when": ["builtin:rounds 1"], "from": "seed"}}
    _, seen = sim(lp, rounds=None, outputs={"step": {"score": 1}})
    created, base = _created_and_next_base(seen)
    assert created == ZERO and base == ZERO

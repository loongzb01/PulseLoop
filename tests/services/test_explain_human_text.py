"""explain 人话与内核语义一致性的逐项回归（审计 E1-E7）。

每个用例都对照 services.simulate 的实际走向断言 explain 文案：
explain 怎么说，simulate 就怎么走。"""
import asyncio
import copy
import json
from pathlib import Path

import pytest

from pulseloop.services.explain import explain
from pulseloop.services.simulate import simulate
from tests.services.services_helpers import EXAMPLES

pytestmark = pytest.mark.fast_contract
FIX = Path(__file__).parent / "fixtures"

RECOVERY_ROUND_OUTCOME = "走过失败分流的这一轮仍按失败收尾，除非分流链到达 ends=success 的节点"


def _load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _node_text(loop, node):
    out = asyncio.run(explain(loop, node=node))
    assert out.status == "success"
    return "\n".join(out.data["lines"])


def _ran(out):
    return [s["node"] for s in out.data["path"] if s["step"] == "run"]


# ---------- E1：失败分流走过的轮仍按失败收尾（除非到达 ends=success） ----------

def test_e1_failure_route_round_still_fails_unless_ends_success():
    loop = _load("a_retry_when_warn.loop.json")  # chk(when=warn) 重试耗尽后字段边分流到 fix
    sim = asyncio.run(simulate(loop, outputs={"chk": [{"status": "warn", "findings": []}] * 3}))
    assert sim.status == "failure" and sim.data["rounds"] == [{"round": 1, "outcome": "failure"}]
    assert RECOVERY_ROUND_OUTCOME in _node_text(loop, "chk")

    rescued = copy.deepcopy(loop)
    rescued["nodes"]["fin"] = {"kind": "program", "timeout_seconds": 60, "params": {"argv": ["true"]},
                               "ends": "success"}
    rescued["edges"].append({"from": "fix", "to": "fin"})
    sim2 = asyncio.run(simulate(rescued, outputs={"chk": [{"status": "warn", "findings": []}] * 3}))
    assert sim2.status == "success"
    assert RECOVERY_ROUND_OUTCOME in _node_text(rescued, "chk")


# ---------- E2：节点崩溃（无输出）只走 on_failure 边，不走字段条件边 ----------

def test_e2_crash_only_takes_on_failure_edge_and_explain_distinguishes():
    loop = _load("b_two_fail_edges.loop.json")
    crash = asyncio.run(simulate(loop, outputs={"chk": "fail"}))  # 无输出的崩溃
    assert crash.status == "failure"
    assert _ran(crash) == ["chk", "fixb"] and "fixa" not in _ran(crash)
    text = _node_text(loop, "chk")
    assert "输出 status = fail 时 → fixa" in text          # 业务输出失败才走字段边
    assert "重试配额用完仍失败时 → fixb（on_failure 边）" in text  # 崩溃只走 on_failure 边

    biz = asyncio.run(simulate(loop, outputs={"chk": {"status": "fail", "findings": []}}))
    assert set(_ran(biz)) == {"chk", "fixa", "fixb"}        # 带输出的业务失败两条边都走


# ---------- E3：gate 放行条件是"没有 fail/block"，warn 默认放行 ----------

def test_e3_gate_warn_passes_by_default_and_text_says_so():
    loop = _load("d_gate_warn_default.loop.json")
    sim = asyncio.run(simulate(loop, outputs={"chk": {"status": "warn", "findings": []}}))
    assert sim.status == "success"  # warn 默认放行
    text = _node_text(loop, "g")
    assert "上游没有 fail 或 block 才放行（warn 默认放行）" in text
    assert "上游判决全部通过" not in text


def test_e3_gate_on_warn_fail_counts_warn_as_blocked():
    loop = _load("d_gate_warn_fail.loop.json")
    sim = asyncio.run(simulate(loop, outputs={"chk": {"status": "warn", "findings": []}}))
    assert sim.status == "failure"
    assert "有 warn 时也算不放行" in _node_text(loop, "g")


# ---------- E4：无业务 retry 的节点仍先消耗默认基础设施配额 ----------

def test_e4_on_failure_uses_default_infra_retry_before_failure_edge():
    loop = _load("b2_on_failure_no_retry.loop.json")
    text = _node_text(loop, "chk")
    assert "它自己后端或输出出错则原地重跑 1 次" in text
    assert "重试用完仍失败 → oops" in text
    assert "失败分流：重试配额用完仍失败时 → oops（on_failure 边）" in text


# ---------- E5：gate on_warn=needs_human 不泄露枚举原文 ----------

def test_e5_gate_on_warn_needs_human_in_human_words():
    loop = _load("d_gate_warn_needs_human.loop.json")
    text = _node_text(loop, "g")
    assert "有 warn 时暂停等人判断" in text and "needs_human" not in text
    sim = asyncio.run(simulate(loop, outputs={"chk": {"status": "warn", "findings": []}}, answer=None))
    assert sim.status == "paused"  # warn 触发一次等人暂停


# ---------- E6：retry.from 是祖先且被跳过时，不重试、直接按失败处理 ----------

def test_e6_retry_from_skipped_ancestor_does_not_retry():
    loop = _load("i2_retry_from_skipped.loop.json")
    loop["nodes"]["chk"]["join"] = "any"
    loop["nodes"]["chk"]["retry"] = {"from": "p1", "max": 2}
    sim = asyncio.run(simulate(loop, outputs={"p1": {"go": False}, "chk": "fail"}))
    assert sim.status == "failure" and sim.data["rounds"] == [{"round": 1, "outcome": "failure"}]
    assert not any(s["step"] == "retry" and s["node"] == "chk" for s in sim.data["path"])
    text = _node_text(loop, "chk")
    assert "若 p1 本轮被跳过则不重试、直接按失败处理" in text


# ---------- E7："回到 engineer 重做" 有空格 ----------

def test_e7_back_to_node_has_space():
    text = "\n".join(asyncio.run(explain(EXAMPLES / "loop_coding.json")).data["lines"])
    assert "回到 engineer 重做" in text and "engineer重做" not in text


def test_judge_needs_human_text_matches_pause_and_answer_semantics():
    loop = {"schema": "pulseloop.loop/2", "name": "judge_human", "edges": [],
            "nodes": {"review": {"kind": "judge", "params": {"prompt": "审"}, "ends": "success"}}}
    text = _node_text(loop, "review")
    assert "verdict 为 needs_human 时在该节点原地暂停问人，放行当 pass、驳回当 block" in text
    outputs = {"review": {"verdict": "needs_human", "reasons": []}}
    paused = asyncio.run(simulate(loop, outputs=outputs, answer=None))
    assert paused.status == "paused" and paused.data["path"][-1]["node"] == "review"
    assert asyncio.run(simulate(loop, outputs=outputs, answer="approve")).status == "success"
    assert asyncio.run(simulate(loop, outputs=outputs, answer="reject")).status == "failure"

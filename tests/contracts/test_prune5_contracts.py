"""第五轮 N 线（contracts-prune5）契约回归：没实现的字段与取值不进契约。"""
import copy

import pytest

from pulseloop.kernel import types
from tests.contracts.test_schemas import example, load, validator


@pytest.mark.fast_contract
def test_n2_params_loop_removed_result_history_kept():
    """N2：loop.schema 不再有 params_loop；result.schema 的子 loop 历史结果形状保留（2026-11-02 创建层决定）。"""
    assert "params_loop" not in load("loop")["$defs"]
    assert not hasattr(types, "ParamsLoop")
    result = load("result")
    assert "out_loop" in result["$defs"] and "loop" in result["properties"]["kind"]["enum"]


@pytest.mark.fast_contract
def test_n3_restart_from_human_rejected():
    """N3：iteration.restart.from 只剩 best/seed 与 program；"human" 没有实现，不进契约。"""
    good = example("loop_iterative.json")
    assert good["iteration"]["restart"]["from"] == "best"
    v = validator("loop")
    for ok in ("best", "seed"):
        loop = copy.deepcopy(good)
        loop["iteration"]["restart"]["from"] = ok
        assert v.is_valid(loop), list(v.iter_errors(loop))
    bad = copy.deepcopy(good)
    bad["iteration"]["restart"]["from"] = "human"
    assert not v.is_valid(bad)
    assert [x.value for x in types.RestartFrom] == ["best", "seed"]


@pytest.mark.fast_contract
def test_n4_merge_and_reentry_trigger_args_rejected():
    """N4：iteration.merge、reentry.trigger、reentry.args 没有消费者，不进契约；reentry.precondition 保留；
    rule_evaluated 的 slot 不再有 merge。"""
    v = validator("loop")
    base = example("loop_iterative.json")
    ok = copy.deepcopy(base)
    ok["iteration"]["reentry"] = {"precondition": "backtest"}
    assert v.is_valid(ok), list(v.iter_errors(ok))
    prog = {"argv": ["python3", "m.py"], "timeout_seconds": 5}
    for mutate in (lambda it: it.update(merge=prog),
                   lambda it: it.update(reentry={"trigger": "manual", "precondition": "backtest"}),
                   lambda it: it.update(reentry={"args": {}, "precondition": "backtest"})):
        bad = copy.deepcopy(base)
        mutate(bad["iteration"])
        assert not v.is_valid(bad)
    slot = load("event")["$defs"]["p_rule_evaluated"]["properties"]["slot"]["enum"]
    assert slot == ["accept", "exit", "pause", "restart", "decide", "restart_from"]
    assert not hasattr(types, "ReentryTrigger")


def _bare(etype, payload):
    return {"schema": "pulseloop.event/2", "run_id": "r", "seq": 3, "ts": "2026-10-09T10:00:00Z", "type": etype,
            "round": 1, "branch": "main", "because": "x", "id": "sha256:" + "0" * 64, "payload": payload}


@pytest.mark.fast_contract
def test_n5_values_without_producer_rejected():
    """N5：human_action 的 skip/retry/pause、round_finished.accepted_by=human、decision.by=human 没有产出路径，
    在全部已入库日志里出现 0 次，不进契约；同一位置的在用取值照常通过。"""
    v = validator("event")
    for action in ("skip", "retry", "pause"):
        assert not v.is_valid(_bare("human_action", {"action": action, "by": "demo-user", "pause_seq": 2, "after_seq": 2}))
    assert v.is_valid(_bare("human_action", {"action": "approve", "by": "demo-user", "pause_seq": 2, "after_seq": 2}))
    rf = {"outcome": "success", "tree": "c" * 40, "commit": "d" * 40, "accepted": True}
    assert not v.is_valid(_bare("round_finished", {**rf, "accepted_by": "human"}))
    assert v.is_valid(_bare("round_finished", {**rf, "accepted_by": "judge"}))
    assert not v.is_valid(_bare("decision", {"action": "continue", "by": "human"}))
    assert v.is_valid(_bare("decision", {"action": "continue", "by": "builtin"}))
    assert {x.value for x in types.HumanAction} == {"approve", "reject", "stop", "select", "allow", "revert_files",
                                                    "reject_round", "note", "continue", "restart"}
    assert "human" not in {x.value for x in types.AcceptedBy} | {x.value for x in types.DecisionBy}


@pytest.mark.fast_contract
def test_n6_descriptions_match_facts():
    """N6：节点数 7、catalog 三段各 ≤2000 token（R71）、产物目录带轮号。"""
    loop, catalog, result = load("loop"), load("catalog"), load("result")
    assert len(loop["$defs"]["kind"]["enum"]) == 7 and loop["$defs"]["kind"]["description"].startswith("7 种")
    assert "三段" in catalog["description"] and "2000" in catalog["description"] and "两千" not in catalog["description"]
    assert "7 种可运行节点，另保留子 loop 的历史结果形状" in result["description"]
    assert "nodes/r<round>/<node>.<attempt>/" in result["properties"]["artifacts"]["description"]
    for name in ("loop", "catalog", "result", "event"):
        assert "8 种" not in str(load(name)), name

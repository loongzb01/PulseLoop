"""retry-continue（2026-11-26）kernel 侧：A1-2 图校验；A2-1 接着改的 retry_scheduled 不带恢复字段、because 写明接着改。"""
import pytest

from pulseloop.kernel import events as E
from pulseloop.kernel import graph, types

pytestmark = pytest.mark.fast_contract


def loop(src_kind="agent", mode="continue"):
    retry = {"from": "a", "max": 2}
    if mode:
        retry["mode"] = mode
    a = ({"kind": "agent", "params": {"task": "t"}} if src_kind == "agent"
         else {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["true"]}})
    return {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"a": a, "j": {"kind": "judge", "params": {"prompt": "p", "backend": "codex"}, "retry": retry}},
            "edges": [{"from": "a", "to": "j"}]}


def test_a1_2_continue_from_non_agent_is_an_error_with_executable_fix():
    """A1-2：mode=continue 时 retry.from 必须是 agent，否则 CONTINUE_NOT_AGENT，fix 是能直接执行的命令。"""
    lp = loop("program")
    assert not types.validate("loop", lp)
    errors = [e for e in graph.check(lp) if e["code"] == "CONTINUE_NOT_AGENT"]
    assert errors == [{"code": "CONTINUE_NOT_AGENT", "at": "/nodes/j/retry/mode", "fix": "set j.retry.mode null",
                       "message": errors[0]["message"]}]
    assert "program" in errors[0]["message"] and "agent" in errors[0]["message"]


@pytest.mark.parametrize("src_kind,mode", [("agent", "continue"), ("agent", "redo"), ("agent", None),
                                           ("program", "redo"), ("program", None)])
def test_a1_2_other_shapes_pass(src_kind, mode):
    """A1-2：回到 agent 的 continue、任何 redo、不写 mode 都不报这条。"""
    assert not [e for e in graph.check(loop(src_kind, mode)) if e["code"] == "CONTINUE_NOT_AGENT"]


C = dict(run_id="r", ts="2026-11-26T00:00:00Z", round=1, branch="main", node="a", attempt=1, trigger="j", remaining=1)


def test_a2_1_continue_retry_event_has_no_restore_fields_and_says_so():
    """A2-1：接着改的 retry_scheduled 没有 restored_tree/restored_paths/kept_writers，because 写明接着改、不说"恢复到…开始前"；
    方式不进 payload，事件 id 与同内容的 redo 事件相同（id 不含 because）。"""
    ev = E.retry_scheduled(**C, note="n", mode="continue")
    assert not {"restored_tree", "restored_paths", "kept_writers"} & ev["payload"].keys()
    assert ev["because"] == "j 未通过，回到 a 重跑，第 2 次尝试，还剩 1 次；在原会话里接着改，不撤回改动"
    assert "恢复到" not in ev["because"]
    assert ev["id"] == E.retry_scheduled(**C, note="n")["id"]
    assert not types.validate("event", {**ev, "seq": 1})
    with pytest.raises(ValueError):
        E.retry_scheduled(**C, note="n", mode="continue", restored_tree="0" * 40)


def test_a2_6_redo_because_unchanged():
    """A2-6：不给 mode（redo 与基础设施重跑）because 与改前逐字相同。"""
    ev = E.retry_scheduled(**C, note="n", restored_tree="a" * 40)
    assert ev["because"] == "j 未通过，回到 a 重跑，第 2 次尝试，还剩 1 次；工作树已恢复到 a 第 1 次尝试开始前（aaaaaaa）"

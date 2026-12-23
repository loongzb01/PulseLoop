"""retry_scheduled.restored_tree（2026-10-20）：重跑前工作树已恢复成的树。可选、git oid、进 because，reducer 照常折叠。"""
import pytest

from tests.kernel.kernel_helpers import OID, coding_run, example, numbered
from pulseloop.kernel import events as E
from pulseloop.kernel import types
from pulseloop.kernel.state import State, reduce

pytestmark = pytest.mark.fast_contract

C = {"run_id": "r9", "ts": "2026-10-09T10:00:00Z", "round": 1, "branch": "main"}


def _retry(**kw):
    return E.retry_scheduled(**C, node="engineer", attempt=1, trigger="tests", remaining=1, **kw)


def test_restored_tree_is_optional_and_in_because():
    plain, restored = _retry(), _retry(restored_tree=OID["e"])
    assert "restored_tree" not in plain["payload"]
    assert plain["because"] == "tests 未通过，回到 engineer 重跑，第 2 次尝试，还剩 1 次"
    assert restored["payload"]["restored_tree"] == OID["e"]
    assert restored["because"] == plain["because"] + f"；工作树已恢复到 engineer 第 1 次尝试开始前（{OID['e'][:7]}）"
    assert plain["id"] != restored["id"]  # 恢复到哪棵树是事件身份的一部分
    for ev in numbered([plain, restored]):
        assert types.validate("event", ev) == []


def test_path_restore_because_does_not_claim_a_tree_before():
    """按路径回滚（2026-10-29，bughunt3-restore B4）：restored_tree 是回滚后的实际树，不等于任何 tree_before；
    payload 带 restored_paths 与 kept_writers（排好序），because 写撤回了几个文件、保留了谁，不说"恢复到…开始前"。"""
    plain = _retry()
    ev = _retry(restored_tree=OID["e"], restored_paths={"src/b.py", "src/a.py"}, kept_writers=("side",))
    assert ev["payload"]["restored_paths"] == ["src/a.py", "src/b.py"] and ev["payload"]["kept_writers"] == ["side"]
    assert ev["because"] == plain["because"] + f"；已撤回 engineer 改的 2 个文件（保留 side 的结果），工作树现为 {OID['e'][:7]}"
    assert "开始前" not in ev["because"]
    empty = _retry(restored_tree=OID["e"], restored_paths=[], kept_writers=())
    assert empty["payload"]["restored_paths"] == [] and "kept_writers" not in empty["payload"]
    assert "已撤回 engineer 改的 0 个文件，工作树现为" in empty["because"]
    for x in numbered([ev, empty]):
        assert types.validate("event", x) == []


def test_restored_tree_must_be_a_git_oid():
    ev = numbered([_retry(restored_tree=OID["e"])])[0]
    ev["payload"]["restored_tree"] = "e" * 7
    assert types.validate("event", ev)


def test_reducer_folds_retry_with_restored_tree():
    evs = coding_run(example("loop_coding.json"))
    i = next(i for i, e in enumerate(evs) if e["type"] == "retry_scheduled")
    p = evs[i]["payload"]
    evs[i] = E.retry_scheduled(**{**C, "ts": evs[i]["ts"]}, node="engineer", attempt=1, trigger="tests",
                               remaining=p["remaining"], note=p["note"], restored_tree=OID["b"])
    s = State()
    for ev in numbered(evs):
        s = reduce(s, ev, loop=example("loop_coding.json"))
    assert s.status == "finished" and s.node("engineer")["attempts"] == 2


def test_round_candidate_after_seq_distinguishes_a_returning_tree():
    """恢复工作树后候选可能回到先前的树：不带 after_seq 两条 id 相同（会被 store 去重），带上就不同；缺省不出现在 payload。"""
    first = E.round_candidate(**C, tree=OID["c"], changed_files=["src/a.py"])
    again = E.round_candidate(**C, tree=OID["c"], changed_files=["src/a.py"])
    marked = E.round_candidate(**C, tree=OID["c"], changed_files=["src/a.py"], after_seq=18)
    assert first["id"] == again["id"] != marked["id"]
    assert "after_seq" not in first["payload"] and marked["payload"]["after_seq"] == 18
    assert marked["because"] == first["because"]
    for ev in numbered([first, marked]):
        assert types.validate("event", ev) == []

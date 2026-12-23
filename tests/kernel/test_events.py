"""events.py：id 不含 ts/seq、规范 JSON、每个构造函数产出合法事件、because 确定且覆盖全部类型。"""
import hashlib

import pytest

from tests.kernel.kernel_helpers import coding_run, example, numbered
from pulseloop.kernel import events as E
from pulseloop.kernel import types

pytestmark = pytest.mark.fast_contract


def test_canonical_json_ignores_key_order():
    a = {"b": 1, "a": {"y": [1, 2], "x": "中文"}}
    b = {"a": {"x": "中文", "y": [1, 2]}, "b": 1}
    assert E.canonical_json(a) == E.canonical_json(b)
    assert E.canonical_json(a) == '{"a":{"x":"中文","y":[1,2]},"b":1}'.encode("utf-8")


def test_canonical_json_rejects_nan():
    with pytest.raises(ValueError):
        E.canonical_json({"x": float("nan")})


def test_digest_format():
    d = E.digest({"a": 1})
    assert d == "sha256:" + hashlib.sha256(b'{"a":1}').hexdigest()


def _started(ts="2026-10-09T10:00:00Z"):
    return E.node_started(run_id="r", ts=ts, round=1, branch="main", node="n", attempt=1, input_digest="sha256:" + "0" * 64)


def test_id_excludes_ts_and_seq():
    a, b = _started(), _started(ts="2030-01-01T00:00:00Z")
    assert a["id"] == b["id"] and a["ts"] != b["ts"]
    assert a["seq"] == 0
    assert {**a, "seq": 7}["id"] == a["id"]


def test_id_covers_identity_fields():
    a = _started()
    expect = E.digest({"run_id": "r", "type": "node_started", "round": 1, "branch": "main", "node": "n",
                       "attempt": 1, "payload": a["payload"]})
    assert a["id"] == expect
    other = E.node_started(run_id="r", ts=a["ts"], round=1, branch="main", node="n", attempt=2,
                           input_digest=a["payload"]["input_digest"])
    assert other["id"] != a["id"]


def test_id_uses_null_for_missing_node():
    ev = E.resumed(run_id="r", ts="2026-10-09T10:00:00Z", round=1, branch="main", pause_seq=3)
    assert "node" not in ev and "attempt" not in ev
    assert ev["id"] == E.event_id("r", "resumed", 1, "main", None, None, {"pause_seq": 3})


def test_after_seq_separates_identical_actions():
    c = {"run_id": "r", "ts": "2026-10-09T10:00:00Z", "round": 1, "branch": "main"}
    a = E.human_action(**c, after_seq=3, action="stop", by="demo-user")
    b = E.human_action(**c, after_seq=7, action="stop", by="demo-user")
    assert a["id"] != b["id"]


def test_payload_is_copied():
    usage = {"input_tokens": 1}
    ev = E.node_progress(run_id="r", ts="2026-10-09T10:00:00Z", round=1, branch="main", node="n", attempt=1,
                         usage=usage)
    usage["input_tokens"] = 99
    assert ev["payload"]["usage"] == {"input_tokens": 1}
    assert "note" not in ev["payload"]


def _all_events():
    evs = coding_run(example("loop_coding.json"))
    c = {"run_id": "r9", "ts": "2026-10-09T10:00:00Z", "round": 1, "branch": "main"}
    from tests.kernel.kernel_helpers import result
    evs += [
        E.node_failed(**c, result=result("x", "program", status="failed")),
        E.node_skipped(**c, node="y"),
        E.executor_selected(**c, node="x", attempt=1, executor={"backend": "opencode", "model": "opencode/a-free"},
                            subscription="opencode-zen-free", skipped=[]),
        E.executor_selected(**c, node="x", attempt=2, pool="cheap-agent",
                            executor={"backend": "commandcode", "model": "deepseek/m", "effort": "high"},
                            subscription="commandcode-goat",
                            skipped=[{"executor": {"backend": "opencode", "model": "opencode-go/m"}, "subscription": "opencode-go",
                                      "reason": "window_exhausted", "detail": "opencode-go 5 小时窗口已用 $12.00 / $12"}]),
        E.node_progress(**c, node="x", attempt=1, note="正在跑测试"),
        E.boundary_violation(**c, node="x", attempt=1, diff_digest="sha256:" + "1" * 64,
                             violations=[{"rule": "write_paths", "path": "docs/a.md", "action": "flagged"}]),
        E.boundary_resolved(**c, violation_seq=4, resolver="judge", resolution="allow", reasons=["无害"]),
        E.human_action(**c, after_seq=5, action="note", by="demo-user", note="注意边界"),
        E.human_action(**c, after_seq=6, action="select", by="demo-user", pause_seq=3, selection=["b1"]),
        E.decision(**c, action="restart", by="builtin", restart_from="best"),
        E.decision(**c, action="continue", by="builtin"),
        E.decision(**c, action="pause", by="builtin", rule="builtin:stall 3", pause_reason="no_progress"),
        E.rule_evaluated(**c, after_seq=3, slot="decide", key="/iteration/decide", output={"decision": "continue"},
                         usage={"seconds": 1.5}),
        E.node_progress(**c, node="x", attempt=1, lines=120, bytes=4096),
        E.published(**c, to="main", commit="d" * 40, previous="a" * 40),
        E.round_candidate(**c, tree="c" * 40, changed_files=["src/a.py"]),
        E.rule_evaluated(**c, after_seq=4, slot="accept", key="/iteration/accept", output={"accept": True},
                         invalidated=True),
        E.branch_created(**c | {"branch": "b1"}, from_branch="main", commit="d" * 40, from_round=1),
        E.branch_pruned(**c | {"branch": "b1"}),
        E.round_finished(**c, outcome="failure", tree="c" * 40, accepted=False, accepted_by="none"),
        E.run_started(run_id="r9", ts=c["ts"], loop_name="l", loop_digest="sha256:" + "2" * 64, vars={},
                      workspace="/w", baseline_commit="a" * 40, resumed_from_seq=12),
    ]
    return evs


def test_every_constructor_builds_a_valid_event():
    evs = numbered(_all_events())
    assert {e["type"] for e in evs} == {t.value for t in types.EventType}
    for ev in evs:
        assert types.validate("event", ev) == [], (ev["type"], [e.message for e in types.validate("event", ev)])


def test_because_is_deterministic_chinese():
    for a, b in zip(_all_events(), _all_events()):
        assert a["because"] == b["because"] and a["because"]
    evs = {e["type"]: e for e in _all_events()}
    assert evs["retry_scheduled"]["because"] == "tests 未通过，回到 engineer 重跑，第 2 次尝试，还剩 1 次"
    assert evs["paused"]["because"] == "暂停（合并审阅）：合并到 main 吗"
    assert evs["run_finished"]["because"] == "运行结束：成功，原因：轮次用完"


def test_because_table_covers_every_type():
    prefixes = {k.split(".")[0] for k in E.BECAUSE}
    assert prefixes == {t.value for t in types.EventType}
    assert set(E.STOP_REASON_LABEL) == {t.value for t in types.StopReason}
    assert set(E.PAUSE_REASON_LABEL) == {t.value for t in types.PauseReason}
    assert set(E.HUMAN_ACTION_LABEL) == {t.value for t in types.HumanAction}
    assert set(E.ACCEPTED_BY_LABEL) == {t.value for t in types.AcceptedBy}


def test_new_because_sentences():
    c = {"run_id": "r", "ts": "2026-10-09T10:00:00Z", "round": 1, "branch": "main"}
    ev = E.rule_evaluated(**c, after_seq=1, slot="accept", key="/iteration/accept/0", output={"accept": True, "reason": "涨了"})
    assert ev["because"] == 'iteration 的 accept 程序跑了一次，返回 {"accept":true,"reason":"涨了"}'
    assert ev["payload"]["output_digest"] == E.digest({"accept": True, "reason": "涨了"})
    ev = E.node_progress(**c, node="engineer", attempt=1, lines=42, bytes=1000)
    assert ev["because"] == "engineer 已输出 42 行"
    ev = E.decision(**c, action="pause", by="builtin", pause_reason="budget_exceeded")
    assert ev["because"] == "决定暂停等人（预算超了）"


def test_round_candidate_and_invalidated_because():
    c = {"run_id": "r", "ts": "2026-10-09T10:00:00Z", "round": 3, "branch": "main"}
    ev = E.round_candidate(**c, tree="abcdef1" + "0" * 33, changed_files=["a", "b"])
    assert ev["because"] == "第 3 轮候选树 abcdef1，改了 2 个文件"
    assert E.round_candidate(**c, tree="c" * 40)["because"] == "第 3 轮候选树 ccccccc"
    plain = E.rule_evaluated(**c, after_seq=1, slot="exit", key="/iteration/exit/0", output={"decision": "stop"})
    assert "invalidated" not in plain["payload"]                  # 默认 false 不写，旧事件 id 不变
    bad = E.rule_evaluated(**c, after_seq=1, slot="exit", key="/iteration/exit/0", output={"decision": "stop"},
                           invalidated=True)
    assert bad["payload"]["invalidated"] is True and bad["id"] != plain["id"]
    assert bad["because"].startswith("iteration 的 exit 程序跑了一次，改了树或越界，输出作废")

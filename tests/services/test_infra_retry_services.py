"""基础设施重跑的人话：explain 区分两类配额，progress 不重复转述同一句。"""
from pulseloop.kernel import events as E
from pulseloop.services.explain import node_line
from pulseloop.services.progress import event_lines


def _loop():
    return {
        "schema": "pulseloop.loop/2", "name": "wording",
        "nodes": {
            "implement": {"kind": "agent", "params": {"task": "做任务"}},
            "review": {"kind": "judge", "params": {"prompt": "审查", "backend": "codex", "model": "gpt-6.1-sol"},
                       "retry": {"from": "implement", "max": 3}, "infra_retries": 1},
        },
        "edges": [{"from": "implement", "to": "review"}],
    }


def test_explain_business_back_to_and_infra_retry_are_separate():
    line = node_line(_loop(), "review")
    assert ("判 verdict=block 时回到 implement 重做，最多重试 3 次（若 implement 本轮被跳过则不重试、直接按失败处理）"
            "；它自己后端或输出出错则原地重跑 1 次（不占上面的重试次数，也不回到 implement）") in line   # M10/M11


def test_progress_uses_infra_because_without_duplicate_reason():
    note = E.infra_retry_note("review", 1)
    event = E.retry_scheduled(run_id="r", ts="2026-10-16T00:00:00Z", round=1, branch="main",
                              node="review", attempt=1, trigger="review", remaining=0, note=note)
    event["seq"] = 7
    assert event["because"] == note
    assert event_lines(event) == [f"[7] {note}"]

    business = E.retry_scheduled(run_id="r", ts="2026-10-16T00:00:00Z", round=1, branch="main",
                                 node="implement", attempt=1, trigger="review", remaining=2, note="业务理由")
    business["seq"] = 8
    assert business["because"] == "review 未通过，回到 implement 重跑，第 2 次尝试，还剩 2 次"
    assert event_lines(business) == [f"[8] {business['because']}", "    理由：业务理由"]


def test_explain_says_quota_exhausted_is_not_rerun_for_backend_nodes_only():
    tail = "额度用完或被限流时不重跑，直接按失败处理"
    line = node_line(_loop(), "review")
    assert line.count(tail) == 1
    assert line.index("原地重跑 1 次") < line.index(tail)
    loop = _loop()
    loop["nodes"]["tell"] = {"kind": "notify", "params": {"message": "m"}}
    loop["nodes"]["ok"] = {"kind": "gate", "params": {"mode": "human"}}
    loop["edges"] += [{"from": "review", "to": "tell"}, {"from": "tell", "to": "ok"}]
    assert tail not in node_line(loop, "tell") and tail not in node_line(loop, "ok")
    loop["nodes"]["review"]["infra_retries"] = 0
    del loop["nodes"]["review"]["retry"]
    assert tail not in node_line(loop, "review")

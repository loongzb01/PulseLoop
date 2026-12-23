"""基础设施失败原地重跑，与业务 back_to 使用两份独立配额。"""
import pytest

from tests.kernel.kernel_helpers import AGENT_OK, D0, E, Sim, result
from pulseloop.kernel import scheduler

pytestmark = pytest.mark.fast_contract

INFRA_KINDS = ("backend_error", "provider_error", "invalid_output", "timeout", "idle_timeout", "killed")
PASS = {"verdict": "pass", "reasons": []}
BLOCK = {"verdict": "block", "reasons": ["业务问题"]}
CHECK_PASS = {"status": "pass", "findings": []}
CHECK_FAIL = {"status": "fail", "findings": []}


class Error:
    def __init__(self, kind):
        self.kind = kind


class ErrorSim(Sim):
    def run_node(self, node, attempt, output):
        if not isinstance(output, Error):
            return super().run_node(node, attempt, output)
        kind = self.loop["nodes"][node]["kind"]
        c = {**self.c, "round": self.s.round}
        self.add(E.node_started(**c, node=node, attempt=attempt, input_digest=D0))
        self.add(E.node_failed(**c, result=result(
            node, kind, attempt, status="failed", error={"kind": output.kind, "message": output.kind})))


def _loop(trigger="review", *, retry_max=1, infra=None):
    nodes = {
        "implement": {"kind": "agent", "params": {"task": "做任务"}},
        trigger: {
            "kind": "check" if trigger == "ci" else "judge",
            "params": {"provider": "tests"} if trigger == "ci" else {"prompt": "审查"},
            "retry": {"from": "implement", "max": retry_max},
        },
        "recover": {"kind": "notify", "params": {"message": "收尾"}, "ends": "failure"},
    }
    if infra is not None:
        nodes[trigger]["infra_retries"] = infra
    return {
        "schema": "pulseloop.loop/2", "name": "infra", "nodes": nodes,
        "edges": [
            {"from": "implement", "to": trigger},
            {"from": trigger, "to": "recover", "when": {"on_failure": True}},
        ],
    }


def _runs(sim):
    return [(t[1], t[2]) for t in sim.trace if t[0] == "run"]


def _retries(sim):
    return [e for e in sim.events if e["type"] == "retry_scheduled"]


@pytest.mark.parametrize("kind", INFRA_KINDS)
def test_infra_error_retries_the_failed_node_not_back_to(kind):
    sim = ErrorSim(_loop()).start()
    assert sim.drive({"implement": AGENT_OK, "review": [Error(kind), PASS]}).round_outcome == "success"
    assert _runs(sim) == [("implement", 1), ("review", 1), ("review", 2)]
    event = _retries(sim)[0]
    assert event["node"] == event["payload"]["trigger"] == "review"
    assert event["payload"]["note"] == "review 后端/输出失败，原地重跑第 1 次"
    assert event["because"] == event["payload"]["note"]
    assert sim.s.node("implement")["attempts"] == 1
    assert sim.s.node("review")["retries"] == 0
    assert sim.s.node("review")["infra_retries"] == 1


@pytest.mark.parametrize("kind", ["exit_code", "boundary_violation"])
def test_non_infra_node_failure_still_uses_back_to(kind):
    sim = ErrorSim(_loop()).start()
    assert sim.drive({"implement": AGENT_OK, "review": [Error(kind), PASS]}).round_outcome == "success"
    assert _runs(sim) == [("implement", 1), ("review", 1), ("implement", 2), ("review", 2)]
    assert _retries(sim)[0]["node"] == "implement"
    assert sim.s.node("review")["retries"] == 1
    assert "infra_retries" not in sim.s.node("review")


def test_check_fail_still_uses_business_back_to():
    sim = ErrorSim(_loop("ci", retry_max=3)).start()
    assert sim.drive({"implement": AGENT_OK, "ci": [CHECK_FAIL, CHECK_PASS]}).round_outcome == "success"
    assert _runs(sim) == [("implement", 1), ("ci", 1), ("implement", 2), ("ci", 2)]
    assert sim.s.node("ci")["retries"] == 1
    assert "infra_retries" not in sim.s.node("ci")


def test_second_infra_failure_takes_failure_edge_without_touching_back_to_quota():
    sim = ErrorSim(_loop(retry_max=3)).start()
    assert sim.drive({"implement": AGENT_OK, "review": [Error("backend_error"), Error("backend_error")],
                      "recover": {"delivered": True, "channel": "stdout"}}).round_outcome == "failure"
    assert _runs(sim) == [("implement", 1), ("review", 1), ("review", 2), ("recover", 1)]
    assert len(_retries(sim)) == 1
    assert sim.s.node("review")["retries"] == 0
    assert sim.s.node("review")["infra_retries"] == 1


@pytest.mark.parametrize("first,second", [("infra", "business"), ("business", "infra")])
def test_business_and_infra_quota_do_not_consume_each_other(first, second):
    values = {"infra": Error("backend_error"), "business": BLOCK}
    sim = ErrorSim(_loop(retry_max=1)).start()
    assert sim.drive({"implement": AGENT_OK, "review": [values[first], values[second], PASS]}).round_outcome == "success"
    expected = ([("implement", 1), ("review", 1), ("implement", 2), ("review", 2), ("review", 3)]
                if first == "business" else
                [("implement", 1), ("review", 1), ("review", 2), ("implement", 2), ("review", 3)])
    assert _runs(sim) == expected
    assert sim.s.node("review")["retries"] == 1
    assert sim.s.node("review")["infra_retries"] == 1


def test_interrupted_consumes_neither_quota():
    sim = ErrorSim(_loop()).start()
    assert sim.drive({"implement": AGENT_OK, "review": [Error("interrupted"), PASS]}).round_outcome == "success"
    assert not _retries(sim)
    assert sim.s.node("review")["attempts"] == 2
    assert sim.s.node("review")["retries"] == 0
    assert "infra_retries" not in sim.s.node("review")


def test_custom_infra_quota_counts_each_local_retry():
    sim = ErrorSim(_loop(infra=2)).start()
    assert sim.drive({"implement": AGENT_OK,
                      "review": [Error("timeout"), Error("idle_timeout"), PASS]}).round_outcome == "success"
    assert [e["payload"]["note"] for e in _retries(sim)] == [
        "review 后端/输出失败，原地重跑第 1 次", "review 后端/输出失败，原地重跑第 2 次"]
    assert sim.s.node("review")["infra_retries"] == 2
    assert sim.s.node("review")["retries"] == 0


def test_zero_infra_quota_disables_local_retry():
    sim = ErrorSim(_loop(infra=0)).start()
    assert sim.drive({"implement": AGENT_OK, "review": Error("backend_error"),
                      "recover": {"delivered": True, "channel": "stdout"}}).round_outcome == "failure"
    assert not _retries(sim)
    assert _runs(sim) == [("implement", 1), ("review", 1), ("recover", 1)]


def test_infra_constant_matches_result_error_enum_partition():
    assert scheduler.INFRA_ERROR_KINDS == frozenset(INFRA_KINDS)
    assert not scheduler.INFRA_ERROR_KINDS & {"exit_code", "boundary_violation", "interrupted"}


# ---- quota_exhausted：额度用完既不原地重跑，也不走 retry.from ----

class QuotaError(Error):
    def __init__(self, **extra):
        super().__init__("quota_exhausted")
        self.extra = extra


class QuotaSim(ErrorSim):
    def run_node(self, node, attempt, output):
        if not isinstance(output, QuotaError):
            return super().run_node(node, attempt, output)
        kind = self.loop["nodes"][node]["kind"]
        c = {**self.c, "round": self.s.round}
        self.add(E.node_started(**c, node=node, attempt=attempt, input_digest=D0))
        self.add(E.node_failed(**c, result=result(
            node, kind, attempt, status="failed",
            error={"kind": "quota_exhausted", "message": "额度用完", **output.extra})))


def test_quota_exhausted_is_not_an_infra_kind():
    assert "quota_exhausted" not in scheduler.INFRA_ERROR_KINDS
    assert scheduler.QUOTA_ERROR_KINDS == frozenset({"quota_exhausted"})


@pytest.mark.parametrize("infra", [None, 3])
def test_quota_exhausted_takes_failure_edge_without_rerun_or_back_to(infra):
    sim = QuotaSim(_loop(retry_max=3, infra=infra)).start()
    assert sim.drive({"implement": AGENT_OK, "review": [QuotaError(reset_at="2026-10-18T09:30:00Z"), PASS],
                      "recover": {"delivered": True, "channel": "stdout"}}).round_outcome == "failure"
    assert _runs(sim) == [("implement", 1), ("review", 1), ("recover", 1)]
    assert not _retries(sim)
    review = sim.s.node("review")
    assert review["retries"] == 0 and "infra_retries" not in review
    assert review["last_result"]["error"]["reset_at"] == "2026-10-18T09:30:00Z"


def test_quota_exhausted_without_failure_edge_fails_the_round():
    loop = _loop(retry_max=3)
    loop["edges"] = [e for e in loop["edges"] if e["to"] != "recover"]
    del loop["nodes"]["recover"]
    sim = QuotaSim(loop).start()
    assert sim.drive({"implement": AGENT_OK, "review": [QuotaError(), PASS]}).round_outcome == "failure"
    assert _runs(sim) == [("implement", 1), ("review", 1)]
    assert not _retries(sim)


def test_quota_exhausted_in_the_retry_source_itself_is_terminal():
    # retry.from 指向自己（agent 自我重试）：额度用完也不能被业务配额重跑
    loop = {"schema": "pulseloop.loop/2", "name": "self", "nodes": {
        "work": {"kind": "agent", "params": {"task": "t"}, "retry": {"from": "work", "max": 3}},
        "recover": {"kind": "notify", "params": {"message": "m"}, "ends": "failure"}},
        "edges": [{"from": "work", "to": "recover", "when": {"on_failure": True}}]}
    sim = QuotaSim(loop).start()
    assert sim.drive({"work": QuotaError(retry_after_seconds=60),
                      "recover": {"delivered": True, "channel": "stdout"}}).round_outcome == "failure"
    assert _runs(sim) == [("work", 1), ("recover", 1)]
    assert not _retries(sim)


def test_quota_exhausted_after_an_infra_retry_does_not_consume_more_quota():
    sim = QuotaSim(_loop(retry_max=1)).start()
    assert sim.drive({"implement": AGENT_OK, "review": [Error("backend_error"), QuotaError()],
                      "recover": {"delivered": True, "channel": "stdout"}}).round_outcome == "failure"
    assert _runs(sim) == [("implement", 1), ("review", 1), ("review", 2), ("recover", 1)]
    assert len(_retries(sim)) == 1
    assert sim.s.node("review")["infra_retries"] == 1 and sim.s.node("review")["retries"] == 0


def test_reducer_rejects_retry_scheduled_triggered_by_quota_exhausted():
    from pulseloop.kernel.state import ReduceError
    sim = QuotaSim(_loop(retry_max=3)).start()
    sim.run_node("implement", 1, AGENT_OK)
    sim.run_node("review", 1, QuotaError())
    c = {**sim.c, "round": sim.s.round}
    for node in ("review", "implement"):   # 原地重跑与回退重跑两种形状都拒
        with pytest.raises(ReduceError, match="额度用完"):
            sim.add(E.retry_scheduled(**c, node=node, attempt=1, trigger="review", remaining=2))
    assert not _retries(sim)

"""带 params.executors 的节点额度用完后换执行者原地重跑：另记 switches，不消耗 infra_retries 与 retry.max；
不带 executors 的节点与老日志行为一个字都不变（仍是终结失败，reducer 仍拒绝以它为触发的重试）。"""
import pytest

from tests.kernel.kernel_helpers import AGENT_OK, D0, E, Sim, result
from pulseloop.kernel import scheduler
from pulseloop.kernel.state import ReduceError, fold

pytestmark = pytest.mark.fast_contract

PASS = {"verdict": "pass", "reasons": []}
BLOCK = {"verdict": "block", "reasons": ["不行"]}
CANDS = [{"backend": "opencode", "model": "m1"}, {"backend": "commandcode", "model": "m2"},
         {"backend": "claude", "model": "m3"}]
OUT = {"recover": {"delivered": True, "channel": "stdout"}}


class Fail:
    def __init__(self, kind="quota_exhausted"):
        self.kind = kind


class FSim(Sim):
    def run_node(self, node, attempt, output):
        if not isinstance(output, Fail):
            return super().run_node(node, attempt, output)
        kind = self.loop["nodes"][node]["kind"]
        c = {**self.c, "round": self.s.round}
        self.add(E.node_started(**c, node=node, attempt=attempt, input_digest=D0))
        self.add(E.node_failed(**c, result=result(node, kind, attempt, status="failed",
                                                  error={"kind": output.kind, "message": output.kind})))


def _loop(*, executors=CANDS, retry_max=1, infra=None):
    impl = {"kind": "agent", "params": {"task": "做"}}
    if executors:
        impl["params"] = {"task": "做", "executors": executors}
    if infra is not None:
        impl["infra_retries"] = infra
    nodes = {"implement": impl,
             "review": {"kind": "judge", "params": {"prompt": "审"}, "retry": {"from": "implement", "max": retry_max}},
             "recover": {"kind": "notify", "params": {"message": "收尾"}, "ends": "failure"}}
    edges = [{"from": "implement", "to": "review"},
             {"from": "review", "to": "recover", "when": {"on_failure": True}},
             {"from": "implement", "to": "recover", "when": {"on_failure": True}}]
    return {"schema": "pulseloop.loop/2", "name": "sw", "nodes": nodes, "edges": edges}


def _runs(sim):
    return [(t[1], t[2]) for t in sim.trace if t[0] == "run"]


def _retries(sim):
    return [e for e in sim.events if e["type"] == "retry_scheduled"]


def test_quota_failure_on_executors_node_plans_switch_retry():
    sim = FSim(_loop()).start()
    sim.step({"implement": Fail()})
    p = scheduler.plan(sim.loop, sim.s)
    assert [(r.target, r.trigger, r.remaining, r.infrastructure, r.switch) for r in p.retry] == [
        ("implement", "implement", 2, False, True)]
    assert p.round_outcome is None


def test_switch_reruns_in_place_without_spending_infra_or_business_quota():
    sim = FSim(_loop(retry_max=1, infra=1)).start()
    assert sim.drive({"implement": [Fail(), AGENT_OK], "review": [PASS]}).round_outcome == "success"
    assert _runs(sim) == [("implement", 1), ("implement", 2), ("review", 1)]
    ev = _retries(sim)[0]
    assert ev["node"] == ev["payload"]["trigger"] == "implement" and ev["payload"]["switch"] is True
    assert "额度用完" in ev["because"] and "换执行者" in ev["because"]
    node = sim.s.node("implement")
    assert node["switches"] == 1
    assert "infra_retries" not in node and node["retries"] == 0
    assert sim.s.node("review")["retries"] == 0


def test_business_retry_and_switch_quotas_are_independent():
    sim = FSim(_loop(retry_max=1)).start()
    outs = {"implement": [Fail(), AGENT_OK, AGENT_OK], "review": [BLOCK, PASS]}
    assert sim.drive(outs).round_outcome == "success"
    assert _runs(sim) == [("implement", 1), ("implement", 2), ("review", 1), ("implement", 3), ("review", 2)]
    assert sim.s.node("review")["retries"] == 1
    assert sim.s.node("implement")["switches"] == 1


def test_infra_failure_does_not_touch_switches():
    sim = FSim(_loop()).start()
    assert sim.drive({"implement": [Fail("backend_error"), AGENT_OK], "review": [PASS]}).round_outcome == "success"
    assert sim.s.node("implement")["infra_retries"] == 1
    assert "switches" not in sim.s.node("implement")
    assert "switch" not in _retries(sim)[0]["payload"]


def test_switch_stops_at_candidate_count_then_failure_edge():
    sim = FSim(_loop()).start()
    assert sim.drive({"implement": [Fail()] * 5, **OUT}).round_outcome == "failure"
    assert _runs(sim) == [("implement", 1), ("implement", 2), ("implement", 3), ("implement", 4), ("recover", 1)]
    assert sim.s.node("implement")["switches"] == 3
    assert [e["payload"]["remaining"] for e in _retries(sim)] == [2, 1, 0]


def test_node_without_executors_keeps_quota_as_terminal_failure():
    sim = FSim(_loop(executors=None)).start()
    assert sim.drive({"implement": Fail(), **OUT}).round_outcome == "failure"
    assert not _retries(sim)
    assert _runs(sim) == [("implement", 1), ("recover", 1)]


def test_reducer_rejects_switch_for_node_without_executors():
    sim = FSim(_loop(executors=None)).start()
    sim.step({"implement": Fail()})
    with pytest.raises(ReduceError, match="没有 params.executors"):
        sim.add(E.retry_scheduled(**sim.c, round=1, node="implement", attempt=1, trigger="implement",
                                  remaining=0, switch=True))


def test_reducer_rejects_quota_retry_without_switch_flag_even_for_executors_node():
    sim = FSim(_loop()).start()
    sim.step({"implement": Fail()})
    with pytest.raises(ReduceError, match="终结失败"):
        sim.add(E.retry_scheduled(**sim.c, round=1, node="implement", attempt=1, trigger="implement", remaining=2))


def test_reducer_rejects_switch_when_failure_is_not_quota():
    sim = FSim(_loop()).start()
    sim.step({"implement": Fail("backend_error")})
    with pytest.raises(ReduceError, match="不是额度用完"):
        sim.add(E.retry_scheduled(**sim.c, round=1, node="implement", attempt=1, trigger="implement",
                                  remaining=0, switch=True))


def test_reducer_rejects_switch_that_is_not_in_place():
    sim = FSim(_loop()).start()
    sim.step({"implement": Fail()})
    with pytest.raises(ReduceError, match="原地重跑失败节点自身"):
        sim.add(E.retry_scheduled(**sim.c, round=1, node="review", attempt=1, trigger="implement",
                                  remaining=0, switch=True))


def test_reducer_rejects_switch_beyond_candidate_count():
    sim = FSim(_loop(executors=CANDS[:1])).start()
    sim.drive({"implement": Fail(), **OUT})
    assert sim.s.node("implement")["switches"] == 1
    with pytest.raises(ReduceError, match="上限"):
        sim.add(E.retry_scheduled(**sim.c, round=1, node="implement", attempt=sim.s.node("implement")["attempts"],
                                  trigger="implement", remaining=0, switch=True))


def test_fold_replay_keeps_switch_state():
    sim = FSim(_loop()).start()
    sim.drive({"implement": [Fail(), AGENT_OK], "review": [PASS]})
    assert fold(sim.events, loop=sim.loop) == sim.s


def test_no_executor_pause_fields_flow_into_state_and_old_logs_unchanged():
    """B2（2026-10-19 executor-polish）：选不出执行者的轮级暂停带结构化 no_executor/earliest_recovery，
    字段进 payload 与状态；旧日志（只有固定选项写法、没有字段）回放出的状态不补这两个键。"""
    options = [{"key": "c", "label": "恢复后继续", "action": "continue"},
               {"key": "s", "label": "停止运行", "action": "stop"}]
    sim = Sim(_loop()).start()
    c = {**sim.c, "round": 1}
    sim.add(E.paused(**c, after_seq=sim.s.last_seq, reason="budget_exceeded",
                     prompt="implement 没有可用的执行者：…", options=options,
                     no_executor=True, earliest_recovery="2026-10-19T04:20:00Z"))
    ev = sim.events[-1]
    from pulseloop.kernel import types
    assert types.validate("event", ev) == []          # 整条事件过 schema（payload 的新字段合法）
    assert ev["because"].startswith("暂停（没有可用的执行者）：")
    assert ev["payload"]["no_executor"] is True and ev["payload"]["earliest_recovery"] == "2026-10-19T04:20:00Z"
    assert sim.s.pause["no_executor"] is True and sim.s.pause["earliest_recovery"] == "2026-10-19T04:20:00Z"
    # 字段参与事件 id：带不带是两个事件
    old = E.paused(**c, after_seq=sim.s.last_seq, reason="budget_exceeded",
                   prompt="implement 没有可用的执行者：…", options=options)
    assert old["id"] != ev["id"]
    # 旧日志形状：没有字段，退回选项写法识别，because 不变；状态里不补键
    assert E.is_no_executor_pause(old["payload"]["reason"], old["payload"]["options"],
                                  old["payload"].get("no_executor"))
    assert old["because"].startswith("暂停（没有可用的执行者）：")
    sim2 = Sim(_loop()).start()
    old2 = E.paused(**{**sim2.c, "round": 1}, after_seq=sim2.s.last_seq, reason="budget_exceeded",
                    prompt="implement 没有可用的执行者：…", options=options)
    sim2.add(old2)
    assert "no_executor" not in sim2.s.pause and "earliest_recovery" not in sim2.s.pause
    # 真预算暂停（没有字段也没有固定选项）不认错
    budget = E.paused(**c, after_seq=sim.s.last_seq, reason="budget_exceeded", prompt="超了",
                      options=[{"key": "c", "label": "继续", "action": "continue"}])
    assert budget["because"].startswith("暂停（预算超了）：")
    assert not E.is_no_executor_pause("budget_exceeded", budget["payload"]["options"],
                                      budget["payload"].get("no_executor"))

"""第五轮 N 线（contracts-prune5）内核回归。"""
import pytest

from pulseloop.kernel import events as E
from pulseloop.kernel.state import ReduceError, reduce
from tests.kernel.kernel_helpers import FAIL, INFRA, Sim

pytestmark = pytest.mark.fast_contract

LOOP = {"schema": "pulseloop.loop/1", "name": "t", "edges": [],
        "nodes": {"a": {"kind": "program", "params": {"argv": ["true"], "timeout_seconds": 5}}}}
C = {"run_id": "r", "ts": "2026-10-09T10:00:00Z", "branch": "main", "round": 1}
D0 = "sha256:" + "0" * 64


def _event(etype, node):
    return {
        "node_skipped": lambda: E.node_skipped(**C, node=node),
        "executor_selected": lambda: E.executor_selected(**C, node=node, attempt=1, executor={"backend": "b", "model": "m"},
                                                         subscription="s", skipped=[]),
        "retry_scheduled": lambda: E.retry_scheduled(**C, node=node, attempt=1, trigger="a", remaining=1),
    }[etype]()


THREE = ["node_skipped", "executor_selected", "retry_scheduled"]


@pytest.mark.parametrize("etype", THREE)
def test_n1_ghost_node_rejected_like_node_started(etype):
    """N1：外层 node 不在 loop 定义里，与 node_started 同一句拒绝，状态里不出现幽灵节点。"""
    sim = Sim(LOOP).start()
    for ev in (_event(etype, "ghost"), E.node_started(**C, node="ghost", attempt=1, input_digest=D0)):
        with pytest.raises(ReduceError, match="^节点 ghost 在 loop 定义中不存在$"):
            reduce(sim.s, {**ev, "seq": sim.s.last_seq + 1}, loop=LOOP)
    assert "ghost" not in sim.s.nodes.get("main", {})


def test_n1_retry_trigger_must_exist():
    """N1：retry_scheduled 的 trigger 也必须是定义里的节点。"""
    sim = Sim(LOOP).start()
    sim.run_node("a", 1, FAIL)
    ev = {**E.retry_scheduled(**C, node="a", attempt=1, trigger="ghost2", remaining=1), "seq": sim.s.last_seq + 1}
    with pytest.raises(ReduceError, match="^节点 ghost2 在 loop 定义中不存在$"):
        reduce(sim.s, ev, loop=LOOP)
    assert "ghost2" not in sim.s.nodes["main"]


@pytest.mark.parametrize("etype", THREE)
def test_n1_without_loop_rejected_like_node_started(etype):
    """N1：没给 loop 的折叠沿用 node_started 的做法——入口拒绝，同一句式。"""
    sim = Sim(LOOP).start()
    with pytest.raises(ReduceError, match=f"^没有 loop 定义，不能接受 {etype}$"):
        reduce(sim.s, {**_event(etype, "a"), "seq": sim.s.last_seq + 1})


def test_n1_real_nodes_still_accepted():
    """N1：定义里的节点照常接受。"""
    sim = Sim(LOOP).start()
    sim.add(_event("executor_selected", "a"))
    sim.run_node("a", 1, FAIL, error=INFRA)   # T2 造数：原地重跑要求触发者是基础设施失败
    sim.add(E.retry_scheduled(**C, node="a", attempt=1, trigger="a", remaining=0))
    assert sim.s.node("a")["status"] == "retry_scheduled"
    sim2 = Sim(LOOP).start()
    sim2.add(_event("node_skipped", "a"))
    assert sim2.s.node("a")["status"] == "skipped"


def test_n1_boundary_violation_outside_definition_unchanged():
    """N1 未动的一项（待用户裁定）：services 的轮末候选树漂移用定义外的 candidate_<i> 记越界，reducer 仍接受。"""
    sim = Sim(LOOP).start()
    sim.add(E.boundary_violation(**C, node="candidate_0", attempt=1, diff_digest="sha256:" + "1" * 64,
                                 violations=[{"rule": "write_paths", "path": "x", "action": "flagged"}]))
    assert sim.s.violations[-1]["node"] == "candidate_0"


def test_n2_loop_kind_gone_from_kernel():
    """N2：内核不再认识子 loop 节点：固定输出表、写者集合、结果摘要都没有 loop 分支。"""
    from pulseloop.kernel import graph, scheduler
    assert "loop" not in graph.FIXED_OUTPUT
    assert scheduler.WRITERS == ("agent", "program")
    legacy = {"kind": "loop", "output": {"outcome": {"status": "success"}}}
    assert E.result_summary(legacy) == "输出 1 个字段"


def test_n5_answers_and_labels_closed():
    """N5：回答暂停的动作与标签表只剩有产出路径的取值。"""
    from pulseloop.kernel.state import ANSWERS
    assert ANSWERS == {"approve", "reject", "select", "allow", "revert_files", "reject_round", "continue"}
    assert not {"skip", "retry", "pause"} & set(E.HUMAN_ACTION_LABEL)
    assert "human" not in E.ACCEPTED_BY_LABEL


def test_n6_resolve_policy_doc_has_no_judge():
    """N6：on_violation 只有 ask/revert（R46），resolve_policy 文档串不再提 judge。"""
    from pulseloop.kernel import boundary
    assert "judge" not in boundary.resolve_policy.__doc__


def test_n7_skip_reasons_removed_and_infra_note_shared():
    """N7：SKIP_REASONS 删除；原地重跑留言的生成与 because 识别共用 infra_retry_prefix，文字逐字不变。"""
    from pulseloop.kernel import executors
    assert not hasattr(executors, "SKIP_REASONS")
    assert E.infra_retry_note("review", 2) == "review 后端/输出失败，原地重跑第 2 次"
    assert E.infra_retry_note("review", 2).startswith(E.infra_retry_prefix("review"))
    ev = E.retry_scheduled(**C, node="review", attempt=1, trigger="review", remaining=0,
                           note=E.infra_retry_note("review", 1))
    other = E.retry_scheduled(**C, node="review", attempt=1, trigger="review", remaining=0, note="x 后端/输出失败，原地重跑第 1 次")
    assert ev["because"] != other["because"]

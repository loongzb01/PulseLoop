"""scheduler.py：三个正例 loop 的推进序列，条件边四种，join，重试作废下游，等人暂停，ends，暂停中不推进。"""
import pytest

from tests.kernel.kernel_helpers import AGENT_OK, E, FAIL, Sim, example
from pulseloop.kernel import scheduler
from pulseloop.kernel.scheduler import Plan

pytestmark = pytest.mark.fast_contract

CHECK_PASS = {"status": "pass", "findings": []}
CHECK_FAIL = {"status": "fail", "findings": []}
CODING_OK = {"engineer": AGENT_OK, "tests": CHECK_PASS, "review": {"verdict": "pass", "reasons": []}}


def _loop(nodes, edges, **extra):
    return {"schema": "pulseloop.loop/2", "name": "t", "nodes": nodes, "edges": edges, **extra}


def _p(name="x"):
    return {"kind": "program", "timeout_seconds": 5, "params": {"argv": [name]}}


def _e(a, b, when=None):
    return {"from": a, "to": b, **({"when": when} if when else {})}


def test_coding_loop_happy_path_with_retry_and_human_gate():
    sim = Sim(example("loop_coding.json")).start()
    sim.drive({**CODING_OK, "tests": [CHECK_FAIL, CHECK_PASS]})
    assert sim.trace == [("run", "engineer", 1), ("run", "tests", 1), ("retry", "engineer", "tests", 1),
                         ("run", "engineer", 2), ("run", "tests", 2), ("run", "review", 1),
                         ("pause", "merge_review", "approve"), ("run", "approve", 1), ("outcome", "success")]
    gate = sim.s.node("approve")["last_result"]["output"]
    assert gate == {"verdict": "pass", "by": "human", "decided_by": "demo-user"}


def test_coding_loop_retries_exhausted_is_failure():
    sim = Sim(example("loop_coding.json")).start()
    p = sim.drive({**CODING_OK, "tests": CHECK_FAIL})
    assert p.round_outcome == "failure"
    assert [t for t in sim.trace if t[0] == "retry"] == [("retry", "engineer", "tests", 1),
                                                         ("retry", "engineer", "tests", 0)]
    assert sim.s.node("tests")["attempts"] == 3 and sim.s.node("review") is None


def test_coding_loop_human_rejects_gate():
    sim = Sim(example("loop_coding.json")).start()
    p = sim.drive(CODING_OK, answer="reject")
    assert p.round_outcome == "failure"
    assert sim.s.node("approve")["last_result"]["output"]["verdict"] == "fail"


def test_ui_locate_found_and_not_found():
    loop = example("loop_ui_locate.json")
    found = {"capture": {}, "ground_coarse": {"found": True}, "crop": {}, "ground_fine": {"found": True},
             "convert": {"x": 1}}
    sim = Sim(loop).start()
    assert sim.drive(found).round_outcome == "success"
    assert ("skip", "not_found") in sim.trace

    sim = Sim(loop).start()
    p = sim.drive({**found, "ground_fine": {"found": False}, "not_found": {"delivered": True, "channel": "stdout"}})
    # found=false 由 retry.when 触发一次重跑 crop，耗尽后走 found=false 边到 not_found（ends=failure）
    assert ("retry", "crop", "ground_fine", 0) in sim.trace and ("skip", "convert") in sim.trace
    assert ("run", "crop", 2) in sim.trace and ("run", "not_found", 1) in sim.trace
    assert p.round_outcome == "failure"

    sim = Sim(loop).start()
    p = sim.drive({**found, "ground_coarse": {"found": False}, "not_found": {"delivered": True, "channel": "stdout"}})
    assert ("skip", "crop") in sim.trace and ("skip", "ground_fine") in sim.trace
    assert p.round_outcome == "failure"


def test_iterative_loop_all_pass_gate():
    sim = Sim(example("loop_iterative.json")).start()
    p = sim.drive({"tune": AGENT_OK, "backtest": {"sharpe": 1.2}, "sanity": CHECK_PASS})
    assert p.round_outcome == "success"
    assert sim.s.node("ok")["last_result"]["output"] == {"verdict": "pass", "by": "auto"}


def test_on_failure_edge_and_unconditional_skip():
    loop = _loop({"a": _p(), "b": _p(), "c": _p()}, [_e("a", "b", {"on_failure": True}), _e("a", "c")])
    sim = Sim(loop).start()
    p = sim.drive({"a": FAIL, "b": {}})
    # 走了失败边：分流不等于验证通过，默认 failure
    assert ("skip", "c") in sim.trace and ("run", "b", 1) in sim.trace and p.round_outcome == "failure"
    loop["nodes"]["b"]["ends"] = "success"
    sim = Sim(loop).start()
    assert sim.drive({"a": FAIL, "b": {}}).round_outcome == "success"   # 到达 ends=success 才翻成 success
    sim = Sim(loop).start()
    sim.drive({"a": {}, "c": {}})
    assert ("skip", "b") in sim.trace


def test_equals_in_else_conditions():
    loop = _loop({"a": _p(), "lo": _p(), "mid": _p(), "hi": _p()},
                 [_e("a", "lo", {"field": "n", "equals": 1}), _e("a", "mid", {"field": "n", "in": [2, 3]}),
                  _e("a", "hi", {"else": True})])
    for n, ran in ((1, "lo"), (3, "mid"), (9, "hi"), (True, "hi")):
        sim = Sim(loop).start()
        sim.drive({"a": {"n": n}, "lo": {}, "mid": {}, "hi": {}})
        assert [t[1] for t in sim.trace if t[0] == "run"] == ["a", ran], (n, sim.trace)


@pytest.mark.parametrize("join,ready_early", [("any", True), ("all", False)])
def test_join_any_and_all(join, ready_early):
    loop = _loop({"a": _p(), "b": _p(), "c": {**_n(), "join": join}}, [_e("a", "c"), _e("b", "c")])
    sim = Sim(loop).start()
    sim.run_node("a", 1, {"v": 1})
    sim.add(E.node_started(**sim.c, round=1, node="b", attempt=1, input_digest="sha256:" + "0" * 64))
    p = scheduler.plan(loop, sim.s)   # 这里只测 join：c 是 notify，不受写者串行影响
    assert ([r.node for r in p.ready] == ["c"]) is ready_early
    if ready_early:
        assert dict(p.ready[0].inputs) == {"a": {"v": 1}}


def test_retry_invalidates_completed_downstream():
    loop = _loop({"f": _p(), "x": _p(), "t": {**_p(), "retry": {"from": "f", "max": 1}}}, [_e("f", "x"), _e("f", "t")])
    sim = Sim(loop).start()
    sim.drive({"f": [{"v": 1}, {"v": 2}], "x": {}, "t": [FAIL, {}]})
    runs = [t[1:] for t in sim.trace if t[0] == "run"]
    assert runs == [("f", 1), ("x", 1), ("t", 1), ("f", 2), ("x", 2), ("t", 2)]
    assert sim.trace[-1] == ("outcome", "success")


def test_self_retry():
    loop = _loop({"a": {**_p(), "retry": {"from": "a", "max": 2}}, "b": _p()}, [_e("a", "b")])
    sim = Sim(loop).start()
    sim.drive({"a": [FAIL, FAIL, {}], "b": {}})
    assert [t[1:] for t in sim.trace if t[0] == "run"] == [("a", 1), ("a", 2), ("a", 3), ("b", 1)]


def test_judge_needs_human_pauses_blocked():
    sim = Sim(example("loop_coding.json")).start()
    out = {**CODING_OK, "review": {"verdict": "needs_human", "reasons": ["改动超出任务"]}}
    p = sim.drive(out, answer=None)
    assert p.pause.reason == "blocked" and p.pause.node == "review" and "改动超出任务" in p.pause.prompt
    assert sim.s.status == "paused" and scheduler.plan(sim.loop, sim.s) == Plan()  # 暂停中不推进

    sim = Sim(example("loop_coding.json")).start()
    sim.drive(out, answer="approve")
    assert ("pause", "blocked", "review") in sim.trace and ("run", "approve", 1) in sim.trace

    sim = Sim(example("loop_coding.json")).start()
    assert sim.drive(out, answer="reject").round_outcome == "failure"


@pytest.mark.parametrize("on_warn,outcome,paused", [("pass", "success", False), ("fail", "failure", False),
                                                     ("needs_human", "success", True)])
def test_all_pass_gate_on_warn(on_warn, outcome, paused):
    loop = _loop({"c": {"kind": "check", "params": {"provider": "tests"}},
                  "g": {"kind": "gate", "params": {"on_warn": on_warn}}}, [_e("c", "g")])
    sim = Sim(loop).start()
    assert sim.drive({"c": {"status": "warn", "findings": []}}).round_outcome == outcome
    assert any(t[0] == "pause" for t in sim.trace) is paused


def _n(msg="m"):
    return {"kind": "notify", "params": {"message": msg}}


def test_ends_failure_node_and_max_parallel():
    # b c d 用不写树的 notify：max_parallel 只管它们
    loop = _loop({"a": _p(), **{k: _n() for k in "bcd"}}, [_e("a", "b"), _e("a", "c"), _e("a", "d")])
    sim = Sim(loop).start()
    sim.run_node("a", 1, {})
    assert [r.node for r in scheduler.plan(loop, sim.s).ready] == ["b", "c", "d"]
    assert [r.node for r in scheduler.plan(loop, sim.s, max_parallel=2).ready] == ["b", "c"]
    loop["nodes"]["b"]["ends"] = "failure"
    sim = Sim(loop).start()
    sim.run_node("a", 1, {})
    sim.run_node("b", 1, {})
    sim.add(E.node_started(**sim.c, round=1, node="c", attempt=1, input_digest="sha256:" + "0" * 64))
    assert scheduler.plan(loop, sim.s) == Plan()  # 已定局：不派新活，等 c 跑完
    sim.add(E.node_finished(**sim.c, round=1, result=__import__("tests.kernel.kernel_helpers", fromlist=["result"]).result("c", "notify", output={})))
    assert scheduler.plan(loop, sim.s).round_outcome == "failure"


def test_no_round_no_plan():
    sim = Sim(example("loop_coding.json"))
    assert scheduler.plan(sim.loop, sim.s) == Plan()
    sim.start()
    sim.drive(CODING_OK)
    sim.finish_round()
    assert scheduler.plan(sim.loop, sim.s) == Plan()


def test_retry_can_turn_a_finished_node_into_skipped():
    """f 第一次输出走到 x，t 失败重跑 f 后条件不再成立：已完成的 x 作废并被跳过。"""
    loop = _loop({"f": _p(), "x": _p(), "t": {**_p(), "retry": {"from": "f", "max": 1}}},
                 [_e("f", "x", {"field": "v", "equals": 1}), _e("f", "t")])
    sim = Sim(loop).start()
    assert sim.drive({"f": [{"v": 1}, {"v": 2}], "x": {}, "t": [FAIL, {}]}).round_outcome == "success"
    assert ("run", "x", 1) in sim.trace and ("skip", "x") in sim.trace
    assert sim.s.node("x")["status"] == "skipped"


def _start(sim, node, attempt=1):
    sim.add(E.node_started(**sim.c, round=sim.s.round, node=node, attempt=attempt, input_digest="sha256:" + "0" * 64))


def _finish(sim, node, attempt=1, output=None):
    from tests.kernel.kernel_helpers import result
    kind = sim.loop["nodes"][node]["kind"]
    if output is FAIL:
        sim.add(E.node_failed(**sim.c, round=sim.s.round, result=result(node, kind, attempt, status="failed")))
    else:
        sim.add(E.node_finished(**sim.c, round=sim.s.round, result=result(node, kind, attempt, output=output or {})))


def test_retry_waits_for_running_descendants():
    """审计 2：t 失败要重跑 f，但 f 的另一个后代 x 还在跑：只等，不作废、不派活；x 结束后才排重试。"""
    loop = _loop({"f": _p(), "x": _p(), "t": {**_p(), "retry": {"from": "f", "max": 1}}}, [_e("f", "x"), _e("f", "t")])
    sim = Sim(loop).start()
    sim.run_node("f", 1, {})
    _start(sim, "x")
    sim.run_node("t", 1, FAIL)
    p = scheduler.plan(loop, sim.s)
    assert p == Plan(waiting=("x",))
    _finish(sim, "x")
    p = scheduler.plan(loop, sim.s)
    assert p.retry == (scheduler.Retry("f", "t", 2, 0),) and not p.ready


def test_running_stale_node_is_never_redispatched():
    """作废不能先于运行生命周期：即使有人先排了重试，在跑的后代仍是 running，不会被重派或跳过。"""
    loop = _loop({"f": _p(), "x": _n(), "t": {**_p(), "retry": {"from": "f", "max": 1}}}, [_e("f", "x"), _e("f", "t")])
    sim = Sim(loop).start()
    sim.run_node("f", 1, {})
    _start(sim, "x")   # x 不碰树：写者串行时 f 照样能派，测的是在跑的后代不被重派或跳过
    sim.run_node("t", 1, FAIL)
    sim.add(E.retry_scheduled(**sim.c, round=1, node="f", attempt=1, trigger="t", remaining=0))
    p = scheduler.plan(loop, sim.s)
    assert [r.node for r in p.ready] == ["f"] and "x" not in [s.node for s in p.skip]


def test_sibling_retry_does_not_eat_quota():
    """审计 9：t1 触发的重跑把 t2 抬到第 2 次尝试，t2 自己的配额不受影响。
    读树节点串行（2026-10-29）：t2 声明在前、先跑完第 1 次，t1 再失败触发重跑。"""
    chk = {"kind": "check", "params": {"provider": "tests"}}
    loop = _loop({"f": _p(), "t2": {**chk, "retry": {"from": "f", "max": 1}},
                  "t1": {**chk, "retry": {"from": "f", "max": 1}}}, [_e("f", "t1"), _e("f", "t2")])
    sim = Sim(loop).start()
    p = sim.drive({"f": {}, "t1": [CHECK_FAIL, CHECK_PASS], "t2": [CHECK_PASS, CHECK_FAIL, CHECK_PASS]})
    assert ("retry", "f", "t1", 0) in sim.trace and ("retry", "f", "t2", 0) in sim.trace
    assert ("run", "t2", 2) in sim.trace                                 # t1 的重跑把 t2 抬到第 2 次
    assert p.round_outcome == "success" and sim.s.node("t2")["retries"] == 1


def test_explicit_branch_uses_its_own_active_round():
    """审计 10：b1 在第 2 轮跑，main 已到第 3 轮；plan(branch=b1) 按 b1 的第 2 轮排。"""
    loop = _loop({"a": _p(), "b": _p()}, [_e("a", "b")])
    sim = Sim(loop).start()
    sim.drive({"a": {}, "b": {}})
    sim.finish_round()
    b1 = {**sim.c, "branch": "b1"}
    sim.add(E.branch_created(**b1, round=1, from_branch="main", commit="d" * 40))
    sim.add(E.round_started(**b1, round=2, base_commit="d" * 40, base_tree="e" * 40))
    sim.add(E.node_started(**b1, round=2, node="a", attempt=1, input_digest="sha256:" + "0" * 64))
    sim.start(round=3)
    assert (sim.s.round, sim.s.branch) == (3, "main")
    assert scheduler.plan(loop, sim.s, branch="b1") == Plan()          # b1 的 a 在跑
    sim.add(E.node_finished(**b1, round=2, result=__import__("tests.kernel.kernel_helpers", fromlist=["result"]).result("a", "program", output={})))
    assert [r.node for r in scheduler.plan(loop, sim.s, branch="b1").ready] == ["b"]
    assert [r.node for r in scheduler.plan(loop, sim.s, branch="main").ready] == ["a"]


def test_failure_routing_is_not_success():
    """审计 4：check 失败后经 status=fail 边走到修复节点，本轮仍是 failure；修复节点 ends=success 才算成功。"""
    loop = _loop({"c": {"kind": "check", "params": {"provider": "tests"}}, "fix": _p(), "ok": _p()},
                 [_e("c", "fix", {"field": "status", "equals": "fail"}), _e("c", "ok", {"field": "status", "equals": "pass"})])
    sim = Sim(loop).start()
    assert sim.drive({"c": CHECK_FAIL, "fix": {}}).round_outcome == "failure"
    from pulseloop.kernel import driver
    assert driver.evaluate_accept(loop, sim.s, {}, outcome="failure")[0] is False
    loop["nodes"]["fix"]["ends"] = "success"
    sim = Sim(loop).start()
    assert sim.drive({"c": CHECK_FAIL, "fix": {}}).round_outcome == "success"


def test_interrupted_attempt_is_redispatched_not_failed():
    """崩溃窗口：没跑完的尝试以 interrupted 收尾，不算失败、不吃配额、不走失败边，下一尝试号重派。"""
    from tests.kernel.kernel_helpers import result
    loop = _loop({"a": {**_p(), "retry": {"from": "a", "max": 1}}, "fix": _p(), "b": _p()},
                 [_e("a", "fix", {"on_failure": True}), _e("a", "b")])
    sim = Sim(loop).start()
    _start(sim, "a")
    assert scheduler.orphans(sim.s) == [("a", 1, None)]  # (node, attempt, tree_before)；没登记 tree_before 为 None
    r = result("a", "program", 1, status="failed", error={"kind": "interrupted", "message": "宿主重启"})
    sim.add(E.node_failed(**sim.c, round=1, result=r))
    assert scheduler.orphans(sim.s) == [] and sim.s.node("a")["status"] == "interrupted"
    p = scheduler.plan(loop, sim.s)
    assert p.ready == (scheduler.Ready("a", 2, {}),) and not p.retry and p.round_outcome is None
    assert sim.drive({"a": [None, {}], "b": {}}).round_outcome == "success"
    assert sim.s.node("a")["retries"] == 0 and sim.s.node("fix")["status"] == "skipped"   # 没走失败边


def test_writers_run_one_at_a_time():
    """agent/program 一次只跑一个（2026-10-29 写者也串行）：max_parallel_writers 保留在接口里，>1 按 1 处理。"""
    loop = _loop({"s": _n(), "w1": _p(), "w2": {"kind": "agent", "params": {"task": "x"}}},
                 [_e("s", "w1"), _e("s", "w2")])
    sim = Sim(loop).start()
    sim.run_node("s", 1, {})
    assert [r.node for r in scheduler.plan(loop, sim.s).ready] == ["w1"]
    assert [r.node for r in scheduler.plan(loop, sim.s, max_parallel_writers=2).ready] == ["w1"]   # 曾经是 w1、w2 并行
    assert scheduler.plan(loop, sim.s, max_parallel_writers=0).ready == ()   # 只能往下调
    _start(sim, "w1")
    assert scheduler.plan(loop, sim.s).ready == ()                  # 已有写树节点在跑
    _finish(sim, "w1")
    assert [r.node for r in scheduler.plan(loop, sim.s).ready] == ["w2"]


def test_old_log_with_parallel_writers_admits_no_more():
    """旧版本日志里已经并行在途的两个写者：不再放行第三个写者，也不派读者；model/notify 照旧。"""
    chk = {"kind": "check", "params": {"provider": "tests"}}
    loop = _loop({"s": _n(), "w1": _p(), "w2": _p(), "w3": _p(), "c": chk, "n": _n()},
                 [_e("s", k) for k in ("w1", "w2", "w3", "c", "n")])
    sim = Sim(loop).start()
    sim.run_node("s", 1, {})
    _start(sim, "w1")
    _start(sim, "w2")   # 旧日志：并行写者同时在途
    assert [r.node for r in scheduler.plan(loop, sim.s, max_parallel_writers=3).ready] == ["n"]


def test_tree_readers_exclude_writers():
    """check/judge 跑时核对树，和写树节点互斥；读树之间也串行（2026-10-29：共享工作树上一个读者的临时文件
    会进另一个读者的 tree_before）；model/notify 不碰树随时可派。"""
    chk = {"kind": "check", "params": {"provider": "tests"}}
    mdl = {"kind": "model", "params": {"prompt": "x", "output_schema": {"type": "object"}}}
    loop = _loop({"s": _n(), "ag": {"kind": "agent", "params": {"task": "x"}}, "c1": chk, "c2": chk, "m": mdl},
                 [_e("s", k) for k in ("ag", "c1", "c2", "m")])
    sim = Sim(loop).start()
    sim.run_node("s", 1, {})
    assert [r.node for r in scheduler.plan(loop, sim.s).ready] == ["ag", "m"]       # agent 与 check 不同时 ready
    _start(sim, "ag")
    assert [r.node for r in scheduler.plan(loop, sim.s).ready] == ["m"]             # agent 在跑：不派 check
    _finish(sim, "ag", output={"summary": "", "changed_files": [], "session_id": "s"})
    assert [r.node for r in scheduler.plan(loop, sim.s).ready] == ["c1", "m"]        # agent 结束后 check 才派，一次一个
    assert [r.node for r in scheduler.plan(loop, sim.s, max_parallel=1).ready] == ["c1"]
    _start(sim, "c1")
    late = _loop({**loop["nodes"], "w": _p()}, loop["edges"] + [_e("s", "w")])
    assert [r.node for r in scheduler.plan(late, sim.s).ready] == ["m"]              # check 在跑：不派写者，也不派另一个读者
    _finish(sim, "c1", output={"status": "pass", "findings": []})
    assert [r.node for r in scheduler.plan(loop, sim.s).ready] == ["c2", "m"]        # c1 结束后才轮到 c2
    # 声明顺序决定先放谁：check 排在前面时写者让路
    first = _loop({"s": _n(), "c1": chk, "ag": {"kind": "agent", "params": {"task": "x"}}},
                  [_e("s", "c1"), _e("s", "ag")])
    sim = Sim(first).start()
    sim.run_node("s", 1, {})
    assert [r.node for r in scheduler.plan(first, sim.s).ready] == ["c1"]

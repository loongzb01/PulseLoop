"""第六轮 M 线（resume-fix6）的直接回归：恢复、人工动作与发布。每个用例的名字或 docstring 带审计编号。
真实子进程与临时 git 仓库，假程序当节点，零真实模型调用。"""
import asyncio
import json
import sys

import pytest

from pulseloop.runtime.nodes import program as program_node
from pulseloop.services import run as run_mod
from pulseloop.services.common import Hooks
from pulseloop.services.resume import UNAPPLIED, record_answer, resume
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import git, read_events

pytestmark = pytest.mark.integration


def prog(code, **extra):
    return {"kind": "program", "timeout_seconds": 20, "params": {"argv": [sys.executable, "-c", code]}, **extra}


def loop_of(nodes, edges=(), **extra):
    return {"schema": "pulseloop.loop/2", "name": "rp", "nodes": nodes, "edges": list(edges), **extra}


GATE = {"kind": "gate", "params": {"mode": "human", "prompt": "放行吗"}}
WRITE_DONE = "from pathlib import Path; Path('done.txt').write_text('x'); print('{}')"
PUBLISH = {"to": "main", "require_human": False}


def opts(tmp_path, repo, run_id="r1", **extra):
    return RunOptions(repo=repo, run_root=tmp_path / "root", run_id=run_id, env={}, **extra)


def types_(run_dir, after=0):
    return [e["type"] for e in read_events(run_dir) if e["seq"] > after]


# ---- C-09：外置 .node.yaml 的内容进输入身份，预检与执行用同一份已读入的定义 ----

def node_file_loop(tmp_path, version):
    definition = {"schema": "pulseloop.node/2", "node_id": "work", "input": "json_stdin", "output": "json_stdout",
                  "command": {"argv": [sys.executable, "-c", "print('{\"version\": %d}')" % version]},
                  "timeout_seconds": 30, "output_schema": {"type": "object"}}
    (tmp_path / "loops").mkdir(exist_ok=True)
    (tmp_path / "loops" / "work.node.yaml").write_text(json.dumps(definition), encoding="utf-8")
    loop = loop_of({"work": {"kind": "program", "params": {"node_file": "work.node.yaml"}}, "ask": GATE},
                   [{"from": "work", "to": "ask"}])
    path = tmp_path / "loops" / "loop.json"
    path.write_text(json.dumps(loop), encoding="utf-8")
    return path


def work_identity(run_dir):
    started = next(e for e in read_events(run_dir) if e["type"] == "node_started" and e["node"] == "work")
    finished = next(e for e in read_events(run_dir) if e["type"] == "node_finished" and e["node"] == "work")
    assert finished["payload"]["result"]["input_digest"] == started["payload"]["input_digest"]
    return started["payload"]["input_digest"], finished["payload"]["result"]["output"]


def test_c09_changed_node_file_command_changes_input_digest(tmp_path, repo):
    """C-09：同一路径、同一节点，外置定义改了命令，两次运行的 input_digest 不同；内容不变时 digest 稳定。"""
    digests = {}
    for run_id, version in (("v1", 1), ("v2", 2), ("v1again", 1)):
        out = asyncio.run(run(node_file_loop(tmp_path, version), opts(tmp_path, repo, run_id)))
        assert out.status == "paused", out
        digests[run_id], output = work_identity(out.run_dir)
        assert output == {"version": version}
    assert digests["v1"] != digests["v2"]
    assert digests["v1"] == digests["v1again"]


def test_c09_definition_is_read_once_and_reused_by_precheck_and_execution(tmp_path, repo, monkeypatch):
    """C-09：一次尝试只读一次 node_file；runtime 的预检与执行用宿主读入并计入身份的那一份，不再自己读文件。"""
    path = node_file_loop(tmp_path, 1)
    real, calls = program_node.load_node, []

    async def counted(p):
        calls.append(str(p))
        if len(calls) > 1:   # 第二次读到的已是别的命令：若 runtime 自己再读，就会执行它
            (tmp_path / "loops" / "work.node.yaml").write_text("{}", encoding="utf-8")
        return await real(p)
    monkeypatch.setattr(program_node, "load_node", counted)
    out = asyncio.run(run(path, opts(tmp_path, repo)))
    assert out.status == "paused", out
    assert len(calls) == 1 and calls[0].endswith("work.node.yaml")
    assert work_identity(out.run_dir)[1] == {"version": 1}


def test_c09_run_paused_by_old_identity_resumes_to_terminal(tmp_path, repo, monkeypatch):
    """C-09：修前代码（身份不含定义内容）跑到暂停的运行目录，修后代码恢复到终态；旧尝试的 digest 不被重算核对。"""
    path = node_file_loop(tmp_path, 1)
    monkeypatch.setattr(run_mod, "definition_identity", lambda definition: {})   # 修前口径
    paused = asyncio.run(run(path, opts(tmp_path, repo)))
    assert paused.status == "paused"
    old_digest, _ = work_identity(paused.run_dir)
    monkeypatch.undo()
    assert run_mod.definition_identity({"x": 1}) != {}
    out = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "测试"}, options=opts(tmp_path, repo)))
    assert out.status == "success", out
    assert work_identity(out.run_dir)[0] == old_digest


# ---- 崩溃替身：hooks 里抛一个不被任何 except Exception 接住的 BaseException，等同进程在这条事件落盘后死掉 ----

class Crash(BaseException):
    pass


def crash_at(event_type, after=0):
    def hit(e, s):
        if e["type"] == event_type and e["seq"] > after:
            raise Crash(event_type)
    return Hooks(on_event=hit)


def stop_logged_not_finished(tmp_path, repo, write_loop, name="r1"):
    """D-01 的前缀：运行崩在 round_started；对没在跑的运行发 stop，崩在 human_action(stop) 落盘之后、定局之前。"""
    o = opts(tmp_path, repo, name, cleanup=True)
    path = write_loop(loop_of({"work": prog(WRITE_DONE)}, publish=PUBLISH), f"{name}.json")
    with pytest.raises(Crash):
        asyncio.run(run(path, o, hooks=crash_at("round_started")))
    run_dir = tmp_path / "root" / "runs" / "rp" / name
    early, bound = asyncio.run(record_answer(run_dir, {"action": "stop", "by": "测试"}, options=o))
    assert early is None and bound["action"] == "stop" and "after_seq" in bound
    with pytest.raises(Crash):
        asyncio.run(resume(run_dir, bound, options=o, hooks=crash_at("human_action")))
    last = read_events(run_dir)[-1]
    assert last["type"] == "human_action" and last["payload"]["action"] == "stop"
    return run_dir, o, last["seq"]


def assert_stopped_without_scheduling(run_dir, repo, out, stop_seq, main):
    assert (out.status, out.stop_reason) == ("stopped", "human"), out
    later = types_(run_dir, stop_seq)
    assert "node_started" not in later and "published" not in later and later[-1] == "run_finished"
    assert git(repo, "rev-parse", "main") == main
    assert not (run_dir / "workspace").exists() and git(repo, "branch", "--list", "pl/*") == ""


def test_d01_logged_stop_is_consumed_before_rescheduling(tmp_path, repo, write_loop):
    """D-01：停止指令已落盘、定局前被杀，无参数 resume 以人工停止定局：没有新的 node_started、没有 published、目标分支不变。"""
    main = git(repo, "rev-parse", "main")
    run_dir, o, stop_seq = stop_logged_not_finished(tmp_path, repo, write_loop)
    out = asyncio.run(resume(run_dir, options=o))
    assert_stopped_without_scheduling(run_dir, repo, out, stop_seq, main)
    assert git(repo, "ls-tree", "--name-only", "main", "done.txt") == ""
    # 再 resume：已定局，原样返回，不写新事件
    n = len(read_events(run_dir))
    again = asyncio.run(resume(run_dir, options=o))
    assert again.status == "stopped" and len(read_events(run_dir)) == n


@pytest.mark.parametrize("cut", ["run_started", "run_finished"])
def test_d01_killed_again_after_stop_at_any_event_same_result(tmp_path, repo, write_loop, cut):
    """D-01：消费已落盘的 stop 时，在 stop 之后任意一条事件处再被杀，下次恢复结果相同。"""
    main = git(repo, "rev-parse", "main")
    run_dir, o, stop_seq = stop_logged_not_finished(tmp_path, repo, write_loop)
    with pytest.raises(Crash):
        asyncio.run(resume(run_dir, options=o, hooks=crash_at(cut, stop_seq)))
    out = asyncio.run(resume(run_dir, options=o))
    assert_stopped_without_scheduling(run_dir, repo, out, stop_seq, main)
    assert types_(run_dir, stop_seq).count("run_finished") == 1


def test_d01_note_with_pending_stop_is_written_then_stopped(tmp_path, repo, write_loop):
    """D-01：消费已落盘 stop 的同一次恢复里带来的留言照写，然后人工停止定局；再发 stop 不重复写。"""
    main = git(repo, "rev-parse", "main")
    run_dir, o, stop_seq = stop_logged_not_finished(tmp_path, repo, write_loop)
    early, bound = asyncio.run(record_answer(run_dir, {"action": "note", "by": "测试", "note": "收工"}, options=o))
    assert early is None
    out = asyncio.run(resume(run_dir, bound, options=o))
    assert_stopped_without_scheduling(run_dir, repo, out, stop_seq, main)
    actions = [e["payload"]["action"] for e in read_events(run_dir) if e["type"] == "human_action"]
    assert actions == ["stop", "note"]


# ---- D-08：人工 stop 的终态已落盘、回调抛异常：照样幂等收尾，原异常抛给调用方 ----

def callback_fails_on(event_type):
    def hit(e, s):
        if e["type"] == event_type:
            raise RuntimeError("回调失败")
    return Hooks(on_event=hit)


def test_d08_human_stop_callback_error_still_cleans_and_reraises(tmp_path, repo, write_loop):
    """D-08（audit6 cases 的 q4 形状）：暂停中人选 stop，run_finished 的回调抛异常；异常照抛，工作树与本运行分支已清，
    再 resume 一次不产生新事件。"""
    o = opts(tmp_path, repo, cleanup=True)
    paused = asyncio.run(run(write_loop(loop_of({"ask": GATE})), o))
    assert paused.status == "paused"
    with pytest.raises(RuntimeError, match="回调失败"):
        asyncio.run(resume(paused.run_dir, {"action": "stop", "by": "测试"}, options=o,
                           hooks=callback_fails_on("run_finished")))
    assert read_events(paused.run_dir)[-1]["type"] == "run_finished"
    assert not (paused.run_dir / "workspace").exists() and git(repo, "branch", "--list", "pl/*") == ""
    n = len(read_events(paused.run_dir))
    out = asyncio.run(resume(paused.run_dir, options=o))
    assert out.status == "stopped" and len(read_events(paused.run_dir)) == n


def test_d08_pending_stop_callback_error_still_cleans(tmp_path, repo, write_loop):
    """D-08 与 D-01 合起来：消费已落盘 stop 时 run_finished 回调抛异常，照样收尾再抛。"""
    run_dir, o, _ = stop_logged_not_finished(tmp_path, repo, write_loop)
    with pytest.raises(RuntimeError, match="回调失败"):
        asyncio.run(resume(run_dir, options=o, hooks=callback_fails_on("run_finished")))
    assert not (run_dir / "workspace").exists() and git(repo, "branch", "--list", "pl/*") == ""


# ---- D-03：无改动的轮也核对目标分支包含被接纳的提交 ----

def gate_publish_run(tmp_path, repo, write_loop, **extra):
    git(repo, "branch", "target")
    o = opts(tmp_path, repo, cleanup=True, **extra)
    paused = asyncio.run(run(write_loop(loop_of({"ask": GATE}, publish={**PUBLISH, "to": "target"})), o))
    assert paused.status == "paused", paused
    return paused, o


def test_d03_rewritten_target_unchanged_round_is_publish_failure(tmp_path, repo, write_loop):
    """D-03（audit6 cases 的 force 形状）：暂停期间目标分支被改到无共同祖先的提交；无改动轮不再记 published，
    按发布失败（带手工发布提示的不可恢复）定局，目标分支不动。"""
    paused, o = gate_publish_run(tmp_path, repo, write_loop)
    git(repo, "switch", "-q", "--orphan", "replacement")
    (repo / "manual.txt").write_text("rewritten")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "rewritten history")
    git(repo, "branch", "-f", "target", "HEAD")
    rewritten = git(repo, "rev-parse", "target")
    out = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "测试"}, options=o))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), out
    assert "published" not in types_(paused.run_dir)
    assert "不包含本轮接纳的提交" in out.reason and "pl/rp/r1" in out.reason
    assert git(repo, "rev-parse", "target") == rewritten


def test_d03_unchanged_round_with_intact_target_still_published(tmp_path, repo, write_loop):
    """D-03 的对照：目标照常包含 source 的无改动轮照旧记 published(commit=previous=source)。"""
    paused, o = gate_publish_run(tmp_path, repo, write_loop)
    base = git(repo, "rev-parse", "target")
    out = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "测试"}, options=o))
    assert out.status == "success", out
    pub = next(e["payload"] for e in read_events(paused.run_dir) if e["type"] == "published")
    assert pub["source"] == pub["commit"] == pub["previous"] == base == git(repo, "rev-parse", "target")


# ---- D-02：漂移拒收后保留带外来改动的工作树与分支，终态提示给出绝对路径（裁定 8） ----

@pytest.mark.parametrize("shape", ["edit", "edit_after_answer"])
def test_d02_drift_keeps_workspace_with_foreign_files(tmp_path, repo, write_loop, shape):
    """D-02（audit6 cases 的 edit 与 edit_after_answer）：暂停中在运行工作树新建文件后恢复，终态仍是 failure/unrecoverable，
    但工作树与新建的文件都在，返回的 reason 带工作树的绝对路径与"取走外来改动后用 gc 清理"；本运行分支保留。"""
    paused, o = gate_publish_run(tmp_path, repo, write_loop)
    ws = paused.run_dir / "workspace"
    if shape == "edit_after_answer":
        asyncio.run(record_answer(paused.run_dir, {"action": "approve", "by": "测试"}, options=o))
    (ws / "handwritten.txt").write_text("draft")
    answer = None if shape == "edit_after_answer" else {"action": "approve", "by": "测试"}
    out = asyncio.run(resume(paused.run_dir, answer, options=o))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), out
    assert ws.is_absolute() and str(ws) in out.reason and "取走外来改动后用 gc 清理" in out.reason
    assert (ws / "handwritten.txt").read_text() == "draft"
    assert git(repo, "rev-parse", "--verify", "-q", "refs/heads/pl/rp/r1")   # 工作树检出着它（git branch 标 +）
    assert f"保留工作树 {ws}" in out.warning
    # 再 resume：已定局，原样返回，不写事件、不再清理也不再重复保留提醒
    n = len(read_events(paused.run_dir))
    again = asyncio.run(resume(paused.run_dir, options=o))
    assert again.status == "failure" and len(read_events(paused.run_dir)) == n
    assert (ws / "handwritten.txt").exists() and "保留工作树" not in (again.warning or "")


@pytest.mark.parametrize("ending", ["success", "failure", "stopped"])
def test_d02_non_drift_endings_still_clean(tmp_path, repo, write_loop, ending):
    """D-02 的对照：成功、普通失败、人工停止照旧清理工作树与本运行分支。"""
    nodes = {"ask": GATE} if ending != "failure" else {"bad": prog("import sys; sys.exit(3)", infra_retries=0)}
    o = opts(tmp_path, repo, cleanup=True)
    out = asyncio.run(run(write_loop(loop_of(nodes)), o))
    if ending != "failure":
        action = "approve" if ending == "success" else "stop"
        out = asyncio.run(resume(out.run_dir, {"action": action, "by": "测试"}, options=o))
    assert out.status == ending, out
    assert not (out.run_dir / "workspace").exists() and git(repo, "branch", "--list", "pl/*") == ""


# ---- D-05：回答落盘前的漂移核对，前台入口与分离运行入口同一口径；回答已落盘后的漂移明说"回答已应用" ----

def comparable(run_dir):
    """逐条可比的日志：去掉时间戳与事件 id，运行目录路径与 run_id 换成占位。"""
    out = []
    for e in read_events(run_dir):
        text = json.dumps({k: v for k, v in e.items() if k not in ("ts", "id")}, ensure_ascii=False)
        out.append(json.loads(text.replace(str(run_dir), "<run>").replace(run_dir.name, "<id>")))
    return out


def binding_case(tmp_path, repo, write_loop, entry, draft_before_answer=True):
    """audit6 binding 的形状：gate 暂停，改工作树，再提交带 pause_seq 的 approve；entry 选前台 resume 或 record_answer+运行器。"""
    o = opts(tmp_path / entry, repo, f"entry{entry.replace('_', '')}")
    paused = asyncio.run(run(write_loop(loop_of({"ask": GATE}), f"{entry}.json"), o))
    assert paused.status == "paused"
    answer = {"by": "测试", "action": "approve", "pause_seq": paused.pause["seq"]}
    draft = paused.run_dir / "workspace" / "draft.txt"
    if draft_before_answer:
        draft.write_text("synthetic draft")
    if entry == "record_answer":
        out, handoff = asyncio.run(record_answer(paused.run_dir, answer, options=o))
        if not draft_before_answer:
            assert out is None and handoff is None and read_events(paused.run_dir)[-1]["type"] == "human_action"
            draft.write_text("synthetic draft")
        out = out or asyncio.run(resume(paused.run_dir, handoff, options=o))
    else:
        if not draft_before_answer:   # 前台入口里"回答已落盘"只能出现在答完就崩的窗口：先记回答再崩
            with pytest.raises(Crash):
                asyncio.run(resume(paused.run_dir, answer, options=o, hooks=crash_at("human_action")))
            draft.write_text("synthetic draft")
            answer = None
        out = asyncio.run(resume(paused.run_dir, answer, options=o))
    return paused, out


def test_d05_drift_before_answer_same_for_both_entries(tmp_path, repo, write_loop):
    """D-05（audit6 binding 的形状）：回答到达前已漂移，两个入口都不写 human_action、都提示"回答未应用"，日志逐条相同。"""
    logs = {}
    for entry in ("resume", "record_answer"):
        paused, out = binding_case(tmp_path, repo, write_loop, entry)
        assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), (entry, out)
        assert UNAPPLIED in out.warning, entry
        assert types_(paused.run_dir, paused.pause["seq"]) == ["boundary_violation", "run_finished"], entry
        logs[entry] = comparable(paused.run_dir)
    assert logs["resume"] == logs["record_answer"]


def test_d05_drift_after_recorded_answer_says_applied_for_both_entries(tmp_path, repo, write_loop):
    """D-05：回答已落盘之后才发生的漂移，两个入口都先 resumed 再不可恢复定局，响应里有"回答已应用"。"""
    for entry in ("resume", "record_answer"):
        paused, out = binding_case(tmp_path, repo, write_loop, entry, draft_before_answer=False)
        assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), (entry, out)
        assert "回答已应用" in out.warning and UNAPPLIED not in out.warning, entry
        later = types_(paused.run_dir, paused.pause["seq"])
        assert later.index("human_action") < later.index("resumed") < later.index("run_finished"), entry


# ---- D-04 / D-09：越界撤回与中断窗口（audit6 固定矩阵 gate 场景：写 done.txt 越出 src/，人选 revert_files，再过 gate） ----

def boundary_gate_loop():
    return loop_of({"work": prog(WRITE_DONE), "gate": GATE}, [{"from": "work", "to": "gate"}],
                   boundary={"write_paths": ["src/"]}, publish=PUBLISH)


def answer_all(run_dir, o, out, hooks=None):
    """照矩阵的答法把暂停答到底：越界选 revert_files，gate 批准。"""
    for _ in range(8):
        if out.status != "paused":
            return out
        actions = [i["action"] for i in out.pause["options"]]
        action = next(a for a in ("revert_files", "approve") if a in actions)
        out = asyncio.run(resume(run_dir, {"pause_seq": out.pause["seq"], "action": action, "by": "测试"}, options=o,
                                 hooks=hooks))
    raise AssertionError(out)


def finished_shape(run_dir, repo):
    es = read_events(run_dir)
    accepted = [e["payload"]["commit"] for e in es if e["type"] == "round_finished" and e["payload"]["accepted"]]
    return {"answers": sum(e["type"] == "human_action" for e in es), "published": sum(e["type"] == "published" for e in es),
            "trees": [git(repo, "rev-parse", f"{c}^{{tree}}") for c in accepted],
            "drift": any(e["type"] == "boundary_violation" and e["node"].startswith("candidate_") for e in es)}


@pytest.fixture
def uninterrupted(tmp_path_factory, repo, write_loop):
    """不中断的对照：越界问一次、gate 问一次，共 2 次回答，接纳一轮并发布。"""
    root = tmp_path_factory.mktemp("control")
    o = opts(root, repo, "control")
    out = asyncio.run(run(write_loop(boundary_gate_loop(), "control.json"), o))
    assert out.status == "paused" and out.pause["reason"] == "boundary_violation"   # 没被中断的越界照旧问人
    out = answer_all(out.run_dir, o, out)
    assert out.status == "success", out
    shape = finished_shape(out.run_dir, repo)
    assert shape["answers"] == 2 and shape["published"] == 1 and not shape["drift"]
    return shape


def test_d04_crash_after_human_revert_before_candidate_refresh_continues(tmp_path, repo, write_loop, uninterrupted):
    """D-04（矩阵 gate/k=11）：人工撤回越界文件已成功、boundary_resolved 已落盘，候选树刷新前被杀；恢复认出这个窗口，
    补记候选树继续，结果与不中断一致（不再判成不可恢复漂移）。"""
    o = opts(tmp_path, repo)
    out = asyncio.run(run(write_loop(boundary_gate_loop()), o))
    with pytest.raises(Crash):
        asyncio.run(resume(out.run_dir, {"pause_seq": out.pause["seq"], "action": "revert_files", "by": "测试"}, options=o,
                           hooks=crash_at("boundary_resolved")))
    assert read_events(out.run_dir)[-1]["type"] == "boundary_resolved"
    end = answer_all(out.run_dir, o, asyncio.run(resume(out.run_dir, options=o)))
    assert end.status == "success", end
    assert finished_shape(out.run_dir, repo) == uninterrupted


def test_d04_foreign_change_in_revert_window_is_still_drift(tmp_path, repo, write_loop):
    """D-04 的反面：同一窗口里工作树与"撤回后应有的树"不同（多了外来文件），照旧按漂移不可恢复处理。"""
    o = opts(tmp_path, repo)
    out = asyncio.run(run(write_loop(boundary_gate_loop()), o))
    with pytest.raises(Crash):
        asyncio.run(resume(out.run_dir, {"pause_seq": out.pause["seq"], "action": "revert_files", "by": "测试"}, options=o,
                           hooks=crash_at("boundary_resolved")))
    (out.run_dir / "workspace" / "src" / "foreign.py").write_text("x = 1\n")
    end = asyncio.run(resume(out.run_dir, options=o))
    assert (end.status, end.stop_reason) == ("failure", "unrecoverable"), end


def test_d09_interrupted_writer_violation_closed_by_policy(tmp_path, repo, write_loop, uninterrupted):
    """D-09（矩阵 gate/k=5，裁定 16）：写者越界记录刚落盘就被杀；恢复把该尝试记 interrupted 并回滚，它名下的越界由引擎以
    boundary_resolved(policy, revert_files) 结案，不再问人；重跑再越界照常问一次，人工回答次数与不中断相同（2 次）。"""
    o = opts(tmp_path, repo)
    with pytest.raises(Crash):
        asyncio.run(run(write_loop(boundary_gate_loop()), o, hooks=crash_at("boundary_violation")))
    run_dir = tmp_path / "root" / "runs" / "rp" / "r1"
    first = read_events(run_dir)[-1]
    assert first["type"] == "boundary_violation" and first["attempt"] == 1
    out = asyncio.run(resume(run_dir, options=o))
    assert out.status == "paused" and out.pause["reason"] == "boundary_violation" and out.pause["attempt"] == 2
    es = read_events(run_dir)
    closed = next(e for e in es if e["type"] == "boundary_resolved" and e["payload"]["violation_seq"] == first["seq"])
    assert (closed["payload"]["resolver"], closed["payload"]["resolution"]) == ("policy", "revert_files")
    assert closed["payload"]["reverted"] == ["done.txt"]
    failed = next(e for e in es if e["type"] == "node_failed" and e["node"] == "work")
    assert failed["payload"]["result"]["error"]["kind"] == "interrupted" and failed["seq"] < closed["seq"]
    end = answer_all(run_dir, o, out)
    assert end.status == "success", end
    assert finished_shape(run_dir, repo) == uninterrupted


# ---- D-07：通知至少一次；重跑上一尝试被中断的 notify 时，这次尝试的事件里带"上次投递状态未知"告警（裁定 9） ----

NOTIFY_LOOP = loop_of({"note": {"kind": "notify", "params": {"message": "本地回执"}}})


def note_events(run_dir):
    return [(e["attempt"], e["type"], e["payload"].get("note")) for e in read_events(run_dir) if e.get("node") == "note"]


def test_d07_redelivery_after_interrupted_notify_is_flagged(tmp_path, repo, write_loop, monkeypatch, capsys):
    """D-07（audit6 delivery 的形状）：本地 stdout 通道已投递、结果事件前被杀；恢复后重发（至少一次，不去重），
    第二次投递所在尝试的事件里有那条告警。"""
    from pulseloop.runtime.channels.stdout import StdoutChannel
    from pulseloop.services.run import NOTIFY_REDELIVERY
    real = StdoutChannel.send

    async def delivered_then_killed(self, *a, **kw):
        await real(self, *a, **kw)
        raise Crash("投递后、结果事件前")
    o = opts(tmp_path, repo)
    monkeypatch.setattr(StdoutChannel, "send", delivered_then_killed)
    with pytest.raises((Crash, BaseExceptionGroup)):   # 节点里的 TaskGroup 把它包一层
        asyncio.run(run(write_loop(NOTIFY_LOOP), o))
    run_dir = tmp_path / "root" / "runs" / "rp" / "r1"
    assert read_events(run_dir)[-1]["type"] == "node_started"
    monkeypatch.setattr(StdoutChannel, "send", real)
    out = asyncio.run(resume(run_dir, options=o))
    assert out.status == "success", out
    assert capsys.readouterr().err.count("本地回执") == 2
    assert note_events(run_dir) == [(1, "node_started", None), (1, "node_failed", None), (2, "node_started", None),
                                    (2, "node_progress", NOTIFY_REDELIVERY), (2, "node_finished", None)]


def test_d07_uninterrupted_notify_has_no_redelivery_warning(tmp_path, repo, write_loop):
    """D-07 的对照：没被中断过的通知没有这条告警。"""
    from pulseloop.services.run import NOTIFY_REDELIVERY
    out = asyncio.run(run(write_loop(NOTIFY_LOOP), opts(tmp_path, repo)))
    assert out.status == "success", out
    assert NOTIFY_REDELIVERY not in json.dumps(read_events(out.run_dir), ensure_ascii=False)

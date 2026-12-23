"""run/resume 的变体：ui-locate 分支与重试、越界裁决、迭代、预算、崩溃窗口。全部真 git、离线假进程。"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from tests.services.services_helpers import check_pass, coding_loop, emit_params, example, git, read_events
from pulseloop.kernel import types
from pulseloop.services.common import Hooks
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run

pytestmark = pytest.mark.integration


def _opts(tmp_path, run_id="r1", **kw):
    return RunOptions(repo=tmp_path / "repo", run_root=tmp_path / "pl", run_id=run_id, **kw)


def _trace(events):
    return [(e["type"], e.get("node"), e.get("attempt")) for e in events
            if e["type"] in ("node_started", "node_skipped", "retry_scheduled", "paused")]


def _valid(events):
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert len({e["id"] for e in events}) == len(events)
    assert all(types.validate("event", e) == [] for e in events)


# ---- ui-locate：条件分支、else、retry.when ----

def ui_loop(tmp_path, coarse, fine):
    loop = example("loop_ui_locate.json")
    counters = tmp_path / "counters"
    counters.mkdir(exist_ok=True)
    fixed = {"capture": [{"image": "full.png"}], "ground_coarse": coarse, "crop": [{"image": "crop.png"}],
             "ground_fine": fine, "convert": [{"x": 10, "y": 20}]}
    for name, outputs in fixed.items():
        params = emit_params(outputs, counters / name)
        if name.startswith("ground"):
            params["args"]["instruction"] = "{{vars.instruction}}"
        loop["nodes"][name]["params"] = params
        loop["nodes"][name]["timeout_seconds"] = 30
    return loop


def test_ui_locate_not_found(tmp_path, repo, write_loop):
    path = write_loop(ui_loop(tmp_path, [{"found": False}], [{"found": True}]))
    out = asyncio.run(run(path, _opts(tmp_path, vars={"instruction": "登录按钮"})))
    assert (out.status, out.stop_reason) == ("failure", "rounds")
    events = read_events(out.run_dir)
    _valid(events)
    started = [n for t, n, _ in _trace(events) if t == "node_started"]
    assert started == ["capture", "ground_coarse", "not_found"]
    assert {n for t, n, _ in _trace(events) if t == "node_skipped"} == {"crop", "ground_fine", "convert"}
    rf = next(e for e in events if e["type"] == "round_finished")["payload"]
    assert rf["outcome"] == "failure" and not rf["accepted"]
    coarse = next(e for e in events if e["type"] == "node_finished" and e["node"] == "ground_coarse")
    assert coarse["payload"]["result"]["output"] == {"found": False}


def test_ui_locate_retry_then_found(tmp_path, repo, write_loop):
    path = write_loop(ui_loop(tmp_path, [{"found": True}], [{"found": False}, {"found": True}]))
    out = asyncio.run(run(path, _opts(tmp_path, vars={"instruction": "登录按钮"})))
    assert (out.status, out.stop_reason) == ("success", "rounds")
    events = read_events(out.run_dir)
    _valid(events)
    assert _trace(events) == [
        ("node_started", "capture", 1), ("node_started", "ground_coarse", 1), ("node_started", "crop", 1),
        ("node_started", "ground_fine", 1), ("retry_scheduled", "crop", 1), ("node_started", "crop", 2),
        ("node_started", "ground_fine", 2), ("node_skipped", "not_found", 1), ("node_started", "convert", 1)]
    retry = next(e for e in events if e["type"] == "retry_scheduled")["payload"]
    assert retry["trigger"] == "ground_fine" and retry["remaining"] == 0
    final = next(e for e in events if e["type"] == "run_finished")["payload"]
    assert final["outcome"] == {"x": 10, "y": 20}


def test_ui_locate_retry_exhausted(tmp_path, repo, write_loop):
    path = write_loop(ui_loop(tmp_path, [{"found": True}], [{"found": False}]))
    out = asyncio.run(run(path, _opts(tmp_path, vars={"instruction": "登录按钮"})))
    assert out.status == "failure"
    started = [n for t, n, _ in _trace(read_events(out.run_dir)) if t == "node_started"]
    assert started[-1] == "not_found" and started.count("crop") == 2


# ---- 越界 ----

def small_loop(task, **boundary):
    loop = {"schema": "pulseloop.loop/2", "name": "small",
            "nodes": {"engineer": {"kind": "agent", "params": {"task": task, "write_paths": ["src/"]}},
                      "tests": {"kind": "check", "params": check_pass()}},
            "edges": [{"from": "engineer", "to": "tests"}],
            "boundary": {"write_paths": ["src/"], "forbid_paths": ["secrets/"], **boundary}}
    return loop


def test_forbid_only_is_reverted_by_policy(tmp_path, repo, fake_dsh, write_loop):
    """只命中 forbid：直接回滚，补发 boundary_resolved(policy)，不暂停，本轮照常接纳。"""
    path = write_loop(small_loop("write:secrets/key.txt write:src/feature.py"))
    out = asyncio.run(run(path, _opts(tmp_path)))
    assert out.status == "success"
    events = read_events(out.run_dir)
    _valid(events)
    types_ = [e["type"] for e in events]
    assert "paused" not in types_
    i = types_.index("boundary_violation")
    assert types_[i:i + 3] == ["boundary_violation", "node_finished", "boundary_resolved"]
    assert events[i]["payload"]["violations"] == [{"rule": "forbid_paths", "path": "secrets/key.txt", "action": "reverted"}]
    resolved = events[i + 2]["payload"]
    assert (resolved["resolver"], resolved["resolution"], resolved["reverted"]) == ("policy", "revert_files", ["secrets/key.txt"])
    files = git(out.run_dir / "workspace", "ls-tree", "-r", "--name-only", "HEAD").split()
    assert "src/feature.py" in files and "secrets/key.txt" not in files


def test_flagged_write_asks_and_human_reverts(tmp_path, repo, fake_dsh, write_loop):
    path = write_loop(small_loop("write:secrets/key.txt write:notes.txt write:src/feature.py"))
    first = asyncio.run(run(path, _opts(tmp_path)))
    assert first.status == "paused" and first.pause["reason"] == "boundary_violation"
    ws = first.run_dir / "workspace"
    assert not (ws / "secrets" / "key.txt").exists() and (ws / "notes.txt").exists()
    events = read_events(first.run_dir)
    v = next(e for e in events if e["type"] == "boundary_violation")
    assert [e["type"] for e in events[-4:]] == ["boundary_violation", "node_finished", "round_candidate", "paused"]
    second = asyncio.run(resume(first.run_dir, {"action": "revert_files", "by": "demo-user", "note": "别碰"}))
    assert (second.status, second.stop_reason) == ("success", "rounds")
    events = read_events(second.run_dir)
    _valid(events)
    types_ = [e["type"] for e in events]
    i = types_.index("human_action")
    assert types_[i:i + 4] == ["human_action", "boundary_resolved", "round_candidate", "resumed"]
    resolved = events[i + 1]["payload"]
    assert resolved["resolver"] == "human" and resolved["resolution"] == "revert_files"
    assert resolved["violation_seq"] == v["seq"] and sorted(resolved["reverted"]) == ["notes.txt", "secrets/key.txt"]
    files = git(ws, "ls-tree", "-r", "--name-only", "HEAD").split()
    assert "src/feature.py" in files and "notes.txt" not in files


def test_policy_revert_does_not_pause(tmp_path, repo, fake_dsh, write_loop):
    path = write_loop(small_loop("write:notes.txt write:src/feature.py", on_violation="revert"))
    out = asyncio.run(run(path, _opts(tmp_path)))
    assert out.status == "success"
    events = read_events(out.run_dir)
    _valid(events)
    assert "paused" not in [e["type"] for e in events]
    resolved = next(e for e in events if e["type"] == "boundary_resolved")["payload"]
    assert (resolved["resolver"], resolved["resolution"], resolved["reverted"]) == ("policy", "revert_files", ["notes.txt"])
    files = git(out.run_dir / "workspace", "ls-tree", "-r", "--name-only", "HEAD").split()
    assert "notes.txt" not in files and "src/feature.py" in files


def test_reject_round_fails_the_round(tmp_path, repo, fake_dsh, write_loop):
    path = write_loop(small_loop("write:notes.txt"))
    first = asyncio.run(run(path, _opts(tmp_path)))
    assert first.pause["reason"] == "boundary_violation"
    second = asyncio.run(resume(first.run_dir, {"action": "reject_round", "by": "demo-user"}))
    assert second.status == "failure"
    rf = next(e for e in read_events(second.run_dir) if e["type"] == "round_finished")["payload"]
    assert rf["outcome"] == "failure" and not rf["accepted"]


def test_argv_violation_is_not_run(tmp_path, repo, write_loop):
    loop = {"schema": "pulseloop.loop/2", "name": "cmd",
            "nodes": {"step": {"kind": "program", "params": emit_params([{}]), "timeout_seconds": 10}},
            "edges": [], "boundary": {"commands": {"allow": ["bash"]}}}
    out = asyncio.run(run(write_loop(loop), _opts(tmp_path)))
    assert out.status == "failure"
    events = read_events(out.run_dir)
    assert [e["type"] for e in events][2:4] == ["node_started", "node_failed"]  # 契约：不发 boundary_violation
    assert "boundary_violation" not in [e["type"] for e in events]
    assert events[3]["payload"]["result"]["error"]["kind"] == "boundary_violation"


# ---- 迭代 ----

def iter_loop(tmp_path, sharpes, **iteration):
    loop = example("loop_iterative.json")
    loop["nodes"]["tune"]["params"] = {"task": "write:params.yaml", "write_paths": ["params.yaml"]}
    loop["nodes"]["backtest"]["params"] = emit_params([{"sharpe": s} for s in sharpes], tmp_path / "bt.count",
                                                      output_schema={"required": ["sharpe"]})
    loop["nodes"]["sanity"]["params"] = check_pass()
    loop["iteration"].pop("prune")
    loop["iteration"].update(iteration)
    return loop


def test_iteration_reaches_goal(tmp_path, repo, fake_dsh, write_loop):
    out = asyncio.run(run(write_loop(iter_loop(tmp_path, [1.0, 1.5, 2.1])), _opts(tmp_path)))
    assert (out.status, out.stop_reason) == ("success", "goal_reached")
    events = read_events(out.run_dir)
    _valid(events)
    rounds = [e["payload"] for e in events if e["type"] == "round_finished"]
    assert [r["metrics"]["sharpe"] for r in rounds] == [1.0, 1.5, 2.1]
    assert all(r["accepted"] and r["accepted_by"] == "builtin" for r in rounds)
    ws = out.run_dir / "workspace"
    base = events[0]["payload"]["baseline_commit"]
    log = git(ws, "rev-list", f"{base}..pl/strategy_tune/r1").split()
    assert log[::-1] == [r["commit"] for r in rounds] and len(set(log)) == 3
    starts = [e for e in events if e["type"] == "round_started"]
    assert [s["payload"]["base_commit"] for s in starts] == [base] + [r["commit"] for r in rounds[:2]]


def test_iteration_stall_pauses(tmp_path, repo, fake_dsh, write_loop):
    out = asyncio.run(run(write_loop(iter_loop(tmp_path, [1.0, 0.9, 0.8], pause=["builtin:stall 2"])),
                          _opts(tmp_path)))
    assert out.status == "paused" and out.pause["reason"] == "no_progress"
    events = read_events(out.run_dir)
    rounds = [e["payload"] for e in events if e["type"] == "round_finished"]
    assert [r["accepted"] for r in rounds] == [True, False, False]
    # 不接纳的轮从上次接纳的 commit 重新开始
    starts = [e["payload"]["base_commit"] for e in events if e["type"] == "round_started"]
    assert starts[1] == starts[2] == rounds[0]["commit"]
    # 人选 restart（从账本最优）：新支线、轮次不归零
    second = asyncio.run(resume(out.run_dir, {"action": "restart", "by": "demo-user", "restart_from": "best"}))
    assert second.status == "paused"
    events = read_events(out.run_dir)
    created = next(e for e in events if e["type"] == "branch_created")
    assert created["branch"] == "b2" and created["payload"]["commit"] == rounds[0]["commit"]
    assert any(e["type"] == "branch_pruned" and e["branch"] == "main" for e in events)
    new_round = [e for e in events if e["type"] == "round_started"][3]
    assert (new_round["round"], new_round["branch"]) == (4, "b2")
    _valid(events)


def ticking(step=timedelta(seconds=20)):
    now = [datetime(2026, 10, 9, 10, 0, tzinfo=timezone.utc)]

    def clock():
        now[0] += step
        return now[0].isoformat().replace("+00:00", "Z")
    return clock


def test_budget_minutes_stops(tmp_path, repo, fake_dsh, write_loop):
    loop = iter_loop(tmp_path, [1.0, 1.1, 1.2, 1.3])
    loop["boundary"]["budget"] = {"minutes": 1}
    out = asyncio.run(run(write_loop(loop), _opts(tmp_path), clock=ticking()))
    assert out.stop_reason == "budget" and out.status == "success"   # 预算用完看全程：有轮被接纳即 success
    events = read_events(out.run_dir)
    assert next(e for e in events if e["type"] == "run_finished")["payload"]["reason"].startswith("预算用完：")
    dec = next(e for e in events if e["type"] == "decision")["payload"]
    assert dec == {"action": "stop", "by": "builtin", "rule": "builtin:budget", "stop_reason": "budget"}


# ---- 崩溃窗口与异常 ----

def test_crash_window_reruns_with_next_attempt(tmp_path, repo, fake_dsh, write_loop):
    path = write_loop(small_loop("write:src/feature.py"))

    async def scenario():
        holder = {}

        def on_event(ev, state):
            if ev["type"] == "node_started" and ev["node"] == "engineer":
                holder["task"].cancel()
        holder["task"] = asyncio.create_task(run(path, _opts(tmp_path), hooks=Hooks(on_event=on_event)))
        with pytest.raises(asyncio.CancelledError):
            await holder["task"]
        run_dir = tmp_path / "pl" / "runs" / "small" / "r1"
        assert read_events(run_dir)[-1]["type"] == "node_failed"
        return await resume(run_dir)

    out = asyncio.run(scenario())
    assert out.status == "success"
    events = read_events(out.run_dir)
    _valid(events)
    eng = [(e["type"], e["attempt"]) for e in events if e.get("node") == "engineer" and e["type"] != "node_progress"]
    assert eng == [("node_started", 1), ("node_failed", 1), ("node_started", 2), ("node_finished", 2)]
    failed = next(e for e in events if e["type"] == "node_failed")
    assert failed["payload"]["result"]["error"]["kind"] == "interrupted"
    types_ = [e["type"] for e in events]
    assert types_.count("node_failed") == 1
    assert types_.index("run_started", 1) > types_.index("node_failed")
    assert types_.count("run_started") == 2


def test_hook_error_finishes_unrecoverable(tmp_path, repo, fake_dsh, write_loop):
    def on_event(ev, state):
        if ev["type"] == "node_finished":
            raise RuntimeError("界面崩了")
    with pytest.raises(RuntimeError, match="界面崩了"):
        asyncio.run(run(write_loop(small_loop("write:src/a.py")), _opts(tmp_path), hooks=Hooks(on_event=on_event)))
    events = read_events(tmp_path / "pl" / "runs" / "small" / "r1")
    assert events[-1]["type"] == "run_finished"
    assert (events[-1]["payload"]["status"], events[-1]["payload"]["stop_reason"]) == ("failure", "unrecoverable")


def test_invalid_loop_and_missing_var(tmp_path, repo, write_loop):
    bad = asyncio.run(run(write_loop({"schema": "pulseloop.loop/2", "name": "x", "nodes": {}, "edges": []}),
                          _opts(tmp_path)))
    assert bad.status == "invalid" and bad.errors[0]["code"] == "EMPTY"
    loop, _ = coding_loop()
    missing = asyncio.run(run(write_loop(loop), _opts(tmp_path)))
    assert missing.status == "invalid" and missing.errors[0]["code"] == "MISSING_VAR"


def test_inspect_paused_then_human_stop(tmp_path, repo, fake_dsh, write_loop):
    from pulseloop.services.inspect import inspect
    first = asyncio.run(run(write_loop(small_loop("write:notes.txt")), _opts(tmp_path)))
    seen = asyncio.run(inspect(first.run_dir))
    assert seen.status == "paused" and seen.data["summary"]["pause"]["reason"] == "boundary_violation"
    assert seen.data["summary"]["nodes"]["main"]["engineer"]["attempts"] == 1
    again = asyncio.run(resume(first.run_dir))  # 没有回答：原样返回，不写事件
    assert again.status == "paused" and len(read_events(first.run_dir)) == seen.data["summary"]["events"]
    bad = asyncio.run(resume(first.run_dir, {"action": "approve", "by": "demo-user"}))
    assert bad.status == "invalid" and bad.errors[0]["code"] == "BAD_ANSWER"
    assert len(read_events(first.run_dir)) == seen.data["summary"]["events"]
    out = asyncio.run(resume(first.run_dir, {"action": "stop", "by": "demo-user"}))
    assert (out.status, out.stop_reason) == ("stopped", "human")
    _valid(read_events(first.run_dir))

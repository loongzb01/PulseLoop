"""运行一致性（2026-10-29 run-integrity，审计基线 0827461）：recovery R-01..R-03 与 publication F1..F4 的回归。
全部离线：假 agent/judge 后端、本地 program/script check、临时 git 仓库、固定时钟。硬崩溃用 Crash（BaseException）
在指定事件落盘后抛出——不是 CancelledError，不走 Runner 的优雅中断收尾，等同进程被杀；并发顺序用 asyncio.Event 固定。"""
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

import pytest

from pulseloop.kernel import scheduler, types
from pulseloop.runtime import workspace
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.support import RuntimeFailure
from pulseloop.services.common import Hooks
from pulseloop.services.resume import record_answer, resume
from pulseloop.services.run import RunOptions, Runner, run
from tests.services.services_helpers import git, read_events

pytestmark = pytest.mark.integration

NOW = "2026-10-29T12:00:00Z"


def clock():
    return NOW


class Crash(BaseException):
    """进程在这里死掉：日志停在已落盘的最后一条，没有任何收尾。"""


def crash_after(kind, node=None):
    fired = []
    def on_event(ev, state):
        if not fired and ev["type"] == kind and (node is None or ev.get("node") == node):
            fired.append(ev["seq"])
            raise Crash(f"{kind} 落盘后进程退出")
    return Hooks(on_event=on_event)


def opts(tmp_path, repo, **kw):
    return RunOptions(repo=repo, run_root=tmp_path / "pl", run_id="r1", **kw)


def files(cwd):
    return sorted(p.relative_to(cwd).as_posix() for p in Path(cwd).rglob("*") if p.is_file() and ".git" not in p.parts)


def tree_files(repo, ref):
    return sorted(git(repo, "ls-tree", "-r", "--name-only", ref).split())


def started(events, node, attempt):
    return next(e for e in events if e["type"] == "node_started" and e["node"] == node and e["attempt"] == attempt)


def valid(events):
    assert not [e for e in events if types.validate("event", e)]
    return events


def backends(monkeypatch, *, work=None, judge=None):
    """work(n, cwd)：agent 第 n 次调用做的事（可抛 RuntimeFailure）；judge(name, n, cwd) → 判决。judge 的 prompt 写成节点名，
    任务第一行就是它。seen 记每次调用开跑时工作区里的文件。"""
    seen, counts = [], Counter()
    class Agent:
        async def run(self, task, cwd, *args, **kwargs):
            counts["work"] += 1
            seen.append(("work", counts["work"], files(cwd)))
            await work(counts["work"], cwd)
            return BackendResult("s", f"work {counts['work']}", {}, 0)
    class Judge:
        async def run(self, task, cwd, *args, **kwargs):
            name = task.split("\n", 1)[0]
            counts[name] += 1
            seen.append((name, counts[name], files(cwd)))
            verdict = await judge(name, counts[name], cwd)
            reasons = [] if verdict == "pass" else [f"{name} 否决第 {counts[name]} 次"]
            return BackendResult("j", json.dumps({"verdict": verdict, "reasons": reasons}), {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Agent())
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Judge())
    return seen


async def rejected_then_accepted(n, cwd):
    (cwd / ("rejected.txt" if n == 1 else "accepted.txt")).write_text("BAD\n" if n == 1 else "GOOD\n")


def agent(**extra):
    return {"kind": "agent", "params": {"task": "work", "backend": "fake", **extra}}


def judge(name, **extra):
    return {"kind": "judge", "params": {"prompt": name, "backend": "fake"}, **extra}


def prog(code, **extra):
    return {"kind": "program", "timeout_seconds": 30, "params": {"argv": [sys.executable, "-B", "-c", code]}, **extra}


def script_check(code):
    return {"kind": "check", "params": {"provider": "script", "args": {"argv": [sys.executable, "-B", "-c", code]}}}


def loop_of(name, nodes, edges, **extra):
    return {"schema": "pulseloop.loop/2", "name": name, "nodes": nodes, "edges": edges,
            "iteration": {"max_rounds": 1}, "boundary": {"write_paths": ["."], "network": False},
            "publish": {"to": "main", "require_human": False}, **extra}


# ---- R-01：重试回到非工作树祖先 ----

WRITE_SIDE = "import json; open('side.txt', 'w').write('side'); print(json.dumps({}))"


def test_r30_continue_retry_keeps_previous_worktree_changes(tmp_path, repo, write_loop, monkeypatch):
    seen = backends(monkeypatch, work=rejected_then_accepted,
                    judge=lambda name, n, cwd: asyncio.sleep(0, "block" if n == 1 else "pass"))
    retry = {"from": "work", "max": 1, "mode": "continue"}
    loop = loop_of("keepwork", {"work": agent(), "judge": judge("judge", retry=retry)},
                   [{"from": "work", "to": "judge"}])
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo), clock=clock))
    assert out.status == "success", out
    [scheduled] = [ev for ev in valid(read_events(out.run_dir)) if ev["type"] == "retry_scheduled"]
    assert (scheduled["node"], scheduled["payload"]["trigger"]) == ("work", "judge")
    assert not {"restored_tree", "restored_paths", "kept_writers"} & scheduled["payload"].keys()
    assert "rejected.txt" in next(paths for kind, attempt, paths in seen if (kind, attempt) == ("work", 2))
    assert {"rejected.txt", "accepted.txt"} <= set(tree_files(repo, "main"))


@pytest.mark.parametrize("with_side", [False, True])
def test_retry_back_to_gate_drops_voided_descendant_files(tmp_path, repo, write_loop, monkeypatch, with_side):
    """start(gate) → work → judge，judge 的 retry.from=start。work 第 1 次写的 rejected.txt 被否：
    第 2 次 work 开跑时看不到它，它不进候选与发布。with_side：另有一条不是 start 后代的写者 side（judge 的上游），
    它的 side.txt 不被这次重试作废，必须保留（只按路径回滚被作废尝试改过的文件）。"""
    seen = backends(monkeypatch, work=rejected_then_accepted,
                    judge=lambda name, n, cwd: asyncio.sleep(0, "block" if n == 1 else "pass"))
    nodes = {"start": {"kind": "gate", "params": {"mode": "all_pass"}}, "work": agent(),
             "judge": judge("judge", retry={"from": "start", "max": 1})}
    edges = [{"from": "start", "to": "work"}, {"from": "work", "to": "judge"}]
    if with_side:
        nodes = {"start": nodes["start"], "side": prog(WRITE_SIDE), "work": nodes["work"], "judge": nodes["judge"]}
        edges.append({"from": "side", "to": "judge"})
    out = asyncio.run(run(write_loop(loop_of("gateback", nodes, edges)), opts(tmp_path, repo), clock=clock))
    assert out.status == "success", out
    events = valid(read_events(out.run_dir))
    retry = next(e for e in events if e["type"] == "retry_scheduled")
    assert (retry["node"], retry["payload"]["trigger"]) == ("start", "judge")
    assert retry["payload"]["restored_tree"] == started(events, "work", 1)["payload"]["tree_before"]
    work2 = next(s for s in seen if s[:2] == ("work", 2))[2]
    assert "rejected.txt" not in work2 and ("side.txt" in work2) == with_side
    published = tree_files(repo, "main")
    assert "rejected.txt" not in published and "accepted.txt" in published
    assert ("side.txt" in published) == with_side
    assert [e["node"] for e in events if e["type"] == "node_started"].count("side") == (1 if with_side else 0)


# ---- R-02：读树节点串行，中断恢复有可信起点 ----

def readers_loop():
    return loop_of("readers", {"work": agent(), "j1": judge("j1"), "j2": judge("j2"),
                               "done": {"kind": "gate", "params": {"mode": "all_pass"}}},
                   [{"from": "work", "to": "j1"}, {"from": "work", "to": "j2"},
                    {"from": "j1", "to": "done"}, {"from": "j2", "to": "done"}])


async def accepted_once(n, cwd):
    (cwd / "accepted.txt").write_text("GOOD\n")


def test_two_readers_run_one_at_a_time(tmp_path, repo, write_loop, monkeypatch):
    """j1 留下临时文件：j1 结束、回滚之后 j2 才开始，j2 的 tree_before 与 j1 的相同、看不到那个文件，发布也没有。"""
    async def scratch(name, n, cwd):
        if name == "j1":
            (cwd / "scratch.txt").write_text("UNFINISHED READER SCRATCH\n")
        return "pass"
    seen = backends(monkeypatch, work=accepted_once, judge=scratch)
    out = asyncio.run(run(write_loop(readers_loop()), opts(tmp_path, repo), clock=clock))
    assert out.status == "success", out
    events = valid(read_events(out.run_dir))
    j1_done = next(e for e in events if e["type"] == "node_finished" and e["node"] == "j1")
    assert started(events, "j2", 1)["seq"] > j1_done["seq"]
    work_after = next(e for e in events if e["type"] == "node_finished" and e["node"] == "work")["payload"]["result"]["workspace"]["tree_after"]
    assert started(events, "j1", 1)["payload"]["tree_before"] == started(events, "j2", 1)["payload"]["tree_before"] == work_after
    assert next(s for s in seen if s[0] == "j2")[2] == ["accepted.txt", "checks/pass_check.py", "params.yaml", "src/app.py"]
    assert any(e["type"] == "node_progress" and e["node"] == "j1" and "scratch.txt" in (e["payload"].get("note") or "")
               for e in events)
    assert "scratch.txt" not in tree_files(repo, "main")


def park_reader(written):
    """j1 第 1 次写下临时文件后一直不返回（等进程死掉）；之后的调用直接 pass。"""
    async def judged(name, n, cwd):
        if name == "j1" and n == 1:
            (cwd / "scratch.txt").write_text("UNFINISHED READER SCRATCH\n")
            written.set()
            await asyncio.Event().wait()
        return "pass"
    return judged


def test_single_reader_interrupted_restores_its_start(tmp_path, repo, write_loop, monkeypatch):
    """j1 写下临时文件时进程死掉（没有 interrupted）：resume 补记 interrupted、回滚到 j1 的起点并记进结果，重跑看不到它。"""
    written = asyncio.Event()
    seen = backends(monkeypatch, work=accepted_once, judge=park_reader(written))
    original = Runner._wait_one
    async def die_with_reader_running(self):
        if (self.state.node("j1") or {}).get("status") == "running":
            await written.wait()
            raise Crash("读者在跑时进程退出")
        return await original(self)
    monkeypatch.setattr(Runner, "_wait_one", die_with_reader_running)
    with pytest.raises(Crash):
        asyncio.run(run(write_loop(readers_loop()), opts(tmp_path, repo), clock=clock))
    monkeypatch.setattr(Runner, "_wait_one", original)
    d = tmp_path / "pl/runs/readers/r1"
    assert "scratch.txt" in files(d / "workspace")
    out = asyncio.run(resume(d, clock=clock))
    assert out.status == "success", out
    events = valid(read_events(d))
    interrupted = next(e for e in events if e["type"] == "node_failed" and e["node"] == "j1")["payload"]["result"]
    assert interrupted["error"]["kind"] == "interrupted"
    assert interrupted["workspace"]["tree_after"] == started(events, "j1", 1)["payload"]["tree_before"]
    assert "scratch.txt" not in next(s for s in seen if s[:2] == ("j1", 2))[2]
    assert "scratch.txt" not in tree_files(repo, "main")


def legacy_admit(v, ready, max_parallel, max_writers):
    """2026-10-29 之前的放行规则（读者彼此并行），只用来造旧版本留下的日志。"""
    def running(kinds):
        return sum(1 for n in v.order if v.status[n] == "running" and v.g.kind(n) in kinds)
    writers, readers, room_w, out = running(scheduler.WRITERS), running(scheduler.READERS), max_writers, []
    room_w -= writers
    for r in ready:
        kind = v.g.kind(r.node)
        if kind in scheduler.WRITERS:
            if room_w <= 0 or readers:
                continue
            room_w, writers = room_w - 1, writers + 1
        elif kind in scheduler.READERS and writers:
            continue
        elif kind in scheduler.READERS:
            readers += 1
        out.append(r)
    return out


def test_legacy_parallel_readers_interrupted_restore_earliest_start(tmp_path, repo, write_loop, monkeypatch):
    """旧版本并行跑 j1、j2：j2 的 tree_before 已含 j1 的临时文件，此刻进程死掉。新版本 resume 以最早开始的
    j1 的起点为两者共同的恢复基线（不是按节点顺序各自整树恢复、最后停在 j2 的脏起点），重跑后发布里没有它。"""
    written = asyncio.Event()
    seen = backends(monkeypatch, work=accepted_once, judge=park_reader(written))
    original = Runner._dispatch
    async def j2_after_scratch(self, branch, rd):
        if rd.node == "j2":
            await written.wait()
        return await original(self, branch, rd)
    monkeypatch.setattr(scheduler, "_admit", legacy_admit)
    monkeypatch.setattr(Runner, "_dispatch", j2_after_scratch)
    with pytest.raises(Crash):
        asyncio.run(run(write_loop(readers_loop()), opts(tmp_path, repo), clock=clock,
                        hooks=crash_after("node_started", "j2")))
    monkeypatch.undo()
    seen = backends(monkeypatch, work=accepted_once, judge=lambda name, n, cwd: asyncio.sleep(0, "pass"))
    d = tmp_path / "pl/runs/readers/r1"
    events = read_events(d)
    clean, dirty = (started(events, n, 1)["payload"]["tree_before"] for n in ("j1", "j2"))
    assert clean != dirty            # 旧日志：j2 的起点被 j1 的临时文件污染
    out = asyncio.run(resume(d, clock=clock))
    assert out.status == "success", out
    events = valid(read_events(d))
    for node in ("j1", "j2"):
        result = next(e for e in events if e["type"] == "node_failed" and e["node"] == node)["payload"]["result"]
        assert result["error"]["kind"] == "interrupted" and result["workspace"]["tree_after"] == clean
    assert all("scratch.txt" not in s[2] for s in seen)
    assert "scratch.txt" not in tree_files(repo, "main")


# ---- R-03：retry_scheduled 落盘后中断 ----

FAKE_POOL = {"schema": "pulseloop.executors/1", "subscriptions": {
    "one": {"backend": "fake", "models": ["one"], "cooldown": "1h"},
    "two": {"backend": "fake", "models": ["two"], "cooldown": "1h"}}}


def retry_case(tmp_path, repo, write_loop, monkeypatch, mode):
    """work 第 1 次写 rejected.txt 后被否：business=judge block 回到 work；infra=后端失败原地重跑；
    switch=额度用完换执行者。进程死在 retry_scheduled（带 restored_tree）落盘之后、work 第 2 次开始之前。"""
    async def work(n, cwd):
        await rejected_then_accepted(n, cwd)
        if n == 1 and mode != "business":
            raise RuntimeFailure("backend_error" if mode == "infra" else "quota_exhausted", "假后端第 1 次失败")
    seen = backends(monkeypatch, work=work,
                    judge=lambda name, n, cwd: asyncio.sleep(0, "block" if mode == "business" and n == 1 else "pass"))
    params = {"executors": [{"backend": "fake", "model": "one"}, {"backend": "fake", "model": "two"}]} if mode == "switch" else {}
    nodes = {"work": {"kind": "agent", "params": {"task": "work", **(params or {"backend": "fake"})}},
             "judge": judge("judge", retry={"from": "work", "max": 1})}
    monkeypatch.setattr("pulseloop.runtime.executors_config._backend_meta", lambda name: ({"read_only_capable": True}, None))
    options = opts(tmp_path, repo, executors_config=FAKE_POOL, ledger=tmp_path / "ledger.jsonl")
    with pytest.raises(Crash):
        asyncio.run(run(write_loop(loop_of("retried", nodes, [{"from": "work", "to": "judge"}])), options,
                        clock=clock, hooks=crash_after("retry_scheduled")))
    d = tmp_path / "pl/runs/retried/r1"
    events = read_events(d)
    retry = events[-1]
    assert retry["type"] == "retry_scheduled" and retry["payload"]["restored_tree"]
    assert not any(e["type"] == "round_candidate" for e in events)     # 审计反例的条件：此前没有候选树
    assert asyncio.run(workspace.tree_hash(d / "workspace")) == retry["payload"]["restored_tree"]
    return d, options, seen


@pytest.mark.parametrize("mode", ["business", "infra", "switch"])
def test_crash_after_retry_scheduled_continues(tmp_path, repo, write_loop, monkeypatch, mode):
    d, options, seen = retry_case(tmp_path, repo, write_loop, monkeypatch, mode)
    out = asyncio.run(resume(d, options=options, clock=clock))
    assert out.status == "success", out
    events = valid(read_events(d))
    assert not any(e["type"] == "boundary_violation" for e in events)
    assert next(s for s in seen if s[:2] == ("work", 2))[2] == ["checks/pass_check.py", "params.yaml", "src/app.py"]
    assert tree_files(repo, "main") == ["accepted.txt", "checks/pass_check.py", "params.yaml", "src/app.py"]
    again = (d / "events.jsonl").read_bytes()
    assert asyncio.run(resume(d, options=options, clock=clock)).status == "success"
    assert (d / "events.jsonl").read_bytes() == again


def test_crash_after_retry_scheduled_still_rejects_real_drift(tmp_path, repo, write_loop, monkeypatch):
    """同一窗口里工作树被外部改过（与 restored_tree 不符）：仍按漂移拒收，不放过候选核对。"""
    d, options, _ = retry_case(tmp_path, repo, write_loop, monkeypatch, "business")
    (d / "workspace" / "intruder.txt").write_text("外部改动\n")
    out = asyncio.run(resume(d, options=options, clock=clock))
    assert out.status == "failure" and "round_candidate.tree 不符" in out.reason
    events = valid(read_events(d))
    assert [x["path"] for e in events if e["type"] == "boundary_violation" for x in e["payload"]["violations"]] == ["intruder.txt"]
    assert not any(e["type"] == "published" for e in events)


# ---- publication F1：只读节点回滚忽略规则后显露的文件 ----

GOOD = "from pathlib import Path; Path('allowed.txt').write_text('GOOD'); print('{}')"
IGNORE_AND_REPORT = ("from pathlib import Path; Path('.gitignore').write_text('extra-report.txt\\n'); "
                     "Path('extra-report.txt').write_text('WRITTEN_BY_READONLY_CHECK'); "
                     "print('{\"status\":\"pass\",\"findings\":[]}')")
STRICT = {"write_paths": ["allowed.txt"], "forbid_paths": ["extra-report.txt"], "on_violation": "revert", "network": False}


def test_readonly_check_rollback_covers_files_revealed_by_ignore(tmp_path, repo, write_loop):
    loop = loop_of("surface", {"work": prog(GOOD), "verify": script_check(IGNORE_AND_REPORT)},
                   [{"from": "work", "to": "verify"}], boundary=STRICT)
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo), clock=clock))
    assert out.status == "success", out
    events = valid(read_events(out.run_dir))
    note = next(e["payload"]["note"] for e in events if e["type"] == "node_progress" and e["node"] == "verify"
                and "已回滚" in (e["payload"].get("note") or ""))
    assert ".gitignore" in note and "extra-report.txt" in note
    verify = next(e for e in events if e["type"] == "node_finished" and e["node"] == "verify")["payload"]["result"]
    assert verify["workspace"]["changed_files"] == [] and verify["output"]["status"] == "pass"
    assert tree_files(repo, "main") == ["allowed.txt", "checks/pass_check.py", "params.yaml", "src/app.py"]


def test_readonly_check_after_approval_cannot_change_approved_tree(tmp_path, repo, write_loop):
    """work → 人批准 → 只读 check：发布的树就是人批准时的候选树。"""
    loop = loop_of("approved", {"work": prog(GOOD), "approve": {"kind": "gate", "params": {
        "mode": "human", "reason": "merge_review", "prompt": "批准候选，再跑只读检查？"}}, "verify": script_check(IGNORE_AND_REPORT)},
                   [{"from": "work", "to": "approve"}, {"from": "approve", "to": "verify"}], boundary=STRICT)
    loop["publish"]["require_human"] = True
    paused = asyncio.run(run(write_loop(loop), opts(tmp_path, repo), clock=clock))
    assert paused.status == "paused", paused
    approved = [e for e in read_events(paused.run_dir) if e["type"] == "round_candidate"][-1]["payload"]["tree"]
    out = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "t", "pause_seq": paused.pause["seq"]}, clock=clock))
    assert out.status == "success", out
    assert git(repo, "rev-parse", "main^{tree}") == approved


# ---- publication F2：节点自行提交的越界内容不进目标祖先 ----

SELF_COMMIT = ("from pathlib import Path; import subprocess; Path('params.yaml').write_text('FORBIDDEN_SENTINEL'); "
               "Path('allowed.txt').write_text('GOOD'); subprocess.run(['git','add','-A'],check=True); "
               "subprocess.run(['git','commit','-qm','node self commit'],check=True); print('{}')")


def test_self_committed_forbidden_content_is_not_published_history(tmp_path, repo, write_loop):
    base = git(repo, "rev-parse", "main")
    loop = loop_of("selfcommit", {"work": prog(SELF_COMMIT), "approve": {"kind": "gate", "ends": "success", "params": {
        "mode": "human", "reason": "merge_review", "prompt": "发布回滚后的候选？"}}}, [{"from": "work", "to": "approve"}],
        boundary={"write_paths": ["."], "forbid_paths": ["params.yaml"], "on_violation": "revert", "network": False})
    loop["publish"]["require_human"] = True
    paused = asyncio.run(run(write_loop(loop), opts(tmp_path, repo), clock=clock))
    assert paused.status == "paused", paused
    ws = paused.run_dir / "workspace"
    bad = git(ws, "log", "--format=%H", "--grep=node self commit", "HEAD")
    assert bad and git(ws, "show", f"{bad}:params.yaml") == "FORBIDDEN_SENTINEL"
    out = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "t", "pause_seq": paused.pause["seq"]}, clock=clock))
    assert out.status == "success", out
    events = valid(read_events(out.run_dir))
    commit = next(e for e in events if e["type"] == "round_finished")["payload"]["commit"]
    assert git(repo, "rev-parse", "main") == commit and git(repo, "rev-parse", f"{commit}^@") == base
    assert git(repo, "log", "--format=%H", "--grep=node self commit", "main") == ""
    assert git(repo, "show", "main:params.yaml") == "a: 1" and git(repo, "show", "main:allowed.txt") == "GOOD"


# ---- publication F3：起跑预检与发布同一口径 ----

@pytest.mark.parametrize("cache", ["module.pyc", "pkg/__pycache__/module.cpython-312.pyc", ".pytest_cache/v/cache/nodeids"])
def test_untracked_cache_in_target_checkout_does_not_block_start(tmp_path, repo, write_loop, cache):
    path = repo / cache
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("cache")
    out = asyncio.run(run(write_loop(loop_of("cache", {"work": prog(GOOD)}, [])), opts(tmp_path, repo), clock=clock))
    assert out.status == "success", out
    assert git(repo, "show", "main:allowed.txt") == "GOOD" and path.is_file()


def test_tracked_cache_change_in_target_checkout_still_blocks_start(tmp_path, repo, write_loop):
    (repo / "tracked.pyc").write_text("old")
    git(repo, "add", "tracked.pyc")
    git(repo, "commit", "-q", "-m", "提交了 pyc")
    (repo / "tracked.pyc").write_text("new")
    out = asyncio.run(run(write_loop(loop_of("cache", {"work": prog(GOOD)}, [])), opts(tmp_path, repo), clock=clock))
    assert out.status == "invalid" and out.errors[0]["code"] == "PUBLISH_TARGET_DIRTY"
    assert "tracked.pyc" in out.errors[0]["message"] and not (tmp_path / "pl").exists()


# ---- publication F4：人工 stop 走终态清理 ----

def gated(name, rounds=1, publish=True):
    loop = loop_of(name, {"work": prog(GOOD), "approve": {"kind": "gate", "ends": "success", "params": {
        "mode": "human", "reason": "merge_review", "prompt": "发布吗"}}}, [{"from": "work", "to": "approve"}],
        iteration={"max_rounds": rounds})
    if publish:
        loop["publish"]["require_human"] = True
    else:
        del loop["publish"]
    return loop


def kept(run_dir):
    return {n: (Path(run_dir) / n).is_file() for n in ("events.jsonl", "loop.json", "origin.json")}


@pytest.mark.parametrize("via", ["resume", "record_answer"])
def test_human_stop_cleans_up(tmp_path, repo, write_loop, via):
    """暂停处人选 stop：定局后照样删工作树与本 run 的 pl/ 分支；日志、loop.json、origin.json 保留。
    record_answer：MCP/CLI --detach 的路径，回答先落盘，运行器不带回答接着跑。"""
    options = opts(tmp_path, repo, cleanup=True)
    paused = asyncio.run(run(write_loop(gated("stopper")), options, clock=clock))
    assert paused.status == "paused" and (paused.run_dir / "workspace").is_dir()
    answer = {"action": "stop", "by": "t", "pause_seq": paused.pause["seq"]}
    if via == "resume":
        out = asyncio.run(resume(paused.run_dir, answer, options=options, clock=clock))
    else:
        assert asyncio.run(record_answer(paused.run_dir, answer, options=options, clock=clock)) == (None, None)
        out = asyncio.run(resume(paused.run_dir, options=options, clock=clock))
    assert (out.status, out.stop_reason) == ("stopped", "human"), out
    assert not (paused.run_dir / "workspace").exists() and git(repo, "branch", "--list", "pl/*") == ""
    assert all(kept(paused.run_dir).values())


def test_stop_cleanup_keeps_unpublished_accepted_branch(tmp_path, repo, write_loop):
    """没配 publish：第 1 轮被批准接纳（提交只在 pl/ 分支上），第 2 轮人选 stop。工作树删，分支保留并提醒。"""
    options = opts(tmp_path, repo, cleanup=True)
    paused = asyncio.run(run(write_loop(gated("keeper", rounds=2, publish=False)), options, clock=clock))
    second = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "t", "pause_seq": paused.pause["seq"]},
                                options=options, clock=clock))
    assert second.status == "paused" and second.pause["round"] == 2, second
    out = asyncio.run(resume(paused.run_dir, {"action": "stop", "by": "t", "pause_seq": second.pause["seq"]},
                             options=options, clock=clock))
    assert out.status == "stopped" and "保留分支 pl/keeper/r1" in out.warning
    assert not (paused.run_dir / "workspace").exists() and git(repo, "show", "pl/keeper/r1:allowed.txt") == "GOOD"


def test_resume_finishes_cleanup_left_by_old_stop(tmp_path, repo, write_loop):
    """旧版本人选 stop 后没清（这里用 cleanup=False 造出同样的现场）：开了 cleanup 的 resume 原样返回终态并补清，
    日志一字不动；暂停中的运行照旧不清。"""
    paused = asyncio.run(run(write_loop(gated("leftover")), opts(tmp_path, repo), clock=clock))
    stopped = asyncio.run(resume(paused.run_dir, {"action": "stop", "by": "t", "pause_seq": paused.pause["seq"]}, clock=clock))
    assert stopped.status == "stopped" and (paused.run_dir / "workspace").is_dir()
    log = (paused.run_dir / "events.jsonl").read_bytes()
    out = asyncio.run(resume(paused.run_dir, options=opts(tmp_path, repo, cleanup=True), clock=clock))
    assert (out.status, out.stop_reason) == ("stopped", "human")
    assert not (paused.run_dir / "workspace").exists() and git(repo, "branch", "--list", "pl/*") == ""
    assert (paused.run_dir / "events.jsonl").read_bytes() == log and all(kept(paused.run_dir).values())


# ---- R-01 补（第 1 线独立审计 P1）：按实际恢复点算哪些支路成果要保留 ----
# 恢复点 = 被作废尝试里最早开始的碰树尝试（这里是 c_work 第 1 次）的 tree_before。b_side 在它之前写完，成果已在恢复点里，
# 不能再拿来挡撤回；在它之后写完、又不被作废的支路才要按路径保护，同一路径两边都改过就明确失败。

SIDE = {"params": "open('params.yaml','w').write('SIDE_VALID'); print('{}')",
        "new": "open('new.txt','w').write('SIDE_VALID'); print('{}')",
        "drop": "import os; os.remove('src/app.py'); print('{}')",
        "other": "open('side.txt','w').write('SIDE_VALID'); print('{}')"}

# 名字 → (b_side 做什么, 被否的 c_work 第 1 次做什么, 期望每个路径发布后的内容；None 表示不存在)
OVERLAP = {
    "modify": ("params", lambda cwd: (cwd / "params.yaml").write_text("REJECTED"), {"params.yaml": "SIDE_VALID"}),
    "create": ("new", lambda cwd: (cwd / "new.txt").write_text("REJECTED"), {"new.txt": "SIDE_VALID"}),
    "delete": ("params", lambda cwd: (cwd / "params.yaml").unlink(), {"params.yaml": "SIDE_VALID"}),
    "recreate": ("drop", lambda cwd: (cwd / "src" / "app.py").write_text("REJECTED"), {"src/app.py": None}),
}


def content(repo, ref, path):
    """ref（提交或树）里 path 的内容（git 输出去掉末尾换行）；不存在返回 None。"""
    return git(repo, "show", f"{ref}:{path}") if path in tree_files(repo, ref) else None


def overlap_run(tmp_path, repo, write_loop, monkeypatch, *, retry, side, rejected, after=False):
    """a_start（自动 gate）→ c_work（agent）→ d_judge（retry.from=retry；retry=infra 时 c_work 第 1 次后端失败原地重跑）。
    after=False：b_side 是 c_work 的上游，在恢复点之前写完；after=True：支路叫 e_side，挂在独立的 x_gate 后，与 c_work
    同一波、按（存盘后按名字排序的）定义顺序排在它后面，默认单写者下等 c_work 第 1 次结束才跑（恢复点之后），再交给 d_judge。
    seen 记每次 c_work 开跑时的工作区。"""
    seen = []
    async def work(n, cwd):
        seen.append({p: (cwd / p).read_text() if (cwd / p).is_file() else None
                     for p in ("params.yaml", "new.txt", "src/app.py", "side.txt", "accepted.txt")})
        if n == 1:
            rejected(cwd)
            if retry == "infra":
                raise RuntimeFailure("backend_error", "假后端第 1 次失败")
        else:
            (cwd / "accepted.txt").write_text("GOOD\n")
    backends(monkeypatch, work=work, judge=lambda name, n, cwd: asyncio.sleep(0, "block" if retry != "infra" and n == 1 else "pass"))
    target = "c_work" if retry == "infra" else retry
    nodes = {"a_start": {"kind": "gate", "params": {"mode": "all_pass"}}}
    edges = [{"from": "a_start", "to": "c_work"}, {"from": "c_work", "to": "d_judge"}]
    name = "e_side" if after else "b_side"
    if after:
        nodes |= {"x_gate": {"kind": "gate", "params": {"mode": "all_pass"}}, "c_work": agent(), name: prog(SIDE[side])}
        edges += [{"from": "x_gate", "to": name}, {"from": name, "to": "d_judge"}]
    else:
        nodes |= {"b_side": prog(SIDE[side]), "c_work": agent()}
        edges.append({"from": "b_side", "to": "c_work"})
    nodes["d_judge"] = judge("d_judge", retry={"from": target, "max": 1})
    out = asyncio.run(run(write_loop(loop_of("overlap", nodes, edges)), opts(tmp_path, repo), clock=clock))
    events = valid(read_events(out.run_dir))
    side_done = next(e["seq"] for e in events if e["type"] == "node_finished" and e["node"] == name)
    restore_point = started(events, "c_work", 1)["seq"]
    assert (side_done > restore_point) == after
    return out, events, seen


@pytest.mark.parametrize("retry", ["a_start", "c_work"], ids=["gate-target", "writer-target"])
def test_review_counterexample_gate_retry_restores_side_value(tmp_path, repo, write_loop, monkeypatch, retry):
    """独立审计原反例（/private/tmp/pulseloop-review1-l_jn09su/runfix/tests/services/test_review_retry_overlap.py）：
    b_side 写 params.yaml=SIDE_VALID，c_work 第 1 次覆盖成 REJECTED 被否；第 2 次不碰它。修前 gate 目标发布 REJECTED。"""
    out, events, seen = overlap_run(tmp_path, repo, write_loop, monkeypatch, retry=retry, side="params",
                                    rejected=OVERLAP["modify"][1])
    assert out.status == "success", out
    assert seen[0]["params.yaml"] == "SIDE_VALID" and seen[1]["params.yaml"] == "SIDE_VALID"
    candidate = [e for e in events if e["type"] == "round_candidate"][-1]["payload"]["tree"]
    assert content(repo, candidate, "params.yaml") == content(repo, "main", "params.yaml") == "SIDE_VALID"


@pytest.mark.parametrize("retry", ["a_start", "c_work"], ids=["gate-target", "writer-target"])
@pytest.mark.parametrize("case", list(OVERLAP))
def test_side_write_before_restore_point_does_not_shield_rejected_overwrite(tmp_path, repo, write_loop, monkeypatch,
                                                                            case, retry):
    """恢复点之前写完的支路成果在恢复树里：同一路径被否的修改/新建/删除/重建都撤回成支路的版本；
    第 2 次尝试看到的、候选树里的、发布出去的都一样。gate 目标与写者自己作目标结果相同。"""
    side, rejected, expected = OVERLAP[case]
    out, events, seen = overlap_run(tmp_path, repo, write_loop, monkeypatch, retry=retry, side=side, rejected=rejected)
    assert out.status == "success", out
    retry_ev = next(e for e in events if e["type"] == "retry_scheduled")
    assert retry_ev["payload"]["restored_tree"] == started(events, "c_work", 1)["payload"]["tree_before"]
    candidate = [e for e in events if e["type"] == "round_candidate"][-1]["payload"]["tree"]
    for path, value in expected.items():
        assert seen[1][path] == value, (path, seen)
        assert content(repo, candidate, path) == value and content(repo, "main", path) == value
    assert content(repo, "main", "accepted.txt") == "GOOD"


def test_infra_retry_restores_same_path_to_side_value(tmp_path, repo, write_loop, monkeypatch):
    """同一形状换成基础设施原地重跑：c_work 第 1 次写了 REJECTED 后后端失败，原地重跑前同样回到含 SIDE_VALID 的起点。"""
    out, events, seen = overlap_run(tmp_path, repo, write_loop, monkeypatch, retry="infra", side="params",
                                    rejected=OVERLAP["modify"][1])
    assert out.status == "success", out
    retry_ev = next(e for e in events if e["type"] == "retry_scheduled")
    assert (retry_ev["node"], retry_ev["payload"]["trigger"]) == ("c_work", "c_work")
    assert seen[1]["params.yaml"] == "SIDE_VALID" and content(repo, "main", "params.yaml") == "SIDE_VALID"


@pytest.mark.parametrize("retry", ["a_start", "c_work"], ids=["gate-target", "writer-target"])
def test_side_write_after_restore_point_on_other_path_is_kept(tmp_path, repo, write_loop, monkeypatch, retry):
    """恢复点之后写完、不被作废的支路改的是别的文件：只撤回被否尝试的文件，支路成果保留。"""
    out, events, seen = overlap_run(tmp_path, repo, write_loop, monkeypatch, retry=retry, side="other",
                                    rejected=OVERLAP["modify"][1], after=True)
    assert out.status == "success", out
    assert seen[1]["side.txt"] == "SIDE_VALID" and seen[1]["params.yaml"] == "a: 1\n"
    candidate = [e for e in events if e["type"] == "round_candidate"][-1]["payload"]["tree"]
    for ref in (candidate, "main"):
        assert content(repo, ref, "side.txt") == "SIDE_VALID" and content(repo, ref, "params.yaml") == "a: 1"
    assert [e["node"] for e in events if e["type"] == "node_started"].count("e_side") == 1


@pytest.mark.parametrize("retry", ["a_start", "c_work"], ids=["gate-target", "writer-target"])
def test_same_path_overwritten_after_restore_point_fails_explicitly(tmp_path, repo, write_loop, monkeypatch, retry):
    """被否的 c_work 写 REJECTED 之后，不被作废的 e_side 又改了同一个文件：分不清哪个版本可信，明确失败——
    不撤回、不重跑、不发布，原因点名文件与支路。"""
    base = git(repo, "rev-parse", "main")
    out, events, seen = overlap_run(tmp_path, repo, write_loop, monkeypatch, retry=retry, side="params",
                                    rejected=OVERLAP["modify"][1], after=True)
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), out
    assert "params.yaml（e_side 也改过）" in out.reason
    assert len(seen) == 1 and not any(e["type"] in ("retry_scheduled", "published") for e in events)
    assert git(repo, "rev-parse", "main") == base and content(repo, "main", "params.yaml") == "a: 1"


# ---- F4 补（第 1 线独立审计 P2）：record_answer（MCP resume、CLI --detach 的接收点）走同一个终态出口 ----

def stopped_leftover(tmp_path, repo, write_loop, name="leftover", **gated_kw):
    """旧版人选 stop 后没清的现场（cleanup=False 造出）：已定局，工作树与 pl/ 分支还在。"""
    paused = asyncio.run(run(write_loop(gated(name, **gated_kw), name=f"{name}.json"), opts(tmp_path, repo), clock=clock))
    stopped = asyncio.run(resume(paused.run_dir, {"action": "stop", "by": "t", "pause_seq": paused.pause["seq"]}, clock=clock))
    assert stopped.status == "stopped" and (paused.run_dir / "workspace").is_dir()
    return paused.run_dir, paused.pause["seq"]


def snapshot(repo, d):
    return {"log": (d / "events.jsonl").read_bytes(), "loop": (d / "loop.json").read_bytes(),
            "origin": (d / "origin.json").read_bytes(), "main": git(repo, "rev-parse", "main")}


def test_record_answer_on_finished_run_settles_like_resume(tmp_path, repo, write_loop):
    """定局的运行经 record_answer（不起运行器）同样补清工作树与 pl/ 分支；不写事件、不动发布目标、不改终态。
    再来一次是幂等的：没有可清的，结果与提醒都一样（无）。"""
    d, _ = stopped_leftover(tmp_path, repo, write_loop)
    before = snapshot(repo, d)
    for _ in range(2):
        out, passed = asyncio.run(record_answer(d, None, options=opts(tmp_path, repo, cleanup=True), clock=clock))
        assert passed is None and (out.status, out.stop_reason, out.warning) == ("stopped", "human", None), out
        assert not (d / "workspace").exists() and git(repo, "branch", "--list", "pl/*") == ""
        assert snapshot(repo, d) == before


def test_record_answer_on_finished_run_validates_before_cleanup(tmp_path, repo, write_loop):
    """纯输入校验在副作用之前：过期的 pause_seq、坏键、定局后再带的回答（RUN_FINISHED，2026-10-29 审计 C18）都按原码拒绝，
    工作树一点不动、不写日志；不带回答才做终态收尾。"""
    d, seq = stopped_leftover(tmp_path, repo, write_loop)
    before = snapshot(repo, d)
    options = opts(tmp_path, repo, cleanup=True)
    for bad, code in (({"action": "approve", "by": "t", "pause_seq": seq}, "STALE_ANSWER"),
                      ({"action": "approve", "by": "t", "bogus": 1}, "BAD_ANSWER"),
                      ({"action": "approve", "by": "t"}, "RUN_FINISHED")):
        out, passed = asyncio.run(record_answer(d, bad, options=options, clock=clock))
        assert out.status == "invalid" and out.errors[0]["code"] == code and passed is None
        assert (d / "workspace").is_dir() and snapshot(repo, d) == before
    out, _ = asyncio.run(record_answer(d, None, options=options, clock=clock))
    assert out.status == "stopped" and not (d / "workspace").exists() and snapshot(repo, d) == before


def test_record_answer_does_not_clean_paused_or_interrupted(tmp_path, repo, write_loop):
    """暂停中、中断（进程死在节点里，没定局）都可恢复：record_answer 不清。"""
    options = opts(tmp_path, repo, cleanup=True)
    paused = asyncio.run(run(write_loop(gated("paused")), opts(tmp_path, repo), clock=clock))
    out, _ = asyncio.run(record_answer(paused.run_dir, None, options=options, clock=clock))
    assert out.status == "paused" and (paused.run_dir / "workspace").is_dir()
    loop = gated("crashed")
    loop["nodes"]["work"] = prog("import time; time.sleep(30); print('{}')")
    with pytest.raises(Crash):
        asyncio.run(run(write_loop(loop, name="crashed.json"), RunOptions(repo=repo, run_root=tmp_path / "pl2", run_id="r1"),
                        clock=clock, hooks=crash_after("node_started", "work")))
    d = tmp_path / "pl2/runs/crashed/r1"
    assert asyncio.run(record_answer(d, None, options=options, clock=clock)) == (None, None)
    assert (d / "workspace").is_dir()


def test_record_answer_keeps_unpublished_branch_and_retries_failed_cleanup(tmp_path, repo, write_loop, monkeypatch):
    """没配 publish 的运行接纳过一轮再停：工作树清掉、成果分支保留并提醒，之后的终态恢复不再重复这句提醒。
    分支删不掉时 warning 写明原因，下次终态恢复补删成功。"""
    options = opts(tmp_path, repo, cleanup=True)
    paused = asyncio.run(run(write_loop(gated("keeper", rounds=2, publish=False)), opts(tmp_path, repo), clock=clock))
    second = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "t", "pause_seq": paused.pause["seq"]}, clock=clock))
    asyncio.run(resume(paused.run_dir, {"action": "stop", "by": "t", "pause_seq": second.pause["seq"]}, clock=clock))
    out, _ = asyncio.run(record_answer(paused.run_dir, None, options=options, clock=clock))
    assert out.status == "stopped" and "保留分支 pl/keeper/r1" in out.warning and not (paused.run_dir / "workspace").exists()
    again, _ = asyncio.run(record_answer(paused.run_dir, None, options=options, clock=clock))
    assert again.warning is None and git(repo, "show", "pl/keeper/r1:allowed.txt") == "GOOD"

    d, _ = stopped_leftover(tmp_path / "x", repo, write_loop, name="stuck")
    real = workspace.git
    async def flaky(path, *args, **kw):
        if args[:2] == ("update-ref", "-d"):
            raise workspace.RuntimeFailure("provider_error", "ref 被锁住")
        return await real(path, *args, **kw)
    monkeypatch.setattr(workspace, "git", flaky)
    out, _ = asyncio.run(record_answer(d, None, options=opts(tmp_path / "x", repo, cleanup=True), clock=clock))
    assert "分支 pl/stuck/r1 没删掉" in out.warning and "ref 被锁住" in out.warning
    assert not (d / "workspace").exists() and git(repo, "branch", "--list", "pl/stuck/*") != ""
    monkeypatch.setattr(workspace, "git", real)
    out, _ = asyncio.run(record_answer(d, None, options=opts(tmp_path / "x", repo, cleanup=True), clock=clock))
    assert out.warning is None and git(repo, "branch", "--list", "pl/stuck/*") == ""

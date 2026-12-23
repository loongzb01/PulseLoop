"""第七轮 I 线回归，使用临时 Git 仓库、合成故障与假后端。"""
import asyncio
import errno
import importlib
import json
import os
import re
from pathlib import Path

import pytest

from pulseloop.kernel import store
from pulseloop.runtime import workspace
from pulseloop.services import detach, executor_run, progress, run as run_mod
from pulseloop.services.replay import replay
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import git, read_events
from tests.services.test_gc_services import by_path, collect, home, make_run, make_session  # noqa: F401
from tests.services.test_resume_fix6 import (
    Crash, GATE, PUBLISH, boundary_gate_loop, crash_at, gate_publish_run, loop_of, opts, prog,
)
from tests.services.test_retry_continue import Fakes, loop as retry_loop
from tests.services.test_run_publish_fix import HIDE

gc_mod = importlib.import_module("pulseloop.services.gc")
demo_mod = importlib.import_module("pulseloop.services.demo")
ANSWER = {"action": "revert_files", "by": "测试"}

pytestmark = pytest.mark.integration


def test_b01_gc_keeps_drift_draft_then_cleans_clean_tree(tmp_path, repo, write_loop, home):
    paused, options = gate_publish_run(tmp_path, repo, write_loop)
    ws = paused.run_dir / "workspace"
    draft = ws / "handwritten.txt"
    draft.write_bytes(b"my draft\n")
    out = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "测试"}, options=options))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    for apply in (False, True):
        item = by_path(collect(repo, run_root=options.run_root, apply=apply))[str(ws)]
        assert item["action"] == "keep" and "漂移" in item["reason"], item
        assert draft.read_bytes() == b"my draft\n"
    draft.unlink()
    item = by_path(collect(repo, run_root=options.run_root, apply=True))[str(ws)]
    assert item["action"] == "deleted" and not ws.exists()


def test_b01_gc_keeps_drift_tree_on_status_error(tmp_path, repo, write_loop, home, monkeypatch):
    paused, options = gate_publish_run(tmp_path, repo, write_loop)
    ws = paused.run_dir / "workspace"
    draft = ws / "handwritten.txt"
    draft.write_text("draft")
    out = asyncio.run(resume(paused.run_dir, options=options))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    draft.unlink()
    real = workspace.git

    async def broken(path, *args, **kw):
        if Path(path) == ws and args[0] == "status":
            raise OSError(errno.EIO, "status I/O error")
        return await real(path, *args, **kw)

    monkeypatch.setattr(workspace, "git", broken)
    item = by_path(collect(repo, run_root=options.run_root, apply=True))[str(ws)]
    assert item["action"] == "keep" and "status I/O error" in item["reason"] and ws.exists(), item


@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_b02_drift_after_answer_preserves_path_type_and_content(tmp_path, repo, write_loop, kind):
    options = opts(tmp_path, repo, cleanup=True)
    paused = asyncio.run(run(write_loop(boundary_gate_loop()), options))
    with pytest.raises(Crash):
        asyncio.run(resume(paused.run_dir, ANSWER, options=options, hooks=crash_at("human_action")))
    path = paused.run_dir / "workspace" / "done.txt"
    path.unlink()
    if kind == "file":
        path.write_bytes(b"user draft\x00\n")
    else:
        path.symlink_to("src/app.py")
    before = (path.lstat().st_mode, os.readlink(path) if path.is_symlink() else path.read_bytes())
    out = asyncio.run(resume(paused.run_dir, options=options))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    assert path.exists() or path.is_symlink(), "漂移结案删除了用户路径"
    assert (path.lstat().st_mode, os.readlink(path) if path.is_symlink() else path.read_bytes()) == before
    events = read_events(paused.run_dir)
    assert [e["type"] for e in events[-4:]] == ["boundary_resolved", "resumed", "round_finished", "run_finished"]
    assert events[-4]["payload"].get("reverted", []) == []


@pytest.mark.parametrize("unpublished", [True, False])
def test_b03_first_round_preserves_same_name_from_another_root(tmp_path, repo, write_loop, home, unpublished):
    options = opts(tmp_path, repo, cleanup=True)
    path = write_loop(loop_of({"work": prog("from pathlib import Path; Path('kept.txt').write_text('first'); print('{}')")},
                              boundary={"write_paths": ["."]}))
    first = asyncio.run(run(path, options))
    assert first.status == "success", first
    ref = "refs/heads/pl/rp/r1"
    if not unpublished:
        # 模拟另一运行的成果已进入发布目标，cleanup 同样无权删除这根引用。
        git(repo, "merge", "--ff-only", ref)
    tip = git(repo, "rev-parse", ref)
    second = opts(tmp_path / "second", repo, cleanup=True)
    out = asyncio.run(run(path, second))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), out
    assert "已被占用" in out.reason and ref.removeprefix("refs/heads/") in out.reason
    assert git(repo, "rev-parse", ref) == tip
    assert not any(e["type"] == "round_started" for e in read_events(out.run_dir))
    item = by_path(collect(repo, run_root=second.run_root, apply=True))[ref.removeprefix("refs/heads/")]
    assert item["action"] == "keep" and git(repo, "rev-parse", ref) == tip


def test_b03_checked_out_first_branch_can_resume_before_round_log(tmp_path, repo, write_loop, monkeypatch):
    options = opts(tmp_path, repo, cleanup=True)
    emit = run_mod.Runner.emit

    async def crash_before_round(self, ev):
        if ev["type"] == "round_started":
            raise Crash()
        return await emit(self, ev)

    with monkeypatch.context() as m:
        m.setattr(run_mod.Runner, "emit", crash_before_round)
        with pytest.raises(Crash):
            asyncio.run(run(write_loop(loop_of({"ask": GATE})), options))
    d = options.run_root / "runs" / "rp" / "r1"
    assert git(d / "workspace", "branch", "--show-current") == "pl/rp/r1"
    out = asyncio.run(resume(d, options=options))
    assert out.status == "paused", out
    assert sum(e["type"] == "round_started" for e in read_events(d)) == 1


@pytest.mark.parametrize("complete", [True, False], ids=["b05-full-before-resolution", "b06-partial-after-resolution"])
def test_b05_b06_revert_recovery_requires_complete_plan(tmp_path, repo, write_loop, monkeypatch, complete):
    loop = boundary_gate_loop()
    loop["nodes"]["work"] = prog("from pathlib import Path; Path('a').write_text('A'); Path('b').write_text('B'); print('{}')")
    options = opts(tmp_path, repo, cleanup=True)
    paused = asyncio.run(run(write_loop(loop), options))
    ws = paused.run_dir / "workspace"
    revert = run_mod.Runner.revert
    if complete:
        async def crash_after_revert(self, paths, tree):
            result = await revert(self, paths, tree)
            if set(paths) == {"a", "b"}:
                raise Crash()
            return result

        with monkeypatch.context() as m:
            m.setattr(run_mod.Runner, "revert", crash_after_revert)
            with pytest.raises(Crash):
                asyncio.run(resume(paused.run_dir, ANSWER, options=options))
        assert not (ws / "a").exists() and not (ws / "b").exists()
        assert read_events(paused.run_dir)[-1]["type"] == "human_action"
    else:
        with pytest.raises(Crash):
            asyncio.run(resume(paused.run_dir, ANSWER, options=options, hooks=crash_at("boundary_resolved")))
        (ws / "b").write_text("B")
        assert not (ws / "a").exists() and (ws / "b").read_text() == "B"
    out = asyncio.run(resume(paused.run_dir, options=options))
    events = read_events(paused.run_dir)
    closed = [e for e in events if e["type"] == "boundary_resolved"]
    assert len(closed) == 1 and set(closed[0]["payload"]["reverted"]) == {"a", "b"}
    if complete:
        assert out.status == "paused" and out.pause["node"] == "gate", out
        assert not (ws / "a").exists() and not (ws / "b").exists()
        end = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "测试"}, options=options))
        assert end.status == "success", end
    else:
        assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), out
        assert not (ws / "a").exists() and (ws / "b").read_text() == "B"


def test_f01_twenty_one_retries_send_the_same_history_as_the_log(tmp_path, repo, write_loop, monkeypatch):
    reasons = [f"why-{i:02}" for i in range(1, 22)]
    fake = Fakes(monkeypatch, [[r] for r in reasons] + ["pass"])
    loop = retry_loop(mode=None)
    loop["nodes"]["judge"]["retry"]["max"] = 21
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.status == "success", out
    notes = [e["payload"]["note"] for e in read_events(out.run_dir) if e["type"] == "retry_scheduled"]
    assert len(notes) == 21 and len(fake.calls) == 22
    for n, note in enumerate(notes, 1):
        kept = min(20, n)
        assert re.findall(r"why-\d\d", note) == reasons[n-kept:n], (n, note)
        assert sum(line.startswith("第 ") for line in note.splitlines()) == kept
        assert re.findall(r"更早 (\d+) 条略", note) == ([str(n-kept)] if n > kept else [])
        assert note in fake.calls[n]["task"]


def test_b15_gc_lock_eio_keeps_related_items_and_continues(repo, home, monkeypatch):
    busy = make_run(repo, "busy")
    separate = make_run(repo, "separate")
    branch = "pl/change/busy"
    ws = busy / "workspace"
    git(repo, "worktree", "add", "-b", branch, str(ws), "main")
    old_session = make_session(home, "unknown-reference", separate)
    lock = busy / ".lock"
    original = gc_mod.fcntl.flock

    def flaky(fd, op):
        if os.fstat(fd).st_ino == lock.stat().st_ino:
            raise OSError(errno.EIO, "injected lock error")
        return original(fd, op)

    monkeypatch.setattr(gc_mod.fcntl, "flock", flaky)
    items = by_path(collect(repo, keep=0, apply=True))
    for key in (str(busy / "nodes"), str(ws), branch):
        assert items[key]["action"] == "keep" and "无法确认锁状态" in items[key]["reason"], items[key]
    assert items[str(old_session)]["action"] == "keep" and old_session.exists()
    assert not (separate / "nodes" / "r1").exists()


def test_e14_e08_replay_validates_one_snapshot_and_projects_once(tmp_path, repo, write_loop, monkeypatch):
    paused = asyncio.run(run(write_loop(loop_of({"ask": GATE})), opts(tmp_path, repo)))
    d = paused.run_dir
    path = d / "events.jsonl"
    original = Path.read_bytes
    prefix = original(path)
    old = prefix.splitlines(keepends=True)[0]
    path.write_bytes(old)
    calls, projections = [], []
    real_projection = demo_mod.to_plain

    def moved(self):
        data = original(self)
        if self == path:
            calls.append(len(data))
            if len(calls) == 1:
                replace = d / "replacement"
                replace.write_bytes(prefix + b'{"torn":')
                os.replace(replace, path)
        return data

    def projected(state):
        projections.append(state.last_seq)
        return real_projection(state)

    monkeypatch.setattr(Path, "read_bytes", moved)
    monkeypatch.setattr(demo_mod, "to_plain", projected)
    result = asyncio.run(replay(d))
    assert (result.status, result.data["events"], calls, projections) == ("running", 1, [len(old)], [1])
    result = asyncio.run(replay(d))
    assert result.status == "invalid" and result.errors[0]["code"] == "RUN_DIR_CORRUPT"
    path.write_bytes(prefix)
    result = asyncio.run(demo_mod.demo(path, speed=0))
    assert result.pause == result.data["state"]["pause"]
    result.pause["options"].clear()
    assert result.data["state"]["pause"]["options"]


@pytest.mark.parametrize("wait,grace", [(0.010, 0.0), (0.015, 0.020)])
def test_b16_e12_until_stop_sleeps_only_to_active_deadline(tmp_path, monkeypatch, wait, grace):
    sleeps = []

    async def exercise():
        clock = asyncio.get_running_loop()
        real_sleep = asyncio.sleep
        monkeypatch.setattr(detach, "dir_locked", lambda _: True)

        async def sleep(seconds):
            sleeps.append(seconds)
            await real_sleep(seconds)

        monkeypatch.setattr(detach.asyncio, "sleep", sleep)
        start = clock.time()
        result = await detach.until_stop(tmp_path, 0, wait, first_event=grace, handover=0)
        assert not result["exited"] and result["progress"] is None
        assert clock.time() - start >= wait + grace

    asyncio.run(exercise())
    assert sleeps and max(sleeps) <= wait + grace


def test_b09_b10_e07_gc_indexes_owner_candidates_after_one_log_read(repo, home, monkeypatch):
    paths = [make_run(repo, f"run{i}") for i in range(4)]
    for r in paths:
        git(repo, "branch", f"pl/change/{r.name}")
    git(repo, "branch", "pl/unowned/new")
    base_read, log_refs = store._read_events, gc_mod._log_refs
    reads, queries = [], []

    def count_read(path):
        reads.append(path)
        return base_read(path)

    class Refs(set):
        def __contains__(self, value):
            queries.append(value)
            return super().__contains__(value)

    monkeypatch.setattr(store, "_read_events", count_read)
    monkeypatch.setattr(gc_mod, "_log_refs", lambda r: Refs(log_refs(r)))
    items = by_path(collect(repo))
    assert [items[f"pl/change/{r.name}"]["action"] for r in paths] == ["delete"] * 4
    assert items["pl/unowned/new"]["action"] == "keep"
    assert (len(reads), len(queries)) == (len(paths), 0)
    assert sorted(reads) == sorted(r / "events.jsonl" for r in paths)


def test_e11_picker_folds_once_per_list_and_refreshes_after_writes(monkeypatch):
    X = executor_run.X
    folds, times = [], []
    fold, select = X.fold, X.select

    def counted(entries):
        folds.append(list(entries))
        return fold(entries)

    def timed(candidates, config, state, now, *args):
        times.append(now)
        return select(candidates, config, state, now, *args)

    clock = iter(f"2026-12-01T12:00:{sec:02}Z" for sec in range(24))
    picker = executor_run.Picker({"subscriptions": {}, "pools": {}}, ledger=[], clock=lambda: next(clock),
                                 probe_backend=lambda _: object())
    monkeypatch.setattr(X, "fold", counted)
    monkeypatch.setattr(X, "select", timed)
    candidates = [{"backend": "fake", "model": f"model{i}"} for i in range(8)]

    async def exercise():
        await picker.choose(candidates, read_only=False)
        await picker.record({"kind": "reset", "subscription": "x", "at": "2026-12-01T12:00:00Z"})
        await picker.choose(candidates, read_only=False)

    asyncio.run(exercise())
    assert [len(entries) for entries in folds] == [0, 1]
    assert len(times) > 2 and times == sorted(set(times))


def test_e06_publish_reuses_preflight_and_skips_parent_query(tmp_path, repo, write_loop, monkeypatch):
    calls = []
    real = workspace.git

    async def counted(path, *args, **kw):
        calls.append((Path(path), args))
        return await real(path, *args, **kw)

    monkeypatch.setattr(workspace, "git", counted)
    spec = loop_of({"work": prog("from pathlib import Path; Path('done').write_text('ok'); print('{}')")}, publish=PUBLISH,
                   boundary={"write_paths": ["."]})
    base = git(repo, "rev-parse", "HEAD")
    out = asyncio.run(run(write_loop(spec), opts(tmp_path, repo)))
    assert out.status == "success", out
    started = [args for path, args in calls[:next(i for i, (_, args) in enumerate(calls) if args[:2] == ("var", "GIT_AUTHOR_IDENT"))]]
    assert sum(args[0] == "ls-tree" for args in started) == 2, started
    assert ("branch", "--show-current") not in started and ("merge-base", "--is-ancestor", base, base) not in started
    ended = [args for _, args in calls]
    assert not any(args[:3] == ("show", "-s", "--format=%P") for args in ended)
    assert any(args[0] == "update-ref" and args[1] == "refs/heads/main" for args in ended)


def test_e02_follower_seeks_past_historical_line_slots(tmp_path, repo, write_loop):
    out = asyncio.run(run(write_loop(loop_of({"ask": GATE})), opts(tmp_path, repo)))
    follower = progress.Follower(out.run_dir)
    follower.poll()

    class IndexedOnly(list):
        def __iter__(self):
            raise AssertionError("full iteration over cached line slots")

    follower._lines = IndexedOnly(follower._lines)
    for since in (out.seq, 0, out.seq + 1):
        assert follower.poll(since) == progress.progress(out.run_dir, since)


def test_b01_gc_apply_does_not_force_remove_a_draft_written_after_scan(tmp_path, repo, write_loop, home, monkeypatch):
    paused, options = gate_publish_run(tmp_path, repo, write_loop)
    ws = paused.run_dir / "workspace"
    draft = ws / "late.txt"
    draft.write_text("first draft")
    out = asyncio.run(resume(paused.run_dir, options=options))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    draft.unlink()
    real = workspace.git

    async def late_edit(path, *args, **kw):
        if ("worktree", "remove") == args[2:4] and args[-1] == str(ws):
            draft.write_text("late draft")
        return await real(path, *args, **kw)

    monkeypatch.setattr(workspace, "git", late_edit)
    item = by_path(collect(repo, run_root=options.run_root, apply=True))[str(ws)]
    assert item["action"] == "keep" and draft.read_text() == "late draft"


def test_b03_ref_created_after_preflight_is_not_overwritten(tmp_path, repo, write_loop, monkeypatch):
    options = opts(tmp_path, repo, cleanup=True)
    name = "pl/rp/r1"
    old = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "--allow-empty", "-qm", "first owned result")
    real = workspace.git

    async def concurrent_create(path, *args, **kw):
        if args[:2] == ("switch", "-q") and args[2] in ("-c", "-C") and args[3] == name:
            git(repo, "branch", name, old)
        return await real(path, *args, **kw)

    monkeypatch.setattr(workspace, "git", concurrent_create)
    out = asyncio.run(run(write_loop(loop_of({"ask": GATE})), options))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), out
    assert "已被占用" in out.reason and git(repo, "rev-parse", name) == old


def test_b03_continuation_checks_logged_tip_before_switching(tmp_path, repo, write_loop):
    options = opts(tmp_path, repo, cleanup=True)
    loop = loop_of({"ask": GATE}, iteration={"max_rounds": 2, "review_every": 1})
    paused = asyncio.run(run(write_loop(loop), options))
    between = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "测试"}, options=options))
    assert between.status == "paused" and between.pause["reason"] == "plan_review", between
    ws = paused.run_dir / "workspace"
    git(ws, "commit", "--allow-empty", "-qm", "external branch change")
    tip = git(ws, "rev-parse", "HEAD")
    out = asyncio.run(resume(paused.run_dir, {"action": "continue", "by": "测试"}, options=options))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), out
    assert "日志不符" in out.reason and git(repo, "rev-parse", "pl/rp/r1") == tip
    assert sum(e["type"] == "round_started" for e in read_events(paused.run_dir)) == 1



def test_e06_rechecks_disk_gitmodules_when_target_and_seed_match(tmp_path, repo, write_loop, monkeypatch):
    exclude = repo / ".git" / "info" / "exclude"
    with exclude.open("a") as f:
        f.write("\n.gitmodules\n")
    real = workspace.git

    async def add_manifest_after_seed_check(path, *args, **kw):
        if args[-1] == "refs/heads/main^{commit}":
            (repo / ".gitmodules").write_text("")
        return await real(path, *args, **kw)

    monkeypatch.setattr(workspace, "git", add_manifest_after_seed_check)
    out = asyncio.run(run(write_loop(loop_of({"ask": GATE}, publish=PUBLISH)), opts(tmp_path, repo)))
    assert out.status == "invalid" and out.errors[0]["code"] == "BAD_REPO", out


@pytest.mark.parametrize("cut", ["boundary_violation", "round_finished"])
def test_b02_repeated_interruption_during_drift_settlement_keeps_files(tmp_path, repo, write_loop, cut):
    options = opts(tmp_path, repo, cleanup=True)
    paused = asyncio.run(run(write_loop(boundary_gate_loop()), options))
    with pytest.raises(Crash):
        asyncio.run(resume(paused.run_dir, ANSWER, options=options, hooks=crash_at("human_action")))
    draft = paused.run_dir / "workspace" / "done.txt"
    draft.write_bytes(b"outside edits\x00")
    with pytest.raises(Crash):
        asyncio.run(resume(paused.run_dir, options=options, hooks=crash_at(cut, paused.seq)))
    out = asyncio.run(resume(paused.run_dir, options=options))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), out
    assert draft.read_bytes() == b"outside edits\x00"
    events = read_events(paused.run_dir)
    assert sum(e["type"] == "run_finished" for e in events) == 1
    assert sum(e["type"] == "round_finished" for e in events) == 1


@pytest.mark.parametrize("name,kind", [
    ("plain.pyc", "cache"),
    ("pkg/__pycache__/m.pyc", "cache"),
    (".pytest_cache/v/cache/nodeids", "cache"),
    ("plain.pyc", "tracked"),
    ("plain.pyc", "staged"),
    ("pkg/__pycache__/draft.txt", "draft"),
    ("pkg/__pycache__/m.pyc", "symlink"),
])
def test_i2_b01_gc_r38_keeps_only_non_disposable_changes(tmp_path, repo, write_loop, home, name, kind):
    if kind == "tracked":
        (repo / name).write_text("original")
        git(repo, "add", name)
        git(repo, "commit", "-qm", "track a cache file")
    paused, options = gate_publish_run(tmp_path, repo, write_loop)
    ws = paused.run_dir / "workspace"
    marker = ws / "drift"
    marker.write_text("draft")
    assert asyncio.run(resume(paused.run_dir, options=options)).stop_reason == "unrecoverable"
    marker.unlink()
    change = ws / name
    change.parent.mkdir(parents=True, exist_ok=True)
    if kind == "symlink":
        change.symlink_to("missing")
    else:
        change.write_text("modified")
    if kind == "staged":
        git(ws, "add", name)

    dry = by_path(collect(repo, run_root=options.run_root))[str(ws)]
    assert change.is_symlink() or change.read_text() == "modified"
    applied = by_path(collect(repo, run_root=options.run_root, apply=True))[str(ws)]
    if kind == "cache":
        assert (dry["action"], applied["action"]) == ("delete", "deleted")
        assert not ws.exists()
    else:
        assert (dry["action"], applied["action"]) == ("keep", "keep")
        assert os.readlink(change) == "missing" if kind == "symlink" else change.read_text() == "modified"


@pytest.mark.parametrize("race", ["directory", "staged", "draft"])
def test_i2_b01_gc_rechecks_when_cache_status_changes_during_apply(tmp_path, repo, write_loop, home, monkeypatch, race):
    paused, options = gate_publish_run(tmp_path, repo, write_loop)
    ws = paused.run_dir / "workspace"
    cache, draft = ws / "cache.pyc", ws / "draft.txt"
    draft.write_text("drift")
    assert asyncio.run(resume(paused.run_dir, options=options)).stop_reason == "unrecoverable"
    draft.unlink()
    cache.write_text("cache")
    real = workspace.git
    raced = []

    async def concurrent_change(path, *args, **kw):
        if Path(path) == ws and args[0] == "clean":
            raced.append(True)
            if race == "directory":
                cache.unlink()
                cache.mkdir()
                (cache / "draft.txt").write_text("draft")
            elif race == "staged":
                git(ws, "add", "cache.pyc")
            else:
                draft.write_text("draft")
        return await real(path, *args, **kw)

    monkeypatch.setattr(workspace, "git", concurrent_change)
    item = by_path(collect(repo, run_root=options.run_root, apply=True))[str(ws)]
    assert raced == [True] and item["action"] == "keep", item
    if race == "staged":
        assert cache.read_text() == "cache" and git(ws, "diff", "--cached", "--name-only") == "cache.pyc"
    elif race == "directory":
        assert (cache / "draft.txt").read_text() == "draft"
    else:
        assert draft.read_text() == "draft"


@pytest.mark.parametrize("cut", ["none", "node_finished", "round_finished", "round_started", "external", "external_after_result"])
def test_i2_b03_rejected_self_commit_keeps_progress_and_protects_foreign_tip(tmp_path, repo, write_loop, monkeypatch, cut):
    options = opts(tmp_path, repo, cleanup=True)
    spec = loop_of({"work": prog(
        "from pathlib import Path; import subprocess; p=Path('marker');"
        " assert not p.exists(); p.write_text('round-local');"
        " subprocess.run(['git','add','marker'],check=True);"
        " subprocess.run(['git','commit','-qm','node commit'],check=True); print('{}')"
    )}, boundary={"write_paths": ["."]}, iteration={
        "max_rounds": 2,
        "accept": {"program": {"argv": ["python3", "-c", "print('{\"accept\": false}')"], "timeout_seconds": 10}},
    })
    loop_path = write_loop(spec)
    d = options.run_root / "runs" / "rp" / "r1"
    ws = d / "workspace"
    base = git(repo, "rev-parse", "HEAD")
    if cut == "none":
        out = asyncio.run(run(loop_path, options))
    else:
        emit = run_mod.Runner.emit

        async def interrupt(self, ev):
            if ev["type"] == "round_started" and ev["round"] == 2:
                raise Crash()
            return await emit(self, ev)

        with monkeypatch.context() as m:
            if cut == "round_started":
                m.setattr(run_mod.Runner, "emit", interrupt)
            with pytest.raises(Crash):
                crash_event = {"external": "round_finished", "external_after_result": "node_finished"}.get(cut, cut)
                hook = None if cut == "round_started" else crash_at(crash_event)
                asyncio.run(run(loop_path, options, hooks=hook))
        if cut.startswith("external"):
            git(ws, "commit", "--allow-empty", "-qm", "external replacement")
            foreign = git(ws, "rev-parse", "HEAD")
        out = asyncio.run(resume(d, options=options))
    events = read_events(d)
    opened = [e for e in events if e["type"] == "round_started"]
    if cut.startswith("external"):
        assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
        assert git(repo, "rev-parse", "pl/rp/r1") == foreign and len(opened) == 1
    else:
        assert out.stop_reason == "rounds", out
        assert [e["payload"]["base_commit"] for e in opened] == [base, base]
        finished = [e["payload"] for e in events if e["type"] == "round_finished"]
        assert len(finished) == 2 and all(not r["accepted"] for r in finished)


@pytest.mark.parametrize("cut", ["before_resolution", "after_resolution"])
@pytest.mark.parametrize("change", ["none", "new_file", "replace_previously_ignored"])
def test_i2_b05_revert_gitignore_recovers_only_proven_files(tmp_path, repo, write_loop, monkeypatch, cut, change):
    options = opts(tmp_path, repo, cleanup=True)
    loop = loop_of({"work": prog(HIDE)}, boundary={"write_paths": ["README.md"]})
    first = asyncio.run(run(write_loop(loop), options))
    ws = first.run_dir / "workspace"
    secret = ws / "secret.txt"
    original_secret = secret.read_bytes()
    with monkeypatch.context() as m:
        if cut == "before_resolution":
            revert = run_mod.Runner.revert

            async def interrupt_after_files(self, paths, target):
                await revert(self, paths, target)
                if ".gitignore" in paths:
                    raise Crash()
                return paths

            m.setattr(run_mod.Runner, "revert", interrupt_after_files)
        hook = crash_at("boundary_resolved") if cut == "after_resolution" else None
        with pytest.raises(Crash):
            asyncio.run(resume(first.run_dir, ANSWER, options=options, hooks=hook))
    assert not (ws / ".gitignore").exists() and secret.read_bytes() == original_secret
    if change != "none":
        foreign = secret if change == "replace_previously_ignored" else ws / "new-draft"
        foreign.write_bytes(b"handwritten\x00")
    second = asyncio.run(resume(first.run_dir, options=options))
    events = read_events(first.run_dir)
    resolutions = [e for e in events if e["type"] == "boundary_resolved"]
    assert len(resolutions) == 1
    if change == "none":
        assert second.status == "paused" and "secret.txt" in second.pause["prompt"]
        assert resolutions[0]["payload"]["reverted"] == [".gitignore"]
        assert sum(e["type"] == "paused" and "secret.txt" in e["payload"]["prompt"] for e in events) == 1
        assert asyncio.run(resume(first.run_dir, ANSWER, options=options)).status == "success"
    else:
        assert (second.status, second.stop_reason) == ("failure", "unrecoverable")
        assert foreign.read_bytes() == b"handwritten\x00"


def test_i3_b01_gc_batches_large_cache_set_by_argument_bytes(tmp_path, repo, write_loop, home, monkeypatch):
    paused, options = gate_publish_run(tmp_path, repo, write_loop)
    ws = paused.run_dir / "workspace"
    marker = ws / "draft.txt"
    marker.write_text("draft")
    assert asyncio.run(resume(paused.run_dir, options=options)).stop_reason == "unrecoverable"
    marker.unlink()
    caches = ws / ("package_" + "虬" * 55) / "__pycache__"
    caches.mkdir(parents=True)
    for i in range(4500):
        (caches / f"module_{i:05d}.cpython-312.pyc").touch()

    real = workspace.git
    calls = []

    async def observe_batches(path, *args, **kw):
        if Path(path) == ws and args[:3] == ("clean", "-q", "-f"):
            calls.append(args)
        return await real(path, *args, **kw)

    monkeypatch.setattr(workspace, "git", observe_batches)
    assert by_path(collect(repo, run_root=options.run_root))[str(ws)]["action"] == "delete"
    assert not calls and len(list(caches.iterdir())) == 4500
    assert by_path(collect(repo, run_root=options.run_root, apply=True))[str(ws)]["action"] == "deleted"
    assert len(calls) > 1 and not ws.exists()
    assert sum(len(args) - args.index("--") - 1 for args in calls) == 4500
    assert all(sum(len(os.fsencode(arg)) + 1 for arg in args) <= 48 * 1024 for args in calls)


@pytest.mark.parametrize("reflog", ["true", "false"])
@pytest.mark.parametrize("external", [False, True])
def test_i3_b03_private_head_reflog_proves_only_observed_tip(tmp_path, repo, write_loop, reflog, external):
    git(repo, "config", "core.logAllRefUpdates", reflog)
    spec = loop_of({"work": prog(
        "import subprocess; subprocess.run(['git','commit','--allow-empty','-qm','node commit'],check=True); print('{}')"
    )}, iteration={
        "max_rounds": 2,
        "accept": {"program": {"argv": ["python3", "-c", "print('{\"accept\": false}')"], "timeout_seconds": 10}},
    })
    options = opts(tmp_path, repo, cleanup=True)
    with pytest.raises(Crash):
        asyncio.run(run(write_loop(spec), options, hooks=crash_at("round_finished")))
    run_dir = options.run_root / "runs" / "rp" / "r1"
    ws = run_dir / "workspace"
    tip = git(ws, "rev-parse", "HEAD")
    assert git(ws, "reflog", "show", "-1", "--format=%H", "HEAD") == tip
    assert git(ws, "for-each-ref", "--format=%(objectname)", "refs/worktree/pulseloop/node-tip") == tip
    if reflog == "false":
        assert git(ws, "reflog", "show", "refs/heads/pl/rp/r1") == ""
    if external:
        foreign = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "external tip")
        git(repo, "update-ref", "refs/heads/pl/rp/r1", foreign, tip)
        assert git(ws, "reflog", "show", "-1", "--format=%H", "HEAD") == tip

    end = asyncio.run(resume(run_dir, options=options))
    rounds = sum(event["type"] == "round_started" for event in read_events(run_dir))
    if external:
        assert (end.status, end.stop_reason, rounds) == ("failure", "unrecoverable", 1)
        assert git(repo, "rev-parse", "refs/heads/pl/rp/r1") == foreign
    else:
        assert (end.status, end.stop_reason, rounds) == ("failure", "rounds", 2)
    assert git(repo, "config", "--get", "core.logAllRefUpdates") == reflog


@pytest.mark.parametrize("cut,edit", [
    ("none", None),
    ("before_resolution", None),
    ("after_resolution", None),
    ("before_resolution", "delete"),
    ("after_resolution", "replace"),
    ("before_resolution", "partial"),
])
def test_i3_b05_tracked_gitignore_swap_preserves_file_identities(tmp_path, repo, write_loop, monkeypatch, cut, edit):
    (repo / ".gitignore").write_text("build.txt\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore build output")
    loop = loop_of({"work": prog(
        "from pathlib import Path; Path('.gitignore').write_text('review.txt\\n');"
        " Path('build.txt').write_text('output'); Path('review.txt').write_text('review'); print('{}')"
    )}, boundary={"write_paths": ["build.txt"]})
    options = opts(tmp_path, repo)
    first = asyncio.run(run(write_loop(loop), options))
    assert first.status == "paused" and ".gitignore" in first.pause["prompt"]
    ws = first.run_dir / "workspace"
    build, review = ws / "build.txt", ws / "review.txt"
    original = (build.read_bytes(), review.read_bytes())
    if cut == "none":
        second = asyncio.run(resume(first.run_dir, ANSWER, options=options))
    else:
        revert = run_mod.Runner.revert

        async def interrupt_files(self, paths, target):
            result = await revert(self, paths, target)
            if ".gitignore" in paths:
                raise Crash()
            return result

        with monkeypatch.context() as m, pytest.raises(Crash):
            if cut == "before_resolution":
                m.setattr(run_mod.Runner, "revert", interrupt_files)
            hook = crash_at("boundary_resolved") if cut == "after_resolution" else None
            asyncio.run(resume(first.run_dir, ANSWER, options=options, hooks=hook))
        assert (ws / ".gitignore").read_bytes() == b"build.txt\n"
        if edit == "delete":
            build.unlink()
        elif edit == "replace":
            build.write_bytes(b"external edits")
        elif edit == "partial":
            (ws / ".gitignore").write_text("review.txt\nbuild.txt\n")
        second = asyncio.run(resume(first.run_dir, options=options))

    events = read_events(first.run_dir)
    resolutions = [e["payload"] for e in events if e["type"] == "boundary_resolved"]
    assert len(resolutions) == 1
    if edit is None:
        assert second.status == "paused" and "review.txt" in second.pause["prompt"]
        assert resolutions[0]["reverted"] == [".gitignore"]
        assert sum(e["type"] == "paused" and "review.txt" in e["payload"]["prompt"] for e in events) == 1
        assert (build.read_bytes(), review.read_bytes()) == original
        assert asyncio.run(resume(first.run_dir, ANSWER, options=options)).status == "success"
    else:
        assert (second.status, second.stop_reason) == ("failure", "unrecoverable")
        assert review.read_bytes() == original[1]
        if edit == "delete":
            assert not build.exists()
        elif edit == "replace":
            assert build.read_bytes() == b"external edits"
        else:
            assert (ws / ".gitignore").read_text() == "review.txt\nbuild.txt\n"


@pytest.mark.parametrize("cut", ["before_resolution", "after_resolution"])
@pytest.mark.parametrize("swap,missing", [
    (True, None),
    (True, "build.txt"),
    (True, "review.txt"),
    (False, None),
    (False, "review.txt"),
], ids=["swap-intact", "swap-missing-build", "swap-missing-review", "reveal-intact", "reveal-missing-review"])
def test_i4_b05_resume_validates_expected_visible_files(tmp_path, repo, write_loop, monkeypatch, cut, swap, missing):
    saved_ignore = "scratch.txt\n" + ("build.txt\n" if swap else "")
    (repo / ".gitignore").write_text(saved_ignore)
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "track ignore rules")
    code = (
        "from pathlib import Path; Path('.gitignore').write_text('scratch.txt\\nreview.txt\\n');"
        " Path('scratch.txt').write_bytes(b'ignored locally');"
        " Path('review.txt').write_bytes(b'review content');"
        + (" Path('build.txt').write_bytes(b'build output');" if swap else "")
        + " print('{}')"
    )
    loop = loop_of({"work": prog(code)}, boundary={"write_paths": ["build.txt"]})
    options = opts(tmp_path, repo, cleanup=True)
    first = asyncio.run(run(write_loop(loop), options))
    assert first.status == "paused" and ".gitignore" in first.pause["prompt"]
    ws = first.run_dir / "workspace"
    revert = run_mod.Runner.revert

    async def interrupt_files(self, paths, target):
        result = await revert(self, paths, target)
        if ".gitignore" in paths:
            raise Crash()
        return result

    with monkeypatch.context() as m, pytest.raises(Crash):
        if cut == "before_resolution":
            m.setattr(run_mod.Runner, "revert", interrupt_files)
        hook = crash_at("boundary_resolved") if cut == "after_resolution" else None
        asyncio.run(resume(first.run_dir, ANSWER, options=options, hooks=hook))
    assert (ws / ".gitignore").read_text() == saved_ignore
    if missing:
        (ws / missing).rename(tmp_path / "retained")

    second = asyncio.run(resume(first.run_dir, options=options))
    events = read_events(first.run_dir)
    original_cleared = [e["payload"] for e in events if e["type"] == "boundary_resolved"
                        and e["payload"]["pause_seq"] == first.pause["seq"]]
    assert len(original_cleared) == 1
    review_pauses = [e for e in events if e["type"] == "paused" and "review.txt" in e["payload"]["prompt"]]
    snapshots = {".gitignore": saved_ignore.encode(), "scratch.txt": b"ignored locally", "review.txt": b"review content"}
    if swap:
        snapshots["build.txt"] = b"build output"
    for name, content in snapshots.items():
        if name == missing:
            assert not (ws / name).exists() and (tmp_path / "retained").read_bytes() == content
        else:
            assert (ws / name).read_bytes() == content

    if missing:
        assert (second.status, second.stop_reason) == ("failure", "unrecoverable")
        assert not review_pauses and ws.is_dir()
        assert original_cleared[0].get("reverted", []) == ([] if cut == "before_resolution" else [".gitignore"])
        assert [e["type"] for e in events[-3:]] == ["resumed", "round_finished", "run_finished"]
        assert sum(e["type"] == "run_finished" for e in events) == 1
    else:
        assert second.status == "paused" and second.pause["seq"] == review_pauses[0]["seq"]
        assert len(review_pauses) == 1 and original_cleared[0]["reverted"] == [".gitignore"]
        assert asyncio.run(resume(first.run_dir, ANSWER, options=options)).status == "success"
        final = read_events(first.run_dir)
        assert sum(e["type"] == "boundary_resolved" for e in final) == 2
        assert sum(e["type"] == "run_finished" for e in final) == 1


def test_i4_b05_visible_file_already_in_candidate_is_verified(tmp_path, repo, write_loop):
    (repo / ".gitignore").write_text("scratch.txt\n")
    (repo / "review.txt").write_bytes(b"tracked content")
    git(repo, "add", ".gitignore", "review.txt")
    git(repo, "commit", "-qm", "track the review")
    loop = loop_of({"work": prog(
        "from pathlib import Path; import subprocess;"
        " subprocess.run(['git','rm','-q','--cached','review.txt'],check=True);"
        " Path('.gitignore').write_text('review.txt\\n'); print('{}')"
    )}, boundary={"write_paths": ["build.txt"]})
    options = opts(tmp_path, repo)
    first = asyncio.run(run(write_loop(loop), options))
    ws = first.run_dir / "workspace"
    assert first.status == "paused" and ".gitignore" in first.pause["prompt"]
    assert git(ws, "ls-files", "--ignored", "--others", "--exclude-standard") == "review.txt"
    with pytest.raises(Crash):
        asyncio.run(resume(first.run_dir, ANSWER, options=options, hooks=crash_at("boundary_resolved")))
    assert git(ws, "ls-files", "--ignored", "--others", "--exclude-standard") == ""
    result = asyncio.run(resume(first.run_dir, options=options))
    assert result.status == "success", result
    assert (ws / "review.txt").read_bytes() == b"tracked content"


@pytest.mark.parametrize("cut,inventory", [
    ("before_resolution", "empty"),
    ("after_resolution", "empty"),
    ("before_resolution", "legacy"),
    ("after_resolution", "legacy"),
    ("after_resolution", "legacy_without_pause_seq"),
    ("before_resolution", "legacy_partial"),
    ("after_resolution", "legacy_partial"),
    ("before_resolution", "unverified"),
    ("after_resolution", "unverified"),
])
def test_i5_b05_resume_requires_ignored_inventory_proof(tmp_path, repo, write_loop, monkeypatch, cut, inventory):
    (repo / ".gitignore").write_text("scratch.txt\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "track ignore rules")
    code = "from pathlib import Path; Path('.gitignore').write_text('scratch.txt\\nreview.txt\\n');"
    if inventory != "empty":
        code += " Path('review.txt').write_bytes(b'review'); Path('scratch.txt').write_bytes(b'ignored');"
    loop = loop_of({"work": prog(code + " print('{}')")}, boundary={"write_paths": ["build.txt"]})
    options = opts(tmp_path, repo, cleanup=inventory != "empty")
    first = asyncio.run(run(write_loop(loop), options))
    assert first.status == "paused" and ".gitignore" in first.pause["prompt"]
    ws = first.run_dir / "workspace"
    proof_ref = f"refs/worktree/pulseloop/revert/{first.pause['seq']}"
    base_tree = git(repo, "rev-parse", "HEAD^{tree}")
    old_candidate = next(e["payload"]["tree"] for e in reversed(read_events(first.run_dir))
                         if e["type"] == "round_candidate")

    revert = run_mod.Runner.revert
    identify = run_mod.Runner._revert_file_identity
    resolved = run_mod.E.boundary_resolved

    async def interrupt_files(self, paths, target):
        result = await revert(self, paths, target)
        if ".gitignore" in paths:
            raise Crash()
        return result

    async def no_receipt(*args):
        pass

    def unverified_identity(self, name):
        return None if name == "review.txt" else identify(self, name)

    def resolve_without_pause_seq(**kwargs):
        kwargs.pop("pause_seq")
        return resolved(**kwargs)

    with monkeypatch.context() as m, pytest.raises(Crash):
        if inventory in ("legacy", "legacy_without_pause_seq"):
            m.setattr(run_mod.Runner, "_record_ignored_before_revert", no_receipt)
        if inventory == "legacy_without_pause_seq":
            m.setattr(run_mod.E, "boundary_resolved", resolve_without_pause_seq)
        if inventory == "unverified":
            m.setattr(run_mod.Runner, "_revert_file_identity", unverified_identity)
        if cut == "before_resolution":
            m.setattr(run_mod.Runner, "revert", interrupt_files)
        hook = crash_at("boundary_resolved") if cut == "after_resolution" else None
        asyncio.run(resume(first.run_dir, ANSWER, options=options, hooks=hook))

    assert (ws / ".gitignore").read_bytes() == b"scratch.txt\n"
    found = git(ws, "for-each-ref", "--format=%(refname)", "refs/worktree/pulseloop/revert")
    if inventory == "empty":
        assert found == proof_ref
        assert json.loads(git(ws, "cat-file", "blob", proof_ref)) == {
            "version": 1, "candidate": old_candidate, "target": base_tree, "ignored": {}, "visible": {},
        }
    elif inventory == "legacy_partial":
        assert found == proof_ref
        old = git(ws, "rev-parse", proof_ref)
        proof = json.loads(git(ws, "cat-file", "blob", old))
        # 构造旧版只核验了 scratch.txt 的落盘数据。恢复阶段使用正常的公开入口。
        assert proof.pop("version") == 1
        proof["ignored"].pop(run_mod.digest("review.txt"))
        assert set(proof["ignored"]) == {run_mod.digest("scratch.txt")}
        partial = asyncio.run(workspace.git(ws, "hash-object", "-w", "--stdin", stdin=json.dumps(proof)))
        git(ws, "update-ref", proof_ref, partial, old)
    else:
        assert not found
    if inventory != "empty":
        (ws / "review.txt").rename(tmp_path / "retained")

    result = asyncio.run(resume(first.run_dir, options=options))
    events = read_events(first.run_dir)
    resolutions = [e["payload"] for e in events if e["type"] == "boundary_resolved"]
    assert len(resolutions) == 1 and resolutions[0]["violation_seq"] == first.pause["violation_seq"]
    assert sum(e["type"] == "run_finished" for e in events) == 1
    assert not any(e["type"] == "paused" and "review.txt" in e["payload"]["prompt"] for e in events)
    assert (ws / ".gitignore").read_bytes() == b"scratch.txt\n"
    assert not (ws / "review.txt").exists()
    if inventory == "empty":
        assert (result.status, result.stop_reason) == ("success", "rounds")
        assert resolutions[0]["reverted"] == [".gitignore"]
        assert not (ws / "scratch.txt").exists()
    else:
        assert (result.status, result.stop_reason) == ("failure", "unrecoverable")
        assert resolutions[0].get("reverted", []) == ([] if cut == "before_resolution" else [".gitignore"])
        assert (ws / "scratch.txt").read_bytes() == b"ignored"
        assert (tmp_path / "retained").read_bytes() == b"review"

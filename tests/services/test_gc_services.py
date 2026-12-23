"""人工 GC 的真实 Git/文件夹具；HOME 始终隔离，不访问用户会话。"""
import asyncio
import fcntl
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pulseloop.kernel import events as E
from pulseloop.kernel.store import Store, digest
from pulseloop.services.gc import gc
from tests.services.services_helpers import git

pytestmark = pytest.mark.integration
NOW = datetime(2026, 10, 17, tzinfo=timezone.utc)


def stamp(age):
    return (NOW - timedelta(days=age)).isoformat()


def make_run(repo, rid, *, age=90, status="finished", loop="change", root=None, session=None):
    definition = {"schema": "pulseloop.loop/2", "name": loop,
                  "nodes": {"work": {"kind": "agent", "params": {"task": "test"}}}, "edges": [],
                  "publish": {"to": "main"}}
    root = root or repo / ".pulseloop"
    with Store.create(root, definition, rid) as store:
        p = store.dir
        tip = git(repo, "rev-parse", "HEAD")
        store.append(E.run_started(run_id=rid, ts=stamp(age + 1), loop_name=loop, loop_digest=digest(definition),
                                   vars={"task": "a task"}, workspace=str(p / "workspace"), baseline_commit=tip))
        if session:
            common = dict(run_id=rid, ts=stamp(age), round=1, branch="main")
            store.append(E.round_started(**common, base_commit=tip, base_tree=git(repo, "rev-parse", "HEAD^{tree}")))
            store.append(E.node_started(**common, node="work", attempt=1, input_digest="sha256:" + "a" * 64, session_id=session))
        if status == "finished":
            store.append(E.run_finished(run_id=rid, ts=stamp(age), round=1, branch="main", status="stopped",
                                        stop_reason="human", totals={"rounds": 0, "usage": {}}))
        elif status == "paused":
            store.append(E.paused(run_id=rid, ts=stamp(age), round=1, branch="main", after_seq=3 if session else 1,
                                  reason="plan_review", prompt="continue?", options=[{"key": "c", "label": "继续", "action": "continue"}]))
    (p / "origin.json").write_text(json.dumps({"repo": str(repo), "loop_path": str(p / "loop.json")}))
    node = p / "nodes" / "r1" / "work.1"
    node.mkdir(parents=True)
    (node / "stdout").write_text("old output\n")
    (p / "programs").mkdir()
    (p / "programs" / "keep.txt").write_text("not nodes")
    return p


def make_session(home, sid, owner, *, backend="kimi", age=90, referenced_cwd=True):
    base = home / ".pulseloop" / backend
    parent = base / ".kimi-code" / "sessions" / "wd_fake" if backend == "kimi" else base / "sessions"
    path = parent / sid
    path.mkdir(parents=True)
    (path / ("wire.jsonl" if backend == "kimi" else "export.json")).write_text(
        json.dumps({"session_id": sid, **({"cwd": str(owner / "workspace")} if referenced_cwd else {})}) + "\n")
    ts = (NOW - timedelta(days=age)).timestamp()
    for p in [*path.rglob("*"), path]:
        os.utime(p, (ts, ts))
    return path


def snapshot(root):
    return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None, p.lstat().st_mtime_ns)
            for p in [root, *root.rglob("*")] if not p.is_symlink()}


@pytest.fixture
def home(tmp_path, monkeypatch):
    p = tmp_path / "home"
    p.mkdir()
    monkeypatch.setenv("HOME", str(p))
    return p


def collect(repo, **kw):
    return asyncio.run(gc(repo, clock=lambda: NOW.isoformat(), **kw))


def by_path(out):
    assert not out.errors, out.errors
    return {i["path"]: i for i in out.data["items"]}


def test_gc_dry_run_byte_and_mtime_unchanged_then_apply_matches_plan(repo, home, tmp_path):
    old = make_run(repo, "old")
    recent = make_run(repo, "latest", age=45)
    fresh = make_run(repo, "fresh", age=2, loop="other")
    ws = old / "workspace"
    git(repo, "worktree", "add", "-b", "pl/change/old", str(ws), "main")
    session = make_session(home, "orphan", old)
    credential = home / ".pulseloop" / "kimi" / ".kimi-code" / "credentials.json"
    credential.write_text("test credential sentinel")
    before = snapshot(tmp_path)
    dry = collect(repo, keep=1)
    assert snapshot(tmp_path) == before
    plan = by_path(dry)
    assert plan[str(old / "nodes" / "r1")]["action"] == "delete"
    assert plan[str(recent / "nodes")]["action"] == "keep"
    assert plan[str(fresh / "nodes")]["action"] == "keep"
    assert plan[str(session)]["action"] == "delete"
    applied = by_path(collect(repo, keep=1, apply=True))
    assert applied.keys() == plan.keys()
    for key, item in plan.items():
        assert set(item) == {"path", "kind", "reason", "size", "action"}
        if item["action"] == "delete":
            assert applied[key]["action"] == "deleted"
            if item["kind"] == "branch":
                assert key not in git(repo, "branch", "--format=%(refname:short)").splitlines()
            else:
                assert not Path(key).exists()
    for run in (old, recent, fresh):
        for name in ("events.jsonl", "loop.json", "origin.json", "programs/keep.txt"):
            assert (run / name).exists()
    assert credential.read_text() == "test credential sentinel"


@pytest.mark.parametrize("state", ["paused", "running", "runner.lock", ".lock", "corrupt"])
def test_gc_never_removes_active_paused_or_unreadable_runs(repo, home, state):
    p = make_run(repo, "busy", status=state if state in ("paused", "running") else "finished", session="used")
    git(repo, "worktree", "add", "-b", "pl/change/busy", str(p / "workspace"), "main")
    s = make_session(home, "used", p)
    if state == "corrupt":
        with (p / "events.jsonl").open("a") as f:
            f.write('{"torn":')
    with (p / (state if state.endswith("lock") else "test-lock")).open("w") as f:
        if state.endswith("lock"):
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = by_path(collect(repo, keep=0, apply=True))
    assert out[str(p / "nodes")]["action"] == "keep"
    assert out[str(p / "workspace")]["action"] == "keep"
    assert out["pl/change/busy"]["action"] == "keep"
    assert s.exists() and (p / "events.jsonl").exists()


def test_gc_nonancestor_branch_retained_with_wording_commands(repo, home):
    p = make_run(repo, "failed")
    ws = p / "workspace"
    git(repo, "worktree", "add", "-b", "pl/change/failed", str(ws), "main")
    (ws / "unpublished.txt").write_text("accepted candidate")
    git(ws, "add", ".")
    git(ws, "commit", "-m", "candidate")
    tip = git(ws, "rev-parse", "HEAD")
    original = repo / "definitions with spaces" / "change.json"
    origin = json.loads((p / "origin.json").read_text())
    origin["loop_path"] = str(original)
    (p / "origin.json").write_text(json.dumps(origin))
    item = by_path(collect(repo, keep=0, apply=True))["pl/change/failed"]
    assert git(repo, "rev-parse", "pl/change/failed") == tip
    assert item["action"] == "manual" and "需手动处理" in item["reason"]
    for text in ("rebase main pl/change/failed", "switch main", "merge --ff-only pl/change/failed", "pulseloop run", "--var", "--loop"):
        assert text in item["reason"]
    assert str(original) in item["reason"]
    assert not ws.exists() and (p / "events.jsonl").exists()


def test_gc_sessions_reference_cross_root_missing_owner_unknown_and_credentials(repo, home, tmp_path):
    p = make_run(repo, "base")
    other = make_run(repo, "elsewhere", root=tmp_path / "custom", session="referenced")
    referenced = make_session(home, "referenced", other)
    cross_ref = make_session(home, "referenced", p, backend="opencode")
    orphan = make_session(home, "old-missing", tmp_path / "gone" / "runs" / "x" / "id", backend="opencode")
    unknown = make_session(home, "unknown", p, referenced_cwd=False)
    fresh = make_session(home, "fresh-session", p, age=2)
    credential = make_session(home, "contains-credential", p)
    (credential / "auth.json").write_text("keep me")
    out = by_path(collect(repo, apply=True))
    assert not orphan.exists() and "运行已不存在" in out[str(orphan)]["reason"]
    assert str(tmp_path / "gone" / "runs" / "x" / "id") in out[str(orphan)]["reason"]
    for path in (referenced, cross_ref, unknown, fresh, credential):
        assert path.exists() and out[str(path)]["action"] == "keep"


def test_gc_explicit_run_root_keep_zero_protected_nested_and_symlinks(repo, home, tmp_path):
    p = make_run(repo, "custom", root=tmp_path / "root")
    node = p / "nodes" / "r1" / "work.1"
    (node / "events.jsonl").write_text("protected even here")
    target = tmp_path / "external"
    target.write_text("keep")
    (node / "link").symlink_to(target)
    out = by_path(collect(repo, run_root=tmp_path / "root", keep=0, apply=True))
    assert not (node / "stdout").exists()
    assert (node / "events.jsonl").read_text() == "protected even here"
    assert (node / "link").is_symlink() and target.read_text() == "keep"
    assert out[str(node / "events.jsonl")]["action"] == "keep"


def test_gc_protects_recent_file_inside_old_session_and_shared_database(repo, home):
    p = make_run(repo, "old")
    s = make_session(home, "modified-child", p)
    (s / "new-output").write_text("new")
    old = (NOW - timedelta(days=90)).timestamp()
    os.utime(s, (old, old))
    db = home / ".pulseloop" / "opencode" / ".local" / "share" / "opencode" / "opencode.db"
    db.parent.mkdir(parents=True)
    db.write_text("database sentinel")
    out = by_path(collect(repo, apply=True))
    assert s.exists() and out[str(s)]["action"] == "keep"
    assert db.read_text() == "database sentinel" and out[str(db)]["action"] == "manual"


def test_gc_session_referenced_by_live_runner_in_metadata_discovered_root(repo, home, tmp_path):
    live = make_run(repo, "remote", root=tmp_path / "elsewhere", status="running", session="live-session")
    referenced = make_session(home, "live-session", live)
    orphan = make_session(home, "unrelated-orphan", tmp_path / "gone" / "runs" / "x" / "id")
    with (live / "runner.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = snapshot(live)
        out = by_path(collect(repo, apply=True, keep=0))
        assert snapshot(live) == before
        assert not orphan.exists() and out[str(orphan)]["action"] == "deleted"
    assert out[str(referenced)]["action"] == "keep"
    assert "活运行器引用" in out[str(referenced)]["reason"]


def test_gc_keep_five_is_independent_per_loop_and_age_is_strict(repo, home):
    runs = [make_run(repo, f"old-{i}", age=90-i) for i in range(7)]
    boundary = make_run(repo, "boundary", loop="second", age=30)
    newer = make_run(repo, "newest", loop="second", age=1)
    out = by_path(collect(repo, apply=True))
    assert all(not (p / "nodes" / "r1").exists() for p in runs[:2])
    assert all((p / "nodes" / "r1").exists() for p in runs[2:] + [boundary, newer])
    again = by_path(collect(repo, keep=0, apply=True))
    assert again[str(boundary / "nodes")]["action"] == "keep"


def test_gc_linked_worktree_discovers_custom_run_root(repo, home, tmp_path):
    p = make_run(repo, "custom-tree", root=tmp_path / "custom")
    git(repo, "worktree", "add", "-b", "pl/change/custom-tree", str(p / "workspace"), "main")
    session = make_session(home, "unused", p)
    out = by_path(collect(repo, apply=True))
    assert out[str(p / "workspace")]["action"] == "deleted"
    assert out["pl/change/custom-tree"]["action"] == "deleted"
    assert not session.exists()
    assert (p / "events.jsonl").exists() and (p / "nodes" / "r1").exists()


def test_gc_missing_or_damaged_owner_logs_never_make_sessions_unreferenced(repo, home, tmp_path):
    p = make_run(repo, "damaged")
    session = make_session(home, "maybe-referenced", p)
    (p / "events.jsonl").unlink()
    out = by_path(collect(repo, apply=True, keep=0))
    assert session.exists() and out[str(session)]["action"] == "keep"


def test_gc_apply_worktree_failure_does_not_delete_checked_out_branch(repo, home, monkeypatch):
    from pulseloop.services import gc as G
    p = make_run(repo, "failure")
    git(repo, "worktree", "add", "-b", "pl/change/failure", str(p / "workspace"), "main")
    original = G.workspace.git

    async def fail_remove(path, *args, **kw):
        if "remove" in args:
            raise OSError("fixture removal denied")
        return await original(path, *args, **kw)

    monkeypatch.setattr(G.workspace, "git", fail_remove)
    out = collect(repo, apply=True)
    assert out.errors[0]["code"] == "GC_FAILED"
    assert (p / "workspace").exists()
    assert git(repo, "rev-parse", "pl/change/failure")
    assert next(i for i in out.data["items"] if i["kind"] == "branch")["action"] == "keep"


def test_gc_corrupt_log_without_workspace_still_protects_associated_branch(repo, home):
    p = make_run(repo, "broken")
    git(repo, "branch", "pl/change/broken")
    (p / "events.jsonl").write_text("broken\n")
    out = by_path(collect(repo, apply=True, keep=0))
    assert out["pl/change/broken"]["action"] == "keep"
    assert git(repo, "rev-parse", "pl/change/broken")


def test_gc_keep_counts_same_repo_loop_across_default_and_explicit_roots(repo, home, tmp_path):
    old = make_run(repo, "old", age=90)
    new = make_run(repo, "new", age=60, root=tmp_path / "custom")
    by_path(collect(repo, run_root=tmp_path / "custom", keep=1, apply=True))
    assert not (old / "nodes" / "r1").exists()
    assert (new / "nodes" / "r1").exists()


@pytest.mark.parametrize("origin", [[], {"repo": ["not-a-path"]}])
def test_gc_bad_origin_is_reported_and_preserved(repo, home, origin):
    p = make_run(repo, "bad-origin")
    (p / "origin.json").write_text(json.dumps(origin))
    git(repo, "branch", "pl/change/bad-origin")
    out = by_path(collect(repo, keep=0, apply=True))
    assert out[str(p / "nodes")]["action"] == "keep"
    assert out["pl/change/bad-origin"]["action"] == "keep"

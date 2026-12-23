"""真实 Git + 确定性屏障：发布锁、CAS 后外部写者、无 hooks 同步与合并路径。"""
import asyncio
import fcntl
from pathlib import Path

import pytest

from tests.runtime.conftest import git
from pulseloop.runtime import workspace as ws

pytestmark = pytest.mark.integration


async def candidate(repo, tmp_path, name, files):
    work = await ws.materialize(repo, "trunk", tmp_path / name)
    for path, content in files.items():
        p = work / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    return work, await ws.commit(work, name, name)


def test_publish_lock_serializes_linked_worktrees(repo, tmp_path, monkeypatch):
    async def scenario():
        # A 是空提交：旧实现中 B 的预检会通过，随后 A 的 reset 会抹掉 B。
        a = await ws.materialize(repo, "trunk", tmp_path / "a")
        git(a, "commit", "--allow-empty", "-m", "A")
        a_source = git(a, "rev-parse", "HEAD")
        b, b_source = await candidate(repo, tmp_path, "b", {"b.txt": "B accepted"})
        reached, release, contended = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original, flock = ws.git, fcntl.flock

        def observe_lock(fd, flags):
            try:
                return flock(fd, flags)
            except BlockingIOError:
                contended.set()
                raise

        async def barrier(path, *args, **kw):
            result = await original(path, *args, **kw)
            if args[:2] == ("update-ref", "refs/heads/trunk") and not reached.is_set():
                reached.set()
                await release.wait()
            return result

        monkeypatch.setattr(ws, "git", barrier)
        monkeypatch.setattr(fcntl, "flock", observe_lock)
        first = asyncio.create_task(ws.publish(a, a_source, "trunk", False))
        second = None
        try:
            await asyncio.wait_for(reached.wait(), 15)
            mid = git(repo, "rev-parse", "HEAD")
            second = asyncio.create_task(ws.publish(b, b_source, "trunk", False))
            await asyncio.wait_for(contended.wait(), 15)
            assert not second.done() and git(repo, "rev-parse", "HEAD") == mid
            release.set()
            x, y = await asyncio.wait_for(asyncio.gather(first, second), 30)
        finally:
            release.set()
            await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
        assert y["previous"] == x["commit"]
        assert git(repo, "rev-parse", "HEAD") == y["commit"]
        assert (repo / "b.txt").read_text() == "B accepted"
        assert git(repo, "status", "--porcelain") == ""
        assert (repo / ".git/pulseloop-publish.lock").exists()
    asyncio.run(scenario())


@pytest.mark.parametrize("ff_only", [True, False])
@pytest.mark.parametrize("window", ["after_cas", "during_precheck", "after_sync"])
def test_external_ref_move_after_cas_is_preserved(repo, tmp_path, monkeypatch, ff_only, window):
    async def scenario():
        _, source = await candidate(repo, tmp_path, "source", {"accepted": "A"})
        _, foreign = await candidate(repo, tmp_path, "foreign", {"other": "B"})
        original = ws.git
        moved = False

        async def move_after_cas(path, *args, **kw):
            nonlocal moved
            result = await original(path, *args, **kw)
            at_window = ((window == "after_cas" and args[:2] == ("update-ref", "refs/heads/trunk")) or
                         (window == "during_precheck" and Path(path) == repo and args == ("write-tree",)) or
                         (window == "after_sync" and Path(path) == repo and args[:3] == ("read-tree", "-m", "-u")))
            if at_window and not moved:
                moved = True
                git(repo, "reset", "--hard", foreign)
            return result

        monkeypatch.setattr(ws, "git", move_after_cas)
        result = await ws.publish(repo, source, "trunk", ff_only)
        assert moved and result["commit"] != foreign
        assert git(repo, "rev-parse", "HEAD") == foreign
        assert (repo / "other").read_text() == "B" and not (repo / "accepted").exists()
        assert git(repo, "status", "--porcelain") == ""
    asyncio.run(scenario())


@pytest.mark.parametrize("ff_only", [True, False])
def test_publish_never_runs_even_plumbing_hooks(repo, tmp_path, ff_only):
    async def scenario():
        _, source = await candidate(repo, tmp_path, "source", {"base.txt": "VERIFIED\n"})
        marker = tmp_path / "hook-ran"
        for name in ("post-merge", "post-checkout", "post-index-change", "reference-transaction"):
            hook = repo / ".git/hooks" / name
            hook.write_text(f'#!/bin/sh\nprintf UNREVIEWED > base.txt\ntouch "{marker}"\n')
            hook.chmod(0o755)
        result = await ws.publish(repo, source, "trunk", ff_only)
        assert not marker.exists()
        assert (repo / "base.txt").read_text() == "VERIFIED\n"
        assert git(repo, "write-tree") == result["tree"]
        assert git(repo, "rev-parse", "HEAD^{tree}") == result["tree"]
    asyncio.run(scenario())


@pytest.mark.parametrize("ff_only", [True, False])
def test_sync_tree_drift_is_reported(repo, tmp_path, monkeypatch, ff_only):
    async def scenario():
        _, source = await candidate(repo, tmp_path, "source", {"base.txt": "VERIFIED\n"})
        original = ws.git
        hit = False

        async def mutate(path, *args, **kw):
            nonlocal hit
            result = await original(path, *args, **kw)
            if Path(path) == repo and args[:3] == ("read-tree", "-m", "-u"):
                hit = True
                (repo / "base.txt").write_text("UNREVIEWED\n")
            return result

        monkeypatch.setattr(ws, "git", mutate)
        with pytest.raises(ws.PublishError, match="预期树不一致"):
            await ws.publish(repo, source, "trunk", ff_only)
        assert hit and (repo / "base.txt").read_text() == "UNREVIEWED\n"
    asyncio.run(scenario())


@pytest.mark.parametrize("ignored", [True, False])
@pytest.mark.parametrize("directory", [True, False])
def test_rename_merge_checks_actual_destination(repo, tmp_path, ignored, directory):
    async def scenario():
        (repo / "old").mkdir()
        (repo / "old/seed").write_text("seed")
        (repo / ".gitignore").write_text("new/private\n" if ignored else "")
        git(repo, "add", ".")
        git(repo, "commit", "-m", "seed directory")
        git(repo, "config", "merge.directoryRenames", "true")
        _, source = await candidate(repo, tmp_path, "source", {"old/private": "PUBLISHED"})
        git(repo, "mv", "old", "new")
        git(repo, "commit", "-m", "rename directory")
        target, index = git(repo, "rev-parse", "HEAD"), git(repo, "write-tree")
        local = repo / ("new/private/keep" if directory else "new/private")
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text("USER DATA")
        with pytest.raises(ws.PublishError, match="ignored/untracked"):
            await ws.publish(repo, source, "trunk", False)
        assert local.read_text() == "USER DATA"
        assert git(repo, "rev-parse", "HEAD") == target and git(repo, "write-tree") == index
    asyncio.run(scenario())


def test_ancestor_is_not_permission_to_discard_staged_reversal(repo, tmp_path):
    async def scenario():
        previous = git(repo, "rev-parse", "HEAD")
        _, source = await candidate(repo, tmp_path, "source", {"base.txt": "external content"})
        git(repo, "merge", "--ff-only", source)
        git(repo, "read-tree", "--reset", "-u", previous)
        # HEAD=source，index/文件=旧树，但不是 PulseLoop 中断：不能消掉用户暂存的撤回。
        old_index = git(repo, "write-tree")
        with pytest.raises(ws.PublishError, match="不能安全补同步"):
            await ws.publish(repo, source, "trunk")
        assert git(repo, "rev-parse", "HEAD") == source
        assert git(repo, "write-tree") == old_index
        assert (repo / "base.txt").read_text() == "base\n"
    asyncio.run(scenario())

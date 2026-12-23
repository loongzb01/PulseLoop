"""临时仓库内验证真实 git；不动宿主分支。"""
import asyncio

import pytest

from pulseloop.runtime import workspace as ws
from pulseloop.runtime.support import RuntimeFailure
from tests.runtime.conftest import git

pytestmark = pytest.mark.integration


def test_materialize_snapshot_restore_commit_publish(repo, tmp_path):
    async def scenario():
        head = git(repo, "rev-parse", "HEAD")
        work = await ws.materialize(repo, head, tmp_path / "work")
        before = await ws.tree_hash(work)
        (work / "base.txt").write_text("修改\n")
        (work / "new name\n.txt").write_text("新文件\n")
        staged = git(work, "diff", "--cached")
        assert set(await ws.changed_files(work, before)) == {"base.txt", "new name\n.txt"}
        assert git(work, "diff", "--cached") == staged
        # P6（2026-11-12）：revert_files 已删（生产无调用，services 自己实现按路径撤回）；这里用 git 原样撤回
        git(work, "checkout", "HEAD", "--", "base.txt")
        (work / "new name\n.txt").unlink()
        assert await ws.tree_hash(work) == before
        (work / "done").write_text("hi")
        commit = await ws.commit(work, "candidate", "候选")
        assert git(repo, "rev-parse", "trunk") == head
        assert await ws.publish(repo, commit, "trunk", True) == {
            "commit": commit, "previous": head, "tree": git(repo, "rev-parse", f"{commit}^{{tree}}")}
        assert (repo / "done").read_text() == "hi"
    asyncio.run(scenario())


def test_ff_reject_and_dirty_target_unchanged(repo, tmp_path):
    async def scenario():
        work = await ws.materialize(repo, "HEAD", tmp_path / "work")
        (work / "candidate").write_text("a")
        source = await ws.commit(work, "candidate", "候选")
        (repo / "target").write_text("b")
        git(repo, "add", ".")
        git(repo, "commit", "-m", "分叉")
        old = git(repo, "rev-parse", "HEAD")
        with pytest.raises(RuntimeFailure):
            await ws.publish(repo, source, "trunk", True)
        assert git(repo, "rev-parse", "HEAD") == old
        (repo / "dirty").write_text("不许丢")
        with pytest.raises(RuntimeFailure):
            await ws.publish(repo, source, "trunk", False)
        assert (repo / "dirty").read_text() == "不许丢"
    asyncio.run(scenario())


def test_unchecked_target_and_non_ff(repo, tmp_path):
    async def scenario():
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "branch", "release")
        work = await ws.materialize(repo, "HEAD", tmp_path / "work")
        (work / "a").write_text("a")
        source = await ws.commit(work, "candidate", "候选")
        assert await ws.publish(repo, source, "release", True) == {
            "commit": source, "previous": head, "tree": git(repo, "rev-parse", f"{source}^{{tree}}")}
        (repo / "b").write_text("b")
        target = await ws.commit(repo, "trunk", "目标")
        merged = await ws.publish(repo, source, "trunk", False)
        assert git(repo, "rev-list", "--parents", "-n", "1", merged["commit"]).split()[1:] == [target, source]
    asyncio.run(scenario())

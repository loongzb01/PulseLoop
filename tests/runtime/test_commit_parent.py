"""接纳提交的父节点由宿主指定（2026-10-29 run-integrity，publication 审计 F2）：节点自己 commit 把 HEAD 挪到没检查过的
提交上，commit(parent=基线) 造出的提交只以基线为父，越界内容不进它的历史；dirty_paths 与发布预检同一口径（F3）。"""
import asyncio

import pytest

from tests.runtime.conftest import git
from pulseloop.runtime import workspace as ws

pytestmark = pytest.mark.integration


def self_commit(repo, name, text):
    (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "节点自己提交")
    return git(repo, "rev-parse", "HEAD")


def test_commit_onto_parent_ignores_moved_head(repo):
    """节点在 trunk 上自提交了 secret.txt，宿主回滚了它再接纳：新提交的唯一父节点是基线，坏提交不是它的祖先。"""
    base = git(repo, "rev-parse", "HEAD")
    bad = self_commit(repo, "secret.txt", "越界内容\n")
    (repo / "secret.txt").unlink()                      # 宿主把越界文件回滚到基线
    (repo / "ok.txt").write_text("认可的改动\n")
    expected = asyncio.run(ws.tree_hash(repo))
    new = asyncio.run(ws.commit(repo, "trunk", "接纳", parent=base))
    assert git(repo, "rev-parse", f"{new}^@") == base
    assert git(repo, "rev-parse", f"{new}^{{tree}}") == expected
    assert git(repo, "rev-parse", "trunk") == new == git(repo, "rev-parse", "HEAD")
    assert git(repo, "symbolic-ref", "HEAD") == "refs/heads/trunk"
    assert sorted(git(repo, "ls-tree", "-r", "--name-only", new).split()) == ["base.txt", "ok.txt"]
    assert asyncio.run(ws.dirty_paths(repo)) == []      # index 对齐到新提交，工作树干净
    assert git(repo, "branch", "--contains", bad) == ""  # 坏提交不在任何分支的历史里


def test_commit_onto_parent_without_changes_returns_parent(repo):
    """树与基线相同（节点提交的东西全被回滚）：不造新提交，分支回到基线。"""
    base = git(repo, "rev-parse", "HEAD")
    self_commit(repo, "secret.txt", "越界内容\n")
    (repo / "secret.txt").unlink()
    assert asyncio.run(ws.commit(repo, "trunk", "接纳", parent=base)) == base
    assert git(repo, "rev-parse", "trunk") == base == git(repo, "rev-parse", "HEAD")
    assert asyncio.run(ws.dirty_paths(repo)) == []


def test_commit_onto_parent_repoints_head_from_other_branch(repo):
    """节点切到了别的分支：HEAD 换回目标分支，文件不动；节点自建的分支原样留着。"""
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "-c", "side")
    (repo / "ok.txt").write_text("认可的改动\n")
    new = asyncio.run(ws.commit(repo, "trunk", "接纳", parent=base))
    assert git(repo, "symbolic-ref", "HEAD") == "refs/heads/trunk" and git(repo, "rev-parse", "trunk") == new
    assert git(repo, "rev-parse", "side") == base
    assert (repo / "ok.txt").read_text() == "认可的改动\n"


@pytest.mark.parametrize("cache", ["m.pyc", "pkg/__pycache__/m.cpython-312.pyc", ".pytest_cache/v/cache/nodeids"])
def test_dirty_paths_skips_untracked_caches(repo, cache):
    path = repo / cache
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("缓存")
    assert asyncio.run(ws.dirty_paths(repo)) == []
    (repo / "notes.txt").write_text("普通未跟踪文件")
    assert asyncio.run(ws.dirty_paths(repo)) == ["notes.txt"]


def test_dirty_paths_reports_tracked_cache_change(repo):
    (repo / "tracked.pyc").write_text("old")
    git(repo, "add", "tracked.pyc")
    git(repo, "commit", "-q", "-m", "提交了 pyc")
    (repo / "tracked.pyc").write_text("new")
    assert asyncio.run(ws.dirty_paths(repo)) == ["tracked.pyc"]

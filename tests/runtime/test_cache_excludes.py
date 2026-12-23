"""Python 缓存不算改动（2026-10-19 §17）：tree_hash 内置排除 __pycache__/、*.pyc、.pytest_cache/。
排除只影响新增（未跟踪）文件——pathspec 的 :(exclude) 对已跟踪文件的修改同样生效（会把已提交 .pyc 的
修改藏起来），所以实现是 add -A 之后把未跟踪的缓存条目从独立 index 摘掉；已提交的 .pyc 被修改仍算改动。"""
import asyncio

import pytest

from tests.runtime.conftest import git
from pulseloop.runtime import workspace as ws

pytestmark = pytest.mark.integration

CACHE_FILES = ("pkg/__pycache__/m.cpython-312.pyc", ".pytest_cache/v/cache/lastfailed")
MAGIC_NAMES = (":(exclude)x.pyc", ":!x.pyc")   # 文件名以 ":" 开头：不得被当成 pathspec 魔法


def write_caches(work):
    for rel in CACHE_FILES:
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("缓存\n")


def test_untracked_caches_are_not_changes(repo):
    """仓库没有 .gitignore：agent 留下的 __pycache__/*.pyc 与 .pytest_cache/ 不算改动；真实改动照常列出。"""
    async def scenario():
        before = await ws.tree_hash(repo)
        write_caches(repo)
        assert await ws.tree_hash(repo) == before
        assert await ws.changed_files(repo, before) == []
        assert await ws.name_status(repo, before) == {}
        assert await ws.diff(repo, before) == ""
        (repo / "base.txt").write_text("真实改动\n")
        assert await ws.changed_files(repo, before) == ["base.txt"]
    asyncio.run(scenario())


def test_tracked_pyc_modification_still_counts(repo):
    """仓库本来就提交了 .pyc：它的修改仍算改动（排除只影响新增文件，实测 git add 的 exclude 会藏起这类修改）。"""
    async def real():
        p = repo / "pkg/__pycache__/m.cpython-312.pyc"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("v1\n")
        git(repo, "add", ".")
        git(repo, "commit", "-m", "提交 pyc")
        before = await ws.tree_hash(repo)
        p.write_text("v2\n")
        assert await ws.changed_files(repo, before) == ["pkg/__pycache__/m.cpython-312.pyc"]
        assert (await ws.name_status(repo, before))["pkg/__pycache__/m.cpython-312.pyc"] == "M"
        assert await ws.tree_hash(repo) != before
        write_caches(repo)   # 已跟踪的 m.pyc 之外的缓存仍不算
        assert await ws.changed_files(repo, before) == ["pkg/__pycache__/m.cpython-312.pyc"]
    asyncio.run(real())


def test_gitignore_ignored_paths_are_not_changes(repo):
    """钉住既有行为：被 .gitignore 忽略且未跟踪的路径本来就不算改动、不判越界。"""
    async def scenario():
        (repo / ".gitignore").write_text("build/\n")
        git(repo, "add", ".")
        git(repo, "commit", "-m", "gitignore")
        before = await ws.tree_hash(repo)
        (repo / "build").mkdir()
        (repo / "build/out.log").write_text("忽略\n")
        assert await ws.tree_hash(repo) == before
        assert await ws.changed_files(repo, before) == []
    asyncio.run(scenario())


def test_candidate_commit_has_no_caches(repo, tmp_path):
    """候选提交不含缓存：只有缓存变化时不产生提交；缓存加真实改动时提交树里没有缓存文件。"""
    async def scenario():
        work = await ws.materialize(repo, "HEAD", tmp_path / "work")
        head = git(repo, "rev-parse", "HEAD")
        write_caches(work)
        assert await ws.commit(work, "candidate", "只有缓存") == head   # 无改动返回 HEAD，不建提交
        (work / "feature.txt").write_text("真改动\n")
        write_caches(work)
        commit = await ws.commit(work, "candidate", "候选")
        assert commit != head
        files = git(repo, "ls-tree", "-r", "--name-only", commit).splitlines()
        assert "feature.txt" in files
        assert not any("__pycache__" in f or f.endswith(".pyc") or ".pytest_cache" in f for f in files)
        assert git(repo, "rev-parse", f"{commit}^{{tree}}") == await ws.tree_hash(work)
    asyncio.run(scenario())


def test_publish_tolerates_caches_in_target_checkout(repo, tmp_path):
    """发布目标的检出里有 untracked 缓存（用户自己跑过测试）不挡发布，文件原样保留。"""
    async def scenario():
        work = await ws.materialize(repo, "HEAD", tmp_path / "work")
        (work / "feature.txt").write_text("真改动\n")
        commit = await ws.commit(work, "candidate", "候选")
        write_caches(repo)   # 目标工作树（trunk 检出在 repo）里的未跟踪缓存
        out = await ws.publish(repo, commit, "trunk", True)
        assert out["commit"] == commit
        assert (repo / "feature.txt").read_text() == "真改动\n"
        assert (repo / CACHE_FILES[0]).read_text() == "缓存\n"
        assert "__pycache__" not in git(repo, "ls-tree", "-r", "--name-only", "trunk")
    asyncio.run(scenario())


def test_publish_still_blocked_by_tracked_changes_in_target(repo, tmp_path):
    """对照：目标检出里已跟踪文件被修改（含已提交的 .pyc）仍是"不干净"，挡发布。"""
    async def scenario():
        p = repo / "pkg/__pycache__/m.cpython-312.pyc"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("v1\n")
        git(repo, "add", ".")
        git(repo, "commit", "-m", "提交 pyc")
        work = await ws.materialize(repo, "HEAD", tmp_path / "work")
        (work / "feature.txt").write_text("真改动\n")
        commit = await ws.commit(work, "candidate", "候选")
        p.write_text("v2\n")   # 目标检出里已提交的 .pyc 被改过
        with pytest.raises(ws.PublishError, match="不干净"):
            await ws.publish(repo, commit, "trunk", True)
    asyncio.run(scenario())


def test_magic_named_files_do_not_remove_other_entries(repo, tmp_path):
    """P1：根目录文件名 ":(exclude)x.pyc" / ":!x.pyc" 匹配缓存规则，摘除时必须按字面解析；
    否则 git rm --cached 会把 index 里其余条目全摘掉（已跟踪文件被报成删除、候选树变空）。"""
    async def scenario():
        before = await ws.tree_hash(repo)
        for name in MAGIC_NAMES:
            (repo / name).write_text("魔法\n")
        (repo / "real.txt").write_text("真实\n")
        assert await ws.changed_files(repo, before) == ["real.txt"]
        assert (await ws.name_status(repo, before)) == {"real.txt": "A"}
        tracked = git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
        # 发布路径 _working_tree：从当前 index 树出发
        tree = await ws._working_tree(repo, git(repo, "write-tree"))
        assert sorted(git(repo, "ls-tree", "-r", "--name-only", tree).splitlines()) == sorted([*tracked, "real.txt"])
        # 候选提交
        work = await ws.materialize(repo, "HEAD", tmp_path / "work")
        for name in MAGIC_NAMES:
            (work / name).write_text("魔法\n")
        (work / "real.txt").write_text("真实\n")
        commit = await ws.commit(work, "candidate", "候选")
        files = git(repo, "ls-tree", "-r", "--name-only", commit).splitlines()
        assert sorted(files) == sorted([*tracked, "real.txt"])
    asyncio.run(scenario())


def test_non_pyc_files_under_pycache_count_as_changes(repo):
    """P2：Python 在 __pycache__ 里只写 .pyc；其它文件不是缓存，不能借目录名逃过越界检查。"""
    async def scenario():
        before = await ws.tree_hash(repo)
        for rel in ("pkg/__pycache__/evil.sh", "secrets/__pycache__/key.txt"):
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x\n")
        p = repo / "pkg/__pycache__/x.cpython-312.pyc"
        p.write_text("缓存\n")
        changed = await ws.changed_files(repo, before)
        assert sorted(changed) == ["pkg/__pycache__/evil.sh", "secrets/__pycache__/key.txt"]
        # forbid_paths=secrets/ 能拦住（硬回滚），不会被当缓存放过
        from pulseloop.kernel import boundary
        got = boundary.check_paths({"forbid_paths": ["secrets/"]}, changed)
        assert [(v["path"], v["action"]) for v in got] == [("secrets/__pycache__/key.txt", "reverted")]
    asyncio.run(scenario())


def test_file_named_pycache_is_a_change_in_both_paths(repo, tmp_path):
    """P2：名叫 __pycache__ 的普通文件，tree_hash 与发布预检口径一致，都算改动。"""
    async def scenario():
        before = await ws.tree_hash(repo)
        (repo / "__pycache__").write_text("我是文件\n")
        assert await ws.changed_files(repo, before) == ["__pycache__"]
        assert not ws._cache_path("__pycache__")
        assert not ws._cache_path("pkg/__pycache__")
        assert ws._cache_path(".pytest_cache/v/cache/lastfailed")
        assert not ws._cache_path(".pytest_cache")   # 名叫 .pytest_cache 的普通文件同理
        # 发布预检：目标检出里的这个未跟踪文件算脏
        work = await ws.materialize(repo, "HEAD", tmp_path / "work")
        (work / "feature.txt").write_text("真改动\n")
        commit = await ws.commit(work, "candidate", "候选")
        with pytest.raises(ws.PublishError, match="不干净"):
            await ws.publish(repo, commit, "trunk", True)
    asyncio.run(scenario())


def test_commit_branch_guard_ignores_untracked_caches(repo):
    """P4：commit() 的"只允许在当前分支提交"检查也过滤缓存：仅有未跟踪缓存不算脏。"""
    async def scenario():
        git(repo, "switch", "-c", "other")
        write_caches(repo)
        (repo / "feature.txt").write_text("改动\n")
        # 当前分支 other，目标 candidate，工作区有真实未提交改动 -> 拒绝
        with pytest.raises(ValueError, match="当前分支"):
            await ws.commit(repo, "candidate", "x")
        (repo / "feature.txt").unlink()
        # 只剩缓存：不拒绝（无改动，返回 HEAD）
        assert await ws.commit(repo, "candidate", "x") == git(repo, "rev-parse", "HEAD")
    asyncio.run(scenario())

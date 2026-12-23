"""K1/K4/K6：真实 Git 快照、接纳和发布，零模型调用。"""
import asyncio
import os
from pathlib import Path

import pytest

from tests.runtime.conftest import git
from pulseloop.runtime import workspace as ws

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("global_hooks", [False, True])
def test_k4_all_git_commands_disable_hooks(repo, tmp_path, monkeypatch, global_hooks):
    """K4（D6）：materialize/tree_hash/commit(parent)/publish 均不得触发本地或 HOME 钩子。"""
    hooks = tmp_path / "hooks" if global_hooks else repo / ".git/hooks"
    hooks.mkdir(exist_ok=True)
    marker = tmp_path / "marker"
    for name in ("post-checkout", "post-index-change", "reference-transaction", "pre-commit", "post-commit"):
        hook = hooks / name
        hook.write_text(f'#!/bin/sh\nprintf x >> "{marker}"\n')
        hook.chmod(0o755)
    if global_hooks:
        home = tmp_path / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(f"[core]\n hooksPath = {hooks}\n")
        monkeypatch.setenv("HOME", str(home))
    base = git(repo, "rev-parse", "HEAD")
    async def exercise():
        work = await ws.materialize(repo, base, tmp_path / "work")
        (work / "ok").write_text("accepted")
        await ws.tree_hash(work)
        new = await ws.commit(work, "pl/k4", "accept", parent=base)
        await ws.publish(repo, new, "trunk")
        assert await ws.dirty_paths(repo) == []
    asyncio.run(exercise())
    assert (repo / "ok").read_text() == "accepted"
    assert not marker.exists()


@pytest.mark.parametrize("suffix", ["\n", "\n\n", ' space"中文'])
def test_k6_git_output_and_worktree_path_keep_terminators(repo, tmp_path, suffix):
    """K6（C1/S7）：只移除 Git 的一个终止换行；porcelain 路径按 NUL 解析。"""
    work = tmp_path / ("work" + suffix)
    git(repo, "worktree", "add", "-b", "side", str(work))
    async def check():
        assert await ws.git(work, "rev-parse", "--show-toplevel") == str(work)
        assert await ws.worktree_for_branch(repo, "side") == str(work)
    asyncio.run(check())


def test_k1_gitlinks_detect_nested_path_with_newline(repo):
    """K1：不依赖 .gitmodules，也能识别嵌套树中的 160000 条目。"""
    target = git(repo, "rev-parse", "HEAD")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{target},dir/nested\nrepo")
    tree = git(repo, "write-tree")
    assert asyncio.run(ws.gitlinks(repo, tree)) == ["dir/nested\nrepo"]


def test_k7_git_env_identity_policy(monkeypatch):
    """K7：保留 HOME；不继承 GIT_CONFIG_GLOBAL/NOSYSTEM 或外部 index。"""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/custom")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_INDEX_FILE", "/foreign")
    env = ws.git_env()
    assert env["HOME"] == os.environ["HOME"]
    assert not {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_INDEX_FILE"} & env.keys()
    assert env["GIT_CONFIG_VALUE_0"] == os.devnull


@pytest.mark.parametrize("manifest", [False, True])
def test_k1_submodule_preflight_works_for_bare_source(repo, tmp_path, manifest):
    """K1：裸仓库也按基线树检查；普通裸仓库仍可作为 worktree 来源。"""
    if manifest:
        (repo / ".gitmodules").write_text("")
        git(repo, "add", ".gitmodules")
        git(repo, "commit", "-qm", "manifest")
    bare = tmp_path / "bare.git"
    git(repo, "clone", "--bare", "-q", str(repo), str(bare))
    assert asyncio.run(ws.has_submodules(bare, "HEAD")) is manifest


@pytest.mark.parametrize("mode", ["empty", "relative", "inside"])
def test_temp_git_index_file_is_always_absolute_and_outside_worktree(repo, monkeypatch, mode):
    """空/相对/位于工作树内部的 TMPDIR 均不得把临时 GIT_INDEX_FILE 放进工作树或污染 tree_hash。"""
    clean_hash = asyncio.run(ws.tree_hash(repo))
    if mode == "empty":
        monkeypatch.setenv("TMPDIR", "")
    elif mode == "relative":
        monkeypatch.setenv("TMPDIR", "rel-tmp")
    else:
        inside = repo / "inside-tmp"
        inside.mkdir()
        monkeypatch.setenv("TMPDIR", str(inside))
    idx = ws._temp_index_path(repo)
    assert os.path.isabs(idx)
    assert not ws._inside(Path(idx).resolve(), repo.resolve())
    assert asyncio.run(ws.tree_hash(repo)) == clean_hash
    assert not list(repo.glob("pulseloop-index-*"))

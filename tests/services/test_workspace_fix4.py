"""K1–K8 workspace-fix4：临时真实 Git 仓库、进程内假 agent/judge。"""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from pulseloop.kernel import types
from pulseloop.runtime import workspace
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.services.gc import gc
from pulseloop.services.resume import resume
from pulseloop.services.rounds import Rounds
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import git, read_events
from tests.services.test_gc_services import make_run, NOW

pytestmark = pytest.mark.integration


def definition(*, judge=False, rounds=1):
    nodes = {"work": {"kind": "agent", "params": {"task": "work", "backend": "fake"}}}
    edges = []
    if judge:
        nodes["read"] = {"kind": "judge", "params": {"prompt": "read", "backend": "fake"},
                         "retry": {"from": "work", "max": 1}}
        edges = [{"from": "work", "to": "read"}]
    return {"schema": "pulseloop.loop/2", "name": "k", "nodes": nodes, "edges": edges,
            "iteration": {"max_rounds": rounds}, "boundary": {"write_paths": ["."]},
            "publish": {"to": "main", "require_human": False}}


def fake(monkeypatch, action, verdict=lambda: "pass"):
    class Agent:
        async def run(self, task, cwd, *args, **kwargs):
            action(Path(cwd))
            return BackendResult("fake", "done", {}, 0)
    class Judge:
        async def run(self, *args, **kwargs):
            v = verdict()
            return BackendResult("fake", json.dumps({"verdict": v, "reasons": [v]}), {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Agent())
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Judge())


def execute(repo, tmp_path, write_loop, spec=None, **opts):
    return asyncio.run(run(write_loop(spec or definition()), RunOptions(repo=repo, run_root=tmp_path / "runs",
                       run_id="t", cleanup=True, **opts)))


@pytest.mark.parametrize("shape", ["manifest", "untracked_manifest", "removed_manifest", "gitlink", "dangling_manifest"])
def test_k1_submodules_rejected_before_run_directory(repo, tmp_path, write_loop, shape):
    """K1（D1/D5/S1）：基线/磁盘 .gitmodules 或 160000，入口 BAD_REPO，无事件目录。"""
    if shape == "gitlink":
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{git(repo, 'rev-parse', 'HEAD')},sub")
        git(repo, "commit", "-qm", "gitlink without manifest")
    elif shape == "dangling_manifest":
        (repo / ".gitmodules").symlink_to("absent")
    else:
        (repo / ".gitmodules").write_text("")
        if shape != "untracked_manifest":
            git(repo, "add", ".gitmodules")
            git(repo, "commit", "-qm", "manifest")
        if shape == "removed_manifest":
            (repo / ".gitmodules").unlink()
    out = execute(repo, tmp_path, write_loop)
    assert out.status == "invalid" and out.errors[0]["code"] == "BAD_REPO"
    assert out.errors[0]["message"] == "本版不支持子模块（.gitmodules / 160000 条目）"
    assert out.errors[0]["fix"]
    assert not (tmp_path / "runs").exists()


def mutate(repo, tmp_path, shape):
    if shape == "nested":
        nested = repo / "nested"
        nested.mkdir()
        git(nested, "init", "-q")
        git(nested, "config", "user.name", "K")
        git(nested, "config", "user.email", "k@example.invalid")
        (nested / "bad").write_text("rejected")
        git(nested, "add", ".")
        git(nested, "commit", "-qm", "bad")
    elif shape in ("dir_to_symlink", "dir_to_file"):
        shutil.rmtree(repo / "src")
        if shape == "dir_to_file":
            (repo / "src").write_text("bad")
        else:
            outside = tmp_path / "outside"
            outside.mkdir()
            (outside / "app.py").write_text("outside sentinel")
            (repo / "src").symlink_to(outside, target_is_directory=True)
    else:
        (repo / "params.yaml").unlink()
        (repo / "params.yaml").mkdir()
        (repo / "params.yaml/new").write_text("bad")


@pytest.mark.parametrize("shape", ["nested", "dir_to_symlink", "dir_to_file", "file_to_dir"])
def test_k1_k3_retries_start_from_tree_before(repo, tmp_path, write_loop, monkeypatch, shape):
    """K1/K3（D3/D4）：gitlink 失败、普通拓扑否决后，第二次 agent 从原树开始。"""
    base = git(repo, "rev-parse", "HEAD^{tree}")
    seen = []
    def action(cwd):
        seen.append(str(cwd))
        if len(seen) == 1:
            mutate(cwd, tmp_path, shape)
        else:
            assert (cwd / "src/app.py").read_text() == "print('hi')\n"
            assert (cwd / "params.yaml").read_text() == "a: 1\n"
            assert not (cwd / "nested").exists()
            (cwd / "accepted").write_text("second")
    fake(monkeypatch, action, lambda: "block" if len(seen) == 1 else "pass")
    out = execute(repo, tmp_path, write_loop, definition(judge=True))
    assert out.status == "success", out
    assert len(seen) == 2
    ev = read_events(out.run_dir)
    starts = [e for e in ev if e["type"] == "node_started" and e["node"] == "work"]
    assert [e["payload"]["tree_before"] for e in starts] == [base, base]
    assert git(repo, "show", "main:accepted") == "second"
    assert not [e for e in ev if types.validate("event", e)]
    if shape == "nested":
        failure = next(e for e in ev if e["type"] == "node_failed")
        assert failure["payload"]["result"]["error"]["kind"] == "invalid_output"
        assert "嵌套仓库" in failure["payload"]["result"]["error"]["message"]
        assert not [e for e in ev if e["type"] == "boundary_violation"]
    if shape == "dir_to_symlink":
        assert (tmp_path / "outside/app.py").read_text() == "outside sentinel"



@pytest.mark.parametrize("shape", ["nested", "dir_to_symlink", "dir_to_file", "file_to_dir"])
def test_k3_interrupted_restore_types(repo, tmp_path, write_loop, monkeypatch, shape):
    """K3：模拟硬崩溃不做优雅回滚，resume 补 interrupted 后完整恢复。"""
    class Crash(BaseException):
        pass
    calls = []
    def action(cwd):
        calls.append(str(cwd))
        if len(calls) == 1:
            mutate(cwd, tmp_path, shape)
            raise Crash()
        assert not (cwd / "src").is_symlink()
        assert (cwd / "src/app.py").read_text() == "print('hi')\n"
        assert (cwd / "params.yaml").is_file()
        assert not (cwd / "nested").exists()
        (cwd / "accepted").write_text("resumed")
    fake(monkeypatch, action)
    path = write_loop(definition())
    opts = RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="t", cleanup=True)
    # TaskGroup 将 BaseException 包进 BaseExceptionGroup。
    with pytest.raises(BaseExceptionGroup):
        asyncio.run(run(path, opts))
    rd = tmp_path / "runs/runs/k/t"
    out = asyncio.run(resume(rd, options=opts))
    assert out.status == "success", out
    assert len(calls) == 2
    assert git(repo, "show", "main:accepted") == "resumed"


def test_k2_ignored_nested_repo_not_carried_to_next_round(repo, tmp_path, write_loop, monkeypatch):
    """K2（D2）：ignored 嵌套仓库不会跨被否轮；重试 ignored 保留规则不变。"""
    (repo / ".gitignore").write_text("ignored/\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore")
    calls = []
    def action(cwd):
        calls.append((cwd / "ignored/nested").exists())
        if len(calls) == 1:
            (cwd / "ignored").mkdir()
            mutate(cwd / "ignored", tmp_path, "nested")
        else:
            (cwd / "accepted").write_text("clean")
    fake(monkeypatch, action, lambda: "block" if len(calls) == 1 else "pass")
    spec = definition(judge=True, rounds=2)
    spec["nodes"]["read"].pop("retry")
    out = execute(repo, tmp_path, write_loop, spec)
    assert out.status == "success" and calls == [False, False]
    assert git(repo, "show", "main:accepted") == "clean"


def test_k2_reentry_double_force_preserves_ordinary_retry_ignored(repo, tmp_path):
    """K2/K8：只有 ignored=True 清理 ignored 嵌套仓库；普通恢复遵循 R31。"""
    (repo / ".gitignore").write_text("ignored/\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    (repo / "ignored").mkdir()
    mutate(repo / "ignored", tmp_path, "nested")
    r = Rounds()
    r.ws = repo
    asyncio.run(r._restore(tree))
    assert (repo / "ignored/nested/bad").exists()
    asyncio.run(r._restore(tree, ignored=True))
    assert not (repo / "ignored").exists()


@pytest.mark.parametrize("suffix", ["\n", "\nline", ' space"中文'])
def test_k6_run_supports_worktree_path_characters(repo, tmp_path, write_loop, monkeypatch, suffix):
    """K6（S7）：目标检出路径与 run-root 含换行仍接纳/发布/清理。"""
    moved = repo.with_name("repo" + suffix)
    repo.rename(moved)
    fake(monkeypatch, lambda cwd: (cwd / "accepted").write_text("ok"))
    out = execute(moved, tmp_path / ("root" + suffix), write_loop)
    assert out.status == "success", out
    assert (moved / "accepted").read_text() == "ok"


def test_k6_gc_newline_suffix_cannot_delete_other_repo(repo, tmp_path, monkeypatch):
    """K6（C1）：repo\\n 只删自己的过期产物，repo 哨兵保持。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    requested = tmp_path / "repo\n"
    git(repo, "clone", "-q", str(repo), str(requested))
    victim = make_run(repo, "victim") / "nodes/r1/work.1/stdout"
    target = make_run(requested, "target") / "nodes/r1/work.1/stdout"
    out = asyncio.run(gc(requested, days=0, keep=0, apply=True, clock=lambda: NOW.isoformat()))
    assert out.status == "success", out
    assert victim.read_text() == "old output\n"
    assert not target.exists()
    assert all(i["path"].startswith(str(requested) + "/") for i in out.data["items"])


@pytest.mark.parametrize("identity", ["custom_only", "missing", "home", "local", "committer_only"])
def test_k7_identity_checked_before_run_directory(repo, tmp_path, write_loop, monkeypatch, identity):
    """K7（S4）：自定义 GIT_CONFIG_GLOBAL 不继承；HOME/仓库身份成功，缺失入口拒绝。"""
    home = tmp_path / "identity-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    config = "[user]\n name = K\n email = k@example.invalid\n"
    (home / ".gitconfig").write_text(config if identity == "home" else "[user]\n useConfigOnly = true\n")
    if identity != "local":
        git(repo, "config", "--unset", "user.name")
        git(repo, "config", "--unset", "user.email")
    if identity == "committer_only":
        git(repo, "config", "committer.name", "K")
        git(repo, "config", "committer.email", "k@example.invalid")
        assert asyncio.run(workspace.git(repo, "var", "GIT_COMMITTER_IDENT"))
    custom = tmp_path / "custom.gitconfig"
    custom.write_text(config)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(custom))
    fake(monkeypatch, lambda cwd: (cwd / "accepted").write_text("ok"))
    out = execute(repo, tmp_path, write_loop)
    if identity in ("home", "local"):
        assert out.status == "success", out
    else:
        assert out.status == "invalid" and out.errors[0]["code"] == "BAD_REPO"
        assert "config user.name" in out.errors[0]["fix"] and "config user.email" in out.errors[0]["fix"]
        assert not (tmp_path / "runs").exists()


def test_k5_post_cas_failure_hint_survives_cleanup(repo, tmp_path, write_loop, monkeypatch):
    """K5（D7）：CAS 后目标变脏，同步提示命令实跑 exit=0，引用分支收尾/终态恢复均保留。"""
    original = workspace._sync_publish_target
    async def dirty_before_sync(path, *args, **kwargs):
        (Path(path) / "params.yaml").write_text("local changes")
        return await original(path, *args, **kwargs)
    monkeypatch.setattr(workspace, "_sync_publish_target", dirty_before_sync)
    fake(monkeypatch, lambda cwd: (cwd / "accepted").write_text("ok"))
    out = execute(repo, tmp_path, write_loop)
    assert out.status == "failure" and out.stop_reason == "unrecoverable"
    assert "目标分支 main 已指向" in out.reason and "工作树未同步" in out.reason
    assert git(repo, "branch", "--list", "pl/k/t")
    assert not (Path(out.run_dir) / "workspace").exists()
    command = out.reason.split("再同步：", 1)[1]
    p = subprocess.run(command, shell=True, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert (repo / "accepted").read_text() == "ok"
    assert git(repo, "status", "--porcelain") == ""
    again = asyncio.run(resume(out.run_dir, options=RunOptions(cleanup=True)))
    assert again.reason == out.reason
    assert git(repo, "branch", "--list", "pl/k/t")


def test_k1_gitlink_outside_write_scope_is_shape_error(repo, tmp_path, write_loop, monkeypatch):
    """K1：gitlink 即使位于 write_paths 外，也只按形态错误失败，不进入边界暂停。"""
    fake(monkeypatch, lambda cwd: mutate(cwd, tmp_path, "nested"))
    spec = definition()
    spec["nodes"]["work"]["params"]["write_paths"] = ["src/"]
    spec["nodes"]["work"]["infra_retries"] = 0
    spec["boundary"]["on_violation"] = "ask"
    initial = git(repo, "rev-parse", "main")
    out = execute(repo, tmp_path, write_loop, spec)
    assert out.status == "failure", out
    ev = read_events(out.run_dir)
    failures = [e["payload"]["result"] for e in ev if e["type"] == "node_failed"]
    assert len(failures) == 1 and failures[0]["error"]["kind"] == "invalid_output"
    assert failures[0]["workspace"]["tree_before"] == failures[0]["workspace"]["tree_after"]
    assert not [e for e in ev if e["type"] in ("boundary_violation", "boundary_resolved", "paused", "published")]
    assert git(repo, "rev-parse", "main") == initial
    assert not (Path(out.run_dir) / "workspace").exists()


def test_k3_retry_removes_added_path_with_divergent_index(repo, tmp_path, write_loop, monkeypatch):
    base = git(repo, "rev-parse", "HEAD^{tree}")
    calls = []
    def action(cwd):
        calls.append(cwd)
        if len(calls) == 1:
            (cwd / "new").write_text("staged")
            git(cwd, "add", "new")
            (cwd / "new").write_text("disk")
        else:
            assert not (cwd / "new").exists()
            assert git(cwd, "ls-files", "--", "new") == ""
            (cwd / "accepted").write_text("second")

    fake(monkeypatch, action, lambda: "block" if len(calls) == 1 else "pass")
    out = execute(repo, tmp_path, write_loop, definition(judge=True))
    assert out.status == "success", out
    assert len(calls) == 2
    starts = [e for e in read_events(out.run_dir) if e["type"] == "node_started" and e["node"] == "work"]
    assert [e["payload"]["tree_before"] for e in starts] == [base, base]
    assert git(repo, "show", "main:accepted") == "second"


def test_k5_cleanup_retains_only_the_complete_reference(repo, tmp_path):
    main, side = "pl/probe/t", "pl/probe/t-side"
    for name in (main, side):
        git(repo, "branch", name)

    class Cleanup(Rounds):
        def git_branch(self, branch):
            return main if branch == "main" else side

    runner = Cleanup()
    runner.repo, runner.ws, runner.loop = repo, tmp_path / "workspace", {}
    runner.state = SimpleNamespace(
        run={"baseline_commit": git(repo, "rev-parse", "HEAD"),
             "reason": f"已接纳的提交在分支 {side}。"},
        rounds=[{"branch": "side"}], frontier=[], pruned=[],
        status="finished", result={"stop_reason": "rounds"}, violations=(),   # D-02：cleanup 先看是否漂移定局
    )
    notes = asyncio.run(runner.cleanup())
    assert git(repo, "branch", "--format=%(refname:short)", "--list", "pl/*") == side
    assert notes == f"保留分支 {side}：终态处理提示引用了它"

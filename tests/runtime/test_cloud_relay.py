"""纯云端接力模式与 git 网络退避重试回归测试（离线假 CLI + 本地 bare origin）。"""
import asyncio
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from pulseloop.runtime.backends import agy_cloud as ac
from pulseloop.runtime.backends import cloud_git
from pulseloop.runtime.backends import codex_cloud as cc
from pulseloop.runtime.backends.agy_cloud import AgyCloudBackend
from pulseloop.runtime.backends.codex_cloud import CodexCloudBackend
from pulseloop.runtime.support import RuntimeFailure

FAKE_AGY = Path(__file__).with_name("fake_agy_cloud.py")
FAKE_CODEX = Path(__file__).with_name("fake_codex_cloud.py")


def git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()


def remote_branches(origin: Path) -> list[str]:
    out = git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return sorted(line for line in out.splitlines() if line)


@pytest.fixture
def cloud_repos(tmp_path: Path, monkeypatch):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    repo = tmp_path / "repo"
    git(tmp_path, "clone", str(origin), str(repo))
    git(repo, "config", "user.name", "Tester")
    git(repo, "config", "user.email", "tester@local")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    git(repo, "push", "-u", "origin", "main")

    agy_wrap = tmp_path / "fake-agy-cloud"
    agy_wrap.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(FAKE_AGY)!r}, run_name='__main__')\n", encoding="utf-8")
    agy_wrap.chmod(agy_wrap.stat().st_mode | stat.S_IEXEC)

    codex_wrap = tmp_path / "fake-codex-cloud"
    codex_wrap.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(FAKE_CODEX)!r}, run_name='__main__')\n", encoding="utf-8")
    codex_wrap.chmod(codex_wrap.stat().st_mode | stat.S_IEXEC)

    monkeypatch.setenv("PULSELOOP_AGY_CLOUD", str(agy_wrap))
    monkeypatch.setenv("PULSELOOP_CODEX_CLOUD", str(codex_wrap))
    monkeypatch.setattr(ac, "SETTLE_SECONDS", 0.2)
    monkeypatch.setattr(ac, "EXIT_GRACE", 0.5)
    return origin, repo, tmp_path / "agy.jsonl", tmp_path / "codex.jsonl"


def agy_env(log: Path, mode: str = "write") -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "FAKE_AGY_CLOUD_LOG": str(log),
        "FAKE_AGY_CLOUD_MODE": mode,
    }


def codex_env(log: Path, mode: str = "readonly") -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "FAKE_CODEX_CLOUD_LOG": str(log),
        "FAKE_CODEX_CLOUD_MODE": mode,
    }


def test_agy_write_to_codex_audit_pure_cloud_relay_zero_local_fetch_or_push(cloud_repos, monkeypatch):
    """纯云端接力：agy-cloud 写完不拉回本地且不删分支，codex-cloud 审计直接从 origin 拉该提交，全程零本地 push/fetch。"""
    origin, repo, agy_log, codex_log = cloud_repos
    base_sha = git(repo, "rev-parse", "HEAD")

    async def forbid_materialize(*_a, **_kw):
        raise AssertionError("纯云端接力模式下严禁物化远端代码到本地工作树")

    monkeypatch.setattr(ac, "_materialize_remote", forbid_materialize)
    monkeypatch.setattr(cc, "_materialize_remote", forbid_materialize)

    git_calls: list[tuple[str, ...]] = []
    real_git_with_retry = cloud_git.git_with_retry

    async def spy_git_with_retry(ws, *args, **kwargs):
        git_calls.append(tuple(args))
        return await real_git_with_retry(ws, *args, **kwargs)

    monkeypatch.setattr(cloud_git, "git_with_retry", spy_git_with_retry)

    # 1) 云端执行者（agy-cloud）写代码推到持久化分支 pl-cloud/task-01
    res = asyncio.run(
        AgyCloudBackend().run(
            "修复云端模块",
            repo,
            agy_env(agy_log, mode="write"),
            model="gemini-4-neon-xhigh",
            cloud_relay=True,
            cloud_branch="pl-cloud/task-01",
        )
    )
    assert res.exit_code == 0
    assert res.remote_ref is not None
    assert res.remote_ref["branch"] == "pl-cloud/task-01"
    assert res.remote_ref["base_sha"] == base_sha
    assert res.remote_ref["commit_sha"] != base_sha
    # 本地工作树完全不落盘，远端分支保留
    assert not (repo / "cloud_out.txt").exists()
    assert "pl-cloud/task-01" in remote_branches(origin)
    assert not any(a and a[0] in ("push", "fetch") for a in git_calls), git_calls

    # 2) 云端独立只读审计（codex-cloud）直接消费 remote_ref：本机零 git 网络调用
    git_calls.clear()
    audit_res = asyncio.run(
        CodexCloudBackend().run(
            "独立只读审计",
            repo,
            codex_env(codex_log, mode="readonly"),
            model="gpt-6.3-astra",
            read_only=True,
            cloud_relay=True,
            remote_ref=res.remote_ref,
        )
    )
    assert audit_res.exit_code == 0
    verdict = json.loads(audit_res.summary)
    assert verdict["verdict"] == "pass"
    assert "from_agy_cloud:" in verdict["reasons"][0]
    assert git_calls == [], f"云端只读接力审计不应触发本机 git 网络操作：{git_calls}"
    assert "pl-cloud/task-01" in remote_branches(origin)

    # 3) 续修（continue）直接在同一分支推进，保留原 base_sha，依然零本地 push/fetch
    git_calls.clear()
    res2 = asyncio.run(
        AgyCloudBackend().run(
            "按审计意见续修",
            repo,
            agy_env(agy_log, mode="write"),
            session_id=res.session_id,
            model="gemini-4-neon-xhigh",
            cloud_relay=True,
            cloud_branch="pl-cloud/task-01",
            remote_ref=res.remote_ref,
        )
    )
    assert res2.exit_code == 0
    assert res2.remote_ref["branch"] == "pl-cloud/task-01"
    assert res2.remote_ref["base_sha"] == base_sha
    assert res2.remote_ref["commit_sha"] != res.remote_ref["commit_sha"]
    assert not (repo / "cloud_out.txt").exists()
    assert not any(a and a[0] in ("push", "fetch") for a in git_calls), git_calls


def test_cloud_relay_falls_back_to_reported_sha_when_ls_remote_unavailable(cloud_repos, monkeypatch):
    """本地 ls-remote 临时断网（error）时，纯云端接力可凭云端回传的 PULSELOOP_CLOUD_COMMIT_SHA 拿到精确提交 SHA。"""
    origin, repo, agy_log, _ = cloud_repos

    async def broken_ls_remote(*_a, **_kw):
        return cloud_git.RemoteBranchQuery(status="error", sha=None, error="simulated network down")

    monkeypatch.setattr(ac, "_query_remote_branch", broken_ls_remote)
    events: list[dict] = []
    res = asyncio.run(
        AgyCloudBackend().run(
            "断网兜底测试",
            repo,
            agy_env(agy_log, mode="write"),
            model="gemini-4-neon-xhigh",
            on_event=events.append,
            cloud_relay=True,
            cloud_branch="pl-cloud/offline-sha",
        )
    )
    actual_sha = git(origin, "rev-parse", "refs/heads/pl-cloud/offline-sha")
    assert res.remote_ref["commit_sha"] == actual_sha
    assert any(e.get("type") == "warning" and actual_sha in e.get("message", "") for e in events), events


def test_cloud_relay_refuses_missing_branch_as_offline_fallback(cloud_repos, monkeypatch):
    """P0-4：接力模式下远端分支查询返回 missing（分支不存在，非断网 error）时，严禁把 missing 当断网兜底采纳 reported_sha。"""
    _, repo, agy_log, _ = cloud_repos
    monkeypatch.setattr(cloud_git, "RELAY_RECHECK_DELAY", 0.01)

    async def missing_ls_remote(*_a, **_kw):
        return cloud_git.RemoteBranchQuery(status="missing", sha=None)

    monkeypatch.setattr(ac, "_query_remote_branch", missing_ls_remote)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            AgyCloudBackend().run(
                "missing 拒收测试",
                repo,
                agy_env(agy_log, mode="write"),
                model="gemini-4-neon-xhigh",
                cloud_relay=True,
                cloud_branch="pl-cloud/missing-branch",
            )
        )
    assert caught.value.error["kind"] == "provider_error"
    assert "不存在" in caught.value.error["message"]


def test_query_remote_branch_tristate_and_exact_ref_match(tmp_path: Path, monkeypatch):
    """P0-4 + N25：三态查询区分 exists/missing/error，且逐行精确匹配 refs/heads/<branch> 绝不误取同尾其他 ref。"""
    sha_other = "1" * 40
    sha_exact = "2" * 40

    # 1) 仅存在同尾其他 ref，精确 refs/heads/foo 缺失 -> missing（严禁误取 sha_other）
    async def only_other_ref(*_a, **_kw):
        return f"{sha_other}\trefs/heads/sub/refs/heads/foo\n{sha_other}\trefs/heads/prefix-foo"

    monkeypatch.setattr(cloud_git, "git_with_retry", only_other_ref)
    q1 = asyncio.run(cloud_git.query_remote_branch(tmp_path, "foo"))
    assert q1.status == "missing" and q1.sha is None

    # 2) 多行中只有一行精确匹配 refs/heads/foo -> exists 且取精确 sha_exact
    async def multi_refs(*_a, **_kw):
        return f"{sha_other}\trefs/heads/sub/refs/heads/foo\n{sha_exact}\trefs/heads/foo"

    monkeypatch.setattr(cloud_git, "git_with_retry", multi_refs)
    q2 = asyncio.run(cloud_git.query_remote_branch(tmp_path, "foo"))
    assert q2.status == "exists" and q2.sha == sha_exact

    # 3) 输出非法（非 40 位 hex）-> error
    async def malformed(*_a, **_kw):
        return "not-a-valid-sha\trefs/heads/foo"

    monkeypatch.setattr(cloud_git, "git_with_retry", malformed)
    q3 = asyncio.run(cloud_git.query_remote_branch(tmp_path, "foo"))
    assert q3.status == "error" and q3.sha is None

    # 4) 网络异常 -> error
    async def network_err(*_a, **_kw):
        raise RuntimeFailure("provider_error", "network unreachable")

    monkeypatch.setattr(cloud_git, "git_with_retry", network_err)
    q4 = asyncio.run(cloud_git.query_remote_branch(tmp_path, "foo"))
    assert q4.status == "error" and q4.sha is None


def test_extract_reported_commit_sha_strict_protocol_line_and_conflict_rejection():
    """N09：仅匹配独立协议行、精确 40 位 hex 边界，拒绝 64 位截断、带前缀/后缀杂音及多值冲突。"""
    sha1 = "a" * 40
    sha2 = "b" * 40
    assert cloud_git.extract_reported_commit_sha(f"Done.\nPULSELOOP_CLOUD_COMMIT_SHA: {sha1}\n") == sha1
    assert cloud_git.extract_reported_commit_sha(f"  PULSELOOP_CLOUD_COMMIT_SHA: `{sha1}`  ") == sha1
    assert cloud_git.extract_reported_commit_sha(f"`AGY_CLOUD_COMMIT_SHA={sha1}`") == sha1
    # 重复相同值允许
    assert cloud_git.extract_reported_commit_sha(f"PULSELOOP_CLOUD_COMMIT_SHA: {sha1}\nPULSELOOP_CLOUD_COMMIT_SHA: {sha1}") == sha1
    # 拒绝 64 位 hex 截断
    assert cloud_git.extract_reported_commit_sha(f"PULSELOOP_CLOUD_COMMIT_SHA: {'a' * 64}") is None
    # 拒绝前缀杂音与后缀杂音
    assert cloud_git.extract_reported_commit_sha(f"echo PULSELOOP_CLOUD_COMMIT_SHA: {sha1}") is None
    assert cloud_git.extract_reported_commit_sha(f"> PULSELOOP_CLOUD_COMMIT_SHA: {sha1}") is None
    assert cloud_git.extract_reported_commit_sha(f"PULSELOOP_CLOUD_COMMIT_SHA: {sha1} trailing") is None
    # 多个冲突值拒收
    assert cloud_git.extract_reported_commit_sha(f"PULSELOOP_CLOUD_COMMIT_SHA: {sha1}\nPULSELOOP_CLOUD_COMMIT_SHA: {sha2}") is None


def test_sanitize_origin_url_strips_https_credentials_in_prompt_and_remote_ref(cloud_repos):
    """P1-7：剥离 HTTPS origin 中的 user:pass@ 凭据，保证提示词与 remote_ref.origin 不含凭据。"""
    assert cloud_git.sanitize_origin_url("https://alice:s3cr3t@github.com/org/repo.git") == "https://github.com/org/repo.git"
    assert cloud_git.sanitize_origin_url("https://ghp_token123@github.com:8443/org/repo.git") == "https://github.com:8443/org/repo.git"
    assert cloud_git.sanitize_origin_url("git@github.com:org/repo.git") == "git@github.com:org/repo.git"
    assert cloud_git.sanitize_origin_url("/tmp/origin.git") == "/tmp/origin.git"
    assert ac._cloud_clone_url("https://user:pass@github.com/org/repo.git") == "https://github.com/org/repo.git"

    norm = cloud_git.normalize_remote_ref({
        "origin": "https://bot:secret_tok@github.com/org/repo.git",
        "branch": "pl-cloud/b1",
        "base_sha": "1" * 40,
        "commit_sha": "2" * 40,
    })
    assert norm is not None and norm["origin"] == "https://github.com/org/repo.git"

    _, repo, _, _ = cloud_repos
    # 校验 prepare_cloud_start 对 upstream origin 与仓库 origin 都会剥离凭据
    start = asyncio.run(
        cloud_git.prepare_cloud_start(
            repo,
            backend_name="agy-cloud",
            relay=True,
            read_only=True,
            remote_ref={
                "origin": "https://tok_user:topsecret@github.com/org/repo.git",
                "branch": "pl-cloud/b1",
                "base_sha": "1" * 40,
                "commit_sha": "2" * 40,
            },
        )
    )
    assert "topsecret" not in start["origin"] and "tok_user" not in start["origin"]
    assert start["origin"] == "https://github.com/org/repo.git"


def test_redo_reusing_same_branch_does_not_steal_previous_round_commit(cloud_repos):
    """P0-1：prepare_cloud_start 记录 initial_target_tip，redo 复用同分支但未推新提交时绝不误收上轮旧提交。"""
    origin, repo, agy_log, _ = cloud_repos
    branch = "pl-cloud/redo-reuse-01"
    # Round 1 正常写入并推进分支到 B
    res1 = asyncio.run(
        AgyCloudBackend().run(
            "第一轮实现",
            repo,
            agy_env(agy_log, mode="write"),
            model="gemini-4-neon-xhigh",
            cloud_relay=True,
            cloud_branch=branch,
        )
    )
    sha_r1 = res1.remote_ref["commit_sha"]
    assert sha_r1 == git(origin, "rev-parse", f"refs/heads/{branch}")

    # 验证 prepare_cloud_start 在 redo（remote_ref=None 复用同分支）时记录 initial_target_tip == sha_r1
    start = asyncio.run(
        cloud_git.prepare_cloud_start(
            repo,
            backend_name="agy-cloud",
            relay=True,
            read_only=False,
            cloud_branch=branch,
            remote_ref=None,
        )
    )
    assert start["initial_target_tip"] == sha_r1
    assert not cloud_git.is_new_commit(sha_r1, seed_sha=start["start_sha"], initial_target_tip=sha_r1)

    # Round 2（redo）：若本轮未推新提交，分支仍停在 sha_r1，必须明确拒收而非误收上轮 sha_r1
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            AgyCloudBackend().run(
                "redo 重做未推",
                repo,
                agy_env(agy_log, mode="no_push_complete"),
                model="gemini-4-neon-xhigh",
                cloud_relay=True,
                cloud_branch=branch,
            )
        )
    assert caught.value.error["kind"] == "backend_error"
    assert "旧提交" in caught.value.error["message"]


def test_delete_remote_branch_uses_force_with_lease_and_preserves_advanced_branch(cloud_repos):
    """P0-6：传统桥接删除临时分支使用 --force-with-lease，若远端已推进到新提交则保留分支不删。"""
    origin, repo, _, _ = cloud_repos
    sha1 = git(repo, "rev-parse", "HEAD")
    git(repo, "push", "-q", "origin", f"{sha1}:refs/heads/pl-tmp/lease-test")

    # 模拟云端随后又推了新提交 sha2 到同一分支
    (repo / "extra.txt").write_text("newer\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "newer")
    sha2 = git(repo, "rev-parse", "HEAD")
    git(repo, "push", "-q", "origin", f"{sha2}:refs/heads/pl-tmp/lease-test")

    warnings: list[dict] = []
    # 以旧 expected_sha=sha1 尝试删除 -> lease 不匹配，必须保留分支！
    deleted = asyncio.run(
        cloud_git.delete_remote_branch(repo, "pl-tmp/lease-test", expected_sha=sha1, on_warning=warnings.append)
    )
    assert deleted is False
    assert "pl-tmp/lease-test" in remote_branches(origin)
    assert any("已保留" in w.get("message", "") for w in warnings), warnings

    # 以最新 expected_sha=sha2 删除 -> 成功清理
    deleted2 = asyncio.run(cloud_git.delete_remote_branch(repo, "pl-tmp/lease-test", expected_sha=sha2))
    assert deleted2 is True
    assert "pl-tmp/lease-test" not in remote_branches(origin)


def test_legacy_bridge_cleanup_preserves_branch_on_ls_remote_query_error(cloud_repos, monkeypatch):
    """P0-4：传统桥接异常清理时，若查询远端分支返回 error，必须保守保留临时分支不删。"""
    origin, repo, agy_log, _ = cloud_repos

    async def boom_materialize(*_a, **_kw):
        raise RuntimeFailure("provider_error", "materialize failed")

    async def query_err(*_a, **_kw):
        return cloud_git.RemoteBranchQuery(status="error", sha=None, error="ls-remote timeout")

    monkeypatch.setattr(ac, "_materialize_remote", boom_materialize)
    monkeypatch.setattr(ac, "_query_remote_branch", query_err)

    with pytest.raises(RuntimeFailure):
        asyncio.run(
            AgyCloudBackend().run(
                "异常保留测试",
                repo,
                agy_env(agy_log, mode="write"),
                model="gemini-4-neon-xhigh",
                cloud_relay=False,
            )
        )
    assert any(b.startswith("pl-agy-cloud/") for b in remote_branches(origin))


def test_relay_rejects_conflicting_reported_sha_vs_other_non_seed_commit(cloud_repos, monkeypatch):
    """N10：本轮报告了 reported_sha 且远端分支指向另一个不同的非 seed 提交 C 时，短复核后仍冲突则明确拒收。"""
    _, repo, agy_log, _ = cloud_repos
    monkeypatch.setattr(cloud_git, "RELAY_RECHECK_DELAY", 0.01)

    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            AgyCloudBackend().run(
                "冲突 SHA 拒收",
                repo,
                agy_env(agy_log, mode="conflicting_reported_sha"),
                model="gemini-4-neon-xhigh",
                cloud_relay=True,
                cloud_branch="pl-cloud/conflict-n10",
            )
        )
    assert caught.value.error["kind"] == "provider_error"
    assert "冲突" in caught.value.error["message"]


def test_materialize_remote_p0_8_nested_empty_ignored_dir_ignored_parent_and_atomic_preflight(tmp_path: Path):
    """P0-8 边界回归：空嵌套忽略子目录、父目录被忽略、祖先路径为忽略文件时均原子拒收，且不破坏 process.json。"""
    from pulseloop.runtime.supervisor import process_dir

    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(repo))
    git(repo, "config", "user.name", "Tester")
    git(repo, "config", "user.email", "tester@local")
    (repo / ".gitignore").write_text(".venv/\npkg/empty_cache/\nignored_blob\n", encoding="utf-8")
    (repo / "app.py").write_text("V = 1\n", encoding="utf-8")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "mod.py").write_text("M = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    git(repo, "push", "-q", "-u", "origin", "main")
    seed_sha = git(repo, "rev-parse", "HEAD")

    def push_remote_branch(branch: str, mutate) -> None:
        scratch = tmp_path / f"vm_{branch.replace('/', '_')}"
        git(tmp_path, "clone", "-q", str(origin), str(scratch))
        git(scratch, "config", "user.name", "Cloud")
        git(scratch, "config", "user.email", "cloud@local")
        mutate(scratch)
        git(scratch, "add", "-A")
        git(scratch, "commit", "-qm", f"change {branch}")
        git(scratch, "push", "-q", "-f", "origin", f"HEAD:refs/heads/{branch}")

    # 1) 本地有空嵌套忽略子目录 pkg/empty_cache/，远端把 pkg/ 替换成文件 pkg 并同时修改 app.py
    (repo / "pkg" / "empty_cache").mkdir()
    push_remote_branch(
        "pl-test/nested-empty",
        lambda vm: (
            (vm / "app.py").write_text("V = 2\n", encoding="utf-8"),
            (vm / "pkg" / "mod.py").unlink(),
            (vm / "pkg").rmdir(),
            (vm / "pkg").write_text("file replacing dir\n", encoding="utf-8"),
        ),
    )
    proc_dir = tmp_path / "proc_guard"
    proc_dir.mkdir()
    sentinel = {"pid": 424242, "pgid": 424242, "session": 424242}
    (proc_dir / "process.json").write_text(json.dumps(sentinel), encoding="utf-8")

    async def run_with_proc_dir(branch: str):
        tok = process_dir.set(proc_dir)
        try:
            return await cloud_git.materialize_remote(repo, branch, seed_sha, backend_name="agy-cloud")
        finally:
            process_dir.reset(tok)

    with pytest.raises(RuntimeFailure) as c1:
        asyncio.run(run_with_proc_dir("pl-test/nested-empty"))
    assert c1.value.error["kind"] == "provider_error"
    assert (repo / "pkg" / "empty_cache").is_dir()
    assert (repo / "app.py").read_text(encoding="utf-8") == "V = 1\n"
    assert json.loads((proc_dir / "process.json").read_text(encoding="utf-8")) == sentinel

    # 2) 本地有空忽略目录 .venv/，远端强行写入 .venv/injected.txt 并修改 app.py
    (repo / ".venv").mkdir()
    push_remote_branch(
        "pl-test/ignored-parent",
        lambda vm: (
            (vm / "app.py").write_text("V = 3\n", encoding="utf-8"),
            (vm / ".venv").mkdir(exist_ok=True),
            (vm / ".venv" / "injected.txt").write_text("x\n", encoding="utf-8"),
            git(vm, "add", "-f", ".venv/injected.txt"),
        ),
    )
    with pytest.raises(RuntimeFailure) as c2:
        asyncio.run(run_with_proc_dir("pl-test/ignored-parent"))
    assert c2.value.error["kind"] == "provider_error"
    assert not (repo / ".venv" / "injected.txt").exists()
    assert (repo / "app.py").read_text(encoding="utf-8") == "V = 1\n"

    # 3) 本地有被忽略的文件 ignored_blob，远端新增 ignored_blob/child.txt 并修改 app.py：预检必须原子拒收
    (repo / "ignored_blob").write_text("local_secret\n", encoding="utf-8")
    push_remote_branch(
        "pl-test/ancestor-ignored-file",
        lambda vm: (
            (vm / "app.py").write_text("V = 4\n", encoding="utf-8"),
            (vm / "ignored_blob").mkdir(exist_ok=True),
            (vm / "ignored_blob" / "child.txt").write_text("y\n", encoding="utf-8"),
            git(vm, "add", "-f", "ignored_blob/child.txt"),
        ),
    )
    with pytest.raises(RuntimeFailure) as c3:
        asyncio.run(run_with_proc_dir("pl-test/ancestor-ignored-file"))
    assert c3.value.error["kind"] == "provider_error"
    assert (repo / "ignored_blob").read_text(encoding="utf-8") == "local_secret\n"
    assert (repo / "app.py").read_text(encoding="utf-8") == "V = 1\n"


def test_check_ignore_nonzero_error_conservatively_raises(tmp_path: Path, monkeypatch):
    """P0-8：git check-ignore 返回非 0/1 退出码（如 128）时必须显式保守报错，绝不静默当未忽略。"""
    (tmp_path / ".venv").mkdir()

    async def failing_run_process(*_a, **_kw):
        return SimpleNamespace(
            exit_code=128,
            stdout="",
            stderr="fatal: bad pathspec\n",
            timed_out=False,
            idle_timed_out=False,
            killed=False,
            seconds=0.01,
        )

    monkeypatch.setattr(cloud_git, "run_process", failing_run_process)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(cloud_git._path_is_ignored_dir(tmp_path, ".venv"))
    assert caught.value.error["kind"] == "provider_error"
    assert "128" in caught.value.error["message"]


def test_git_with_retry_retries_transient_128_and_fails_fast_on_auth(tmp_path: Path, monkeypatch):
    """git_with_retry 对瞬时网络 128 自动退避重试，对鉴权类确定性错误立即暴露真实 stderr 不瞎重试。"""
    attempts_seen = 0

    async def fake_run_process(argv, **_kw):
        nonlocal attempts_seen
        attempts_seen += 1
        if attempts_seen < 3:
            return SimpleNamespace(
                exit_code=128,
                stdout="",
                stderr="fatal: unable to access 'https://github.com/o/r.git/': Failed to connect: Operation timed out\n",
                timed_out=False,
                idle_timed_out=False,
                killed=False,
                seconds=1.0,
            )
        return SimpleNamespace(
            exit_code=0, stdout="ok\n", stderr="", timed_out=False, idle_timed_out=False, killed=False, seconds=0.1
        )

    monkeypatch.setattr(cloud_git, "run_process", fake_run_process)
    warnings: list[dict] = []
    out = asyncio.run(
        cloud_git.git_with_retry(
            tmp_path,
            "fetch",
            "origin",
            stage="agy-cloud 拉取远端分支",
            attempts=3,
            backoffs=(0.01, 0.01),
            on_warning=warnings.append,
        )
    )
    assert out == "ok"
    assert attempts_seen == 3
    assert len(warnings) == 2
    assert "Operation timed out" in warnings[0]["message"]

    # 确定性认证错误：只试 1 次，且 error.message 含阶段名与真实 git stderr
    auth_calls = 0

    async def fake_auth_fail(argv, **_kw):
        nonlocal auth_calls
        auth_calls += 1
        return SimpleNamespace(
            exit_code=128,
            stdout="",
            stderr="remote: Invalid username or token.\nfatal: Authentication failed for 'https://github.com/o/r.git/'\n",
            timed_out=False,
            idle_timed_out=False,
            killed=False,
            seconds=0.2,
        )

    monkeypatch.setattr(cloud_git, "run_process", fake_auth_fail)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            cloud_git.git_with_retry(
                tmp_path,
                "push",
                "origin",
                stage="agy-cloud 推送种子快照",
                attempts=3,
                backoffs=(0.01, 0.01),
            )
        )
    assert auth_calls == 1
    assert caught.value.error["kind"] == "provider_error"
    assert caught.value.error["exit_code"] == 128
    assert "agy-cloud 推送种子快照" in caught.value.error["message"]
    assert "Authentication failed" in caught.value.error["message"]


def test_protected_target_branch_rejected():
    for bad in ("main", "master", "refs/heads/main", "refs/heads/master"):
        with pytest.raises(RuntimeFailure) as caught:
            cloud_git.resolve_target_branch(cloud_branch=bad)
        assert caught.value.error["kind"] == "backend_error"

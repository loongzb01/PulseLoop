"""ClaudeCloudBackend 离线回归：纯云端接力、传统桥接、无头续接、只读审计、信任门控与错误分类。"""
import asyncio
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from pulseloop.runtime.backends import claude_cloud as cc
from pulseloop.runtime.backends import cloud_git
from pulseloop.runtime.backends.claude_cloud import ClaudeCloudBackend
from pulseloop.runtime.support import RuntimeFailure

FAKE = Path(__file__).with_name("fake_claude_cloud.py")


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

    wrap = tmp_path / "fake-claude-cloud"
    wrap.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(FAKE)!r}, run_name='__main__')\n", encoding="utf-8")
    wrap.chmod(wrap.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PULSELOOP_CLAUDE_CLOUD", str(wrap))
    monkeypatch.setattr(cc, "GIT_POLL_INTERVAL", 0.05)
    monkeypatch.setattr(cc, "INSPECT_AFTER", 0.05)
    monkeypatch.setattr(cc, "INSPECT_INTERVAL", 0.05)
    monkeypatch.setattr(cc, "READONLY_INSPECT_AFTER", 0.05)
    monkeypatch.setattr(cc, "READONLY_INSPECT_INTERVAL", 0.05)
    return origin, repo, tmp_path / "calls.jsonl", tmp_path / "state.json"


def fake_env(log: Path, state: Path, mode: str = "write", **extra) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "CLAUDECODE": "1",
        "CLAUDE_CODE_TEST": "strip-me",
        "FAKE_CLAUDE_CLOUD_LOG": str(log),
        "FAKE_CLAUDE_CLOUD_STATE": str(state),
        "FAKE_CLAUDE_CLOUD_MODE": mode,
        **extra,
    }


def test_claude_cloud_pure_relay_write_continue_and_readonly_audit(cloud_repos, monkeypatch):
    """纯云端接力：零本地 push/fetch、持久化分支不删、无头续接同分支、只读审计直连 origin。"""
    origin, repo, log, state = cloud_repos
    base_sha = git(repo, "rev-parse", "HEAD")

    async def forbid_materialize(*_a, **_kw):
        raise AssertionError("纯云端接力模式下不得物化到本地工作树")

    monkeypatch.setattr(cc, "_materialize_remote", forbid_materialize)
    git_calls: list[tuple[str, ...]] = []
    real_git_with_retry = cloud_git.git_with_retry

    async def spy_git(ws, *args, **kwargs):
        git_calls.append(tuple(args))
        return await real_git_with_retry(ws, *args, **kwargs)

    monkeypatch.setattr(cloud_git, "git_with_retry", spy_git)

    # 1) Turn 1：云端写入并推送到持久化分支 pl-cloud/opus-01
    res1 = asyncio.run(
        ClaudeCloudBackend().run(
            "实现核心逻辑",
            repo,
            fake_env(log, state, mode="write"),
            model="claude-opus-5-5",
            effort="high",
            cloud_relay=True,
            cloud_branch="pl-cloud/opus-01",
        )
    )
    assert res1.exit_code == 0
    assert res1.session_id.startswith("session_")
    assert res1.remote_ref["branch"] == "pl-cloud/opus-01"
    assert res1.remote_ref["base_sha"] == base_sha
    assert res1.remote_ref["commit_sha"] != base_sha
    assert not (repo / "cloud_out.txt").exists()
    assert "pl-cloud/opus-01" in remote_branches(origin)
    assert not any(a and a[0] in ("push", "fetch") for a in git_calls), git_calls

    # 2) Turn 2：无头续接（--cloud <id> -p），同分支推进并保留原 base_sha
    git_calls.clear()
    res2 = asyncio.run(
        ClaudeCloudBackend().run(
            "按审计意见续修",
            repo,
            fake_env(log, state, mode="write"),
            session_id=res1.session_id,
            model="claude-opus-5-5",
            effort="high",
            cloud_relay=True,
            cloud_branch="pl-cloud/opus-01",
            remote_ref=res1.remote_ref,
        )
    )
    assert res2.exit_code == 0
    assert res2.session_id == res1.session_id
    assert res2.remote_ref["branch"] == "pl-cloud/opus-01"
    assert res2.remote_ref["base_sha"] == base_sha
    assert res2.remote_ref["commit_sha"] != res1.remote_ref["commit_sha"]
    assert not (repo / "cloud_out.txt").exists()
    assert not any(a and a[0] in ("push", "fetch") for a in git_calls), git_calls

    # 3) 只读审计直接消费 remote_ref：本机零 git 网络调用
    git_calls.clear()
    audit_res = asyncio.run(
        ClaudeCloudBackend().run(
            "独立只读审计",
            repo,
            fake_env(log, state, mode="readonly"),
            model="claude-opus-5-5",
            effort="high",
            read_only=True,
            cloud_relay=True,
            remote_ref=res2.remote_ref,
        )
    )
    assert audit_res.exit_code == 0
    verdict = json.loads(audit_res.summary)
    assert verdict["verdict"] == "pass"
    assert "turn2_resumed" in verdict["reasons"][0]
    assert git_calls == [], git_calls
    assert "pl-cloud/opus-01" in remote_branches(origin)

    calls = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(c["kind"] == "bootstrap" and c["model"] == "claude-opus-5-5" and c["effort"] == "high" for c in calls)
    assert any(c["kind"] == "resume" and c["session_id"] == res1.session_id for c in calls)


def test_claude_cloud_legacy_bridge_materializes_and_cleans_temp_branch(cloud_repos):
    """传统桥接模式（cloud_relay=False）：物化远端改动到本地，不移动 HEAD，清理临时分支。"""
    origin, repo, log, state = cloud_repos
    head_before = git(repo, "rev-parse", "HEAD")
    (repo / "local_dirty.txt").write_text("seed_v1\n", encoding="utf-8")

    res = asyncio.run(
        ClaudeCloudBackend().run(
            "修复并回传",
            repo,
            fake_env(log, state, mode="write"),
            model="claude-opus-5-5",
            cloud_relay=False,
        )
    )
    assert res.exit_code == 0
    assert res.remote_ref is None
    assert (repo / "cloud_out.txt").read_text(encoding="utf-8").strip() == "from_claude_cloud:seed_v1"
    assert (repo / "nested" / "mod.py").read_text(encoding="utf-8").strip() == "VALUE = 77"
    assert git(repo, "rev-parse", "HEAD") == head_before
    assert remote_branches(origin) == ["main"]


def test_claude_cloud_trust_prompt_requires_explicit_opt_in(cloud_repos):
    """默认拒绝文件夹信任弹窗（workspace_untrusted）；显式开启 PULSELOOP_CLAUDE_CLOUD_TRUST_WORKSPACE=1 才放行。"""
    origin, repo, log, state = cloud_repos
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            ClaudeCloudBackend().run(
                "信任门控测试",
                repo,
                fake_env(log, state, mode="trust_prompt"),
                model="claude-opus-5-5",
                cloud_relay=True,
                cloud_branch="pl-cloud/trust-01",
            )
        )
    assert caught.value.error["kind"] == "provider_error"
    assert "workspace_untrusted" in caught.value.error["message"]

    res = asyncio.run(
        ClaudeCloudBackend().run(
            "已授权仓库测试",
            repo,
            fake_env(log, state, mode="trust_prompt", PULSELOOP_CLAUDE_CLOUD_TRUST_WORKSPACE="1"),
            model="claude-opus-5-5",
            cloud_relay=True,
            cloud_branch="pl-cloud/trust-02",
        )
    )
    assert res.exit_code == 0
    assert "pl-cloud/trust-02" in remote_branches(origin)


def test_claude_cloud_errors_and_guards(cloud_repos):
    origin, repo, log, state = cloud_repos
    # 额度受限 → quota_exhausted
    with pytest.raises(RuntimeFailure) as q:
        asyncio.run(ClaudeCloudBackend().run("t", repo, fake_env(log, state, mode="quota"), model="claude-opus-5-5", cloud_relay=True))
    assert q.value.error["kind"] == "quota_exhausted"

    # 未登录 → provider_error
    with pytest.raises(RuntimeFailure) as a:
        asyncio.run(ClaudeCloudBackend().run("t", repo, fake_env(log, state, mode="auth"), model="claude-opus-5-5", cloud_relay=True))
    assert a.value.error["kind"] == "provider_error"

    # needs_decision → backend_error 透出问题
    with pytest.raises(RuntimeFailure) as nd:
        asyncio.run(ClaudeCloudBackend().run("t", repo, fake_env(log, state, mode="needs_decision"), model="claude-opus-5-5", cloud_relay=True))
    assert nd.value.error["kind"] == "backend_error"
    assert "test_timing" in nd.value.error["message"]

    # gitlink 在传统桥接模式下拒收并清理临时分支
    with pytest.raises(RuntimeFailure) as gl:
        asyncio.run(ClaudeCloudBackend().run("t", repo, fake_env(log, state, mode="gitlink"), model="claude-opus-5-5", cloud_relay=False))
    assert gl.value.error["kind"] == "invalid_output"
    assert remote_branches(origin) == ["main"]

    # 能力边界：no_tools / network=False / 非法 effort
    with pytest.raises(RuntimeFailure):
        asyncio.run(ClaudeCloudBackend().run("t", repo, fake_env(log, state), no_tools=True))
    with pytest.raises(RuntimeFailure):
        asyncio.run(ClaudeCloudBackend().run("t", repo, fake_env(log, state), network=False))
    with pytest.raises(RuntimeFailure):
        asyncio.run(ClaudeCloudBackend().run("t", repo, fake_env(log, state), effort="ultra"))


def test_claude_cloud_zero_teleport_on_normal_push_and_haiku_probe_on_readonly(cloud_repos):
    """写模式 ls-remote 检测到新推送后零 --teleport 调用；只读探查默认切 claude-haiku-5-5 且不覆盖主模型。"""
    origin, repo, log, state = cloud_repos
    res = asyncio.run(
        ClaudeCloudBackend().run(
            "正常推送无需探查",
            repo,
            fake_env(log, state, mode="write"),
            model="claude-opus-5-5",
            cloud_relay=True,
            cloud_branch="pl-cloud/no-tp-01",
        )
    )
    assert res.exit_code == 0 and res.model == "claude-opus-5-5"
    calls = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert not any(c["kind"] == "teleport" for c in calls), f"正常推送后不应再调 --teleport 烧额度：{calls}"

    # 只读审计必须走 --teleport：确认使用 claude-haiku-5-5 探查且返回的主模型仍为 claude-opus-5-5
    log.unlink()
    audit_res = asyncio.run(
        ClaudeCloudBackend().run(
            "只读审计探查模型校验",
            repo,
            fake_env(log, state, mode="readonly"),
            model="claude-opus-5-5",
            read_only=True,
            cloud_relay=True,
            remote_ref=res.remote_ref,
        )
    )
    assert audit_res.exit_code == 0 and audit_res.model == "claude-opus-5-5"
    audit_calls = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    tp = [c for c in audit_calls if c["kind"] == "teleport"]
    assert tp and all(c["probe_model"] == "claude-haiku-5-5" for c in tp), tp


def test_claude_cloud_continue_ignores_stale_previous_turn_reply_and_waits_for_push(cloud_repos):
    """回归 jw18-b-b01 #3 线上 bug：续修时 --teleport 读到上一轮旧回复（旧 turn_id）不得误判完成，应继续等到新提交。"""
    origin, repo, log, state = cloud_repos
    res1 = asyncio.run(
        ClaudeCloudBackend().run(
            "第一轮实现",
            repo,
            fake_env(log, state, mode="write"),
            model="claude-opus-5-5",
            cloud_relay=True,
            cloud_branch="pl-cloud/stale-01",
        )
    )
    sha1 = res1.remote_ref["commit_sha"]

    # 第二轮续修：首轮 --teleport 返回旧 turn_id 的 completed（含旧 summary 与旧 commit_sha），随后才推新提交；
    # 宿主必须丢弃整份旧回复（含 summary 与 reported_sha），并收到新 SHA
    res2 = asyncio.run(
        ClaudeCloudBackend().run(
            "第二轮续修",
            repo,
            fake_env(log, state, mode="stale_then_push"),
            session_id=res1.session_id,
            model="claude-opus-5-5",
            cloud_relay=True,
            cloud_branch="pl-cloud/stale-01",
            remote_ref=res1.remote_ref,
        )
    )
    assert res2.exit_code == 0
    assert res2.remote_ref["commit_sha"] != sha1
    assert res2.remote_ref["commit_sha"] != "c" * 40
    assert res2.remote_ref["commit_sha"] == git(origin, "rev-parse", "refs/heads/pl-cloud/stale-01")
    assert "STALE_PREVIOUS_TURN_SUMMARY_MUST_BE_DROPPED" not in res2.summary


def test_claude_cloud_stale_turn_id_never_reuses_old_summary_even_when_push_confirmed(cloud_repos, monkeypatch):
    """P0-3 + N13：即使远端已有新提交，旧 Turn ID 的探查回复也必须整份丢弃，不得沿用旧 summary。"""
    origin, repo, log, state = cloud_repos
    res1 = asyncio.run(
        ClaudeCloudBackend().run(
            "第一轮实现",
            repo,
            fake_env(log, state, mode="write"),
            model="claude-opus-5-5",
            cloud_relay=True,
            cloud_branch="pl-cloud/stale-sum-01",
        )
    )
    # 拉长 git 轮询间隔，强制先触发 --teleport 读到旧 Turn ID 的回复，再由 ls-remote 确认新提交
    monkeypatch.setattr(cc, "GIT_POLL_INTERVAL", 5.0)
    monkeypatch.setattr(cc, "INSPECT_AFTER", 0.02)
    res2 = asyncio.run(
        ClaudeCloudBackend().run(
            "第二轮续修",
            repo,
            fake_env(log, state, mode="stale_with_push_already"),
            session_id=res1.session_id,
            model="claude-opus-5-5",
            cloud_relay=True,
            cloud_branch="pl-cloud/stale-sum-01",
            remote_ref=res1.remote_ref,
        )
    )
    assert res2.exit_code == 0
    assert res2.remote_ref["commit_sha"] == git(origin, "rev-parse", "refs/heads/pl-cloud/stale-sum-01")
    assert res2.remote_ref["commit_sha"] != "d" * 40
    assert "STALE_SUMMARY_DO_NOT_USE" not in res2.summary


def test_claude_cloud_probe_parser_rejects_is_error_unknown_state_and_corrupt_json():
    """P1-14 + N14：信封 is_error、未知 state（如 pending）、损坏 JSON 必须归类为 probe_error，严禁落入 completed。"""
    # 1) 信封 is_error=True
    p1 = cc._parse_probe_payload(json.dumps({"type": "result", "is_error": True, "result": "completed successfully"}))
    assert p1["state"] == "probe_error"

    # 2) 未知 state（如 pending）
    p2 = cc._parse_probe_payload(json.dumps({"type": "result", "result": json.dumps({"state": "pending", "summary": "wait"})}))
    assert p2["state"] == "probe_error"

    # 3) 损坏内层 JSON
    p3 = cc._parse_probe_payload(json.dumps({"type": "result", "result": "{not valid json"}))
    assert p3["state"] == "probe_error"

    # 4) 损坏外层 stdout
    p4 = cc._parse_probe_payload("<<<not json at all>>>")
    assert p4["state"] == "probe_error"


def test_claude_cloud_probe_failures_reset_after_still_working(cloud_repos):
    """N15：连续探查失败计数在有效 still_working 后重置归零（2 错 + 1 still_working + 2 错 + completed 应成功）。"""
    _, repo, log, state = cloud_repos
    res = asyncio.run(
        ClaudeCloudBackend().run(
            "探查计数重置测试",
            repo,
            fake_env(log, state, mode="probe_flaky_reset"),
            model="claude-opus-5-5",
            read_only=True,
            cloud_relay=True,
        )
    )
    assert res.exit_code == 0
    verdict = json.loads(res.summary)
    assert verdict["verdict"] == "pass"


def test_claude_cloud_bootstrap_split_session_id_captures_full_id(cloud_repos):
    """P2-1：PTY 引导阶段对 session_id 加终止边界并排空覆盖，分片截断时必须拿到完整 ID。"""
    _, repo, log, state = cloud_repos
    res = asyncio.run(
        ClaudeCloudBackend().run(
            "分片 ID 测试",
            repo,
            fake_env(log, state, mode="split_session_id"),
            model="claude-opus-5-5",
            cloud_relay=True,
            cloud_branch="pl-cloud/split-sid",
        )
    )
    assert res.exit_code == 0
    assert res.session_id == "session_01SplitChunkFullId999888"


def test_claude_cloud_bootstrap_double_cancel_closes_fd_and_reclaims(cloud_repos, monkeypatch):
    """P2-3：PTY 引导清理阶段遭遇二次取消时仍必须跑完回收并关闭 master FD。"""
    _, repo, log, state = cloud_repos
    closed_fds: list[int] = []
    real_close = os.close

    def spy_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    reclaim_done = False
    real_reclaim = cc._reclaim_session

    async def slow_reclaim(pid: int):
        nonlocal reclaim_done
        await asyncio.sleep(0.15)
        res = await real_reclaim(pid)
        reclaim_done = True
        return res

    monkeypatch.setattr(cc.os, "close", spy_close)
    monkeypatch.setattr(cc, "_reclaim_session", slow_reclaim)

    async def runner():
        child_env = cc._scrub_env(fake_env(log, state, mode="bootstrap_hang"))
        binary = os.environ["PULSELOOP_CLAUDE_CLOUD"]
        task = asyncio.create_task(
            cc._bootstrap_session(
                binary,
                repo,
                child_env,
                "hang prompt",
                model="claude-opus-5-5",
                effort=None,
                trust_workspace=False,
                timeout=10.0,
            )
        )
        await asyncio.sleep(0.15)
        task.cancel()
        await asyncio.sleep(0.05)
        # 二次取消：cleanup 必须循环 shield 等待直到回收与 FD 关闭完成
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(runner())
    assert reclaim_done is True
    assert len(closed_fds) >= 2  # slave + master 均已关闭


def test_claude_cloud_enforces_idle_timeout_with_shared_deadline(cloud_repos):
    """P2-3 + N15：落实 idle_timeout，云端持续无进展时按 idle_timeout 及时超时而不空等总时限。"""
    _, repo, log, state = cloud_repos
    import time

    t0 = time.monotonic()
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            ClaudeCloudBackend().run(
                "空闲超时测试",
                repo,
                fake_env(log, state, mode="always_still_working"),
                model="claude-opus-5-5",
                read_only=True,
                cloud_relay=True,
                timeout=15.0,
                idle_timeout=0.35,
            )
        )
    elapsed = time.monotonic() - t0
    assert caught.value.error["kind"] == "timeout"
    assert "空闲时限" in caught.value.error["message"]
    assert elapsed < 4.0

"""AgyCloudBackend 离线集成与回放单测（2026-12-17）：裸远端 origin.git + fake_agy_cloud.py 模拟 PTY TUI 与双向 Git 快照桥接。"""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import subprocess

import pytest

from pulseloop.runtime import workspace
from pulseloop.runtime.backends import agy_cloud as ac
from pulseloop.runtime.backends.agy_cloud import AgyCloudBackend, _VT100Screen, _cloud_clone_url, _extract_summary
from pulseloop.runtime.nodes.base import run as run_node
from pulseloop.runtime.support import RuntimeFailure

pytestmark = pytest.mark.integration
FAKE = Path(__file__).with_name("fake_agy_cloud.py")


@pytest.fixture
def cloud_repos(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    repo = tmp_path / "cloud_ws"
    log = tmp_path / "calls.jsonl"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    (repo / "to_delete.txt").write_text("bye\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-qm", "init"],
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "-u", "origin", "main"], check=True)
    monkeypatch.setenv("PULSELOOP_AGY_CLOUD", str(FAKE))
    monkeypatch.setattr(ac, "SETTLE_SECONDS", 0.1)
    monkeypatch.setattr(ac, "UNMARKED_SETTLE_SECONDS", 0.3)
    return origin, repo, log


def fake_env(log: Path, mode: str = "write", **extra) -> dict[str, str]:
    return {"FAKE_AGY_CLOUD_LOG": str(log), "FAKE_AGY_CLOUD_MODE": mode, **extra}


def remote_branches(origin: Path) -> list[str]:
    out = subprocess.check_output(
        ["git", "--git-dir", str(origin), "for-each-ref", "--format=%(refname:short)", "refs/heads/"], text=True
    )
    return [line.strip() for line in out.splitlines() if line.strip()]


def read_calls(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_write_turn_syncs_uncommitted_seed_materializes_cloud_tree_preserves_head_and_cleans_remote(cloud_repos):
    origin, repo, log = cloud_repos
    head_before = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    (repo / "local_dirty.txt").write_text("unpushed_local_state\n", encoding="utf-8")
    (repo / ".venv").mkdir()
    (repo / ".venv" / "keep.txt").write_text("ignored_venv", encoding="utf-8")

    events = []
    res = asyncio.run(
        AgyCloudBackend().run(
            "实现新模块",
            repo,
            fake_env(log, ANTIGRAVITY_SERVER="should-be-stripped", PULSELOOP_AGY_CLOUD_PROJECT="proj_gl"),
            model="gemini-4-neon-high",
            effort="high",
            on_event=events.append,
        )
    )
    assert res.session_id == "00000000-0000-4000-8000-000000000001"
    assert "Completed cloud fix with 429 retry handling and unauthorized checks cleanly." in res.summary
    assert res.model == "gemini-4-neon-high"
    assert (repo / "cloud_out.txt").read_text(encoding="utf-8") == "from_agy_cloud:unpushed_local_state\n"
    assert (repo / "nested" / "mod.py").read_text(encoding="utf-8") == "VALUE = 99\n"
    assert (repo / ".venv" / "keep.txt").read_text(encoding="utf-8") == "ignored_venv"
    head_after = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    assert head_after == head_before
    assert remote_branches(origin) == ["main"]

    calls = read_calls(log)
    assert len(calls) == 1
    assert calls[0]["model"] == "gemini-4-neon-high"
    assert calls[0]["effort"] == "high"
    assert calls[0]["project"] == "proj_gl"
    assert calls[0]["is_resume"] is False


def test_resume_continues_conversation_and_applies_deletions(cloud_repos):
    origin, repo, log = cloud_repos
    first = asyncio.run(AgyCloudBackend().run("第一轮", repo, fake_env(log), model="gemini-4-neon-high"))
    assert (repo / "to_delete.txt").exists()

    second = asyncio.run(
        AgyCloudBackend().run(
            "按审计意见继续修",
            repo,
            fake_env(log),
            session_id=first.session_id,
            model="gemini-4-neon-high",
        )
    )
    assert second.session_id == first.session_id
    assert (repo / "cloud_out.txt").read_text(encoding="utf-8") == "turn2_resumed\n"
    assert not (repo / "to_delete.txt").exists()
    assert remote_branches(origin) == ["main"]

    calls = read_calls(log)
    assert len(calls) == 2 and calls[1]["is_resume"] is True and calls[1]["conversation"] == first.session_id


def test_read_only_judge_sees_uncommitted_candidate_tree_and_cleans_remote(cloud_repos, context):
    origin, repo, log = cloud_repos
    (repo / "candidate.py").write_text("ANSWER = 42\n", encoding="utf-8")
    tree_before = asyncio.run(workspace.tree_hash(repo))

    ctx = context(
        "judge",
        {
            "backend": "agy-cloud",
            "model": "gemini-4-neon-xhigh",
            "prompt": "审查 candidate.py，只返回 JSON verdict/reasons",
            "env": ["FAKE_AGY_CLOUD_LOG", "FAKE_AGY_CLOUD_MODE"],
        },
    )
    ctx = replace(
        ctx,
        workspace=repo,
        loop={"boundary": {"network": True}},
        env={**ctx.env, **fake_env(log, mode="readonly")},
    )
    result, _ = asyncio.run(run_node(ctx))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["verdict"] == "pass"
    assert any("ANSWER = 42" in r for r in result["output"]["reasons"])
    assert asyncio.run(workspace.tree_hash(repo)) == tree_before
    assert remote_branches(origin) == ["main"]


def test_fallback_extraction_without_markers(cloud_repos):
    origin, repo, log = cloud_repos
    res = asyncio.run(AgyCloudBackend().run("写模块", repo, fake_env(log, mode="no_markers"), model="gemini-4-neon-low"))
    assert "Completed cloud fix" in res.summary
    assert remote_branches(origin) == ["main"]


def test_rejects_no_tools_offline_and_bad_efforts_before_spawn(tmp_path, monkeypatch):
    monkeypatch.setenv("PULSELOOP_AGY_CLOUD", "/nonexistent-agy")
    with pytest.raises(RuntimeFailure) as c1:
        asyncio.run(AgyCloudBackend().run("t", tmp_path, {}, no_tools=True))
    assert c1.value.error["kind"] == "backend_error" and "no_tools" in c1.value.error["message"]

    with pytest.raises(RuntimeFailure) as c2:
        asyncio.run(AgyCloudBackend().run("t", tmp_path, {}, network=False))
    assert c2.value.error["kind"] == "backend_error" and "network=true" in c2.value.error["message"]

    for model, effort in [
        ("gemini-4-neon-xhigh", "high"),
        ("gemini-4-neon-high", "low"),
        ("gemini-4-neon-high", "max"),
    ]:
        with pytest.raises(RuntimeFailure) as c3:
            asyncio.run(AgyCloudBackend().run("t", tmp_path, {}, model=model, effort=effort))
        assert c3.value.error["kind"] == "backend_error"


def test_quota_auth_gitlink_and_timeout_clean_up_remote_branch(cloud_repos):
    origin, repo, log = cloud_repos

    with pytest.raises(RuntimeFailure) as c_quota:
        asyncio.run(AgyCloudBackend().run("t", repo, fake_env(log, mode="quota"), model="gemini-4-neon-low"))
    assert c_quota.value.error["kind"] == "quota_exhausted"
    assert c_quota.value.error["retry_after_seconds"] == 45
    assert remote_branches(origin) == ["main"]

    with pytest.raises(RuntimeFailure) as c_auth:
        asyncio.run(AgyCloudBackend().run("t", repo, fake_env(log, mode="auth"), model="gemini-4-neon-low"))
    assert c_auth.value.error["kind"] == "provider_error"
    assert remote_branches(origin) == ["main"]

    with pytest.raises(RuntimeFailure) as c_gitlink:
        asyncio.run(AgyCloudBackend().run("t", repo, fake_env(log, mode="gitlink"), model="gemini-4-neon-low"))
    assert c_gitlink.value.error["kind"] == "invalid_output" and "gitlink" in c_gitlink.value.error["message"]
    assert remote_branches(origin) == ["main"]

    with pytest.raises(RuntimeFailure) as c_to:
        asyncio.run(AgyCloudBackend().run("t", repo, fake_env(log, mode="hang"), model="gemini-4-neon-low", timeout=1.0, idle_timeout=0.5))
    assert c_to.value.error["kind"] == "timeout"
    assert remote_branches(origin) == ["main"]


def test_helpers_clone_url_vt100_and_extract_summary():
    assert _cloud_clone_url("git@github.com:example/sample-project.git") == "https://github.com/example/sample-project.git"
    assert _cloud_clone_url("ssh://git@github.com/example/sample-project") == "https://github.com/example/sample-project.git"
    assert _cloud_clone_url("https://github.com/example/sample-project.git") == "https://github.com/example/sample-project.git"
    assert _cloud_clone_url("/tmp/origin.git") == "/tmp/origin.git"

    vt = _VT100Screen(rows=10, cols=80)
    vt.feed("\x1b[2J\x1b[1;1H> prompt\r\n  AGY_CLOUD_RESULT_BEGIN\r\n  {\"ok\": true}\r\n  AGY_CLOUD_RESULT_END\r\n")
    assert _extract_summary(vt.screen_text()) == '{"ok": true}'

    # 宽字符（中文）光标占位与提示词回显防误匹配
    vt_cjk = _VT100Screen(rows=12, cols=80)
    vt_cjk.feed("\x1b[2J\x1b[1;1H> 用 `AGY_CLOUD_RESULT_BEGIN` 与结束标记 `AGY_CLOUD_RESULT_END` 包裹\r\n")
    vt_cjk.feed("  AGY_CLOUD_RESULT_BEGIN\r\n  真实中文结果：SHA=deadbeef\r\n  LT_END\r\n? for shortcuts\r\n")
    assert _extract_summary(vt_cjk.screen_text()) == "真实中文结果：SHA=deadbeef"


def test_stale_esc_and_clipped_end_completes_without_timeout(cloud_repos):
    """回归实跑 8 条超时与 4 条 END 消失：上方残留 esc to cancel + 截断尾标记 LT_END + 底部 ? for shortcuts 应立即判完。"""
    origin, repo, log = cloud_repos
    res = asyncio.run(
        AgyCloudBackend().run(
            "修复中文模块",
            repo,
            fake_env(log, mode="stale_esc_clipped_end"),
            model="gemini-4-neon-xhigh",
            timeout=10,
            idle_timeout=5,
        )
    )
    assert res.exit_code == 0
    assert "已完成中文模块修复" in res.summary
    assert "与结束标记" not in res.summary
    assert (repo / "cloud_out.txt").exists()
    assert remote_branches(origin) == ["main"]


def test_concurrency_limit_15_classified_as_quota_not_invalid_output(cloud_repos):
    """回归实跑 15 并发环境上限：TUI 回到空闲栏时应归类为 quota_exhausted（带退避），绝不误判 invalid_output。"""
    origin, repo, log = cloud_repos
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            AgyCloudBackend().run(
                "并发任务",
                repo,
                fake_env(log, mode="concurrency_limit"),
                model="gemini-4-neon-xhigh",
            )
        )
    assert caught.value.error["kind"] == "quota_exhausted"
    assert caught.value.error["retry_after_seconds"] == 60
    assert "15 running environments" in caught.value.error["message"]
    assert remote_branches(origin) == ["main"]


def test_idle_timeout_salvages_pushed_remote_commit_and_cleans_after_materialize(cloud_repos, monkeypatch):
    """回归超时收件恢复：云端已推送新提交但终端卡在空闲超时，宿主自动收件物化、发告警并清理临时分支。"""
    origin, repo, log = cloud_repos
    # 关闭静默期间的提前轮询，强制走到 idle_timeout 路径验证超时收件恢复
    monkeypatch.setattr(ac, "REMOTE_POLL_QUIET", 999.0)
    monkeypatch.setattr(ac, "EXIT_GRACE", 0.5)
    events = []
    res = asyncio.run(
        AgyCloudBackend().run(
            "修复模块",
            repo,
            fake_env(log, mode="pushed_then_hang"),
            model="gemini-4-neon-xhigh",
            timeout=10,
            idle_timeout=0.5,
            on_event=events.append,
        )
    )
    assert res.exit_code == 0
    assert (repo / "cloud_out.txt").exists()
    assert any(e.get("type") == "warning" and "自动收件" in e.get("message", "") for e in events), events
    assert remote_branches(origin) == ["main"]


def test_remote_poll_finishes_early_when_pushed_and_silent(cloud_repos, monkeypatch):
    """写模式持续静默达到 REMOTE_POLL_QUIET 且远端已有新提交时，提前完工物化，不等满 idle_timeout。"""
    origin, repo, log = cloud_repos
    monkeypatch.setattr(ac, "REMOTE_POLL_QUIET", 0.2)
    monkeypatch.setattr(ac, "REMOTE_POLL_INTERVAL", 0.2)
    monkeypatch.setattr(ac, "EXIT_GRACE", 0.5)
    events = []
    res = asyncio.run(
        AgyCloudBackend().run(
            "修复模块",
            repo,
            fake_env(log, mode="pushed_then_hang"),
            model="gemini-4-neon-xhigh",
            timeout=15,
            idle_timeout=10,
            on_event=events.append,
        )
    )
    assert res.exit_code == 0
    assert res.usage["seconds"] < 5.0
    assert (repo / "cloud_out.txt").exists()
    assert any(e.get("type") == "warning" and "提前结束等待" in e.get("message", "") for e in events), events
    assert remote_branches(origin) == ["main"]


def test_materialize_failure_preserves_remote_branch_with_pushed_commit(cloud_repos, monkeypatch):
    """云端已推送但物化失败时，不得删除远端临时分支，避免丢失云端成果。"""
    origin, repo, log = cloud_repos

    async def boom(*_args, **_kwargs):
        raise RuntimeFailure("provider_error", "模拟本地物化磁盘错误")

    monkeypatch.setattr(ac, "_materialize_remote", boom)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(AgyCloudBackend().run("修复模块", repo, fake_env(log), model="gemini-4-neon-high"))
    assert caught.value.error["kind"] == "provider_error"
    branches = remote_branches(origin)
    assert any(b.startswith("pl-agy-cloud/") for b in branches), branches


def test_background_task_drawer_does_not_detach_prematurely(cloud_repos):
    """回归实跑 C04R/PR11/T05B/DQ02 收件错位：底部出现 `? for shortcuts · 1 task(s)` 与 `● [HH:MM:SS] ... running` 时不得提前断开。"""
    origin, repo, log = cloud_repos
    base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    res = asyncio.run(
        AgyCloudBackend().run(
            "修复并跑全量检查",
            repo,
            fake_env(log, mode="background_task_drawer"),
            model="gemini-4-neon-xhigh",
            cloud_relay=True,
            cloud_branch="pl-relay/test-bg-drawer",
            timeout=15,
            idle_timeout=10,
        )
    )
    assert res.exit_code == 0
    assert res.remote_ref is not None
    assert res.remote_ref["commit_sha"] != base_sha
    assert res.remote_ref["branch"] == "pl-relay/test-bg-drawer"
    assert "Completed cloud fix" in res.summary
    assert "PULSELOOP_CLOUD_COMMIT_SHA:" in res.summary
    assert "● Explored" not in res.summary
    tip = subprocess.check_output(
        ["git", "--git-dir", str(origin), "rev-parse", "refs/heads/pl-relay/test-bg-drawer"],
        text=True,
    ).strip()
    assert tip == res.remote_ref["commit_sha"]


def test_cloud_relay_rejects_unmarked_turn_with_unchanged_sha(cloud_repos):
    """兜底防线：纯云端写回合无结束标记且远端未产生新提交时，绝不把旧 seed_sha 当本轮成果交付下游。"""
    origin, repo, log = cloud_repos
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            AgyCloudBackend().run(
                "修复模块",
                repo,
                fake_env(log, mode="unmarked_no_push"),
                model="gemini-4-neon-xhigh",
                cloud_relay=True,
                cloud_branch="pl-relay/test-unmarked-stale",
                timeout=15,
                idle_timeout=10,
            )
        )
    assert caught.value.error["kind"] == "backend_error"
    assert "拒绝交付旧提交" in caught.value.error["message"]


def test_cloud_relay_rejects_reported_sha_when_remote_stays_at_seed(cloud_repos):
    """兜底防线：云端宣称推了新提交但远端分支仍停留在旧 seed_sha 时，拒收防把旧代码送去审计。"""
    origin, repo, log = cloud_repos
    base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(
        ["git", "-C", str(repo), "push", "-q", "origin", "HEAD:refs/heads/pl-relay/test-unpushed-claim"],
        check=True,
    )
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            AgyCloudBackend().run(
                "修复模块",
                repo,
                fake_env(log, mode="reported_sha_not_pushed"),
                model="gemini-4-neon-xhigh",
                cloud_relay=True,
                cloud_branch="pl-relay/test-unpushed-claim",
                remote_ref={
                    "origin": str(origin),
                    "branch": "pl-relay/test-unpushed-claim",
                    "base_sha": base_sha,
                    "commit_sha": base_sha,
                },
                timeout=15,
                idle_timeout=10,
            )
        )
    assert caught.value.error["kind"] == "provider_error"
    assert "拒绝交付旧代码" in caught.value.error["message"]


def test_vt100_handles_st_terminated_osc_without_corrupting_screen():
    """P1-1：修复 _VT100Screen.feed() 中 ST 结尾 OSC（\\x1b\\\\）被 rfind('\\x1b') 误当未闭合起点的问题。"""
    vt = _VT100Screen(rows=6, cols=80)
    vt.feed("\x1b]8;;https://example.com/a\x1b\\hello\x1b]8;;\x1b\\ world")
    assert vt.screen_text().splitlines()[0] == "hello world"

    # 分片边界恰好落在 ST 的 \x1b 与 \\ 之间
    vt2 = _VT100Screen(rows=6, cols=80)
    vt2.feed("prefix \x1b]8;;https://example.com\x1b")
    vt2.feed("\\suffix")
    assert vt2.screen_text().splitlines()[0] == "prefix suffix"


def test_extract_summary_prefers_last_turn_begin_and_distinguishes_complete_vs_truncated():
    """N06 + N07：多轮滚屏历史优先提取最后一个有效 BEGIN，并区分完整成对 BEGIN..END 与截断恢复。"""
    scrollback = (
        "> Turn 1 prompt\n"
        "  AGY_CLOUD_RESULT_BEGIN\n"
        "  Turn 1 old complete answer\n"
        "  AGY_CLOUD_RESULT_END\n"
        "> Turn 2 prompt\n"
        "  AGY_CLOUD_RESULT_BEGIN\n"
        "  Turn 2 current truncated answer\n"
        "  LT_END\n"
        "? for shortcuts\n"
    )
    text, complete = ac._extract_summary_with_status(scrollback)
    assert text == "Turn 2 current truncated answer"
    assert complete is False

    # 无标记回退必须过滤 ● Explored 工具日志与普通 Send Message Error
    explored_only = "> task\n● Explored\n  └ Read 3 files\n? for shortcuts\n"
    assert _extract_summary(explored_only) == ""
    send_err = "> task\nSend Message Error\nFailed to send message: upstream error\n? for shortcuts\n"
    assert _extract_summary(send_err) == ""


def test_prompt_echo_result_begin_does_not_set_saw_working(cloud_repos):
    """P0-5：提示词回显中的 RESULT_BEGIN 不得提前置位 saw_working 导致空转早退。"""
    origin, repo, log = cloud_repos
    res = asyncio.run(
        AgyCloudBackend().run(
            "回显测试",
            repo,
            fake_env(log, mode="prompt_echo_then_work"),
            model="gemini-4-neon-xhigh",
            cloud_relay=True,
            cloud_branch="pl-relay/test-prompt-echo",
            timeout=15,
            idle_timeout=10,
        )
    )
    assert res.exit_code == 0
    assert "Completed cloud fix" in res.summary
    assert res.remote_ref["commit_sha"] == subprocess.check_output(
        ["git", "--git-dir", str(origin), "rev-parse", "refs/heads/pl-relay/test-prompt-echo"], text=True
    ).strip()


def test_bottom_esc_cancel_vetoes_stale_stream_idle(cloud_repos):
    """N05：底部出现 esc to cancel 时必须一票否决 is_idle，不得被陈旧 stream_status == 'idle' 绕过。"""
    origin, repo, log = cloud_repos
    res = asyncio.run(
        AgyCloudBackend().run(
            "esc 否决测试",
            repo,
            fake_env(log, mode="esc_cancel_vetoes_stale_idle"),
            model="gemini-4-neon-xhigh",
            cloud_relay=True,
            cloud_branch="pl-relay/test-esc-veto",
            timeout=15,
            idle_timeout=10,
        )
    )
    assert res.exit_code == 0
    assert "Completed cloud fix" in res.summary
    assert res.remote_ref["commit_sha"] == subprocess.check_output(
        ["git", "--git-dir", str(origin), "rev-parse", "refs/heads/pl-relay/test-esc-veto"], text=True
    ).strip()


def test_truncated_begin_without_end_rejects_stale_seed_in_relay(cloud_repos):
    """N06：仅有 BEGIN 无完整 END 且远端仍是 seed 时拒绝交付旧提交。"""
    _, repo, log = cloud_repos
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            AgyCloudBackend().run(
                "截断拒交测试",
                repo,
                fake_env(log, mode="truncated_begin_no_push"),
                model="gemini-4-neon-xhigh",
                cloud_relay=True,
                cloud_branch="pl-relay/test-trunc-stale",
                timeout=15,
                idle_timeout=10,
            )
        )
    assert caught.value.error["kind"] == "backend_error"
    assert "拒绝交付旧提交" in caught.value.error["message"]


def test_explored_only_and_plain_send_error_never_succeed(cloud_repos):
    """N12：无标记回退过滤 ● Explored 与普通 Send Message Error，不得把日志或发送报错当成功摘要。"""
    _, repo, log = cloud_repos
    with pytest.raises(RuntimeFailure) as c1:
        asyncio.run(
            AgyCloudBackend().run(
                "探索日志测试",
                repo,
                fake_env(log, mode="explored_only_no_push"),
                model="gemini-4-neon-xhigh",
                cloud_relay=True,
                cloud_branch="pl-relay/test-explored",
                timeout=15,
                idle_timeout=10,
            )
        )
    assert c1.value.error["kind"] == "invalid_output"

    with pytest.raises(RuntimeFailure) as c2:
        asyncio.run(
            AgyCloudBackend().run(
                "普通发送报错测试",
                repo,
                fake_env(log, mode="plain_send_error"),
                model="gemini-4-neon-xhigh",
                cloud_relay=True,
                cloud_branch="pl-relay/test-plain-send-err",
                timeout=15,
                idle_timeout=10,
            )
        )
    assert c2.value.error["kind"] == "provider_error"


def test_remote_poll_quiet_waits_while_active_tasks_running(cloud_repos, monkeypatch):
    """N08：底部仍有活跃任务栏时，即使超过 REMOTE_POLL_QUIET 且远端已有提交，也不得提前判停。"""
    _, repo, log = cloud_repos
    monkeypatch.setattr(ac, "REMOTE_POLL_QUIET", 0.1)
    monkeypatch.setattr(ac, "REMOTE_POLL_INTERVAL", 0.1)
    monkeypatch.setattr(ac, "EXIT_GRACE", 0.5)
    res = asyncio.run(
        AgyCloudBackend().run(
            "活跃任务阻塞静默轮询",
            repo,
            fake_env(log, mode="active_tasks_blocks_remote_poll"),
            model="gemini-4-neon-xhigh",
            cloud_relay=True,
            cloud_branch="pl-relay/test-active-tasks-poll",
            timeout=15,
            idle_timeout=10,
        )
    )
    assert res.exit_code == 0
    assert "FINAL_AFTER_TASKS_CLEARED" in res.summary


def test_timeout_salvage_does_not_overwrite_fresher_sha_from_finish_write(cloud_repos, monkeypatch):
    """P1-4：超时收件恢复不得用旧 pre_remote_sha 覆盖 finish_write 新查到的更晚提交 SHA。"""
    _, repo, log = cloud_repos
    monkeypatch.setattr(ac, "REMOTE_POLL_QUIET", 999.0)
    monkeypatch.setattr(ac, "EXIT_GRACE", 0.5)

    sha_old = "1" * 40
    sha_new = "2" * 40
    calls = 0

    async def progressing_query(*_a, **_kw):
        nonlocal calls
        calls += 1
        # 第 1 次（超时前 check_remote_pushed）看到 sha_old；随后 finish_write 查到更新的 sha_new
        from pulseloop.runtime.backends import cloud_git
        return cloud_git.RemoteBranchQuery(status="exists", sha=sha_old if calls == 1 else sha_new)

    monkeypatch.setattr(ac, "_query_remote_branch", progressing_query)
    # mode="hang" 不输出 reported_sha，触发 idle_timeout 后走超时收件恢复
    res = asyncio.run(
        AgyCloudBackend().run(
            "超时收件新 SHA 校验",
            repo,
            fake_env(log, mode="hang"),
            model="gemini-4-neon-xhigh",
            cloud_relay=True,
            cloud_branch="pl-relay/test-salvage-fresh",
            timeout=10,
            idle_timeout=0.4,
        )
    )
    assert res.exit_code == 0
    assert res.remote_ref is not None
    assert res.remote_ref["commit_sha"] == sha_new


def test_auxiliary_git_polling_does_not_overwrite_pty_process_json(cloud_repos, tmp_path, monkeypatch):
    """N12：辅助 git ls-remote 轮询不得覆盖 PTY 主进程的 process.json。"""
    from pulseloop.runtime.supervisor import process_dir

    _, repo, log = cloud_repos
    monkeypatch.setattr(ac, "REMOTE_POLL_QUIET", 0.15)
    monkeypatch.setattr(ac, "REMOTE_POLL_INTERVAL", 0.15)
    monkeypatch.setattr(ac, "EXIT_GRACE", 0.5)

    node_dir = tmp_path / "node_proc"
    node_dir.mkdir()
    observed_pids: list[int] = []
    real_write = ac._write_process_record

    def spy_write(pid: int) -> None:
        observed_pids.append(pid)
        real_write(pid)

    monkeypatch.setattr(ac, "_write_process_record", spy_write)

    async def _run():
        token = process_dir.set(node_dir)
        try:
            return await AgyCloudBackend().run(
                "process.json 保护测试",
                repo,
                fake_env(log, mode="pushed_then_hang"),
                model="gemini-4-neon-xhigh",
                cloud_relay=True,
                cloud_branch="pl-relay/test-proc-json",
                timeout=15,
                idle_timeout=10,
            )
        finally:
            process_dir.reset(token)

    res = asyncio.run(_run())
    assert res.exit_code == 0
    assert observed_pids
    rec = json.loads((node_dir / "process.json").read_text(encoding="utf-8"))
    # process.json 记录的必须是 PTY 主进程 PID，而非之后短命的 git ls-remote 子进程 PID
    assert rec["pid"] == observed_pids[-1]


def test_materialize_refuses_to_clobber_local_ignored_venv_and_preserves_remote_branch(cloud_repos):
    """P0-8：传统物化在删目标路径前检查本地未纳入快照的忽略目录（如 .venv），冲突时拒绝物化并保留远端分支。"""
    origin, repo, log = cloud_repos
    (repo / ".venv").mkdir()
    (repo / ".venv" / "keep.txt").write_text("precious_venv", encoding="utf-8")

    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            AgyCloudBackend().run(
                "覆盖 venv 冲突测试",
                repo,
                fake_env(log, mode="clobber_venv"),
                model="gemini-4-neon-high",
                cloud_relay=False,
            )
        )
    assert caught.value.error["kind"] == "provider_error"
    assert "忽略" in caught.value.error["message"]
    # 本地 .venv 毫发无损，且远端临时分支得以保留
    assert (repo / ".venv" / "keep.txt").read_text(encoding="utf-8") == "precious_venv"
    assert any(b.startswith("pl-agy-cloud/") for b in remote_branches(origin))


def test_materialize_refuses_to_clobber_empty_ignored_venv_and_preserves_remote_branch(cloud_repos):
    """P0-8 回归：本地存在空忽略目录 .venv/（ls-files 不列出空目录）时，物化仍必须拒绝覆盖、保留空 .venv/ 与远端分支。"""
    origin, repo, log = cloud_repos
    venv = repo / ".venv"
    venv.mkdir()
    assert list(venv.iterdir()) == []

    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            AgyCloudBackend().run(
                "覆盖空 venv 目录冲突测试",
                repo,
                fake_env(log, mode="clobber_venv"),
                model="gemini-4-neon-high",
                cloud_relay=False,
            )
        )
    assert caught.value.error["kind"] == "provider_error"
    assert "忽略" in caught.value.error["message"]
    assert venv.is_dir() and not venv.is_symlink()
    assert list(venv.iterdir()) == []
    assert any(b.startswith("pl-agy-cloud/") for b in remote_branches(origin))


def test_resume_scrollback_stale_block_does_not_shadow_current_turn_sha():
    """回归 RB01 implement.3：续接会话中本回合长回答把 BEGIN 挤出 VT100 视口、scrollback 仍留着上回合旧块时，不得提取上回合旧 SHA。"""
    from pulseloop.runtime.backends import cloud_git

    old_sha = "fcdbde480eef748799b09ca7bec25a2f6793c16e"
    new_sha = "63e104b352f8885096c5ccc9050e3b7894306f5d"
    turn_id = "ab12cd34ef"
    # VT100 full_text：scrollback 留有上一回合完整块（old_sha），当前屏仅剩本回合末尾（BEGIN 被挤出视口）
    vt_full = (
        "  AGY_CLOUD_RESULT_BEGIN\n"
        "  已完成二轮返修\n"
        f"  PULSELOOP_CLOUD_COMMIT_SHA: {old_sha}\n"
        "  AGY_CLOUD_RESULT_END\n"
        "  本回合末尾第 80 行\n"
        f"  PULSELOOP_CLOUD_COMMIT_SHA: {new_sha}\n"
        "  AGY_CLOUD_RESULT_END\n"
        "? for shortcuts    remote · CLI Project · Gemini Neon · xhigh\n"
    )
    # 原始流保留了上回合历史 + 本回合提示锚点 PULSELOOP_AGY_TURN + 本回合完整 BEGIN..END（new_sha）
    raw_stdout = (
        "  AGY_CLOUD_RESULT_BEGIN\n"
        "  已完成二轮返修\n"
        f"  PULSELOOP_CLOUD_COMMIT_SHA: {old_sha}\n"
        "  AGY_CLOUD_RESULT_END\n"
        f"> 【Antigravity Cloud 容器执行与回传协议（回合号 PULSELOOP_AGY_TURN={turn_id}，由 PulseLoop 宿主自动注入）】：\n"
        "  AGY_CLOUD_RESULT_BEGIN\n"
        "  已完成三轮返修，Rust Debug/Release 测试全过。\n"
        f"  PULSELOOP_CLOUD_COMMIT_SHA: {new_sha}\n"
        "  AGY_CLOUD_RESULT_END\n"
        "? for shortcuts    remote · CLI Project · Gemini Neon · xhigh\n"
    )

    # 1) 带 turn_id：严格切到当前回合，提取到 new_sha
    text, complete = ac._extract_summary_with_status(vt_full, fallback_raw=raw_stdout, turn_id=turn_id)
    assert complete is True
    assert cloud_git.extract_reported_commit_sha(text) == new_sha
    assert "三轮返修" in text and "二轮返修" not in text

    # 2) 无 turn_id 兜底：核对原始流新 SHA 也不被陈旧 scrollback 抢先
    text2, complete2 = ac._extract_summary_with_status(vt_full, fallback_raw=raw_stdout)
    assert complete2 is True
    assert cloud_git.extract_reported_commit_sha(text2) == new_sha
    assert "三轮返修" in text2


def test_resume_turn_end_to_end_long_reply_extracts_new_commit_sha(cloud_repos, monkeypatch):
    """端到端回归 RB01 implement.3：续接长回复把本回合 BEGIN 挤出 VT100 视口时，仍准确收件新提交而非报旧 SHA 冲突。"""
    origin, repo, log = cloud_repos
    monkeypatch.setattr(ac, "PTY_ROWS", 20)
    base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(
        ["git", "-C", str(repo), "push", "-q", "origin", "HEAD:refs/heads/pl-relay/test-rb01"],
        check=True,
    )
    res = asyncio.run(
        AgyCloudBackend().run(
            "三轮返修",
            repo,
            fake_env(log, mode="resume_long_evicted_begin"),
            session_id="00000000-0000-4000-8000-000000000001",
            model="gemini-4-neon-xhigh",
            cloud_relay=True,
            cloud_branch="pl-relay/test-rb01",
            remote_ref={
                "origin": str(origin),
                "branch": "pl-relay/test-rb01",
                "base_sha": base_sha,
                "commit_sha": base_sha,
            },
            timeout=15,
            idle_timeout=10,
        )
    )
    assert res.exit_code == 0
    assert res.remote_ref is not None
    tip = subprocess.check_output(
        ["git", "--git-dir", str(origin), "rev-parse", "refs/heads/pl-relay/test-rb01"],
        text=True,
    ).strip()
    assert tip != base_sha
    assert res.remote_ref["commit_sha"] == tip
    assert "new attempt 3 summary" in res.summary
    assert "old attempt 2 summary" not in res.summary

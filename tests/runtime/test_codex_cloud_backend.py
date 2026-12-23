"""CodexCloudBackend 离线集成与回放单测（2026-12-11）：裸远端 origin.git + fake_codex_cloud.py 模拟远程容器双向 Git 快照桥接。"""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import subprocess

import pytest

from pulseloop.runtime import workspace
from pulseloop.runtime.backends import codex_cloud as cc
from pulseloop.runtime.backends.codex_cloud import CodexCloudBackend
from pulseloop.runtime.nodes.base import run as run_node
from pulseloop.runtime.support import RuntimeFailure

pytestmark = pytest.mark.integration
FAKE = Path(__file__).with_name("fake_codex_cloud.py")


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
    monkeypatch.setenv("PULSELOOP_CODEX_CLOUD", str(FAKE))
    return origin, repo, log


def fake_env(log: Path, mode: str = "write", **extra) -> dict[str, str]:
    return {"FAKE_CODEX_CLOUD_LOG": str(log), "FAKE_CODEX_CLOUD_MODE": mode, **extra}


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
        CodexCloudBackend().run(
            "实现新模块",
            repo,
            fake_env(log),
            model="gpt-6.3-astra",
            on_event=events.append,
        )
    )
    assert res.session_id == "00000000-0000-4000-8000-000000000009"
    # 总结里即便含有 "429 rate limit" 与 "unauthorized" 字样，成功回合也不误判为额度或认证报错
    assert "Fixed 429 rate limit and unauthorized handling cleanly." in res.summary
    assert res.model == "gpt-6.3-astra"
    assert res.usage["input_tokens"] == 1200 and res.usage["output_tokens"] == 150 and res.usage["total_tokens"] == 1350
    assert (repo / "cloud_out.txt").read_text(encoding="utf-8") == "from_cloud:unpushed_local_state\n"
    assert (repo / "nested" / "mod.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    assert (repo / ".venv" / "keep.txt").read_text(encoding="utf-8") == "ignored_venv"
    head_after = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    assert head_after == head_before
    assert remote_branches(origin) == ["main"]

    calls = read_calls(log)
    assert len(calls) == 1 and not calls[0]["is_resume"] and calls[0]["model"] == "gpt-6.3-astra"


def test_resume_continues_without_model_flag_and_applies_deletions(cloud_repos):
    origin, repo, log = cloud_repos
    first = asyncio.run(CodexCloudBackend().run("第一轮", repo, fake_env(log), model="gpt-6.3-astra"))
    assert (repo / "to_delete.txt").exists()

    second = asyncio.run(
        CodexCloudBackend().run(
            "按审计意见继续修",
            repo,
            fake_env(log),
            session_id=first.session_id,
            model="gpt-6.3-astra",
        )
    )
    assert second.session_id == first.session_id
    assert (repo / "cloud_out.txt").read_text(encoding="utf-8") == "turn2_resumed\n"
    assert not (repo / "to_delete.txt").exists()
    assert remote_branches(origin) == ["main"]

    calls = read_calls(log)
    assert len(calls) == 2 and calls[1]["is_resume"] is True and calls[1]["model"] == ""


def test_read_only_judge_sees_uncommitted_candidate_tree_and_cleans_remote(cloud_repos, context):
    origin, repo, log = cloud_repos
    (repo / "candidate.py").write_text("ANSWER = 99\n", encoding="utf-8")
    tree_before = asyncio.run(workspace.tree_hash(repo))

    ctx = context(
        "judge",
        {
            "backend": "codex-cloud",
            "model": "gpt-6.3-astra",
            "prompt": "严审",
            "env": ["FAKE_CODEX_CLOUD_LOG", "FAKE_CODEX_CLOUD_MODE"],
        },
    )
    ctx = replace(
        ctx,
        workspace=repo,
        env=fake_env(log, mode="readonly"),
        loop={"nodes": {}, "boundary": {"network": True}},
    )
    result, _ = asyncio.run(run_node(ctx))
    assert result["status"] == "ok"
    assert result["output"] == {"verdict": "pass", "reasons": ["verified:ANSWER = 99"]}
    assert asyncio.run(workspace.tree_hash(repo)) == tree_before
    assert remote_branches(origin) == ["main"]


def test_transient_cloud_stream_disconnect_reconnects_via_resume(cloud_repos, monkeypatch):
    origin, repo, log = cloud_repos
    monkeypatch.setattr(cc, "RECONNECT_BACKOFFS", (0.05,))

    warnings = []
    asyncio.run(
        CodexCloudBackend().run(
            "长耗时任务",
            repo,
            fake_env(log, mode="disconnect_once"),
            model="gpt-6.3-astra",
            on_event=lambda e: warnings.append(e) if e.get("type") == "warning" else None,
        )
    )
    assert (repo / "cloud_out.txt").exists()
    assert any("重连" in w.get("message", "") for w in warnings)
    calls = read_calls(log)
    assert len(calls) == 2 and not calls[0]["is_resume"] and calls[1]["is_resume"]
    assert remote_branches(origin) == ["main"]


def test_large_prompt_passes_via_stdin_and_optional_cloud_env(cloud_repos):
    _, repo, log = cloud_repos
    huge_task = "检查代码\n" + ("x" * 70000)
    asyncio.run(
        CodexCloudBackend().run(
            huge_task,
            repo,
            fake_env(log, PULSELOOP_CODEX_CLOUD_ENV="env_gl_linux"),
            model="gpt-6.3-astra",
        )
    )
    call = read_calls(log)[0]
    assert call["via_stdin"] is True and call["cloud_env"] == "env_gl_linux"


def test_rejects_gitlink_effort_no_tools_network_false_and_missing_origin(cloud_repos, tmp_path):
    origin, repo, log = cloud_repos
    b = CodexCloudBackend()

    with pytest.raises(RuntimeFailure) as ei:
        asyncio.run(b.run("t", repo, {}, no_tools=True))
    assert ei.value.error["kind"] == "backend_error"

    with pytest.raises(RuntimeFailure) as ei:
        asyncio.run(b.run("t", repo, {}, effort="high"))
    assert ei.value.error["kind"] == "backend_error"

    with pytest.raises(RuntimeFailure) as ei:
        asyncio.run(b.run("t", repo, {}, network=False))
    assert ei.value.error["kind"] == "backend_error"

    no_origin = tmp_path / "no_origin"
    subprocess.run(["git", "init", "-q", "-b", "main", str(no_origin)], check=True)
    (no_origin / "a.txt").write_text("1", encoding="utf-8")
    subprocess.run(["git", "-C", str(no_origin), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(no_origin), "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-qm", "i"],
        check=True,
    )
    with pytest.raises(RuntimeFailure) as ei:
        asyncio.run(b.run("t", no_origin, {}))
    assert ei.value.error["kind"] == "provider_error" and "origin" in ei.value.error["message"]

    with pytest.raises(RuntimeFailure) as ei:
        asyncio.run(b.run("t", repo, fake_env(log, mode="gitlink"), model="gpt-6.3-astra"))
    assert ei.value.error["kind"] == "invalid_output" and "gitlink" in ei.value.error["message"]
    assert remote_branches(origin) == ["main"]


def test_quota_and_auth_failures_classified_and_remote_cleaned(cloud_repos):
    origin, repo, log = cloud_repos
    b = CodexCloudBackend()

    with pytest.raises(RuntimeFailure) as ei:
        asyncio.run(b.run("t", repo, fake_env(log, mode="quota"), model="gpt-6.3-astra"))
    assert ei.value.error["kind"] == "quota_exhausted"
    assert remote_branches(origin) == ["main"]

    with pytest.raises(RuntimeFailure) as ei:
        asyncio.run(b.run("t", repo, fake_env(log, mode="auth"), model="gpt-6.3-astra"))
    assert ei.value.error["kind"] == "provider_error" and "codex login" in ei.value.error["message"]
    assert remote_branches(origin) == ["main"]


def test_active_turn_rejection_resends_original_task_with_retry_note(cloud_repos, monkeypatch):
    """P1-3：已有线程在续接时遭 ACTIVE_TURN 明确拒绝（本轮未受理），重连必须重发原任务与 retry_note。"""
    origin, repo, log = cloud_repos
    monkeypatch.setattr(cc, "RECONNECT_BACKOFFS", (0.05,))
    monkeypatch.setattr(cc, "ACTIVE_TURN_BACKOFFS", (0.05,))
    original_task = "UNIQUE_ORIGINAL_TASK_TOKEN_98765"

    res = asyncio.run(
        CodexCloudBackend().run(
            original_task,
            repo,
            fake_env(log, mode="active_turn_once"),
            session_id="existing-thread-1234",
            model="gpt-6.3-astra",
        )
    )
    assert res.exit_code == 0
    assert (repo / "cloud_out.txt").exists()
    calls = read_calls(log)
    assert len(calls) == 2
    assert "retry_note" in calls[1]["prompt"]
    assert original_task in calls[1]["prompt"]
    assert remote_branches(origin) == ["main"]


def test_phase_field_requires_non_empty_final_answer_and_preserves_pushed_branch(cloud_repos):
    """N17 + P0-7：流中存在 phase 字段时拒绝把 commentary 或空 final_answer 当最终回答，且保留已推送的远端分支。"""
    origin, repo, log = cloud_repos
    b = CodexCloudBackend()

    # 1) 仅有 commentary 无 final_answer -> invalid_output，但远端已推送提交必须保留
    with pytest.raises(RuntimeFailure) as c1:
        asyncio.run(b.run("t1", repo, fake_env(log, mode="commentary_only"), model="gpt-6.3-astra"))
    assert c1.value.error["kind"] == "invalid_output"
    assert "final_answer" in c1.value.error["message"]
    branches_after_1 = [br for br in remote_branches(origin) if br.startswith("pl-codex-cloud/")]
    assert len(branches_after_1) == 1

    # 2) final_answer 为空白 -> invalid_output，同样保留已推送远端分支
    with pytest.raises(RuntimeFailure) as c2:
        asyncio.run(b.run("t2", repo, fake_env(log, mode="empty_final_answer"), model="gpt-6.3-astra"))
    assert c2.value.error["kind"] == "invalid_output"
    branches_after_2 = [br for br in remote_branches(origin) if br.startswith("pl-codex-cloud/")]
    assert len(branches_after_2) == 2


def test_missing_turn_completed_invalid_output_preserves_pushed_remote_branch(cloud_repos):
    """P0-7：协议/文本解析类 invalid_output（如缺 turn.completed）不得直接删分支，必须核对远端并保留已推送成果。"""
    origin, repo, log = cloud_repos
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            CodexCloudBackend().run(
                "缺 turn.completed 测试",
                repo,
                fake_env(log, mode="push_missing_turn_completed"),
                model="gpt-6.3-astra",
            )
        )
    assert caught.value.error["kind"] == "invalid_output"
    assert "turn.completed" in caught.value.error["message"]
    branches = remote_branches(origin)
    assert any(br.startswith("pl-codex-cloud/") for br in branches), branches


def test_active_turn_waits_past_max_reconnects_until_remote_finishes(cloud_repos, monkeypatch):
    """回归实跑：云端任务仍在执行返回 remote thread already has an active turn 时，不消耗 MAX_RECONNECTS 提前放弃。"""
    origin, repo, log = cloud_repos
    monkeypatch.setattr(cc, "MAX_RECONNECTS", 2)
    monkeypatch.setattr(cc, "RECONNECT_BACKOFFS", (0.02,))
    monkeypatch.setattr(cc, "ACTIVE_TURN_BACKOFFS", (0.02,))

    warnings: list[dict] = []
    res = asyncio.run(
        CodexCloudBackend().run(
            "长耗时云端任务",
            repo,
            fake_env(log, mode="active_turn_many"),
            model="gpt-6.3-astra",
            on_event=lambda e: warnings.append(e) if e.get("type") == "warning" else None,
            timeout=30,
        )
    )
    assert res.exit_code == 0
    assert (repo / "cloud_out.txt").exists()
    # 共经历 1 次断流 + 6 次 ACTIVE_TURN（远超 MAX_RECONNECTS=2）+ 第 8 次收尾成功
    calls = read_calls(log)
    assert len(calls) == 8
    assert any("active turn" in w.get("message", "") for w in warnings)
    assert remote_branches(origin) == ["main"]


def test_active_turn_respects_node_timeout_deadline(cloud_repos, monkeypatch):
    """ACTIVE_TURN 持续超过节点总时限时，按 timeout 干净退出而不是误报 backend_error。"""
    origin, repo, log = cloud_repos
    monkeypatch.setattr(cc, "ACTIVE_TURN_BACKOFFS", (0.2,))
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(
            CodexCloudBackend().run(
                "永不结束的远端回合",
                repo,
                fake_env(log, mode="active_turn_forever"),
                model="gpt-6.3-astra",
                timeout=1.2,
            )
        )
    assert caught.value.error["kind"] == "timeout"
    assert "active turn" in caught.value.error["message"]
    assert remote_branches(origin) == ["main"]

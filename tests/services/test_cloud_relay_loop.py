"""端到端服务层回归：纯云端 loop 自动启用纯云端接力（agy-cloud 实现 ↔ codex-cloud 审计，零本机拉回）。"""
import asyncio
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

from pulseloop.runtime.backends import agy_cloud as ac
from pulseloop.runtime.backends import claude_cloud as clc
from pulseloop.runtime.backends import codex_cloud as cc
from pulseloop.services.run import RunOptions, _is_pure_cloud_loop, run

FAKE_AGY = Path(__file__).resolve().parents[1] / "runtime" / "fake_agy_cloud.py"
FAKE_CLAUDE = Path(__file__).resolve().parents[1] / "runtime" / "fake_claude_cloud.py"
FAKE_CODEX = Path(__file__).resolve().parents[1] / "runtime" / "fake_codex_cloud.py"


def git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()


def test_is_pure_cloud_loop_detection():
    pure = {
        "nodes": {
            "implement": {"kind": "agent", "params": {"backend": "agy-cloud", "model": "gemini-4-neon-xhigh", "task": "x"}},
            "audit": {"kind": "judge", "params": {"backend": "codex-cloud", "model": "gpt-6.3-astra", "prompt": "y"}},
            "handoff": {"kind": "gate", "params": {"mode": "human", "reason": "action_permission", "prompt": "z"}},
        },
        "edges": [],
    }
    assert _is_pure_cloud_loop(pure) is True

    with_local_check = {
        **pure,
        "nodes": {**pure["nodes"], "verify": {"kind": "check", "params": {"provider": "tests", "args": {"command": "true"}}}},
    }
    assert _is_pure_cloud_loop(with_local_check) is False

    with_local_publish = {**pure, "publish": {"to": "main"}}
    assert _is_pure_cloud_loop(with_local_publish) is False

    pure_claude = {
        "nodes": {
            "implement": {"kind": "agent", "params": {"backend": "claude-cloud", "model": "claude-opus-5-5", "task": "x"}},
            "audit": {"kind": "judge", "params": {"backend": "codex-cloud", "model": "gpt-6.3-astra", "prompt": "y"}},
            "handoff": {"kind": "gate", "params": {"mode": "human", "reason": "action_permission", "prompt": "z"}},
        },
        "edges": [],
    }
    assert _is_pure_cloud_loop(pure_claude) is True


def test_pure_cloud_loop_end_to_end_block_continue_pass_without_local_fetch(tmp_path: Path, monkeypatch):
    """纯云端 loop：implement(agy-cloud) → audit(codex-cloud) 首轮 block → continue 续修同分支 → 二审 pass → handoff。"""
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
    base_sha = git(repo, "rev-parse", "HEAD")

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

    async def forbid_materialize(*_a, **_kw):
        raise AssertionError("纯云端接力 loop 不得将云端提交拉回本地工作树")

    monkeypatch.setattr(ac, "_materialize_remote", forbid_materialize)
    monkeypatch.setattr(cc, "_materialize_remote", forbid_materialize)

    loop = {
        "schema": "pulseloop.loop/2",
        "name": "pure_cloud_relay",
        "nodes": {
            "implement": {
                "kind": "agent",
                "params": {
                    "backend": "agy-cloud",
                    "model": "gemini-4-neon-xhigh",
                    "task": "在云端实现功能",
                    "env": ["FAKE_AGY_CLOUD_MODE"],
                },
                "infra_retries": 0,
            },
            "audit": {
                "kind": "judge",
                "params": {
                    "backend": "codex-cloud",
                    "model": "gpt-6.3-astra",
                    "prompt": "云端独立只读审计",
                    "env": ["FAKE_CODEX_CLOUD_MODE", "FAKE_CODEX_AUDIT_BLOCK_FIRST"],
                },
                "infra_retries": 0,
                "retry": {
                    "from": "implement",
                    "max": 2,
                    "mode": "continue",
                    "when": {"field": "verdict", "equals": "block"},
                },
            },
            "handoff": {
                "kind": "gate",
                "params": {"mode": "human", "reason": "action_permission", "prompt": "云端分支已过审，请验收"},
                "ends": "success",
            },
        },
        "edges": [
            {"from": "implement", "to": "audit"},
            {"from": "audit", "to": "handoff", "when": {"field": "verdict", "equals": "pass"}},
        ],
        "boundary": {"network": True},
        "iteration": {"max_rounds": 1},
    }
    loop_path = tmp_path / "loop.json"
    loop_path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")

    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "FAKE_AGY_CLOUD_MODE": "write",
        "FAKE_CODEX_CLOUD_MODE": "readonly",
        "FAKE_CODEX_AUDIT_BLOCK_FIRST": "1",
    }
    out = asyncio.run(
        run(
            loop_path,
            RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="relay-01", env=env),
        )
    )
    assert out.status == "paused", out
    assert out.pause["node"] == "handoff"

    # 本地运行目录 workspace 零云端文件落盘
    ws = Path(out.run_dir) / "workspace"
    assert not (ws / "cloud_out.txt").exists()

    # 校验 events.jsonl 完整记录了 2 次 implement（共享分支 pl-cloud/relay-01、保留原 base_sha、commit_sha 推进）与 2 次 audit
    events = [json.loads(ln) for ln in (Path(out.run_dir) / "events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    impl_outs = [e["payload"]["result"]["output"] for e in events if e["type"] == "node_finished" and e["node"] == "implement"]
    audit_outs = [e["payload"]["result"]["output"] for e in events if e["type"] == "node_finished" and e["node"] == "audit"]
    assert len(impl_outs) == 2
    assert len(audit_outs) == 2
    assert audit_outs[0]["verdict"] == "block"
    assert audit_outs[1]["verdict"] == "pass"
    assert "turn2_resumed" in audit_outs[1]["reasons"][0]

    ref1, ref2 = impl_outs[0]["remote_ref"], impl_outs[1]["remote_ref"]
    assert ref1["branch"] == ref2["branch"] == "pl-cloud/pure_cloud_relay/relay-01/r1"
    assert ref1["base_sha"] == ref2["base_sha"] == base_sha
    assert ref1["commit_sha"] != base_sha
    assert ref2["commit_sha"] != ref1["commit_sha"]
    assert git(origin, "rev-parse", "refs/heads/pl-cloud/pure_cloud_relay/relay-01/r1") == ref2["commit_sha"]


def test_pure_cloud_loop_claude_opus_to_codex_astra_end_to_end(tmp_path: Path, monkeypatch):
    """纯云端接力：claude-cloud(Opus 5.5) 实现 → codex-cloud(Astra 6.3) 独审首轮 block → 无头 continue 同分支 → 二审 pass → handoff。"""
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
    base_sha = git(repo, "rev-parse", "HEAD")

    claude_wrap = tmp_path / "fake-claude-cloud"
    claude_wrap.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(FAKE_CLAUDE)!r}, run_name='__main__')\n", encoding="utf-8")
    claude_wrap.chmod(claude_wrap.stat().st_mode | stat.S_IEXEC)

    codex_wrap = tmp_path / "fake-codex-cloud"
    codex_wrap.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(FAKE_CODEX)!r}, run_name='__main__')\n", encoding="utf-8")
    codex_wrap.chmod(codex_wrap.stat().st_mode | stat.S_IEXEC)

    monkeypatch.setenv("PULSELOOP_CLAUDE_CLOUD", str(claude_wrap))
    monkeypatch.setenv("PULSELOOP_CODEX_CLOUD", str(codex_wrap))
    monkeypatch.setattr(clc, "GIT_POLL_INTERVAL", 0.05)
    monkeypatch.setattr(clc, "INSPECT_AFTER", 0.05)
    monkeypatch.setattr(clc, "INSPECT_INTERVAL", 0.05)

    async def forbid_materialize(*_a, **_kw):
        raise AssertionError("纯云端接力 loop 不得将云端提交拉回本地工作树")

    monkeypatch.setattr(clc, "_materialize_remote", forbid_materialize)
    monkeypatch.setattr(cc, "_materialize_remote", forbid_materialize)

    loop = {
        "schema": "pulseloop.loop/2",
        "name": "pure_cloud_opus_astra",
        "nodes": {
            "implement": {
                "kind": "agent",
                "params": {
                    "backend": "claude-cloud",
                    "model": "claude-opus-5-5",
                    "effort": "high",
                    "task": "在 Claude Cloud 实现功能",
                    "env": ["FAKE_CLAUDE_CLOUD_MODE", "FAKE_CLAUDE_CLOUD_STATE"],
                },
                "infra_retries": 0,
            },
            "audit": {
                "kind": "judge",
                "params": {
                    "backend": "codex-cloud",
                    "model": "gpt-6.3-astra",
                    "prompt": "云端独立只读审计",
                    "env": ["FAKE_CODEX_CLOUD_MODE", "FAKE_CODEX_AUDIT_BLOCK_FIRST"],
                },
                "infra_retries": 0,
                "retry": {
                    "from": "implement",
                    "max": 2,
                    "mode": "continue",
                    "when": {"field": "verdict", "equals": "block"},
                },
            },
            "handoff": {
                "kind": "gate",
                "params": {"mode": "human", "reason": "action_permission", "prompt": "Opus 云端分支已过 Astra 独审"},
                "ends": "success",
            },
        },
        "edges": [
            {"from": "implement", "to": "audit"},
            {"from": "audit", "to": "handoff", "when": {"field": "verdict", "equals": "pass"}},
        ],
        "boundary": {"network": True},
        "iteration": {"max_rounds": 1},
    }
    loop_path = tmp_path / "opus_loop.json"
    loop_path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")

    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "FAKE_CLAUDE_CLOUD_MODE": "write",
        "FAKE_CLAUDE_CLOUD_STATE": str(tmp_path / "claude_state.json"),
        "FAKE_CODEX_CLOUD_MODE": "readonly",
        "FAKE_CODEX_AUDIT_BLOCK_FIRST": "1",
    }
    out = asyncio.run(
        run(loop_path, RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="opus-relay-01", env=env))
    )
    assert out.status == "paused", out
    assert out.pause["node"] == "handoff"
    assert not (Path(out.run_dir) / "workspace" / "cloud_out.txt").exists()

    events = [json.loads(ln) for ln in (Path(out.run_dir) / "events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    impl_outs = [e["payload"]["result"]["output"] for e in events if e["type"] == "node_finished" and e["node"] == "implement"]
    audit_outs = [e["payload"]["result"]["output"] for e in events if e["type"] == "node_finished" and e["node"] == "audit"]
    assert len(impl_outs) == 2 and len(audit_outs) == 2
    assert audit_outs[0]["verdict"] == "block" and audit_outs[1]["verdict"] == "pass"
    assert impl_outs[0]["remote_ref"]["branch"] == impl_outs[1]["remote_ref"]["branch"] == "pl-cloud/pure_cloud_opus_astra/opus-relay-01/r1"
    assert impl_outs[0]["remote_ref"]["base_sha"] == impl_outs[1]["remote_ref"]["base_sha"] == base_sha
    assert git(origin, "rev-parse", "refs/heads/pl-cloud/pure_cloud_opus_astra/opus-relay-01/r1") == impl_outs[1]["remote_ref"]["commit_sha"]

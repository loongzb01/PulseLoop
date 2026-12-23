"""四条审计修复线的交接：审批、脱敏、消费身份、终态收尾和日志前缀在同一真实运行里成立。
只用假 Codex、临时配置/账本/仓库、自造秘密；不调用模型或用户资产。
"""
import asyncio
import importlib
import json
import sys
import tomllib
from importlib.metadata import EntryPoint

import pytest

from pulseloop.interfaces.mcp import create_server
from pulseloop.kernel.events import digest
from pulseloop.runtime import workspace
from pulseloop.services.resume import record_answer, resume
from pulseloop.services.run import RunOptions, run
from tests.runtime.test_runtime_integrity import fake_codex
from tests.services.services_helpers import ROOT, git, read_events, repo  # noqa: F401
from tests.services.test_executor_accounting import Faults, charges

pytestmark = pytest.mark.integration
SECRET = "1234567890123"
EXECUTOR = {"backend": "codex", "model": "gpt-6.1-sol"}
NOW = "2026-10-29T12:00:00.100Z"


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "no-dsh"))
    monkeypatch.setenv("PULSELOOP_LOOPS", str(tmp_path / "no-loops"))
    ledger = tmp_path / "quota" / "ledger.jsonl"
    config = tmp_path / "executors.json"
    config.write_text(json.dumps({"schema": "pulseloop.executors/1", "subscriptions": {
        "local": {"backend": "codex", "models": [EXECUTOR["model"]]}}}))
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(config))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(ledger))
    plugins = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]
    def discover(*, group, name=None):
        return [EntryPoint(name=k, value=v, group=group) for k, v in plugins.get(group, {}).items()
                if name is None or name == k]
    monkeypatch.setattr("pulseloop.runtime.support.entry_points", discover)
    fake_codex(tmp_path, monkeypatch, """import json, os
from pathlib import Path
Path('allowed.txt').write_text('accepted')
print(json.dumps({'type': 'thread.started', 'thread_id': 'integration-session'}), flush=True)
print(json.dumps({'type': 'item.started', 'pin': int(os.environ['AUDIT_PIN'])}), flush=True)
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'done'}}), flush=True)
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 3, 'output_tokens': 2}}), flush=True)
""")
    return ledger


def start(tmp_path, repo):
    loop = {"schema": "pulseloop.loop/2", "name": "integrated", "nodes": {
        "write": {"kind": "agent", "timeout_seconds": 30, "params": {
            "task": "write", "executors": [EXECUTOR], "pool": "integration", "env": ["AUDIT_PIN"]}},
        "check": {"kind": "check", "params": {"provider": "script", "args": {"argv": [sys.executable, "-c",
            "from pathlib import Path; assert Path('allowed.txt').read_text() == 'accepted'; "
            "print('{\"status\":\"pass\",\"findings\":[]}')"]}}},
        "approve": {"kind": "gate", "ends": "success", "params": {"mode": "human", "reason": "merge_review",
                                                                               "prompt": "发布吗？"}}},
        "edges": [{"from": "write", "to": "check"}, {"from": "check", "to": "approve"}],
        "boundary": {"write_paths": ["allowed.txt"], "network": False}, "publish": {"to": "main"}}
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(loop))
    options = RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="r1", cleanup=True,
                         env={"AUDIT_PIN": SECRET, "HOME": str(tmp_path / "home")})
    out = asyncio.run(run(path, options, clock=lambda: NOW))
    assert out.status == "paused", out
    return out, options


def mcp(**args):
    async def call():
        return json.loads((await create_server().call_tool("resume", args))[0].text)
    return asyncio.run(call())


def test_approval_redaction_backfill_and_terminal_cleanup_share_one_run(tmp_path, repo, host, monkeypatch):
    faults = Faults(monkeypatch)
    faults.down = True
    paused, options = start(tmp_path, repo)
    d, seq = paused.run_dir, paused.pause["seq"]
    events = d / "events.jsonl"
    before = events.read_bytes()
    assert charges(host) == [] and SECRET not in before.decode()
    raw = d / "nodes/r1/write.1/stdout"
    records = [json.loads(line) for line in raw.read_text().splitlines()]
    assert next(e["pin"] for e in records if "pin" in e) == digest(SECRET)
    invalid = mcp(run_dir=str(d), action="approve", pause_seq=seq, wait=-1)
    assert not invalid["ok"] and invalid["errors"][0]["code"] == "BAD_ARGS"
    assert events.read_bytes() == before and charges(host) == []
    approve = {"action": "approve", "by": "test", "pause_seq": seq}
    for _ in range(2):
        assert asyncio.run(record_answer(d, approve, options=options)) == (None, None)
    conflict, _ = asyncio.run(record_answer(d, {**approve, "action": "reject"}, options=options))
    assert conflict.errors[0]["code"] == "ANSWER_CONFLICT"
    assert sum(e["type"] == "human_action" for e in read_events(d)) == 1

    faults.down = False
    real_git = workspace.git
    async def locked_ref(path, *args, **kw):
        if args[:2] == ("update-ref", "-d"):
            raise workspace.RuntimeFailure("provider_error", "test ref locked")
        return await real_git(path, *args, **kw)
    monkeypatch.setattr(workspace, "git", locked_ref)
    done = asyncio.run(resume(d, options=options))
    assert done.status == "success" and "test ref locked" in done.warning
    assert "补记未完成" not in done.warning and len(charges(host)) == 1
    assert not (d / "workspace").exists() and git(repo, "show", "main:allowed.txt") == "accepted"
    snapshot, ledger_bytes = events.read_bytes(), host.read_bytes()
    monkeypatch.setattr(workspace, "git", real_git)
    for _ in range(2):
        result = mcp(run_dir=str(d), wait=0)
        assert result["ok"] and result["result"]["status"] == "success"
        assert result["result"]["seq"] == done.seq and not result["result"].get("warning")
        assert events.read_bytes() == snapshot and host.read_bytes() == ledger_bytes
    assert not git(repo, "branch", "--list", "pl/integrated/*")
    assert SECRET not in snapshot.decode()


def test_terminal_settlement_confirms_before_cleanup_and_preserves_warnings(tmp_path, repo, host, monkeypatch):
    faults = Faults(monkeypatch)
    faults.down = True
    paused, options = start(tmp_path, repo)
    options.cleanup = False
    stopped = asyncio.run(resume(paused.run_dir, {"action": "stop", "by": "test"}, options=options))
    assert stopped.status == "stopped" and charges(host) == []
    d = stopped.run_dir
    snapshot = (d / "events.jsonl").read_bytes()
    # 未完成补记与清理告警必须同时保留；恢复后只能补一笔，不能再执行 stop。
    real_git = workspace.git
    async def locked_ref(path, *args, **kw):
        if args[:2] == ("update-ref", "-d"):
            raise workspace.RuntimeFailure("provider_error", "test ref locked")
        return await real_git(path, *args, **kw)
    monkeypatch.setattr(workspace, "git", locked_ref)
    first = mcp(run_dir=str(d), wait=0)
    assert "补记未完成" in first["result"]["warning"] and "test ref locked" in first["result"]["warning"]
    faults.down = False
    settled_before_delete = []
    async def ordered_git(path, *args, **kw):
        if args[:2] == ("update-ref", "-d"):
            settled_before_delete.append(len(charges(host)))
        return await real_git(path, *args, **kw)
    monkeypatch.setattr(workspace, "git", ordered_git)
    second = mcp(run_dir=str(d), wait=0)
    assert settled_before_delete == [1]
    assert second["result"]["status"] == "stopped" and not second["result"].get("warning")
    assert len(charges(host)) == 1 and (d / "events.jsonl").read_bytes() == snapshot


def test_answer_changed_before_lock_is_rejected_before_backfill(tmp_path, repo, host, monkeypatch):
    faults = Faults(monkeypatch)
    faults.down = True
    paused, options = start(tmp_path, repo)
    d = paused.run_dir
    module = importlib.import_module("pulseloop.services.resume")
    real_answer, moved = module._answer, []
    async def interleave(store, answer):
        out = await real_answer(store, answer)
        if answer and answer.get("action") == "reject" and store._lock_fd is None and not moved:
            moved.append(True)
            assert await record_answer(d, {"action": "approve", "by": "other"}, options=options) == (None, None)
            faults.down = False  # 若锁内不复验，错误请求会补账；正确路径应先拒绝冲突。
        return out
    monkeypatch.setattr(module, "_answer", interleave)
    refused, _ = asyncio.run(record_answer(d, {"action": "reject", "by": "test"}, options=options))
    assert refused.errors[0]["code"] == "ANSWER_CONFLICT" and charges(host) == []
    assert [e["payload"]["action"] for e in read_events(d) if e["type"] == "human_action"] == ["approve"]

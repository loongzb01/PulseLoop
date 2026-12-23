"""跨模块失败归因端到端服务回归（2026-12-17）：范围外模块相同失败不再盲目耗尽 max=5 次重试，立即转 ask_verify。"""
import asyncio
import json
from pathlib import Path
import subprocess
import sys

import pytest

from pulseloop.services.run import RunOptions, run as run_loop

pytestmark = pytest.mark.integration


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "python/sample_project/l01").mkdir(parents=True)
    (repo / "python/sample_project/l01/core.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "tests/training_snapshot").mkdir(parents=True)
    (repo / "tests/training_snapshot/test_audit_round30_regressions.py").write_text("# other module\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-qm", "init"],
        check=True,
    )
    return repo


def _make_fake_codex(tmp_path: Path, counter_file: Path) -> Path:
    script = tmp_path / "fake-codex.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"cf = pathlib.Path({str(counter_file)!r})\n"
        "n = int(cf.read_text()) + 1 if cf.exists() else 1\n"
        "cf.write_text(str(n))\n"
        "pathlib.Path('python/sample_project/l01/core.py').write_text(f'X = {n + 1}\\n')\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': f's-{n}'}), flush=True)\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': f'edit {n}'}}), flush=True)\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}}), flush=True)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _make_loop(write_paths: list[str], verify_script: str) -> dict:
    return {
        "schema": "pulseloop.loop/2",
        "name": "cross_module_check",
        "nodes": {
            "implement": {
                "kind": "agent",
                "params": {"backend": "codex", "model": "gpt-6-luna", "task": "修 l01"},
                "infra_retries": 0,
            },
            "verify": {
                "kind": "check",
                "params": {"provider": "tests", "args": {"argv": [sys.executable, "-c", verify_script]}},
                "infra_retries": 0,
                "retry": {"from": "implement", "max": 5, "mode": "continue"},
            },
            "ask_verify": {
                "kind": "gate",
                "params": {"mode": "human", "reason": "plan_review", "prompt": "verify 未通过，交回人工归因"},
            },
        },
        "edges": [
            {"from": "implement", "to": "verify"},
            {"from": "verify", "to": "ask_verify", "when": {"on_failure": True}},
        ],
        "iteration": {"max_rounds": 1},
        "boundary": {"write_paths": write_paths, "network": False},
    }


def _fail_other_module_script() -> str:
    return (
        "import pathlib, sys, time; "
        "p = pathlib.Path('tests/training_snapshot/test_audit_round30_regressions.py').resolve(); "
        "sys.stderr.write(f'Traceback (most recent call last):\\n"
        "  File \"{p}\", line 638, in test_recovery_refuses_a_change_during_the_second_closing_round\\n"
        "    assert False\\n"
        "AssertionError: None is not an instance of RecoveryVerificationError\\n"
        "Ran 16 tests in 0.634s\\nFAILED (failures=1)\\n'); "
        "sys.exit(1)"
    )


def test_cross_module_repeated_failure_short_circuits_max5_and_escalates_to_ask_verify(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    counter = tmp_path / "count.txt"
    monkeypatch.setenv("PULSELOOP_CODEX", str(_make_fake_codex(tmp_path, counter)))
    loop_path = tmp_path / "loop.json"
    loop_path.write_text(json.dumps(_make_loop(["."], _fail_other_module_script())), encoding="utf-8")
    outcome = asyncio.run(run_loop(loop_path, RunOptions(repo=repo, run_root=tmp_path / "runs", cleanup=False)))
    assert outcome.status == "paused"
    assert outcome.pause["node"] == "ask_verify"
    # 原本会烧满 1+5=6 次 implement；跨模块重复归因后第 2 次 verify 即熔断，只跑 2 次 implement
    assert int(counter.read_text()) == 2
    events = [json.loads(l) for l in (Path(outcome.run_dir) / "events.jsonl").read_text().splitlines() if l.strip()]
    retries = [e for e in events if e["type"] == "retry_scheduled"]
    assert len(retries) == 1
    assert "跨模块失败归因" in retries[0]["payload"]["note"]


def test_cross_module_outside_narrow_write_paths_stops_immediately_on_attempt1(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    counter = tmp_path / "count_narrow.txt"
    monkeypatch.setenv("PULSELOOP_CODEX", str(_make_fake_codex(tmp_path, counter)))
    loop_path = tmp_path / "loop_narrow.json"
    loop_path.write_text(
        json.dumps(_make_loop(["python/sample_project/l01/", "tests/l01/"], _fail_other_module_script())),
        encoding="utf-8",
    )
    outcome = asyncio.run(run_loop(loop_path, RunOptions(repo=repo, run_root=tmp_path / "runs2", cleanup=False)))
    assert outcome.status == "paused"
    assert outcome.pause["node"] == "ask_verify"
    # 失败模块不在可写边界内，第 1 次 verify 直接停重试，零浪费返工
    assert int(counter.read_text()) == 1

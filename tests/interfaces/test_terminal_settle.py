"""公开恢复入口的终态收尾一致（2026-10-29 run-integrity，第 1 线独立审计 P2）：已定局却还留着工作树与 pl/ 分支的运行，
MCP resume、CLI resume --detach、CLI 前台 resume 都和直接调 services.resume(cleanup=True) 一样补清；不写事件、不重跑、
不重新发布、不改终态，重复调用幂等；过期回答在副作用之前拒绝。全部离线：本地 program、临时 git 仓库，不起模型。
原反例：/private/tmp/pulseloop-review1-l_jn09su/runfix/tests/services/test_review_terminal_cleanup.py。"""
import asyncio
import json
import sys
import tomllib
from importlib.metadata import EntryPoint

import pytest

from pulseloop.interfaces.mcp import create_server
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import ROOT, git, repo  # noqa: F401

pytestmark = pytest.mark.integration

GOOD = "from pathlib import Path; Path('allowed.txt').write_text('GOOD'); print('{}')"


@pytest.fixture(autouse=True)
def plugins(monkeypatch):
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]
    def discover(*, group, name=None):
        return [EntryPoint(name=k, value=v, group=group) for k, v in config.get(group, {}).items() if name in (None, k)]
    monkeypatch.setattr("pulseloop.runtime.support.entry_points", discover)


def leftover(tmp_path, repo, name):
    """人在发布前的关卡选了 stop，当时没开 cleanup（旧版出口就是这样）：已定局，工作树与 pl/ 分支还在。"""
    loop = {"schema": "pulseloop.loop/2", "name": name, "publish": {"to": "main"},
            "nodes": {"work": {"kind": "program", "timeout_seconds": 30, "params": {"argv": [sys.executable, "-B", "-c", GOOD]}},
                      "approve": {"kind": "gate", "ends": "success",
                                  "params": {"mode": "human", "reason": "merge_review", "prompt": "发布吗"}}},
            "edges": [{"from": "work", "to": "approve"}]}
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    options = RunOptions(repo=repo, run_root=tmp_path / "root", run_id="r1")
    paused = asyncio.run(run(path, options))
    stopped = asyncio.run(resume(paused.run_dir, {"action": "stop", "by": "t", "pause_seq": paused.pause["seq"]}, options=options))
    assert stopped.status == "stopped" and (paused.run_dir / "workspace").is_dir()
    assert git(repo, "branch", "--list", f"pl/{name}/*") != ""
    return paused.run_dir, paused.pause["seq"]


def snapshot(repo, d):
    return [(d / n).read_bytes() for n in ("events.jsonl", "loop.json", "origin.json")] + [git(repo, "rev-parse", "main")]


def mcp_resume(**args):
    async def go():
        return json.loads((await create_server().call_tool("resume", args))[0].text)
    return asyncio.run(go())


def test_mcp_resume_settles_finished_run(tmp_path, repo):
    d, seq = leftover(tmp_path, repo, "mcp")
    before = snapshot(repo, d)
    stale = mcp_resume(run_dir=str(d), action="approve", pause_seq=seq, wait=0)
    assert not stale["ok"] and stale["errors"][0]["code"] == "STALE_ANSWER"
    assert (d / "workspace").is_dir() and snapshot(repo, d) == before          # 过期回答在副作用之前拒绝
    for _ in range(2):                                                         # 第二次没有可清的：幂等
        out = mcp_resume(run_dir=str(d), wait=0)
        assert out["ok"] and out["result"]["status"] == "stopped" and not out["result"].get("warning"), out
        assert not (d / "workspace").exists() and git(repo, "branch", "--list", "pl/mcp/*") == ""
        assert snapshot(repo, d) == before


@pytest.mark.parametrize("mode", ["--detach", "foreground"])
def test_cli_resume_settles_finished_run(tmp_path, repo, cli, mode):
    d, _ = leftover(tmp_path, repo, "cli")
    before = snapshot(repo, d)
    args = ["resume", d] + ([mode] if mode == "--detach" else [])
    out = cli(*args, plugins=True)
    assert out.code == 0 and out.json["result"]["status"] == "stopped", out.json
    assert not (d / "workspace").exists() and git(repo, "branch", "--list", "pl/cli/*") == ""
    assert snapshot(repo, d) == before and not (d / "runner.log").exists()     # 定局不起运行器

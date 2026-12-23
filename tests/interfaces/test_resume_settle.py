"""公共恢复入口补记额度账本（2026-10-29 executor-accounting 第二轮，审计复核 P2）：MCP resume、CLI 前台 resume、
CLI resume --detach 三个公开入口对同一个"调用已完整完成、账本当时没写进去"的运行行为一致——补记恰好一次，
重复与交替调用不加账，业务终态不变，账本还坏着时照实提醒没补完。

运行本身在本进程用假 opencode 跑完（tests/services/test_executor_accounting.Faults 让账本追加与收尾 flush 一直失败）；
MCP 用进程内服务（create_server），CLI 用子进程（conftest 的 cli），配置与账本经 PULSELOOP_EXECUTORS/PULSELOOP_LEDGER
指向 tmp_path。"持续读写失败"把账本路径换成目录，子进程里同样生效。"""
import asyncio
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.interfaces.mcp import create_server
from pulseloop.services.run import RunOptions, run
from tests.interfaces.test_run_wait import call
from tests.services.services_helpers import ROOT, read_events, repo, write_loop  # noqa: F401
from tests.services.test_executor_accounting import Faults, charges
from tests.services.test_executor_run import A, clock, pool_env, pool_loop  # noqa: F401

pytestmark = pytest.mark.integration

INCOMPLETE = "额度账本补记未完成"


@pytest.fixture(autouse=True)
def plugins(monkeypatch):
    """本进程按 pyproject 找插件（MCP 服务会按 group 枚举，services 夹具只支持按名字找）。"""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]

    def discover(*, group, name=None):
        return [EntryPoint(name=n, value=v, group=group) for n, v in config.get(group, {}).items() if name in (None, n)]
    monkeypatch.setattr("pulseloop.runtime.support.entry_points", discover)


def finished(tmp_path, write_loop, pool_env, monkeypatch, run_id, **opts):
    """跑完一次：结果事件带 charge_id，账本追加与收尾 flush 一直失败 → 这次调用在账本里缺一条。"""
    faults = Faults(monkeypatch)
    faults.down = True
    options = RunOptions(repo=tmp_path / "repo", run_root=tmp_path / "pl", run_id=run_id, **opts)
    out = asyncio.run(run(write_loop(pool_loop("做事", [A]), name=f"{run_id}.json"), options, clock=clock))
    faults.down = False
    monkeypatch.setattr("pulseloop.runtime.ledger_io.append", faults.real)
    assert out.status == "success"
    [cid] = [e["payload"]["charge_id"] for e in read_events(out.run_dir) if e["type"] == "node_finished" and e["node"] == "implement"]
    return out.run_dir, cid


def ids(ledger):
    return sorted(c["charge_id"] for c in charges(ledger))


async def mcp_resume(run_dir, times=1):
    async with create_connected_server_and_client_session(create_server()) as session:
        return [await call(session, "resume", run_dir=str(run_dir), wait=0) for _ in range(times)]


def test_mcp_resume_of_finished_run_settles_exactly_once(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """审计反例：MCP resume 遇到已定局的运行走 record_answer 直接返回，从前不补账。"""
    run_dir, cid = finished(tmp_path, write_loop, pool_env, monkeypatch, "m1")
    log = (run_dir / "events.jsonl").read_bytes()
    replies = asyncio.run(mcp_resume(run_dir, times=3))
    for r in replies:
        assert r["ok"] and r["result"]["status"] == "success" and INCOMPLETE not in r["result"].get("warning", "")
    assert ids(pool_env) == [cid]
    assert (run_dir / "events.jsonl").read_bytes() == log and not (run_dir / "runner.log").exists()   # 不起运行器、不写事件


def test_cli_foreground_detach_and_mcp_agree_and_never_double_count(tmp_path, repo, write_loop, pool_env, monkeypatch, cli):
    one, c1 = finished(tmp_path, write_loop, pool_env, monkeypatch, "c1")
    two, c2 = finished(tmp_path, write_loop, pool_env, monkeypatch, "c2")
    fg = cli("resume", one, plugins=True)                      # CLI 前台
    assert fg.code == 0 and ids(pool_env) == [c1]
    dt = cli("resume", two, "--detach", plugins=True)          # CLI --detach：定局直接返回，不起运行器
    assert dt.code == 0 and ids(pool_env) == sorted([c1, c2])
    for out in (fg, dt):
        assert out.json["result"]["status"] == "success" and INCOMPLETE not in out.json["result"].get("warning", "")
    assert not (two / "runner.log").exists()
    # 交替：每个入口在两个运行上各来一遍，账不再变
    for run_dir in (one, two):
        assert cli("resume", run_dir, "--detach", plugins=True).code == 0
        assert cli("resume", run_dir, plugins=True).code == 0
        asyncio.run(mcp_resume(run_dir))
    assert ids(pool_env) == sorted([c1, c2])


def test_persistent_ledger_failure_is_reported_by_every_entry_then_settles_once(tmp_path, repo, write_loop, pool_env,
                                                                               monkeypatch, cli):
    run_dir, cid = finished(tmp_path, write_loop, pool_env, monkeypatch, "f1")
    pool_env.unlink(missing_ok=True)
    pool_env.mkdir(parents=True)                               # 账本路径是目录：读写都 EISDIR
    answers = [cli("resume", run_dir, plugins=True).json, cli("resume", run_dir, "--detach", plugins=True).json,
               *asyncio.run(mcp_resume(run_dir))]
    for r in answers:
        assert r["ok"] and r["result"]["status"] == "success", r          # 业务终态不变
        assert INCOMPLETE in r["result"].get("warning", ""), r            # 不暗示已补完
    pool_env.rmdir()
    for r in asyncio.run(mcp_resume(run_dir, times=2)) + [cli("resume", run_dir, "--detach", plugins=True).json]:
        assert r["ok"] and INCOMPLETE not in r["result"].get("warning", "")
    assert ids(pool_env) == [cid]


def test_cleaned_finished_run_settles_through_mcp_and_cli(tmp_path, repo, write_loop, pool_env, monkeypatch, cli):
    run_dir, cid = finished(tmp_path, write_loop, pool_env, monkeypatch, "w1", cleanup=True)
    assert not (Path(run_dir) / "workspace").exists()
    [r] = asyncio.run(mcp_resume(run_dir))
    assert r["ok"] and r["result"]["status"] == "success" and ids(pool_env) == [cid]
    assert cli("resume", run_dir, "--detach", plugins=True).code == 0 and cli("resume", run_dir, plugins=True).code == 0
    assert ids(pool_env) == [cid]


def test_mcp_transient_settle_failure_is_not_reported_once_confirmed(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """审计复核 P3 的 MCP 口径：入口补记遇一次写前失败，返回前的核对补齐——回复里没有"补记未完成"，账本恰好一条。"""
    run_dir, cid = finished(tmp_path, write_loop, pool_env, monkeypatch, "t1")
    Faults(monkeypatch, "before")
    [r] = asyncio.run(mcp_resume(run_dir))
    assert r["ok"] and r["result"]["status"] == "success" and INCOMPLETE not in r["result"].get("warning", "")
    assert ids(pool_env) == [cid]

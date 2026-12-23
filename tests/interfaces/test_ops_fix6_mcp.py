"""N 线 ops-fix6（第六轮）MCP 运行侧回归：F-05 一份响应只有一种状态、F-06 首条事件前的 seq、F-08 wait=0 是快照、
F-11 inspect 保留结构化 warning、D-16 wait 不再全读第二遍、D-13 前台持锁不建议 resume、D-14 CLI 说清"未认领"。
进程内 MCP 客户端；日志用录好的 coding_loop 真实运行前缀，不调模型，不起运行器（锁由测试进程持有）。"""
import asyncio
import fcntl
import json
import os
import shutil
import sys
import time

import pytest
from mcp.shared.memory import create_connected_server_and_client_session as connect

from pulseloop.interfaces import cli
from pulseloop.interfaces.mcp import FLOW, create_server
from pulseloop.kernel import events as E
from pulseloop.kernel import store, types
from pulseloop.services import detach
from pulseloop.services.progress import HANDOFF, TORN_WARNING
from tests.services.services_helpers import ROOT

pytestmark = pytest.mark.integration
GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop" / "real_run"
LINES = (GOLDEN / "events.jsonl").read_bytes().splitlines(True)
RUNNING, PAUSED, ANSWERED = 10, 35, 37


def prefix(tmp_path, n, name="r", tail=b""):
    d = tmp_path / name
    d.mkdir()
    shutil.copy(GOLDEN / "loop.json", d / "loop.json")
    (d / "events.jsonl").write_bytes(b"".join(LINES[:n]) + tail)
    return d


def hold(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def mcp_calls(*calls):
    """按顺序调 MCP 工具，返回各自的响应；calls 里可以是 (工具, 参数) 或无参函数（在两次调用之间改盘）。"""
    async def go():
        out = []
        async with connect(create_server()) as s:
            for c in calls:
                if callable(c):
                    c()
                    continue
                t = time.monotonic()
                r = await s.call_tool(c[0], c[1])
                resp = json.loads(r.content[0].text)
                resp["_seconds"] = time.monotonic() - t   # 只量这一次调用（不含起服务）
                assert types.validate("response", {k: v for k, v in resp.items() if k != "_seconds"}) == [], resp
                out.append(resp)
        return out
    return asyncio.run(go())


def test_f05_answered_prefix_one_status_in_mcp_and_cli_inspect(tmp_path):
    """F-05：回答已落盘、运行器未接手（37 条事件）：MCP inspect 的 result.status、summary.status 与 lines 末行是同一件事，
    CLI inspect 对同一目录给出同一状态。"""
    d = prefix(tmp_path, ANSWERED)
    [r] = mcp_calls(("inspect", {"run_dir": str(d)}))
    res = r["result"]
    assert res["status"] == res["summary"]["status"] == "running"
    assert res["lines"][-1] == f"状态：运行中（{HANDOFF}），第 1 轮，支线 main"
    c = cli.dispatch(["inspect", str(d)])["result"]
    assert c["status"] == c["summary"]["status"] == "running" and c["lines"][-1] == res["lines"][-1]


def test_f06_wait_before_first_event_reports_visible_seq(tmp_path):
    """F-06：持 runner.lock、尚无事件的目录上 wait(since_seq=99, wait=0) 返回 starting、seq=0；之后写出的前几条事件
    用返回的 seq 续等能看到。"""
    d = tmp_path / "r"
    d.mkdir()
    shutil.copy(GOLDEN / "loop.json", d / "loop.json")
    fd = hold(d / detach.RUNNER_LOCK)
    try:
        first, later = mcp_calls(("wait", {"run_dir": str(d), "since_seq": 99, "wait": 0}),
                                 lambda: (d / "events.jsonl").write_bytes(b"".join(LINES[:3])),
                                 ("wait", {"run_dir": str(d), "since_seq": 0, "wait": 0}))
    finally:
        os.close(fd)
    assert (first["result"]["status"], first["result"]["seq"]) == ("starting", 0)
    assert "--since-seq 0" in first["next"][0]["command"]
    assert later["result"]["seq"] == 3 and any(x.startswith("[1] ") for x in later["result"]["lines"])


def test_f08_wait_zero_returns_paused_snapshot_immediately(tmp_path):
    """F-08（裁定 10）：已暂停、仍持 runner.lock 的目录上 wait=0 在 0.5 秒内返回 paused；说明里写清 wait 的含义与四种状态。"""
    d = prefix(tmp_path, PAUSED)
    fd = hold(d / detach.RUNNER_LOCK)
    try:
        [r] = mcp_calls(("wait", {"run_dir": str(d), "since_seq": 0, "wait": 0}))
    finally:
        os.close(fd)
    assert r["result"]["status"] == "paused" and r["_seconds"] < 0.5, (r["result"]["status"], r["_seconds"])
    for text in ("wait 是观察窗口", "wait=0 立即返回当前快照", "starting", "running", "paused", "success/failure/stopped"):
        assert text in FLOW


def test_f11_mcp_and_cli_inspect_keep_torn_tail_warning(tmp_path):
    """F-11：45 条完整事件后追加半行，CLI 与 MCP 的 inspect 都带 result.warning。"""
    d = prefix(tmp_path, len(LINES), tail=b'{"seq": 46, "type')
    [r] = mcp_calls(("inspect", {"run_dir": str(d)}))
    assert r["result"]["warning"] == TORN_WARNING and r["result"]["summary"]["torn_tail"] is True
    assert cli.dispatch(["inspect", str(d)])["result"]["warning"] == TORN_WARNING


def test_d16_wait_validates_each_event_once(tmp_path, monkeypatch):
    """D-16：wait=0 的返回复用等待时读到的同一个前缀：严格校验次数不超过事件数（修前是两倍），各字段出自同一前缀。"""
    d = prefix(tmp_path, 1)
    head = json.loads(LINES[0])
    with (d / "events.jsonl").open("a") as f:
        for seq in range(2, 1501):
            ev = E.human_action(run_id=head["run_id"], ts=head["ts"], round=1, branch="main", after_seq=seq - 1,
                                action="note", by="t", note="m")
            f.write(json.dumps(dict(ev, seq=seq)) + "\n")
    calls = []
    original = store._check_event
    monkeypatch.setattr(store, "_check_event", lambda *a, **k: (calls.append(1), original(*a, **k))[1])
    [r] = mcp_calls(("wait", {"run_dir": str(d), "since_seq": 1499, "wait": 0}))
    assert len(calls) <= 1500, len(calls)
    assert (r["result"]["status"], r["result"]["seq"]) == ("running", 1500)
    assert [x for x in r["result"]["lines"] if x.startswith("[")] == [x for x in r["result"]["lines"] if x.startswith("[1500]")]


@pytest.mark.skipif(sys.platform != "darwin", reason="不取锁地看 Store 锁只在 macOS 上可行（F_GETLK）")
def test_d13_foreground_store_lock_means_wait_not_resume(tmp_path):
    """D-13：前台运行持 Store 锁（没有 runner.lock）时 wait/inspect 的 next 是 wait，不给 resume；
    真正中断的运行（无人持锁、未定局）仍建议 resume；已定局的给看结果。"""
    d = prefix(tmp_path, RUNNING)
    fd = hold(d / ".lock")
    try:
        waited, inspected = mcp_calls(("wait", {"run_dir": str(d), "since_seq": 0, "wait": 0}), ("inspect", {"run_dir": str(d)}))
    finally:
        os.close(fd)
    for r in (waited, inspected):
        assert r["result"]["status"] == "running" and r["next"][0]["command"].startswith("wait "), r["next"]
    [after] = mcp_calls(("wait", {"run_dir": str(d), "since_seq": 0, "wait": 0}))
    assert after["next"][0]["command"].startswith("resume "), after["next"]
    [done] = mcp_calls(("wait", {"run_dir": str(prefix(tmp_path, len(LINES), "done")), "since_seq": 0, "wait": 0}))
    assert done["result"]["status"] == "success" and not done["next"][0]["command"].startswith("resume ")


def test_d14_cli_says_runner_still_starting_when_unclaimed(tmp_path, monkeypatch, capsys):
    """D-14：握手等到超时仍未认领时，CLI 不当成功也不当失败：结果行当没有（照日志回答），stderr 明说运行器还在启动、用 inspect 看。
    被别的运行器占着（locked）照旧报 RUN_DIR_LOCKED。"""
    class Proc:
        pid = 4242

    sp = detach.Spawned(tmp_path, Proc(), 0, [], "c")

    async def unclaimed(sp, timeout=0):
        return detach.Claim("unclaimed")
    monkeypatch.setattr(detach, "claimed", unclaimed)
    assert cli._claimed_outcome({"outcome": None, "exited": False}, sp, tmp_path, str(tmp_path)) is None
    err = capsys.readouterr().err
    assert "还在启动" in err and f"inspect {tmp_path}" in err and "4242" in err

    async def locked(sp, timeout=0):
        return detach.Claim("locked", {"status": "invalid", "errors": [{"code": "RUN_DIR_LOCKED"}]})
    monkeypatch.setattr(detach, "claimed", locked)
    with pytest.raises(cli.CliError) as exc:
        cli._claimed_outcome({"outcome": None, "exited": False}, sp, tmp_path, str(tmp_path))
    assert exc.value.error["code"] == "RUN_DIR_LOCKED"

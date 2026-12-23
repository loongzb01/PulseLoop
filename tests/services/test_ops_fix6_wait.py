"""N 线 ops-fix6（第六轮）等待与读取的 services 回归：D-13 无句柄等待认 Store 锁、D-14 握手三种结果、
F-08 只观察的 until_stop 不等交接、F-05 回答已落盘的命名情形、B-16 替换只校验一遍、D-12 定义被换。
用录好的 coding_loop 真实日志前缀，不调模型；锁用测试进程自己持有的 flock 扮演前台运行或运行器。"""
import asyncio
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time

import pytest

from pulseloop.kernel import store
from pulseloop.services import detach
from pulseloop.services.progress import HANDOFF, Follower, progress
from tests.services.services_helpers import ROOT

pytestmark = pytest.mark.integration
GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop" / "real_run"
LINES = (GOLDEN / "events.jsonl").read_bytes().splitlines(True)
RUNNING, PAUSED, ANSWERED = 10, 35, 37   # 前 10 条在跑；35 号是 merge_review 暂停；36、37 是回答，运行器还没接手


def prefix(tmp_path, n, name="r"):
    d = tmp_path / name
    d.mkdir()
    shutil.copy(GOLDEN / "loop.json", d / "loop.json")
    (d / "events.jsonl").write_bytes(b"".join(LINES[:n]))
    return d


def hold(path, mode=fcntl.LOCK_EX):
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, mode | fcntl.LOCK_NB)
    return fd


@pytest.mark.skipif(sys.platform != "darwin", reason="不取锁地看 flock 只在 macOS 上可行（F_GETLK）")
def test_d13_store_lock_counts_as_someone_running(tmp_path):
    """D-13：前台 run/resume 持的是 Store 的 .lock（没有 runner.lock）。无句柄的 until_stop 要把它当作有人在跑接着等，
    不返回 exited=True；没人持锁就立即按已退出返回。探测不取锁：持锁期间另一个打开者照样被拒、放锁后能拿到。"""
    d = prefix(tmp_path, RUNNING)
    fd = hold(d / ".lock")
    try:
        assert detach.dir_locked(d) and not detach.alive(d)
        t = time.monotonic()
        got = asyncio.run(detach.until_stop(d, 0, 0.6))
        assert time.monotonic() - t >= 0.5 and got["exited"] is False and got["progress"]["status"] == "running"
    finally:
        os.close(fd)
    assert not detach.dir_locked(d)
    got = asyncio.run(detach.until_stop(d, 0, 5))
    assert got["exited"] is True and got["progress"]["status"] == "running"   # 无人持锁且未定局：可恢复的中断
    with store.Store.open(d):   # 探测从没拿过锁
        pass


def _spawned(tmp_path, proc):
    d = tmp_path / "hs"
    d.mkdir(exist_ok=True)
    (d / detach.RUNNER_LOG).touch()
    return detach.Spawned(d, proc, 0, [], "claim")


def test_d14_live_but_unclaimed_runner_is_its_own_result(tmp_path):
    """D-14：存活但在超时内没认领的子进程，握手返回 unclaimed，不再与"已认领"同为 None。"""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        claim = asyncio.run(detach.claimed(_spawned(tmp_path, proc), timeout=0.5))
        assert claim == detach.Claim("unclaimed")
    finally:
        proc.kill()
        proc.wait()


def test_d14_claimed_and_locked_stay_distinct(tmp_path):
    """D-14：写了 LOCKED <自己的 pid> 的是 claimed；没认领就以 RUN_DIR_LOCKED 退出的是 locked，带它的结果行。"""
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        sp = _spawned(tmp_path, live)
        (sp.run_dir / detach.RUNNER_LOG).write_text(f"{detach.LOCKED}{live.pid}\n")
        assert asyncio.run(detach.claimed(sp, timeout=0.5)) == detach.Claim("claimed")
    finally:
        live.kill()
        live.wait()
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    (tmp_path / "x").mkdir()
    sp = _spawned(tmp_path / "x", dead)
    line = {"status": "invalid", "errors": [{"code": "RUN_DIR_LOCKED", "message": "m"}], "pid": dead.pid}
    (sp.run_dir / detach.RUNNER_LOG).write_text(detach.OUTCOME + json.dumps(line) + "\n")
    claim = asyncio.run(detach.claimed(sp, timeout=0.5))
    assert claim.state == "locked" and claim.outcome["errors"][0]["code"] == "RUN_DIR_LOCKED"


def test_f08_observer_until_stop_does_not_wait_for_handover(tmp_path):
    """F-08（裁定 10）：停点已落盘、运行器仍持 runner.lock 时，handover=0 的 until_stop（MCP wait 用）立即返回；
    默认的交接等待仍在（起运行器的 run/resume 路径用）。"""
    d = prefix(tmp_path, PAUSED)
    fd = hold(d / detach.RUNNER_LOCK)
    try:
        t = time.monotonic()
        got = asyncio.run(detach.until_stop(d, 0, 0, handover=0))
        assert time.monotonic() - t < 0.5 and got["progress"]["status"] == "paused"
        t = time.monotonic()
        asyncio.run(detach.until_stop(d, 0, 0, handover=0.6))
        assert time.monotonic() - t >= 0.5
    finally:
        os.close(fd)


def test_f05_answered_prefix_is_one_named_running_state(tmp_path):
    """F-05：回答已落盘、运行器未接手：progress / Follower / until_stop 的 view 都说 running，末行用同一个说法，没有暂停段。"""
    d = prefix(tmp_path, ANSWERED)
    p = progress(d)
    assert p["status"] == "running" and p["pause"] is None
    assert p["lines"][-1] == f"状态：运行中（{HANDOFF}），第 1 轮，支线 main"
    f = Follower(d)
    assert f.poll() == p and f.view()["status"] == "running"
    assert progress(prefix(tmp_path, PAUSED, "p"))["status"] == "paused"   # 没人回答的暂停照旧是 paused


def _count(monkeypatch):
    calls = []
    original = store._check_event
    monkeypatch.setattr(store, "_check_event", lambda *a, **k: (calls.append(1), original(*a, **k))[1])
    return calls


def test_b16_replaced_log_is_validated_once_in_the_same_poll(tmp_path, monkeypatch):
    """B-16：Follower 发现日志被整份替换（4 行换成 3 行）时，同一次 poll 只严格校验 3 次，复用这次已读出的行；
    结果仍与 progress 逐字相同。"""
    d = prefix(tmp_path, 4)
    f = Follower(d)
    calls = _count(monkeypatch)
    assert f.poll()["seq"] == 4 and len(calls) == 4
    tmp = d / "events.new"
    tmp.write_bytes(b"".join(LINES[:3]))
    os.replace(tmp, d / "events.jsonl")
    calls.clear()
    got = f.poll()
    assert len(calls) == 3 and got["seq"] == 3
    assert got == progress(d)


def test_d12_follower_notices_replaced_definition(tmp_path):
    """D-12：持续等待的 Follower 在 loop.json 被改了之后，与新起的 progress 一样报 invalid；改回去两者又一样。"""
    d = prefix(tmp_path, len(LINES))
    f = Follower(d)
    assert f.poll()["status"] == progress(d)["status"] == "success"
    original = (d / "loop.json").read_text()
    loop = json.loads(original)
    loop["name"] = "changed"
    (d / "loop.json").write_text(json.dumps(loop))
    new = progress(d)
    assert new["status"] == "invalid" and f.poll() == new
    (d / "loop.json").write_text(original)
    assert f.poll() == progress(d) and f.poll()["status"] == "success"

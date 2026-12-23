"""审计 A2：两个进程（各自一个 MCP 服务）同时保存到同一路径。

存在性检查、两份暂存、两次替换与失败回滚在同一把跨进程锁里，锁内重查：
- 都不给 force：先进锁的那个保存一整套，另一个 FILE_EXISTS（不是两个都成功、互相覆盖）；
- 都给 force：两次保存排队，最后一份是某一次完整的 loop + 设计记录（不会 loop 来自 B、记录来自 A）；
- 单次调用写到一半失败：回滚、放锁，下一次保存照常成功。
时序靠进程间 Event 固定（A 停在锁内的第一次替换前/后，B 报告自己等锁），不靠 sleep 碰运气。
"""
import asyncio
import copy
import fcntl
import json
import multiprocessing
import os
from pathlib import Path

import pytest

from pulseloop.interfaces import cli as CLI
from pulseloop.services.common import digest

pytestmark = pytest.mark.integration
WAIT = 60   # 只是防挂死的上限；正常路径由 Event 推进


def _draft(tag):
    from tests.interfaces.test_mcp import DRAFT
    draft = copy.deepcopy(DRAFT)
    draft["goal"] = f"design {tag}"
    return draft


async def _create_and_save(tag, path, force):
    from mcp.shared.memory import create_connected_server_and_client_session
    from pulseloop.interfaces.mcp import create_server
    from tests.interfaces.test_executors_interfaces import call
    server = create_server()
    async with create_connected_server_and_client_session(server) as s:
        assert (await call(s, "init", name="shared"))["ok"]
        checked = await call(s, "design_check", draft=_draft(tag))
        assert (await call(s, "confirm_spec", digest=checked["result"]["digest"]))["ok"]
        assert (await call(s, "fill", node="review", path="params.prompt", value=f"prompt {tag}"))["ok"]
        assert (await call(s, "validate"))["ok"] and (await call(s, "readback"))["ok"]
        return await call(s, "save", path=str(path), **({"force": True} if force else {}))


def _child(tag, path, force, cwd, events, pause, results):
    """pause：None 不停；"before"/"after" = 在替换 loop 文件之前/之后停住，直到 release。"""
    os.chdir(cwd)
    loop_path = os.path.realpath(path)
    real_replace, real_flock = os.replace, fcntl.flock

    def replace(src, dst, *a, **k):
        hit = pause is not None and os.path.realpath(dst) == loop_path
        if hit and pause == "before":
            events["paused"].set()
            events["release"].wait(WAIT)
        out = real_replace(src, dst, *a, **k)
        if hit and pause == "after":
            events["paused"].set()
            events["release"].wait(WAIT)
        return out

    def flock(fd, op):
        # 等锁的那一方：先非阻塞试一次，拿不到就报告"在等锁"，再照原样调用
        if op & fcntl.LOCK_EX and not op & fcntl.LOCK_NB:
            try:
                return real_flock(fd, op | fcntl.LOCK_NB)
            except BlockingIOError:
                events["blocked"].set()
                return real_flock(fd, op)
        try:
            return real_flock(fd, op)
        except BlockingIOError:
            events["blocked"].set()
            raise

    os.replace, fcntl.flock = replace, flock
    try:
        results.put((tag, asyncio.run(_create_and_save(tag, path, force))))
    except BaseException as exc:   # noqa: BLE001 - 子进程异常交回主进程断言
        results.put((tag, {"ok": False, "errors": [{"code": "CHILD", "message": repr(exc)}]}))
    finally:
        events["done"].set()


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PULSELOOP_LOOPS", str(tmp_path / "no-loops"))
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "no-dsh"))
    monkeypatch.chdir(tmp_path)
    return multiprocessing.get_context("spawn")


def _events(mp):
    return {k: mp.Event() for k in ("paused", "release", "blocked", "done")}


def _race(ctx, tmp_path, force, pause):
    """A 停在锁内（loop 替换前/后），B 跑起来直到它等锁或跑完，再放 A。返回 {tag: 响应}。"""
    path = tmp_path / "loops" / "shared.json"
    results = ctx.Queue()
    a_events, b_events = _events(ctx), _events(ctx)
    a = ctx.Process(target=_child, args=("A", str(path), force, str(tmp_path), a_events, pause, results))
    a.start()
    assert a_events["paused"].wait(WAIT), "A 没走到替换"
    b = ctx.Process(target=_child, args=("B", str(path), force, str(tmp_path), b_events, None, results))
    b.start()
    deadline = WAIT / 0.05
    while not (b_events["blocked"].is_set() or b_events["done"].is_set()) and deadline:
        b_events["done"].wait(0.05)
        deadline -= 1
    a_events["release"].set()
    out = dict(results.get(timeout=WAIT) for _ in range(2))
    a.join(WAIT), b.join(WAIT)
    assert a.exitcode == 0 and b.exitcode == 0
    return out, path, b_events["blocked"].is_set()


def _pair(path):
    loop = json.loads(path.read_text(encoding="utf-8"))
    record = json.loads(path.with_name(path.name + ".design.json").read_text(encoding="utf-8"))
    return loop, record


def _consistent(loop, record):
    """loop 与设计记录来自同一次保存：摘要相符，提示词与设计稿目标出自同一会话。"""
    tag = record["spec"]["goal"].removeprefix("design ")
    assert record["loop_digest"] == digest(loop)
    assert loop["nodes"]["review"]["params"]["prompt"] == f"prompt {tag}"
    assert record["holes"] == [{"node": "review", "path": "params.prompt", "value": f"prompt {tag}"}]
    return tag


def test_two_saves_without_force_one_wins_the_other_gets_file_exists(ctx, tmp_path):
    out, path, blocked = _race(ctx, tmp_path, force=False, pause="before")
    assert out["A"]["ok"], out
    assert not out["B"]["ok"] and out["B"]["errors"][0]["code"] == "FILE_EXISTS", out
    assert "force=true" in out["B"]["errors"][0]["message"]
    assert _consistent(*_pair(path)) == "A"
    assert blocked, "B 在锁上等过 A（两个都过了锁外的不存在检查，是锁内重查拦下的）"


def test_two_forced_saves_queue_up_and_leave_one_whole_pair(ctx, tmp_path):
    out, path, blocked = _race(ctx, tmp_path, force=True, pause="after")
    assert out["A"]["ok"] and out["B"]["ok"], out
    assert _consistent(*_pair(path)) == "B"
    assert blocked


@pytest.mark.fast_contract
def test_failed_single_write_rolls_back_and_releases_the_lock(tmp_path, monkeypatch):
    paths = (tmp_path / "x.json", tmp_path / "x.json.design.json")
    real, calls = os.replace, []

    def boom(src, dst):
        calls.append(dst)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(src, dst)
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        CLI._write_create_pair(paths, ({"a": 1}, {"b": 1}), False)
    assert not paths[0].exists() and not paths[1].exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == []          # 暂存与备份都清掉
    monkeypatch.setattr(os, "replace", real)
    fd = os.open(tmp_path, os.O_RDONLY)                               # 锁已放：别人能立刻拿到
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    CLI._write_create_pair(paths, ({"a": 2}, {"b": 2}), False)
    assert json.loads(paths[0].read_text()) == {"a": 2} and json.loads(paths[1].read_text()) == {"b": 2}

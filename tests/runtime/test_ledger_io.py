"""runtime/ledger_io.py：账本文件读写（flock、fsync、半行）。多进程并发、锁的确定性证明、OSError 包装。
测试只用 tmp_path，不碰 ~/.pulseloop。"""
import asyncio
import fcntl
import json
import os
import stat
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pulseloop.kernel import executors as X
from pulseloop.kernel import ledger as K
from pulseloop.runtime import ledger_io as L

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
SRC = str(ROOT / "src")
GO = {"backend": "opencode", "model": "opencode-go/deepseek-v4.1-flash"}
NOW = datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc)
CONFIG = ROOT / "tests/contracts/examples/executors_config.json"


def charge(at="2026-10-18T11:00:00Z", **kw):
    return {"schema": "pulseloop.ledger/1", "kind": "charge", "at": at, "subscription": "opencode-go", "executor": GO,
            "usage": {"cost": 0.25, "currency": "USD"}, "calls": 1, **kw}


def append(p, e, **kw):
    return asyncio.run(L.append(p, e, **kw))


def read(p, **kw):
    return asyncio.run(L.read_entries(p, **kw))


# ---------------------------------------------------------------- 基本读写

def test_default_path_is_the_agreed_location_and_tests_do_not_use_it(tmp_path):
    assert L.DEFAULT_PATH.parts[-3:] == (".pulseloop", "quota", "ledger.jsonl")
    p = tmp_path / "nested" / "dir" / "ledger.jsonl"
    append(p, charge())
    assert p.exists() and not str(p).startswith(str(L.DEFAULT_PATH.parent))


def test_append_then_read_roundtrip_one_canonical_line_each(tmp_path):
    p = tmp_path / "l.jsonl"
    es = [charge(at=f"2026-10-18T11:0{i}:00Z") for i in range(3)]
    for e in es:
        append(p, e)
    raw = p.read_bytes()
    assert raw.endswith(b"\n") and raw.count(b"\n") == 3
    assert raw.splitlines()[0] == K.line_of(es[0]).rstrip(b"\n")
    got = read(p)
    assert got.entries == es and got.problems == []


def test_file_is_private_and_directory_is_0700(tmp_path):
    p = tmp_path / "q" / "l.jsonl"
    append(p, charge())
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert stat.S_IMODE(p.parent.stat().st_mode) == 0o700


def test_directory_is_fsynced_only_when_the_file_is_created(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(L, "_fsync_dir", lambda d: calls.append(d))
    p = tmp_path / "l.jsonl"
    append(p, charge())
    append(p, charge())
    assert calls == [tmp_path]


def test_missing_file_is_empty_ledger(tmp_path):
    got = read(tmp_path / "nope.jsonl")
    assert got.entries == [] and got.problems == []


def test_invalid_entry_is_refused_and_writes_nothing(tmp_path):
    p = tmp_path / "l.jsonl"
    bad = charge()
    del bad["calls"]
    with pytest.raises(K.LedgerError, match="calls"):
        append(p, bad)
    assert not p.exists()
    append(p, charge())
    before = p.read_bytes()
    for worse in ({**charge(), "usage": {"cost": 1}}, {**charge(), "usage": {"cost": float("nan"), "currency": "USD"}}):
        with pytest.raises(K.LedgerError):
            append(p, worse)
    assert p.read_bytes() == before


def test_all_four_kinds_roundtrip(tmp_path):
    p = tmp_path / "l.jsonl"
    rows = [json.loads(l) for l in (ROOT / "tests/contracts/examples/ledger_entries.jsonl").read_text().splitlines()]
    for r in rows:
        append(p, r)
    assert read(p).entries == rows


def test_ledger_feeds_fold_and_select(tmp_path):
    p = tmp_path / "l.jsonl"
    cfg = json.loads(CONFIG.read_text())
    for i in range(1, 5):
        append(p, charge(at=(NOW - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"), usage={"cost": 3.0, "currency": "USD"}))
    sel = X.select([GO], cfg, X.fold(read(p).entries), NOW, {"read_only": False, "effort": None})
    assert sel["chosen"] is None and sel["skipped"][0]["detail"] == "opencode-go 5 小时窗口已用 $12.00 / $12"


def test_nan_line_in_file_is_reported_invalid_and_the_rest_still_schedules(tmp_path):
    p = tmp_path / "l.jsonl"
    cfg = json.loads(CONFIG.read_text())
    p.write_bytes(b'{"at":"2026-10-18T11:00:00Z","calls":1,"executor":{"backend":"opencode","model":"opencode-go/x"},'
                  b'"kind":"charge","schema":"pulseloop.ledger/1","subscription":"opencode-go","usage":{"cost":NaN,"currency":"USD"}}\n')
    for i in range(1, 5):
        append(p, charge(at=(NOW - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"), usage={"cost": 3.0, "currency": "USD"}))
    got = read(p)
    assert [(q["kind"], q["line"]) for q in got.problems] == [("invalid", 1)] and len(got.entries) == 4
    sel = X.select([GO], cfg, X.fold(got.entries), NOW, {"read_only": False, "effort": None})
    assert sel["chosen"] is None and sel["skipped"][0]["reason"] == "window_exhausted"


# ---------------------------------------------------------------- OSError 统一包成 LedgerError

def test_os_errors_become_ledger_error(tmp_path):
    d = tmp_path / "isdir.jsonl"
    d.mkdir()
    with pytest.raises(K.LedgerError):
        read(d)
    with pytest.raises(K.LedgerError):
        append(d, charge())
    f = tmp_path / "afile"
    f.write_text("x")
    with pytest.raises(K.LedgerError):
        append(f / "sub" / "l.jsonl", charge())          # 父路径是文件
    assert isinstance(K.LedgerError("x"), Exception) and issubclass(L.LedgerBusy, K.LedgerError)


@pytest.mark.skipif(os.geteuid() == 0, reason="root 不受权限位限制")
def test_permission_denied_becomes_ledger_error(tmp_path):
    p = tmp_path / "l.jsonl"
    append(p, charge())
    p.chmod(0)
    try:
        with pytest.raises(K.LedgerError):
            read(p)
        with pytest.raises(K.LedgerError):
            append(p, charge())
    finally:
        p.chmod(0o600)


# ---------------------------------------------------------------- 并发

CHILD = """
import asyncio, sys
sys.path.insert(0, {src!r})
from pulseloop.runtime import ledger_io as L
path, who, n, pad = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
async def main():
    for i in range(n):
        await L.append(path, {{"schema": "pulseloop.ledger/1", "kind": "charge", "at": "2026-10-18T11:00:00Z",
                              "subscription": "opencode-go",
                              "executor": {{"backend": "opencode", "model": "opencode-go/deepseek-v4.1-flash"}},
                              "usage": {{"cost": 0.01, "currency": "USD"}}, "calls": 1,
                              "run_id": who + ":" + str(i) + ":" + "x" * pad}})
asyncio.run(main())
"""


def test_concurrent_processes_append_without_losing_or_corrupting_lines(tmp_path):
    p = tmp_path / "l.jsonl"
    procs, n, pad = 8, 40, 9000
    script = tmp_path / "child.py"
    script.write_text(CHILD.format(src=SRC))
    kids = [subprocess.Popen([sys.executable, str(script), str(p), f"w{k}", str(n), str(pad)]) for k in range(procs)]
    assert [k.wait(timeout=120) for k in kids] == [0] * procs
    got = read(p)
    assert got.problems == [], got.problems[:3]
    ids = sorted(":".join(e["run_id"].split(":")[:2]) for e in got.entries)
    assert ids == sorted(f"w{k}:{i}" for k in range(procs) for i in range(n))
    assert all(e["run_id"].endswith("x" * pad) for e in got.entries)
    assert len(X.fold(got.entries).get("opencode-go").charges) == procs * n


def test_each_process_keeps_its_own_order(tmp_path):
    p = tmp_path / "l.jsonl"
    script = tmp_path / "child.py"
    script.write_text(CHILD.format(src=SRC))
    kids = [subprocess.Popen([sys.executable, str(script), str(p), f"w{k}", "30", "10"]) for k in range(4)]
    assert [k.wait(timeout=60) for k in kids] == [0] * 4
    seen: dict[str, int] = {}
    for e in read(p).entries:
        who, i, _ = e["run_id"].split(":")
        assert int(i) == seen.get(who, -1) + 1
        seen[who] = int(i)
    assert seen == {f"w{k}": 29 for k in range(4)}


# 写者在持锁写到一半时停住：用它确定性地证明读者和第二个写者被锁挡住。
SLOW_CHILD = textwrap.dedent("""
    import asyncio, sys, time
    from pathlib import Path
    sys.path.insert(0, {src!r})
    from pulseloop.runtime import ledger_io as L
    path, who, marker = sys.argv[1], sys.argv[2], Path(sys.argv[3])
    orig = L._write_all
    def slow(fd, data):
        half = len(data) // 2
        orig(fd, data[:half])      # 先写一半（没有换行）
        marker.touch()             # 通知主进程：现在文件里躺着半行
        time.sleep(0.6)
        orig(fd, data[half:])
    L._write_all = slow
    asyncio.run(L.append(path, {{"schema": "pulseloop.ledger/1", "kind": "charge", "at": "2026-10-18T11:00:00Z",
                                "subscription": "opencode-go",
                                "executor": {{"backend": "opencode", "model": "opencode-go/deepseek-v4.1-flash"}},
                                "usage": {{}}, "calls": 1, "run_id": who * 30}}))
""")


def test_lock_really_hides_a_half_written_line_from_readers_and_second_writer(tmp_path):
    """确定性：A 持锁写到一半停 0.6 秒；这时起读者和第二个写者 B。
    有锁：读者要等 A 写完，读到的是整行（problems 为空）；B 在 A 之后追加，最终两行都好、没有粘行。
    没有锁（审计员在去掉锁的副本上验证过）：读者读到 torn_tail，B 把新行接在半行后面，problems 非空。"""
    p = tmp_path / "l.jsonl"
    script = tmp_path / "slow_child.py"
    script.write_text(SLOW_CHILD.format(src=SRC))
    ma, mb = tmp_path / "a.marker", tmp_path / "b.marker"
    a = subprocess.Popen([sys.executable, str(script), str(p), "A", str(ma)])
    try:
        deadline = time.monotonic() + 20
        while not ma.exists():
            assert time.monotonic() < deadline and a.poll() is None, "A 没有写到一半"
            time.sleep(0.01)
        assert p.read_bytes() and not p.read_bytes().endswith(b"\n")        # 此刻文件里确实是半行
        b = subprocess.Popen([sys.executable, str(script), str(p), "B", str(mb)])
        during = read(p)                                                    # 读者：必须等到 A 写完
        assert during.problems == [], during.problems
        assert len(during.entries) >= 1 and during.entries[0]["run_id"] == "A" * 30
        assert a.wait(timeout=30) == 0 and b.wait(timeout=30) == 0
    finally:
        for k in (a,):
            if k.poll() is None:
                k.kill()
    final = read(p)
    assert final.problems == []
    assert sorted(e["run_id"] for e in final.entries) == ["A" * 30, "B" * 30]
    assert p.read_bytes().count(b"\n") == 2


def test_waiting_for_the_lock_does_not_block_the_event_loop(tmp_path):
    p = tmp_path / "l.jsonl"
    append(p, charge())

    async def main():
        fd = os.open(p, os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX)
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        tick = asyncio.create_task(ticker())
        waiter = asyncio.create_task(L.append(p, charge("2026-10-18T11:01:00Z"), timeout=5))
        await asyncio.sleep(0.3)
        assert not waiter.done() and ticks >= 10        # 在等锁，事件循环照常转
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        await asyncio.wait_for(waiter, 5)
        tick.cancel()

    asyncio.run(main())
    assert len(read(p).entries) == 2


def test_lock_wait_times_out_with_ledger_busy(tmp_path):
    p = tmp_path / "l.jsonl"
    append(p, charge())
    fd = os.open(p, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(L.LedgerBusy):
            append(p, charge(), timeout=0.1)
        with pytest.raises(L.LedgerBusy):
            read(p, timeout=0.1)
    finally:
        os.close(fd)
    append(p, charge())
    assert len(read(p).entries) == 2


def test_lock_is_per_call_not_held_between_calls(tmp_path):
    p = tmp_path / "l.jsonl"
    append(p, charge())
    read(p)
    fd = os.open(p, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)      # append/read 返回后锁已放
    finally:
        os.close(fd)


# ---------------------------------------------------------------- 半行与坏行

def test_torn_tail_is_skipped_reported_and_never_truncated(tmp_path):
    p = tmp_path / "l.jsonl"
    append(p, charge(at="2026-10-18T11:01:00Z"))
    with open(p, "ab") as f:
        f.write(b'{"schema":"pulseloop.ledger/1","kind":"char')       # 崩溃留下的半行
    before = p.read_bytes()
    got = read(p)
    assert len(got.entries) == 1
    assert [(q["kind"], q["line"]) for q in got.problems] == [("torn_tail", 2)]
    assert p.read_bytes() == before                                    # 读不改文件


def test_append_after_torn_tail_starts_a_new_line_and_keeps_old_bytes(tmp_path):
    p = tmp_path / "l.jsonl"
    append(p, charge(at="2026-10-18T11:01:00Z"))
    with open(p, "ab") as f:
        f.write(b'{"schema":"pulseloop.ledger/1","kind":"char')
    before = p.read_bytes()
    new = charge(at="2026-10-18T11:02:00Z")
    append(p, new)
    raw = p.read_bytes()
    assert raw == before + b"\n" + K.line_of(new)                      # 半行原样留着，新行另起
    got = read(p)
    assert [e["at"] for e in got.entries] == ["2026-10-18T11:01:00Z", "2026-10-18T11:02:00Z"]
    assert [(q["kind"], q["line"]) for q in got.problems] == [("bad_json", 2)]     # 遗留半行成了中间坏行，仍被报告
    append(p, charge(at="2026-10-18T11:03:00Z"))
    assert len(read(p).entries) == 3                                   # 之后一切正常，没有再粘行

"""2026-11-18 proc-wait（X 线）回归：子进程一退出就被发现（X1）。

X1 守的是 docs/audits/2026-11-18-proc-wait/fix-verify.md 里 X1 (c) 的语义清单；每条用例的 docstring 标它守哪一条。
计时断言一律给宽余量（机器上常有别的 pytest），精确的修前修后数字在 fix-verify 里。"""
import asyncio
import inspect
import os
import selectors
import signal
import statistics
import sys
import time

import pytest

from pulseloop.runtime import supervisor, workspace
from pulseloop.runtime.supervisor import run_process

pytestmark = pytest.mark.integration


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def py(code):
    return [sys.executable, "-c", code]


def entered_reclaim(monkeypatch):
    """记下每次进入整会话回收（_reclaim_session）的时刻：等待循环结束、进入回收的那一刻。"""
    stamps = []
    original = supervisor._reclaim_session

    async def spy(session):
        stamps.append(time.monotonic())
        return await original(session)
    monkeypatch.setattr(supervisor, "_reclaim_session", spy)
    return stamps


def test_x1_exit_detected_without_tick_latency(repo):
    """X1 (a)/(d) 延迟回归：同一事件循环里交替量"经 run_process 的 workspace.git"与"直接 create_subprocess_exec +
    communicate()"的同一条 git，中位数之差必须远小于一拍（WAIT_TICK 的四分之一）。等待改回固定 sleep(WAIT_TICK)
    时平均多等半拍（约 10ms），这条会红。"""
    argv = ["git", "-C", str(repo), "rev-parse", "HEAD"]

    async def measure():
        via, direct = [], []
        for _ in range(40):
            t = time.perf_counter()
            await workspace.git(repo, "rev-parse", "HEAD")
            via.append(time.perf_counter() - t)
            t = time.perf_counter()
            proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE, env=workspace.git_env())
            await proc.communicate()
            direct.append(time.perf_counter() - t)
        return statistics.median(via), statistics.median(direct)
    via, direct = asyncio.run(measure())
    assert via - direct < supervisor.WAIT_TICK / 4, (via, direct)


@pytest.mark.parametrize("reap_on_exit", [True, False])
def test_x1_main_exit_not_held_by_descendant_pipes(tmp_path, monkeypatch, reap_on_exit):
    """X1 (c)"主进程退出而后代还拿着管道"：主进程 0.1 秒后退出，孙进程拿着 stdout/stderr 睡 1 秒再写 late。
    等待循环在主进程退出时就结束：True 时进整会话回收、孙进程被 TERM 收掉，看不到 late；False（git 轻路径）时
    先等管道 EOF（≤2 秒），孙进程自己写完 late 退出，不做会话回收，也不因 timeout=0.8 被判超时。
    把等待换成 await proc.wait() 或 wait_for(proc.wait(), 期限)（都要等到管道全断）时 True 例会看到 late、会话回收
    晚于孙进程自己退出。False 例钉住轻路径：等待中已过的 timeout 不改判、不做会话回收。两例的结果与修前相同。"""
    marker = tmp_path / "grandchild.pid"
    code = f'''import os,pathlib,sys,time
if os.fork() == 0:
    pathlib.Path({str(marker)!r}).write_text(str(os.getpid()))
    time.sleep(1)
    print("late", flush=True)
    os._exit(0)
while not pathlib.Path({str(marker)!r}).exists(): time.sleep(.01)
print("main", flush=True)
time.sleep(.1)
'''
    stamps = entered_reclaim(monkeypatch)
    try:
        result = asyncio.run(run_process(py(code), timeout=None if reap_on_exit else .8, reap_on_exit=reap_on_exit))
        grandchild = int(marker.read_text())
        assert result.exit_code == 0
        assert not result.timed_out and not result.idle_timed_out and not result.killed
        if reap_on_exit:
            assert result.stdout == "main\n"
            assert len(stamps) == 1
            assert not alive(grandchild)
        else:
            assert result.stdout == "main\nlate\n"
            assert stamps == []
    finally:
        if marker.exists() and alive(int(marker.read_text())):
            os.kill(int(marker.read_text()), signal.SIGKILL)


def test_x1_instant_exits_are_never_missed():
    """X1 (c)"退出通知在开始等之前就已经到了"：连起 300 个 true（git 轻路径与默认路径都有），没有一个挂住，
    退出码全是 0。"""
    async def many():
        codes = []
        for i in range(300):
            result = await asyncio.wait_for(run_process(["true"], reap_on_exit=i % 10 == 0), 10)
            codes.append(result.exit_code)
        return codes
    assert asyncio.run(many()) == [0] * 300


def test_x1_timeout_fires_on_the_tick(monkeypatch):
    """X1 (c)"超时"：now - started >= timeout 时置 timed_out 并进入回收；触发时刻不晚于期限后一拍（另加调度余量）。"""
    stamps = entered_reclaim(monkeypatch)
    started = time.monotonic()
    result = asyncio.run(run_process(["sleep", "30"], timeout=.3))
    assert result.timed_out and not result.idle_timed_out
    overshoot = stamps[0] - started - .3
    assert 0 <= overshoot < supervisor.WAIT_TICK + .2, overshoot


def test_x1_idle_deadline_follows_last_activity(monkeypatch):
    """X1 (c)"空闲超时"：期限按最后一次有效输出重算。0.2 秒时有一行输出，idle_timeout=0.3：不会在启动后 0.3 秒触发，
    而在那行之后 0.3 秒触发（不晚于再加一拍与调度余量）。"""
    stamps = entered_reclaim(monkeypatch)
    seen = []
    code = 'import time; time.sleep(.2); print("tick", flush=True); time.sleep(30)'
    result = asyncio.run(run_process(py(code), timeout=20, idle_timeout=.3,
                                     on_line=lambda stream, line: seen.append(time.monotonic())))
    assert result.idle_timed_out and not result.timed_out
    assert result.stdout == "tick\n"
    after_output = stamps[0] - seen[0]
    assert .3 <= after_output < .3 + supervisor.WAIT_TICK + .2, after_output


def test_x1_callback_failure_reclaims_without_waiting_for_exit(monkeypatch):
    """X1 (c)"回调失败"：joined 带异常结束时不等子进程退出，即刻进入回收并把异常抛出去。守的是"joined 在
    asyncio.wait 的等待集合里（即刻醒来）"，不是靠下一拍 WAIT_TICK 醒来、在循环头部 joined.result() 才处理：
    同一用例里连起 7 次"on_line 第一行就抛、子进程睡 30 秒"，每次记"抛出 → 进入 _reclaim_session"，
    中位数必须小于 WAIT_TICK/4（靠下一拍时平均约半拍，约 10ms）。每次都抛出同一个异常、会话被回收。"""
    stamps = entered_reclaim(monkeypatch)
    raised, pids = [], []

    def line(stream, text):
        raised.append(time.monotonic())
        pids.append(int(text))
        raise RuntimeError("回调失败")
    code = 'import os,time; print(os.getpid(), flush=True); time.sleep(30)'

    async def many():
        for _ in range(7):
            with pytest.raises(RuntimeError, match="回调失败"):
                await run_process(py(code), on_line=line)
    asyncio.run(many())
    assert len(stamps) == len(raised) == len(pids) == 7
    delays = [entered - thrown for entered, thrown in zip(stamps, raised)]
    assert all(0 <= delay < supervisor.WAIT_TICK + .2 for delay in delays), delays
    assert statistics.median(delays) < supervisor.WAIT_TICK / 4, delays
    assert not any(alive(pid) for pid in pids)


class CountingSelector(selectors.DefaultSelector):
    """wakeups 记每次"真睡下去又醒来"（timeout 不为 0）的 select；timeout=0 的那次只是把已就绪的回调跑完，不算醒来，
    但忙等时全是这种，所以另记 spins（所有 select）。"""
    def __init__(self):
        super().__init__()
        self.wakeups, self.spins = [], 0

    def select(self, timeout=None):
        events = super().select(timeout)
        self.spins += 1
        if timeout is None or timeout > 0:
            self.wakeups.append(time.monotonic())
        return events


def test_x1_eof_before_exit_keeps_waiting_without_busy_loop():
    """X1 (c)"joined 正常结束不代表进程退出" 与 X1 (b) 醒来次数：子进程先关 stdout/stderr（管道 EOF），再睡 0.6 秒、
    以 3 退出。照样等到它退出拿到退出码；EOF 之后不忙等：每秒醒来不超过 1/WAIT_TICK 次（再加头 100ms 的 40 次与余量），
    连同 timeout=0 的 select 在内每拍不超过 3 次（一拍正常是两次：计时器到点一次、协程接着跑一次）。"""
    selector = CountingSelector()
    code = 'import os,time; os.close(1); os.close(2); time.sleep(.6); os._exit(3)'
    result = asyncio.run(run_process(py(code), reap_on_exit=False),
                         loop_factory=lambda: asyncio.SelectorEventLoop(selector))
    assert result.exit_code == 3
    assert not result.timed_out and not result.killed
    assert result.seconds >= .6
    assert len(selector.wakeups) <= result.seconds / supervisor.WAIT_TICK + 40 + 10, len(selector.wakeups)
    assert selector.spins <= 3 * result.seconds / supervisor.WAIT_TICK + 100, selector.spins


def test_x1_quiet_process_wakeups_bounded():
    """X1 (b)：静默跑 1 秒的子进程，事件循环醒来次数不超过每秒 1/WAIT_TICK（=50）次，头 100ms 额外不超过 40 次。"""
    selector = CountingSelector()
    started = time.monotonic()
    result = asyncio.run(run_process(["sleep", "1"], timeout=None),
                         loop_factory=lambda: asyncio.SelectorEventLoop(selector))
    assert result.exit_code == 0
    during = [t for t in selector.wakeups if started <= t <= started + result.seconds]
    assert len(during) <= result.seconds / supervisor.WAIT_TICK + 40, len(during)


def test_x1_signature_and_result_fields_unchanged():
    """X1 (c)：函数签名与 ProcResult 的字段不变。"""
    assert str(inspect.signature(run_process)) == (
        "(argv, cwd=None, stdin_json=None, env=None, timeout=120, idle_timeout=None, on_line=None, *, "
        "node_dir=None, node=None, attempt=None, round=None, stdin_text=None, stdout_errors='replace', "
        "reap_on_exit=True) -> 'ProcResult'")
    assert list(supervisor.ProcResult.__dataclass_fields__) == [
        "exit_code", "stdout", "stderr", "timed_out", "idle_timed_out", "seconds", "killed"]
    assert supervisor.WAIT_TICK == .02


def count_git(monkeypatch):
    calls = []
    original = workspace._run_git

    async def spy(argv, env, **kwargs):
        calls.append(argv[3])
        return await original(argv, env, **kwargs)
    monkeypatch.setattr(workspace, "_run_git", spy)
    return calls


def test_x2_tree_hash_without_caches_skips_base_listing(repo, monkeypatch):
    """X2 (a)：没有任何缓存文件时一次 tree_hash 起 4 条 git（read-tree、add、ls-files、write-tree），不再列基线树；
    有未跟踪缓存时照旧列基线树并摘掉缓存（ls-tree、rm），结果不含缓存。"""
    calls = count_git(monkeypatch)
    (repo / "base.txt").write_text("changed\n")
    clean = asyncio.run(workspace.tree_hash(repo))
    assert calls == ["read-tree", "add", "ls-files", "write-tree"]
    calls.clear()
    (repo / "pkg" / "__pycache__").mkdir(parents=True)
    (repo / "pkg" / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"x")
    assert asyncio.run(workspace.tree_hash(repo)) == clean
    assert calls == ["read-tree", "add", "ls-files", "ls-tree", "--literal-pathspecs", "write-tree"]


def test_x3_reclaim_grace_production_value():
    """X3 (d)：回收宽限的生产值是 5 秒（docs/architecture/layers/runtime.md "TERM 后最多等 5 秒"）。"""
    assert supervisor.RECLAIM_GRACE == 5


def test_x3_reclaim_reads_grace_constant(tmp_path, monkeypatch):
    """X3 (d)：_reclaim_session 每次调用现读 RECLAIM_GRACE。改成 0.3 秒时，忽略 SIGTERM 的子进程在 0.3 秒之后、
    2 秒之内被 SIGKILL 回收。"""
    monkeypatch.setattr(supervisor, "RECLAIM_GRACE", .3)
    spans = []
    original = supervisor._reclaim_session

    async def timed(session):
        started = time.monotonic()
        try:
            return await original(session)
        finally:
            spans.append(time.monotonic() - started)
    monkeypatch.setattr(supervisor, "_reclaim_session", timed)
    code = 'import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(os.getpid(), flush=True); time.sleep(60)'
    result = asyncio.run(run_process(py(code), timeout=.3))
    assert result.timed_out
    assert not alive(int(result.stdout))
    assert .3 <= spans[0] < 2, spans


@pytest.mark.parametrize("raw", [
    "[]",
    "{}",
    '{"pid": 999999, "pgid": 999999}',
    '{"pid": 999999, "pgid": 999999, "started_at": 123}',
    '{"pid": 999999, "pgid": 999999, "started_at": "2026-12-18T12:00:00"}',
    "{bad json",
])
def test_reclaim_uniformly_rejects_malformed_process_json_with_value_error(tmp_path, raw):
    (tmp_path / "process.json").write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError):
        asyncio.run(supervisor.reclaim(tmp_path))


@pytest.mark.parametrize("reap_on_exit", [True, False])
def test_callback_timeout_error_propagates_verbatim(reap_on_exit):
    async def on_line(stream, text):
        await asyncio.sleep(0.05)
        raise TimeoutError("callback timeout boom")

    with pytest.raises(TimeoutError, match="callback timeout boom"):
        asyncio.run(run_process(py('print("hello", flush=True)'), on_line=on_line, reap_on_exit=reap_on_exit))

"""commandcode 的 quota_status：pty 起交互式 CLI，开 /usage 本地浮层读额度（2026-10-19 usage-probe）。
假可执行 tests/runtime/fake_cc_usage.py 按实测的屏幕原文输出（带 ANSI 与 Loading 阶段）；每个用例断言
发给子进程的输入恰好是 "/usage"、回车、Esc、Ctrl+C、Ctrl+C，别的一个字节都不发。
全部离线，不做真实调用；真实核对（隔离目录、两次）的证据在 /private/tmp/usage-probe-evidence/。"""
import asyncio
import json
import os
import stat
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from datetime import datetime, timezone

import pytest

from pulseloop.runtime.backends import commandcode as cc
from pulseloop.runtime import usage_probe as up
from pulseloop.runtime.backends.commandcode import CommandCodeBackend

pytestmark = pytest.mark.integration

FAKE = os.path.join(os.path.dirname(__file__), "fake_cc_usage.py")
ONLY_ALLOWED_INPUT = (b"/usage" + b"\r" + b"\x1b" + b"\x03" + b"\x03").hex()


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """假 command-code（shebang 换成当前解释器）+ 隔离 HOME（带登录标记）+ 收紧的探测节奏。
    返回 (record 读取函数, 隔离家目录)；fake 的行为开关是隔离 HOME 里的 fake-mode / fake-version 文件。"""
    home = tmp_path / "cc-home"
    (home / ".commandcode").mkdir(parents=True)
    (home / ".commandcode" / "auth.json").write_text("{}")   # 登录标记（内容是假的，没人读它）
    fake = tmp_path / "fake-command-code"
    fake.write_text(f"#!{sys.executable}\n" + open(FAKE).read().split("\n", 1)[1])
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", str(fake))
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(home))
    monkeypatch.delenv("COMMAND_CODE_API_KEY", raising=False)
    for name, value in {"BOOT_IDLE": 0.15, "BOOT_MIN": 0.05, "BOOT_CAP": 3.0, "TYPE_GAP": 0.15,
                        "EXIT_GAP": 0.05, "EXIT_WAIT": 1.0, "PROBE_TIMEOUT": 8.0, "ECHO_WAIT": 1.0,
                        "USAGE_APPEAR": 1.0, "FRAME_QUIET": 0.1}.items():
        monkeypatch.setattr(cc, name, value)

    def record():
        path = home / "record.json"
        return json.loads(path.read_text()) if path.exists() else None
    return record, home


def probe(**extra_env):
    return asyncio.run(CommandCodeBackend().quota_status({"HOME": os.environ.get("HOME", "/nonexistent"), **extra_env}))


def mode(rig, name):
    (rig[1] / "fake-mode").write_text(name)


def test_normal_probe_parses_and_sends_only_the_allowed_keystrokes(rig, tmp_path):
    record, home = rig
    out = probe()
    assert out["ok"] is True and out["version"] == "1.84.0" and out["plan"] == "GOAT Plan" and out["active"] is True
    assert out["credits_used_pct"] == 0.0 and out["requests_this_period"] == 56 and out["days_to_renew"] == 28
    assert [(w["window"], w["used_pct"]) for w in out["windows"]] == [("5h", 12.0), ("7d", 40.0)]
    assert out["windows"][0]["resets_at"] is None
    reset = datetime.fromisoformat(out["windows"][1]["resets_at"].replace("Z", "+00:00"))
    delta = (reset - datetime.now(timezone.utc)).total_seconds()
    assert 6 * 86400 + 4 * 3600 - 120 < delta <= 6 * 86400 + 4 * 3600 + 120   # 6d 4h 换算成 UTC，向上取整到分钟
    assert reset.second == 0 and "tester" not in json.dumps(out)             # 用户名不存、不回显
    call = record()
    assert call["argv"] == ["--no-auto-update", "--skip-onboarding", "--no-skills", "-t"]
    assert call["home"] == str(home) and call["term"] == "xterm-256color"
    assert call["skip_updates"] == "1" and call["track"] == "1"
    assert call["stdin_hex"] == ONLY_ALLOWED_INPUT          # 只发了 /usage、回车、Esc、Ctrl+C、Ctrl+C
    assert call["cwd"] == str(home / "probe-cwd") and os.listdir(call["cwd"]) == []   # 固定空目录，用完仍是空的


def test_daily_window_is_mapped(rig, monkeypatch):
    mode(rig, "daily")
    out = probe()
    assert out["ok"] is True and out["credits_used_pct"] == 3.5 and out["days_to_renew"] == 9
    assert [w["window"] for w in out["windows"]] == ["5h", "1d", "7d"]
    assert out["windows"][1]["resets_at"] is not None


def test_loading_forever_times_out_and_kills_the_process(rig, monkeypatch):
    monkeypatch.setattr(cc, "PROBE_TIMEOUT", 3.0)
    mode(rig, "loading")
    out = probe()
    assert out["ok"] is False and out["plan"] is None and out["windows"] == []
    assert "没有出全" in out["message"] and out["version"] == "1.84.0"
    # 超时也守发送纪律：/usage、回车、Esc、Ctrl+C、Ctrl+C，别的一个字节都没有（假 CLI 被杀前已落盘）
    assert rig[0]()["stdin_hex"] == ONLY_ALLOWED_INPUT


def test_garbled_overlay_is_a_strict_parse_failure(rig, monkeypatch):
    mode(rig, "garbled")
    out = probe()
    assert out["ok"] is False
    assert out["message"].startswith("解析不了 /usage 输出（command-code 1.84.0）")
    assert rig[0]()["stdin_hex"] == ONLY_ALLOWED_INPUT


def test_logged_out_cli_shows_no_overlay_and_is_killed_at_once(rig, monkeypatch):
    mode(rig, "logged-out")
    t0 = time.monotonic()
    out = probe()
    # 回车后 USAGE_APPEAR 秒内没有 USAGE：立刻 SIGKILL，不再发 Esc/Ctrl+C（不走优雅退出），也不等满总时限
    assert out["ok"] is False and "没有出现 USAGE" in out["message"]
    assert time.monotonic() - t0 < 6
    assert rig[0]()["stdin_hex"] == (b"/usage" + b"\r").hex()


def test_no_usage_after_enter_kills_the_group(rig):
    mode(rig, "no-usage")
    out = probe()
    assert out["ok"] is False and "没有出现 USAGE" in out["message"]
    assert rig[0]()["stdin_hex"] == (b"/usage" + b"\r").hex()


@pytest.mark.parametrize("boot", ["boot-login", "boot-trust", "boot-update"])
def test_blocking_boot_screen_gets_no_byte_at_all(rig, boot):
    mode(rig, boot)
    out = probe()
    assert out["ok"] is False and "没有发送任何输入" in out["message"]
    assert rig[0]()["stdin_hex"] == ""          # 一个字节都没发
    assert "Please" not in out["message"] and "trust the files" not in out["message"]   # 不带屏幕原文


def test_no_echo_means_no_enter(rig):
    mode(rig, "no-echo")
    out = probe()
    assert out["ok"] is False and "没有发送回车" in out["message"]
    assert rig[0]()["stdin_hex"] == b"/usage".hex()      # 只打了 /usage，回车没发


@pytest.mark.parametrize("late", ["late-trust", "late-login", "late-update"])
def test_prompt_after_echo_gets_no_enter(rig, late):
    # R6（2026-10-29 审计）：回显之后才冒出的信任/登录/升级提示，此时的回车就是确认；回车前复核，发现就整组杀掉
    mode(rig, late)
    out = probe()
    assert out["ok"] is False and "没有发送回车" in out["message"]
    assert rig[0]()["stdin_hex"] == b"/usage".hex()
    assert not (rig[1] / "confirmed").exists(), "提示不能先被确认再报失败"
    assert "Press Enter" not in out["message"]            # 不带屏幕原文


def test_singular_overlay_completes_end_to_end(rig):
    # R7：门闩与解析共用单复数规则；完整的单数浮层要走完整条 quota_status，不能等到总时限再报"没出全"
    mode(rig, "singular")
    t0 = time.monotonic()
    out = probe()
    assert out["ok"] is True, out["message"]
    assert (out["requests_this_period"], out["days_to_renew"]) == (1, 1)
    assert rig[0]()["stdin_hex"] == ONLY_ALLOWED_INPUT
    assert time.monotonic() - t0 < cc.PROBE_TIMEOUT


@pytest.mark.parametrize("line,complete", [
    ("1 request this month · 1 day to renew", True),
    ("56 requests this month · 28 days to renew", True),
    ("1,234 requests this month · 2 days to renew", False),   # 解析会拒的写法，门闩也不放行
])
def test_overlay_gate_and_parser_agree_on_the_request_line(line, complete):
    frame = f"USAGE  P · active\n░ 0% used\n{line}\nUsage limits\n5-hour ░ 1%\nFull breakdown at x\n"
    assert cc._overlay_complete(frame) is complete
    if complete:
        assert cc._parse_usage_screen(frame, "1.84.0")["ok"] is True
    else:
        with pytest.raises(cc.UsageParseError):
            cc._parse_usage_screen(frame, "1.84.0")


def test_truncated_frame_is_not_parsed_partially(rig, monkeypatch):
    monkeypatch.setattr(cc, "PROBE_TIMEOUT", 3.0)
    mode(rig, "partial")                    # 只画出 5-hour 行，没有 Weekly 与收尾行
    out = probe()
    assert out["ok"] is False and out["windows"] == [] and "没有出全" in out["message"]
    assert rig[0]()["stdin_hex"] == ONLY_ALLOWED_INPUT


def test_probe_cwd_is_fixed_and_leftovers_are_cleared(rig):
    record, home = rig
    cwd = home / "probe-cwd"
    (cwd / "old" / "deep").mkdir(parents=True)
    (cwd / "stray.txt").write_text("x")
    assert probe()["ok"] is True
    assert record()["cwd"] == str(cwd) and os.listdir(cwd) == []
    assert probe()["ok"] is True and record()["cwd"] == str(cwd)      # 第二次还是同一个目录
    assert [p.name for p in home.iterdir() if p.name.startswith("pulseloop-usage")] == []


def test_probe_cwd_symlink_is_refused(rig, tmp_path):
    record, home = rig
    (tmp_path / "elsewhere").mkdir()
    (home / "probe-cwd").symlink_to(tmp_path / "elsewhere")
    out = probe()
    assert out["ok"] is False and "不可用" in out["message"] and record() is None


def test_model_key_is_not_passed_to_the_probe(rig):
    out = probe(DEEPSEEK_API_KEY="sk-test-not-real")
    assert out["ok"] is True and rig[0]()["deepseek_key"] is None


def test_unverified_version_is_refused_before_any_interactive_spawn(rig, monkeypatch, tmp_path):
    (rig[1] / "fake-version").write_text("9.9.9")
    out = probe()
    assert out["ok"] is False and "9.9.9 未核验" in out["message"]
    assert rig[0]() is None        # 版本预检不认证，根本没起交互进程


def test_not_logged_in_short_circuits_without_spawning(rig, tmp_path):
    record, home = rig
    (home / ".commandcode" / "auth.json").unlink()
    out = probe()
    assert out["ok"] is False and "command-code login" in out["message"]
    assert record() is None


def test_missing_binary_is_reported_not_raised(rig, monkeypatch):
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", str(rig[1] / "no-such-binary"))
    out = probe()
    assert out["ok"] is False and "PULSELOOP_COMMANDCODE" in out["message"]


# ---------------------------------------------------------------- 解析器（纯函数，严格）

PARSE = cc._parse_usage_screen


def parse(text):
    return PARSE(text, "1.84.0")


def test_parse_takes_the_last_usage_frame():
    text = "USAGE\n  Loading…\nUSAGE  GOAT Plan · active\n░░ 0% used\n56 requests this month · 28 days to renew\n5-hour  ░░ 1%\n"
    assert parse(text)["ok"] is True


@pytest.mark.parametrize("text", [
    "USAGE  GOAT Plan · active\n░░ 0% used\n56 requests this month · 28 days to renew\nUsage limits\n",  # 没有窗口行
    "USAGE  GOAT Plan · active\n56 requests this month · 28 days to renew\n5-hour  ░░ 1%\n",             # 缺 credits 行
    "USAGE  GOAT Plan · active\n░░ 0% used\n5-hour  ░░ 1%\n",                                           # 缺请求数行
    "USAGE  GOAT Plan · active\n░░ 0% used\n56 requests this month · 28 days to renew\nMonthly ░░ 1%\n",  # 未知窗口名
    "USAGE  GOAT Plan · active\n░░ 0% used\n56 requests this month · 28 days to renew\n5-hour ░░ 1% · resets in soon\n",
    "USAGE  GOAT Plan\n░░ 0% used\n56 requests this month · 28 days to renew\n5-hour  ░░ 1%\n",           # 套餐行没状态
    "no overlay at all",
])
def test_parse_refuses_what_it_does_not_recognize(text):
    with pytest.raises(cc.UsageParseError):
        parse(text)


DUP = "USAGE  GOAT Plan · active\n░░ 0% used\n56 requests this month · 28 days to renew\n5-hour  ░░ 1%\n5-hour  ░░ 90%\n"


def test_parse_refuses_duplicate_window_names():
    with pytest.raises(cc.UsageParseError, match="重复"):
        parse(DUP)


@pytest.mark.parametrize("reqs", ["1,234 requests this month", "12.5 requests this month", "1.234,5 requests this month"])
def test_parse_refuses_thousands_separator_and_odd_numbers(reqs):
    text = f"USAGE  GOAT Plan · active\n░░ 0% used\n{reqs} · 28 days to renew\n5-hour  ░░ 1%\n"
    assert parse(text.replace(reqs.split(" ")[0], "1234"))["requests_this_period"] == 1234   # 对照：正常的 1234 是认得的
    with pytest.raises(cc.UsageParseError):
        parse(text)


def test_parse_accepts_singular_request():
    out = parse("USAGE  Solo · active\n░░ 0% used\n1 request this month · 1 day to renew\n5-hour  ░░ 1%\n")
    assert out["requests_this_period"] == 1 and out["days_to_renew"] == 1


def test_parse_errors_name_the_line_but_never_echo_the_screen():
    text = "USAGE  GOAT Plan · active\n░░ 0% used\n56 requests this month · 28 days to renew\nalice@example.com 5-hour 7%\n"
    with pytest.raises(cc.UsageParseError) as e:
        parse(text)
    assert "第 4 行" in str(e.value) and "alice" not in str(e.value)


def test_parse_fractional_and_inactive():
    out = parse("USAGE  Solo · trial\n░░ 12.5% used\n7 requests this month · 1 day to renew\nDaily ░░ 99%\n")
    assert out["credits_used_pct"] == 12.5 and out["active"] is False and out["days_to_renew"] == 1
    assert out["windows"] == [{"window": "1d", "used_pct": 99.0, "resets_at": None}]


# ---------------------------------------------------------------- PtySession：回收整个进程树、send 不阻塞

CHILD = """
import subprocess, sys, time
a = subprocess.Popen(["sleep", "301"])                            # 同组后代
b = subprocess.Popen(["sleep", "302"], start_new_session=True)    # setsid 逃出会话的后代
open(sys.argv[1], "w").write(f"{a.pid} {b.pid}")
print("DESCENDANTS_READY", flush=True)
time.sleep(float(sys.argv[2]))
"""


def _alive(pid: int) -> bool:
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


def _gone(pids, wait=3.0) -> bool:
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if not any(_alive(p) for p in pids):
            return True
        time.sleep(0.05)
    return False


async def _wait_for_descendants_ready(session, timeout=10):
    def marked():
        return "DESCENDANTS_READY" in session.text_since(0).splitlines()

    stopped = await session.wait_until(lambda: marked() or session.eof or session._proc.returncode is not None, timeout)
    session.pump_now()
    if not marked() and session.eof and session._proc.returncode is None:
        # EOF 可能先于子进程状态的回调。短暂等退出码，给失败断言保留诊断。
        with suppress(TimeoutError):
            await asyncio.wait_for(session._proc.wait(), timeout=1)
    reason = "提前结束" if stopped else "超时"
    assert marked(), f"PTY 子进程未报告两个后代就绪（{reason}，exit={session._proc.returncode}，eof={session.eof}）"


@pytest.mark.parametrize("child, timeout, reason", [
    ("raise SystemExit(23)", 10, "exit=23"),
    ("import threading; threading.Event().wait()", 0.2, "超时.*exit=None"),
], ids=["early-exit", "silent-child"])
def test_pty_descendants_readiness_reports_failure(child, timeout, reason, tmp_path):
    async def go():
        async with up.PtySession([sys.executable, "-c", child], cwd=str(tmp_path), env=dict(os.environ)) as session:
            with pytest.raises(AssertionError, match=reason):
                await asyncio.wait_for(_wait_for_descendants_ready(session, timeout), timeout=3)

    asyncio.run(go())


@pytest.mark.parametrize("leader_exits_first", [True, False], ids=["leader-exits-first", "leader-still-alive"])
def test_pty_session_reclaims_every_descendant(tmp_path, leader_exits_first):
    script, pidfile = tmp_path / "child.py", tmp_path / "pids"
    script.write_text(CHILD)
    pids = []

    async def go():
        leader_lives = 1 if leader_exits_first else 60
        async with up.PtySession([sys.executable, str(script), str(pidfile), str(leader_lives)],
                                 cwd=str(tmp_path), env=dict(os.environ)) as s:
            await _wait_for_descendants_ready(s)
            pids.extend(int(x) for x in pidfile.read_text().split())
            if leader_exits_first:
                assert await asyncio.wait_for(s._proc.wait(), timeout=10) == 0
            assert all(_alive(p) for p in pids)
            assert (s._proc.returncode is not None) == leader_exits_first
    try:
        asyncio.run(go())
        assert len(pids) == 2 and _gone(pids), "同组后代和 setsid 后代都应被回收"
    finally:
        for p in pids:
            if _alive(p):
                os.kill(p, 9)


STUBBORN = ('import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); '
            'signal.signal(signal.SIGTERM, signal.SIG_IGN); print("READY", flush=True); time.sleep(60)')


@pytest.mark.parametrize("extra_cancels", [0, 1, 3])
def test_pty_session_cleanup_survives_repeated_cancel(tmp_path, extra_cancels):
    # R4（2026-10-29 审计）：主端已关、清理还在 await 进程表扫描时再取消，kill/sweep/wait 照样跑完；
    # 取消照常传播，不留没人等的清理任务。子进程忽略 SIGHUP 与 SIGTERM，只能靠监管的 SIGKILL 收掉。
    owned = []

    async def go():
        box, ready = {}, asyncio.Event()

        async def worker():
            async with up.PtySession([sys.executable, "-c", STUBBORN], cwd=str(tmp_path), env=dict(os.environ)) as s:
                box["s"] = s
                owned.append(s._proc.pid)
                assert await s.wait_until(lambda: "READY" in s.text_since(0), 10)
                ready.set()
                await asyncio.Event().wait()
        task = asyncio.create_task(worker())
        await asyncio.wait_for(ready.wait(), 15)
        s = box["s"]
        task.cancel()
        for _ in range(extra_cancels):
            while s._master is not None and not task.done():   # 真实状态点：PTY 已关，清理进行中
                await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await task
        leftover = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        return task.cancelled(), s._proc.returncode, leftover
    try:
        cancelled, returncode, leftover = asyncio.run(go())
        assert cancelled and leftover == []
        assert returncode is not None and _gone(owned), "重复取消后进程组仍活着"
    finally:
        for pid in owned:   # 只收本用例自己起的那个进程组
            if _alive(pid):
                os.killpg(pid, 9)


def test_pty_session_send_is_async_and_bounded(tmp_path, monkeypatch):
    import inspect
    assert inspect.iscoroutinefunction(up.PtySession.send)
    monkeypatch.setattr(up, "SEND_RETRIES", 5)
    real_write, calls = os.write, []

    async def go():
        async with up.PtySession(["sleep", "30"], cwd=str(tmp_path), env=dict(os.environ)) as s:
            def full(fd, data):               # 模拟 pty 写满：主端永远 EAGAIN
                if fd == s._master:
                    calls.append(fd)
                    raise BlockingIOError()
                return real_write(fd, data)
            monkeypatch.setattr(os, "write", full)
            try:
                with pytest.raises(up.ProbeError):
                    await s.send(b"/usage")        # 有限次让出事件循环重试，然后报失败，不死等也不阻塞
            finally:
                monkeypatch.setattr(os, "write", real_write)
    asyncio.run(go())
    assert len(calls) == 5


def test_l9_concurrent_probes_hold_lock_through_cleanup(rig, monkeypatch):
    """L9（C-S3）：不同 backend 实例共用目录，开始/收尾清理都不得碰另一个探测。"""
    active = 0
    peak = 0
    calls = 0
    original = cc._clear_dir
    cleaned = []

    def clear(path):
        assert active == 0
        cleaned.append(path)
        original(path)

    async def screen(binary, cwd, env):
        nonlocal active, peak, calls
        active += 1
        calls += 1
        peak = max(peak, active)
        from pathlib import Path
        marker = Path(cwd) / 'live'
        marker.write_text('in use')
        try:
            await asyncio.sleep(.03)
            assert marker.read_text() == 'in use'
            if calls == 1:
                raise cc.UsageParseError('first probe fails')
            return 'screen'
        finally:
            active -= 1

    async def version(binary, env):
        return '1.84.0'  # 此回归只核目录互斥，不依赖两个版本子进程的返回顺序

    monkeypatch.setattr(cc, '_clear_dir', clear)
    monkeypatch.setattr(cc, '_check_version', version)
    monkeypatch.setattr(cc, '_usage_screen', screen)
    monkeypatch.setattr(cc, '_parse_usage_screen', lambda screen, version: {'ok': True})

    async def scenario():
        return await asyncio.gather(*(CommandCodeBackend().quota_status({'HOME': os.environ['HOME']}) for _ in range(2)))

    outputs = asyncio.run(scenario())
    assert [o['ok'] for o in outputs] == [False, True]
    assert peak == 1 and calls == 2 and len(cleaned) == 4
    assert os.listdir(rig[1] / 'probe-cwd') == []
    # 新事件循环仍可探测，锁不留在已关闭的 loop 上。
    assert all(o['ok'] for o in asyncio.run(scenario()))


@contextmanager
def _contended_probe_hooks(root, current_role):
    from pathlib import Path
    from unittest.mock import patch

    root = Path(root)

    async def version(*args):
        role = current_role()
        (root / f'{role}.ready').touch()
        return '1.84.0'

    async def screen(binary, cwd, env):
        role = current_role()
        (root / f'{role}.entered').touch()
        marker = Path(cwd) / 'active'
        if role == 'first':
            marker.touch()
            deadline = time.monotonic() + 10
            while not (root / 'release').exists() and time.monotonic() < deadline:
                await asyncio.sleep(.01)
            assert (root / 'release').exists() and marker.exists()
        else:
            assert not marker.exists()
        return 'screen'

    with patch.object(cc, '_check_version', version), patch.object(cc, '_usage_screen', screen), patch.object(
            cc, '_parse_usage_screen', return_value={'ok': True}):
        yield


def _run_contended_probe(root, role):
    with _contended_probe_hooks(root, lambda: role):
        result = probe()
    assert result['ok'], result


@pytest.mark.parametrize('separate_process', [False, True], ids=['independent-loops', 'processes'])
def test_l9_shared_directory_lock_across_callers(rig, tmp_path, separate_process):
    """L9（C-S3）：第二个调用等待整个探测，包含开始和收尾清理。"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import local

    roles = local()

    def in_thread(role):
        roles.current = role
        result = probe()
        assert result['ok'], result

    def wait_for(name):
        deadline = time.monotonic() + 10
        while not (tmp_path / name).exists():
            assert time.monotonic() < deadline, name
            time.sleep(.01)

    def child(role):
        if not separate_process:
            return pool.submit(in_thread, role)
        return subprocess.Popen([sys.executable, '-c',
            'import runpy, sys; runpy.run_path(sys.argv[1])["_run_contended_probe"](*sys.argv[2:])',
            __file__, str(tmp_path), role])

    with _contended_probe_hooks(tmp_path, lambda: roles.current), ThreadPoolExecutor(2) as pool:
        children = []
        try:
            children.append(child('first'))
            wait_for('first.entered')
            children.append(child('second'))
            wait_for('second.ready')
            time.sleep(.25)
            assert not (tmp_path / 'second.entered').exists()
            assert (rig[1] / 'probe-cwd' / 'active').exists()
        finally:
            (tmp_path / 'release').touch()
            for handle in children:
                if separate_process:
                    try:
                        assert handle.wait(timeout=12) == 0
                    finally:
                        if handle.poll() is None:
                            handle.kill()
                            handle.wait()
                else:
                    handle.result(timeout=12)
    assert (tmp_path / 'second.entered').exists()
    assert list((rig[1] / 'probe-cwd').iterdir()) == []

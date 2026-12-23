"""TUI：render 纯函数对 golden 回放、Textual pilot 按键与快照、运行态跑到暂停后按键批准（integration）、
入口退出码（子进程：致命失败非 0 + stdout 一个 ok=false 的 response；非 tty 启动前 NO_TTY 不挂起）。"""
import asyncio
import fcntl
import json
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest

from pulseloop.interfaces.tui import app as tui_app
from pulseloop.interfaces.tui import render
from pulseloop.interfaces.tui.__main__ import build, parse
from pulseloop.interfaces.tui.app import PulseApp
from pulseloop.kernel import types
from pulseloop.services.common import Hooks
from pulseloop.services.demo import demo
from pulseloop.services.explain import explain
from tests.services.services_helpers import (
    coding_loop, fake_deepseek, fake_dsh, registered_plugins, repo,
)

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop"
SIZE = (180, 60)
# golden 每次重录事件数会变（progress 条数取决于时序）：总数 N 和暂停所在的 seq P 从文件里读，不写死
_GOLD = [json.loads(line) for line in (GOLDEN / "events.jsonl").read_text(encoding="utf-8").splitlines()]
N = len(_GOLD)
P = next(e["seq"] for e in _GOLD if e["type"] == "paused")


def _golden():
    """services.demo 回放 golden，收下每个 (event, state)。"""
    events, states = [], []
    out = asyncio.run(demo(GOLDEN, speed=0, hooks=Hooks(on_event=lambda e, s: (events.append(e), states.append(s)))))
    loop = json.loads((GOLDEN / "loop.json").read_text(encoding="utf-8"))
    order = asyncio.run(explain(loop, verbose=True)).data
    return out, loop, order, events, states


@pytest.fixture(scope="module")
def golden():
    return _golden()


def _frame(golden, seq, **kw):
    _, loop, ex, events, states = golden
    return render.frame(loop, states[seq - 1], events[:seq], order=ex["nodes"], total=len(events), explained=ex, **kw)


# ---- render 纯函数 ----

@pytest.mark.fast_contract
def test_final_frame_matches_state(golden):
    out, loop, ex, events, states = golden
    s = states[-1]
    f = _frame(golden, len(events))
    assert out.status == "success" and len(f.events) == len(events) == N
    assert f"用量 {s.usage['total_tokens']} tok" in f.header
    assert f"run {s.run['run_id']}" in f.header and "轮 1/1" in f.header and f"支线 {s.branch}" in f.header
    assert "花费 - / 5 USD" in f.header                       # 日志里没有 cost，不编数字
    assert f.timeline.startswith(f"seq {N}/{N}") and f.pause is None
    order = [o["node"] for o in ex["nodes"]]
    assert order == ["engineer", "tests", "review", "approve"]   # 拓扑波次
    for row, node in zip(f.nodes, order):
        ns = s.nodes["main"][node]
        assert f"✓ {node}" in row and f"#{ns['attempts']}" in row
        if "total_tokens" in ns["usage"]:
            assert f"{ns['usage']['total_tokens']} tok" in row
    assert "已完成任务" in f.nodes[0] and "status=pass" in f.nodes[1] and "verdict=pass" in f.nodes[2]
    assert f.events[P - 1].split()[0] == str(P) and "paused" in f.events[P - 1] and events[P - 1]["because"] in f.events[P - 1]


@pytest.mark.fast_contract
def test_pause_card(golden):
    _, _, _, events, states = golden
    f = _frame(golden, P)
    paused = events[P - 1]
    assert paused["type"] == "paused"
    assert f.pause["options"] == paused["payload"]["options"]
    assert f.pause["reason"] == "merge_review" and f.pause["title"] == "合并审阅"
    assert f.pause["prompt"] == paused["payload"]["prompt"]
    assert "⏸ approve" in f.nodes[3] and f.timeline.startswith(f"seq {P}/{N}")
    assert len(f.events) == P
    lines = render.card_lines(f.pause, live=False)
    assert "[y] 批准" in lines[3] and "回放只读" in lines[-1]
    # 每种暂停原因都有自己的标题和提示
    assert set(render.PAUSE) == {"plan_review", "action_permission", "blocked", "merge_review", "select_frontier",
                                 "boundary_violation", "budget_exceeded", "no_progress"}


@pytest.mark.fast_contract
def test_expert_adds_fields(golden):
    plain, expert = _frame(golden, N), _frame(golden, N, expert=True)
    r = golden[4][-1].nodes["main"]["engineer"]["last_result"]
    assert not any("input sha256:" in x for x in plain.nodes)
    assert any(r["input_digest"][:19] in x and r["workspace"]["tree_before"][:7] in x for x in expert.nodes)
    assert len(expert.events) == 2 * len(plain.events) and expert.events[1].strip().startswith("{")
    assert "编译后的边：" in expert.detail and "编译后的边：" not in plain.detail
    assert any("retry review" in x for x in expert.detail)


@pytest.mark.fast_contract
def test_blank_and_small_helpers():
    f = render.frame(None, render.BLANK, [])
    assert "等待事件" in f.header and f.nodes == [] and f.timeline.startswith("seq 0/0")
    assert render.result_line({"status": "failed", "error": {"kind": "timeout", "message": "超时"}}) == "失败 timeout：超时"
    assert render.result_line({"status": "ok", "kind": "check", "output": {"summary": "3 个失败", "status": "fail"}}) == "3 个失败"
    assert render.result_line({"status": "ok", "kind": "agent", "output": {"summary": "改好了。顺便清理了"}}) == "改好了。"
    assert render.usage_text({"seconds": 0.25}) == "0.2s"
    assert render.usage_text({"total_tokens": 9, "costs": {"CNY": 0.5}}) == "9 tok 0.5 CNY"


@pytest.mark.fast_contract
def test_entry_args():
    a = parse(["run", "--loop", "x.json", "--repo", ".", "--var", "task=写:a=b"])
    app = build(a)
    assert app.mode == "run" and app.options.vars == {"task": "写:a=b"}
    assert build(parse(["demo", str(GOLDEN), "--speed", "0"])).speed == 0


# ---- 入口退出码：启动即失败 → 非 0 + stdout 一个 ok=false 的 response ----

def _spawn(*argv):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run([sys.executable, *argv], capture_output=True, text=True, timeout=120, env=env)


def _response(proc):
    resp = json.loads(proc.stdout.splitlines()[-1])
    assert types.validate("response", resp) == []
    return resp


def _flat(text: str) -> str:
    """画面字节去掉 ANSI 控制序列和全部空白：Textual 按格子补空格、折行，文字不一定连续。"""
    return re.sub(r"\s+", "", re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text))


def _spawn_tty(*argv, steps=(), cwd=None, env=None, deadline=120):
    """stdin/stderr 挂真终端（pty，Textual 在 stderr 画屏），stdout 走管道只收 response。

    steps：[(等待条件, 要写进终端的字节)]，依次执行；条件是画面文字（忽略空白比较）、秒数或收画面文本的函数。
    返回 (proc, 画面文本, stdout, 每步发键时刻)。"""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "TERM": "xterm-256color", **(env or {})}
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 140, 0, 0))
    proc = subprocess.Popen([sys.executable, *argv], stdin=slave, stdout=subprocess.PIPE, stderr=slave,
                            env=env, cwd=cwd, close_fds=True)
    os.close(slave)
    screen, stdout, marks = [], [], []
    pending, started = list(steps), time.monotonic()
    step_at = started
    fds = {master: screen, proc.stdout.fileno(): stdout}
    while fds:
        for fd in select.select(list(fds), [], [], 0.05)[0]:
            try:
                chunk = os.read(fd, 65536)
            except OSError:     # 子进程退出、slave 关闭
                chunk = b""
            if chunk:
                fds[fd].append(chunk)
            else:
                del fds[fd]
        if pending:
            want, keys = pending[0]
            seen = b"".join(screen).decode(errors="replace")
            if (want(seen) if callable(want) else _flat(want) in _flat(seen) if isinstance(want, str)
                    else time.monotonic() - step_at >= want):
                os.write(master, keys)
                pending.pop(0)
                step_at = time.monotonic()
                marks.append(step_at - started)
        if proc.poll() is not None and proc.stdout.fileno() not in fds and master in fds:
            if not select.select([master], [], [], 0.2)[0]:
                break
        if time.monotonic() - started > deadline:
            proc.kill()
            plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", b"".join(screen).decode(errors="replace"))
            raise AssertionError(f"pty 下 {deadline} 秒未退出：{argv}；已完成 {len(marks)} 步 {marks}；画面末尾 {plain[-1500:]!r}")
    os.close(master)
    proc.wait(timeout=30)
    text = b"".join(screen).decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    return proc, text, b"".join(stdout).decode(errors="replace"), marks


def _response_tty(out):
    lines = out.splitlines()
    assert len(lines) == 1, out                      # stdout 恰好一行 JSON
    resp = json.loads(lines[0])
    assert types.validate("response", resp) == []
    return resp


@pytest.mark.fast_contract
def test_non_tty_refuses_to_start():
    """B9：stdin/stdout 不是 tty 时不进界面不挂起：一个 ok=false response + 非 0。"""
    for argv in (["-m", "pulseloop.interfaces.tui", "demo", str(GOLDEN), "--speed", "0"],
                 ["-m", "pulseloop.interfaces.cli", "tui", "demo", str(GOLDEN), "--speed", "0"]):
        proc = _spawn(*argv)    # 管道：不是 tty
        assert proc.returncode == 1, proc.stderr
        assert len(proc.stdout.splitlines()) == 1, proc.stdout     # C10：没有前导空行，恰好一行
        resp = _response(proc)
        assert resp["ok"] is False and resp["errors"][0]["code"] == "NO_TTY"
        assert "终端" in resp["errors"][0]["message"]


# ---- bughunt2 回归（tui-fix）----

@pytest.mark.fast_contract
def test_no_tty_checks_streams_textual_uses():
    """C6：stdin/stdout 是终端但 stderr 进了文件（Textual 画在 stderr）→ NO_TTY 立即退出，不挂起；
    反过来 stdout 接管道、stdin/stderr 是终端时照常进界面（test_missing_loop 走到 UNREADABLE 就是这条）。"""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    for argv in (["-m", "pulseloop.interfaces.tui", "demo", str(GOLDEN), "--speed", "0"],
                 ["-m", "pulseloop.interfaces.cli", "tui"]):
        master, slave = pty.openpty()
        with open(os.devnull, "wb") as sink:
            proc = subprocess.Popen([sys.executable, *argv], stdin=slave, stdout=slave, stderr=sink, env=env)
            os.close(slave)
            chunks, deadline = [], time.monotonic() + 60
            while time.monotonic() < deadline:      # 子进程活着时就读（macOS 上 slave 关掉后 master 读不到残留）
                if select.select([master], [], [], 0.05)[0]:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    chunks.append(chunk)
                elif proc.poll() is not None:
                    break
            proc.kill()
            assert proc.wait(timeout=30) == 1
        os.close(master)
        assert "NO_TTY" in b"".join(chunks).decode(errors="replace")


@pytest.mark.fast_contract
@pytest.mark.parametrize("argv", [
    ["tui", "design", "--loop", "-x.json"], ["tui", "design", "--loop", "--x.json"], ["tui", "design", "--loop=--x.json"],
    ["tui", "run", "--loop", "-x.json", "--repo", "."], ["tui", "demo", "-gold"],
], ids=["dash", "double-dash", "inline", "run", "demo"])
def test_dash_values_reach_tui_as_values(argv):
    """C5：值以 - 开头的合法文件名不再被 argparse 当选项：stdout 一行 JSON（管道下 NO_TTY），退出 1，没有 usage。"""
    proc = _spawn("-m", "pulseloop.interfaces.cli", *argv)
    assert proc.returncode == 1 and "usage" not in proc.stderr.lower(), proc.stderr
    assert len(proc.stdout.splitlines()) == 1
    assert _response(proc)["errors"][0]["code"] == "NO_TTY"
    direct = parse(argv[1:])
    assert (direct.loop or direct.source) in ("-x.json", "--x.json", "-gold")


@pytest.mark.fast_contract
@pytest.mark.parametrize("argv,needle", [
    (["design", "--loop"], "--loop 缺值"), (["design"], "缺 loop"), (["run", "--loop", "x.json"], "缺 repo"),
    (["nope"], "不带模式是入口画面"), (["design", "--loop", "x", "--bogus"], "不认识选项 --bogus"),
    (["demo", "a", "b"], "多了参数 'b'"), (["demo", "a", "--speed", "nan"], "--speed"),
], ids=["no-value", "no-loop", "no-repo", "mode", "option", "extra", "speed"])
def test_direct_bad_args_give_one_json_line(argv, needle):
    """C5：直连 TUI 的参数错误 → stdout 一行 BAD_ARGS JSON、退出 1，stderr 没有 argparse usage。"""
    proc = _spawn("-m", "pulseloop.interfaces.tui", *argv)
    assert proc.returncode == 1 and proc.stderr == "", proc.stderr
    assert len(proc.stdout.splitlines()) == 1
    err = _response(proc)["errors"][0]
    assert err["code"] == "BAD_ARGS" and needle in err["message"], err


@pytest.mark.fast_contract
@pytest.mark.parametrize("argv", [["-h"], ["--help"], ["design", "--help"], ["run", "-h"]])
def test_help_gives_usage_response(argv):
    """E13：-h / --help 统一给用法说明：ok=true，result.usage 列出入口与三种模式，退出 0。"""
    proc = _spawn("-m", "pulseloop.interfaces.tui", *argv)
    assert proc.returncode == 0 and proc.stderr == "", proc.stderr
    assert len(proc.stdout.splitlines()) == 1
    resp = _response(proc)
    assert resp["ok"] is True and resp["result"]["mode"] == "help"
    usage = resp["result"]["usage"]
    assert usage[0].startswith("pulseloop tui    入口画面") and [u.split()[2] for u in usage[1:]] == ["design", "run", "demo"]


@pytest.mark.fast_contract
def test_simulated_decision_has_chinese_label():
    """SIM7：设计态预计路径里的 decision 显示中文动作与原因。"""
    sim = {"path": [{"step": "run", "node": "w", "attempt": 1},
                    {"step": "decision", "action": "stop", "reason": "已跑满 max_rounds=1"},
                    {"step": "decision", "action": "continue", "reason": None}], "pauses": []}
    lines = render.detail(None, None, None, render.BLANK, sim=sim)
    assert "预计路径：w#1 → 决定：停（已跑满 max_rounds=1） → 决定：继续" in lines
    assert not any("decision" in line for line in lines)


@pytest.mark.fast_contract
def test_hook_after_teardown_does_not_touch_widgets(golden):
    """R4b：界面拆除后 services 还交来事件：只记不画，不抛 NoMatches。"""
    async def scenario():
        app = PulseApp("demo", source=GOLDEN, speed=0)
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: app.done)
        return app
    app = asyncio.run(scenario())
    state = app.states[-1]
    app._record({**_GOLD[-1], "seq": N + 1}, state)       # 拆除后再来一条
    assert len(app.events) == N + 1 and app.fatal == []


@pytest.mark.fast_contract
def test_quit_while_busy_cancels_once_and_shows_stopping(golden):
    """E1：services 在跑时按 q：先显示"正在停止"、只取消一次，worker 收尾后才退出。"""
    cancels = []

    async def scenario():
        app = PulseApp("demo", source=GOLDEN, speed=0.001)    # 慢回放：q 时 worker 仍在跑
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: len(app.events) > 2)
            job = app.jobs()[0]
            real = job.cancel
            job.cancel = lambda: cancels.append(1) or real()
            await pilot.press("q")
            assert app.stopping and app.query_one("#keys").text.startswith("正在停止")
            await pilot.press("q")                              # 再按不再取消
            await _wait(app, pilot, lambda: not app.is_running)
        return app
    app = asyncio.run(scenario())
    assert cancels == [1] and not app.done and app.fatal == []


@pytest.mark.fast_contract
def test_missing_loop_exits_nonzero_with_error_response(tmp_path):
    missing = tmp_path / "nope.json"
    for argv in (["-m", "pulseloop.interfaces.tui", "design", "--loop", str(missing)],
                 ["-m", "pulseloop.interfaces.cli", "tui", "design", "--loop", str(missing)]):
        proc, screen, out, _ = _spawn_tty(*argv)   # 要真终端才进得了启动加载，才能看到 UNREADABLE
        assert proc.returncode == 1, screen[-2000:]
        resp = _response_tty(out)
        assert resp["ok"] is False and resp["errors"][0]["code"] == "UNREADABLE"


@pytest.mark.fast_contract
def test_half_line_log_exits_nonzero_with_error_response(tmp_path):
    raw = (GOLDEN / "events.jsonl").read_bytes()
    assert raw.endswith(b"\n")
    (tmp_path / "loop.json").write_bytes((GOLDEN / "loop.json").read_bytes())
    (tmp_path / "events.jsonl").write_bytes(raw[:-3])   # 尾行只剩半行
    for argv in (["-m", "pulseloop.interfaces.tui", "demo", str(tmp_path), "--speed", "0"],
                 ["-m", "pulseloop.interfaces.cli", "tui", "demo", str(tmp_path), "--speed", "0"]):
        proc, screen, out, _ = _spawn_tty(*argv)
        assert proc.returncode == 1, screen[-2000:]
        resp = _response_tty(out)
        assert resp["ok"] is False and resp["errors"][0]["code"] == "RUN_DIR_CORRUPT"
        assert "不完整" in resp["errors"][0]["message"]


# ---- Textual pilot ----

async def _wait(app, pilot, cond, timeout=30.0):
    for _ in range(int(timeout / 0.02)):
        if cond():
            return
        await pilot.pause(0.02)
    raise AssertionError("等待超时")


@pytest.mark.fast_contract
def test_pilot_keys_change_screen(golden):
    async def scenario():
        app = PulseApp("demo", source=GOLDEN, speed=0)
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: app.done)
            nodes, timeline = app.query_one("#nodes"), app.query_one("#timeline")
            card = app.query_one("#pause")
            assert timeline.text.startswith(f"seq {N}/{N}") and not card.display
            assert app.screen_text() == _screen(_frame(golden, N, selected="engineer"))
            await pilot.press("v")
            assert "input sha256:" in nodes.text and app.expert
            await pilot.press("v")
            assert "input sha256:" not in nodes.text
            for _ in range(N - P):
                await pilot.press("left")
            assert timeline.text.startswith(f"seq {P}/{N}") and "已回看" in timeline.text
            assert card.display and "[y] 批准" in card.text and "回放只读" in card.text
            assert "⏸ approve" in nodes.text
            await pilot.press("y")                      # 回放里按选项键不回答
            assert app.outcome.status == "success" and len(app.events) == N
            await pilot.press("right")
            assert timeline.text.startswith(f"seq {P + 1}/{N}")
            await pilot.press("home")
            assert timeline.text.startswith(f"seq 1/{N}") and not card.display
            await pilot.press("end")
            assert timeline.text.startswith(f"seq {N}/{N}") and "跟随最新" in timeline.text
            await pilot.press("down")
            assert "› " in nodes.text.splitlines()[1] and "2. tests" in app.query_one("#detail").text
            return app.screen_text()
    assert asyncio.run(scenario()) == asyncio.run(scenario())   # 快照：同一份日志两次渲染文本相同


def _screen(f):
    return "\n".join([f.header, "\n".join(f.nodes), "\n".join(f.detail), "\n".join(f.events), f.timeline])


@pytest.mark.fast_contract
def test_seek_back_while_playing():
    """回放进行中把 seq 拉回去：游标停住，后面的事件照样进来，End 回到跟随。"""
    async def scenario():
        app = PulseApp("demo", source=GOLDEN, speed=2)       # golden 共约 1.7 秒，×2 约 0.85 秒
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: len(app.events) >= 5)
            await pilot.press("left")
            held = app.cursor
            assert held is not None and not app.done
            await _wait(app, pilot, lambda: app.done)
            timeline = app.query_one("#timeline").text
            assert app.cursor == held and timeline.startswith(f"seq {held}/{N}")
            await pilot.press("end")
            assert app.query_one("#timeline").text.startswith(f"seq {N}/{N}")
    asyncio.run(scenario())


@pytest.mark.fast_contract
def test_design_mode_shows_waves_and_simulation():
    async def scenario():
        app = PulseApp("design", loop_path=GOLDEN / "loop.json")
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: app.done)
            await pilot.press("down", "down", "down")
            detail = app.query_one("#detail").text
            assert detail.startswith("4. approve：关卡") and "参数 " in detail
            assert "预计路径：engineer#1 → tests#1 → review#1 → ⏸approve（合并审阅）" in detail
            assert "会暂停：approve 合并审阅" in detail
            assert app.outcome.status == "success"
    asyncio.run(scenario())


# ---- 运行态：假 dsh、临时 git 仓库、本地假 DeepSeek ----

@pytest.mark.integration
def test_run_mode_pause_then_approve(tmp_path, repo, fake_dsh, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key-for-tests")
    loop, values = coding_loop()
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    calls = []
    real = tui_app.resume

    async def spy(run_dir, answer=None, **kw):
        calls.append(answer)
        return await real(run_dir, answer, **kw)
    monkeypatch.setattr(tui_app, "resume", spy)

    async def scenario():
        opts = tui_app.RunOptions(repo=repo, run_root=tmp_path / "runs", vars=values)
        async with fake_deepseek(monkeypatch):
            app = PulseApp("run", loop_path=path, options=opts, by="tester")
            async with app.run_test(size=SIZE) as pilot:
                await _wait(app, pilot, lambda: app.done)
                assert app.outcome.status == "paused" and app.live_pause() is not None
                card = app.query_one("#pause")
                assert card.display and "[y] 批准" in card.text and "回放只读" not in card.text
                assert "回答：y=批准" in app.query_one("#keys").text
                await pilot.press("left")              # 回看时不接受回答
                assert app.live_pause() is None
                await pilot.press("y")
                assert calls == []
                await pilot.press("end", "y")
                await _wait(app, pilot, lambda: app.done and app.outcome.status != "paused")
                return app
    app = asyncio.run(scenario())
    pause_seq = next(e["seq"] for e in app.events if e["type"] == "paused")
    assert calls == [{"action": "approve", "by": "tester", "via": "tui", "pause_seq": pause_seq}]
    assert app.outcome.status == "success"
    types_ = [e["type"] for e in app.events]
    assert types_[-1] == "run_finished" and "published" in types_
    on_disk = [json.loads(x) for x in (Path(app.outcome.run_dir) / "events.jsonl").read_text().splitlines()]
    assert [e["id"] for e in on_disk] == [e["id"] for e in app.events]   # 画面吃的就是日志
    human = next(e for e in on_disk if e["type"] == "human_action")
    assert human["payload"]["via"] == "tui" and human["payload"]["by"] == "tester"


# ---- 修复回归：真实事件回放；resume 的新 pause_seq 契约用服务替身 ----

def _write_run(path, loop, events):
    from tests.kernel.kernel_helpers import numbered
    path.mkdir(exist_ok=True)
    (path / "loop.json").write_text(json.dumps(loop), encoding="utf-8")
    (path / "events.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in numbered(events)), encoding="utf-8")
    return path


@pytest.mark.fast_contract
@pytest.mark.parametrize("external", ["pause", "finished", "race"])
def test_stale_answer_keeps_visible_pause_seq_and_refreshes(tmp_path, monkeypatch, golden, external):
    from pulseloop.kernel import events as E
    from pulseloop.services.common import Outcome
    from pulseloop.services.replay import replay
    _, loop, _, events, _ = golden
    run_dir = _write_run(tmp_path / "run", loop, events[:P])
    resumed = next(i + 1 for i, e in enumerate(events) if e["type"] == "resumed")
    c = {k: events[P - 1][k] for k in ("run_id", "ts", "round", "branch")}
    changed = events[:resumed] + [E.paused(**c, after_seq=resumed, reason="plan_review", prompt="新的暂停",
                                          options=[{"key": "y", "label": "批准", "action": "approve"}])]
    calls, notifications = [], []

    async def fake_run(*args, hooks, **kwargs):
        return await replay(run_dir, speed=0, hooks=hooks)

    async def fake_resume(path, answer=None, **kwargs):
        calls.append(dict(answer))
        # 回答带的是按键时可见的 seq；恢复前已补全磁盘历史。
        disk = [json.loads(x) for x in (run_dir / "events.jsonl").read_text().splitlines()]
        assert app.events == disk
        if external == "race":
            _write_run(run_dir, loop, events)  # replay 与 resume 之间又有外部写入
        return Outcome("invalid", path, errors=[{"code": "STALE_ANSWER", "message": "过期回答"}])

    monkeypatch.setattr(tui_app, "run", fake_run)
    monkeypatch.setattr(tui_app, "resume", fake_resume)
    app = PulseApp("run", loop_path=run_dir / "loop.json", by="tester")
    monkeypatch.setattr(app, "notify", lambda message, **kw: notifications.append(message))

    async def scenario():
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: app.done)
            assert app.live_pause()["seq"] == P
            if external != "race":
                _write_run(run_dir, loop, changed if external == "pause" else events)
            await pilot.press("y")
            await _wait(app, pilot, lambda: app.done)
            assert calls == [{"action": "approve", "by": "tester", "via": "tui", "pause_seq": P}]
            assert notifications == ["暂停已变化，已刷新"]
            assert not app.errors
            expected = changed if external == "pause" else events
            assert [e["id"] for e in app.events] == [e["id"] for e in expected]
            assert app.query_one("#timeline").text.startswith(f"seq {len(expected)}/{len(expected)}")
            if external == "pause":
                assert app.live_pause()["seq"] == resumed + 1
                assert "新的暂停" in app.query_one("#pause").text
                assert "暂停等人" in app.query_one("#top").text
                assert "结果 paused" in app.query_one("#keys").text
            else:
                assert app.live_pause() is None and not app.query_one("#pause").display
                assert "已结束（成功" in app.query_one("#top").text   # M4：标题与 because/progress 同一句
                assert "结果 success" in app.query_one("#keys").text
                await pilot.press("y")
                assert len(calls) == 1  # 不自动重试，终态也不再回答
    asyncio.run(scenario())


@pytest.mark.fast_contract
def test_run_source_replays_history_before_resume_and_deduplicates(tmp_path, monkeypatch, golden):
    from pulseloop.services.replay import replay
    _, loop, _, events, _ = golden
    run_dir = _write_run(tmp_path / "run", loop, events[:P])
    calls = []

    async def fake_resume(path, answer=None, *, hooks, history=False, **kwargs):
        calls.append(answer)
        assert app.events == events[:P]  # 启动时必须先灌历史
        _write_run(run_dir, loop, events)
        # 服务拿锁前可能有外部写入；history=True 在实时事件前补上它。
        assert history
        return await replay(path, speed=0, hooks=hooks)

    monkeypatch.setattr(tui_app, "resume", fake_resume)
    app = PulseApp("run", source=run_dir)

    async def scenario():
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: app.done)
            assert calls == [None] and app.events == events
            assert len(app.states) == N and app.loop == loop
            assert app.query_one("#timeline").text.startswith(f"seq {N}/{N}")
            assert "结果 success" in app.query_one("#keys").text
            await pilot.press("home")
            assert app.query_one("#timeline").text.startswith(f"seq 1/{N}")
            assert "运行中" in app.query_one("#top").text
            assert "结果 running" in app.query_one("#keys").text
    asyncio.run(scenario())


@pytest.mark.fast_contract
def test_node_table_marks_check_failure_and_retry_invalidation(tmp_path, golden):
    from pulseloop.kernel import events as E
    from tests.kernel.kernel_helpers import D0, coding_run, result
    loop = golden[1]
    events = coding_run(loop)[:8]  # tests 已完成，业务 status=fail
    c = {k: events[0][k] for k in ("run_id", "ts")}
    c.update(round=1, branch="main")
    events += [E.node_started(**c, node="review", attempt=1, input_digest=D0),
               E.node_finished(**c, result=result("review", "judge", output={"verdict": "block", "reasons": []})),
               E.retry_scheduled(**c, node="engineer", attempt=1, trigger="review", remaining=0),
               E.node_started(**c, node="engineer", attempt=2, input_digest=D0),
               E.node_finished(**c, result=result("engineer", "agent", 2,
                                                  output={"summary": "重试", "changed_files": [], "session_id": "s2"})),
               E.node_started(**c, node="tests", attempt=2, input_digest=D0),
               E.node_finished(**c, result=result("tests", "check", 2, output={"status": "pass", "findings": []}))]
    path = _write_run(tmp_path / "run", loop, events)

    async def scenario():
        app = PulseApp("demo", source=path, speed=0)
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: app.done)
            app.action_seek_to(8)
            rows = app.query_one("#nodes").text
            assert "✗ tests" in rows and "status=fail" in rows
            app.action_seek_to(11)
            rows = app.query_one("#nodes").text.splitlines()
            for name in ("tests", "review"):  # review 是 engineer 的间接下游
                row = next(r for r in rows if name in r)
                assert f"⊘ {name}" in row and "作废" in row
                assert "status=fail" not in row and "verdict=block" not in row
            app.action_seek_to(0)
            rows = app.query_one("#nodes").text.splitlines()
            assert "✓ tests" in rows[1] and "status=pass" in rows[1] and "作废" not in rows[1]
            assert "⊘ review" in rows[2] and "作废" in rows[2]
    asyncio.run(scenario())


@pytest.mark.fast_contract
@pytest.mark.parametrize("action,verdict,symbol", [("approve", "pass", "✓"), ("reject", "block", "✗")])
def test_node_table_uses_human_override_for_current_attempt(tmp_path, golden, action, verdict, symbol):
    import copy
    from pulseloop.kernel import events as E
    from tests.kernel.kernel_helpers import AGENT_OK, D0, coding_run, result
    # T2（smallfix6）造数：review 的第 2 次尝试改由合法路径产生——驳回是 review 的业务失败，重试回它的
    # retry.from=engineer；批准后 review 通过，由插在 review 与 approve 之间的检查 lint 失败、回 retry.from=engineer 作废 review。
    loop = copy.deepcopy(golden[1])
    loop["nodes"]["lint"] = {"kind": "check", "params": {"provider": "tests", "args": {"command": "true"}},
                             "retry": {"from": "engineer", "max": 1}}
    loop["edges"] = [e for e in loop["edges"] if (e["from"], e["to"]) != ("review", "approve")] + [
        {"from": "review", "to": "lint", "when": {"field": "verdict", "equals": "pass"}},
        {"from": "lint", "to": "approve", "when": {"field": "status", "in": ["pass", "warn"]}}]
    events = coding_run(loop)[:13]
    c = {k: events[0][k] for k in ("run_id", "ts")}
    c.update(round=1, branch="main")
    events += [E.node_started(**c, node="review", attempt=1, input_digest=D0),
               E.node_finished(**c, result=result("review", "judge", output={"verdict": "needs_human", "reasons": []})),
               E.paused(**c, node="review", attempt=1, after_seq=15, reason="blocked", prompt="请判断",
                        options=[{"key": "y", "label": "批准", "action": "approve"},
                                 {"key": "n", "label": "拒绝", "action": "reject"}]),
               E.human_action(**c, after_seq=16, pause_seq=16, action=action, by="reviewer"),
               E.resumed(**c, pause_seq=16)]
    if action == "approve":
        events += [E.node_started(**c, node="lint", attempt=1, input_digest=D0),
                   E.node_finished(**c, result=result("lint", "check", output={"status": "fail", "findings": []})),
                   E.retry_scheduled(**c, node="engineer", attempt=2, trigger="lint", remaining=0)]
    else:
        events += [E.retry_scheduled(**c, node="engineer", attempt=2, trigger="review", remaining=1)]
    events += [E.node_started(**c, node="engineer", attempt=3, input_digest=D0),
               E.node_finished(**c, result=result("engineer", "agent", 3, output=AGENT_OK)),
               E.node_started(**c, node="tests", attempt=3, input_digest=D0),
               E.node_finished(**c, result=result("tests", "check", 3, output={"status": "pass", "findings": []})),
               E.node_started(**c, node="review", attempt=2, input_digest=D0),
               E.node_finished(**c, result=result("review", "judge", 2,
                                                 output={"verdict": "needs_human", "reasons": []}))]
    path = _write_run(tmp_path / "run", loop, events)

    async def scenario():
        app = PulseApp("demo", source=path, speed=0)
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: app.done)
            app.action_seek_to(18)
            row = app.query_one("#nodes").text.splitlines()[2]
            assert f"{symbol} review" in row and f"verdict={verdict}（reviewer）" in row
            assert "needs_human" not in row
            assert app.states[17].nodes["main"]["review"]["last_result"]["output"]["verdict"] == "needs_human"
            app.action_seek_to(0)
            row = app.query_one("#nodes").text.splitlines()[2]
            assert "verdict=needs_human" in row and "reviewer" not in row  # 旧 attempt 的批准不外溢
    asyncio.run(scenario())


@pytest.mark.fast_contract
def test_header_shows_unrecoverable_reason(golden):
    """F7：run_finished(unrecoverable) 带 reason 时标题行要把原因显示出来，不只写 unrecoverable。"""
    from pulseloop.kernel import events as E
    from pulseloop.kernel.state import fold
    _, loop, _, events, _ = golden
    head = events[:next(i for i, e in enumerate(events) if e["type"] == "round_finished")]
    c = {k: events[0][k] for k in ("run_id", "ts")}
    c.update(round=1, branch="main", status="failure", stop_reason="unrecoverable", totals={"usage": {}, "rounds": 0})
    with_reason = head + [{**E.run_finished(**c, reason="发布目标工作树不干净"), "seq": len(head) + 1}]
    # M4（2026-11-01）：与 because/progress 同一句（kernel.events.finished_words），不再拼英文原值
    assert "（失败，不可恢复的错误；发布目标工作树不干净）" in render.header(loop, fold(with_reason, loop=loop), with_reason)
    without = head + [{**E.run_finished(**c), "seq": len(head) + 1}]
    assert "（失败，不可恢复的错误）" in render.header(loop, fold(without, loop=loop), without)


@pytest.mark.fast_contract
def test_header_tokens_choose_fields_per_attempt_before_sum(tmp_path, golden):
    from pulseloop.kernel import events as E
    from tests.kernel.kernel_helpers import coding_run, result
    loop = golden[1]
    events = coding_run(loop)[:11]
    c = {k: events[0][k] for k in ("run_id", "ts")}
    c.update(round=1, branch="main")
    events[5] = E.node_finished(**c, result=result("engineer", "agent", output={"summary": "完成", "changed_files": [], "session_id": "s1"},
                                                 usage={"total_tokens": 7, "input_tokens": 4, "output_tokens": 3}))
    path = _write_run(tmp_path / "run", loop, events)

    async def scenario():
        app = PulseApp("demo", source=path, speed=0)
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: app.done)
            assert app.states[-1].usage["total_tokens"] == 7
            assert "用量 57 tok" in app.query_one("#top").text  # 尝试 1 的 total 7 + 尝试 2 的 input 50
            app.action_seek_to(5)
            assert "用量 330 tok" in app.query_one("#top").text  # progress 累计上报不可重复相加
    asyncio.run(scenario())


@pytest.mark.fast_contract
@pytest.mark.parametrize("count,keys,selected", [(3, ["2"], 2), (12, ["1", "0", "enter"], 10),
                                                (12, ["1", "2", "backspace", "enter"], 1),
                                                (12, ["1", "escape", "2", "enter"], 2),
                                                (12, ["1", "0", "0", "enter", "1", "0", "enter"], 10),
                                                (12, ["1", "left", "end", "1", "0", "enter"], 10)])
def test_frontier_number_input_waits_for_enter(tmp_path, monkeypatch, golden, count, keys, selected):
    from pulseloop.kernel import events as E
    from pulseloop.services.common import Outcome
    from pulseloop.services.replay import replay
    from tests.kernel.kernel_helpers import coding_run
    loop = golden[1]
    events = coding_run(loop)[:2]
    c = {k: events[0][k] for k in ("run_id", "ts")}
    c.update(round=1, branch="main")
    frontier = [f"branch_{i}" for i in range(1, count + 1)]
    events.append(E.paused(**c, after_seq=2, reason="select_frontier", prompt="选一条",
                           frontier=frontier, options=[{"key": str(i), "label": b, "action": "select"}
                                                       for i, b in enumerate(frontier, 1)]))
    run_dir = _write_run(tmp_path / "run", loop, events)
    calls = []

    async def fake_run(*args, hooks, **kwargs):
        return await replay(run_dir, speed=0, hooks=hooks)

    async def fake_resume(path, answer=None, **kwargs):
        calls.append(dict(answer))
        return Outcome("paused", path)

    monkeypatch.setattr(tui_app, "run", fake_run)
    monkeypatch.setattr(tui_app, "resume", fake_resume)

    async def scenario():
        app = PulseApp("run", loop_path=run_dir / "loop.json", by="tester")
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: app.done)
            if count >= 10:
                assert "Enter" in app.query_one("#pause").text
                await pilot.press(keys[0])
                assert calls == [] and "编号 1" in app.query_one("#keys").text
                await pilot.press(*keys[1:])
            else:
                await pilot.press(*keys)
            await _wait(app, pilot, lambda: app.done)
            assert calls == [{"action": "select", "by": "tester", "via": "tui", "pause_seq": 3,
                              "selection": [frontier[selected - 1]]}]
    asyncio.run(scenario())


@pytest.mark.integration
def test_live_read_error_is_cleared_after_recovery(tmp_path, repo):
    from pulseloop.services.run import RunOptions
    loop = {'schema': 'pulseloop.loop/2', 'name': 'read_recovery', 'nodes': {
        'human': {'kind': 'gate', 'params': {'mode': 'human', 'prompt': 'Review'}}}, 'edges': []}
    path = tmp_path / 'loop.json'
    path.write_text(json.dumps(loop))

    async def scenario():
        app = PulseApp('run', loop_path=path, options=RunOptions(repo=repo, run_root=tmp_path/'runs'))
        async with app.run_test(size=SIZE) as pilot:
            await _wait(app, pilot, lambda: app.done)
            logfile = app.outcome.run_dir / 'events.jsonl'
            held = logfile.with_name('held.jsonl')
            logfile.rename(held)
            await pilot.press('y')
            await _wait(app, pilot, lambda: app.done)
            assert app.errors and '错误' in app.query_one('#detail').text
            held.rename(logfile)
            await pilot.press('y')
            await _wait(app, pilot, lambda: app.done)
            assert app.outcome.status == 'success' and app.errors == []
            assert '错误' not in app.query_one('#detail').text
    asyncio.run(scenario())

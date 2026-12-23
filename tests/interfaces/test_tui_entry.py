"""TUI 入口画面（`pulseloop tui` 不带子命令）：registry 扫描、/ 列表与选中、变量填写、空行起跑进运行画面、
入口循环回写结果、非 tty 与 --loop 拒绝。"""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pulseloop.interfaces import registry
from pulseloop.interfaces.tui import entry
from pulseloop.interfaces.tui.entry import EntryApp
from pulseloop.kernel import types
from tests.services.services_helpers import emit_params, registered_plugins, repo  # noqa: F401 - fixture

ROOT = Path(__file__).resolve().parents[2]
SIZE = (160, 50)


def hello_loop(name="hello"):
    return {"schema": "pulseloop.loop/2", "name": name,
            "vars": {"task": {"description": "要做的事", "required": True}, "n": {"default": 2}},
            "nodes": {"step": {"kind": "program", "params": emit_params([{"done": True}]), "timeout_seconds": 30}},
            "edges": []}


def put(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture
def places(tmp_path, monkeypatch):
    """HOME、cwd、PULSELOOP_LOOPS 都指向临时目录：home 一个带设计记录的 loop、cwd 一个坏文件、追加目录一个 loop。"""
    home, cwd, extra = tmp_path / "home", tmp_path / "work", tmp_path / "extra"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PULSELOOP_LOOPS", f"{extra}:{tmp_path / 'missing'}")
    good = put(home / ".pulseloop" / "loops" / "hello.json", hello_loop())
    put(good.with_name("hello.json.design.json"),
        {"spec": {"goal": {"value": "打个招呼", "assumed": True}, "vars": [{"name": "n"}, {"name": "task", "required": True}]},
         "notes": [{"at": "/vars/1", "text": "一句话说清"}, {"at": "/goal", "text": "无关"}], "readback": True})
    put(cwd / "loops" / "broken.json", "{半行")
    put(cwd / "loops" / "wrong.json", {"schema": "pulseloop.loop/2"})
    put(extra / "other.json", hello_loop("other"))
    return {"home": home, "cwd": cwd, "extra": extra, "good": good}


async def send(app, pilot, text):
    app.query_one("#cmd").value = text
    await pilot.press("enter")
    await pilot.pause()


# ---- registry ----

@pytest.mark.fast_contract
def test_registry_scans_dirs_skips_bad_and_reads_design(places):
    loops, skipped = registry.scan(places["cwd"])
    assert [x["name"] for x in loops] == ["other", "hello"]                    # cwd、PULSELOOP_LOOPS、home 的顺序
    other, hello = loops
    assert hello["path"] == str(places["good"]) and hello["goal"] == "打个招呼"   # 去掉 assumed 标注
    assert other["goal"] == ""                                                  # 没有旁文件就空
    assert hello["vars"] == [{"name": "task", "required": True, "default": None, "help": "要做的事；一句话说清"},
                             {"name": "n", "required": False, "default": 2, "help": ""}]
    assert not any("design.json" in s for s in skipped)                         # 旁文件不当 loop 读
    assert len(skipped) == 2 and all(s.startswith("跳过 ") and "：" in s for s in skipped)
    assert any("broken.json：UNREADABLE" in s for s in skipped)
    assert any("wrong.json：SCHEMA" in s for s in skipped)


@pytest.mark.fast_contract
def test_registry_env_dirs_are_added_once(places, monkeypatch):
    monkeypatch.setenv("PULSELOOP_LOOPS", f"{places['extra']}:{places['extra']}:{places['cwd'] / 'loops'}")
    assert [x["name"] for x in registry.scan(places["cwd"])[0]] == ["other", "hello"]
    monkeypatch.delenv("PULSELOOP_LOOPS")
    assert [x["name"] for x in registry.scan(places["cwd"])[0]] == ["hello"]


# ---- 入口画面 ----

@pytest.mark.fast_contract
def test_slash_lists_and_picks_by_number_or_name(places):
    async def scenario():
        app = EntryApp(cwd=places["cwd"])
        async with app.run_test(size=SIZE) as pilot:
            await pilot.pause()
            assert app.lines[0] == entry.HELLO
            assert any(line.startswith("跳过 ") and "broken.json" in line for line in app.lines)
            await send(app, pilot, "")
            assert app.lines[-1] == "先输入 / 选一个 loop"
            await send(app, pilot, "/")
            assert sum("broken.json" in line for line in app.lines) == 1          # 重扫不重复报跳过
            assert f"2. hello  打个招呼  {places['good']}" in app.text
            assert f"1. other  -  {places['extra'] / 'other.json'}" in app.text
            await send(app, pilot, "1")
            assert app.chosen["name"] == "other"
            await send(app, pilot, "hello")
            assert app.chosen["name"] == "hello"
            assert "  task = （空）（必填）  要做的事；一句话说清" in app.text and "  n = 2（默认）" in app.text
            await send(app, pilot, "/other")                                   # / 后直接跟名字也选中
            assert app.chosen["name"] == "other"
            await send(app, pilot, "9")
            assert app.lines[-1] == "不认识 '9'：名字=值 改变量，空行起跑，/ 重新选"
            assert app.query_one("#lines").text == app.text                   # 说明区上屏的就是这些行
    asyncio.run(scenario())


@pytest.mark.fast_contract
def test_vars_set_reject_empty_required_then_start(places):
    async def scenario():
        app = EntryApp(cwd=places["cwd"])
        async with app.run_test(size=SIZE) as pilot:
            await send(app, pilot, "/hello")
            await send(app, pilot, "")
            assert app.lines[-1] == "不能起跑：必填 task 还空着（输入 task=值）" and app.is_running
            await send(app, pilot, "nope=1")
            assert app.lines[-1] == "hello 没有变量 'nope'"
            await send(app, pilot, "task=")
            await send(app, pilot, "")
            assert app.lines[-1].startswith("不能起跑：必填 task")
            await send(app, pilot, "n=5")
            await send(app, pilot, "task=修好 登录")
            assert "  task = 修好 登录（已改）" in app.text and "  n = 5（已改）" in app.text
            await send(app, pilot, "")
        return app
    app = asyncio.run(scenario())
    assert app.return_value == {"path": str(places["good"]), "vars": {"task": "修好 登录", "n": 5}}


@pytest.mark.fast_contract
def test_entry_lines_show_previous_result(places):
    async def scenario():
        app = EntryApp(["上一次结果 success，run_dir /x"], cwd=places["cwd"])
        async with app.run_test(size=SIZE) as pilot:
            await send(app, pilot, "/")
            return app
    app = asyncio.run(scenario())
    assert app.lines[:2] == [entry.HELLO, "上一次结果 success，run_dir /x"]


@pytest.mark.integration
def test_empty_line_starts_real_run_in_run_screen(places, repo, monkeypatch):  # noqa: F811 - fixture
    """空行起跑：入口给出的选择交给 launch，运行画面用真实 services.run 跑完（program 节点、临时 git 仓库）。"""
    monkeypatch.chdir(repo)

    async def pick():
        app = EntryApp(cwd=places["cwd"])
        async with app.run_test(size=SIZE) as pilot:
            await send(app, pilot, "/hello")
            await send(app, pilot, "task=打招呼")
            await send(app, pilot, "")
        return app.return_value

    async def run(choice):
        app = entry.launch(choice)
        async with app.run_test(size=SIZE) as pilot:
            for _ in range(600):
                if app.done:
                    break
                await pilot.pause(0.05)
            app.seen = app.screen_text()
            return app
    choice = asyncio.run(pick())
    app = asyncio.run(run(choice))
    assert app.mode == "run" and app.options.repo == str(repo) and app.options.run_root is None
    assert app.options.vars == {"task": "打招呼", "n": 2}
    assert app.outcome.status == "success", app.fatal
    run_dir = Path(app.outcome.run_dir)
    assert run_dir.is_relative_to(repo / ".pulseloop")                          # --run-root 默认
    assert [e["type"] for e in app.events][-1] == "run_finished"
    assert "提醒：这个 loop 没走过设计和回读" in app.seen                          # E4：运行画面
    assert entry.result_line(app) == f"上一次结果 success，run_dir {app.outcome.run_dir}；提醒：这个 loop 没走过设计和回读"


@pytest.mark.fast_contract
def test_entry_cycle_goes_back_with_result(monkeypatch):
    """入口 → 运行画面 → 入口（带结果行）→ 退出；同一进程，没有子进程。"""
    seen, runs = [], []

    class FakeEntry:
        answers = [{"path": "/l.json", "vars": {"task": "x"}}, None]
        fatal: list = []

        def __init__(self, notes):
            seen.append(list(notes))

        def run(self):
            return self.answers.pop(0)

    class FakeRun:
        fatal, run_dir, warning = [], None, None

        def run(self):
            runs.append(1)

    monkeypatch.setattr(entry, "EntryApp", FakeEntry)
    monkeypatch.setattr(entry, "launch", lambda choice: FakeRun())
    loop = entry.Entry()
    loop.run()
    assert runs == [1] and seen == [[], ["上一次运行中途离开，没有拿到结果"]] and loop.fatal == []
    bad = type("A", (), {"fatal": [{"code": "BAD_LOOP", "message": "坏"}], "run_dir": None})()
    assert entry.result_line(bad) == "上一次没跑起来：BAD_LOOP 坏"


# ---- 入口分发 ----

def _spawn(*argv):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run([sys.executable, *argv], capture_output=True, text=True, timeout=120, env=env)


@pytest.mark.fast_contract
def test_non_tty_still_refused_without_subcommand():
    for argv in (["-m", "pulseloop.interfaces.tui"], ["-m", "pulseloop.interfaces.cli", "tui"]):
        proc = _spawn(*argv)
        assert proc.returncode == 1, proc.stderr
        resp = json.loads(proc.stdout.splitlines()[-1])
        assert types.validate("response", resp) == [] and resp["errors"][0]["code"] == "NO_TTY"


@pytest.mark.fast_contract
def test_cli_bare_tui_hands_off_and_rejects_options(monkeypatch, capsys):
    import pulseloop.interfaces.tui.__main__ as T
    from pulseloop.interfaces import cli as C
    calls = []
    monkeypatch.setattr(T, "main", lambda argv: calls.append(argv) or 0)
    assert C.main(["tui"]) == 0
    assert C.main(["tui", "--loop", "x.json"]) == 1 and C.main(["tui", "--repo", "."]) == 1
    assert calls == [[]]
    outs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert all(types.validate("response", o) == [] for o in outs)
    assert outs[0]["result"] == {"mode": "entry", "argv": [], "exit_code": 0}
    assert [o["errors"][0]["code"] for o in outs[1:]] == ["BAD_ARGS", "BAD_ARGS"]
    assert "--loop" in outs[1]["errors"][0]["message"]


# ---- bughunt2 回归（tui-fix）----

GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop"


def _golden_run(path: Path, upto) -> Path:
    """golden 运行目录截到 upto(events) 返回的 seq 为止。"""
    events = [json.loads(x) for x in (GOLDEN / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    path.mkdir(parents=True, exist_ok=True)
    (path / "loop.json").write_bytes((GOLDEN / "loop.json").read_bytes())
    cut = upto(events)
    (path / "events.jsonl").write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events[:cut]),
                                       encoding="utf-8")
    return path


@pytest.mark.fast_contract
def test_result_line_reads_log_not_stale_outcome(tmp_path):
    """R12/E3：暂停已答、后续节点在跑时离开。界面里的 outcome 还是 paused，结果行按日志写 running 并给 resume 命令。"""
    def after_answer(events):
        pause = next(i for i, e in enumerate(events) if e["type"] == "paused")
        return next(i for i, e in enumerate(events) if i > pause and e["type"] == "node_started") + 1
    run_dir = _golden_run(tmp_path / "run one", after_answer)
    stale = type("O", (), {"status": "paused", "run_dir": run_dir})()
    app = type("A", (), {"fatal": [], "outcome": stale, "run_dir": run_dir, "warning": None})()
    line = entry.result_line(app)
    assert line == (f"上一次结果 running（中途离开），run_dir {run_dir.resolve()}；"
                    f"接着跑：pulseloop resume '{run_dir.resolve()}'")
    paused = _golden_run(tmp_path / "paused", lambda ev: next(i for i, e in enumerate(ev) if e["type"] == "paused") + 1)
    app.run_dir, app.warning = paused, "这个 loop 没走过设计和回读"
    assert entry.result_line(app).startswith(f"上一次结果 paused（停在暂停），run_dir {paused.resolve()}；接着跑：pulseloop resume ")
    assert entry.result_line(app).endswith("；提醒：这个 loop 没走过设计和回读")              # E4：结果行
    done = _golden_run(tmp_path / "done", len)
    app.run_dir, app.warning = done, None
    assert entry.result_line(app) == f"上一次结果 success，run_dir {done.resolve()}"           # 结束了不给 resume


@pytest.mark.fast_contract
def test_pulse_app_run_dir_falls_back_to_run_started_workspace():
    """中途离开没有 outcome：run_dir 从日志 run_started.workspace 推回。"""
    from pulseloop.interfaces.tui.app import PulseApp
    app = PulseApp("run", loop_path="x.json", back=True)
    assert app.run_dir is None
    app.events.append({"type": "run_started", "seq": 1, "payload": {"workspace": "/r/runs/l/r1/workspace"}})
    assert app.run_dir == Path("/r/runs/l/r1")


@pytest.mark.fast_contract
def test_non_ascii_digits_are_plain_text(places):
    """E2：① ² 和超长数字串不崩，按名字找不到处理。"""
    async def scenario():
        app = EntryApp(cwd=places["cwd"])
        async with app.run_test(size=SIZE) as pilot:
            for key in ("①", "/②", "²", "9" * 5000):
                await send(app, pilot, key)
                assert app.lines[-1] == f"没有 {key.lstrip('/')!r} 这个编号或名字", key
            assert app.is_running and app.fatal == []
    asyncio.run(scenario())


@pytest.mark.fast_contract
def test_entry_crash_lands_as_fatal_json_exit_1(places, monkeypatch, capsys):
    """E2：入口里的未处理异常 → stdout 一行 ok=false 的 JSON、退出码 1，终端不出回溯。"""
    import pulseloop.interfaces.tui.__main__ as T

    def boom(*a, **k):
        raise RuntimeError("循环链接")
    monkeypatch.setattr(registry, "scan", boom)
    monkeypatch.chdir(places["cwd"])
    real_run = EntryApp.run
    monkeypatch.setattr(EntryApp, "run", lambda self: real_run(self, headless=True))
    monkeypatch.setattr(T, "has_tty", lambda: True)
    with pytest.raises(SystemExit) as hit:
        T.main([])
    assert hit.value.code == 1
    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert len(lines) == 1, out
    resp = json.loads(lines[0])
    assert types.validate("response", resp) == [] and resp["ok"] is False
    assert resp["errors"][0]["code"] == "EXCEPTION" and "RuntimeError: 循环链接" in resp["errors"][0]["message"]
    assert "Traceback" not in out + err


@pytest.mark.fast_contract
def test_values_trimmed_and_empty_default_required_allowed(places, tmp_path):
    """E6：值两端空白去掉；E8：required 且默认空串显示"必填（默认为空）"，按 services 口径放行。"""
    loop = hello_loop("blank")
    loop["vars"]["task"] = {"required": True, "default": ""}
    put(places["cwd"] / "loops" / "blank.json", loop)

    async def scenario():
        app = EntryApp(cwd=places["cwd"])
        async with app.run_test(size=SIZE) as pilot:
            await send(app, pilot, "/hello")
            await send(app, pilot, "task = 修好登录")
            assert app.values["task"] == "修好登录"
            await send(app, pilot, "task=  前后空格  ")
            assert app.values["task"] == "前后空格" and "  task = 前后空格（已改）" in app.text
            await send(app, pilot, "/blank")
            assert "  task = 必填（默认为空）" in app.text
            await send(app, pilot, "")
        return app
    app = asyncio.run(scenario())
    assert app.return_value == {"path": str(places["cwd"] / "loops" / "blank.json"), "vars": {"task": "", "n": 2}}


@pytest.mark.fast_contract
def test_registry_also_scans_cwd_loop_json(places):
    """E10：create / init 默认写出的 ./loop.json 也列出来，排在 ./loops 之后、只列一次；名字取文件名 loop。"""
    put(places["cwd"] / "loop.json", hello_loop("here"))
    assert [x["name"] for x in registry.scan(places["cwd"])[0]] == ["loop", "other", "hello"]
    os.environ["PULSELOOP_LOOPS"] = str(places["cwd"])
    try:
        names = [x["name"] for x in registry.scan(places["cwd"])[0]]
    finally:
        del os.environ["PULSELOOP_LOOPS"]
    assert names == ["loop", "hello"]


@pytest.mark.fast_contract
def test_slash_keeps_only_latest_list(places):
    """E12：每次 / 只留最新一次列表，旧列表清掉。"""
    async def scenario():
        app = EntryApp(cwd=places["cwd"])
        async with app.run_test(size=SIZE) as pilot:
            for _ in range(5):
                await send(app, pilot, "/")
            assert sum(line == "编号  名字  目标  文件" for line in app.lines) == 1
            assert sum(line.startswith("2. hello") for line in app.lines) == 1
            await send(app, pilot, "/2")
            assert app.chosen["name"] == "hello" and app.lines[-1] == "名字=值 改一项，空行起跑"
    asyncio.run(scenario())


@pytest.mark.fast_contract
def test_keybar_puts_q_first_and_names_back():
    """E11：q 排第一（窄终端截断时也在）；从入口进来写"q 回入口"；停止中写"正在停止"。"""
    from pulseloop.interfaces.tui.app import PulseApp
    assert PulseApp("run", loop_path="x.json").keys_text().startswith("q 退出  ")
    app = PulseApp("run", loop_path="x.json", back=True)
    assert app.keys_text().startswith("q 回入口  ")
    app.stopping = True
    assert app.keys_text() == "正在停止…等节点进程收尾，完成后回入口"


SLOW = """import os, sys, time
open(sys.argv[1], "w").write(str(os.getpid()))
time.sleep(60)
print("{}")
"""


def _alive(pid: int) -> bool:
    return subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode == 0


@pytest.mark.integration
@pytest.mark.parametrize("key", [b"q", b"\x11"], ids=["q", "ctrl+q"])
def test_quit_during_run_stops_node_and_returns_fast(tmp_path, repo, key):  # noqa: F811 - fixture
    """E1/R4：真 pty 里跑一个 sleep 60 的 program 节点，按 q / ctrl+q：2 秒内回入口，节点进程已回收，
    结果行给 run_dir 与 resume 命令；入口 ctrl+q 退出后 stdout 恰好一行 JSON。"""
    from tests.interfaces.test_tui import _spawn_tty
    home, pid_file = tmp_path / "home", tmp_path / "slow.pid"
    (tmp_path / "slow.py").write_text(SLOW, encoding="utf-8")
    put(repo / "loops" / "slow.json", {
        "schema": "pulseloop.loop/2", "name": "slow", "edges": [],
        "nodes": {"nap": {"kind": "program", "timeout_seconds": 120,
                          "params": {"argv": [sys.executable, str(tmp_path / "slow.py"), str(pid_file)]}}}})
    proc, screen, out, marks = _spawn_tty(
        "-m", "pulseloop.interfaces.cli", "tui", cwd=repo, env={"HOME": str(home), "PULSELOOP_LOOPS": ""},
        steps=[(entry.HELLO, b""), (0.5, b"/slow\r"), ("选中 slow", b"\r"), (lambda _: pid_file.exists(), b""),
               (0.5, key), ("接着跑：pulseloop resume", b"\x11")], deadline=90)
    pid = int(pid_file.read_text())
    assert proc.returncode == 0, screen[-3000:]
    assert marks[5] - marks[4] < 2.5, marks                       # 按键后 2 秒内回到入口（含 0.05s 轮询）
    assert not _alive(pid)                                         # 节点进程已回收，没有孤儿
    lines = out.splitlines()
    assert len(lines) == 1, out
    resp = json.loads(lines[0])
    assert resp["ok"] is True and resp["result"] == {"mode": "entry", "argv": [], "exit_code": 0}
    assert "Traceback" not in screen and "NoMatches" not in screen

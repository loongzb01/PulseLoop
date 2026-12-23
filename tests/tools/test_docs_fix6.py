"""docs-fix6（第六轮 S 线）的规则与文档回归：每条都把文档写的话和实现的行为对上，不改运行行为。"""
import ast
import asyncio
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import types as pytypes
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BOOT = "import sys; from pulseloop.interfaces.cli import main; sys.exit(main())"


def read(rel):
    return (REPO / rel).read_text(encoding="utf-8")


def rule(number):
    return next(line for line in read("ARCHITECTURE.md").splitlines() if line.startswith(f"| R{number} |"))


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}).stdout.strip()


def readme_section(number):
    text = read("README.zh-CN.md")
    return text.split(f"## {number}.", 1)[1].split("\n## ", 1)[0]


def bash_blocks(text):
    return [line for block in re.findall(r"```bash\n(.*?)```", text, re.S) for line in block.strip().splitlines()]


# ---- F-03（= G-01）：README 的常规清理不删未发布成果所在的 pl/ 分支 ----

@pytest.mark.integration
def test_f03_readme_regular_cleanup_keeps_unpublished_pl_branch(tmp_path):
    """F-03：照 README §8 的常规清理步骤（"全部痕迹"段之前的命令）做完，已结束、未并入 main 的 pl/ 分支还在。
    修前 §8 只有 rm -rf .pulseloop / worktree prune / 强删全部 pl/ 三步，这个分支会被删掉。"""
    section = readme_section(8)
    regular, _, wipe = section.partition("全部痕迹")
    steps = bash_blocks(regular)
    assert steps and all(step.startswith("pulseloop gc ") for step in steps), steps
    assert any("--apply" in step for step in steps) and any("--apply" not in step for step in steps)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "-c", "user.email=s@example.invalid", "-c", "user.name=s", "commit", "-qm", "base", "--allow-empty")
    git(repo, "switch", "-qc", "pl/calc/finished")
    git(repo, "-c", "user.email=s@example.invalid", "-c", "user.name=s", "commit", "-qm", "accepted", "--allow-empty")
    git(repo, "switch", "-q", "main")
    tip = git(repo, "rev-parse", "pl/calc/finished")
    env = {**os.environ, "PYTHONPATH": str(REPO / "src"), "HOME": str(tmp_path / "home"),
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for step in steps:
        argv = step.split()[1:]
        proc = subprocess.run([sys.executable, "-c", BOOT, *argv], cwd=repo, env=env, capture_output=True, text=True,
                              timeout=120)
        assert proc.returncode == 0, proc.stdout + proc.stderr
    assert git(repo, "rev-parse", "pl/calc/finished") == tip
    # The public guide documents ordinary GC only. Never recommend force deletion.
    assert "git branch -D" not in section and "rm -rf" not in section
    assert "未发布成果" in section


# ---- F-13：README 让人按 loop 实际声明的变量表填写 ----

@pytest.mark.fast_contract
def test_f13_readme_tui_start_matches_entry_screen_for_loop_without_vars(tmp_path, monkeypatch):
    """F-13：README 例子里的 calc_power 没有声明变量；TUI 入口选中后显示的提示与 README 引的原话一致，空行直接起跑。
    修前 README 让人输入 task=…，入口回"calc_power 没有变量 'task'"。"""
    from tests.services.services_helpers import emit_params
    from pulseloop.interfaces.tui.entry import EntryApp
    section = readme_section(5)
    assert "task=" not in section and "task 是" not in section
    quoted = re.search(r'屏幕显示"([^"]+)"时', section)
    assert quoted, section
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PULSELOOP_LOOPS", raising=False)
    loop = {"schema": "pulseloop.loop/2", "name": "calc_power",
            "nodes": {"step": {"kind": "program", "params": emit_params([{"done": True}]), "timeout_seconds": 30}},
            "edges": []}
    path = home / ".pulseloop" / "loops" / "calc_power.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(loop), encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()

    async def send(app, pilot, text):
        app.query_one("#cmd").value = text
        await pilot.press("enter")
        await pilot.pause()

    async def scenario():
        app = EntryApp(cwd=work)
        async with app.run_test(size=(160, 50)) as pilot:
            await send(app, pilot, "/calc_power")
            assert quoted.group(1) in app.lines
            await send(app, pilot, "")
        return app
    app = asyncio.run(scenario())
    assert app.return_value == {"path": str(path), "vars": {}}


# ---- G-02：R21 写的三个脱敏边界与实现一致 ----

@pytest.mark.fast_contract
def test_g02_r21_redaction_boundaries_match_runtime():
    """G-02（含 C-10）：R21 说短于 8 字符的值、宿主基线变量不脱敏，实现正是如此；根 AGENTS 规矩 7 指向 R21。"""
    from pulseloop.runtime.support import redact
    from pulseloop.runtime.supervisor import BASELINE_NAMES
    r21 = rule(21)
    assert "短于 8 字符" in r21 and "变更文件名" in r21 and "日志只记 digest" not in r21
    assert redact("x" * 7, {"DEMO": "x" * 7}) == "x" * 7
    assert redact("x" * 8, {"DEMO": "x" * 8}) != "x" * 8
    listed = re.search(r"宿主基线变量（([^）]+)）", r21).group(1).removesuffix(" 等").split("、")
    assert listed and set(listed) <= BASELINE_NAMES
    for name in listed:
        value = "/a/long/host/value"
        assert redact(value, {name: value}) == value, name
    seven = next(line for line in read("AGENTS.md").splitlines() if line.startswith("7. "))
    assert "R21" in seven and "只记 digest" in seven


# ---- G-03：R36 分清快进与非快进 ----

@pytest.mark.integration
def test_g03_non_fast_forward_publish_gives_target_an_unchecked_merge_commit(tmp_path):
    """G-03：默认只许快进，目标得到的就是接纳过的提交；允许非快进时目标得到两个父提交的合并提交，不是接纳过的那个。"""
    from pulseloop.runtime import workspace
    r36 = rule(36)
    assert "默认只许快进" in r36 and "允许非快进时目标得到未经本轮检查的合并提交" in r36
    repo = tmp_path / "repo"
    repo.mkdir()
    ident = ["-c", "user.email=s@example.invalid", "-c", "user.name=s"]
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    git(repo, "add", "a.txt")
    git(repo, *ident, "commit", "-qm", "base")
    git(repo, "branch", "ff")
    git(repo, "branch", "merge")
    git(repo, "switch", "-qc", "accepted")
    (repo / "b.txt").write_text("b\n")
    git(repo, "add", "b.txt")
    git(repo, *ident, "commit", "-qm", "accepted")
    accepted = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "merge")
    (repo / "c.txt").write_text("c\n")
    git(repo, "add", "c.txt")
    git(repo, *ident, "commit", "-qm", "moved on")
    git(repo, "switch", "-q", "main")
    fast = asyncio.run(workspace.publish(repo, accepted, "ff"))
    assert fast["commit"] == accepted == git(repo, "rev-parse", "ff")
    with pytest.raises(workspace.PublishError):
        asyncio.run(workspace.publish(repo, accepted, "merge"))
    merged = asyncio.run(workspace.publish(repo, accepted, "merge", ff_only=False))
    assert merged["commit"] != accepted and merged["commit"] == git(repo, "rev-parse", "merge")
    assert git(repo, "show", "-s", "--format=%P", merged["commit"]).split()[1] == accepted


# ---- G-04：R53 的独立运行器只覆盖 MCP 与 CLI --detach ----

@pytest.mark.integration
def test_g04_cli_foreground_run_stays_in_process_and_detach_spawns_runner(tmp_path, monkeypatch, capsys):
    """G-04：CLI 前台 run --wait 不起独立运行器（随当前进程跑完）；--detach 才交给 services.detach.spawn。"""
    from tests.services.services_helpers import emit_params
    from pulseloop.interfaces import cli
    from pulseloop.services import detach
    r53 = rule(53)
    assert "MCP 与 CLI --detach 由独立运行器跑" in r53 and "CLI 前台运行随当前进程" in r53
    config = __import__("tomllib").loads((REPO / "pyproject.toml").read_text())["project"]["entry-points"]
    from importlib.metadata import EntryPoint
    monkeypatch.setattr("pulseloop.runtime.support.entry_points",
                        lambda *, group, name: [EntryPoint(name=name, value=config[group][name], group=group)]
                        if name in config.get(group, {}) else [])
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    git(repo, "add", "a.txt")
    git(repo, "-c", "user.email=s@example.invalid", "-c", "user.name=s", "commit", "-qm", "base")
    loop = {"schema": "pulseloop.loop/2", "name": "fg",
            "nodes": {"step": {"kind": "program", "params": emit_params([{"done": True}]), "timeout_seconds": 30}},
            "edges": []}
    path = tmp_path / "fg.json"
    path.write_text(json.dumps(loop), encoding="utf-8")
    spawned = []

    def spawn(run_dir, request):
        spawned.append(request["op"])
        raise OSError("测试里不起独立运行器")
    monkeypatch.setattr(detach, "spawn", spawn)
    code = cli.main(["run", "--loop", str(path), "--repo", str(repo), "--run-root", str(tmp_path / "runs"), "--wait"])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0 and out["ok"] and out["result"]["status"] == "success" and spawned == []
    code = cli.main(["run", "--loop", str(path), "--repo", str(repo), "--run-root", str(tmp_path / "runs2"), "--detach"])
    capsys.readouterr()
    assert code != 0 and spawned == ["run"]


# ---- G-05：R66 的两次人确认只在交互流程里 ----

class _Tty(io.StringIO):
    def isatty(self):
        return True


class _Pipe(io.StringIO):
    def isatty(self):
        return False


@pytest.mark.fast_contract
@pytest.mark.parametrize("args,stdin,interactive", [
    (["--auto"], _Tty, False), ([], _Pipe, False), ([], _Tty, True)])
def test_g05_cli_create_confirms_only_when_interactive(tmp_path, monkeypatch, capsys, args, stdin, interactive):
    """G-05：CLI create 只在终端且没写 --auto 时把确认回调交给创建流程；--auto 与非终端输入是全自动入口。"""
    from pulseloop.interfaces import cli, creator
    r66 = rule(66)
    assert "两次确认是交互流程（MCP、交互式 CLI）的保证" in r66 and "CLI --auto 与非终端输入明示全自动" in r66
    seen = {}

    async def fake_create(description, **kw):
        seen.update(confirm=kw.get("confirm"), answer=kw.get("answer"))
        return pytypes.SimpleNamespace(ok=False, loop=None, spec=None, turns=0, usage={}, transcript=[],
                                       reason="CANCELLED")
    monkeypatch.setattr(creator, "create", fake_create)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only-not-a-key")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sys, "stdin", stdin(""))
    cli.main(["create", "搭个小 loop", "--loop", str(tmp_path / "loop.json"), *args])
    capsys.readouterr()
    assert (seen["confirm"] is not None) is interactive and (seen["answer"] is not None) is interactive


# ---- G-06：R9 的三类登记义务 ----

@pytest.mark.fast_contract
def test_g06_r9_registration_duties_match_checker():
    """G-06：allowed 内的跨层 import 不登记（services/rounds.py 直接 import kernel，components.yaml 没有它的例外）；
    只有静态 exceptions 查过期，dynamic_imports 与 ownership_exceptions 只查文件存在与理由。"""
    import yaml
    r9 = rule(9)
    assert "allowed 内的依赖不登记" in r9 and "exceptions 并查过期" in r9 and "不查过期" in r9
    reg = yaml.safe_load(read("docs/architecture/components.yaml"))
    imports = [n for n in ast.walk(ast.parse(read("src/pulseloop/services/rounds.py")))
               if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("pulseloop.kernel")]
    assert imports and "kernel" in next(x for x in reg["layers"] if x["id"] == "services")["allowed"]
    assert not any(x.get("file") == "src/pulseloop/services/rounds.py" for x in reg.get("exceptions") or [])
    sys.path.insert(0, str(REPO / "tools"))
    try:
        import check_layers
    finally:
        sys.path.remove(str(REPO / "tools"))

    def errors(extra):
        found = []
        check_layers.check_imports(REPO, {**reg, **{k: list(reg.get(k) or []) + v for k, v in extra.items()}}, found)
        return found
    assert errors({}) == []                                   # 只读真实源码，不写文件
    stale = errors({"exceptions": [{"file": "src/pulseloop/services/gc.py", "imports": ["kernel.state"], "reason": "过期"}]})
    assert any("过期登记" in e and "services/gc.py" in e for e in stale)
    assert errors({"dynamic_imports": [{"file": "src/pulseloop/services/gc.py", "reason": "gc.py 没有动态导入"}],
                   "ownership_exceptions": [{"file": "src/pulseloop/kernel/graph.py", "rules": ["events_log_owner"],
                                             "reason": "graph.py 不碰日志"}]}) == []


# ---- G-07：R81 的三个校验边界 ----

@pytest.mark.fast_contract
def test_g07_r81_validation_boundaries(tmp_path, monkeypatch):
    """G-07：每次追加请求校验一次传入的事件（重复追加也校验、非法的重复被拒）；持锁者读自己追加过的不再校验；
    重开日志整份校验一次。"""
    from pulseloop.kernel import store
    r81 = rule(81)
    assert "每次追加请求校验一次传入的事件（重复追加也校验）" in r81 and "重开日志整份校验一次" in r81
    fixture = REPO / "evals/fixtures/coding_loop"
    loop = json.loads((fixture / "loop.json").read_text(encoding="utf-8"))
    first = json.loads((fixture / "events.jsonl").open(encoding="utf-8").readline())
    calls = []
    original = store._check_event
    monkeypatch.setattr(store, "_check_event", lambda ev, where: (calls.append(where), original(ev, where))[1])
    with store.Store.create(tmp_path, loop, first["run_id"]) as s:
        assert s.append(first) == s.append(first) == 1 and len(calls) == 2
        with pytest.raises(store.StoreError):
            s.append(dict(first, ts=None))
        calls.clear()
        assert len(s.read_events()) == 1 and calls == []
        run_dir = s.dir
    calls.clear()
    with store.Store.open(run_dir) as again:
        assert len(calls) == 1
        again.read_events()
        assert len(calls) == 1


# ---- G-13：每条 R 的验证列指向的测试都存在 ----

@pytest.mark.fast_contract
def test_g13_every_verify_column_reference_exists():
    """G-13：ARCHITECTURE 验证列里的测试目录、测试文件（含省掉 tests/<层>/ 的写法）与测试名都存在；
    只能人审的子句写"人审"，不指向只查措辞的测试（R11、R65 不再指 test_docs_fix4 的文案断言）。"""
    files = {}
    for path in (REPO / "tests").rglob("test_*.py"):
        files.setdefault(path.name, []).append(path)
    checked, missing = 0, []
    rows = [line for line in read("ARCHITECTURE.md").splitlines() if re.match(r"\| R\d+ \|", line)]
    assert len(rows) == 81
    for line in rows:
        number = line.split("|")[1].strip()
        verify = line.rstrip(" |").rpartition(" | ")[2]
        for part in verify.split("；"):
            for d in re.findall(r"(?<![\w/])(tests/[a-z]+)(?![\w/.])", part):
                checked += 1
                (REPO / d).is_dir() or missing.append((number, d))
            found = re.search(r"((?:tests/[a-z]+/)?(test_\w+\.py))", part)
            if not found:
                continue
            checked += 1
            if found[1].startswith("tests/"):
                path = REPO / found[1]
            else:   # 省掉 tests/<层>/ 的写法要求文件名在 tests/ 下唯一
                path = files[found[2]][0] if len(files.get(found[2], [])) == 1 else None
            if path is None or not path.is_file():
                missing.append((number, found[1]))
                continue
            defined = {n.name for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
            for name in re.findall(r"(?:::|[：、])(test_\w+)(?!\.py)", part):
                checked += 1
                name in defined or missing.append((number, f"{found[2]}::{name}"))
    assert missing == [] and checked >= 80
    for number in (11, 65):
        assert "test_docs_fix4" not in rule(number).rpartition(" | ")[2]
    for number in (11, 75, 78, 80, 81):
        assert "人审" in rule(number).rpartition(" | ")[2], number


# ---- F-15（= G-10）：docs/local.md 写的家目录变量就是 gc 与运行器认的 ----

@pytest.mark.fast_contract
def test_f15_local_md_backend_homes_match_backend_home():
    """F-15：三个后端各自的 PULSELOOP_*_HOME 都写在 docs/local.md；默认位置与覆盖规则与 backend_home 一致。"""
    from pulseloop.runtime.backends.base import backend_home
    local = read("docs/local.md")
    row = next(line for line in local.splitlines() if line.startswith("| `~/.pulseloop/kimi/`"))
    for backend in ("kimi", "opencode", "commandcode"):
        variable = f"PULSELOOP_{backend.upper()}_HOME"
        assert f"`{variable}`" in row and f"`~/.pulseloop/{backend}/`" in row
        assert backend_home(backend, {"HOME": "/u"}, {}, "/w") == f"/u/.pulseloop/{backend}"
        assert backend_home(backend, {"HOME": "/u"}, {variable: "rel"}, "/w") == "/w/rel"
    assert "相对路径按当前目录解析" in row
    assert "kimi、opencode 按 `~/.pulseloop/<后端>/` 找" not in row

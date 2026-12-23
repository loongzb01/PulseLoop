import asyncio
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from pulseloop.authoring import catalog, programs
from pulseloop.interfaces import cli, commands, creation, creator
from pulseloop.interfaces.mcp import PulseLoopMCP, create_server
from pulseloop.interfaces.tui import __main__ as tui, render
from pulseloop.interfaces.tui.app import PulseApp
from pulseloop.kernel.state import fold
from pulseloop.services import detach
from pulseloop.services.run import RunOptions, run
from tests.authoring.test_compile import spec, step
from tests.services.services_helpers import hold_until_released, read_events, repo  # noqa: F401
from tests.services.test_fix7_simulate import program_definition, program_loop


ROOT = Path(__file__).resolve().parents[2]


def cli_call(capsys, *args):
    rc = cli.main(list(args))
    return rc, json.loads(capsys.readouterr().out)


def test_mcp_simulation_matches_saved_cli_and_local_program_run(tmp_path, repo, monkeypatch, capsys):
    home, assets = tmp_path / "cwd", tmp_path / "assets"
    home.mkdir()
    assets.mkdir()
    (assets / "p.node.yaml").write_text(json.dumps(program_definition()))
    (home / "p.node.yaml").write_text(json.dumps(program_definition(flag=True)))
    monkeypatch.chdir(home)
    target = tmp_path / "other" / "loop.json"
    target.parent.mkdir()

    async def scenario():
        server = create_server()
        assert (await server.execute("catalog", {"dir": str(assets)}))["ok"]
        draft = spec(
            step("p", "program", program={"node_file": "p.node.yaml"}),
            step("left", "notify", ends="failure",
                 after=[{"step": "p", "when": {"field": "flag", "equals": False}}]),
            step("right", "notify", ends="success",
                 after=[{"step": "p", "when": {"field": "flag", "equals": True}}]),
        )
        checked = await server.execute("design_check", {"draft": draft})
        assert checked["ok"], checked
        confirmed = await server.execute("confirm_spec", {"digest": checked["result"]["digest"]})
        assert confirmed["ok"], confirmed
        for hole in confirmed["result"]["holes"]:
            value = hole["prefill"]
            if isinstance(value, str) and "<待填写>" in value:
                value = "输出结果"
            filled = await server.execute("fill", {"node": hole["node"], "path": hole["path"], "value": value})
            assert filled["ok"], filled
        assert (await server.execute("validate", {}))["ok"]
        before = await server.execute("simulate", {})
        assert (await server.execute("readback", {}))["ok"]
        assert (await server.execute("save", {"path": str(target)}))["ok"]
        assert json.loads(target.read_text())["nodes"]["p"]["params"]["node_file"] == "../assets/p.node.yaml"
        after = await server.execute("simulate", {})
        observed = await run(target, RunOptions(repo=repo, run_root=tmp_path / "runs", cleanup=True))
        events = read_events(observed.run_dir)
        finished = {e["node"]: e["payload"]["result"]["output"] for e in events if e["type"] == "node_finished"}
        assert finished["p"] == {"flag": False} and "left" in finished and "right" not in finished
        return before["result"], after["result"], observed.status

    before, after, live = asyncio.run(scenario())
    code, result = cli_call(capsys, "simulate", "--loop", str(target))
    assert code == 0
    assert before["status"] == after["status"] == result["result"]["status"] == live == "failure"
    assert before["path"] == after["path"] == result["result"]["path"]
    assert before["problems"] == after["problems"] == []


def test_cli_does_not_suggest_running_an_unverified_external_program(tmp_path, capsys):
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(program_loop()))
    rc, response = cli_call(capsys, "simulate", "--loop", str(path))
    assert rc == 0 and response["result"]["problems"][0]["unverified"]
    assert shlex.split(response["next"][0]["command"]) == ["explain", "--loop", str(path)]


def test_cli_preserves_claimed_pid_exception(tmp_path, monkeypatch):
    outcome = {"status": "invalid", "errors": [{"code": "EXCEPTION", "message": "injected"}]}
    monkeypatch.setattr(detach, "claimed", AsyncMock(return_value=detach.Claim("claimed", outcome)))
    got = cli._claimed_outcome({"exited": False, "outcome": None}, object(), tmp_path, str(tmp_path))
    assert got == outcome
    assert "injected" in detach.exception_warning(got, {"seq": 2, "status": "running"}, 1, tmp_path)


def test_cli_detach_reports_claimed_exception_before_first_event(tmp_path, monkeypatch):
    path = tmp_path / "loop.json"
    loop = program_loop()
    outcome = {"status": "invalid", "errors": [{"code": "EXCEPTION", "message": "before event", "at": "", "fix": ""}]}
    handle = detach.Spawned(tmp_path, Process(987, 1))
    monkeypatch.setattr(detach, "spawn", lambda *_: handle)
    monkeypatch.setattr(detach, "until_stop", AsyncMock(return_value={"outcome": None, "exited": False}))
    monkeypatch.setattr(detach, "claimed", AsyncMock(return_value=detach.Claim("claimed", outcome)))
    result = cli._detach_run(path, loop, {"repo": str(tmp_path)}, {}, None)
    assert not result["ok"] and result["errors"] == outcome["errors"]


class Process:
    def __init__(self, pid, exit_code=None):
        self.pid, self.exit_code = pid, exit_code

    def poll(self):
        return self.exit_code


def runner_tools():
    server = object.__new__(PulseLoopMCP)
    server.runners = {}
    return server


@pytest.mark.parametrize("exit_code", [None, "RUN_DIR_LOCKED", "EXCEPTION"])
def test_launch_only_reports_progress_for_its_own_claim(tmp_path, monkeypatch, exit_code):
    server = runner_tools()
    handle = detach.Spawned(tmp_path, Process(222))
    stale = detach.Spawned(tmp_path / "old", Process(111, 0))
    server.runners[str(stale.run_dir)] = stale
    (tmp_path / detach.RUNNER_LOG).write_text(f"{detach.LOCKED}111\n")

    async def observe(*args, **kwargs):
        # Another PID has claimed the run directory and its events are visible first.
        if exit_code:
            outcome = {"pid": handle.pid, "status": "invalid",
                       "errors": [{"code": exit_code, "message": "启动失败", "at": "", "fix": ""}]}
            with (tmp_path / detach.RUNNER_LOG).open("a") as log:
                log.write(detach.OUTCOME + json.dumps(outcome) + "\n")
            handle.proc.exit_code = 1
        return {"exited": False, "outcome": None, "progress": {"status": "running", "seq": 20}}

    monkeypatch.setattr(detach, "spawn", lambda *_: handle)
    monkeypatch.setattr(detach, "until_stop", observe)
    monkeypatch.setattr(server, "report", AsyncMock())
    response = asyncio.run(server.launch(tmp_path, {}, None, wait=0))
    server.report.assert_not_awaited()
    assert str(stale.run_dir) not in server.runners
    if exit_code is None:
        assert response["result"] == {"status": "starting", "run_dir": str(tmp_path), "pid": 222, "lines": [], "seq": 0}
        assert "认领" in response["next"][0]["why"]
        assert server.runners[str(tmp_path)] is handle
    else:
        assert response["errors"][0]["code"] == exit_code
        assert str(tmp_path) not in server.runners


@pytest.mark.parametrize("replaced", [False, True])
def test_wait_removes_exited_handle_by_identity(tmp_path, monkeypatch, replaced):
    server = runner_tools()
    old, new = (detach.Spawned(tmp_path, Process(pid)) for pid in (111, 222))
    server.runners[str(tmp_path)] = old

    async def observe(run_dir, since, wait, sp, *, handover):
        assert sp is old and handover == 0
        old.proc.exit_code = 0
        if replaced:
            server.runners[str(run_dir)] = new
        return {"exited": True, "outcome": None, "progress": {"lines": ["终态"], "seq": 8},
                "view": {"status": "success", "warning": None, "stop_reason": None,
                         "reason": None, "pause": None, "seq": 8}}

    monkeypatch.setattr(detach, "until_stop", observe)
    response = asyncio.run(server.wait_tool(tmp_path, 0, 0))
    assert response["result"]["status"] == "success"
    assert response["result"]["lines"] == ["终态"]
    assert server.runners.get(str(tmp_path)) is (new if replaced else None)


def test_tui_program_limit_independent_of_cwd(tmp_path, monkeypatch):
    actual, other = tmp_path / "actual", tmp_path / "other"
    actual.mkdir()
    other.mkdir()
    (actual / "p.node.yaml").write_text(json.dumps(program_definition()))
    (other / "p.node.yaml").write_text(json.dumps(program_definition(timeout=91)))
    target = actual / "loop.json"
    target.write_text(json.dumps(program_loop()))

    async def label():
        app = PulseApp("design", loop_path=target, by="probe")
        await app._start()
        assert not app.errors and not app.fatal
        return app.explained["nodes"][0]["text"]

    monkeypatch.chdir(actual)
    first = asyncio.run(label())
    monkeypatch.chdir(other)
    second = asyncio.run(label())
    assert first == second and "最长跑 7 秒" in second


def test_tui_header_at_pause_answer_and_resume():
    fixture = ROOT / "evals" / "fixtures" / "coding_loop" / "real_run"
    loop = json.loads((fixture / "loop.json").read_text())
    events = [json.loads(x) for x in (fixture / "events.jsonl").read_text().splitlines()]
    i = next(i for i, ev in enumerate(events) if ev["type"] == "human_action")
    j = next(j for j in range(i + 1, len(events)) if events[j]["type"] == "resumed")
    headers = []
    for end in (i, i + 1, j + 1):
        prefix = events[:end]
        headers.append(render.header(loop, fold(prefix, loop=loop), prefix))
    assert headers[0].endswith("暂停等人")
    assert headers[1].endswith("回答已记录，等运行器接手")
    assert headers[2].endswith("运行中")


def test_tui_expert_event_rows_reused_during_follow_and_replay():
    app = PulseApp("design", by="probe")
    app.expert = True
    app.refresh_view = lambda: app.current()
    with patch.object(render, "payload_digest", wraps=render.payload_digest) as measured:
        for seq in range(1, 101):
            app._record({"seq": seq, "type": "run_started", "ts": "2026-10-10T00:00:00Z",
                         "because": "事件", "payload": {"num": seq}}, render.BLANK)
        app.cursor = 20
        snapshot = app.current().events
        app.expert = False
        app.current()
        app.expert, app.cursor = True, None
        assert len(app.current().events) == 200
        assert measured.call_count == 100
    assert snapshot == render.event_rows(app.events[:20], expert=True)


def test_tui_obsolete_propagates_transitively_in_one_edge_scan():
    class Edges(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    edges = Edges([{"from": a, "to": b} for a, b in [("a", "b"), ("b", "d"), ("a", "c"), ("c", "d"),
                                                    ("d", "e"), ("d", "f")]])
    nodes = {"a": {"status": "finished", "since": 5, "retry_seq": 10},
             "b": {"status": "finished", "since": 11, "retry_seq": 12},
             "c": {"status": "failed", "since": 3},
             "d": {"status": "finished", "since": 11},
             "e": {"status": "finished", "since": 12},
             "f": {"status": "skipped", "last_result": {"kind": "program"}}}
    state = SimpleNamespace(nodes={"main": nodes}, branch="main", pause=None)
    order = [(i, nid) for i, nid in enumerate(nodes, 1)]
    rows = render.node_rows({"edges": edges}, order, state)
    assert [nid for nid, row in zip(nodes, rows) if "作废" in row] == ["c", "d", "f"]
    assert edges.scans == 1


def test_cli_init_next_is_executable_and_scoped_to_nondefault_path(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    blank = "空 草稿.json"
    code, response = cli_call(capsys, "init", "empty", "--loop", blank)
    assert code == 0 and response["next"][0]["command"] == "catalog"
    assert cli_call(capsys, *shlex.split(response["next"][0]["command"]))[0] == 0

    target = "目录 '含，逗号' 草稿.json"
    code, response = cli_call(capsys, "init", "filled", "--template", "pipeline", "--loop", target)
    assert code == 0
    argv = shlex.split(response["next"][0]["command"])
    assert argv == ["validate", "--loop", target]
    assert cli_call(capsys, *argv)[0] == 0
    assert not Path("loop.json").exists()


def test_catalog_skipped_shape_and_model_parameter_help(tmp_path, capsys):
    (tmp_path / "bad.node.yaml").write_text("node_id: p\n")
    code, response = cli_call(capsys, "catalog", "--dir", str(tmp_path))
    assert code == 0
    data = response["result"]
    returns = next(c["returns"] for c in cli.all_commands() if c["name"] == "catalog")
    assert "skipped?" in returns and len(data["skipped"]) == 1
    parameters = {p["name"]: p for p in data["nodes"]["model"]["params"]}
    assert parameters["web_search"]["type"] == "object" and "max_calls" in parameters["web_search"]["help"]
    assert all(word in parameters["effort"]["help"] for word in ("backend", "provider"))
    assert "只配 backend" not in creator.DESIGN_GUIDE and "with.web_search" in creator.DESIGN_GUIDE


def test_creation_validation_caches_files_and_schema_until_call_returns(tmp_path):
    path = tmp_path / "p.node.yaml"
    doc = program_definition()
    doc["params_schema"] = {"type": "object", "properties": {"n": {"type": "integer"}}}
    path.write_text(json.dumps(doc))
    (tmp_path / "alias.node.yaml").symlink_to(path)
    loop = program_loop()
    loop["nodes"]["p"]["idle_timeout_seconds"] = 5
    loop["nodes"]["left"] = {"kind": "program", "params": {"node_file": "./alias.node.yaml", "args": {"n": "text"}},
                            "idle_timeout_seconds": 6, "ends": "failure"}
    with (patch.object(programs, "load_yaml", wraps=programs.load_yaml) as loaded,
          patch.object(programs.ParamsValidator, "check_schema", wraps=programs.ParamsValidator.check_schema) as checked):
        errors = creation.validate(loop, [], [], tmp_path)
        assert [(e["code"], e["at"]) for e in errors] == [("PROGRAM_ARGS", "/nodes/left/params/args/n")]
        assert loaded.call_count == checked.call_count == 1
        doc["params_schema"]["properties"]["n"]["type"] = "string"
        doc["timeout_seconds"] = 5
        path.write_text(json.dumps(doc))
        errors = creation.validate(loop, [], [], tmp_path)
        assert [(e["code"], e["at"]) for e in errors] == [("IDLE_OVER_TIMEOUT", "/nodes/left/idle_timeout_seconds")]
        assert loaded.call_count == checked.call_count == 2


def test_notify_validate_discovers_only_channels(tmp_path, capsys, monkeypatch):
    from importlib.metadata import entry_points
    from pulseloop.runtime import support
    groups = []

    def discover(*, group):
        groups.append(group)
        return entry_points(group=group)

    monkeypatch.setattr(support, "entry_points", discover)
    loop = {"schema": "pulseloop.loop/2", "name": "notify",
            "nodes": {"one": {"kind": "notify", "params": {"message": "done"}}}, "edges": []}
    path = tmp_path / "notify.json"
    path.write_text(json.dumps(loop))
    assert cli_call(capsys, "validate", "--loop", str(path))[0] == 0
    assert groups == ["pulseloop.channels"]


def test_cli_main_parses_default_commands_yaml_only_once(tmp_path, capsys, monkeypatch):
    file = tmp_path / "commands.yaml"
    file.write_bytes((ROOT / ".agent" / "commands.yaml").read_bytes())
    monkeypatch.setattr(catalog, "COMMANDS_FILE", file)
    with patch.object(yaml, "safe_load", wraps=yaml.safe_load) as read:
        assert cli_call(capsys, "init", "test", "--loop", str(tmp_path / "test.json"))[0] == 0
        assert cli_call(capsys, "help")[0] == 0
        assert read.call_count == 1


@pytest.mark.parametrize("harness", ["codex", "claude", "cursor"])
def test_mcp_print_config_is_exact_and_does_not_import_sdk(harness):
    code = """
import sys
from pulseloop.interfaces.cli import main
try:
    main(["mcp", "--print-config", sys.argv[1]])
except SystemExit as exc:
    if exc.code != 0:
        raise
assert not [name for name in sys.modules if name == "mcp" or name.startswith("mcp.")], list(sys.modules)
"""
    actual = subprocess.check_output([sys.executable, "-c", code, harness], text=True)
    command, args = sys.executable, ["-m", "pulseloop.interfaces.cli", "mcp"]
    env = {"PYTHONPATH": str(ROOT / "src")}
    if harness == "codex":
        expected = (f'[mcp_servers.pulseloop]\ncommand = {json.dumps(command)}\nargs = {json.dumps(args)}\n'
                    f'tool_timeout_sec = 660\n[mcp_servers.pulseloop.env]\nPYTHONPATH = {json.dumps(env["PYTHONPATH"])}\n')
    else:
        expected = json.dumps({"mcpServers": {"pulseloop": {"type": "stdio", "command": command, "args": args, "env": env}}},
                              ensure_ascii=False, indent=2) + "\n"
    assert actual == expected


def test_cli_parses_tui_only_once(tmp_path, capsys, monkeypatch):
    received = []
    monkeypatch.setattr(tui, "run_parsed", lambda args: received.append(args) or 0)
    with patch.object(tui, "parse", wraps=tui.parse) as parse:
        path = tmp_path / "loop.json"
        code, response = cli_call(capsys, "tui", "design", "--loop", str(path))
    assert code == 0 and parse.call_count == 1
    assert received[0].loop == str(path) and received[0].mode == "design"
    assert response["result"]["argv"] == ["design", "--loop", str(path)]


@pytest.mark.parametrize("path", ["./draft", "draft", "./a 'quoted' draft"])
def test_j2_next_keeps_local_file_with_or_without_shadow(tmp_path, monkeypatch, capsys, path):
    monkeypatch.chdir(tmp_path)
    code, reply = cli_call(capsys, "init", "source", "--template", "pipeline", "--loop", path)
    assert code == 0
    argv = shlex.split(reply["next"][0]["command"])
    assert argv == ["validate", "--loop", "./" + Path(path).name]
    assert cli_call(capsys, *argv)[0] == 0
    shadow = f"loops/{Path(path).name}.json"
    assert cli_call(capsys, "init", "empty", "--loop", shadow)[0] == 0
    assert cli_call(capsys, *argv)[0] == 0
    assert cli_call(capsys, "validate", "--loop", Path(path).name)[1]["errors"][0]["code"] == "EMPTY"


def test_j2_next_scopes_all_four_repair_steps(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = "./draft"
    Path(path).write_text(json.dumps({"schema": "pulseloop.loop/2", "name": "one",
        "nodes": {"a": {"kind": "agent", "params": {"task": "hi"}, "ends": "success"}}, "edges": [],
        "publish": {"to": "main", "require_human": True}}))
    rc, out = cli_call(capsys, "validate", "--loop", path)
    assert rc == 1
    steps = out["next"][0]["command"].split("，再 ")
    assert len(steps) == 4
    for step in steps:
        argv = shlex.split(step)
        assert argv[-2:] == ["--loop", path]
        assert cli_call(capsys, *argv)[0] == 0
    assert cli_call(capsys, "validate", "--loop", path)[0] == 0


def test_j2_validate_uses_original_path_before_file_cache(tmp_path):
    p = tmp_path / "p.node.yaml"
    p.write_text(json.dumps(program_definition()))
    (tmp_path / "alias.node.yaml").symlink_to(p)
    (tmp_path / "dir").mkdir()
    (tmp_path / "plain").touch()
    refs = ["p.node.yaml", "dir/../p.node.yaml", "alias.node.yaml",
            "missing/../p.node.yaml", "plain/../p.node.yaml", "p.node.yaml/"]
    loop = {"schema": "pulseloop.loop/2", "name": "files",
            "nodes": {f"n{i}": {"kind": "program", "params": {"node_file": ref}} for i, ref in enumerate(refs)},
            "edges": [{"from": f"n{i}", "to": f"n{i+1}"} for i in range(len(refs) - 1)]}
    with (patch.object(programs, "load_yaml", wraps=programs.load_yaml) as loads,
          patch.object(programs.ParamsValidator, "check_schema", wraps=programs.ParamsValidator.check_schema) as checks):
        errors = creation.validate(loop, [], [], tmp_path)
    assert [(e["code"], e["at"]) for e in errors] == [
        ("NODE_FILE", "/nodes/n3/params/node_file"), ("NODE_FILE", "/nodes/n4/params/node_file"),
        ("NODE_FILE", "/nodes/n5/params/node_file")]
    assert loads.call_count == checks.call_count == 1


def test_j2_specs_return_owns_commands_and_nested_arguments(tmp_path, capsys):
    first = commands.specs()
    first["init"]["args"][0]["name"] = "poison"
    first.pop("init")
    assert commands.specs()["init"]["args"][0]["name"] == "name"
    assert commands.parse("init valid") == ("init", {"name": "valid"})
    rc, out = cli_call(capsys, "init", "draft", "--loop", str(tmp_path / "draft.json"))
    assert rc == 0 and out["result"]["name"] == "draft"
    custom = {"local": {"name": "local", "args": []}}
    assert commands.parse("local", commands=custom) == ("local", {})
    with pytest.raises(commands.CommandError) as caught:
        commands.parse("init draft", commands={})
    assert caught.value.error["code"] == "UNKNOWN_COMMAND"


def test_j2_idle_server_reaps_two_real_children_without_wait(tmp_path, repo, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path, gate = tmp_path / "loop.json", tmp_path / "go"
    argv = [sys.executable, "-c", hold_until_released() + "print('{}')", str(gate)]
    path.write_text(json.dumps({"schema": "pulseloop.loop/2", "name": "idle",
                               "nodes": {"a": {"kind": "program", "timeout_seconds": 45, "params": {"argv": argv}}},
                               "edges": []}))

    async def scenario():
        server = create_server()
        async def start(run_id):
            out = await server.execute("run", {"loop": str(path), "repo": str(repo), "run_root": str(tmp_path / "runs"),
                                               "run_id": run_id, "wait": 0})
            assert out["ok"], out
            return Path(out["result"]["run_dir"])

        dirs = await asyncio.gather(start("one"), start("two"))
        handles = [server.runners[str(d)] for d in dirs]
        gate.touch()
        try:
            async with asyncio.timeout(30):
                while server.runners:
                    await asyncio.sleep(.05)
            for directory, handle in zip(dirs, handles):
                assert read_events(directory)[-1]["type"] == "run_finished"
                assert handle.proc.stdin.closed and handle.proc.stdout is None and handle.proc.stderr is None
                assert handle.proc not in detach._children
                assert handle.proc.returncode is not None
                with pytest.raises(ChildProcessError):
                    os.waitpid(handle.pid, os.WNOHANG)
                ps = subprocess.run(["ps", "-o", "stat=", "-p", str(handle.pid)], capture_output=True, text=True)
                assert ps.returncode == 1 and not ps.stdout.strip()
        finally:
            for handle in handles:
                handle.proc.wait(timeout=45)

    asyncio.run(scenario())


def test_j2_exit_callback_closes_leftover_pipe_and_keeps_replacement(tmp_path):
    server = runner_tools()
    key = str(tmp_path)
    replacement = detach.Spawned(tmp_path, Process(222))
    server.runners[key] = replacement
    with subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
        old = detach.Spawned(tmp_path, proc)
        assert proc.wait(timeout=10) == 0 and not proc.stdin.closed
        server._poll_runner(key, old)
        assert proc.stdin.closed and server.runners[key] is replacement


@pytest.mark.parametrize("leaf", ["draft", "a 'quoted' draft"])
@pytest.mark.parametrize("shadow", [False, True], ids=["no-registry-entry", "shadowed"])
@pytest.mark.parametrize(("entry", "end", "following"), [
    ("explain", "success", "validate"),
    ("simulate", "failure", "explain"),
    ("simulate", "success", "run"),
])
def test_j3_replay_next_uses_original_loop(cli, repo, leaf, shadow, entry, end, following):
    original = {"schema": "pulseloop.loop/2", "name": "original", "edges": [],
                "nodes": {"first": {"kind": "notify", "params": {"message": "original"}, "ends": end}}}
    (repo / leaf).write_text(json.dumps(original))
    if shadow:
        registry = repo / "loops"
        registry.mkdir()
        other = {"schema": "pulseloop.loop/2", "name": "shadow", "edges": [{"from": "a", "to": "b"}],
                 "nodes": {"a": {"kind": "notify", "params": {"message": "a"}},
                           "b": {"kind": "notify", "params": {"message": "b"}, "ends": "failure"}}}
        (registry / f"{leaf}.json").write_text(json.dumps(other))

    initial = cli(entry, "--loop", f"./{leaf}", cwd=repo)
    assert initial.code == 0 and initial.json["summary"]["nodes"] == 1
    if entry == "simulate":
        assert initial.json["result"]["status"] == end
    item, = initial.json["next"]
    argv = shlex.split(item["command"])
    assert argv[0] == following
    replay = cli(*argv, cwd=repo)
    assert replay.code == 0 and replay.json["summary"]["nodes"] == 1, replay.json
    result = replay.json["result"]
    if following == "validate":
        assert result == {"valid": True}
    elif following == "explain":
        assert [n["node"] for n in result["nodes"]] == ["first"]
    else:
        events = read_events(Path(result["run_dir"]))
        assert events[0]["type"] == "run_started" and events[0]["payload"]["loop_name"] == "original"
        assert events[-1]["type"] == "run_finished" and events[-1]["payload"]["status"] == "success"


def test_j3_create_and_recompile_next_reference_saved_file(tmp_path, monkeypatch, capsys):
    from tests.authoring.test_compile import spec, step
    from tests.interfaces.test_create import Scripted, _design, _patch

    monkeypatch.chdir(tmp_path)
    draft = spec(step("report", "notify"))
    _patch(monkeypatch, Scripted([_design(draft), {"fills": [
        {"node": "report", "path": "params.message", "value": "done"}], "done": True}]))
    target = "./fresh draft"
    rc, created = cli_call(capsys, "create", "报告", "--auto", "--loop", target)
    assert rc == 0, created
    assert [shlex.split(n["command"]) for n in created["next"]] == [
        ["tui", "design", "--loop", target], ["run", "--loop", target, "--repo", "."]]
    rc, rebuilt = cli_call(capsys, "recompile", "--loop", target)
    assert rc == 0, rebuilt
    assert [shlex.split(n["command"]) for n in rebuilt["next"]] == [
        ["simulate", "--loop", target], ["tui", "design", "--loop", target]]
    rc, sim = cli_call(capsys, *shlex.split(rebuilt["next"][0]["command"]))
    assert rc == 0 and sim["result"]["status"] == "success"


@pytest.mark.parametrize("path", ["custom.json", "./draft"])
def test_j4_empty_loop_next_keeps_creation_process_light(cli, path):
    created = cli("init", "base", "--loop", path)
    assert created.code == 0 and created.json["ok"]
    assert created.modules == []
    item, = created.json["next"]
    assert item["command"] == "catalog"
    replay = cli(*shlex.split(item["command"]))
    assert replay.code == 0 and replay.json["ok"]
    # catalog 允许读取 runtime 插件 META。
    assert not any(name.startswith("pulseloop.services") for name in replay.modules)


def test_j4_connected_loop_next_keeps_creation_process_light(cli):
    path = "./draft"
    for args in (("init", "explicit"), ("add", "gate", "a"), ("add", "gate", "b"), ("then", "a", "b")):
        # cli 夹具每次调用都起新进程，并记录该进程退出前全部 services/runtime 模块。
        result = cli(*args, "--loop", path)
        assert result.code == 0 and result.json["ok"], args
        assert result.modules == [], (args, result.modules)
    item, = result.json["next"]
    assert item["command"] == "validate --loop ./draft"
    replay = cli(*shlex.split(item["command"]))
    assert replay.code == 0 and replay.json["result"] == {"valid": True}
    assert replay.json["summary"]["nodes"] == 2 and replay.json["summary"]["edges"] == 1
    assert replay.modules == []

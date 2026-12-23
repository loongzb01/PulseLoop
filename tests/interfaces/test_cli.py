"""cli：每条命令起子进程；stdout 一个 JSON 过 response schema；退出码；--loop 原子写；authoring 组不加载 runtime/services；
从 init 开始用命令搭出 loop_coding 的等价物，跑到暂停，resume 批准后发布；demo 回放 golden。"""
import json
import os
import re
import stat
import shlex
import subprocess
import threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from tests.services.services_helpers import repo
import yaml

ROOT = Path(__file__).resolve().parents[2]
from pulseloop.kernel import types

GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop"
EXAMPLES = ROOT / "tests" / "contracts" / "examples"
COMMANDS = yaml.safe_load((ROOT / ".agent" / "commands.yaml").read_text(encoding="utf-8"))["commands"]


NAMES = {c["name"] for c in COMMANDS} | {"help"}


def pure(cmd):
    """fix / next.command 只放命令：空串，或以命令名开头且不夹带解释。"""
    unquoted = re.sub(r"""'[^']*'|"(?:\\.|[^"\\])*""", "", cmd)
    return cmd == "" or (cmd.split()[0] in NAMES and not any(ch in unquoted for ch in "（；"))


def ok(done, code=0):
    assert types.validate("response", done.json) == [], done.json
    assert done.code == code, (done.code, done.json, done.stderr)
    assert done.json["ok"] == (code == 0)
    assert all(pure(e["fix"]) for e in done.json["errors"]), done.json["errors"]
    assert all(pure(n["command"]) and n["command"] for n in done.json["next"]), done.json["next"]
    return done.json


def canon(loop):
    return {**{k: loop.get(k) for k in ("name", "vars", "nodes", "iteration", "publish", "boundary")},
            "edges": sorted(json.dumps(e, sort_keys=True, ensure_ascii=False) for e in loop["edges"])}


CODING = [
    ["init", "coding_loop"],
    ["var", "task", "--description", "要做的改动", "--required"],
    ["add", "agent", "engineer", "--task", "{{vars.task}}", "--backend", "dsh", "--write-paths", "src/", "tests/"],
    ["add", "check", "tests", "--provider", "tests", "--args", "command=pytest -q"],
    ["then", "engineer", "tests"],
    ["retry", "tests", "--from", "engineer", "--max", "2"],
    ["add", "judge", "review", "--prompt", "审查本次 diff 是否只做了任务要求的事且有测试覆盖", "--model", "deepseek-v4-flash"],
    ["branch", "tests", "--pass", "review"],
    ["retry", "review", "--from", "engineer", "--max", "2"],
    ["add", "gate", "approve", "--mode", "human", "--reason", "merge_review", "--prompt", "合并到 main 吗"],
    ["branch", "review", "--pass", "approve"],
    ["set", "approve.ends", "success"],
    ["publish", "--to", "main"],
    ["boundary", "--write-paths", "src/", "tests/", "--forbid-paths", ".agent/", "secrets/", "--forbid", "git push",
     "rm -rf", "curl", "--network", "false", "--budget-cost", "5", "--currency", "USD", "--budget-minutes", "60",
     "--budget-rounds", "1", "--on-violation", "ask"],
]


@pytest.mark.fast_contract
def test_commands_build_coding_loop_without_runtime(cli, tmp_path):
    for argv in CODING:
        done = cli(*argv)
        ok(done)
        assert done.modules == [], f"{argv[0]} 不许加载 {done.modules}"
    v = ok(cli("validate"))
    assert v["summary"]["valid"]
    built = json.loads((tmp_path / "loop.json").read_text(encoding="utf-8"))
    assert canon(built) == canon(json.loads((EXAMPLES / "loop_coding.json").read_text(encoding="utf-8")))
    exp = cli("explain", "approve", "--verbose")
    ok(exp)
    assert not any(m.startswith("pulseloop.runtime") for m in exp.modules)   # 例外：可以用 services.explain
    assert exp.stderr == [exp.json["result"]["lines"][0]] and "合并到 main 吗" in exp.stderr[0]


@pytest.mark.fast_contract
def test_catalog_reads_plugin_meta_not_services(cli):
    cat = cli("catalog", plugins=True)
    ok(cat)
    assert not any(m.startswith("pulseloop.services") for m in cat.modules)    # 例外：可以读 runtime 插件的 META
    inst = cat.json["result"]["installed"]
    assert types.validate("catalog", cat.json["result"]) == []
    assert "run" not in [c["name"] for c in cat.json["result"]["commands"]]
    dsh = next(b for b in inst["backends"] if b["name"] == "dsh")
    assert dsh["read_only_capable"] is True and dsh["default_model"] and dsh["help"] != "未知"
    deepseek = next(m for m in inst["models"] if m["name"] == "deepseek")
    assert deepseek["default_model"] == "deepseek-v4-flash"
    assert all(p["args"] and p["help"] != "未知" for p in inst["providers"])   # 不渲染成空参数
    assert {p["name"] for p in inst["providers"]} == {"tests", "script", "aig"}
    text = "\n".join(cat.stderr)
    assert "backend\ndsh" in text and any(ln.startswith("dsh") and "可只读" in ln for ln in text.splitlines())


@pytest.mark.fast_contract
def test_errors_and_atomic_write(cli, tmp_path):
    loop = tmp_path / "x" / "my.json"
    ok(cli("init", "demo", "--loop", loop))
    ok(cli("add", "gate", "a", "--loop", loop))
    ok(cli("add", "gate", "b", "--loop", loop))
    ok(cli("then", "a", "b", "--loop", loop))
    before = loop.read_bytes()
    bad = cli("then", "b", "a", "--loop", loop)          # 成环：authoring 回滚，文件不动
    assert ok(bad, 1)["errors"][0]["code"] == "CYCLE"
    assert loop.read_bytes() == before
    assert sorted(p.name for p in loop.parent.iterdir()) == ["my.json"]   # 没有残留临时文件
    ok(cli("validate", "--loop", loop))
    assert ok(cli("set", "nodot", "1", "--loop", loop), 1)["errors"][0]["code"] == "MISSING_ARG"
    assert ok(cli("frobnicate"), 1)["errors"][0]["code"] == "UNKNOWN_COMMAND"
    short = ok(cli("then", "a", "--loop", loop), 1)
    assert short["errors"][0]["code"] == "MISSING_ARG"
    assert short["summary"] == {"nodes": 2, "edges": 1, "valid": True, "unreachable": []}   # 参数错也给真实摘要
    assert ok(cli("validate", "--loop", tmp_path / "none.json"), 1)["errors"][0]["code"] == "BAD_PATH"
    assert ok(cli("inspect", tmp_path / "no_such_run"), 1)["errors"][0]["code"] == "RUN_DIR_MISSING"
    junk = tmp_path / "junk.jsonl"
    junk.write_text("这不是 JSON\n")
    crash = cli("demo", junk, "--speed", "0")            # 非 events.jsonl 的普通文件：BAD_PATH 点名文件
    assert ok(crash, 1)["errors"][0]["code"] == "BAD_PATH"
    bad_events = tmp_path / "events.jsonl"
    bad_events.write_text("这不是 JSON\n")
    assert ok(cli("demo", bad_events, "--speed", "0"), 1)["errors"][0]["code"] == "RUN_DIR_CORRUPT"
    helped = ok(cli())
    assert {c["name"] for c in helped["result"]} == {c["name"] for c in COMMANDS}


@pytest.mark.fast_contract
def test_readonly_run_group_commands(cli):
    demo = cli("demo", GOLDEN / "events.jsonl", "--speed", "0")
    events = (GOLDEN / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert ok(demo)["result"]["events"] == len(events) and len(demo.stderr) == len(events)
    assert demo.stderr[0] == "[1] " + json.loads(events[0])["because"]
    seen = ok(cli("inspect", GOLDEN))
    assert seen["result"]["status"] == "success" and seen["result"]["summary"]["rounds"][0]["accepted"]
    sim = ok(cli("simulate", "--loop", EXAMPLES / "loop_coding.json"))
    assert sim["result"]["status"] == "success" and sim["result"]["pauses"][0]["node"] == "approve"
    assert [n["command"].split()[0] for n in sim["next"]] == ["run"]          # 没有运行目录，不推荐 inspect
    assert [shlex.split(n["command"]) for n in demo.json["next"]] == [["inspect", str(GOLDEN)]]


class FakeDeepSeek(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        body = json.dumps({"choices": [{"message": {"content": json.dumps({"verdict": "pass", "reasons": []})},
                                        "finish_reason": "stop"}],
                           "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


@pytest.mark.integration
def test_cli_end_to_end_run_and_resume(cli, tmp_path):
    for argv in CODING:
        ok(cli(*argv))
    # 结构等价物搭好了；换成离线能跑的检查与 judge 放行的 key，再跑
    ok(cli("set", "tests.params.args.command", "python3 -c pass"))
    ok(cli("set", "review.params.env", '["DEEPSEEK_API_KEY"]'))
    ok(cli("validate"))
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "测试")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "src" / "app.py").write_text("print('hi')\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "初始")
    before = git(repo, "rev-parse", "main")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeDeepSeek)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {"PULSELOOP_DSH": str(ROOT / "tests" / "services" / "fake_dsh.py"), "DEEPSEEK_API_KEY": "fake-key-for-cli",
           "PULSELOOP_DEEPSEEK_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}"}
    try:
        first = cli("run", "--loop", "loop.json", "--repo", repo, "--var", "task=write:src/feature.py",
                    "--run-root", tmp_path / "pl", "--run-id", "r1", env=env, plugins=True)
        res = ok(first)["result"]
        assert res["status"] == "paused" and res["pause"]["reason"] == "merge_review"
        assert first.stderr[0] == "[1] 开始运行 coding_loop" and any("暂停" in line for line in first.stderr)
        assert {n["command"] for n in first.json["next"]} >= {f"resume {res['run_dir']} --action approve --pause-seq {res['pause']['seq']}"}
        second = cli("resume", res["run_dir"], "--action", "approve", "--by", "demo-user", env=env, plugins=True)
        done = ok(second)["result"]
        assert (done["status"], done["stop_reason"]) == ("success", "rounds")
    finally:
        server.shutdown()
    assert git(repo, "rev-parse", "main") != before
    # 发布后定局：pl/ 分支已进 main，连同工作树一起清掉；日志留在运行目录
    assert git(repo, "branch", "--list", "pl/*") == "" and not (Path(res["run_dir"]) / "workspace").exists()
    assert git(repo, "log", "-1", "--format=%s", "main").startswith("pulseloop r1 ")
    assert (repo / "src" / "feature.py").exists()
    events = [json.loads(line) for line in (tmp_path / "pl" / "runs" / "coding_loop" / "r1" / "events.jsonl")
              .read_text(encoding="utf-8").splitlines()]
    assert "published" in [e["type"] for e in events]
    bad = cli("resume", res["run_dir"], "--action", "approve", env=env, plugins=True)   # 已结束：回答没有去处，报错不静默丢（C18）
    assert ok(bad, 1)["errors"][0]["code"] == "RUN_FINISHED"
    assert ok(cli("resume", res["run_dir"], env=env, plugins=True))["result"]["status"] == "success"   # 不带回答：原样返回终态


def _strict(text):
    return json.loads(text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))


@pytest.mark.fast_contract
def test_nan_is_rejected_in_and_out(cli, tmp_path):
    ok(cli("init", "demo"))
    ok(cli("add", "gate", "a"))
    before = (tmp_path / "loop.json").read_bytes()
    for bad in ("NaN", "Infinity", "-Infinity", "1e999", '{"x": NaN}'):
        done = cli("set", "boundary.budget.cost", bad)
        assert ok(done, 1)["errors"][0]["code"] == "BAD_ARGS"
    assert ok(cli("boundary", "--budget-cost", "NaN"), 1)["errors"][0]["code"] == "BAD_ARGS"
    assert (tmp_path / "loop.json").read_bytes() == before
    (tmp_path / "nan.json").write_text('{"schema": "pulseloop.loop/2", "name": "x", "nodes": {}, "edges": [], "a": NaN}')
    assert ok(cli("validate", "--loop", "nan.json"), 1)["errors"][0]["code"] == "BAD_LOOP"


@pytest.mark.fast_contract
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_cli_stdout_never_carries_nan(monkeypatch, capsys, value):
    from pulseloop.interfaces import cli as C
    monkeypatch.setattr(C, "dispatch", lambda argv: C.response(True, {"x": value}))
    assert C.main(["validate"]) == 2
    out = capsys.readouterr().out
    assert _strict(out)["errors"][0]["code"] == "EXCEPTION"


@pytest.mark.fast_contract
def test_readonly_target_and_permissions(cli, tmp_path):
    import os
    import stat
    ok(cli("init", "demo"))
    f = tmp_path / "loop.json"
    f.chmod(0o640)
    ok(cli("add", "gate", "a"))
    assert stat.S_IMODE(f.stat().st_mode) == 0o640        # 替换后保留原权限
    f.chmod(0o444)
    before = f.read_bytes()
    assert ok(cli("add", "gate", "b"), 1)["errors"][0]["code"] == "READONLY"
    assert f.read_bytes() == before
    f.chmod(0o644)
    d = tmp_path / "ro"
    d.mkdir()
    ok(cli("init", "demo", "--loop", d / "loop.json"))
    d.chmod(0o555)
    try:
        if not os.access(d, os.W_OK):   # root 跑测试时权限不生效，跳过这一半
            assert ok(cli("add", "gate", "a", "--loop", d / "loop.json"), 1)["errors"][0]["code"] == "READONLY"
            assert ok(cli("init", "other", "--loop", d / "new.json"), 1)["errors"][0]["code"] == "READONLY"
    finally:
        d.chmod(0o755)
    assert sorted(p.name for p in d.iterdir()) == ["loop.json"]


def test_write_loop_cleans_temp_on_failure(tmp_path, monkeypatch):
    from pulseloop.interfaces import cli as C
    target = tmp_path / "loop.json"
    target.write_text("{}")

    def boom(src, dst):
        raise OSError("磁盘满了")
    monkeypatch.setattr(C.os, "replace", boom)
    with pytest.raises(OSError):
        C.write_loop(target, {"a": 1})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["loop.json"] and target.read_text() == "{}"


@pytest.mark.fast_contract
def test_run_rejects_bad_numbers_before_side_effects(cli, tmp_path):
    ok(cli("init", "demo", "--template", "coding"))
    for bad in ("0", "-2", "abc", "1.5"):
        done = cli("run", "--loop", "loop.json", "--repo", tmp_path, "--max-parallel", bad, "--run-root", tmp_path / "pl")
        assert ok(done, 1)["errors"][0]["code"] == "BAD_ARGS"
        assert done.json["summary"]["nodes"] > 0          # 真实摘要
    assert not (tmp_path / "pl").exists()                 # 没有任何运行目录、日志
    assert not any(m.startswith("pulseloop.services.run") for m in done.modules)


@pytest.mark.fast_contract
def test_fix_text_is_split_into_command_and_hint():
    from pulseloop.interfaces.cli import purify
    names = {c["name"] for c in COMMANDS}
    resp = {"errors": [{"code": "X", "message": "m", "at": "", "fix": "validate（这条边已经存在，不用再加）"},
                       {"code": "Y", "message": "m", "at": "", "fix": "add gate approve --mode human，再 then a approve"},
                       {"code": "Z", "message": "m", "at": "", "fix": "看 stderr"}],
            "next": [{"command": "then a <下游>，或 remove a", "why": "w"}]}
    out = purify(resp, names)
    assert [e["fix"] for e in out["errors"]] == ["validate", "add gate approve --mode human，再 then a approve", ""]
    assert out["errors"][0]["hint"] == "这条边已经存在，不用再加" and out["errors"][2]["hint"] == "看 stderr"
    assert out["next"] == [{"command": "then a <下游>", "why": "w；或 remove a"}]


@pytest.mark.fast_contract
def test_retry_when_fix_is_a_complete_retry_command():
    import copy
    from pulseloop.authoring import doctor
    from pulseloop.interfaces import commands as K
    from pulseloop.kernel import graph
    base = {"schema": "pulseloop.loop/2", "name": "t",
            "nodes": {"a": {"kind": "program", "params": {"argv": ["x"]}, "timeout_seconds": 5},
                      "c": {"kind": "check", "params": {"provider": "tests"}},
                      "p": {"kind": "program", "timeout_seconds": 5, "params": {
                          "argv": ["y"], "output_schema": {"type": "object", "properties": {"found": {"type": "boolean"}}}}}},
            "edges": [{"from": "a", "to": "c"}, {"from": "c", "to": "p"}]}
    for node in ("c", "p", "a"):
        loop = copy.deepcopy(base)
        loop["nodes"][node]["retry"] = {"from": "a", "max": 2, "when": {"else": True}}
        err = next(e for e in graph.check(loop) if e["code"] == "BAD_CONDITION")
        fix = doctor.translate(loop, err)["fix"].split("，")[0]
        assert fix.startswith(f"retry {node} --from a --max 2") and "<" not in fix and "branch" not in fix
        assert K.run(loop, fix)["ok"] and graph.check(loop) == []


@pytest.mark.fast_contract
def test_tui_command_hands_off_to_tui_main(monkeypatch, capsys):
    import pulseloop.interfaces.tui.__main__ as T
    from pulseloop.interfaces import cli as C
    calls = []
    monkeypatch.setattr(T, "run_parsed", lambda args: calls.append(args) or 0)
    assert C.main(["tui", "demo", str(GOLDEN), "--speed", "0"]) == 0
    assert C.main(["tui", "design", "--loop", "loop.json"]) == 0
    assert C.main(["tui", "run", "--loop", "l.json", "--repo", ".", "--var", "task=x", "--run-root", "pl"]) == 0
    assert [a.mode for a in calls] == ["demo", "design", "run"]
    assert (calls[0].source, calls[0].speed, calls[1].loop) == (str(GOLDEN), 0, "loop.json")
    assert (calls[2].loop, calls[2].repo, calls[2].var, calls[2].run_root) == ("l.json", ".", ["task=x"], "pl")
    outs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [o["result"]["argv"] for o in outs] == [
        ["demo", str(GOLDEN), "--speed", "0"], ["design", "--loop", "loop.json"],
        ["run", "--loop", "l.json", "--repo", ".", "--var", "task=x", "--run-root", "pl"]]
    assert all(types.validate("response", o) == [] and o["ok"] for o in outs)
    assert C.main(["tui", "replay"]) == 1 and C.main(["tui", "run", "--loop", "l.json"]) == 1
    assert len(calls) == 3                                   # 参数错不进界面
    bad = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {o["errors"][0]["code"] for o in bad} == {"BAD_ARGS"}


@pytest.mark.fast_contract
def test_catalog_unknown_meta_is_rendered(monkeypatch, capsys):
    from types import SimpleNamespace
    from pulseloop.interfaces import cli as C
    from pulseloop.runtime import support

    def broken():
        raise ImportError("插件依赖缺失")

    def entries(*, group):
        return [SimpleNamespace(name=name, value="pulseloop.runtime.fake:Plugin", load=load)
                for name, load in [("missing", lambda: object()), ("broken", broken)]]

    monkeypatch.setattr(support, "entry_points", entries)
    out = C._catalog({})
    assert types.validate("catalog", out["result"]) == []
    inst = out["result"]["installed"]
    assert inst["backends"] == []  # 未声明只读能力时不能伪造布尔值
    assert all(m["help"] == ("未知（加载失败）" if m["name"] == "broken" else "未知")
               and m["default_model"] == "未知" and m["models"] == ["未知"] for m in inst["models"])
    assert all(p["help"] == ("未知（加载失败）" if p["name"] == "broken" else "未知")
               and p["args"][0]["name"] == "未知" for p in inst["providers"])
    stderr = capsys.readouterr().err
    assert "未知" in stderr and "插件依赖缺失" in stderr and "read_only_capable" in stderr


@pytest.mark.fast_contract
def test_bad_demo_args_keep_real_summary(cli, tmp_path):
    from pulseloop.authoring import mutations as M
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    loop = json.loads((GOLDEN / "loop.json").read_text())
    # schema 合法但图成环：摘要必须实际校验，不能仅凭节点非空说 valid。
    loop["edges"].append({"from": "approve", "to": "engineer"})
    (run_dir / "loop.json").write_text(json.dumps(loop))
    for source in (run_dir, run_dir / "events.jsonl"):
        out = ok(cli("demo", source, "--speed", "NaN"), 1)
        assert out["summary"] == M.validate(loop)["summary"]
        assert not out["summary"]["valid"] and out["summary"]["nodes"] == 4


@pytest.mark.fast_contract
@pytest.mark.parametrize("command", ["demo", "tui"])
@pytest.mark.parametrize("speed", ["NaN", "Infinity", "-Infinity", "1e999", "bad"])
def test_bad_speed_never_starts_replay(command, speed, monkeypatch, capsys):
    import pulseloop.services.demo as D
    import pulseloop.interfaces.tui.__main__ as T
    from pulseloop.interfaces import cli as C

    def forbidden(*args, **kw):
        pytest.fail("非法数值不应进入回放或 TUI")

    monkeypatch.setattr(D, "demo", forbidden)
    monkeypatch.setattr(T, "main", forbidden)
    argv = ["demo", "absent", "--speed", speed]
    assert C.main((["tui"] if command == "tui" else []) + argv) == 1
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] in {"BAD_ARGS", "BAD_VALUE"}


def test_catalog_malformed_meta_is_isolated(monkeypatch, capsys):
    """审计：畸形 META（不是对象、字段形状错）只能影响它自己，不能拖垮目录。"""
    from types import SimpleNamespace
    from pulseloop.interfaces import cli as C
    from pulseloop.runtime import support

    class Garbage:
        META = "not a dict"

    class Shapes:
        META = {"help": 7, "models": "x", "default_model": ["y"], "args": "nope", "read_only_capable": "yes"}

    class Good:
        META = {"help": "好的", "models": ["m1"], "default_model": "m1", "read_only_capable": True,
                "args": [{"name": "a", "required": True, "type": "string", "help": "参数"}]}

    def entries(*, group):
        return [SimpleNamespace(name=n, value="pulseloop.runtime.fake:P", load=(lambda c=c: c))
                for n, c in [("garbage", Garbage), ("shapes", Shapes), ("good", Good)]]

    monkeypatch.setattr(support, "entry_points", entries)
    out = C._catalog({})
    assert types.validate("catalog", out["result"]) == []
    inst = out["result"]["installed"]
    names = lambda g: [i["name"] for i in inst[g]]
    assert names("models") == ["garbage", "shapes", "good"]
    assert names("backends") == ["good"]  # 只读能力不是布尔的不列入
    by = {i["name"]: i for i in inst["providers"]}
    assert by["garbage"]["args"][0]["name"] == "未知" and by["shapes"]["args"][0]["name"] == "未知"
    assert by["good"]["args"][0]["name"] == "a"
    m = {i["name"]: i for i in inst["models"]}
    assert m["shapes"]["help"] == "未知" and m["shapes"]["models"] == ["未知"] and m["good"]["models"] == ["m1"]
    err = capsys.readouterr().err
    assert "不是对象" in err and "形状不对" in err



@pytest.mark.parametrize('args,code', [
    (['run', '--repo', '', '--run-id', 'good'], 'MISSING_ARG'),   # 空值与末尾缺值同口径（C7）
    (['run', '--repo', '.', '--run-id', '../escape'], 'BAD_ARGS'),
    (['run', '--repo', '.', '--run-id', 'bad space'], 'BAD_ARGS'),
])
def test_run_empty_repo_and_bad_id_no_store(cli, tmp_path, args, code):
    from tests.services.test_fix_services import gate_loop
    path = tmp_path / 'loop.json'
    path.write_text(json.dumps(gate_loop()))
    root = tmp_path / 'untouched'
    result = ok(cli(*args, '--loop', path, '--run-root', root), 1)
    assert result['errors'][0]['code'] == code
    assert not root.exists()


def test_cli_pause_sequence_in_next_and_stale_rejected(cli, tmp_path, repo):
    from tests.services.test_fix_services import gate_loop
    path = tmp_path / 'loop.json'
    path.write_text(json.dumps(gate_loop(True)))
    started = ok(cli('run', '--loop', path, '--repo', repo, '--run-root', tmp_path / 'runs'))
    result = started['result']
    seq = result['pause']['seq']
    assert all(f'--pause-seq {seq}' in item['command'] for item in started['next'])
    d = Path(result['run_dir'])
    before = (d / 'events.jsonl').read_bytes()
    stale = ok(cli('resume', d, '--action', 'approve', '--pause-seq', seq + 1), 1)
    assert stale['errors'][0]['code'] == 'STALE_ANSWER'
    assert (d / 'events.jsonl').read_bytes() == before
    import shlex
    done = ok(cli(*shlex.split(started['next'][0]['command'])))
    assert done['result']['status'] == 'success'


def test_simulate_resolves_node_file_beside_loop(cli, tmp_path):
    folder = tmp_path / 'elsewhere'
    folder.mkdir()
    loop = {'schema': 'pulseloop.loop/2', 'name': 'node_file', 'nodes': {
        'load': {'kind': 'program', 'params': {'node_file': 'load.node.yaml'}},
        'use': {'kind': 'model', 'params': {'prompt': '{{inputs.load.value}}', 'output_schema': {'type': 'object'}}}},
        'edges': [{'from': 'load', 'to': 'use'}]}
    (folder / 'loop.json').write_text(json.dumps(loop))
    definition = {'schema': 'pulseloop.node/2', 'node_id': 'load', 'input': 'json_stdin', 'output': 'json_stdout',
                  'command': {'argv': ['unused']}, 'timeout_seconds': 10,
                  'output_schema': {'type': 'object', 'properties': {'value': {'const': 'loaded'}}, 'required': ['value']}}
    (folder / 'load.node.yaml').write_text(yaml.safe_dump(definition))
    result = ok(cli('simulate', '--loop', folder / 'loop.json'))
    assert result['result']['status'] == 'success' and not result['result']['problems']


@pytest.mark.parametrize('args', [
    ['validate', '--loop', 'missing.json'],
    ['validate', '--loop', '.'],
    ['demo', 'missing.jsonl'],
    ['run', '--loop', 'missing.json', '--repo', 'missing-dir'],
])
def test_missing_paths_are_input_errors(cli, args):
    assert ok(cli(*args), 1)['errors'][0]['code'] == 'BAD_PATH'


def test_bad_args_summary_cannot_mask_original_error(cli, tmp_path):
    result = ok(cli('simulate', '--loop', tmp_path, '--unknown', 'bad'), 1)
    assert result['errors'][0]['code'] == 'UNKNOWN_OPTION'
    assert result['summary'] == {'nodes': 0, 'edges': 0, 'valid': False}


def test_restart_option_without_action_is_bad_answer(cli, tmp_path, repo):
    from tests.services.test_fix_services import gate_loop
    path = tmp_path / 'loop.json'
    path.write_text(json.dumps(gate_loop(True)))
    first = ok(cli('run', '--loop', path, '--repo', repo, '--run-root', tmp_path / 'runs'))
    log = Path(first['result']['run_dir']) / 'events.jsonl'
    before = log.read_bytes()
    out = ok(cli('resume', log.parent, '--restart-from', 'bad'), 1)
    assert out['errors'][0]['code'] == 'BAD_ANSWER' and log.read_bytes() == before


def test_resume_uninitialized_run_dir_has_fix_and_rerun_cleans(cli, tmp_path, repo):
    """启动残留（fix3）：零字节日志的 run 目录 resume 报 RUN_DIR_UNINITIALIZED；同 run_id 重跑先清残留。"""
    from tests.services.test_fix_services import gate_loop
    path = tmp_path / 'loop.json'
    path.write_text(json.dumps(gate_loop()))
    started = ok(cli('run', '--loop', path, '--repo', repo, '--run-root', tmp_path / 'runs'))
    d = Path(started['result']['run_dir'])
    (d / 'events.jsonl').write_bytes(b'')  # 崩在初始化中途：loop/origin/worktree 都在，日志为零字节
    out = cli('resume', d)
    assert out.code == 1 and types.validate('response', out.json) == []
    err = out.json['errors'][0]
    assert err['code'] == 'RUN_DIR_UNINITIALIZED'  # fix 只放 pulseloop 命令，rm 指令进 hint
    assert 'rm -rf' in (err.get('hint') or '') and str(d) in err['hint']
    again = ok(cli('run', '--loop', path, '--repo', repo, '--run-root', tmp_path / 'runs', '--run-id', d.name))
    assert again['result']['status'] == 'success' and again['result']['run_dir'] == str(d)


@pytest.mark.fast_contract
def test_loop_option_missing_value_never_swallows_next_option(cli, tmp_path):
    """B1/B7：--loop 缺值一律 MISSING_ARG；不许把下一个选项吞成值、创建名叫 --verbose 的文件。"""
    bad = ok(cli("init", "zz", "--loop", "--verbose"), 1)
    assert bad["errors"][0]["code"] == "MISSING_ARG"
    assert not (tmp_path / "--verbose").exists()
    assert ok(cli("validate", "--loop"), 1)["errors"][0]["code"] == "MISSING_ARG"   # 原来是误导的 UNKNOWN_OPTION
    assert ok(cli("init", "zz", "--loop="), 1)["errors"][0]["code"] == "MISSING_ARG"
    run = ok(cli("run", "--loop", "--repo", "."), 1)
    assert run["errors"][0]["code"] == "MISSING_ARG"   # run 组同口径


@pytest.mark.fast_contract
def test_run_trailing_var_is_bad_args(cli, tmp_path):
    """B2：--var 末尾无值报 BAD_ARGS，不静默丢弃、无任何副作用。"""
    done = ok(cli("run", "--loop", "loop.json", "--repo", ".", "--var"), 1)
    assert done["errors"][0]["code"] == "BAD_ARGS" and "--var" in done["errors"][0]["message"]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.fast_contract
def test_positive_hint_names_the_option(cli, tmp_path):
    """B6：hint 按参数名生成，不再写死 --max-parallel。"""
    done = ok(cli("resume", str(tmp_path), "--pause-seq", "abc"), 1)
    assert done["errors"][0]["code"] == "BAD_ARGS"
    assert "--pause-seq" in done["errors"][0]["hint"] and "--max-parallel" not in done["errors"][0]["hint"]


@pytest.mark.fast_contract
def test_init_new_file_mode_follows_umask(cli, tmp_path):
    """B4：新建 loop.json 的权限跟 umask 走（与同目录 touch 出来的文件一致），不再是 0600。"""
    control = tmp_path / "control"
    control.write_text("x")
    ok(cli("init", "umaskcheck"))
    assert stat.S_IMODE((tmp_path / "loop.json").stat().st_mode) == stat.S_IMODE(control.stat().st_mode)


@pytest.mark.fast_contract
def test_write_helpers_umask_and_rewrite_keeps_mode(tmp_path):
    """B4：write_loop / _write_create_pair 新文件 0o666 & ~umask；重写保留原权限。"""
    from pulseloop.interfaces import cli as C
    old = os.umask(0o027)
    try:
        target = tmp_path / "new.json"
        C.write_loop(target, {"a": 1})
        assert stat.S_IMODE(target.stat().st_mode) == 0o640
        os.chmod(target, 0o600)
        C.write_loop(target, {"a": 2})
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        pair = (tmp_path / "p.json", tmp_path / "p.json.design.json")
        C._write_create_pair(pair, ({"a": 1}, {"b": 2}), False)
        assert all(stat.S_IMODE(p.stat().st_mode) == 0o640 for p in pair)
    finally:
        os.umask(old)


@pytest.mark.fast_contract
def test_create_switches_accept_explicit_bool_values(monkeypatch, capsys, tmp_path):
    """B3：create 的 --force/--auto 带显式值走 _bool：false 不当真，非法值 BAD_VALUE。"""
    from pulseloop.interfaces import cli as C
    from pulseloop.interfaces import creator as CR
    from pulseloop.runtime.models import deepseek
    captured = {}

    class _Out:
        ok = False
        reason = "停下"
        loop = {}
        spec = None
        turns = 0
        usage = {}
        transcript = []

    async def fake_create(description, **kw):
        captured.clear()
        captured.update(kw)
        return _Out()

    class _Tty:
        def isatty(self):
            return True

    monkeypatch.setenv("DEEPSEEK_API_KEY", "x")
    monkeypatch.setattr(CR, "create", fake_create)
    monkeypatch.setattr(deepseek, "DeepSeekModel", lambda *a, **k: object())
    monkeypatch.setattr(C.sys, "stdin", _Tty())
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "loop.json"
    existing.write_text("{}")
    assert C.main(["create", "d", "--loop", str(existing), "--force", "false"]) == 1
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert out["errors"][0]["code"] == "FILE_EXISTS"      # --force false 不覆盖
    assert existing.read_text() == "{}"
    assert C.main(["create", "d", "--loop", str(tmp_path / "a.json"), "--auto", "false"]) == 1
    assert captured["answer"] is not None and captured["confirm"] is not None   # 显式 false 保持交互
    assert C.main(["create", "d", "--loop", str(tmp_path / "b.json"), "--auto"]) == 1
    assert captured["answer"] is None and captured["confirm"] is None
    assert C.main(["create", "d", "--auto", "maybe"]) == 1
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert out["errors"][0]["code"] == "BAD_VALUE"

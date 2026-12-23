"""三个小项的 CLI 侧（2026-10-20，bughunt 首跑报告 #7、#17）：resume 收 --run-dir（与位置参数二选一），
写了 --repo 这类不认识的选项时 fix 给可直接执行的完整 resume 命令；gc 与 executors 的 JSON 不带 summary。"""
import shlex

import pytest

from pulseloop.interfaces import cli as C

pytestmark = pytest.mark.fast_contract


def errors(done):
    assert done.code == 1, done.json
    return done.json["errors"]


def test_run_dir_option_is_the_same_as_the_positional(cli, tmp_path):
    missing = tmp_path / "nope"
    by_option = cli("resume", "--run-dir", missing)
    by_position = cli("resume", missing)
    assert errors(by_option) == errors(by_position)
    assert errors(by_option)[0]["code"] == "RUN_DIR_MISSING"
    same = cli("resume", missing, "--run-dir", f"{missing}/")   # 同一个目录两处都写：照常交给 services
    assert errors(same) == errors(by_position)


def test_two_different_run_dirs_are_bad_args(cli, tmp_path):
    [e] = errors(cli("resume", tmp_path / "a", "--run-dir", tmp_path / "b"))
    assert e["code"] == "BAD_ARGS" and "运行目录给了两个" in e["message"]
    assert e["fix"] == f"resume {shlex.quote(str(tmp_path / 'b'))}"


@pytest.mark.parametrize("args", [("--run-dir",), ("x", "--run-dir"), ("--run-dir", "--wait")])
def test_run_dir_without_value_is_missing_arg(cli, args):
    [e] = errors(cli("resume", *args))
    assert e["code"] == "MISSING_ARG" and "--run-dir" in e["message"] and "loop.json" not in e.get("hint", "")


def test_neither_run_dir_is_missing_arg(cli):
    [e] = errors(cli("resume", "--wait"))
    assert e["code"] == "MISSING_ARG" and "run_dir" in e["message"]


@pytest.mark.parametrize("args,fix", [
    # 报告 #7 原样：照 run/gc 的习惯写了 --repo
    (("--repo", "~/examples/loop测试", "--run-dir", "RD", "--wait"), "resume RD --wait"),
    (("RD", "--action", "approve", "--repo", "x", "--pause-seq", "3"), "resume RD --action approve --pause-seq 3"),
    (("--repo=x", "--run-dir=RD", "--note", "看过了", "--wait"), "resume RD --note '看过了' --wait"),
    (("--repo", "x", "--wait"), "resume 运行目录 --wait"),   # 没给运行目录：占位
])
def test_unknown_option_fix_is_a_complete_resume_command(cli, tmp_path, args, fix):
    rd = str(tmp_path / "run dir")
    args = [rd if a == "RD" else a.replace("RD", rd) for a in args]
    [e] = errors(cli("resume", *args))
    assert e["code"] == "UNKNOWN_OPTION" and "--repo" in e["message"]
    assert e["fix"] == fix.replace("RD", shlex.quote(rd))
    assert "仓库已记在运行目录里" in e["hint"]


def test_resume_help_lists_the_run_dir_option(cli):
    done = cli("resume", "-h")
    assert done.code == 0 and "--run-dir 运行目录" in done.json["result"]["usage"]


def test_run_dir_option_is_cli_only_in_mcp():
    from pulseloop.interfaces.mcp import argument_schema
    spec = next(c for c in C.all_commands() if c["name"] == "resume")
    schema = argument_schema(spec)
    assert schema["properties"]["run_dir"] == {"type": "string", "description": spec["args"][0]["help"]}
    assert "run_dir" in schema["required"]


def test_executors_json_has_no_summary(cli, tmp_path):
    env = {"PULSELOOP_EXECUTORS": str(tmp_path / "none.json"), "PULSELOOP_LEDGER": str(tmp_path / "ledger.jsonl")}
    ok = cli("executors", "status", env=env)
    assert ok.code == 0 and "summary" not in ok.json
    bad = cli("executors", "bogus", env=env)
    assert bad.code == 1 and "summary" not in bad.json


def test_gc_json_has_no_summary(cli, tmp_path):
    bad = cli("gc", "--repo", tmp_path, "--days", "x")
    assert bad.code == 1 and "summary" not in bad.json
    other = cli("inspect", tmp_path / "nope")   # 与 loop 有关的命令照旧带
    assert "summary" in other.json

"""fix4：CLI/TUI 同值类型与人工驳回产品入口。"""
import json

import pytest

from pulseloop.interfaces.cli import _vars
from pulseloop.interfaces.tui.__main__ import build, parse
from tests.services.services_helpers import repo, write_loop


@pytest.mark.fast_contract
@pytest.mark.parametrize("text,expected", [("false", False), ("true", True), ("2", 2), ("null", None), ('{"x":1}', {"x": 1}), ("hello", "hello")])
def test_tui_and_cli_use_same_var_parser(text, expected):
    args = ["run", "--loop", "loop.json", "--repo", ".", "--var", "value=" + text]
    app = build(parse(args))
    assert app.options.vars == _vars({"var": ["value=" + text]}) == {"value": expected}
    assert type(app.options.vars["value"]) is type(expected)


@pytest.mark.fast_contract
@pytest.mark.parametrize("var", ["broken", "=false", "x=NaN", "x=1e999"])
def test_direct_tui_bad_vars_are_structured_before_run(var, capsys):
    with pytest.raises(SystemExit) as exc:
        build(parse(["run", "--loop", "loop.json", "--repo", ".", "--var", var]))
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "BAD_ARGS"


@pytest.mark.integration
def test_cli_reject_is_business_failure_not_bad_answer(cli, tmp_path, repo, write_loop):
    loop = {"schema": "pulseloop.loop/2", "name": "fix4", "nodes": {"human": {"kind": "gate", "params": {"mode": "human"}}}, "edges": []}
    first = cli("run", "--loop", write_loop(loop), "--repo", repo, "--run-root", tmp_path/"runs", "--run-id", "r")
    result = first.json["result"]
    done = cli("resume", result["run_dir"], "--action", "reject", "--pause-seq", result["pause"]["seq"])
    assert done.code == 0 and done.json["ok"] and not done.json["errors"]
    assert done.json["result"]["status"] == "failure" and done.json["result"]["stop_reason"] == "rounds"

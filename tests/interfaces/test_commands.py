"""interfaces/commands.py：commands.yaml 驱动的解析与分发。
用命令行把 tests/contracts/examples/loop_coding.json 搭出来（与 authoring 测试同一份结构），再测各种写错。"""
import json
from pathlib import Path

import pytest

from pulseloop.authoring import mutations as M
from pulseloop.interfaces import commands as K
from pulseloop.kernel import types

pytestmark = pytest.mark.fast_contract

EXAMPLES = Path(__file__).resolve().parents[1] / "contracts" / "examples"

CODING = [
    "init coding_loop",
    "var task --description 要做的改动 --required",
    'add agent engineer --task "{{vars.task}}" --backend dsh --write-paths src/ tests/',
    'add check tests --provider tests --args command="pytest -q"',
    "then engineer tests",
    "retry tests --from engineer --max 2",
    'add judge review --prompt "审查本次 diff 是否只做了任务要求的事且有测试覆盖" --model deepseek-v4-flash',
    "branch tests --pass review",
    "retry review --from engineer --max 2",
    'add gate approve --mode human --reason merge_review --prompt "合并到 main 吗"',
    "branch review --pass approve",
    "set approve.ends success",
    "publish --to main",
    'boundary --write-paths src/ tests/ --forbid-paths .agent/ secrets/ --forbid "git push" "rm -rf" curl '
    "--network false --budget-cost 5 --currency USD --budget-minutes 60 --budget-rounds 1 --on-violation ask",
]


def canon(loop):
    return {"name": loop["name"], "vars": loop.get("vars", {}), "nodes": loop.get("nodes", {}),
            "edges": sorted(json.dumps(e, sort_keys=True, ensure_ascii=False) for e in loop.get("edges", [])),
            "iteration": loop.get("iteration"), "publish": loop.get("publish"), "boundary": loop.get("boundary")}


def run_all(lines):
    loop = M.init("loop")["result"]
    for line in lines:
        resp = K.run(loop, line)
        assert not types.validate("response", resp), line
        assert resp["ok"], (line, resp["errors"])
    return loop


def test_command_lines_build_coding_example():
    loop = run_all(CODING)
    assert M.validate(loop)["ok"]
    assert canon(loop) == canon(json.loads((EXAMPLES / "loop_coding.json").read_text()))


def test_ui_locate_lines_with_field_branch_and_retry_when():
    loop = run_all([
        "var instruction --required",
        "add program cap --argv python3 cap.py --timeout-seconds 30",
        "add program coarse --argv python3 coarse.py --timeout-seconds 120 "
        '--output-schema \'{"type":"object","properties":{"found":{"type":"boolean"}}}\'',
        'add notify nf --message "没找到：{{vars.instruction}}" --ends failure',
        "add program crop --node-file scripts/crop.node.yaml --args size=512",
        "then cap coarse",
        "branch coarse --on found --equals true crop --else nf",
        "retry crop --from crop --max 1 --when ok=false",
        "set crop.ends success",
        "boundary --write-paths tmp/ --network",
        "iterate --max-rounds 3 --metric n=coarse.found --exit builtin:budget \"builtin:rounds 3\" --prune-stall 2",
    ])
    assert loop["nodes"]["cap"] == {"kind": "program", "timeout_seconds": 30, "params": {"argv": ["python3", "cap.py"]}}
    assert loop["nodes"]["crop"]["params"]["args"] == {"size": 512}
    assert {"from": "coarse", "to": "crop", "when": {"field": "found", "equals": True}} in loop["edges"]
    assert {"from": "coarse", "to": "nf", "when": {"else": True}} in loop["edges"]
    assert loop["nodes"]["crop"]["retry"] == {"from": "crop", "max": 1, "when": {"field": "ok", "equals": False}}
    assert loop["boundary"] == {"write_paths": ["tmp/"], "network": True}
    assert loop["iteration"] == {"max_rounds": 3, "metrics": [{"name": "n", "from": "coarse.found"}],
                                 "exit": ["builtin:budget", "builtin:rounds 3"], "prune": {"stall": 2}}


def test_parse_shapes():
    assert K.parse('add agent e --task "a b" --write-paths x/ y/') == (
        "add", {"kind": "agent", "id": "e", "task": ["a b"], "write_paths": ["x/", "y/"]})
    assert K.parse("set e.params.task 写 两个词")[1] == {"目标": "e", "路径": "params.task", "值": "写 两个词"}
    assert K.parse("publish --off") == ("publish", {"off": []})
    assert K.parse("boundary --forbid=--force")[1] == {"forbid": ["--force"]}


@pytest.mark.parametrize("line,code", [
    ("bogus x", "UNKNOWN_COMMAND"),
    ("add agent", "MISSING_ARG"),
    ("retry a --from b", "MISSING_ARG"),
    ("then a b c", "EXTRA_ARGS"),
    ("then a --bad b", "UNKNOWN_OPTION"),
    ('add check "x', "PARSE_ERROR"),
    ("add model m --prompt p --output-schema '{bad'", "BAD_VALUE"),
    ("retry a --from a --max two", "BAD_VALUE"),
    ("boundary --network maybe", "BAD_VALUE"),
    ("then ghost other", "UNKNOWN_NODE"),
])
def test_bad_lines_become_error_responses(line, code):
    loop = M.init("t")["result"]
    before = json.dumps(loop, sort_keys=True)
    resp = K.run(loop, line)
    assert not types.validate("response", resp)
    assert not resp["ok"] and resp["errors"][0]["code"] == code
    if code == "BAD_VALUE":   # T9（smallfix6）随新口径改：取值解析错的 fix 留空，写法进 hint（usage 带占位符，执行不了）
        assert resp["errors"][0]["fix"] == "" and resp["errors"][0]["hint"].startswith("写法：")
    else:
        assert resp["errors"][0]["fix"].split()[0].split("（")[0] in K.specs()  # fix 以命令名开头
    assert json.dumps(loop, sort_keys=True) == before  # 没动 loop


def test_boundary_merges_budget_and_commands():
    loop = run_all(["add program p --argv echo --timeout-seconds 5",
                    "boundary --budget-cost 5 --allow echo", "boundary --currency CNY --forbid curl"])
    assert loop["boundary"] == {"budget": {"cost": 5, "currency": "CNY"}, "commands": {"allow": ["echo"], "forbid": ["curl"]}}


def test_r4_catalog_and_explain_are_not_dispatched_here():
    """R4：catalog 与 explain 由 cli、mcp 自己处理（组目录、services.explain），commands.dispatch 不再有这两条分支。"""
    loop = run_all(['add notify n --message "hi"'])
    before = json.dumps(loop, sort_keys=True)
    for line in ("catalog", "explain n", "explain"):
        assert K.parse(line)[0] == line.split()[0]   # 解析照旧认得（cli 先 parse 再分流）
        resp = K.run(loop, line)
        assert not resp["ok"] and resp["errors"][0]["code"] == "UNKNOWN_COMMAND"
    assert json.dumps(loop, sort_keys=True) == before

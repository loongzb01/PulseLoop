"""第六轮后续小线 T（smallfix6）创建部分：T4 造成指标重名的修改命令回滚；T3 的 fix 经命令入口原样执行一轮收敛。"""
import copy
import json

import pytest

from pulseloop.authoring import mutations as M
from pulseloop.interfaces import commands
from pulseloop.kernel import graph

pytestmark = pytest.mark.fast_contract


def _loop(names):
    return {"schema": "pulseloop.loop/2", "name": "t", "edges": [],
            "nodes": {"p": {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["x"], "output_schema": {
                "type": "object", "properties": {"s": {"type": "number"}}}}}},
            "iteration": {"metrics": [{"name": n, "from": "p.s"} for n in names]}}


@pytest.mark.parametrize("command", [
    "set iteration.metrics.1.name v",                                  # 改名撞上已有的
    'iterate --metric "v=p.s" --metric "v=p.s"',                       # 整表替换成两个同名
])
def test_t4_command_that_creates_a_duplicate_metric_fails_and_rolls_back(command):
    loop = _loop(["v", "w"])
    before = json.dumps(loop, ensure_ascii=False)
    r = commands.run(loop, command)
    assert r["ok"] is False and [e["code"] for e in r["errors"]] == ["DUPLICATE_METRIC"], r
    assert json.dumps(loop, ensure_ascii=False) == before                # loop 逐字节不变
    err = r["errors"][0]
    assert "回滚" in err["hint"] and "v_" in err["hint"]
    again = commands.run(loop, err["fix"])                                # fix 原样执行：成立、不改 loop
    assert again["ok"] is True, again
    assert json.dumps(loop, ensure_ascii=False) == before


def test_t4_mutations_entry_rolls_back_too():
    loop = _loop(["v", "w"])
    snapshot = copy.deepcopy(loop)
    r = M.set(loop, "iteration", "metrics.1.name", "v")
    assert not r["ok"] and r["errors"][0]["code"] == "DUPLICATE_METRIC" and loop == snapshot


def test_t4_preexisting_duplicate_does_not_block_other_edits():
    """只拦新出现的错误（_FAIL_CODES 的现有行为）：loop 里原本就有重名时，修别处的命令照常成功。"""
    loop = _loop(["v", "v"])
    r = commands.run(loop, "set p.timeout_seconds 9")
    assert r["ok"] is True and loop["nodes"]["p"]["timeout_seconds"] == 9
    assert [e["code"] for e in M.validate(loop)["errors"]] == ["DUPLICATE_METRIC"]


@pytest.mark.parametrize("names", [["v", "v", "v", "v_1"], ["v", "w", "v", "v", "v_2"]])
def test_t3_all_fixes_executed_verbatim_converge_in_one_round(names):
    """T3：同一次 check 的各条 DUPLICATE_METRIC fix 名字互不相同；经命令入口逐条原样执行后没有 DUPLICATE_METRIC。"""
    loop = _loop(names)
    fixes = [e["fix"] for e in graph.check(loop) if e["code"] == "DUPLICATE_METRIC"]
    assert len({f.rsplit(" ", 1)[-1] for f in fixes}) == len(fixes)
    for fix in fixes:
        assert commands.run(loop, fix)["ok"] is True, fix
    assert [e["code"] for e in graph.check(loop)] == []

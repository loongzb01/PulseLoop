"""mutations + patterns：用命令序列搭出 tests/contracts/examples 的三个 loop，
结构等价（节点种类、边、条件、retry、boundary 一致，这里直接用相同 id），
全程每步 Response.ok 为真，最后 summary.valid 为真。另测回滚与 next 推断。
"""
import copy
import json
from pathlib import Path

import pytest

from pulseloop.authoring import mutations as M
from pulseloop.authoring import patterns as P
from pulseloop.kernel import types

pytestmark = pytest.mark.fast_contract

EXAMPLES = Path(__file__).resolve().parents[1] / "contracts" / "examples"


def load(name):
    return json.loads((EXAMPLES / name).read_text())


def canon(loop):
    """结构等价比较：不看 title/template/description 这些给人看的字段，边不看顺序。"""
    return {
        "name": loop["name"],
        "vars": loop.get("vars", {}),
        "nodes": loop.get("nodes", {}),
        "edges": sorted(json.dumps(e, sort_keys=True, ensure_ascii=False) for e in loop.get("edges", [])),
        "iteration": loop.get("iteration"),
        "publish": loop.get("publish"),
        "boundary": loop.get("boundary"),
    }


def must(resp):
    assert not types.validate("response", resp), "Response 要过 catalog.schema 的 $defs/response"
    assert resp["ok"], resp["errors"]
    return resp


def build_coding():
    loop = must(M.init("coding_loop"))["result"]
    steps = [
        M.declare_var(loop, "task", description="要做的改动", required=True),
        M.add(loop, "agent", "engineer",
              params={"task": "{{vars.task}}", "backend": "dsh", "write_paths": ["src/", "tests/"]}),
        M.add(loop, "check", "tests", params={"provider": "tests", "args": {"command": "pytest -q"}}),
        P.then(loop, "engineer", "tests"),
        P.retry(loop, "tests", "engineer", 2),
        M.add(loop, "judge", "review",
              params={"prompt": "审查本次 diff 是否只做了任务要求的事且有测试覆盖", "model": "deepseek-v4-flash"}),
        P.branch(loop, "tests", "review"),
        P.retry(loop, "review", "engineer", 2),
        M.add(loop, "gate", "approve",
              params={"mode": "human", "reason": "merge_review", "prompt": "合并到 main 吗"}),
        P.branch(loop, "review", "approve"),
        M.set(loop, "approve", "ends", "success"),
        M.set_publish(loop, to="main"),
        M.set_boundary(loop, write_paths=["src/", "tests/"], forbid_paths=[".agent/", "secrets/"],
                       commands={"forbid": ["git push", "rm -rf", "curl"]}, network=False,
                       budget={"cost": 5, "currency": "USD", "minutes": 60, "rounds": 1},
                       on_violation="ask"),
    ]
    return loop, steps


def build_ui_locate():
    loop = must(M.init("ui_locate"))["result"]
    steps = [
        M.declare_var(loop, "instruction", description="要找的界面元素", required=True),
        M.add(loop, "program", "capture", params={"node_file": "scripts/capture_full.node.yaml"}),
        M.add(loop, "program", "ground_coarse",
              params={"node_file": "scripts/ground_coarse.node.yaml", "args": {"instruction": "{{vars.instruction}}"}}),
        M.add(loop, "program", "crop", params={"node_file": "scripts/crop.node.yaml", "args": {"size": 512}}),
        M.add(loop, "program", "ground_fine",
              params={"node_file": "scripts/ground_fine.node.yaml", "args": {"instruction": "{{vars.instruction}}"}}),
        M.add(loop, "program", "convert", params={"node_file": "scripts/convert.node.yaml"}),
        M.add(loop, "notify", "not_found", params={"message": "没找到：{{vars.instruction}}"}),
        P.then(loop, "capture", "ground_coarse"),
        P.branch_field(loop, "ground_coarse", "found", True, "crop", "not_found"),
        P.then(loop, "crop", "ground_fine"),
        P.branch_field(loop, "ground_fine", "found", True, "convert"),
        P.branch_field(loop, "ground_fine", "found", False, "not_found"),
        P.retry(loop, "ground_fine", "crop", 1, when={"field": "found", "equals": False}),
        M.set(loop, "convert", "ends", "success"),
        M.set(loop, "not_found", "ends", "failure"),
        M.set_boundary(loop, write_paths=["tmp/"], network=True),
    ]
    return loop, steps


def build_iterative():
    loop = must(M.init("strategy_tune"))["result"]
    steps = [
        M.add(loop, "agent", "tune",
              params={"task": "根据 state/last_result.json 调整 params.yaml 里的参数", "write_paths": ["params.yaml"]}),
        M.add(loop, "program", "backtest",
              params={"argv": ["python3", "backtest.py", "--params", "params.yaml"],
                      "output_schema": {"required": ["sharpe"]}},
              timeout_seconds=300),
        M.add(loop, "check", "sanity",
              params={"provider": "script", "args": {"node_file": "checks/sanity.node.yaml"}}),
        M.add(loop, "gate", "ok"),
        P.then(loop, "tune", "backtest"),
        P.then(loop, "backtest", "sanity"),
        P.then(loop, "sanity", "ok"),
        M.set_iteration(loop, max_rounds=100,
                        metrics=[{"name": "sharpe", "from": "backtest.sharpe"}],
                        accept=["builtin:improve --metric sharpe --min-delta 0.01", "builtin:no_regress"],
                        exit=["builtin:reached --metric sharpe --value 2.0", "builtin:budget"],
                        select="best", review_every=20, prune={"stall": 10},
                        restart={"from": "best"}, pause=["builtin:stall 10"]),
        M.set_boundary(loop, write_paths=["params.yaml", "state/"],
                       commands={"allow": ["python3"]},
                       budget={"cost": 50, "currency": "USD", "minutes": 600, "rounds": 100}),
    ]
    return loop, steps


@pytest.mark.parametrize("builder,fname", [
    (build_coding, "loop_coding.json"),
    (build_ui_locate, "loop_ui_locate.json"),
    (build_iterative, "loop_iterative.json"),
])
def test_command_sequence_builds_example(builder, fname):
    loop, steps = builder()
    for s in steps:
        must(s)
    v = M.validate(loop)
    assert v["ok"], v["errors"]
    assert v["summary"]["valid"]
    assert canon(loop) == canon(load(fname))


def test_remove_node_and_edge():
    loop = must(M.init("x"))["result"]
    must(M.add(loop, "gate", "a"))
    must(M.add(loop, "gate", "b"))
    must(M.add(loop, "gate", "c"))
    must(P.then(loop, "a", "b"))
    must(P.then(loop, "b", "c"))
    must(M.remove(loop, "b"))  # 连带删两条边
    assert set(loop["nodes"]) == {"a", "c"}
    assert loop["edges"] == []
    must(P.then(loop, "a", "c"))
    must(M.remove(loop, "a", "c"))  # 只删边
    assert set(loop["nodes"]) == {"a", "c"}
    assert loop["edges"] == []


def test_failed_command_rolls_back():
    loop = must(M.init("x"))["result"]
    must(M.add(loop, "check", "a", params={"provider": "tests"}))
    must(M.add(loop, "program", "b", params={"argv": ["ls"]}, timeout_seconds=5))
    must(P.then(loop, "a", "b"))
    before = copy.deepcopy(loop)

    bad = [
        P.then(loop, "a", "a"),                    # 自环
        P.then(loop, "a", "b"),                    # 重复边
        P.then(loop, "b", "a"),                    # 成环
        P.then(loop, "a", "zzz"),                  # 节点不存在
        P.retry(loop, "a", "b", 2),                # b 不是 a 的祖先
        P.branch_field(loop, "a", "verdict", "pass", "b"),  # check 只能用 status
        P.branch(loop, "a"),                       # 没给目标
        M.add(loop, "check", "a"),                 # id 冲突
        M.add(loop, "tool", "c"),                  # 种类不在闭集
        M.add(loop, "check", "c"),                 # 缺必填 provider（schema 拒绝）
        M.set(loop, "zzz", "ends", "success"),     # 目标不存在
        M.set(loop, "b", "ends", "bogus"),         # 值不在枚举（schema 拒绝）
        M.set_boundary(loop, human_required_before=["zzz"]),  # 引用了不存在的节点
        M.set_boundary(loop, bogus_field=1),       # boundary 没这个字段
        M.set_iteration(loop, metrics=[{"name": "m", "from": "zzz.sharpe"}]),  # 节点不存在
    ]
    for resp in bad:
        assert not types.validate("response", resp)
        assert not resp["ok"], resp
        assert resp["result"] is None and resp["errors"], resp
        assert loop == before, f"失败后 loop 要整体回滚：{resp['errors']}"


def test_soft_errors_do_not_block_command():
    """还没搭完的状态（孤立节点、缺 gate、未声明变量）不挡命令，只反映在 summary.valid。"""
    loop = must(M.init("x"))["result"]
    must(M.add(loop, "agent", "eng", params={"task": "{{vars.task}}"}))
    assert not M.validate(loop)["ok"]  # UNDECLARED_VAR + 单节点无边界 OK，但 var 没声明
    must(M.declare_var(loop, "task", required=True))
    assert M.validate(loop)["ok"]  # 单节点 loop 合法
    must(M.add(loop, "agent", "eng2", params={"task": "做另一件事"}))
    v = M.validate(loop)
    assert not v["ok"] and any(e["code"] == "ISOLATED" for e in v["errors"])


def test_next_empty_loop():
    """空 loop：过 schema（nodes 可为空），graph 报 EMPTY，init 的 ok 为真、valid 为假、next 是可执行的 catalog。"""
    resp = must(M.init("x"))
    assert not resp["summary"]["valid"]
    assert resp["summary"]["nodes"] == 0
    assert resp["next"][0]["command"] == "catalog" and "add" in resp["next"][0]["why"]
    v = M.validate(resp["result"])
    assert not v["ok"] and [e["code"] for e in v["errors"]] == ["EMPTY"]


def test_next_single_node_points_to_catalog_for_add():
    loop = must(M.init("x"))["result"]
    resp = must(M.add(loop, "gate", "a"))
    assert resp["summary"]["valid"]  # 单节点合法
    assert [n["command"] for n in resp["next"]] == ["catalog"]
    assert "add" in resp["next"][0]["why"]
    must(M.add(loop, "gate", "b"))
    # 连边需要作者选方向，next 给可执行的查询，why 保留连边指引。
    next_steps = M.validate(loop)["next"]
    assert [step["command"] for step in next_steps] == ["catalog"]
    assert "选择上游或下游" in next_steps[0]["why"]


def test_next_missing_gate():
    loop = must(M.init("x"))["result"]
    must(M.add(loop, "program", "a", params={"argv": ["ls"]}, timeout_seconds=5))
    must(M.add(loop, "program", "b", params={"argv": ["ls"]}, timeout_seconds=5))
    must(P.then(loop, "a", "b"))
    resp = must(M.set_boundary(loop, human_required_before=["b"]))
    assert not resp["summary"]["valid"]
    assert resp["next"][0]["command"].startswith("add gate")


def test_next_all_valid():
    loop, _ = build_coding()
    resp = M.validate(loop)
    assert resp["ok"]
    assert [n["command"] for n in resp["next"]] == ["validate"]


def test_init_from_template_and_unknown():
    resp = must(M.init("my_loop", template="coding"))
    loop = resp["result"]
    assert loop["template"] == "coding" and loop["name"] == "my_loop"
    assert M.validate(loop)["ok"]
    resp = M.init("x", template="nope")
    assert not resp["ok"] and resp["errors"][0]["code"] == "UNKNOWN_TEMPLATE"
    resp = M.init("Bad Name")
    assert not resp["ok"] and resp["errors"][0]["code"] == "BAD_NAME"


def test_set_into_scalar_is_bad_path_not_exception():
    """审计场景：set fine.timeout_seconds.x=1 落到标量上，必须返回 BAD_PATH 的 Response，不许抛。"""
    loop = must(M.init("x"))["result"]
    must(M.add(loop, "program", "fine", params={"argv": ["ls"]}, timeout_seconds=300))
    resp = M.set(loop, "fine", "timeout_seconds.x", 1)
    assert not types.validate("response", resp)
    assert not resp["ok"] and resp["errors"][0]["code"] == "BAD_PATH"
    assert loop["nodes"]["fine"]["timeout_seconds"] == 300  # 没被改
    resp = M.set(loop, "fine", "params.argv.9", "x")  # 下标越界
    assert not resp["ok"] and resp["errors"][0]["code"] == "BAD_PATH"


def test_set_null_deletes_key():
    """session_from 这类设置要能撤掉：值为 null 删除该键（doctor 的 BAD_SESSION fix 依赖这个写法）。"""
    loop = must(M.init("x"))["result"]
    must(M.add(loop, "agent", "a", params={"task": "t"}))
    must(M.add(loop, "agent", "b", params={"task": "t2"}))
    must(P.then(loop, "a", "b"))
    must(M.set(loop, "b", "params.session_from", "a"))
    assert loop["nodes"]["b"]["params"]["session_from"] == "a"
    must(M.set(loop, "b", "params.session_from", None))
    assert "session_from" not in loop["nodes"]["b"]["params"]
    assert M.validate(loop)["ok"]


def test_publish_command_set_update_off():
    """publish 命令（发布不是节点）：设置/更新顶层 publish，--off 删除；未知字段与缺 to 被拒且回滚。"""
    loop = must(M.init("x"))["result"]
    must(M.add(loop, "gate", "a"))
    resp = must(M.set_publish(loop, to="main"))
    assert loop["publish"] == {"to": "main"}
    assert resp["result"] == {"publish": ["to"]}
    # 更新已有 publish 不必再给 to
    must(M.set_publish(loop, fast_forward_only=False, require_human=False))
    assert loop["publish"] == {"to": "main", "fast_forward_only": False, "require_human": False}
    # 未知字段被拒，loop 不动
    before = copy.deepcopy(loop)
    resp = M.set_publish(loop, bogus=1)
    assert not resp["ok"] and resp["errors"][0]["code"] == "UNKNOWN_FIELD"
    assert resp["errors"][0]["fix"] == "catalog" and "publish --to" in resp["errors"][0]["hint"]   # A-06：写法在 hint
    assert loop == before
    # 非法值过不了 schema，整体回滚
    resp = M.set_publish(loop, to="")
    assert not resp["ok"] and resp["errors"][0]["code"].startswith("SCHEMA")
    assert loop == before
    # 新建时缺 to 被拒
    other = must(M.init("y"))["result"]
    must(M.add(other, "gate", "a"))
    resp = M.set_publish(other, fast_forward_only=False)
    assert not resp["ok"] and resp["errors"][0]["code"] == "MISSING_ARG"
    assert "publish" not in other
    # --off 删除；本来就没有 publish 时 --off 也 ok
    must(M.set_publish(loop, off=True))
    assert "publish" not in loop
    must(M.set_publish(loop, off=True))


def test_reserved_ids():
    for rid in ("vars", "boundary", "iteration"):
        loop = must(M.init("x"))["result"]
        resp = M.add(loop, "gate", rid)
        assert not resp["ok"] and resp["errors"][0]["code"] == "RESERVED_ID"
        assert resp["errors"][0]["fix"] == "catalog" and f"{rid}_node" in resp["errors"][0]["hint"]   # A-06
        assert loop["nodes"] == {}


def test_failed_add_fix_is_executable_after_rollback():
    """缺必填参数的 add 被回滚后，先查目录，hint 指明补参数重发，不能 set 不存在的节点。"""
    from pulseloop.interfaces import commands

    loop = must(M.init("x"))["result"]
    resp = M.add(loop, "check", "tests")  # 缺必填 provider
    assert not resp["ok"]
    assert loop["nodes"] == {}  # 回滚干净
    fix = resp["errors"][0]["fix"]
    assert fix == "catalog"
    assert "add check tests" in resp["errors"][0]["hint"]
    assert "set tests." not in fix
    assert commands.parse(fix)[0] == "catalog"   # R4：catalog 由 cli/mcp 执行，这里只核对可解析
    assert loop["nodes"] == {}


def test_duplicate_edge_fix_does_not_remove_existing():
    """审计场景：重复边被拒时 fix 不建议 remove 原有的合法边。"""
    loop = must(M.init("x"))["result"]
    must(M.add(loop, "gate", "a"))
    must(M.add(loop, "gate", "b"))
    must(P.then(loop, "a", "b"))
    before = copy.deepcopy(loop)
    resp = P.then(loop, "a", "b")
    assert not resp["ok"]
    assert loop == before  # 原边还在
    fix = resp["errors"][0]["fix"]
    assert fix.startswith("validate"), fix
    assert "remove" not in fix


def test_cycle_fix_keeps_original_loop():
    """成环被拒时已回滚，fix 不能指向环上的边（那是合法的原边）。"""
    loop = must(M.init("x"))["result"]
    must(M.add(loop, "gate", "a"))
    must(M.add(loop, "gate", "b"))
    must(M.add(loop, "gate", "c"))
    must(P.then(loop, "a", "b"))
    must(P.then(loop, "b", "c"))
    before = copy.deepcopy(loop)
    resp = P.then(loop, "c", "a")
    assert not resp["ok"] and resp["errors"][0]["code"] == "CYCLE"
    assert loop == before
    assert resp["errors"][0]["fix"].startswith("validate")

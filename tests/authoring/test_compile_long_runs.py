"""long-runs：步骤级时限（timeout/idle）与步骤级写路径（write）。

设计稿写人话时长，编译成节点 timeout_seconds/idle_timeout_seconds；write 只给 agent，编译成 params.write_paths，
须在 boundary.write 之内。verify 照比这三项（不再丢掉时限），explain 念出非默认时限与"只许写"。
不写这三项的设计稿（README、两份 evals）编出来和以前一样：节点上没有时限、agent 没有 write_paths。
"""
import asyncio
from copy import deepcopy
import json

import pytest

from pulseloop.authoring.compile import compile, seconds, verify
from tests.authoring.test_compile import ROOT, built, codes, spec, step

pytestmark = pytest.mark.fast_contract


@pytest.mark.parametrize("text,value", [("2h", 7200), ("15m", 900), ("90s", 90), ("1h30m", 5400),
                                        ("1h0m5s", 3605), ("0m", 0), ("15min", None), ("", None), ("h", None)])
def test_duration_words(text, value):
    assert seconds(text) == value


def test_step_limits_compile_to_node_fields_and_verify_compares_them():
    source = spec(step("code", "agent", timeout="2h", idle="20m"),
                  step("tests", "check", timeout="1h30m", idle="15m"),
                  step("ask", "model", timeout="90s"))
    loop = built(source).loop
    assert (loop["nodes"]["code"]["timeout_seconds"], loop["nodes"]["code"]["idle_timeout_seconds"]) == (7200, 1200)
    assert (loop["nodes"]["tests"]["timeout_seconds"], loop["nodes"]["tests"]["idle_timeout_seconds"]) == (5400, 900)
    assert loop["nodes"]["ask"]["timeout_seconds"] == 90 and "idle_timeout_seconds" not in loop["nodes"]["ask"]
    # 以前 verify 把时限丢掉不比；现在 loop 上的时限只能来自设计稿
    dropped = deepcopy(loop)
    del dropped["nodes"]["code"]["timeout_seconds"]
    assert [e["code"] for e in verify(source, dropped)] == ["DESIGN_MISMATCH"]
    changed = deepcopy(loop)
    changed["nodes"]["tests"]["idle_timeout_seconds"] = 60
    assert [e["code"] for e in verify(source, changed)] == ["DESIGN_MISMATCH"]
    extra = deepcopy(built(spec(step("code", "agent"))).loop)
    extra["nodes"]["code"]["timeout_seconds"] = 60   # 手改 loop 加的时限设计稿里没有
    assert [e["code"] for e in verify(spec(step("code", "agent")), extra)] == ["DESIGN_MISMATCH"]


@pytest.mark.parametrize("change,code,at", [
    ({"timeout": "0h"}, "STEP_LIMIT_ZERO", "/steps/0/timeout"),
    ({"idle": "0s"}, "STEP_LIMIT_ZERO", "/steps/0/idle"),
    ({"timeout": "10m", "idle": "20m"}, "IDLE_OVER_TIMEOUT", "/steps/0/idle"),
])
def test_bad_limits_are_design_errors(change, code, at):
    result = compile(spec(step("code", "agent", **change)), {})
    assert codes(result) == {code}
    assert result.errors[0]["at"] == at


@pytest.mark.parametrize("kind,key", [("gate", "timeout"), ("gate", "idle"), ("model", "idle"), ("notify", "idle")])
def test_limits_only_for_kinds_that_use_them(kind, key):
    source = spec(step("first", "agent"), step("x", kind, **{key: "5m"}))
    result = compile(source, {})
    assert codes(result) == {"STEP_LIMIT_KIND"}
    assert result.errors[0]["at"] == f"/steps/1/{key}"


def test_no_infinite_timeout_in_schema():
    for value in ("inf", "forever", "0", "none", 0, None):
        result = compile(spec(step("code", "agent", timeout=value)), {})
        assert result.loop is None and {e["code"] for e in result.errors} == {"DESIGN_SCHEMA"}


def scoped(*steps, write):
    source = spec(*steps)
    source["boundary"]["write"] = write
    return source


def test_step_write_compiles_to_agent_write_paths_and_is_verified():
    source = scoped(step("code", "agent", write=["src/", "tests/unit"]), step("docs", "agent", write=[]),
                    write=["src", "tests/", "README.md"])
    loop = built(source).loop
    assert loop["nodes"]["code"]["params"]["write_paths"] == ["src/", "tests/unit"]
    assert loop["nodes"]["docs"]["params"]["write_paths"] == []   # 空数组：这一步禁写
    widened = deepcopy(loop)
    widened["nodes"]["code"]["params"]["write_paths"] = ["src/", "tests/"]
    assert [e["code"] for e in verify(source, widened)] == ["DESIGN_MISMATCH"]
    unscoped = deepcopy(loop)
    del unscoped["nodes"]["code"]["params"]["write_paths"]
    assert [e["code"] for e in verify(source, unscoped)] == ["DESIGN_MISMATCH"]


def test_step_write_outside_boundary_names_path_and_boundary():
    source = scoped(step("code", "agent", write=["src/", "docs/guide.md", "README.md"]), write=["src/", "README.md"])
    result = compile(source, {})
    assert codes(result) == {"STEP_WRITE_OUTSIDE"}
    (error,) = result.errors
    assert error["at"] == "/steps/0/write/1"
    assert "docs/guide.md" in error["message"] and '["src/","README.md"]' in error["message"]
    assert "boundary.write" in error["fix"]


@pytest.mark.parametrize("kind", ["check", "judge", "program", "model", "notify"])
def test_step_write_is_agent_only(kind):
    extra = {"program": {"node_file": "p.node.yaml"}} if kind == "program" else {}
    result = compile(spec(step("first", "agent"), step("x", kind, write=["src/"], **extra)), {})
    assert "STEP_WRITE_KIND" in {e["code"] for e in result.errors}


def designs():
    yield json.loads((ROOT / "tests/contracts/examples/design_readme.json").read_text())
    for name in ("coding_loop", "ui-locate"):
        yield json.loads((ROOT / "evals/fixtures" / name / "design.json").read_text())


@pytest.mark.parametrize("index", range(3))
def test_designs_without_limits_or_write_are_unchanged(index):
    """不写 timeout/idle/write 就是种类默认与全局 boundary.write：编出的节点不带这三项。"""
    from evals.run_eval import FIXTURES, catalog_for
    source = list(designs())[index]
    catalog = catalog_for(FIXTURES / ("ui-locate" if index == 2 else "coding_loop"))
    result = compile(source, catalog)
    assert not result.errors, result.errors
    for node in result.loop["nodes"].values():
        assert "timeout_seconds" not in node and "idle_timeout_seconds" not in node
        assert "write_paths" not in node["params"]


def test_explain_reads_out_non_default_limits_and_step_write():
    from pulseloop.services.explain import explain
    from evals.run_eval import FIXTURES, catalog_for
    source = json.loads((ROOT / "tests/contracts/examples/design_long_run.json").read_text())
    loop = built(source, catalog_for(FIXTURES / "coding_loop")).loop
    lines = asyncio.run(explain(loop)).data["lines"]
    code = next(line for line in lines if " code：" in line)
    tests = next(line for line in lines if " tests：" in line)
    assert "只许写 src/、tests/" in code
    assert "最长跑 2 小时，超时算失败" in code and "20 分钟没有输出算卡死" in code
    # check 的 idle 默认等于总时限：写了 15m 就是收紧，要念
    assert "最长跑 1 小时 30 分钟" in tests and "15 分钟没有输出算卡死" in tests
    default = built(spec(step("code", "agent", timeout="4h", idle="15m"), step("tests", "check", timeout="1h"))).loop
    lines = asyncio.run(explain(default)).data["lines"]
    assert "最长跑" not in lines[1] and "卡死" not in lines[1]   # 写的正好是默认，也不念
    assert "最长跑" not in lines[2] and "卡死" not in lines[2]   # check 不写 idle：等于总时限，不念


@pytest.mark.parametrize("kind,params", [
    ("agent", {"task": "x"}), ("agent", {"task": "x", "backend": "claude"}),
    ("judge", {"prompt": "x", "backend": "claude"}), ("judge", {"prompt": "x", "provider": "deepseek"}),
    ("check", {"provider": "tests"}), ("program", {"argv": ["true"]}), ("model", {"prompt": "x"}),
    ("notify", {"message": "x"}), ("gate", {"mode": "human"}),
])
@pytest.mark.parametrize("timeout", [None, 300, 7200])
def test_explain_defaults_match_runtime(tmp_path, kind, params, timeout):
    """explain 不加载 runtime，自己存一份默认规则；逐种类、逐时限核对与 NodeContext 算出的一致。"""
    from pulseloop.runtime.nodes import base
    from pulseloop.services import explain
    assert explain.DEFAULT_TIMEOUT == base.DEFAULT_TIMEOUT
    assert (explain.OTHER_TIMEOUT, explain.DEFAULT_IDLE) == (base.OTHER_TIMEOUT, base.DEFAULT_IDLE)
    node = {"kind": kind, **({"timeout_seconds": timeout} if timeout else {})}
    ctx = base.NodeContext(loop={}, node_id="n", node_def=node, attempt=1, params=params, inputs={}, vars={},
                           input_digest="0" * 64, workspace=tmp_path, run_dir=tmp_path, node_dir=tmp_path)
    default = explain.DEFAULT_TIMEOUT.get(kind, explain.OTHER_TIMEOUT)
    assert ctx.timeout == (timeout or default)
    assert ctx.idle_timeout == explain.default_idle(kind, params, ctx.timeout)

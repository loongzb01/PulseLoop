"""retry-continue（2026-11-26）authoring 侧：A1-3 编译 on_fail.mode；A1-2 的错误透到设计稿坐标；
A1-4 目录设计段的字段表与规则带 mode；A1-5 retry 模式命令写 mode。"""
from pathlib import Path

import pytest
import yaml

from pulseloop.authoring import catalog, mutations as M, patterns as P
from pulseloop.authoring.compile import compile
from pulseloop.kernel.events import digest
from tests.authoring.test_compile import built, codes, spec, step

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.fast_contract


def design(mode=None, *, back="write", review_kind="judge", maximum=2, writer="agent"):
    on_fail = {"means": "不通过", "back_to": back, "max": maximum, "exhausted": "failure"}
    if mode is not None:
        on_fail["mode"] = mode
    return spec(step("write", writer, **({"program": {"node_file": "x.node.yaml"}} if writer == "program" else {})),
                {"id": "review", "kind": review_kind, "does": "审阅", "on_fail": on_fail})


def test_a1_3_continue_compiles_to_retry_mode():
    """A1-3：on_fail.mode=continue 编成 retry.mode=continue，反向核对通过。"""
    loop = built(design("continue")).loop
    assert loop["nodes"]["review"]["retry"] == {"from": "write", "max": 2, "mode": "continue"}


def test_a1_3_redo_and_absent_compile_to_identical_loop():
    """A1-3 / A1-1：redo 不落字段；不写 mode 与写 redo 编出同一份产物，loop_digest 相同，产物里没有 mode。"""
    plain, redo = built(design()).loop, built(design("redo")).loop
    assert plain == redo and digest(plain) == digest(redo)
    assert "mode" not in plain["nodes"]["review"]["retry"]
    assumed = built(design({"value": "continue", "assumed": True})).loop
    assert assumed["nodes"]["review"]["retry"]["mode"] == "continue"


@pytest.mark.parametrize("where", ["max0", "agent_no_when"])
def test_a1_3_continue_without_business_retry_is_an_error(where):
    """A1-3：on_fail 没编成节点 retry 的两种情形（max=0；agent 无 when 的 on_fail 迁成原地配额）写了 continue，编译报错，不静默丢。"""
    if where == "max0":
        source = design("continue", maximum=0)
        at = "/steps/1/on_fail/mode"
    else:
        source = spec(step("write", maximum=2, on_fail={"means": "后端出错", "back_to": "write", "max": 2,
                                                       "exhausted": "failure", "mode": "continue"}))
        at = "/steps/0/on_fail/mode"
    result = compile(source, {})
    assert "CONTINUE_WITHOUT_RETRY" in codes(result)
    assert [e["at"] for e in result.errors if e["code"] == "CONTINUE_WITHOUT_RETRY"] == [at]
    # redo 在同样位置是默认值，不报
    redo = compile(design("redo", maximum=0) if where == "max0" else spec(step("write", maximum=2)), {})
    assert "CONTINUE_WITHOUT_RETRY" not in {e["code"] for e in redo.errors}


def test_a1_2_continue_back_to_non_agent_reported_in_design_terms():
    """A1-2 透到设计稿：back_to 指向非 agent 步骤时报 CONTINUE_NOT_AGENT，位置在 on_fail.mode，措辞用设计稿字段。"""
    result = compile(design("continue", back="review"), {})
    errs = [e for e in result.errors if e["code"] == "CONTINUE_NOT_AGENT"]
    assert [e["at"] for e in errs] == ["/steps/1/on_fail/mode"]
    assert "on_fail.mode" in errs[0]["message"] and "on_fail.back_to" in errs[0]["message"]
    assert "retry." not in errs[0]["message"] and "set " not in errs[0]["fix"]


def test_a1_4_design_catalog_lists_mode_within_budget():
    """A1-4：设计段字段表的 on_fail 行有 mode=redo/continue，规则段说明两种方式；三段各 ≤2000 token（既有测试另有四种口径）。"""
    cat = catalog.build({}, [])
    text = catalog.render(cat, "design")
    assert "on_fail means* back_to* max* exhausted*=failure/ask when{field,equals或in} mode=redo/continue" in text
    assert "continue：不撤回" in text and "back_to须agent" in text
    assert all(catalog.token_count(catalog.render(cat, p)) <= catalog.TOKEN_LIMIT for p in ("design", "fill", "commands"))


def test_a1_5_retry_pattern_writes_mode_and_matches_commands_yaml():
    """A1-5：retry 模式命令 mode=continue 写进 retry，redo/不给不落字段；目录 usage 与 commands.yaml 一致、--mode 列为选项。"""
    loop = M.init("t")["result"]
    for nid, kind, extra in (("write", "agent", {"task": "t"}), ("review", "judge", {"prompt": "p"})):
        assert M.add(loop, kind, nid, extra)["ok"]
    assert P.then(loop, "write", "review")["ok"]
    assert P.retry(loop, "review", "write", 2, None, "continue")["ok"]
    assert loop["nodes"]["review"]["retry"] == {"from": "write", "max": 2, "mode": "continue"}
    assert P.retry(loop, "review", "write", 2, None, "redo")["ok"]
    assert loop["nodes"]["review"]["retry"] == {"from": "write", "max": 2}
    spec_ = next(c for c in yaml.safe_load((ROOT / ".agent/commands.yaml").read_text())["commands"] if c["name"] == "retry")
    assert spec_["usage"] == catalog.PATTERNS["retry"]["usage"] == "retry a --from b --max n [--when 字段=值] [--mode redo|continue]"
    assert any(a["name"] == "--mode" for a in spec_["args"]) and "mode" in spec_["returns"]


def test_a1_2_mutation_creating_continue_to_non_agent_rolls_back():
    """A1-2：retry --mode continue 回到非 agent 是命令本身搭错，整体回滚并报 CONTINUE_NOT_AGENT。"""
    loop = M.init("t")["result"]
    assert M.add(loop, "program", "a", {"argv": ["true"]}, timeout_seconds=5)["ok"]
    assert M.add(loop, "judge", "j", {"prompt": "p"})["ok"]
    assert P.then(loop, "a", "j")["ok"]
    out = P.retry(loop, "j", "a", 1, None, "continue")
    assert "retry" not in loop["nodes"]["j"]
    assert not out["ok"] and [e["code"] for e in out["errors"]] == ["CONTINUE_NOT_AGENT"]
    # 回滚后 j 没有 retry，graph 的 set …retry.mode null 照做会建出空 retry：回滚的 fix 改给 validate，写法进 hint
    assert out["errors"][0]["fix"] == "validate" and "--from 指向 agent" in out["errors"][0]["hint"]

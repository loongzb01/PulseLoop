"""A1-1（retry-continue，2026-11-26）：loop 节点的 retry 与设计稿 on_fail 加可选 mode=redo/continue；
不写 mode 的形状不变（既有正例照过），取值闭集。"""
import copy

import pytest

from tests.contracts.test_schemas import example, validator


@pytest.mark.fast_contract
@pytest.mark.parametrize("schema,fname", [("loop", "loop_retry_continue.json"), ("design", "design_retry_continue.json")])
def test_a1_1_mode_examples_pass(schema, fname):
    """A1-1：两个取值、设计稿里的 assumed 包装都合法。"""
    errors = list(validator(schema).iter_errors(example(fname)))
    assert not errors, [e.message for e in errors]


@pytest.mark.fast_contract
@pytest.mark.parametrize("bad", ["Continue", "resume", "", 1, None, True])
def test_a1_1_loop_retry_mode_closed(bad):
    """A1-1 反例：retry.mode 只认 redo/continue。"""
    loop = example("loop_retry_continue.json")
    loop["nodes"]["review"]["retry"]["mode"] = bad
    assert list(validator("loop").iter_errors(loop))


@pytest.mark.fast_contract
@pytest.mark.parametrize("bad", ["Continue", "resume", "", 1, {"value": "again", "assumed": True}])
def test_a1_1_design_on_fail_mode_closed(bad):
    """A1-1 反例：on_fail.mode 只认 redo/continue（含 assumed 包装里的值）。"""
    design = example("design_retry_continue.json")
    design["steps"][1]["on_fail"]["mode"] = bad
    assert list(validator("design").iter_errors(design))


@pytest.mark.fast_contract
def test_a1_1_mode_is_optional():
    """A1-1：不写 mode 合法（等同 redo）；既有正例里没有 mode 也照过。"""
    loop = example("loop_retry_continue.json")
    for nd in loop["nodes"].values():
        nd.get("retry", {}).pop("mode", None)
    design = copy.deepcopy(example("design_retry_continue.json"))
    for s in design["steps"]:
        s.get("on_fail", {}).pop("mode", None)
    assert not list(validator("loop").iter_errors(loop))
    assert not list(validator("design").iter_errors(design))
    coding = example("loop_coding.json")
    assert all("mode" not in nd.get("retry", {}) for nd in coding["nodes"].values())
    assert not list(validator("loop").iter_errors(coding))

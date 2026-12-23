"""设计稿 boundary.on_violation 原样编进 loop.boundary.on_violation；verify 照比；不写时 loop 不带它（缺省 ask）。
设计稿只开放 ask/revert：judge 运行层未实现，design_check（即 compile）报 schema 错误并给可照抄的写法。
"""
from copy import deepcopy

import pytest

from pulseloop.authoring import catalog
from pulseloop.authoring.compile import compile, verify
from tests.authoring.test_compile import built, spec, step

pytestmark = pytest.mark.fast_contract


def guarded(value):
    source = spec(step("code", "agent"))
    source["boundary"]["on_violation"] = value
    return source


@pytest.mark.parametrize("value", ["ask", "revert"])
def test_on_violation_passes_through(value):
    assert built(guarded(value)).loop["boundary"]["on_violation"] == value


def test_assumed_value_is_unwrapped():
    loop = built(guarded({"value": "revert", "assumed": True})).loop
    assert loop["boundary"]["on_violation"] == "revert"


def test_absent_keeps_loop_unchanged():
    loop = built(spec(step("code", "agent"))).loop
    assert "on_violation" not in loop["boundary"]   # 旧设计稿重编译一字不变


def test_verify_compares_on_violation():
    source = guarded("revert")
    loop = built(source).loop
    # 手改成 ask 与设计不符；judge 自 2026-11-01（M7）起 loop.schema 就不认，先按契约拒，同样不放过
    for wrong, code in (("ask", "DESIGN_MISMATCH"), ("judge", "LOOP_SCHEMA")):
        changed = deepcopy(loop)
        changed["boundary"]["on_violation"] = wrong
        assert [e["code"] for e in verify(source, changed)] == [code]
    dropped = deepcopy(loop)
    del dropped["boundary"]["on_violation"]   # 缺省是 ask，与设计的 revert 不符
    assert [e["code"] for e in verify(source, dropped)] == ["DESIGN_MISMATCH"]
    # 手改 loop 加 revert，设计稿没写（即 ask）：也拒
    plain = spec(step("code", "agent"))
    added = deepcopy(built(plain).loop)
    added["boundary"]["on_violation"] = "revert"
    assert [e["code"] for e in verify(plain, added)] == ["DESIGN_MISMATCH"]


def test_explicit_ask_and_absent_are_the_same_semantics():
    plain = spec(step("code", "agent"))
    assert not verify(guarded("ask"), built(plain).loop)
    assert not verify(plain, built(guarded("ask")).loop)


@pytest.mark.parametrize("value", ["judge", {"value": "judge", "assumed": True}])
def test_judge_is_rejected_with_a_copyable_fix(value):
    result = compile(guarded(value), {})
    assert result.loop is None
    assert result.errors == [{
        "code": "DESIGN_SCHEMA", "at": "/boundary/on_violation",
        "message": "boundary.on_violation 不能写 judge：交模型裁决运行层还没实现，设计稿只开放 ask/revert",
        "fix": '改成 "on_violation": "ask"（ask 暂停等人；revert 只回滚越界文件继续）'}]


def test_bad_value_is_a_design_error():
    result = compile(guarded("allow"), {})
    assert result.loop is None and result.errors
    assert any(e["at"].startswith("/boundary/on_violation") for e in result.errors), result.errors


def test_design_catalog_lists_on_violation():
    text = catalog.render(catalog.build({}, []), "design")
    assert "on_violation=ask/revert（越界暂停等人/只回滚越界文件继续）" in text and "judge（" not in text

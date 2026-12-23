"""bughunt3 memory 线 M7：loop.schema 的 boundary.on_violation 只认运行层实现了的 ask/revert，judge 不再过 validate。"""
from copy import deepcopy

import pytest

from pulseloop.kernel import types
from tests.contracts.test_schemas import example, load, validator

pytestmark = pytest.mark.fast_contract


def test_m7_loop_on_violation_has_no_unimplemented_judge():
    field = load("loop")["$defs"]["boundary"]["properties"]["on_violation"]
    assert field["enum"] == ["ask", "revert"] and "judge" in field["description"]   # 描述写明待实现
    assert {m.value for m in types.OnViolation} == {"ask", "revert"}
    loop = deepcopy(example("loop_coding.json"))
    for value, ok in (("ask", True), ("revert", True), ("judge", False)):
        loop["boundary"]["on_violation"] = value
        assert validator("loop").is_valid(loop) is ok, value

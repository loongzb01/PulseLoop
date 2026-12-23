"""设计稿的 boundary.on_violation：可选、缺省 ask，只开放运行层能跑的 ask/revert（2026-11-01 起 loop.schema 同样只认这两个），可带 assumed 标注。"""
from copy import deepcopy

import pytest

from tests.contracts.test_schemas import example, load, validator

pytestmark = pytest.mark.fast_contract


def test_on_violation_is_optional_and_a_subset_of_loop_enum():
    field = load("design")["$defs"]["boundary"]["properties"]["on_violation"]
    loop_field = load("loop")["$defs"]["boundary"]["properties"]["on_violation"]
    assert field["default"] == loop_field["default"] == "ask"
    assert field["anyOf"][0]["enum"] == field["anyOf"][1]["properties"]["value"]["enum"] == ["ask", "revert"]
    assert loop_field["enum"] == ["ask", "revert"]   # M7：judge 运行层未实现，不进契约（原为 loop.schema 另认 judge）
    assert "on_violation" not in load("design")["$defs"]["boundary"]["required"]
    assert validator("design").is_valid(example("design_readme.json"))   # 旧设计稿不带它照样合法
    assert validator("design").is_valid(example("design_on_violation.json"))


@pytest.mark.parametrize("value", ["ask", "revert", {"value": "revert", "assumed": True}])
def test_on_violation_accepts_each_value(value):
    spec = deepcopy(example("design_readme.json"))
    spec["boundary"]["on_violation"] = value
    assert validator("design").is_valid(spec)


@pytest.mark.parametrize("value", ["judge", {"value": "judge", "assumed": True}, "allow", "Revert", "", None, True,
                                   {"value": "skip", "assumed": True},
                                   {"value": "revert"}])
def test_on_violation_rejects_others(value):
    spec = deepcopy(example("design_readme.json"))
    spec["boundary"]["on_violation"] = value
    assert not validator("design").is_valid(spec)

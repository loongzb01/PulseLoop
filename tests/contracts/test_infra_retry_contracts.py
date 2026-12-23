"""基础设施原地重跑契约：新字段可选、缺省为 1，旧定义不带它也合法。"""
from copy import deepcopy

import pytest

from tests.contracts.test_schemas import example, load, validator

pytestmark = pytest.mark.fast_contract


def test_infra_retries_schema_and_backward_compatibility():
    field = load("loop")["$defs"]["node"]["properties"]["infra_retries"]
    assert field["default"] == 1 and field["minimum"] == 0
    assert validator("loop").is_valid(example("loop_infra_retry.json"))
    assert validator("loop").is_valid(example("loop_coding.json"))


@pytest.mark.parametrize("value", [-1, 1.5, "1"])
def test_infra_retries_rejects_invalid_values(value):
    loop = deepcopy(example("loop_infra_retry.json"))
    loop["nodes"]["worker"]["infra_retries"] = value
    assert not validator("loop").is_valid(loop)

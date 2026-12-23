"""设计编译：基础设施配额缺省为 1，旧 agent 故障重试迁移，业务 back_to 保留。"""
import pytest

from pulseloop.authoring.compile import verify
from tests.authoring.test_compile import built, spec, step

pytestmark = pytest.mark.fast_contract


def test_agent_legacy_on_fail_without_when_becomes_infra_quota():
    source = spec(step("write", maximum=2))
    loop = built(source).loop["nodes"]["write"]
    assert loop["infra_retries"] == 2
    assert "retry" not in loop


def test_agent_legacy_back_to_ancestor_without_when_also_stays_in_place():
    source = spec(step("plan"), step("write", maximum=2, back="plan"))
    loop = built(source).loop["nodes"]
    assert loop["write"]["infra_retries"] == 2
    assert "retry" not in loop["write"]
    assert loop["plan"]["infra_retries"] == 1


def test_agent_business_when_keeps_back_to_and_has_independent_infra_quota():
    source = spec(step("write", maximum=2))
    source["steps"][0]["on_fail"]["when"] = {"field": "summary", "equals": "bad"}
    loop = built(source).loop["nodes"]["write"]
    assert loop["infra_retries"] == 1
    assert loop["retry"] == {"from": "write", "max": 2, "when": {"field": "summary", "equals": "bad"}}


@pytest.mark.parametrize("kind", ["check", "judge", "program"])
def test_business_steps_keep_back_to_and_get_default_infra_quota(kind):
    extra = {"program": {"node_file": "worker.node.yaml"}} if kind == "program" else {}
    source = spec(step("worker", kind, maximum=3, **extra))
    catalog = {"installed": {"programs": [
        {"node_file": "worker.node.yaml", "params_schema": {"type": "object", "additionalProperties": False}}]}}
    loop = built(source, catalog).loop["nodes"]["worker"]
    assert loop["infra_retries"] == 1
    assert loop["retry"] == {"from": "worker", "max": 3}


def test_verify_treats_missing_infra_retries_as_schema_default():
    source = spec(step("worker", "check", maximum=1))
    loop = built(source).loop
    loop["nodes"]["worker"].pop("infra_retries")
    assert not verify(source, loop)

"""quota_exhausted：额度用完/限流是独立的失败类型，可带 reset_at 与 retry_after_seconds。"""
from copy import deepcopy

import pytest

from tests.contracts.test_schemas import example, load, validator

pytestmark = pytest.mark.fast_contract


def _failed(**error):
    r = deepcopy(example("result_program_timeout.json"))
    r["error"] = {"kind": "quota_exhausted", "message": "额度用完", **error}
    return r


def test_kind_is_in_enum_alongside_existing_kinds():
    kinds = load("result")["properties"]["error"]["properties"]["kind"]["enum"]
    assert "quota_exhausted" in kinds
    assert {"backend_error", "provider_error", "interrupted"} <= set(kinds)


@pytest.mark.parametrize("extra", [
    {}, {"reset_at": "2026-10-18T09:30:00Z"}, {"retry_after_seconds": 0}, {"retry_after_seconds": 3600},
    {"reset_at": "2026-10-18T09:30:00+08:00", "retry_after_seconds": 120},
])
def test_quota_exhausted_with_optional_fields_is_accepted(extra):
    assert validator("result").is_valid(_failed(**extra))


@pytest.mark.parametrize("extra", [
    {"reset_at": "tomorrow"}, {"reset_at": 1760000000}, {"retry_after_seconds": -1},
    {"retry_after_seconds": 1.5}, {"retry_after_seconds": "60"}, {"resets": "x"},
])
def test_quota_exhausted_rejects_bad_fields(extra):
    assert not validator("result").is_valid(_failed(**extra))


def test_unknown_kind_is_still_rejected():
    r = _failed()
    r["error"]["kind"] = "rate_limited"
    assert not validator("result").is_valid(r)


def test_descriptions_say_quota_exhausted_is_not_retried():
    err = load("result")["properties"]["error"]["properties"]["kind"]["description"]
    assert "quota_exhausted" in err and "infra_retries" in err and "retry.from" in err
    node = load("loop")["$defs"]["node"]["properties"]
    assert "quota_exhausted" in node["infra_retries"]["description"]
    assert "quota_exhausted" in node["retry"]["description"]

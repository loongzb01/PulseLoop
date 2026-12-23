"""U1 model CLI parameters and provider compatibility."""
import pytest

from tests.contracts.test_design import wrap
from tests.contracts.test_schemas import example, validator

pytestmark = pytest.mark.fast_contract


@pytest.mark.parametrize("kind", ["loop", "design"])
def test_u1_backend_and_legacy_provider_examples(kind):
    data = example(f"{kind}_model_cli.json")
    assert validator(kind).is_valid(data)
    api = {"provider": "deepseek", "model": "deepseek-v4-flash"}
    if kind == "loop":
        params = data["nodes"]["proposal"]["params"]
        params.pop("backend")
        params.pop("effort")
        params.update(api, temperature=0.25)
    else:
        data["steps"][0]["with"] = api
    assert validator(kind).is_valid(data)


@pytest.mark.parametrize("invalid", [
    {"provider": "deepseek"}, {"temperature": 0.25}, {"effort": "minimal"},
    {"pool": "team"}, {"executors": [{"backend": "codex", "model": "gpt-6-luna"}]},
])
def test_u1_model_loop_rejects_incompatible_fields(invalid):
    data = example("loop_model_cli.json")
    data["nodes"]["proposal"]["params"].update(invalid)
    assert not validator("loop").is_valid(data)


@pytest.mark.parametrize("annotate", [False, True])
def test_u1_model_design_backend_and_provider_conflict(annotate):
    data = example("design_model_cli.json")
    data["steps"][0]["with"]["provider"] = "deepseek"
    assert not validator("design").is_valid(wrap(data) if annotate else data)

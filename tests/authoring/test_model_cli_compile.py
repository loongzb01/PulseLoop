"""U4 compile and render with capability metadata from the catalogue caller."""
from pathlib import Path
import json

import pytest

from pulseloop.authoring.catalog import build, render
from pulseloop.authoring.compile import compile, verify
from pulseloop.kernel.types import validate

pytestmark = pytest.mark.fast_contract

SPEC = Path(__file__).parents[1] / "contracts/examples/design_model_cli.json"


def source():
    return json.loads(SPEC.read_text())


def catalogue(capability=True, name="codex"):
    entry = {"name": name, "help": "", "default_model": "配置决定", "models": ["配置决定"],
             "read_only_capable": True}
    if capability is not None:
        entry["no_tools_capable"] = capability
    return build({"backends": [entry]}, [])


def test_u4_cli_backend_is_compiled_and_rendered():
    spec, catalog = source(), catalogue()
    result = compile(spec, catalog)
    assert not result.errors
    assert not validate("loop", result.loop)
    assert not verify(spec, result.loop)
    params = result.loop["nodes"]["proposal"]["params"]
    assert {key: params[key] for key in ("backend", "model", "effort")} == spec["steps"][0]["with"]
    assert not {"provider", "temperature", "pool", "executors"} & params.keys()
    assert any(line.startswith("codex") and "无工具" in line for line in render(catalog, "design").splitlines())
    params.pop("effort")
    assert any(error["code"] == "DESIGN_MISMATCH" for error in verify(spec, result.loop))


@pytest.mark.parametrize("capability", [False, None])
def test_u4_backend_without_no_tools_capability_is_rejected(capability):
    result = compile(source(), catalogue(capability))
    assert result.loop is None
    assert result.errors == [{"code": "EXECUTOR_FIELD", "at": "/steps/0/with/backend", "fix": "",
                              "message": "codex 不能当 model 步骤用：未声明支持无工具模式"}]


@pytest.mark.parametrize("selection,code,phrase,fix", [
    ({"pool": "team"}, "EXECUTOR_FIELD", "本版本的 model 步骤不支持 with.pool", "catalog"),
    ({"pool": "team", "backend": "codex"}, "EXECUTOR_FIELD", "本版本的 model 步骤不支持 with.pool", "catalog"),
    ({"provider": "deepseek", "backend": "codex"}, "EXECUTOR_CONFLICT", "backend 与 provider 互斥", ""),
])
def test_u4_model_rejects_pool_and_executor_conflict(selection, code, phrase, fix):
    spec = source()
    spec["steps"][0]["with"] = selection
    result = compile(spec, catalogue())
    assert result.loop is None
    assert len(result.errors) == 1 and result.errors[0]["code"] == code
    assert result.errors[0]["fix"] == fix and phrase in result.errors[0]["message"]


@pytest.mark.parametrize("model,code", [
    (None, "EXECUTOR_FIELD"), ("deepseek/deepseek-flash", "UNKNOWN_MODEL"),
    ("opencode-go/hy4-flash-free", None), ("opencode-go/deepseek-v4.1-flash", None),
])
def test_ur2_opencode_model_requires_explicit_subscription_model(model, code):
    spec = source()
    spec["steps"][0]["with"] = {"backend": "opencode", **({"model": model} if model else {})}
    result = compile(spec, catalogue(name="opencode"))
    if code:
        assert result.loop is None
        assert {error["code"] for error in result.errors} == {code}
        assert result.errors[0]["at"] == "/steps/0/with/model"
        assert "opencode-go/hy4-flash-free" in result.errors[0]["message"] or "订阅模型" in result.errors[0]["message"]
    else:
        assert not result.errors and not verify(spec, result.loop)
        assert result.loop["nodes"]["proposal"]["params"]["model"] == model

"""devin（Cognition Devin CLI）进创建目录（2026-12-10）：设计稿只写 backend 时补默认免费型号 swe-2.1 并记 assumed；
七个主力家族登记在 catalog，gemini-4-carbon/neon 限 low/medium/high 三档，其余四档全支持；可只读能当 judge，
不能当 model 步骤；verify、explain 认得；真实注册全集加 160 个外部程序的三段目录在普通与 python -O 下都不超过 2000。"""
import asyncio
from copy import deepcopy
import json
import subprocess
import sys

import pytest

from pulseloop.authoring import catalog
from pulseloop.authoring.compile import compile, verify
from tests.authoring.test_compile import built, codes, spec, step
from tests.authoring.test_compile_models import real_catalog

pytestmark = pytest.mark.fast_contract
MODELS = [
    "swe-2.1",
    "claude-opus-5.5",
    "claude-fable-5.2",
    "claude-sonnet-5.5",
    "gpt-6.2-astra",
    "gpt-6.3-astra",
    "gemini-4-carbon",
    "gemini-4-neon",
]


def with_devin(kind="agent", **selected):
    return spec(step("worker", kind, **{"with": {"backend": "devin", **selected}}))


def test_devin_registered_in_catalog_lists():
    assert catalog.BACKEND_MODELS["devin"] == {"models": MODELS, "default_model": "swe-2.1"}
    assert catalog.BACKEND_EFFORTS["devin"] == ("low", "medium", "high", "max")
    assert catalog.MODEL_EFFORTS["devin"] == {
        "gemini-4-carbon": ("low", "medium", "high"),
        "gemini-4-neon": ("low", "medium", "high"),
    }
    entry = next(b for b in real_catalog()["installed"]["backends"] if b["name"] == "devin")
    assert entry["models"] == MODELS and entry["default_model"] == "swe-2.1"
    assert entry["read_only_capable"] is True and entry["no_tools_capable"] is False


def test_catalog_efforts_agree_with_runtime_backend():
    from pulseloop.runtime.backends.devin import DevinBackend

    assert DevinBackend.efforts(None) == catalog.BACKEND_EFFORTS["devin"]
    for model in MODELS:
        assert DevinBackend.efforts(model) == catalog.efforts_for("devin", model), model


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_missing_model_filled_with_default_swe_and_marked_assumed(kind):
    result = built(with_devin(kind), real_catalog())
    params = result.loop["nodes"]["worker"]["params"]
    assert (params["backend"], params["model"]) == ("devin", "swe-2.1") and "effort" not in params
    assert {"node": "worker", "path": "params.model", "value": "swe-2.1", "at": "/steps/0/with/model"} in result.assumed


def test_design_table_marks_default_model():
    from pulseloop.interfaces.creator import render_spec

    row = next(line for line in render_spec(with_devin(), real_catalog()) if line.startswith("| worker"))
    assert "backend=devin；默认 model=swe-2.1" in row


@pytest.mark.parametrize("model", ["swe-2.1", "claude-opus-5.5", "claude-fable-5.2", "claude-sonnet-5.5", "gpt-6.2-astra", "gpt-6.3-astra"])
@pytest.mark.parametrize("level", ["low", "medium", "high", "max"])
def test_four_tier_families_compile_all_efforts(model, level):
    result = built(with_devin(model=model, effort=level), real_catalog())
    assert result.loop["nodes"]["worker"]["params"]["effort"] == level


@pytest.mark.parametrize("model", ["gemini-4-carbon", "gemini-4-neon"])
def test_gemini_families_reject_max_effort(model):
    assert built(with_devin("judge", model=model, effort="high"), real_catalog()).loop["nodes"]["worker"]["params"]["effort"] == "high"
    result = compile(with_devin("judge", model=model, effort="max"), real_catalog())
    assert codes(result) == {"EFFORT_UNSUPPORTED"}
    assert f"{model} 只支持：low/medium/high" in result.errors[0]["message"]


def test_unknown_model_and_model_step_rejected():
    unknown = compile(with_devin(model="swe-9.9"), real_catalog())
    assert codes(unknown) == {"UNKNOWN_MODEL"}
    assert all(m in unknown.errors[0]["fix"] for m in MODELS)

    no_tools = compile(spec(step("ask", "model", **{"with": {"backend": "devin", "model": "swe-2.1"}})), real_catalog())
    assert no_tools.loop is None
    assert no_tools.errors == [
        {"at": "/steps/0/with/backend", "code": "EXECUTOR_FIELD", "fix": "", "message": "devin 不能当 model 步骤用：未声明支持无工具模式"}
    ]


def test_verify_and_explain_with_devin():
    from pulseloop.services.explain import explain

    source = with_devin(model="claude-opus-5.5", effort="high")
    loop = built(source, real_catalog()).loop
    assert verify(source, loop) == []
    changed = deepcopy(loop)
    changed["nodes"]["worker"]["params"]["model"] = "swe-2.1"
    assert {e["code"] for e in verify(source, changed)} == {"DESIGN_MISMATCH"}

    lines = asyncio.run(explain(loop)).data["lines"]
    assert any("devin（claude-opus-5.5，强度 high）做" in line for line in lines), lines


def test_budget_with_devin_and_160_programs_under_python_optimized_mode():
    script = """
import json
from evals.run_eval import FIXTURES, catalog_for
from pulseloop.authoring import catalog as C
real = catalog_for(FIXTURES / "coding_loop")["installed"]
entries = [
    {"node_file": f"p{i:03}.node.yaml", "description": "检验单个记录的状态并转换格式",
     "params": [], "params_schema": {"type": "object"}, "output_fields": ["value"]}
    for i in range(160)
]
cat = C.build(real, entries)
out = {}
for part in C.PARTS:
    text = C.render(cat, part)
    out[part] = [C.token_count(text), text.count("个程序未列出"), "devin可只读" in text]
out["backends"] = [b["name"] for b in real["backends"]]
print(json.dumps(out))
"""

    def measure(*flags):
        return json.loads(subprocess.check_output([sys.executable, *flags, "-c", script], text=True).splitlines()[-1])

    normal, optimized = measure(), measure("-O")
    assert optimized == normal
    assert "devin" in normal.pop("backends")
    assert all(0 < size <= catalog.TOKEN_LIMIT for size, _, _ in normal.values()), normal
    assert normal["design"][2] is True

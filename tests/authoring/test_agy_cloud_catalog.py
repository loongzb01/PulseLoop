"""agy-cloud（Google Antigravity Cloud 远程智能体）进创建目录（2026-12-17）：缺 model 补默认 gemini-4-neon-high 并记 assumed；
四个 gemini-4-neon 型号登记在 catalog，档位按型号覆盖（high/medium/low 只认同名一档，xhigh 不可写 effort）；
可只读能当 judge，不能当 model 步骤；verify、explain 认得；真实注册全集加 160 个外部程序的三段目录在普通与 python -O 下 ≤2000。"""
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
MODELS = ["gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-neon-medium", "gemini-4-neon-low"]


def with_agy_cloud(kind="agent", **selected):
    return spec(step("worker", kind, **{"with": {"backend": "agy-cloud", **selected}}),
                boundary={"write": ["."], "network": True, "human_before": []})


def test_agy_cloud_registered_in_catalog_lists():
    assert catalog.BACKEND_MODELS["agy-cloud"] == {"models": MODELS, "default_model": "gemini-4-neon-high"}
    assert catalog.BACKEND_EFFORTS["agy-cloud"] == ("low", "medium", "high")
    entry = next(b for b in real_catalog()["installed"]["backends"] if b["name"] == "agy-cloud")
    assert entry["models"] == MODELS and entry["default_model"] == "gemini-4-neon-high"
    assert entry["read_only_capable"] is True and entry["no_tools_capable"] is False


def test_catalog_efforts_agree_with_runtime_backend():
    from pulseloop.runtime.backends.agy_cloud import AgyCloudBackend

    assert AgyCloudBackend.efforts(None) == ("low", "medium", "high")
    for model in MODELS:
        assert AgyCloudBackend.efforts(model) == catalog.efforts_for("agy-cloud", model)


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_missing_model_filled_with_default_neon_high_and_marked_assumed(kind):
    result = built(with_agy_cloud(kind), real_catalog())
    params = result.loop["nodes"]["worker"]["params"]
    assert (params["backend"], params["model"]) == ("agy-cloud", "gemini-4-neon-high") and "effort" not in params
    assert {"node": "worker", "path": "params.model", "value": "gemini-4-neon-high", "at": "/steps/0/with/model"} in result.assumed


def test_same_tier_effort_allowed_and_mismatches_or_model_step_rejected():
    ok = built(with_agy_cloud(model="gemini-4-neon-high", effort="high"), real_catalog())
    assert ok.loop["nodes"]["worker"]["params"]["effort"] == "high"

    bad_xhigh = compile(with_agy_cloud(model="gemini-4-neon-xhigh", effort="high"), real_catalog())
    assert codes(bad_xhigh) == {"EFFORT_UNSUPPORTED"}

    bad_cross = compile(with_agy_cloud(model="gemini-4-neon-high", effort="low"), real_catalog())
    assert codes(bad_cross) == {"EFFORT_UNSUPPORTED"}

    unknown = compile(with_agy_cloud(model="gemini-9-fake"), real_catalog())
    assert codes(unknown) == {"UNKNOWN_MODEL"}
    assert all(m in unknown.errors[0]["fix"] for m in MODELS)

    no_tools = compile(spec(step("ask", "model", **{"with": {"backend": "agy-cloud", "model": "gemini-4-neon-high"}})), real_catalog())
    assert no_tools.loop is None
    assert no_tools.errors == [
        {"at": "/steps/0/with/backend", "code": "EXECUTOR_FIELD", "fix": "", "message": "agy-cloud 不能当 model 步骤用：未声明支持无工具模式"}
    ]


def test_verify_and_explain_with_agy_cloud():
    from pulseloop.services.explain import explain

    source = with_agy_cloud(model="gemini-4-neon-xhigh")
    loop = built(source, real_catalog()).loop
    assert verify(source, loop) == []
    changed = deepcopy(loop)
    changed["nodes"]["worker"]["params"]["model"] = "gemini-4-neon-low"
    assert {e["code"] for e in verify(source, changed)} == {"DESIGN_MISMATCH"}

    lines = asyncio.run(explain(loop)).data["lines"]
    assert any("agy-cloud（gemini-4-neon-xhigh）做" in line for line in lines), lines


def test_budget_with_agy_cloud_and_160_programs_under_python_optimized_mode():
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
    out[part] = [C.token_count(text), text.count("个程序未列出"), "agy-cloud可只读" in text]
out["backends"] = [b["name"] for b in real["backends"]]
print(json.dumps(out))
"""

    def measure(*flags):
        return json.loads(subprocess.check_output([sys.executable, *flags, "-c", script], text=True).splitlines()[-1])

    normal, optimized = measure(), measure("-O")
    assert optimized == normal
    assert "agy-cloud" in normal.pop("backends")
    assert all(0 < size <= catalog.TOKEN_LIMIT for size, _, _ in normal.values()), normal
    assert normal["design"][2] is True

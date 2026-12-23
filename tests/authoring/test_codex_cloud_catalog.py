"""codex-cloud（OpenAI Codex Cloud 远程容器）进创建目录（2026-12-11）：缺 model 补默认 gpt-6.3-astra 并记 assumed；
五个家族型号登记在 catalog，不支持本地 effort（写 effort 编译报 EFFORT_UNSUPPORTED）；可只读能当 judge，不能当 model 步骤；
verify、explain 认得；真实注册全集加 160 个外部程序的三段目录在普通与 python -O 下都不超过 2000。"""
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
MODELS = ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-astra", "gpt-6-luna"]


def with_codex_cloud(kind="agent", **selected):
    return spec(step("worker", kind, **{"with": {"backend": "codex-cloud", **selected}}),
                boundary={"write": ["."], "network": True, "human_before": []})


def test_codex_cloud_registered_in_catalog_lists():
    assert catalog.BACKEND_MODELS["codex-cloud"] == {"models": MODELS, "default_model": "gpt-6.3-astra"}
    assert "codex-cloud" not in catalog.BACKEND_EFFORTS
    entry = next(b for b in real_catalog()["installed"]["backends"] if b["name"] == "codex-cloud")
    assert entry["models"] == MODELS and entry["default_model"] == "gpt-6.3-astra"
    assert entry["read_only_capable"] is True and entry["no_tools_capable"] is False


def test_catalog_efforts_agree_with_runtime_backend():
    from pulseloop.runtime.backends.codex_cloud import CodexCloudBackend

    assert CodexCloudBackend.efforts(None) == ()
    for model in MODELS:
        assert CodexCloudBackend.efforts(model) == catalog.efforts_for("codex-cloud", model) == ()


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_missing_model_filled_with_default_astra63_and_marked_assumed(kind):
    result = built(with_codex_cloud(kind), real_catalog())
    params = result.loop["nodes"]["worker"]["params"]
    assert (params["backend"], params["model"]) == ("codex-cloud", "gpt-6.3-astra") and "effort" not in params
    assert {"node": "worker", "path": "params.model", "value": "gpt-6.3-astra", "at": "/steps/0/with/model"} in result.assumed


def test_effort_unknown_model_and_model_step_rejected():
    bad_effort = compile(with_codex_cloud(model="gpt-6.3-astra", effort="high"), real_catalog())
    assert codes(bad_effort) == {"EFFORT_UNSUPPORTED"}

    unknown = compile(with_codex_cloud(model="gpt-9.9"), real_catalog())
    assert codes(unknown) == {"UNKNOWN_MODEL"}
    assert all(m in unknown.errors[0]["fix"] for m in MODELS)

    no_tools = compile(spec(step("ask", "model", **{"with": {"backend": "codex-cloud", "model": "gpt-6.3-astra"}})), real_catalog())
    assert no_tools.loop is None
    assert no_tools.errors == [
        {"at": "/steps/0/with/backend", "code": "EXECUTOR_FIELD", "fix": "", "message": "codex-cloud 不能当 model 步骤用：未声明支持无工具模式"}
    ]


def test_verify_and_explain_with_codex_cloud():
    from pulseloop.services.explain import explain

    source = with_codex_cloud(model="gpt-6.3-astra")
    loop = built(source, real_catalog()).loop
    assert verify(source, loop) == []
    changed = deepcopy(loop)
    changed["nodes"]["worker"]["params"]["model"] = "gpt-6-luna"
    assert {e["code"] for e in verify(source, changed)} == {"DESIGN_MISMATCH"}

    lines = asyncio.run(explain(loop)).data["lines"]
    assert any("codex-cloud（gpt-6.3-astra）做" in line for line in lines), lines


def test_budget_with_codex_cloud_and_160_programs_under_python_optimized_mode():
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
    out[part] = [C.token_count(text), text.count("个程序未列出"), "codex-cloud可只读" in text]
out["backends"] = [b["name"] for b in real["backends"]]
print(json.dumps(out))
"""

    def measure(*flags):
        return json.loads(subprocess.check_output([sys.executable, *flags, "-c", script], text=True).splitlines()[-1])

    normal, optimized = measure(), measure("-O")
    assert optimized == normal
    assert "codex-cloud" in normal.pop("backends")
    assert all(0 < size <= catalog.TOKEN_LIMIT for size, _, _ in normal.values()), normal
    assert normal["design"][2] is True

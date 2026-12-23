"""agy（Google Antigravity CLI）进创建目录（2026-12-04 L 线）：设计稿只写 backend 时补默认型号 gemini-4-neon-high 并记 assumed；
型号带档位，effort 只能写同档；可只读能当 judge，不能当 model 步骤；verify、explain 认得；真实注册全集加 160 个外部程序的
三段目录在普通与 python -O 下都不超过 2000。不做真实调用。"""
import asyncio
import json
import subprocess
import sys
from copy import deepcopy

import pytest

from pulseloop.authoring import catalog
from pulseloop.authoring.compile import compile, verify
from tests.authoring.test_compile import built, codes, spec, step
from tests.authoring.test_compile_models import real_catalog

pytestmark = pytest.mark.fast_contract
MODELS = ["gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-neon-medium", "gemini-4-neon-low"]


def with_agy(kind="agent", **selected):
    return spec(step("worker", kind, **{"with": {"backend": "agy", **selected}}))


def test_agy_registered_in_catalog_lists():
    assert catalog.BACKEND_MODELS["agy"] == {"models": MODELS, "default_model": "gemini-4-neon-high"}
    assert catalog.BACKEND_EFFORTS["agy"] == ("low", "medium", "high")
    assert catalog.MODEL_EFFORTS["agy"] == {"gemini-4-neon-high": ("high",), "gemini-4-neon-xhigh": (),
                                            "gemini-4-neon-medium": ("medium",), "gemini-4-neon-low": ("low",)}
    entry = next(b for b in real_catalog()["installed"]["backends"] if b["name"] == "agy")
    assert entry["models"] == MODELS and entry["default_model"] == "gemini-4-neon-high"
    assert entry["read_only_capable"] is True and entry["no_tools_capable"] is False


def test_catalog_efforts_agree_with_runtime_backend():
    """两层各存一份档位：catalog 的 BACKEND_EFFORTS/MODEL_EFFORTS 必须与 AgyBackend.efforts 逐型号一致。"""
    from pulseloop.runtime.backends.agy import AgyBackend
    assert AgyBackend.efforts(None) == catalog.BACKEND_EFFORTS["agy"]
    for model in MODELS:
        assert AgyBackend.efforts(model) == catalog.efforts_for("agy", model), model


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_missing_model_filled_with_default_and_marked_assumed(kind):
    result = built(with_agy(kind), real_catalog())
    params = result.loop["nodes"]["worker"]["params"]
    assert (params["backend"], params["model"]) == ("agy", "gemini-4-neon-high") and "effort" not in params
    assert {"node": "worker", "path": "params.model", "value": "gemini-4-neon-high",
            "at": "/steps/0/with/model"} in result.assumed
    assert not any(h["path"].startswith("params.") and h["kind"] in ("backend", "model") for h in result.holes)


def test_design_table_marks_default_model():
    from pulseloop.interfaces.creator import render_spec
    row = next(l for l in render_spec(with_agy(), real_catalog()) if l.startswith("| worker"))
    assert "backend=agy；默认 model=gemini-4-neon-high" in row


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_explicit_xhigh_compiles_and_is_not_assumed(kind):
    result = built(with_agy(kind, model="gemini-4-neon-xhigh"), real_catalog())
    assert result.loop["nodes"]["worker"]["params"]["model"] == "gemini-4-neon-xhigh"
    assert not any(a["path"] == "params.model" for a in result.assumed)


@pytest.mark.parametrize("model,level", [("gemini-4-neon-high", "high"), ("gemini-4-neon-medium", "medium"),
                                         ("gemini-4-neon-low", "low")])
def test_same_tier_effort_compiles(model, level):
    result = built(with_agy(model=model, effort=level), real_catalog())
    assert result.loop["nodes"]["worker"]["params"]["effort"] == level


def test_effort_on_default_model_must_match_its_tier():
    assert built(with_agy(effort="high"), real_catalog()).loop["nodes"]["worker"]["params"]["effort"] == "high"
    result = compile(with_agy(effort="low"), real_catalog())
    assert codes(result) == {"EFFORT_UNSUPPORTED"}
    error = result.errors[0]
    assert error["at"] == "/steps/0/with/effort"
    assert "agy 不支持 effort=low（gemini-4-neon-high 只支持：high）" in error["message"]
    assert "改成该模型支持的档：high" in error["fix"]


@pytest.mark.parametrize("level", ["low", "high", "max"])
def test_xhigh_takes_no_effort(level):
    result = compile(with_agy(model="gemini-4-neon-xhigh", effort=level), real_catalog())
    assert codes(result) == {"EFFORT_UNSUPPORTED"}
    assert "gemini-4-neon-xhigh 只支持：无强度变体" in result.errors[0]["message"]


def test_max_is_not_an_agy_level():
    result = compile(with_agy(model="gemini-4-neon-low", effort="max"), real_catalog())
    assert codes(result) == {"EFFORT_UNSUPPORTED"} and "agy" not in result.errors[0]["fix"].split("后端：")[-1]


def test_unknown_model_rejected():
    result = compile(with_agy(model="gemini-4-neon-max"), real_catalog())
    assert codes(result) == {"UNKNOWN_MODEL"}
    assert all(model in result.errors[0]["fix"] for model in MODELS)


def test_model_kind_refused_no_tools():
    result = compile(spec(step("ask", "model", **{"with": {"backend": "agy", "model": "gemini-4-neon-low"}})),
                     real_catalog())
    assert result.loop is None
    assert result.errors == [{"at": "/steps/0/with/backend", "code": "EXECUTOR_FIELD", "fix": "",
                              "message": "agy 不能当 model 步骤用：未声明支持无工具模式"}]


def test_verify_checks_model_and_effort():
    source = with_agy(model="gemini-4-neon-medium", effort="medium")
    loop = built(source, real_catalog()).loop
    assert verify(source, loop) == []
    for key, value in (("model", "gemini-4-neon-low"), ("effort", "low"), ("backend", "claude")):
        changed = deepcopy(loop)
        changed["nodes"]["worker"]["params"][key] = value
        assert {e["code"] for e in verify(source, changed)} == {"DESIGN_MISMATCH"}, key
    default = with_agy()
    assert verify(default, built(default, real_catalog()).loop) == []


def test_explain_reads_backend_model_and_effort():
    from pulseloop.services.explain import explain
    loop = built(with_agy(model="gemini-4-neon-low", effort="low"), real_catalog()).loop
    lines = asyncio.run(explain(loop)).data["lines"]
    assert any("agy（gemini-4-neon-low，强度 low）做" in line for line in lines), lines
    judge = built(with_agy("judge"), real_catalog()).loop
    assert any("agy（gemini-4-neon-high）评审" in line for line in asyncio.run(explain(judge)).data["lines"])


def test_budget_with_agy_and_160_programs_under_python_optimized_mode():
    """真实注册全集（含 agy）× 160 个外部程序：三段各自 ≤2000，普通与 python -O 结果一致（不靠 assert 兜底）。"""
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
    out[part] = [C.token_count(text), text.count("个程序未列出"), "agy可只读" in text]
out["backends"] = [b["name"] for b in real["backends"]]
print(json.dumps(out))
"""
    def measure(*flags):
        return json.loads(subprocess.check_output([sys.executable, *flags, "-c", script], text=True).splitlines()[-1])

    normal, optimized = measure(), measure("-O")
    assert optimized == normal
    assert "agy" in normal.pop("backends")
    assert all(0 < size <= catalog.TOKEN_LIMIT for size, _, _ in normal.values()), normal
    assert normal["design"][2] is True   # agy 行在设计段里，没被预算挤掉

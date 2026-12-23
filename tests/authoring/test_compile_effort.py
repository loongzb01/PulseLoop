"""推理强度：设计稿 with.effort 四档统一名；写了才编译进 params.effort，backend 不支持就 EFFORT_UNSUPPORTED，
verify 核对，explain 念"强度 X"。没写不传、不补默认。"""
import asyncio
from copy import deepcopy

import pytest

from pulseloop.authoring.catalog import BACKEND_EFFORTS, BACKEND_MODELS, EFFORT_LEVELS, NETWORK_BACKENDS, efforts_for
from pulseloop.authoring.compile import compile, verify
from pulseloop.kernel import types
from tests.authoring.test_compile import built, codes, spec, step
from tests.authoring.test_compile_models import real_catalog

pytestmark = pytest.mark.fast_contract


def agent_with(**selected):
    return spec(step("worker", "agent", **{"with": selected}))


@pytest.mark.parametrize("kind", ["agent", "judge"])
@pytest.mark.parametrize("backend,level", [(b, l) for b, levels in BACKEND_EFFORTS.items() for l in levels])
def test_supported_effort_compiles_into_params(kind, backend, level):
    selected = {"backend": backend, "effort": level}
    entry = BACKEND_MODELS[backend]
    if level not in efforts_for(backend, entry["default_model"]):
        # 2026-12-04 agy：档位写在型号名里，默认型号只认同档；这一档换清单里认它的型号写明（其余后端默认型号认全部档位，不走这里）
        selected["model"] = next(m for m in entry["models"] if level in efforts_for(backend, m))
    boundary = {"write": ["."], "network": backend in NETWORK_BACKENDS, "human_before": []}
    result = built(spec(step("worker", kind, **{"with": selected}), boundary=boundary), real_catalog())
    assert result.loop["nodes"]["worker"]["params"]["effort"] == level
    assert not any(h["path"] == "params.effort" for h in result.holes)
    assert not any(a["path"] == "params.effort" for a in result.assumed)  # 写了就是选择，不是默认


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_no_effort_means_no_param(kind):
    result = built(spec(step("worker", kind)), real_catalog())
    assert "effort" not in result.loop["nodes"]["worker"]["params"]


def test_default_backend_supports_effort():
    """with 只写 effort：backend 取默认 codex，支持就编译。"""
    result = built(agent_with(effort="high"), real_catalog())
    params = result.loop["nodes"]["worker"]["params"]
    assert (params["backend"], params["effort"]) == ("codex", "high")


@pytest.mark.parametrize("backend,level", [("dsh", "high"), ("kimi", "medium"), ("opencode", "medium"),
                                          ("commandcode", "medium")])
def test_unsupported_backend_rejected_with_owners(backend, level):
    result = compile(agent_with(backend=backend, effort=level), real_catalog())
    assert codes(result) == {"EFFORT_UNSUPPORTED"}
    error = result.errors[0]
    assert error["at"] == "/steps/0/with/effort"
    assert f"{backend} 不支持 effort={level}" in error["message"]
    owners = [b for b, levels in BACKEND_EFFORTS.items() if level in levels]
    assert owners and all(b in error["message"] and b in error["fix"] for b in owners)
    assert "删掉 with.effort" in error["fix"]


def test_commandcode_default_model_and_unknown_model():
    """commandcode 清单只放真跑通过的 deepseek/deepseek-v4.1-flash；缺 model 补它并记 assumed，清单外的模型报 UNKNOWN_MODEL。"""
    result = built(agent_with(backend="commandcode"), real_catalog())
    assert result.loop["nodes"]["worker"]["params"]["model"] == "deepseek/deepseek-v4.1-flash"
    assert any(a["path"] == "params.model" for a in result.assumed)
    wrong = compile(agent_with(backend="commandcode", model="deepseek/deepseek-v4-flash"), real_catalog())
    assert codes(wrong) == {"UNKNOWN_MODEL"}


def test_judge_provider_route_refused():
    result = compile(spec(step("review", "judge", **{"with": {"provider": "deepseek", "effort": "high"}})), real_catalog())
    assert codes(result) == {"EFFORT_UNSUPPORTED"} and "provider" in result.errors[0]["message"]


def test_model_kind_refused():
    result = compile(spec(step("ask", "model", **{"with": {"provider": "deepseek", "effort": "high"}})), real_catalog())
    assert codes(result) == {"EFFORT_UNSUPPORTED"}


def test_check_kind_has_no_effort_field():
    result = compile(spec(step("tests", "check", **{"with": {"provider": "tests", "effort": "high"}})), real_catalog())
    assert codes(result) == {"EXECUTOR_FIELD"}


def test_assumed_effort_is_unwrapped():
    result = built(agent_with(backend="claude", effort={"value": "max", "assumed": True}), real_catalog())
    assert result.loop["nodes"]["worker"]["params"]["effort"] == "max"


@pytest.mark.parametrize("bad", ["xhigh", "minimal", "none", "High", 3])
def test_schema_only_knows_four_levels(bad):
    errors = types.validate("design", agent_with(backend="codex", effort=bad))
    assert errors, bad
    assert set(EFFORT_LEVELS) == {"low", "medium", "high", "max"}


# ---- 按模型核对（2026-10-18 opencode-zen）：同一 backend 里各模型的强度变体不同 ----

def test_zen_free_model_accepts_its_variants():
    for level in ("low", "high", "max"):
        result = built(agent_with(backend="opencode", model="opencode/deepseek-v4.1-flash-free", effort=level),
                       real_catalog())
        params = result.loop["nodes"]["worker"]["params"]
        assert (params["model"], params["effort"]) == ("opencode/deepseek-v4.1-flash-free", level)


@pytest.fixture
def narrow_model(monkeypatch):
    """登记一个没有强度变体、另一个只有 high/max 的 opencode 模型（只改内存里的表）。"""
    from pulseloop.authoring import catalog
    monkeypatch.setitem(catalog.BACKEND_MODELS, "opencode", {
        "models": ["deepseek/deepseek-flash", "opencode/plain", "opencode/pro"], "default_model": "deepseek/deepseek-flash"})
    monkeypatch.setitem(catalog.MODEL_EFFORTS, "opencode", {
        **catalog.MODEL_EFFORTS["opencode"], "opencode/plain": (), "opencode/pro": ("high", "max")})


def test_model_without_variants_rejects_effort_naming_it(narrow_model):
    result = compile(agent_with(backend="opencode", model="opencode/plain", effort="high"), real_catalog())
    assert codes(result) == {"EFFORT_UNSUPPORTED"}
    error = result.errors[0]
    assert "opencode/plain" in error["message"] and "无强度变体" in error["message"]
    assert "codex" in error["message"] and "claude" in error["fix"]  # 仍列出支持这一档的后端
    assert built(agent_with(backend="opencode", model="opencode/plain"), real_catalog())  # 不写 effort 照常编译


def test_model_with_narrower_variants_names_supported_levels(narrow_model):
    ok = built(agent_with(backend="opencode", model="opencode/pro", effort="max"), real_catalog())
    assert ok.loop["nodes"]["worker"]["params"]["effort"] == "max"
    result = compile(agent_with(backend="opencode", model="opencode/pro", effort="low"), real_catalog())
    assert codes(result) == {"EFFORT_UNSUPPORTED"}
    assert "high/max" in result.errors[0]["message"] and "opencode/pro" in result.errors[0]["message"]


def test_catalog_marks_models_whose_efforts_differ_from_backend(narrow_model):
    from pulseloop.authoring import catalog
    text = catalog._efforts("opencode")
    assert text.startswith("强度low/high/max") and "opencode/plain=无" in text and "opencode/pro=high/max" in text
    assert "deepseek/deepseek-flash" not in text  # 与 backend 同档的不重复写


def test_efforts_for_falls_back_to_backend_level():
    from pulseloop.authoring.catalog import efforts_for
    assert efforts_for("opencode", "opencode/deepseek-v4.1-flash-free") == ("low", "high", "max")
    assert efforts_for("opencode", "opencode/unregistered") == ("low", "high", "max")
    assert efforts_for("codex", "gpt-6.1-sol") == EFFORT_LEVELS and efforts_for("dsh", "x") == ()


def test_step_level_effort_points_to_with():
    source = spec(step("worker", "agent", effort="high"))
    result = compile(source, real_catalog())
    error = next(e for e in result.errors if e["at"] == "/steps/0")
    assert "写进 with" in error["message"] and '"effort": "high"' in error["fix"]


def test_verify_checks_effort_both_ways():
    source = agent_with(backend="codex", effort="high")
    loop = built(source, real_catalog()).loop
    changed = deepcopy(loop)
    changed["nodes"]["worker"]["params"]["effort"] = "low"
    assert {e["code"] for e in verify(source, changed)} == {"DESIGN_MISMATCH"}
    dropped = deepcopy(loop)
    del dropped["nodes"]["worker"]["params"]["effort"]
    assert {e["code"] for e in verify(source, dropped)} == {"DESIGN_MISMATCH"}
    plain = spec(step("worker", "agent", **{"with": {"backend": "codex"}}))
    added = deepcopy(built(plain, real_catalog()).loop)
    added["nodes"]["worker"]["params"]["effort"] = "max"  # 设计没写强度，loop 上多出来也不行
    assert {e["code"] for e in verify(plain, added)} == {"DESIGN_MISMATCH"}


def test_explain_reads_effort():
    from pulseloop.services.explain import explain
    loop = built(agent_with(backend="claude", effort="high"), real_catalog()).loop
    lines = asyncio.run(explain(loop)).data["lines"]
    assert any("claude（claude-sonnet-5-5，强度 high）做" in line for line in lines), lines
    plain = built(agent_with(backend="claude"), real_catalog()).loop
    assert not any("强度" in line for line in asyncio.run(explain(plain)).data["lines"])


def test_design_table_shows_effort():
    from pulseloop.interfaces.creator import render_spec
    lines = render_spec(agent_with(backend="codex", effort="max"), real_catalog())
    row = next(l for l in lines if l.startswith("| worker"))
    assert "effort=max" in row


def test_runtime_model_variants_agree_with_catalog_model_efforts():
    """两层各存一份档位表（runtime 的 MODEL_VARIANTS 与 authoring 的 MODEL_EFFORTS）：两边都登记的模型档位必须一致，
    catalog 清单里的 opencode 模型必须在 runtime 表里有登记。"""
    from pulseloop.authoring import catalog
    from pulseloop.runtime.backends.opencode import MODEL_VARIANTS
    for model, levels in catalog.MODEL_EFFORTS["opencode"].items():
        assert model in MODEL_VARIANTS, model
        assert tuple(MODEL_VARIANTS[model]) == tuple(levels), model
    for model in catalog.BACKEND_MODELS["opencode"]["models"]:
        assert model in MODEL_VARIANTS, model


def test_effort_owners_lists_by_model_and_omits_variantless_models(narrow_model):
    from pulseloop.authoring.compile import effort_owners
    text = effort_owners(None, "opencode", "opencode/pro")
    assert "opencode(high/max)" in text and "codex(" in text
    assert "opencode(" not in effort_owners(None, "opencode", "opencode/plain")  # 没有变体：不拿 backend 级档位冒充
    assert "opencode(low/high/max)" in effort_owners("low")  # 不指定模型时仍按 backend
    result = compile(agent_with(backend="opencode", model="opencode/plain", effort="high"), real_catalog())
    assert "opencode(" not in result.errors[0]["message"] and "opencode(" not in result.errors[0]["fix"]

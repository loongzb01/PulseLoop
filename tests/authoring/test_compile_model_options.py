"""model 步骤的 API provider 可选能力（2026-11-20）：with.effort 配声明了强度的 provider，with.web_search 只给 model 步骤、
只配声明了联网搜索的 provider；不写就与之前编译结果相同。catalog 的 models 行念出这两样。"""
import copy

import pytest

from pulseloop.authoring import catalog as C
from pulseloop.authoring.compile import compile, verify
from tests.authoring.test_compile import built, codes, spec, step
from tests.authoring.test_compile_models import real_catalog

pytestmark = pytest.mark.fast_contract

OPENAI = {"name": "openai", "help": "OpenAI Responses API", "models": ["gpt-6.2-astra"],
          "default_model": "gpt-6.2-astra", "efforts": ["low", "medium", "high", "max"], "web_search": True}
DEEPSEEK = {"name": "deepseek", "help": "DeepSeek API", "models": ["deepseek-v4-flash"], "default_model": "deepseek-v4-flash"}


def cat(*models):
    installed = {"backends": [{"name": "codex", "help": "Codex CLI", "default_model": "gpt-6-luna", "read_only_capable": True,
                               "no_tools_capable": True, "models": ["gpt-6-luna"]}],
                 "models": [copy.deepcopy(m) for m in models or (OPENAI, DEEPSEEK)],
                 "providers": [], "channels": [{"name": "stdout", "help": "打印"}]}
    return C.build(installed, [])


def model_step(**selected):
    return spec(step("ask", "model", **{"with": selected}))


def params(result):
    return result.loop["nodes"]["ask"]["params"]


def test_effort_and_search_compile_into_params_and_verify():
    result = built(model_step(provider="openai", model="gpt-6.2-astra", effort="high", web_search={"max_calls": 3}), cat())
    p = params(result)
    assert (p["provider"], p["model"], p["effort"], p["web_search"]) == ("openai", "gpt-6.2-astra", "high", {"max_calls": 3})
    assert not any(h["path"] in ("params.effort", "params.web_search") for h in result.holes)


@pytest.mark.parametrize("level", ["low", "medium", "high", "max"])
def test_every_declared_level_compiles(level):
    assert params(built(model_step(provider="openai", effort=level), cat()))["effort"] == level


def test_search_without_cap_and_assumed_wrappers():
    assert params(built(model_step(provider="openai", web_search={}), cat()))["web_search"] == {}
    wrapped = {"value": {"max_calls": {"value": 2, "assumed": True}}, "assumed": True}
    assert params(built(model_step(provider="openai", web_search=wrapped), cat()))["web_search"] == {"max_calls": 2}


def test_without_new_fields_output_is_unchanged():
    """旧写法：params 里没有 effort/web_search，与加这两样之前一样。"""
    p = params(built(model_step(provider="openai"), cat()))
    assert set(p) == {"provider", "model", "prompt", "output_schema"}


def test_two_model_steps_only_the_marked_one_searches():
    source = spec(step("a", "model", **{"with": {"provider": "openai", "web_search": {"max_calls": 2}}}),
                  step("b", "model", **{"with": {"provider": "openai"}}))
    nodes = built(source, cat()).loop["nodes"]
    assert nodes["a"]["params"]["web_search"] == {"max_calls": 2} and "web_search" not in nodes["b"]["params"]


@pytest.mark.parametrize("selected, code, words", [
    ({"provider": "deepseek", "effort": "high"}, "EFFORT_UNSUPPORTED", "provider deepseek 不支持 effort"),
    ({"provider": "deepseek", "web_search": {}}, "WEB_SEARCH_UNSUPPORTED", "provider deepseek 不支持联网搜索"),
    ({"backend": "codex", "model": "gpt-6-luna", "web_search": {}}, "WEB_SEARCH_UNSUPPORTED", "无工具模式"),
])
def test_unsupported_rejected_with_fix(selected, code, words):
    result = compile(model_step(**selected), cat())
    assert codes(result) == {code}
    assert words in result.errors[0]["message"] and "openai" in result.errors[0]["fix"]


def test_provider_with_fewer_levels_names_them():
    narrow = {**OPENAI, "efforts": ["low"]}
    result = compile(model_step(provider="openai", effort="high"), cat(narrow))
    assert codes(result) == {"EFFORT_UNSUPPORTED"} and "只支持：low" in result.errors[0]["message"]


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_search_only_for_model_steps(kind):
    selected = {"provider": "openai", "web_search": {}} if kind == "judge" else {"backend": "codex", "web_search": {}}
    result = compile(spec(step("w", kind, **{"with": selected})), cat())
    assert "EXECUTOR_FIELD" in codes(result)
    assert any("联网搜索只给 model 步骤" in e["message"] for e in result.errors)


def test_judge_provider_effort_still_unsupported():
    result = compile(spec(step("w", "judge", **{"with": {"provider": "openai", "effort": "high"}})), cat())
    assert codes(result) == {"EFFORT_UNSUPPORTED"}


@pytest.mark.parametrize("bad", [{"max_calls": 0}, {"max_calls": 101}, {"max_calls": "3"}, {"limit": 3}])
def test_bad_search_shape_is_schema_error(bad):
    assert codes(compile(model_step(provider="openai", web_search=bad), cat())) == {"DESIGN_SCHEMA"}


def test_verify_catches_changed_search_or_effort():
    source = model_step(provider="openai", effort="high", web_search={"max_calls": 3})
    loop = built(source, cat()).loop
    for key, value in (("web_search", {"max_calls": 4}), ("effort", "low")):
        changed = copy.deepcopy(loop)
        changed["nodes"]["ask"]["params"][key] = value
        assert {e["code"] for e in verify(source, changed)} == {"DESIGN_MISMATCH"}
    dropped = copy.deepcopy(loop)
    dropped["nodes"]["ask"]["params"].pop("web_search")
    assert {e["code"] for e in verify(source, dropped)} == {"DESIGN_MISMATCH"}


def test_catalog_models_line_names_levels_and_search_within_budget():
    text = C.render(cat(), "design")
    line = next(l for l in text.splitlines() if l.startswith("models openai"))
    assert "强度low/medium/high/max" in line and "with.web_search" in line
    assert "with.web_search" not in next(l for l in text.splitlines() if l.startswith("models deepseek"))
    for part in ("design", "fill", "commands"):
        assert C.token_count(C.render(cat(), part)) <= C.TOKEN_LIMIT


def test_real_registered_openai_meta_compiles():
    """真实注册的 openai META（经正式目录入口）同样认这两样。"""
    real = real_catalog()
    if not any(m["name"] == "openai" for m in real["installed"]["models"]):
        pytest.skip("本机安装元数据还没有 openai（主检出 .venv 未重装）")
    p = params(built(model_step(provider="openai", effort="max", web_search={"max_calls": 1}), real))
    assert p["effort"] == "max" and p["web_search"] == {"max_calls": 1}


@pytest.mark.parametrize("key, value", [("web_search", {}), ("web_search", {"max_calls": 2}), ("effort", "high")])
def test_verify_catches_option_added_behind_the_designs_back(key, value):
    """审计2：设计稿没写，loop 里却被加上联网搜索或强度，verify 必须报 DESIGN_MISMATCH。"""
    source = model_step(provider="openai")
    tampered = copy.deepcopy(built(source, cat()).loop)
    tampered["nodes"]["ask"]["params"][key] = value
    assert {e["code"] for e in verify(source, tampered)} == {"DESIGN_MISMATCH"}

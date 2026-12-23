"""模型由 loop 决定：agent/judge 的 backend 与 model 在编译产物里永远非空。

没写的按 catalog 清单取默认并记 assumed（进设计确认表），写了清单外的模型在设计段拒绝，
verify 不读 catalog 也能核对 model。
"""
from copy import deepcopy
import json

import pytest

from pulseloop.authoring.catalog import BACKEND_MODELS, DEFAULT_BACKEND, NETWORK_BACKENDS
from pulseloop.authoring.compile import compile, executor_defaults, fill, verify
from tests.authoring.test_compile import ROOT, built, codes, executor_catalog, spec, step

pytestmark = pytest.mark.fast_contract

DEFAULTS = {name: entry["default_model"] for name, entry in BACKEND_MODELS.items()}


def real_catalog():
    from evals.run_eval import FIXTURES, catalog_for
    return catalog_for(FIXTURES / "coding_loop")  # 真实注册的插件 META + catalog 清单


def executors(loop):
    return {nid: {k: n["params"][k] for k in ("backend", "provider", "model") if k in n["params"]}
            for nid, n in loop["nodes"].items() if n["kind"] in ("agent", "judge")}


@pytest.mark.parametrize("kind", ["agent", "judge"])
@pytest.mark.parametrize("backend", [None, "codex", "claude", "dsh"])
def test_missing_backend_or_model_is_filled_with_default_and_marked_assumed(kind, backend):
    selected = {"backend": backend} if backend else {}
    source = spec(step("worker", kind, **({"with": selected} if selected else {})))
    result = built(source, real_catalog())
    name = backend or DEFAULT_BACKEND
    assert executors(result.loop)["worker"] == {"backend": name, "model": DEFAULTS[name]}
    assert not any(h["path"] in ("params.backend", "params.model") for h in result.holes)
    want = [{"node": "worker", "path": "params.model", "value": DEFAULTS[name], "at": "/steps/0/with/model"}]
    if not backend:
        want.insert(0, {"node": "worker", "path": "params.backend", "value": "codex", "at": "/steps/0/with/backend"})
    assert result.assumed == want
    for path in ("params.backend", "params.model"):
        assert fill(result.loop, result.holes, "worker", path, DEFAULTS[name], real_catalog())[0]["code"] == "HOLE_ONLY"


@pytest.mark.parametrize("kind", ["agent", "judge"])
@pytest.mark.parametrize("backend,model", [(b, m) for b, e in BACKEND_MODELS.items() for m in e["models"]])
def test_explicit_backend_and_model_are_kept_without_assumption(kind, backend, model):
    boundary = {"write": ["."], "network": backend in NETWORK_BACKENDS, "human_before": []}
    source = spec(step("worker", kind, **{"with": {"backend": backend, "model": model}}), boundary=boundary)
    result = built(source, real_catalog())
    assert executors(result.loop)["worker"] == {"backend": backend, "model": model}
    assert result.assumed == []


@pytest.mark.parametrize("kind", ["agent", "judge"])
@pytest.mark.parametrize("backend,model", [
    ("codex", "gpt-5"), ("codex", "claude-opus-5-5"), ("claude", "gpt-6.1-sol"),
    ("claude", "sonnet"), ("dsh", "deepseek-v4-pro"), (None, "claude-sonnet-5-5"),
])
def test_model_outside_backend_list_is_rejected_with_that_list(kind, backend, model):
    selected = {"model": model, **({"backend": backend} if backend else {})}
    result = compile(spec(step("worker", kind, **{"with": selected})), real_catalog())
    assert codes(result) == {"UNKNOWN_MODEL"}
    err = result.errors[0]
    name = backend or DEFAULT_BACKEND
    listed = json.dumps(BACKEND_MODELS[name]["models"], ensure_ascii=False, separators=(",", ":"))
    assert err["at"] == "/steps/0/with/model"
    assert name in err["message"] and listed in err["message"]
    assert listed in err["fix"] and DEFAULTS[name] in err["fix"]


def test_unknown_backend_reports_backend_only():
    result = compile(spec(step("a", **{"with": {"backend": "invented", "model": "x"}})), real_catalog())
    assert codes(result) == {"UNKNOWN_BACKEND"}


def test_plugin_backend_without_model_list_must_name_model():
    catalog = deepcopy(real_catalog())
    catalog["installed"]["backends"].append({"name": "plugin", "help": "CLI", "models": [],
                                             "default_model": "", "read_only_capable": True})
    catalog["installed"]["backends"][-1].pop("default_model")
    result = compile(spec(step("a", **{"with": {"backend": "plugin"}})), catalog)
    assert codes(result) == {"UNKNOWN_MODEL"}
    assert result.errors[0]["at"] == "/steps/0/with/model" and "with.model" in result.errors[0]["fix"]


def test_judge_provider_route_fills_provider_default_model():
    source = spec(step("review", "judge", **{"with": {"provider": "deepseek"}}))
    result = built(source, executor_catalog())
    assert executors(result.loop)["review"] == {"provider": "deepseek", "model": "deepseek-v4-flash"}
    assert result.assumed == [{"node": "review", "path": "params.model", "value": "deepseek-v4-flash",
                               "at": "/steps/0/with/model"}]
    assert codes(compile(spec(step("review", "judge", **{"with": {"provider": "deepseek", "model": "gpt-6.1-sol"}})),
                         executor_catalog())) == {"UNKNOWN_MODEL"}


def test_judge_may_use_a_different_model_from_the_agent():
    source = spec(step("write"), step("review", "judge", **{"with": {"backend": "claude", "model": "claude-opus-5-5"}}))
    result = built(source, real_catalog())
    assert executors(result.loop) == {"write": {"backend": "codex", "model": "gpt-6.1-sol"},
                                      "review": {"backend": "claude", "model": "claude-opus-5-5"}}


@pytest.mark.parametrize("node,change", [
    ("write", {"model": "gpt-6-astra"}),           # 同一清单里换默认外的模型
    ("write", {"model": None}),                    # 删掉 model：回到"随本机 CLI 配置"
    ("write", {"backend": "claude"}),
    ("review", {"model": "claude-haiku-5-5"}),     # 显式选择被改
    ("review", {"backend": None}),
])
def test_verify_checks_backend_and_model(node, change):
    source = spec(step("write"), step("review", "judge", **{"with": {"backend": "claude", "model": "claude-opus-5-5"}}))
    loop = built(source, real_catalog()).loop
    assert not verify(source, loop)
    params = loop["nodes"][node]["params"]
    for key, value in change.items():
        params.pop(key) if value is None else params.__setitem__(key, value)
    errors = verify(source, loop)
    assert errors and all(e["code"] == "DESIGN_MISMATCH" for e in errors)
    assert {e["at"] for e in errors} <= {f"/nodes/{node}/params/{k}" for k in change}


def test_verify_without_catalog_requires_provider_judge_to_name_a_model():
    source = spec(step("review", "judge", **{"with": {"provider": "deepseek"}}))
    loop = built(source, executor_catalog()).loop
    assert not verify(source, loop)
    for bad in (None, "<待填写>"):
        changed = deepcopy(loop)
        if bad is None:
            changed["nodes"]["review"]["params"].pop("model")
        else:
            changed["nodes"]["review"]["params"]["model"] = bad
        assert any(e["at"] == "/nodes/review/params/model" for e in verify(source, changed))


def test_design_table_shows_default_executor():
    from pulseloop.interfaces.creator import render_spec
    assert executor_defaults("agent", {}) == {"backend": "codex", "model": "gpt-6.1-sol"}
    assert executor_defaults("judge", {}, {"backend": "claude"}) == {"backend": "codex", "model": "claude-sonnet-5-5"}
    source = spec(step("write"), step("review", "judge", **{"with": {"backend": "claude"}}))
    rows = {line.split(" | ")[0].lstrip("| "): line.split(" | ")[2] for line in render_spec(source, real_catalog())
            if line.startswith("| write") or line.startswith("| review")}
    assert rows == {"write": "默认 backend=codex；默认 model=gpt-6.1-sol",
                    "review": "backend=claude；默认 model=claude-sonnet-5-5"}


@pytest.mark.parametrize("fixture", ["coding_loop", "ui-locate"])
def test_eval_designs_compile_with_explicit_executors(fixture):
    from evals.run_eval import FIXTURES, catalog_for
    source = json.loads((ROOT / "evals/fixtures" / fixture / "design.json").read_text())
    result = built(source, catalog_for(FIXTURES / fixture))
    for nid, chosen in executors(result.loop).items():
        assert chosen.get("backend") or chosen.get("provider"), nid
        assert chosen.get("model") and "<待填写>" not in chosen["model"], nid
    if fixture == "coding_loop":  # 夹具 with 都没写：全部按默认
        assert set(map(json.dumps, executors(result.loop).values())) == {json.dumps({"backend": "codex", "model": "gpt-6.1-sol"})}


def configured_dsh_catalog(model="deepseek-flash"):
    """组目录的一方读到本机 dsh 配置的模型，放进 installed 条目的 configured_model。"""
    from evals.run_eval import FIXTURES
    import importlib
    import tomllib
    from pulseloop.authoring import catalog as C
    entries = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]
    installed = {g.rsplit(".", 1)[-1]: [dict(name=n, **getattr(importlib.import_module(t.split(":")[0]), t.split(":")[1]).META)
                                        for n, t in p.items()] for g, p in entries.items()}
    for b in installed["backends"]:
        if b["name"] == "dsh":
            b["configured_model"] = model
    return C.build(installed, C.scan_node_files(FIXTURES / "coding_loop"))


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_dsh_default_model_is_the_locally_configured_one(kind):
    """dsh 没有模型开关：编译填进 loop 的是本机 dsh 配置的模型，运行层的一致性核对才过得去。"""
    source = spec(step("worker", kind, **{"with": {"backend": "dsh"}}))
    result = built(source, configured_dsh_catalog())
    assert executors(result.loop)["worker"] == {"backend": "dsh", "model": "deepseek-flash"}
    assert result.assumed == [{"node": "worker", "path": "params.model", "value": "deepseek-flash",
                               "at": "/steps/0/with/model"}]
    assert not verify(source, result.loop)  # verify 不读 catalog：dsh 的模型只要求写明
    named = deepcopy(result.loop)
    named["nodes"]["worker"]["params"].pop("model")
    assert any(e["at"] == "/nodes/worker/params/model" for e in verify(source, named))


def test_dsh_static_model_rejected_when_local_config_differs():
    source = spec(step("worker", **{"with": {"backend": "dsh", "model": BACKEND_MODELS["dsh"]["default_model"]}}))
    errors = compile(source, configured_dsh_catalog()).errors
    assert [e["code"] for e in errors] == ["UNKNOWN_MODEL"]
    assert "deepseek-flash" in errors[0]["message"] and "deepseek-flash" in errors[0]["fix"]

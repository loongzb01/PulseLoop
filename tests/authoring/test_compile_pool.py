"""执行者池（D2）：设计稿 with.pool 在编译时按调用方传来的池定义展开、冻结成 params.executors（另记 params.pool）。

authoring 不读文件、不碰 runtime：池定义是 catalog["executors"]={path, pools?, error?}，由 interfaces 读好传进来。
守住的行为：schema 的接受与拒绝；展开与冻结的确定性；池成员对 catalog 的四类核对；UNKNOWN_POOL / EXECUTORS_CONFIG；
verify 反向核对冻结的候选；设计段 catalog 的池名一行与 token；老设计稿的编译结果逐字节不变。
"""
from copy import deepcopy
import hashlib
import json

import pytest

from pulseloop.authoring import catalog as C
from pulseloop.authoring.compile import compile, verify
from pulseloop.kernel import types
from tests.authoring.test_compile import ROOT, built, codes, spec, step
from tests.authoring.test_compile_models import real_catalog

pytestmark = pytest.mark.fast_contract

PATH = "/home/u/.pulseloop/executors.json"
CHEAP = [{"backend": "opencode", "model": "opencode/deepseek-v4.1-flash-free"},
         {"backend": "commandcode", "model": "deepseek/deepseek-v4.1-flash", "effort": "high"},
         {"backend": "codex", "model": "gpt-6.1-sol"}]
POOLS = {
    "cheap": CHEAP,
    "judges": [{"backend": "codex", "model": "gpt-6.1-sol", "effort": "high"},
               {"backend": "claude", "model": "claude-sonnet-5-5"}],
    "bad-model": [{"backend": "opencode", "model": "opencode-go/glm-5.3"}],   # 清单外（只在 runtime 的 MODEL_VARIANTS 里）
    "bad-backend": [{"backend": "nope", "model": "m"}],
    "writes-only": [{"backend": "writeonly", "model": "m1"}],
    "bad-effort": [{"backend": "kimi", "model": "kimi-code/k3", "effort": "medium"}],
}


def pooled(pools=None, **extra):
    cat = real_catalog()
    cat["executors"] = {"path": PATH, "pools": deepcopy(POOLS if pools is None else pools), **extra}
    return cat


def pooled_with_writeonly():
    cat = deepcopy(pooled())
    cat["installed"]["backends"].append(
        {"name": "writeonly", "help": "CLI", "models": ["m1"], "default_model": "m1", "read_only_capable": False}
    )
    return cat


def built_pool(source, catalog):
    """test_compile.built 的池版：verify 要带上池定义。"""
    result = compile(source, catalog)
    assert not result.errors, result.errors
    assert not types.validate("loop", result.loop)
    assert not verify(source, result.loop, catalog.get("executors"))
    return result


def with_pool(kind="agent", pool="cheap", **more):
    return spec(step("worker", kind, **{"with": {"pool": pool, **more}}))


# ---- design.schema ----

@pytest.mark.parametrize("selected", [
    {"pool": "cheap"}, {"pool": {"value": "cheap", "assumed": True}}, {"pool": "a_b-1"},
])
def test_schema_accepts_pool_alone(selected):
    assert not types.validate("design#/$defs/step", {"id": "w", "kind": "agent", "does": "x", "with": selected,
                                                   "on_fail": {"means": "m", "back_to": "w", "max": 0, "exhausted": "failure"}})


@pytest.mark.parametrize("selected", [
    {"pool": "cheap", "backend": "codex"}, {"pool": "cheap", "model": "gpt-6.1-sol"},
    {"pool": "cheap", "provider": "deepseek"}, {"pool": "cheap", "effort": "high"},
    {"pool": "Cheap"}, {"pool": ""}, {"pool": "has space"}, {"pool": 3},
])
def test_schema_rejects_pool_beside_other_executor_fields_and_bad_names(selected):
    step_ = {"id": "w", "kind": "agent", "does": "x", "with": selected,
             "on_fail": {"means": "m", "back_to": "w", "max": 0, "exhausted": "failure"}}
    assert types.validate("design#/$defs/step", step_)


def test_pool_beside_effort_gets_a_message_that_says_why():
    result = compile(with_pool(effort="high"), pooled())
    assert codes(result) == {"DESIGN_SCHEMA"}
    error = result.errors[0]
    assert error["at"] == "/steps/0/with" and "with.pool 与 effort 互斥" in error["message"]
    assert "池成员" in error["fix"]


# ---- 展开与冻结 ----

@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_pool_expands_in_order_and_freezes_into_the_node(kind):
    result = built_pool(with_pool(kind, "cheap" if kind == "agent" else "judges"), pooled())
    params = result.loop["nodes"]["worker"]["params"]
    assert params["executors"] == (CHEAP if kind == "agent" else POOLS["judges"])
    assert params["pool"] == ("cheap" if kind == "agent" else "judges")
    assert not {"backend", "provider", "model", "effort"} & set(params)
    assert not types.validate("loop", result.loop)
    assert not any(h["path"].startswith("params.executors") for h in result.holes)
    assert result.assumed == []      # 池里的执行者是写明的，不是编译器替设计补的默认


def test_expansion_is_deterministic_and_does_not_alias_the_catalog():
    cat = pooled()
    source = with_pool()
    first, second = compile(source, cat), compile(deepcopy(source), deepcopy(cat))
    assert json.dumps(first.loop, sort_keys=True) == json.dumps(second.loop, sort_keys=True)
    first.loop["nodes"]["worker"]["params"]["executors"][0]["model"] = "changed"
    assert cat["executors"]["pools"]["cheap"][0]["model"] == "opencode/deepseek-v4.1-flash-free"


def test_frozen_loop_does_not_follow_later_pool_edits():
    cat = pooled()
    result = built_pool(with_pool(), cat)
    cat["executors"]["pools"]["cheap"] = [{"backend": "claude", "model": "claude-haiku-5-5"}]
    assert result.loop["nodes"]["worker"]["params"]["executors"] == CHEAP


def test_pool_needs_no_effort_or_model_defaults_and_other_steps_keep_theirs():
    source = spec(step("worker", "agent", **{"with": {"pool": "cheap"}}), step("plain", "agent"))
    result = built_pool(source, pooled())
    assert "executors" not in result.loop["nodes"]["plain"]["params"]
    assert result.loop["nodes"]["plain"]["params"]["backend"] == "codex"
    assert [a["node"] for a in result.assumed] == ["plain", "plain"]


# ---- 错误 ----

@pytest.mark.parametrize("kind", ["check", "model", "gate", "notify"])
def test_pool_is_only_for_agent_and_judge(kind):
    result = compile(spec(step("worker", kind, **{"with": {"pool": "cheap"}})), pooled())
    assert codes(result) == {"EXECUTOR_FIELD"}
    assert result.errors[0]["at"] == "/steps/0/with/pool" and "池只给 agent 和 judge" in result.errors[0]["message"]


def test_unknown_pool_names_the_pool_the_known_ones_and_the_config_path():
    result = compile(with_pool(pool="missing"), pooled())
    assert codes(result) == {"UNKNOWN_POOL"}
    error = result.errors[0]
    assert error["at"] == "/steps/0/with/pool"
    assert "'missing'" in error["message"] and PATH in error["message"] and '"cheap"' in error["message"]
    assert PATH in error["fix"]


def test_no_config_file_is_unknown_pool_with_the_path():
    cat = real_catalog()
    cat["executors"] = {"path": PATH}
    result = compile(with_pool(), cat)
    assert codes(result) == {"UNKNOWN_POOL"} and PATH in result.errors[0]["message"]


def test_caller_that_passes_no_pool_definitions_gets_unknown_pool():
    result = compile(with_pool(), real_catalog())
    assert codes(result) == {"UNKNOWN_POOL"}
    assert "executors.json" in result.errors[0]["message"] + result.errors[0]["fix"]


def test_broken_config_is_reported_only_when_a_pool_is_used():
    cat = real_catalog()
    cat["executors"] = {"path": PATH, "error": "pools.cheap[0]：缺 model"}
    result = compile(with_pool(), cat)
    assert codes(result) == {"EXECUTORS_CONFIG"}
    assert PATH in result.errors[0]["message"] and "缺 model" in result.errors[0]["message"]
    built(spec(step("worker", "agent")), cat)     # 没用池的设计稿不受配置坏掉的影响


@pytest.mark.parametrize("pool,kind,code,needle", [
    ("bad-backend", "agent", "UNKNOWN_BACKEND", "nope"),
    ("bad-model", "agent", "UNKNOWN_MODEL", "opencode-go/glm-5.3"),
    ("writes-only", "judge", "NOT_READ_ONLY", "writeonly"),
    ("bad-effort", "agent", "EFFORT_UNSUPPORTED", "medium"),
])
def test_pool_member_checks_name_pool_member_and_reason(pool, kind, code, needle):
    cat = pooled_with_writeonly() if pool == "writes-only" else pooled()
    result = compile(with_pool(kind, pool), cat)
    assert codes(result) == {code}
    error = result.errors[0]
    assert error["at"] == "/steps/0/with/pool"
    assert f"池 {pool} 第 1 个成员" in error["message"] and needle in error["message"]
    assert PATH in error["fix"]


def test_writing_pool_member_is_fine_for_agent_but_not_for_judge():
    cat = pooled_with_writeonly()
    built_pool(with_pool("agent", "writes-only"), cat)
    assert codes(compile(with_pool("judge", "writes-only"), cat)) == {"NOT_READ_ONLY"}


def test_every_bad_member_is_reported_not_just_the_first():
    pools = {"mixed": [{"backend": "nope", "model": "m"}, {"backend": "codex", "model": "gpt-6.1-sol"},
                       {"backend": "opencode", "model": "ghost/model"}]}
    result = compile(with_pool(pool="mixed"), pooled(pools))
    assert [e["code"] for e in result.errors] == ["UNKNOWN_BACKEND", "UNKNOWN_MODEL"]
    assert "第 1 个成员" in result.errors[0]["message"] and "第 3 个成员" in result.errors[1]["message"]


# ---- verify ----

def test_verify_accepts_the_frozen_loop_and_rejects_every_deviation():
    cat = pooled()
    source = with_pool()
    result = built_pool(source, cat)
    assert verify(source, result.loop, cat["executors"]) == []
    for mutate in (
        lambda p: p["executors"].reverse(),
        lambda p: p["executors"].pop(),
        lambda p: p["executors"][0].update(model="deepseek/deepseek-flash"),
        lambda p: p["executors"][1].pop("effort"),
        lambda p: p.update(pool="judges"),
        lambda p: p.pop("pool"),
        lambda p: (p.pop("executors"), p.pop("pool"), p.update(backend="codex", model="gpt-6.1-sol")),
    ):
        changed = deepcopy(result.loop)
        mutate(changed["nodes"]["worker"]["params"])
        assert verify(source, changed, cat["executors"]), mutate


def test_verify_notices_that_the_pool_was_edited_after_compile():
    cat = pooled()
    source = with_pool()
    result = built_pool(source, cat)
    cat["executors"]["pools"]["cheap"] = CHEAP[:2]
    assert any(e["code"] == "DESIGN_MISMATCH" and e["at"] == "/nodes/worker/params/executors" for e in verify(source, result.loop, cat["executors"]))


def test_verify_without_pool_definitions_refuses_instead_of_letting_it_pass():
    result = built_pool(with_pool(), pooled())
    errors = verify(with_pool(), result.loop)
    assert [e["code"] for e in errors] == ["UNKNOWN_POOL"]


def test_verify_still_works_without_executors_for_designs_without_pools():
    source = spec(step("worker", "agent"))
    result = built(source, real_catalog())
    assert verify(source, result.loop) == [] and verify(source, result.loop, {"path": PATH}) == []


# ---- catalog ----

def test_design_part_lists_pool_names_in_one_line_and_stays_under_the_limit():
    plain, with_pools = real_catalog(), pooled()
    a, b = C.render(plain, "design"), C.render(with_pools, "design")
    extra = [line for line in b.splitlines() if line not in a.splitlines()]
    assert len(extra) == 1 and "with.pool" in extra[0]
    assert all(name in extra[0] for name in POOLS)
    assert a == C.render(plain, "design")           # 没传配置时设计段与以前逐字相同
    assert C.token_count(b) <= C.TOKEN_LIMIT and C.token_count(C.render(with_pools, "fill")) <= C.TOKEN_LIMIT


@pytest.mark.parametrize("executors", [None, {"path": PATH}, {"path": PATH, "pools": {}}, {"path": PATH, "error": "坏了"}])
def test_no_usable_pools_means_no_pool_line(executors):
    cat = real_catalog()
    if executors is not None:
        cat["executors"] = executors
    assert "with.pool" not in C.render(cat, "design")


def test_many_pools_are_capped_and_still_under_the_limit():
    pools = {f"pool-{i:02d}": CHEAP[:1] for i in range(40)}
    text = C.render(pooled(pools), "design")
    line = next(l for l in text.splitlines() if "with.pool" in l)
    assert "等40个" in line and "pool-39" not in line
    assert C.token_count(text) <= C.TOKEN_LIMIT


@pytest.mark.parametrize("details", [True, False])
def test_token_limit_holds_for_both_installed_detail_levels(details):
    cat = pooled({f"pool-{i:02d}": CHEAP[:1] for i in range(12)})
    assert C.token_count(C.render(cat, "design", installed_details=details)) <= C.TOKEN_LIMIT


def test_catalog_with_executors_still_passes_the_catalog_schema():
    cat = real_catalog()
    cat["executors"] = {"path": PATH, "pools": POOLS, "error": "x"}
    assert not types.validate("catalog", cat)
    cat["executors"] = {"pools": POOLS}
    assert types.validate("catalog", cat)           # path 必填


# ---- 池不改变没有用池的设计稿（I3 更新 ui-locate 的参数洞 golden） ----

GOLDEN = {  # main adee106 上同一份编译的 (loop, holes, assumed) 规范 JSON 的 sha256；加池之前就是这三个值（O 线 E-01 只换了 check 参数洞的 hint，loop 与 assumed 不变）
    "coding_loop": "b41ec607f40f8b0973bce3ab9770fa972b79325331dc1e8747c9ed68ab226106",
    "ui-locate": "3c0cac88a067ad74d30f19708f3e7595cb53b322f13d641158771d7e42f70678",
    "change": "dcbc57cef2d46c52295c37a8d2582de934c8b3947c8333223ae3c5e3c4fd4f8a",
}


def old_specs():
    from evals.run_eval import FIXTURES, catalog_for
    load = lambda p: json.loads(p.read_text(encoding="utf-8"))
    return {
        "coding_loop": (load(FIXTURES / "coding_loop" / "design.json"), catalog_for(FIXTURES / "coding_loop")),
        "ui-locate": (load(FIXTURES / "ui-locate" / "design.json"), catalog_for(FIXTURES / "ui-locate")),
        "change": (load(ROOT / "tests/fixtures/change/change.json.design.json")["spec"], catalog_for(FIXTURES / "coding_loop")),
    }


def fingerprint(result):
    blob = json.dumps({"loop": result.loop, "holes": result.holes, "assumed": result.assumed}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_old_designs_compile_exactly_as_before_pools_existed(name):
    source, cat = old_specs()[name]
    assert fingerprint(compile(source, cat)) == GOLDEN[name]
    # 有没有配置、池里有什么，都不影响没用池的设计稿
    for executors in ({"path": PATH}, {"path": PATH, "pools": POOLS}, {"path": PATH, "error": "坏了"}):
        assert fingerprint(compile(source, {**cat, "executors": executors})) == GOLDEN[name]

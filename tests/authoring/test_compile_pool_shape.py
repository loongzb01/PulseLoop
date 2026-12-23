"""调用方传给 compile/verify 的池定义（catalog["executors"]）先按 catalog.schema 校验：
形状错、空池、成员缺字段、成员重复统一报 EXECUTORS_CONFIG 并点名位置，不抛 AttributeError/TypeError/KeyError。
另：示例配置 executors.example.json 里的池现在都能编译。"""
import pytest

from pulseloop.authoring.compile import compile, verify
from tests.authoring.test_compile import ROOT, spec, step
from tests.authoring.test_compile_models import real_catalog
from tests.authoring.test_compile_pool import PATH, POOLS, built_pool, with_pool

pytestmark = pytest.mark.fast_contract

GOOD = {"backend": "codex", "model": "gpt-6.1-sol"}


@pytest.mark.parametrize("executors,needle", [
    ("x", "（顶层）"), ([], "（顶层）"), ({}, "'path' is a required property"),
    ({"pools": {"a": [GOOD]}}, "'path' is a required property"),
    ({"path": 3}, "path："), ({"path": PATH, "pools": []}, "pools："),
    ({"path": PATH, "pools": {"a": []}}, "pools/a：[] should be non-empty"),
    ({"path": PATH, "pools": {"a": "codex"}}, "pools/a："), ({"path": PATH, "pools": {"a": [None]}}, "pools/a/0："),
    ({"path": PATH, "pools": {"a": [{"backend": "codex"}]}}, "pools/a/0：'model' is a required property"),
    ({"path": PATH, "pools": {"a": [{"model": "m"}]}}, "'backend' is a required property"),
    ({"path": PATH, "pools": {"a": [{**GOOD, "model": "x*"}]}}, "pools/a/0/model"),
    ({"path": PATH, "pools": {"A b": [GOOD]}}, "pools："),
    ({"path": PATH, "pools": {"a": [GOOD, dict(GOOD)]}}, "pools/a/1：与前面的成员重复"),
    ({"path": PATH, "pools": {"a": [GOOD, {**GOOD, "effort": "high"}, {**GOOD, "effort": "high"}]}}, "pools/a/2：与前面的成员重复"),
])
def test_malformed_pool_definitions_are_executors_config_not_a_crash(executors, needle):
    cat = real_catalog()
    cat["executors"] = executors
    for source in (with_pool(pool="a"), spec(step("worker", "agent"))):     # 用没用池都在入口拦下
        result = compile(source, cat)
        assert result.loop is None and [e["code"] for e in result.errors] == ["EXECUTORS_CONFIG"], result.errors
        assert needle in result.errors[0]["message"] and result.errors[0]["at"] == "catalog.executors" and result.errors[0]["fix"]
        errors = verify(source, {}, executors)
        assert [e["code"] for e in errors] == ["EXECUTORS_CONFIG"] and needle in errors[0]["message"]


def test_shape_check_leaves_the_valid_cases_alone():
    for executors in (None, {"path": PATH}, {"path": PATH, "error": "坏了"}, {"path": PATH, "pools": POOLS}):
        cat = real_catalog()
        if executors is not None:
            cat["executors"] = executors
        assert "EXECUTORS_CONFIG" not in {e["code"] for e in compile(spec(step("w", "agent")), cat).errors}


def test_example_config_pools_compile_for_agent_and_judge():
    """docs 里的 executors.example.json 是给用户抄的：它的池现在都能编译（opencode-go/deepseek-v4.1-flash 已登记）。"""
    from pulseloop.runtime import executors_config as E
    example = ROOT / "docs/plans/2026-10-18-executors/executors.example.json"
    config = E.load_config(example)
    cat = real_catalog()
    cat["executors"] = {"path": str(example), "pools": config["pools"]}
    for pool, kind in (("cheap-agent", "agent"), ("cheap-agent", "judge"), ("strong-judge", "judge")):
        result = built_pool(with_pool(kind, pool), cat)
        assert result.loop["nodes"]["worker"]["params"]["executors"] == config["pools"][pool]

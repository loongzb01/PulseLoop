"""离线回归测试：authoring bh5 缺陷修复（P1-1 模板路径穿越、P1-5 云端后端 NETWORK_CONFLICT）。"""
from __future__ import annotations

import json

import pytest

from pulseloop.authoring import catalog, mutations
from pulseloop.authoring.compile import compile, verify
from tests.authoring.test_compile import codes, spec, step
from tests.authoring.test_compile_models import real_catalog

pytestmark = pytest.mark.fast_contract


# ---- [P1-1] mutations.init(name, template) 防路径穿越 ----

def test_init_rejects_template_path_traversal_and_non_file(tmp_path, monkeypatch):
    """template 必须是 TEMPLATES_DIR 下已存在的普通 *.json 文件名，杜绝相对穿越与绝对路径读取。"""
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"schema": "pulseloop.loop/2", "name": "x", "nodes": {}, "edges": []}), encoding="utf-8")

    # 相对路径穿越与绝对路径均拒绝
    for bad in ("../templates/coding", "../../../../etc/passwd", str(secret.with_suffix("")), "coding.json", "/tmp/evil"):
        resp = mutations.init("demo", bad)
        assert not resp["ok"] and resp["errors"][0]["code"] == "UNKNOWN_TEMPLATE", (bad, resp)

    # 目录下同名目录（非普通文件）同样拒绝
    fake_dir = tmp_path / "templates"
    fake_dir.mkdir()
    (fake_dir / "valid.json").write_text(json.dumps({"schema": "pulseloop.loop/2", "name": "v", "nodes": {}, "edges": []}), encoding="utf-8")
    (fake_dir / "dir_tmpl.json").mkdir()
    monkeypatch.setattr(mutations, "TEMPLATES_DIR", fake_dir)

    assert mutations.init("demo", "valid")["ok"]
    bad_dir = mutations.init("demo", "dir_tmpl")
    assert not bad_dir["ok"] and bad_dir["errors"][0]["code"] == "UNKNOWN_TEMPLATE"
    outside = mutations.init("demo", "../secret")
    assert not outside["ok"] and outside["errors"][0]["code"] == "UNKNOWN_TEMPLATE"


# ---- [P1-5] 云端后端要求 boundary.network=true ----

@pytest.mark.parametrize("backend", ["agy-cloud", "codex-cloud", "claude-cloud"])
def test_cloud_backends_require_network_true_in_executors_and_pool(backend):
    """agy-cloud / codex-cloud / claude-cloud 在 boundary.network=false 时，直选与池展开均报 NETWORK_CONFLICT。"""
    assert backend in catalog.NETWORK_BACKENDS
    cat = real_catalog()
    model = catalog.BACKEND_MODELS[backend]["default_model"]

    # 1. _executors() 直选
    offline_spec = spec(
        step("work", "agent", **{"with": {"backend": backend, "model": model}}),
        boundary={"write": ["."], "network": False, "human_before": []},
    )
    res_off = compile(offline_spec, cat)
    assert codes(res_off) == {"NETWORK_CONFLICT"}
    assert res_off.errors[0]["at"] == "/steps/0/with/backend"

    online_spec = spec(
        step("work", "agent", **{"with": {"backend": backend, "model": model}}),
        boundary={"write": ["."], "network": True, "human_before": []},
    )
    res_on = compile(online_spec, cat)
    assert not res_on.errors and res_on.loop is not None
    assert verify(online_spec, res_on.loop) == []
    # verify 对 network=false 同样报 NETWORK_CONFLICT
    assert {e["code"] for e in verify(offline_spec, res_on.loop)} == {"NETWORK_CONFLICT"}

    # 2. _pool_members() 池展开
    executors_ctx = {"path": "/tmp/executors.json", "pools": {"cloud_pool": [{"backend": backend, "model": model}]}}
    cat_with_pool = {**cat, "executors": executors_ctx}
    pool_off = spec(
        step("work", "agent", **{"with": {"pool": "cloud_pool"}}),
        boundary={"write": ["."], "network": False, "human_before": []},
    )
    pool_res_off = compile(pool_off, cat_with_pool)
    assert codes(pool_res_off) == {"NETWORK_CONFLICT"}
    assert pool_res_off.errors[0]["at"] == "/steps/0/with/pool"

    pool_on = spec(
        step("work", "agent", **{"with": {"pool": "cloud_pool"}}),
        boundary={"write": ["."], "network": True, "human_before": []},
    )
    pool_res_on = compile(pool_on, cat_with_pool)
    assert not pool_res_on.errors and pool_res_on.loop is not None
    assert verify(pool_on, pool_res_on.loop, executors_ctx) == []
    assert {e["code"] for e in verify(pool_off, pool_res_on.loop, executors_ctx)} == {"NETWORK_CONFLICT"}

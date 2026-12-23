"""创建审计 A1/A3/A4 的回归（2026-10-27 authoring 独立审计）：都走 MCP 公开工具，不调模型。

A1 单字段 node_file 洞：保存到别的目录后填写记录与 loop 一致，立刻 recompile 逐字节不变；保存目录里放同名诱饵也不改值。
   第六轮 E-04 起，program 自己 params_schema 里叫 node_file 的参数是业务数据，不是程序引用，保存时原样保留；
   真正的程序引用位置（program 的 params.node_file、check 的 params.args.node_file 等）照旧重定位。
A3 设计确认绑定当时给人看的编译结果：同目录刷新 catalog 后用到的池变了，旧确认不能编进新成员；无关变化照常确认。
A4 程序 YAML 有重复键：创建期就报 NODE_FILE（点名键与行号），不等运行才失败。
"""
import asyncio
import copy
import json
import os
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.interfaces import cli as CLI, creation
from pulseloop.interfaces.mcp import create_server
from pulseloop.services.common import design_warning, digest
from tests.authoring.test_compile import spec, step
from tests.interfaces.test_executors_interfaces import CONFIG, FREE, SOL, call

pytestmark = pytest.mark.fast_contract

LEAF = {"node_id": "leaf", "command": {"argv": ["python3", "-c", "print('{}')"]}, "input": "json_stdin",
        "output": "json_stdout", "timeout_seconds": 5, "params_schema": {"type": "object"},
        "output_schema": {"type": "object"}}


@pytest.fixture(autouse=True)
def _no_dsh_probe(tmp_path, monkeypatch):
    """组目录时不去跑本机 dsh 读配置（也不碰它的凭据）；HOME 指到临时目录。"""
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "no-dsh"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def program(node_id, properties=None, closed=True):
    doc = copy.deepcopy(LEAF)
    doc["node_id"] = node_id
    if properties is not None:
        doc["params_schema"] = {"type": "object", "properties": properties, "required": sorted(properties)}
        if closed:
            doc["params_schema"]["additionalProperties"] = False
    return doc


def dump(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


async def create(source, out, fills):
    """design_check → confirm_spec → fill（按 holes 依次取 fills[path]）→ validate → readback → save。"""
    server = create_server()
    async with create_connected_server_and_client_session(server) as s:
        checked = await call(s, "design_check", draft=source)
        assert checked["ok"], checked
        confirmed = await call(s, "confirm_spec", digest=checked["result"]["digest"])
        assert confirmed["ok"], confirmed
        for h in confirmed["result"]["holes"]:
            done = await call(s, "fill", node=h["node"], path=h["path"], value=fills.get(h["path"], h["prefill"]))
            assert done["ok"], done
        for tool in ("validate", "readback"):
            assert (await call(s, tool))["ok"]
        saved = await call(s, "save", path=str(out))
        assert saved["ok"], saved
        return server


def at(loop, record):
    value = loop["nodes"][record["node"]]
    for part in record["path"].split("."):
        value = value[part]
    return value


# ---------------------------------------------------------------- A1

SCALAR = {"node_file": {"type": "string"}}


@pytest.mark.parametrize("shape", ["string", "object"])
def test_program_reference_hole_moves_with_the_loop(tmp_path, monkeypatch, shape):
    """string：封闭 params_schema 拆成 params.args.node_file 单字段洞，值是字符串；
    object：开放 params_schema 整个 params.args 是一个对象洞，node_file 在对象里。
    两种都是 outer 程序的业务参数（E-04）：保存到别的目录后原样不变，外层程序引用照旧重定位。"""
    assets, out = tmp_path / "assets", tmp_path / "out"
    assets.mkdir(), out.mkdir()
    dump(assets / "leaf.node.yaml", LEAF)
    dump(assets / "outer.node.yaml", program("outer", SCALAR, closed=shape == "string"))
    monkeypatch.chdir(assets)
    source = spec(step("runprog", "program", program={"node_file": "outer.node.yaml"}))
    fills = ({"params.args.node_file": "leaf.node.yaml"} if shape == "string"
             else {"params.args": {"node_file": "leaf.node.yaml"}})
    asyncio.run(create(source, out / "loop.json", fills))

    path, side = out / "loop.json", out / "loop.json.design.json"
    loop, record = json.loads(path.read_text()), json.loads(side.read_text())
    assert loop["nodes"]["runprog"]["params"]["args"]["node_file"] == "leaf.node.yaml"          # E-04：业务值逐字不变
    assert loop["nodes"]["runprog"]["params"]["node_file"] == "../assets/outer.node.yaml"       # 程序引用照旧重定位
    assert [at(loop, r) for r in record["holes"]] == [r["value"] for r in record["holes"]]   # 三份同一拼写
    assert record["loop_digest"] == digest(loop) and design_warning(path, loop) is None

    before, side_before = path.read_bytes(), side.read_bytes()
    out_now = CLI._recompile({"loop": str(path)})
    assert out_now["ok"], out_now["errors"]
    assert out_now["result"]["changed"] is False
    assert path.read_bytes() == before and side.read_bytes() == side_before

    decoy = program("decoy")                       # 保存目录里出现同名文件：业务值不变，外层引用仍指向 assets 那份
    dump(out / "leaf.node.yaml", decoy)
    again = CLI._recompile({"loop": str(path)})
    assert again["ok"] and again["result"]["changed"] is False, again
    saved = json.loads(path.read_text())["nodes"]["runprog"]["params"]
    assert saved["args"]["node_file"] == "leaf.node.yaml" and saved["node_file"] == "../assets/outer.node.yaml"


def test_relocate_keeps_the_hole_path_context(tmp_path):
    """只有契约定义的程序引用位置上的 node_file 是程序引用（E-04）：check 的 params.args.node_file 重定位；
    program 的 params.args 是业务参数，里面同名的键、同样的字符串都原样保留；schema/vars 里的不动。"""
    loop = {"nodes": {"p": {"kind": "program", "params": {
        "node_file": "outer.node.yaml",
        "args": {"node_file": "leaf.node.yaml", "label": "leaf.node.yaml",
                 "nested": {"node_file": "leaf.node.yaml"}},
        "output_schema": {"node_file": "leaf.node.yaml"}}},
        "c": {"kind": "check", "params": {"provider": "script", "args": {
            "node_file": "leaf.node.yaml", "args": {"node_file": "leaf.node.yaml"}}}}}}
    records = [{"node": "p", "path": "params.args.node_file", "value": "leaf.node.yaml"},
               {"node": "p", "path": "params.args.label", "value": "leaf.node.yaml"},
               {"node": "p", "path": "params.args.nested", "value": {"node_file": "leaf.node.yaml"}},
               {"node": "p", "path": "params.output_schema", "value": {"node_file": "leaf.node.yaml"}},
               {"node": "c", "path": "params.args",
                "value": {"node_file": "leaf.node.yaml", "args": {"node_file": "leaf.node.yaml"}}}]
    source = spec(step("p", "program", program={"node_file": "outer.node.yaml"}), step("c", "check"))
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    saved, _, saved_records = creation.relocate(loop, source, records, tmp_path / "a", tmp_path / "b")
    assert [r["value"] for r in saved_records] == [
        "leaf.node.yaml", "leaf.node.yaml", {"node_file": "leaf.node.yaml"}, {"node_file": "leaf.node.yaml"},
        {"node_file": "../a/leaf.node.yaml", "args": {"node_file": "leaf.node.yaml"}}]
    assert saved["nodes"]["p"]["params"]["node_file"] == "../a/outer.node.yaml"
    assert [at(saved, r) for r in saved_records] == [r["value"] for r in saved_records]
    assert records[0]["value"] == "leaf.node.yaml" and records[4]["value"]["node_file"] == "leaf.node.yaml"   # 原记录不被就地改


# ---------------------------------------------------------------- A3

@pytest.fixture
def pools_host(tmp_path, monkeypatch):
    config = tmp_path / "executors.json"
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(config))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.chdir(tmp_path)

    def write(pools):
        dump(config, {**CONFIG, "pools": pools})
    return write


def test_confirmation_does_not_compile_a_pool_that_changed_after_it_was_shown(pools_host, tmp_path):
    pools_host({"cheap": [SOL]})
    source = spec(step("write", "agent", **{"with": {"pool": "cheap"}}))

    async def go():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            checked = await call(s, "design_check", draft=source)
            assert "codex:gpt-6.1-sol" in "\n".join(checked["result"]["lines"])
            pools_host({"cheap": [FREE]})                        # 另一处改了同名池
            assert (await call(s, "catalog", dir=str(tmp_path)))["ok"]   # 同目录刷新目录
            stale = await call(s, "confirm_spec", digest=checked["result"]["digest"])
            assert not stale["ok"] and stale["errors"][0]["code"] == "SPEC_STALE", stale
            assert "cheap" in stale["errors"][0]["message"] and stale["errors"][0]["fix"] == "design_check"
            assert server.phase == "design" and server.spec is None and server.loop["nodes"] == {}
            again = await call(s, "design_check", draft=source)  # 重新给人看新的成员，再确认
            assert "opencode:opencode/deepseek-v4.1-flash-free" in "\n".join(again["result"]["lines"])
            assert (await call(s, "confirm_spec", digest=again["result"]["digest"]))["ok"]
            assert server.loop["nodes"]["write"]["params"]["executors"] == [FREE]
    asyncio.run(go())


def test_unrelated_catalog_changes_do_not_break_the_confirmation(pools_host, tmp_path):
    pools_host({"cheap": [SOL]})
    source = spec(step("write", "agent", **{"with": {"pool": "cheap"}}))

    async def go():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            checked = await call(s, "design_check", draft=source)
            pools_host({"cheap": [SOL], "other": [FREE]})        # 加了一个没用到的池
            dump(tmp_path / "extra.node.yaml", program("extra"))  # 程序目录多了一个程序
            assert (await call(s, "catalog", dir=str(tmp_path)))["ok"]
            confirmed = await call(s, "confirm_spec", digest=checked["result"]["digest"])
            assert confirmed["ok"], confirmed
            assert server.loop["nodes"]["write"]["params"]["executors"] == [SOL]
    asyncio.run(go())


def test_recheck_with_a_changed_pool_voids_the_old_digest(pools_host, tmp_path):
    """独立复审反例（/private/tmp/pulseloop-review2-tf618n33 test_old_confirmation_cannot_approve_changed_pool_after_recheck）：
    同一份设计稿重新 design_check，池成员变了：两张确认表不同，摘要也必须不同，旧摘要拒绝、新摘要编进新成员。"""
    pools_host({"cheap": [SOL]})
    source = spec(step("write", "agent", **{"with": {"pool": "cheap"}}))

    async def go():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            old = await call(s, "design_check", draft=source)
            pools_host({"cheap": [FREE]})
            new = await call(s, "design_check", draft=source)
            assert old["ok"] and new["ok"] and old["result"]["lines"] != new["result"]["lines"]
            assert old["result"]["digest"] != new["result"]["digest"]
            stale = await call(s, "confirm_spec", digest=old["result"]["digest"])
            assert not stale["ok"] and stale["errors"][0]["code"] == "DIGEST", stale
            assert server.loop["nodes"] == {}                              # 什么都没编
            assert (await call(s, "confirm_spec", digest=new["result"]["digest"]))["ok"]
            assert server.loop["nodes"]["write"]["params"]["executors"] == [FREE]
    asyncio.run(go())


def test_same_input_and_same_choices_keep_the_same_digest(pools_host, tmp_path):
    """同稿同选择重检：摘要不变，先前那次确认照样有效；无关的池与程序变了重检也不变。"""
    pools_host({"cheap": [SOL]})
    source = spec(step("write", "agent", **{"with": {"pool": "cheap"}}))

    async def go():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            first = await call(s, "design_check", draft=source)
            again = await call(s, "design_check", draft=source)
            assert first["result"]["digest"] == again["result"]["digest"]
            pools_host({"cheap": [SOL], "other": [FREE]})
            dump(tmp_path / "extra.node.yaml", program("extra"))
            assert (await call(s, "catalog", dir=str(tmp_path)))["ok"]
            third = await call(s, "design_check", draft=source)
            assert third["result"]["digest"] == first["result"]["digest"]
            assert (await call(s, "confirm_spec", digest=first["result"]["digest"]))["ok"]
            assert server.loop["nodes"]["write"]["params"]["executors"] == [SOL]
    asyncio.run(go())


@pytest.mark.parametrize("recheck", [True, False])
def test_changed_default_executor_voids_the_old_digest(tmp_path, monkeypatch, recheck):
    """设计没写 model，默认值取本机 dsh 配置的模型：配置变了（catalog 刷新）默认执行者就变了。
    重检后旧摘要 DIGEST；不重检直接确认 SPEC_STALE。"""
    monkeypatch.chdir(tmp_path)
    real = CLI._installed()
    configured = {"model": "deepseek-v4-flash"}

    def installed():
        out = copy.deepcopy(real)
        for b in out["backends"]:
            if b["name"] == "dsh":
                b["configured_model"] = configured["model"]
        return out
    monkeypatch.setattr(CLI, "_installed", installed)
    source = spec(step("write", "agent", **{"with": {"backend": "dsh"}}))

    async def go():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            old = await call(s, "design_check", draft=source)
            assert "默认 model=deepseek-v4-flash" in "\n".join(old["result"]["lines"]), old
            configured["model"] = "deepseek-v4.1-flash"
            assert (await call(s, "catalog", dir=str(tmp_path)))["ok"]
            if recheck:
                new = await call(s, "design_check", draft=source)
                assert "默认 model=deepseek-v4.1-flash" in "\n".join(new["result"]["lines"])
                assert new["result"]["digest"] != old["result"]["digest"]
                assert (await call(s, "confirm_spec", digest=old["result"]["digest"]))["errors"][0]["code"] == "DIGEST"
                assert (await call(s, "confirm_spec", digest=new["result"]["digest"]))["ok"]
                assert server.loop["nodes"]["write"]["params"]["model"] == "deepseek-v4.1-flash"
            else:
                out = await call(s, "confirm_spec", digest=old["result"]["digest"])
                assert out["errors"][0]["code"] == "SPEC_STALE" and server.spec is None, out
    asyncio.run(go())


def test_changed_program_parameters_void_the_old_digest(tmp_path, monkeypatch):
    """用到的程序 params_schema 多了一个参数：holes 变了，编译结果就变了，旧摘要作废。"""
    dump(tmp_path / "p.node.yaml", program("p", {"a": {"type": "string"}}))
    monkeypatch.chdir(tmp_path)
    source = spec(step("runprog", "program", program={"node_file": "p.node.yaml"}))

    async def go():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            old = await call(s, "design_check", draft=source)
            dump(tmp_path / "p.node.yaml", program("p", {"a": {"type": "string"}, "b": {"type": "string"}}))
            assert (await call(s, "catalog", dir=str(tmp_path)))["ok"]
            new = await call(s, "design_check", draft=source)
            assert new["result"]["digest"] != old["result"]["digest"]
            assert (await call(s, "confirm_spec", digest=old["result"]["digest"]))["errors"][0]["code"] == "DIGEST"
            confirmed = await call(s, "confirm_spec", digest=new["result"]["digest"])
            assert {h["path"] for h in confirmed["result"]["holes"]} == {"params.args.a", "params.args.b"}
    asyncio.run(go())


# ---------------------------------------------------------------- A4

DUPLICATE = LEAF | {"node_id": "local"}


def duplicate_text():
    text = json.dumps(DUPLICATE, ensure_ascii=False, indent=2)
    return text.replace('"timeout_seconds": 5,', '"timeout_seconds": 5,\n  "timeout_seconds": 5,')


def test_duplicate_key_program_is_refused_at_design_check(tmp_path, monkeypatch):
    (tmp_path / "local.node.yaml").write_text(duplicate_text(), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    source = spec(step("runprog", "program", program={"node_file": "local.node.yaml"}))

    async def go():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            listing = await call(s, "catalog")
            assert "local.node.yaml" not in listing["result"]["text"]
            checked = await call(s, "design_check", draft=source)
            assert not checked["ok"] and server.spec is None
            [error] = [e for e in checked["errors"] if "local.node.yaml" in e["message"]]
            assert "含重复键 'timeout_seconds'（第" in error["message"], error
    asyncio.run(go())


def test_program_edited_to_duplicate_keys_after_confirm_is_caught_by_validate(tmp_path, monkeypatch):
    dump(tmp_path / "local.node.yaml", DUPLICATE)
    monkeypatch.chdir(tmp_path)
    source = spec(step("runprog", "program", program={"node_file": "local.node.yaml"}))

    async def go():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            checked = await call(s, "design_check", draft=source)
            confirmed = await call(s, "confirm_spec", digest=checked["result"]["digest"])
            for h in confirmed["result"]["holes"]:
                assert (await call(s, "fill", node=h["node"], path=h["path"], value=h["prefill"]))["ok"]
            assert (await call(s, "validate"))["ok"]
            (tmp_path / "local.node.yaml").write_text(duplicate_text(), encoding="utf-8")
            out = await call(s, "validate")
            assert not out["ok"] and out["errors"][0]["code"] == "NODE_FILE"
            assert "含重复键 'timeout_seconds'" in out["errors"][0]["message"]
            assert (await call(s, "readback"))["errors"][0]["code"] == "PHASE"
    asyncio.run(go())


def test_recompile_refuses_a_saved_loop_whose_program_gained_duplicate_keys(tmp_path, monkeypatch):
    dump(tmp_path / "local.node.yaml", DUPLICATE)
    monkeypatch.chdir(tmp_path)
    source = spec(step("runprog", "program", program={"node_file": "local.node.yaml"}))
    asyncio.run(create(source, tmp_path / "loop.json", {}))
    before = (tmp_path / "loop.json").read_bytes()
    (tmp_path / "local.node.yaml").write_text(duplicate_text(), encoding="utf-8")
    out = CLI._recompile({"loop": str(tmp_path / "loop.json")})
    assert not out["ok"] and "含重复键" in json.dumps(out["errors"], ensure_ascii=False)
    assert (tmp_path / "loop.json").read_bytes() == before

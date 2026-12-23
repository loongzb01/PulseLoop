"""save 的产物必须等于 compile(spec, fills)：MCP 保存后立刻 recompile，loop 文件逐字节不变。

夹具是用户 2026-10-20 经 MCP 保存的 bughunt / bugfix 设计记录（holes 里的程序引用改成夹具内相对路径，
执行者配置照抄本机 executors.json）。两种拼写都要稳：
- absolute：用户当时的情形，填写里写程序的绝对路径，loop 存在程序旁边；
- elsewhere：填写写相对程序目录的路径，loop 存到另一个目录。
"""
import asyncio
import difflib
import json
import shutil
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.interfaces import cli as CLI
from pulseloop.interfaces.mcp import create_server
from tests.interfaces.test_mcp import call

pytestmark = pytest.mark.fast_contract
FIXTURE = Path(__file__).parent / "fixtures" / "save_drift"


async def save(name, record, path):
    server = create_server()
    async with create_connected_server_and_client_session(server) as session:
        assert (await call(session, "init", name=name))["ok"]
        checked = await call(session, "design_check", draft=record["spec"], notes=record["notes"])
        assert checked["result"]["errors"] == [], checked
        confirmed = await call(session, "confirm_spec", digest=checked["result"]["digest"])
        assert confirmed["ok"], confirmed
        holes = {(h["node"], h["path"]) for h in confirmed["result"]["holes"]}
        assert holes == {(r["node"], r["path"]) for r in record["holes"]}
        for r in record["holes"]:
            filled = await call(session, "fill", node=r["node"], path=r["path"], value=r["value"])
            assert filled["ok"], filled
        assert (await call(session, "validate"))["ok"]
        assert (await call(session, "readback"))["ok"]
        saved = await call(session, "save", path=str(path))
        assert saved["ok"], saved


@pytest.mark.parametrize("name", ["bughunt", "bugfix"])
@pytest.mark.parametrize("spelling", ["absolute", "elsewhere"])
def test_recompile_right_after_save_changes_nothing(tmp_path, monkeypatch, name, spelling):
    programs = tmp_path / "loops"
    shutil.copytree(FIXTURE / "programs", programs / "programs")
    config = tmp_path / "executors.json"
    shutil.copy(FIXTURE / "executors.json", config)
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(config))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.chdir(programs)   # MCP 服务的程序目录 = 服务当前目录
    record = json.loads((FIXTURE / f"{name}.design.json").read_text(encoding="utf-8"))
    if spelling == "absolute":
        for r in record["holes"]:
            if isinstance(r["value"], dict) and "node_file" in r["value"]:
                r["value"]["node_file"] = str(programs / r["value"]["node_file"])
        path = programs / f"{name}.json"
    else:
        path = tmp_path / "out" / f"{name}.json"
        path.parent.mkdir()
    asyncio.run(save(name, record, path))
    side = path.with_name(path.name + ".design.json")
    before, side_before = path.read_bytes(), side.read_bytes()

    out = CLI._recompile({"loop": str(path)})
    after = path.read_text(encoding="utf-8")
    diff = "".join(difflib.unified_diff(before.decode().splitlines(True), after.splitlines(True), "save", "recompile"))
    assert out["ok"], out["errors"]
    assert after.encode() == before, diff
    assert side.read_bytes() == side_before
    assert out["result"]["changed"] is False


def test_cli_create_then_recompile_changes_nothing(tmp_path, monkeypatch, capsys):
    """CLI create 走同一个 creation.relocate：--dir 与 --loop 不同目录时，填写记录也落成相对 loop 的拼写。"""
    from tests.authoring.test_compile import spec, step
    from tests.interfaces.test_create import Scripted, _design, _patch, _run
    shutil.copytree(FIXTURE / "programs", tmp_path / "assets" / "programs")
    output = tmp_path / "out" / "loop.json"
    source = spec({**step("guard", "check"), "with": {"provider": "script"}})
    fill = {"node": "guard", "path": "params.args",
            "value": {"node_file": "programs/guard.node.yaml", "args": {"repro": "tests/test_x.py"}}}
    _patch(monkeypatch, Scripted([_design(source), {"fills": [fill], "done": True}]))
    code, resp = _run(capsys, "create", "x", "--auto", "--dir", str(tmp_path / "assets"), "--loop", str(output))
    assert code == 0, resp
    record = json.loads(output.with_name(output.name + ".design.json").read_text(encoding="utf-8"))
    assert record["holes"][0]["value"]["node_file"] == "../assets/programs/guard.node.yaml"
    before = output.read_bytes()
    out = CLI._recompile({"loop": str(output)})
    assert out["ok"] and out["result"]["changed"] is False, out
    assert output.read_bytes() == before

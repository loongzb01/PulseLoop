"""陌生人测试的 MCP 回归：用客户模型当时交的草稿原件走官方 SDK 内存客户端。

#1 verify 没落成节点 design_check 不过；#2 字段写法看得到（design_schema）、执行者能在 MCP 流程里选成 claude。
"""
import asyncio
import copy
import json
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.interfaces.creator import DESIGN_EXAMPLE
from pulseloop.interfaces.mcp import create_server
from pulseloop.kernel import types
from pulseloop.services.common import design_warning

pytestmark = pytest.mark.fast_contract
FIXTURE = Path(__file__).parents[1] / "fixtures" / "stranger"
DRAFTS = [json.loads(line)["input"]["draft"] for line in (FIXTURE / "drafts.jsonl").read_text().splitlines()]
RECORD = json.loads((FIXTURE / "loop.json.design.json").read_text())
ORIGINAL, WHO, REVISED = DRAFTS[4], DRAFTS[5], DRAFTS[7]


async def call(session, tool_name, **args):
    result = await session.call_tool(tool_name, args)
    assert not result.isError, result
    response = json.loads(result.content[0].text)
    assert types.validate("response", response) == [], response
    return response


def test_design_schema_tool_returns_contract_and_a_compiling_example():
    async def check():
        async with create_connected_server_and_client_session(create_server()) as session:
            listed = {t.name for t in (await session.list_tools()).tools}
            assert "design_schema" in listed
            got = await call(session, "design_schema")
            assert got["ok"] and got["result"]["schema"] == types.SCHEMAS["design"]
            assert got["result"]["example"] == DESIGN_EXAMPLE
            # 示例原样交给 design_check 就能过，而且已经指定了 claude
            checked = await call(session, "design_check", draft=got["result"]["example"])
            assert checked["ok"], checked
            assert any("backend=claude" in line for line in checked["result"]["lines"])
    asyncio.run(check())


def test_verify_without_step_fails_design_check():
    async def check():
        async with create_connected_server_and_client_session(create_server()) as session:
            assert (await call(session, "init", name="loop"))["ok"]
            denied = await call(session, "design_check", draft=ORIGINAL)
            assert not denied["ok"]
            [error] = denied["errors"]
            assert error["code"] == "VERIFY_NOT_A_STEP" and error["at"] == "/verify"
            assert '"kind": "check"' in error["hint"] and '"does": "python3 -m unittest"' in error["hint"]
            # 拿不到 digest，就确认不了
            assert (await call(session, "confirm_spec", digest="92dece939a46"))["errors"][0]["code"] == "PHASE"
    asyncio.run(check())


def test_wrong_place_executor_points_to_with_and_with_reaches_the_loop(tmp_path):
    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            assert (await call(session, "init", name="loop"))["ok"]
            denied = await call(session, "design_check", draft=WHO)
            [error] = denied["errors"]
            assert "写进 with" in error["message"] and "按 design.schema.json" not in error.get("hint", "")
            assert '"with": {"backend": "claude", "model": "claude-sonnet-5-5"}' in error["hint"]

            draft = copy.deepcopy(REVISED)
            draft["steps"][0]["with"] = {"backend": "claude", "model": "claude-sonnet-5-5"}
            checked = await call(session, "design_check", draft=draft)
            lines = checked["result"]["lines"]
            assert "验证：python3 -m unittest（对应步骤：tests）" in lines
            assert any(line.startswith("| engineer | agent | backend=claude；model=claude-sonnet-5-5 |") for line in lines)
            confirmed = await call(session, "confirm_spec", digest=checked["result"]["digest"])
            approve = next(h for h in confirmed["result"]["holes"] if h["node"] == "approve")
            assert "不要断言检查已通过" in approve["hint"]
            for hole in RECORD["holes"]:
                value = "是否批准合并到 main？" if hole["node"] == "approve" else hole["value"]
                assert (await call(session, "fill", node=hole["node"], path=hole["path"], value=value))["ok"]
            assert (await call(session, "validate"))["ok"]
            back = await call(session, "readback")
            assert back["ok"] and "让 claude（claude-sonnet-5-5）做" in back["result"]["explain"][1]
            path = tmp_path / "loop.json"
            assert (await call(session, "save", path=str(path)))["ok"]
            # 陌生人不必再存完用 CLI set 改执行者，设计记录与 loop 一致，运行不再提醒
            assert design_warning(path, json.loads(path.read_text())) is None
    asyncio.run(check())

"""devin 经正式 catalog 入口（CLI catalog 与 MCP 创建流程）到达编译（2026-12-10）：缺 model 补 swe-2.1 并在确认表标"默认"；
显式 claude-opus-5.5 / gemini-4-neon 与 effort 一路走到 design_check → confirm_spec → fill → validate → readback → save；
三段目录 ≤2000。不做真实调用。"""
import asyncio
from importlib.metadata import EntryPoint
import json
from pathlib import Path
import tomllib

import pytest

from pulseloop.authoring.catalog import TOKEN_LIMIT, render, token_count
from pulseloop.authoring.compile import compile
from pulseloop.kernel.types import validate

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
DESIGN = ROOT / "tests/contracts/examples/design_with.json"


@pytest.fixture
def catalog(cli, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "absent-dsh"))
    result = cli("catalog", plugins=True)
    assert result.code == 0, result.json
    return result.json["result"]


@pytest.fixture
def pyproject_plugins(tmp_path, monkeypatch):
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["entry-points"]
    monkeypatch.setattr(
        "pulseloop.runtime.support.entry_points",
        lambda *, group, name=None: [
            EntryPoint(name=n, value=v, group=group)
            for n, v in config.get(group, {}).items()
            if name in (None, n)
        ],
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "absent-dsh"))


def design(write=None, judge=None):
    spec = json.loads(DESIGN.read_bytes())
    spec["steps"][0]["with"] = {"backend": "devin", **(write or {})}
    spec["steps"][2]["with"] = {"backend": "devin", **(judge or {})}
    return spec


def test_devin_listed_in_cli_catalog_with_budget(catalog):
    assert not validate("catalog", catalog)
    devin = next(b for b in catalog["installed"]["backends"] if b["name"] == "devin")
    assert devin["models"][0] == devin["default_model"] == "swe-2.1" and "claude-opus-5.5" in devin["models"]
    assert devin["read_only_capable"] is True and devin["no_tools_capable"] is False
    line = next(ln for ln in render(catalog, "design").splitlines() if ln.startswith("devin"))
    assert "可只读" in line and "无工具" not in line and "强度low/medium/high/max" in line
    for part in ("design", "fill", "commands"):
        assert token_count(render(catalog, part)) <= TOKEN_LIMIT


def test_cli_catalog_compiles_default_and_explicit(catalog):
    default = compile(design(), catalog)
    assert not default.errors, default.errors
    nodes = default.loop["nodes"]
    assert nodes["write"]["params"]["model"] == nodes["purpose"]["params"]["model"] == "swe-2.1"
    explicit = compile(
        design({"model": "claude-opus-5.5", "effort": "max"}, {"model": "gemini-4-neon", "effort": "high"}),
        catalog,
    )
    assert not explicit.errors, explicit.errors
    assert explicit.loop["nodes"]["write"]["params"]["effort"] == "max"
    assert explicit.loop["nodes"]["purpose"]["params"]["effort"] == "high"


def test_mcp_creation_flow_with_devin(tmp_path, pyproject_plugins):
    from mcp.shared.memory import create_connected_server_and_client_session
    from pulseloop.interfaces.mcp import create_server

    draft = design(judge={"model": "gemini-4-neon", "effort": "high"})
    draft["steps"].insert(
        1,
        {
            "id": "polish",
            "kind": "agent",
            "does": "润色 README",
            "with": {"backend": "devin", "model": "claude-opus-5.5", "effort": "high"},
            "on_fail": {"means": "没改好", "back_to": "polish", "max": 0, "exhausted": "failure"},
        },
    )

    async def call_tool(session, tool, **args):
        result = await session.call_tool(tool, args)
        response = json.loads(result.content[0].text)
        assert response["ok"], (tool, response)
        return response["result"]

    async def scenario():
        async with create_connected_server_and_client_session(create_server()) as session:
            checked = await call_tool(session, "design_check", draft=draft, notes=[])
            who = {
                cells[1].strip(): cells[3].strip()
                for cells in (line.split("|") for line in checked["lines"] if line.startswith("| "))
            }
            assert who["write"] == "backend=devin；默认 model=swe-2.1"
            assert who["polish"].startswith("backend=devin；model=claude-opus-5.5") and "effort=high" in who["polish"]
            assert who["purpose"].startswith("backend=devin；model=gemini-4-neon") and "effort=high" in who["purpose"]
            compiled = await call_tool(session, "confirm_spec", digest=checked["digest"])
            for hole in compiled["holes"]:
                value = {"command": "test -f README.md"} if hole["path"] == "params.args" else hole["prefill"]
                await call_tool(session, "fill", node=hole["node"], path=hole["path"], value=value)
            await call_tool(session, "validate")
            back = await call_tool(session, "readback")
            text = "\n".join(back["explain"])
            assert "devin（swe-2.1）做" in text and "devin（claude-opus-5.5，强度 high）做" in text
            assert "devin（gemini-4-neon，强度 high）评审" in text
            await call_tool(session, "save", path=str(tmp_path / "devin.json"))

    asyncio.run(scenario())
    nodes = json.loads((tmp_path / "devin.json").read_text(encoding="utf-8"))["nodes"]
    assert {
        nid: (n["params"]["backend"], n["params"]["model"], n["params"].get("effort"))
        for nid, n in nodes.items()
        if n["kind"] in ("agent", "judge")
    } == {
        "write": ("devin", "swe-2.1", None),
        "polish": ("devin", "claude-opus-5.5", "high"),
        "purpose": ("devin", "gemini-4-neon", "high"),
    }


def test_mcp_design_check_rejects_gemini_max_effort(pyproject_plugins):
    from pulseloop.interfaces.mcp import PulseLoopMCP

    out = asyncio.run(
        PulseLoopMCP().execute(
            "design_check",
            {"draft": design(judge={"model": "gemini-4-neon", "effort": "max"}), "notes": []},
        )
    )
    assert not out["ok"]
    assert [(e["code"], e["at"]) for e in out["errors"]] == [("EFFORT_UNSUPPORTED", "/steps/2/with/effort")]
    assert "gemini-4-neon 只支持：low/medium/high" in out["errors"][0]["message"]

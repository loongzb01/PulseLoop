"""agy-cloud 经正式 catalog 入口（CLI catalog 与 MCP 创建流程）到达编译（2026-12-17）：缺 model 补 gemini-4-neon-high；
显式型号一路走到 design_check → confirm_spec → fill → validate → readback → save；跨档 effort 被拒；三段目录 ≤2000。"""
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
    spec["boundary"]["network"] = True
    spec["steps"][0]["with"] = {"backend": "agy-cloud", **(write or {})}
    spec["steps"][2]["with"] = {"backend": "agy-cloud", **(judge or {})}
    return spec


def test_agy_cloud_listed_in_cli_catalog_with_budget(catalog):
    assert not validate("catalog", catalog)
    entry = next(b for b in catalog["installed"]["backends"] if b["name"] == "agy-cloud")
    assert entry["models"][0] == entry["default_model"] == "gemini-4-neon-high"
    assert entry["read_only_capable"] is True and entry["no_tools_capable"] is False
    line = next(ln for ln in render(catalog, "design").splitlines() if ln.startswith("agy-cloud"))
    assert "可只读" in line and "无工具" not in line and "强度low/medium/high" in line
    for part in ("design", "fill", "commands"):
        assert token_count(render(catalog, part)) <= TOKEN_LIMIT


def test_cli_catalog_compiles_default_and_explicit(catalog):
    default = compile(design(), catalog)
    assert not default.errors, default.errors
    nodes = default.loop["nodes"]
    assert nodes["write"]["params"]["model"] == nodes["purpose"]["params"]["model"] == "gemini-4-neon-high"
    explicit = compile(design({"model": "gemini-4-neon-xhigh"}, {"model": "gemini-4-neon-high", "effort": "high"}), catalog)
    assert not explicit.errors, explicit.errors
    assert explicit.loop["nodes"]["write"]["params"]["model"] == "gemini-4-neon-xhigh"
    assert explicit.loop["nodes"]["purpose"]["params"]["effort"] == "high"


def test_mcp_creation_flow_with_agy_cloud(tmp_path, pyproject_plugins):
    from mcp.shared.memory import create_connected_server_and_client_session
    from pulseloop.interfaces.mcp import create_server

    draft = design(judge={"model": "gemini-4-neon-xhigh"})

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
            assert who["write"] == "backend=agy-cloud；默认 model=gemini-4-neon-high"
            assert who["purpose"] == "backend=agy-cloud；model=gemini-4-neon-xhigh"
            compiled = await call_tool(session, "confirm_spec", digest=checked["digest"])
            for hole in compiled["holes"]:
                value = {"command": "test -f README.md"} if hole["path"] == "params.args" else hole["prefill"]
                await call_tool(session, "fill", node=hole["node"], path=hole["path"], value=value)
            await call_tool(session, "validate")
            back = await call_tool(session, "readback")
            text = "\n".join(back["explain"])
            assert "agy-cloud（gemini-4-neon-high）做" in text and "agy-cloud（gemini-4-neon-xhigh）评审" in text
            await call_tool(session, "save", path=str(tmp_path / "agy_cloud.json"))

    asyncio.run(scenario())
    nodes = json.loads((tmp_path / "agy_cloud.json").read_text(encoding="utf-8"))["nodes"]
    assert {
        nid: (n["params"]["backend"], n["params"]["model"])
        for nid, n in nodes.items()
        if n["kind"] in ("agent", "judge")
    } == {
        "write": ("agy-cloud", "gemini-4-neon-high"),
        "purpose": ("agy-cloud", "gemini-4-neon-xhigh"),
    }


def test_mcp_design_check_rejects_mismatched_effort_on_agy_cloud(pyproject_plugins):
    from pulseloop.interfaces.mcp import PulseLoopMCP

    out = asyncio.run(
        PulseLoopMCP().execute("design_check", {"draft": design(write={"model": "gemini-4-neon-xhigh", "effort": "high"}), "notes": []})
    )
    assert not out["ok"]
    assert [(e["code"], e["at"]) for e in out["errors"]] == [("EFFORT_UNSUPPORTED", "/steps/0/with/effort")]

"""codex-cloud 经正式 catalog 入口（CLI catalog 与 MCP 创建流程）到达编译（2026-12-11）：缺 model 补 gpt-6.3-astra；
显式型号一路走到 design_check → confirm_spec → fill → validate → readback → save；effort 被拒；三段目录 ≤2000。"""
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
    spec["steps"][0]["with"] = {"backend": "codex-cloud", **(write or {})}
    spec["steps"][2]["with"] = {"backend": "codex-cloud", **(judge or {})}
    return spec


def test_codex_cloud_listed_in_cli_catalog_with_budget(catalog):
    assert not validate("catalog", catalog)
    entry = next(b for b in catalog["installed"]["backends"] if b["name"] == "codex-cloud")
    assert entry["models"][0] == entry["default_model"] == "gpt-6.3-astra"
    assert entry["read_only_capable"] is True and entry["no_tools_capable"] is False
    line = next(ln for ln in render(catalog, "design").splitlines() if ln.startswith("codex-cloud"))
    assert "可只读" in line and "无工具" not in line and "强度" not in line
    for part in ("design", "fill", "commands"):
        assert token_count(render(catalog, part)) <= TOKEN_LIMIT


def test_cli_catalog_compiles_default_and_explicit(catalog):
    default = compile(design(), catalog)
    assert not default.errors, default.errors
    nodes = default.loop["nodes"]
    assert nodes["write"]["params"]["model"] == nodes["purpose"]["params"]["model"] == "gpt-6.3-astra"
    explicit = compile(design({"model": "gpt-6.2-astra"}, {"model": "gpt-6.3-astra"}), catalog)
    assert not explicit.errors, explicit.errors
    assert explicit.loop["nodes"]["write"]["params"]["model"] == "gpt-6.2-astra"


def test_mcp_creation_flow_with_codex_cloud(tmp_path, pyproject_plugins):
    from mcp.shared.memory import create_connected_server_and_client_session
    from pulseloop.interfaces.mcp import create_server

    draft = design(judge={"model": "gpt-6.2-astra"})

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
            assert who["write"] == "backend=codex-cloud；默认 model=gpt-6.3-astra"
            assert who["purpose"] == "backend=codex-cloud；model=gpt-6.2-astra"
            compiled = await call_tool(session, "confirm_spec", digest=checked["digest"])
            for hole in compiled["holes"]:
                value = {"command": "test -f README.md"} if hole["path"] == "params.args" else hole["prefill"]
                await call_tool(session, "fill", node=hole["node"], path=hole["path"], value=value)
            await call_tool(session, "validate")
            back = await call_tool(session, "readback")
            text = "\n".join(back["explain"])
            assert "codex-cloud（gpt-6.3-astra）做" in text and "codex-cloud（gpt-6.2-astra）评审" in text
            await call_tool(session, "save", path=str(tmp_path / "codex_cloud.json"))

    asyncio.run(scenario())
    nodes = json.loads((tmp_path / "codex_cloud.json").read_text(encoding="utf-8"))["nodes"]
    assert {
        nid: (n["params"]["backend"], n["params"]["model"])
        for nid, n in nodes.items()
        if n["kind"] in ("agent", "judge")
    } == {
        "write": ("codex-cloud", "gpt-6.3-astra"),
        "purpose": ("codex-cloud", "gpt-6.2-astra"),
    }


def test_mcp_design_check_rejects_effort_on_codex_cloud(pyproject_plugins):
    from pulseloop.interfaces.mcp import PulseLoopMCP

    out = asyncio.run(
        PulseLoopMCP().execute("design_check", {"draft": design(write={"effort": "high"}), "notes": []})
    )
    assert not out["ok"]
    assert [(e["code"], e["at"]) for e in out["errors"]] == [("EFFORT_UNSUPPORTED", "/steps/0/with/effort")]

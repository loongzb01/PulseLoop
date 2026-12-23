"""agy 经正式 catalog 入口（CLI catalog 与 MCP 创建流程）到达编译（2026-12-04 L 线）：缺 model 补 gemini-4-neon-high 并在确认表标
"默认"；显式 gemini-4-neon-xhigh 与同档 effort 一路走到 design_check → confirm_spec → fill → validate → readback → save；
三段目录 ≤2000。按 pyproject 登记取插件，不要求先重装 .venv。不做真实调用。"""
import asyncio
import json
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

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
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]
    monkeypatch.setattr("pulseloop.runtime.support.entry_points", lambda *, group, name=None: [
        EntryPoint(name=n, value=v, group=group) for n, v in config.get(group, {}).items() if name in (None, n)])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "absent-dsh"))


def design(write=None, judge=None):
    spec = json.loads(DESIGN.read_bytes())
    spec["steps"][0]["with"] = {"backend": "agy", **(write or {})}
    spec["steps"][2]["with"] = {"backend": "agy", **(judge or {})}
    return spec


def test_agy_listed_in_cli_catalog_with_budget(catalog):
    assert not validate("catalog", catalog)
    agy = next(b for b in catalog["installed"]["backends"] if b["name"] == "agy")
    assert agy["models"][0] == agy["default_model"] == "gemini-4-neon-high" and "gemini-4-neon-xhigh" in agy["models"]
    assert agy["read_only_capable"] is True and agy["no_tools_capable"] is False
    line = next(l for l in render(catalog, "design").splitlines() if l.startswith("agy"))
    assert "可只读" in line and "无工具" not in line and "强度low/medium/high" in line
    for part in ("design", "fill", "commands"):
        assert token_count(render(catalog, part)) <= TOKEN_LIMIT


def test_cli_catalog_compiles_default_and_explicit(catalog):
    default = compile(design(), catalog)
    assert not default.errors, default.errors
    nodes = default.loop["nodes"]
    assert nodes["write"]["params"]["model"] == nodes["purpose"]["params"]["model"] == "gemini-4-neon-high"
    assert {(a["node"], a["path"], a["value"]) for a in default.assumed} >= {
        ("write", "params.model", "gemini-4-neon-high"), ("purpose", "params.model", "gemini-4-neon-high")}
    explicit = compile(design({"model": "gemini-4-neon-xhigh"}, {"model": "gemini-4-neon-low", "effort": "low"}), catalog)
    assert not explicit.errors, explicit.errors
    assert explicit.loop["nodes"]["purpose"]["params"]["effort"] == "low"
    assert not any(a["path"] == "params.model" for a in explicit.assumed)


def test_mcp_creation_flow_with_agy(tmp_path, pyproject_plugins):
    """design_check → confirm_spec → fill → validate → readback → save：确认表标默认型号与强度，回读念出 agy 与型号，
    保存的 loop 带 backend/model/effort。"""
    from mcp.shared.memory import create_connected_server_and_client_session
    from pulseloop.interfaces.mcp import create_server
    draft = design(judge={"model": "gemini-4-neon-xhigh"})
    draft["steps"].insert(1, {"id": "polish", "kind": "agent", "does": "润色 README",
                              "with": {"backend": "agy", "model": "gemini-4-neon-medium", "effort": "medium"},
                              "on_fail": {"means": "没改好", "back_to": "polish", "max": 0, "exhausted": "failure"}})

    async def call(session, tool, **args):
        result = await session.call_tool(tool, args)
        response = json.loads(result.content[0].text)
        assert response["ok"], (tool, response)
        return response["result"]

    async def scenario():
        async with create_connected_server_and_client_session(create_server()) as session:
            checked = await call(session, "design_check", draft=draft, notes=[])
            who = {cells[1].strip(): cells[3].strip() for cells in
                   (line.split("|") for line in checked["lines"] if line.startswith("| "))}   # 谁来做 一栏
            assert who["write"] == "backend=agy；默认 model=gemini-4-neon-high"
            assert who["polish"].startswith("backend=agy；model=gemini-4-neon-medium") and "effort=medium" in who["polish"]
            assert who["purpose"] == "backend=agy；model=gemini-4-neon-xhigh"
            compiled = await call(session, "confirm_spec", digest=checked["digest"])
            assert not any(h["path"] in ("params.backend", "params.model") for h in compiled["holes"])
            for hole in compiled["holes"]:
                value = {"command": "test -f README.md"} if hole["path"] == "params.args" else hole["prefill"]
                await call(session, "fill", node=hole["node"], path=hole["path"], value=value)
            await call(session, "validate")
            back = await call(session, "readback")
            text = "\n".join(back["explain"])
            assert "agy（gemini-4-neon-high）做" in text and "agy（gemini-4-neon-medium，强度 medium）做" in text
            assert "agy（gemini-4-neon-xhigh）评审" in text
            await call(session, "save", path=str(tmp_path / "agy.json"))
    asyncio.run(scenario())
    nodes = json.loads((tmp_path / "agy.json").read_text())["nodes"]
    assert {nid: (n["params"]["backend"], n["params"]["model"], n["params"].get("effort"))
            for nid, n in nodes.items() if n["kind"] in ("agent", "judge")} == {
        "write": ("agy", "gemini-4-neon-high", None), "polish": ("agy", "gemini-4-neon-medium", "medium"),
        "purpose": ("agy", "gemini-4-neon-xhigh", None)}


def test_mcp_design_check_rejects_cross_tier_effort(pyproject_plugins):
    from pulseloop.interfaces.mcp import PulseLoopMCP
    out = asyncio.run(PulseLoopMCP().execute("design_check", {"draft": design({"effort": "low"}), "notes": []}))
    assert not out["ok"]
    assert [(e["code"], e["at"]) for e in out["errors"]] == [("EFFORT_UNSUPPORTED", "/steps/0/with/effort")]
    assert "gemini-4-neon-high 只支持：high" in out["errors"][0]["message"]

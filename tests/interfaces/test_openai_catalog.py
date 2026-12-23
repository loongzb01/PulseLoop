"""openai provider 的 META 经正式 catalog 入口到达编译：with.provider=openai 可用，清单外型号编译报错。"""
import json
from pathlib import Path

import pytest

from pulseloop.authoring.catalog import TOKEN_LIMIT, render, token_count
from pulseloop.authoring.compile import compile
from pulseloop.kernel.types import validate

pytestmark = pytest.mark.integration
DESIGN = Path(__file__).resolve().parents[1] / "contracts/examples/design_model_cli.json"


@pytest.fixture
def catalog(cli, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "absent-dsh"))
    result = cli("catalog", plugins=True)          # 按 pyproject 登记，不要求先重装 .venv
    assert result.code == 0, result.json
    return result.json["result"]


def design(selection):
    spec = json.loads(DESIGN.read_bytes())
    spec["steps"][0]["with"] = selection
    return spec


def test_openai_listed_with_single_model_and_budget_kept(catalog):
    assert not validate("catalog", catalog)
    openai = next(m for m in catalog["installed"]["models"] if m["name"] == "openai")
    assert openai["models"] == ["gpt-6.2-astra", "gpt-6.3-astra"] and openai["default_model"] == "gpt-6.2-astra"
    assert "OPENAI_API_KEY" in openai["help"]
    assert any(line.startswith("models openai") for line in render(catalog, "design").splitlines())
    for part in ("design", "fill", "commands"):
        assert token_count(render(catalog, part)) <= TOKEN_LIMIT


@pytest.mark.parametrize("selection,expected", [
    ({"provider": "openai", "model": "gpt-6.2-astra"}, "gpt-6.2-astra"),
    ({"provider": "openai", "model": "gpt-6.3-astra"}, "gpt-6.3-astra"),
    ({"provider": "openai"}, "gpt-6.2-astra"),
])
def test_model_step_compiles_with_openai(catalog, selection, expected):
    result = compile(design(selection), catalog)
    assert not result.errors, result.errors
    params = result.loop["nodes"]["proposal"]["params"]
    assert params["provider"] == "openai" and params["model"] == expected and "backend" not in params


def test_model_outside_openai_list_is_rejected(catalog):
    result = compile(design({"provider": "openai", "model": "gpt-6-astra"}), catalog)
    assert result.loop is None
    assert [(e["code"], e["at"]) for e in result.errors] == [("UNKNOWN_MODEL", "/steps/0/with/model")]


# ---- 2026-11-20：联网搜索与推理强度经正式入口（catalog、MCP 创建流程）----

def test_catalog_carries_declared_efforts_and_search(catalog):
    openai = next(m for m in catalog["installed"]["models"] if m["name"] == "openai")
    assert openai["efforts"] == ["low", "medium", "high", "max"] and openai["web_search"] is True
    deepseek = next(m for m in catalog["installed"]["models"] if m["name"] == "deepseek")
    assert "efforts" not in deepseek and "web_search" not in deepseek


def test_sane_meta_drops_badly_shaped_capabilities():
    from pulseloop.interfaces import cli
    meta = cli._sane_meta("x", {"help": "h", "efforts": "high", "web_search": "yes"})
    assert meta == {"help": "h"}
    assert cli._sane_meta("y", {"efforts": ["low"], "web_search": True}) == {"efforts": ["low"], "web_search": True}


def test_mcp_creation_flow_accepts_search_and_effort(tmp_path, monkeypatch):
    """design_check → confirm_spec → fill → validate → readback → save → simulate：两样新写法一路认得；
    确认表与回读念出强度和联网搜索；保存的 loop 带 params.effort 与 params.web_search。"""
    import asyncio
    import tomllib
    from importlib.metadata import EntryPoint
    from mcp.shared.memory import create_connected_server_and_client_session
    from pulseloop.interfaces.mcp import create_server
    config = tomllib.loads((Path(__file__).resolve().parents[2] / "pyproject.toml").read_text())["project"]["entry-points"]
    monkeypatch.setattr("pulseloop.runtime.support.entry_points", lambda *, group, name=None: [
        EntryPoint(name=n, value=v, group=group) for n, v in config.get(group, {}).items() if name in (None, n)])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "absent-dsh"))
    draft = design({"provider": "openai", "model": "gpt-6.2-astra", "effort": "high", "web_search": {"max_calls": 3}})
    draft["steps"].append({"id": "plain", "kind": "model", "does": "不搜索的另一步",
                           "with": {"provider": "openai", "model": "gpt-6.2-astra"},
                           "on_fail": {"means": "缺少方案", "back_to": "plain", "max": 0, "exhausted": "failure"}})

    async def call(session, tool, **args):
        result = await session.call_tool(tool, args)
        response = json.loads(result.content[0].text)
        assert response["ok"], (tool, response)
        return response["result"]

    async def scenario():
        async with create_connected_server_and_client_session(create_server()) as session:
            checked = await call(session, "design_check", draft=draft, notes=[])
            text = "\n".join(checked["lines"])
            assert "effort=high" in text and "联网搜索（服务商托管，每次调用最多 3 次）" in text
            compiled = await call(session, "confirm_spec", digest=checked["digest"])
            for hole in compiled["holes"]:
                await call(session, "fill", node=hole["node"], path=hole["path"], value=hole["prefill"])
            await call(session, "validate")
            back = await call(session, "readback")
            assert any("联网搜索" in line for line in back["explain"])
            await call(session, "save", path=str(tmp_path / "s.json"))
            await call(session, "simulate")
    asyncio.run(scenario())
    nodes = json.loads((tmp_path / "s.json").read_text())["nodes"]
    assert nodes["proposal"]["params"]["effort"] == "high"
    assert nodes["proposal"]["params"]["web_search"] == {"max_calls": 3}
    assert "web_search" not in nodes["plain"]["params"] and "effort" not in nodes["plain"]["params"]

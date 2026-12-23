"""U4/UR3: installed backend capabilities reach both public creation paths."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path

import pytest

from pulseloop.authoring.catalog import TOKEN_LIMIT, render, token_count
from pulseloop.authoring.compile import compile
from pulseloop.interfaces.mcp import PulseLoopMCP
from pulseloop.kernel.types import validate

pytestmark = pytest.mark.integration
DESIGN = Path(__file__).resolve().parents[1] / "contracts/examples/design_model_cli.json"
SUPPORTED = {"claude": "claude-haiku-5-5", "codex": "gpt-6-luna", "opencode": "opencode-go/hy4-flash-free"}
UNSUPPORTED = ("kimi", "commandcode", "dsh", "agy", "agy-cloud", "devin", "codex-cloud", "claude-cloud")


@pytest.fixture
def formal_catalog(cli, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "absent-dsh"))
    result = cli("catalog")
    assert result.code == 0, result.json
    return result.json["result"]


def test_ur3_cli_catalog_preserves_capabilities_and_budget(formal_catalog):
    """Protect both Boolean capability values, the design labels and all three directory budgets."""
    assert not validate("catalog", formal_catalog)
    backends = {entry["name"]: entry for entry in formal_catalog["installed"]["backends"]}
    assert {name: entry["no_tools_capable"] for name, entry in backends.items()} == {
        **dict.fromkeys(SUPPORTED, True), **dict.fromkeys(UNSUPPORTED, False)}
    assert {"opencode-go/hy4-flash-free", "opencode-go/deepseek-v4.1-flash"} <= set(backends["opencode"]["models"])
    assert "gpt-6-luna" in backends["codex"]["models"]
    text = render(formal_catalog, "design")
    assert {name for name in backends if any(line.startswith(name) and "无工具" in line
                                             for line in text.splitlines())} == SUPPORTED.keys()
    for part in ("design", "fill", "commands"):
        assert token_count(render(formal_catalog, part)) <= TOKEN_LIMIT

    old = deepcopy(formal_catalog)
    for entry in old["installed"]["backends"]:
        entry.pop("no_tools_capable")
    assert not validate("catalog", old)
    old["installed"]["backends"][0]["no_tools_capable"] = "true"
    assert validate("catalog", old)


@pytest.mark.parametrize("backend", [*SUPPORTED, *UNSUPPORTED])
def test_ur3_real_catalog_controls_cli_compile_and_mcp_design_check(formal_catalog, backend):
    """The same installed metadata authorizes three backends and rejects the other five (agy, devin added 2026-12)."""
    spec = json.loads(DESIGN.read_bytes())
    selection = {"backend": backend}
    if backend in SUPPORTED:
        selection["model"] = SUPPORTED[backend]
    spec["steps"][0]["with"] = selection
    direct = compile(spec, formal_catalog)
    mcp = asyncio.run(PulseLoopMCP().execute("design_check", {"draft": spec, "notes": []}))
    if backend in SUPPORTED:
        assert not direct.errors and mcp["ok"], (direct.errors, mcp["errors"])
        params = direct.loop["nodes"]["proposal"]["params"]
        assert params["backend"] == backend and params["model"] == SUPPORTED[backend]
    else:
        assert direct.loop is None and not mcp["ok"]
        expected = [{"at": "/steps/0/with/backend", "code": "EXECUTOR_FIELD", "fix": "",
                     "message": f"{backend} 不能当 model 步骤用：未声明支持无工具模式"}]
        assert direct.errors == mcp["errors"] == expected

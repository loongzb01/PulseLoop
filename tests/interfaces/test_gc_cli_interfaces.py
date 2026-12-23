"""GC 的 CLI 适配、命令清单和真实 dry-run/apply；不触碰用户 HOME。"""
import asyncio
import os
from pathlib import Path

import pytest

from pulseloop.interfaces import cli as C
from pulseloop.interfaces.mcp import PulseLoopMCP
from pulseloop.authoring.catalog import load_commands
from tests.services.services_helpers import repo  # noqa: F401
from tests.services.test_gc_services import make_run, snapshot

pytestmark = pytest.mark.integration


def test_gc_cli_real_dry_run_apply_and_json_shape(cli, repo, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    p = make_run(repo, "old", age=900)
    before = snapshot(tmp_path)
    result = cli("gc", "--repo", repo, "--keep", "0", env={"HOME": str(home)})
    assert result.code == 0, result.json
    assert snapshot(tmp_path) == before
    plan = result.json["result"]["items"]
    assert plan and all(set(i) == {"path", "kind", "reason", "size", "action"} for i in plan)
    assert "pulseloop.services.gc" in result.modules
    applied = cli("gc", "--repo", repo, "--keep", "0", "--apply", env={"HOME": str(home)})
    assert applied.code == 0, applied.json
    assert applied.json["result"]["items"][0]["action"] == "deleted"
    assert not (p / "nodes" / "r1").exists()
    assert (p / "events.jsonl").exists()


@pytest.mark.parametrize("args", [("--days", "-1"), ("--keep", "1.5"), ("--days", "nan"),
                                  ("--keep", "true"), ("--days",), ("--apply=maybe",)])
def test_gc_invalid_options_do_not_write(cli, tmp_path, args):
    before = snapshot(tmp_path)
    result = cli("gc", "--repo", tmp_path, *args, env={"HOME": str(tmp_path)})
    assert result.code == 1 and result.json["errors"][0]["code"] in {"BAD_ARGS", "BAD_VALUE", "MISSING_ARG"}
    assert snapshot(tmp_path) == before


def test_gc_help_is_ssot_run_group_and_not_exposed_to_mcp_or_catalog(monkeypatch, tmp_path, cli):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(C, "_installed", lambda: {})
    spec = next(c for c in C.all_commands() if c["name"] == "gc")
    assert spec["group"] == "run"
    assert "gc" not in {c["name"] for c in load_commands()}
    server = PulseLoopMCP()
    assert "gc" not in {t.name for t in asyncio.run(server.list_tools())}
    result = cli("gc", "--help", env={"HOME": str(tmp_path)})
    assert result.code == 0
    assert result.json["result"]["usage"] == "gc --repo 仓库 [--run-root 目录] [--days 30] [--keep 5] [--apply]"


def test_gc_false_apply_and_invalid_repo(cli, repo, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    p = make_run(repo, "old", age=900)
    result = cli("gc", "--repo", repo, "--keep=0", "--days=0", "--apply=false", env={"HOME": str(home)})
    assert result.code == 0 and result.json["result"]["apply"] is False
    assert (p / "nodes" / "r1").exists()
    bad = cli("gc", "--repo", home, env={"HOME": str(home)})
    assert bad.code == 1 and bad.json["errors"][0]["code"] == "BAD_REPO"

"""第五轮 creation-fix5（R 线）接口层回归：MCP 创建停止后的运行工具、工具清单、回答来源、tui 选项、安装自检。"""
import asyncio
import json
import sys
import time
import tomllib
from importlib.metadata import entry_points
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.interfaces import cli as CLI
from pulseloop.interfaces.mcp import AFTER_COMPILER_BUG, CLI_STRUCTURE, create_server
from pulseloop.services.progress import progress
from tests.interfaces.test_run_wait import call
from tests.services.services_helpers import ROOT, repo  # noqa: F401

MCP_TOOLS = {"catalog", "confirm_spec", "design_check", "design_schema", "executors", "explain", "fill", "init",
             "inspect", "readback", "recompile", "resume", "revise_spec", "run", "save", "simulate", "validate", "wait"}
STRUCTURE = {"add", "remove", "set", "var", "boundary", "iterate", "then", "branch", "retry", "fanout", "publish"}


def gate_loop(tmp_path):
    """work（程序，立刻写一句 summary）→ approve（人审 merge_review，ends=success）；不发布。"""
    code = "import json; print(json.dumps({'summary': 'ok'}))"
    loop = {"schema": "pulseloop.loop/2", "name": "stopped", "nodes": {
        "work": {"kind": "program", "timeout_seconds": 60, "params": {"argv": [sys.executable, "-c", code]}},
        "approve": {"kind": "gate", "params": {"mode": "human", "reason": "merge_review", "prompt": "放行吗"},
                    "ends": "success"}},
        "edges": [{"from": "work", "to": "approve"}]}
    path = tmp_path / "stopped.json"
    path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    return path


def test_r2_tools_list_is_exactly_the_eighteen():
    """R2：tools/list 正好十八个；十一个结构命令不在其中，服务说明与 create 提示词不再提它们。"""
    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            listed = {t.name for t in (await session.list_tools()).tools}
            assert listed == MCP_TOOLS
            assert CLI_STRUCTURE == STRUCTURE and not listed & STRUCTURE
            text = (await session.get_prompt("create", {"description": "x"})).messages[0].content.text
            for body in (server.instructions, text):
                for name in STRUCTURE - {"boundary", "publish"}:   # 这两个词也是设计稿字段名
                    assert f"{name}(" not in body and f" {name} " not in body, name
            # 结构命令在 CLI 仍是命令
            assert STRUCTURE <= {c["name"] for c in CLI.all_commands()}
    asyncio.run(check())


def test_r1_compiler_bug_only_stops_creation_tools():
    """R1：compiler_bug 只拦创建类工具（含 recompile）；运行与只读工具不报 COMPILER_BUG。"""
    assert AFTER_COMPILER_BUG == {"catalog", "validate", "explain", "design_schema",
                                  "run", "resume", "wait", "inspect", "executors"}

    async def check(tmp_path):
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            server.phase = "compiler_bug"
            missing = str(tmp_path / "nope")
            allowed = [("resume", {"run_dir": missing}), ("run", {"loop": str(tmp_path / "x.json"), "repo": "."}),
                       ("executors", {"action": "status"}), ("inspect", {"run_dir": missing}),
                       ("wait", {"run_dir": missing, "wait": 0}), ("catalog", {}), ("design_schema", {}),
                       ("explain", {}), ("validate", {})]
            for name, args in allowed:
                out = await call(session, name, **args)
                assert all(e["code"] != "COMPILER_BUG" for e in out["errors"]), (name, out)
            stopped = [("recompile", {"loop": str(tmp_path / "x.json")}), ("design_check", {"draft": {}}),
                       ("revise_spec", {"draft": {}}), ("confirm_spec", {"digest": "x"}),
                       ("fill", {"node": "a", "path": "b", "value": 1}), ("readback", {}), ("save", {}),
                       ("simulate", {}), ("init", {"name": "x"})]
            for name, args in stopped:
                out = await call(session, name, **args)
                assert out["errors"][0]["code"] == "COMPILER_BUG", (name, out)
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(check(Path(d)))


@pytest.mark.integration
def test_r1_r3_pause_answerable_after_compiler_bug_and_recorded_via_mcp(tmp_path, repo):
    """R1：创建会话进入 compiler_bug 后，已有运行的暂停仍可经 MCP resume 回答并跑完；
    R3：这条回答在日志里记 via=mcp。"""
    path = gate_loop(tmp_path)

    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            started = await asyncio.wait_for(call(session, "run", loop=str(path), repo=str(repo), run_id="r1"), 120)
            r = started["result"]
            assert started["ok"] and r["status"] == "paused", started
            server.phase = "compiler_bug"
            listed = await call(session, "inspect", run_dir=r["run_dir"])
            assert listed["ok"] and listed["result"]["status"] == "paused"
            done = await asyncio.wait_for(call(session, "resume", run_dir=r["run_dir"], action="approve",
                                               pause_seq=r["pause"]["seq"]), 120)
            assert done["ok"], done
            if done["result"]["status"] == "running":
                done = await asyncio.wait_for(call(session, "wait", run_dir=r["run_dir"], since_seq=done["result"]["seq"]), 120)
            assert done["result"]["status"] == "success", done
            return Path(r["run_dir"])
    run_dir = asyncio.run(check())
    deadline = time.monotonic() + 30
    while progress(run_dir)["status"] != "success" and time.monotonic() < deadline:
        time.sleep(0.2)
    events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines()]
    answers = [e["payload"] for e in events if e["type"] == "human_action"]
    assert answers and all(a["via"] == "mcp" for a in answers), answers


def test_r3_no_branch_on_via_value_in_src():
    """R3 前提：src 里没有谁按 via 的取值分支（via 是自由字符串，只进日志与人话）。"""
    import re
    hits = []
    for f in (ROOT / "src" / "pulseloop").rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        hits += [f"{f}:{m.group(0)}" for m in re.finditer(r"via[\"'\]]*\s*(==|!=|in\s*[\(\[{])", text)]
    assert hits == []


def test_r10_installed_entry_points_match_pyproject():
    """R10 自检：已安装的四组 entry point 名字集合与 pyproject.toml 的声明逐组相等（陈旧的 editable 安装会多出或缺少）。"""
    declared = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["entry-points"]
    for group in ("backends", "models", "providers", "channels"):
        want = set(declared.get(f"pulseloop.{group}", {}))
        have = {ep.name for ep in entry_points(group=f"pulseloop.{group}")
                if ep.value.startswith("pulseloop.runtime.")}
        assert have == want, (f"pulseloop.{group} 已安装 {sorted(have)}，pyproject 声明 {sorted(want)}："
                              "安装元数据过期，在主检出重装：uv pip install -e .")


def test_r10_no_hardcoded_skip_for_stale_entry_points():
    """R10：cli._installed 不再为旧安装元数据里的某个内置入口写死跳过。"""
    source = (ROOT / "src" / "pulseloop" / "interfaces" / "cli.py").read_text(encoding="utf-8")
    assert "feishu" not in source


def test_r4_explain_and_catalog_do_not_run_commands(monkeypatch):
    """R4：MCP 的 explain、catalog 不再先跑一遍 commands.run 再丢掉。"""
    from pulseloop.interfaces import mcp
    from tests.interfaces.test_mcp import build

    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            await build(session)
            calls = []
            real = mcp.K.run
            monkeypatch.setattr(mcp.K, "run", lambda loop, line: calls.append(line) or real(loop, line))
            assert (await call(session, "explain"))["ok"]
            assert (await call(session, "explain", id="review"))["ok"]
            assert (await call(session, "catalog"))["ok"]
            assert calls == []
    asyncio.run(check())


def test_r5_cli_step_summary_agrees_with_validate(cli):
    """R5：CLI 逐步搭时 add notify 用了本机没有的通道，summary.valid 与 validate 同为 false。"""
    assert cli("init", "x").json["ok"]
    added = cli("add", "notify", "n", "--message", "hi", "--channel", "nope", plugins=True).json
    checked = cli("validate", plugins=True).json
    assert added["ok"] and added["summary"]["valid"] is False
    assert not checked["ok"] and checked["summary"]["valid"] is False
    assert added["next"][0]["command"] == checked["errors"][0]["fix"] == 'set n.params.channel "stdout"'


def test_r8_loops_has_no_loop_summary(cli):
    """R8：loops 与 gc、executors 一样与 loop 无关，响应不带 summary；returns 里写了 design_problems。"""
    out = cli("loops").json
    assert out["ok"] and "summary" not in out and "design_problems" in out["result"]
    spec = next(c for c in CLI.all_commands() if c["name"] == "loops")
    assert "design_problems" in spec["returns"]
    on_violation = next(a for c in CLI.all_commands() if c["name"] == "boundary"
                        for a in c["args"] if a["name"] == "--on-violation")
    assert "judge" not in on_violation["help"]


@pytest.mark.parametrize("argv, message", [
    (["tui", "design", "--loop", "foo.json", "--repo", "."], "不认识选项 --repo"),
    (["tui", "run", "extra", "--loop", "foo.json", "--repo", "."], "多了参数 'extra'"),
    (["tui", "demo", "evals/fixtures/coding_loop", "--loop", "x"], "不认识选项 --loop"),
    (["tui", "run", "--loop", "foo.json", "--repo", ".", "--speed", "3"], "不认识选项 --speed"),
])
def test_r11_tui_rejects_options_of_other_modes(cli, argv, message):
    """R11：tui 子命令与 tui/__main__.parse 同口径，不属于该模式的选项与多余位置参数报 BAD_ARGS，不进界面。"""
    out = cli(*argv)
    assert out.code == 1 and out.json["errors"][0]["code"] == "BAD_ARGS", out.json
    assert message in out.json["errors"][0]["message"]
    assert "pulseloop.services.run" not in out.modules   # 只校验参数：tui/__main__ 不再在模块顶层加载运行服务


def test_r13_readme_points_to_runtime_shelf_and_lists_commandcode():
    """R13：执行者货架表在 docs/architecture/layers/runtime.md；后端清单含 commandcode；q 与 Ctrl+Q 照实写。"""
    readme = (ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
    assert "](docs/architecture/layers/runtime.md)" in readme and "执行者货架" in (
        ROOT / "docs" / "architecture" / "layers" / "runtime.md").read_text(encoding="utf-8")
    assert "commandcode" in readme and "src/pulseloop/runtime/AGENTS.md" not in readme
    assert "`q` 回入口，Ctrl+Q 退出" not in readme and "入口画面里 Ctrl+Q 退出" in readme

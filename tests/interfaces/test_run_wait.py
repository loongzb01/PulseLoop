"""harness 里的 run：跑到下一个停点才返回，带 progress 的 lines。
MCP 用真 stdio 客户端走 run → 暂停 → resume → 结束；wait 超时返回 running 再接着等；CLI --wait 同语义。"""
import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.interfaces.mcp import create_server
from pulseloop.kernel import types
from pulseloop.services import detach
from tests.services.services_helpers import ROOT, coding_loop, fake_dsh, hold_until_released, release, repo  # noqa: F401

pytestmark = pytest.mark.integration
GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop" / "real_run"
# stdio 服务子进程：按 pyproject 注册插件（不要求先安装项目），再进 `pulseloop mcp`
BOOT = """
import os, sys, tomllib
from importlib.metadata import EntryPoint
import pulseloop.runtime.support as S
cfg = tomllib.loads(open(os.environ["PL_PYPROJECT"], "rb").read().decode())["project"]["entry-points"]
def fake(*, group, name=None):
    found = cfg.get(group, {})
    return [EntryPoint(name=n, value=v, group=group) for n, v in found.items() if name in (None, n)]
S.entry_points = fake
from pulseloop.interfaces import cli
sys.exit(cli.main(["mcp"]))
"""
RELAY = "不得替人回答审批"


async def call(session, tool_name, **args):
    result = await session.call_tool(tool_name, args)
    assert not result.isError, result
    response = json.loads(result.content[0].text)
    assert types.validate("response", response) == [], response
    return response


def merge_loop(tmp_path):
    """coding_loop 去掉 judge：engineer（假 dsh）→ tests（仓库里总是 pass 的脚本）→ approve（merge_review）→ 发布 main。"""
    loop, values = coding_loop()
    del loop["nodes"]["review"]
    loop["edges"] = [e for e in loop["edges"] if "review" not in (e["from"], e["to"])]
    loop["edges"].append({"from": "tests", "to": "approve", "when": {"field": "status", "in": ["pass", "warn"]}})
    path = tmp_path / "merge.json"
    path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    return path, values


def slow_loop(tmp_path, seconds=4, gate=None):
    """slow 节点默认睡 seconds 秒；给 gate（放行文件路径）时改成等放行文件出现才继续（W3）。"""
    argv = ["python3", "-c", f"import json, time; time.sleep({seconds}); print(json.dumps({{'summary': '睡醒了'}}))"]
    if gate:
        argv = ["python3", "-c", hold_until_released() + "import json; print(json.dumps({'summary': '睡醒了'}))", str(gate)]
    loop = {"schema": "pulseloop.loop/2", "name": "slow", "nodes": {
        "slow": {"kind": "program", "timeout_seconds": 60, "params": {"argv": argv}},
        "approve": {"kind": "gate", "params": {"mode": "human", "reason": "merge_review", "prompt": "放行吗"},
                    "ends": "success"}},
        "edges": [{"from": "slow", "to": "approve"}]}
    path = tmp_path / (f"slow{seconds}.json" if not gate else "slow-held.json")
    path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    return path


def event_seqs(lines):
    return [int(line[1:line.index("]")]) for line in lines if line.startswith("[")]


def test_stdio_run_pauses_at_merge_review_then_resume_to_end(tmp_path, repo, fake_dsh):
    path, values = merge_loop(tmp_path)
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PL_PYPROJECT": str(ROOT / "pyproject.toml"),
           "PULSELOOP_DSH": str(fake_dsh)}
    params = StdioServerParameters(command=sys.executable, args=["-c", BOOT], env=env, cwd=str(tmp_path))

    async def check():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = {t.name: t for t in (await session.list_tools()).tools}
                assert RELAY in tools["run"].description and RELAY in tools["resume"].description
                assert RELAY in tools["wait"].description
                assert set(tools["wait"].inputSchema["properties"]) == {"run_dir", "since_seq", "wait"}
                started = await asyncio.wait_for(call(session, "run", loop=str(path), repo=str(repo), run_id="s1",
                                                      var=[f"task={values['task']}"]), 120)
                r = started["result"]
                assert started["ok"] and r["status"] == "paused" and r["pause"]["reason"] == "merge_review", started
                assert r["seq"] == r["pause"]["seq"]
                lines = r["lines"]
                assert lines[:2] == ["[1] 开始运行 coding_loop", "[2] 第 1 轮开始，支线 main"]
                assert any("engineer 第 1 次尝试完成：改了 1 个文件（src/feature.py）" in x for x in lines)
                assert any("tests 第 1 次尝试完成：status=pass，0 条 findings" in x for x in lines)
                assert f"暂停（合并审阅，第 {r['seq']} 号，节点 approve）：合并到 main 吗" in lines
                assert lines[-3:] == ["    y 批准（action=approve）", "    n 驳回（action=reject）", "    s 停止运行（action=stop）"]
                assert any(n["command"].startswith("resume ") and "--action approve" in n["command"] for n in started["next"])
                done = await asyncio.wait_for(call(session, "resume", run_dir=r["run_dir"], action="approve",
                                                   pause_seq=r["seq"]), 120)
                d = done["result"]
                assert done["ok"] and d["status"] == "success" and d["stop_reason"] == "rounds"
                # 回答先由服务写进日志，再起独立运行器接着跑（运行器按"答了一半"从日志补齐）
                assert d["lines"][0].startswith(f"[{r['seq'] + 1}] ") and d["lines"][0].endswith("选择批准")
                assert d["lines"][1] == f"[{r['seq'] + 2}] 从第 {r['seq'] + 1} 号事件之后恢复运行 coding_loop"
                assert min(event_seqs(d["lines"])) > r["seq"]
                assert any("已发布到 main" in x for x in d["lines"])
                assert d["lines"][-1] == "状态：已结束（成功，轮次用完：1 轮里接纳 1 轮、发布 1 次）"
                inspected = await call(session, "inspect", run_dir=r["run_dir"])
                assert inspected["result"]["status"] == "success"
                assert inspected["result"]["lines"][0] == "[1] 开始运行 coding_loop"
                assert inspected["result"]["seq"] == d["seq"]
    asyncio.run(check())
    assert (repo / "src" / "feature.py").exists()


def test_wait_timeout_returns_running_then_wait_tool_reaches_pause(tmp_path, repo):
    gate = tmp_path / "release"
    path = slow_loop(tmp_path, gate=gate)

    async def check():
        server = create_server()
        assert RELAY in server.instructions and "wait(run_dir, since_seq=seq)" in server.instructions
        async with create_connected_server_and_client_session(server) as session:
            started = await call(session, "run", loop=str(path), repo=str(repo), run_id="w1", wait=1.5)
            r = started["result"]
            assert started["ok"] and r["status"] == "running" and r["pause"] is None and r["seq"] > 0
            assert "slow 仍在运行（第 1 次尝试）" in r["lines"]
            assert r["lines"][-1] == "状态：运行中，第 1 轮，支线 main"
            assert started["next"][0]["command"] == f"wait {r['run_dir']} --since-seq {r['seq']}"
            assert server.runners[r["run_dir"]].proc.poll() is None   # 返回不等于取消：独立运行器照跑
            assert detach.alive(r["run_dir"])
            short = await call(session, "wait", run_dir=r["run_dir"], since_seq=r["seq"], wait=0.1)
            assert short["result"]["status"] == "running"
            release(gate)   # 窗口超时、独立运行器仍在跑、短窗口再 wait 仍是 running——观察完了，放行让 slow 跑完
            waited = await call(session, "wait", run_dir=r["run_dir"], since_seq=r["seq"], wait=60)
            w = waited["result"]
            assert w["status"] == "paused" and w["pause"]["reason"] == "merge_review"
            assert min(event_seqs(w["lines"])) > r["seq"]
            assert any("slow 第 1 次尝试完成" in x for x in w["lines"])
            assert f"暂停（合并审阅，第 {w['seq']} 号，节点 approve）：放行吗" in w["lines"]
            # 已停在暂停上：再 wait 立刻返回，since_seq 之后没有新事件，只剩末尾的状态与暂停段
            again = await asyncio.wait_for(call(session, "wait", run_dir=r["run_dir"], since_seq=w["seq"]), 5)
            assert event_seqs(again["result"]["lines"]) == [] and again["result"]["status"] == "paused"
            done = await call(session, "resume", run_dir=r["run_dir"], action="approve", pause_seq=w["seq"])
            assert done["result"]["status"] == "success"
            assert done["result"]["lines"][-1] == "状态：已结束（成功，轮次用完：1 轮里接纳 1 轮）"   # 没配 publish 不写发布次数
            # 没有后台任务的运行目录：wait 不等，直接按日志回答
            plain = tmp_path / "golden"
            shutil.copytree(GOLDEN, plain)
            p = await asyncio.wait_for(call(session, "wait", run_dir=str(plain), since_seq=40), 5)
            assert p["result"]["status"] == "success" and event_seqs(p["result"]["lines"]) == [41, 42, 43, 44, 45]
            missing = await call(session, "wait", run_dir=str(tmp_path / "nope"))
            assert missing["errors"][0]["code"] == "RUN_DIR_MISSING"
            bad = await call(session, "run", loop=str(path), repo=str(repo), wait="soon")
            assert bad["errors"][0]["code"] == "BAD_ARGS"
            negative = await call(session, "wait", run_dir=str(plain), wait=-1)
            assert negative["errors"][0]["code"] == "BAD_ARGS"
    asyncio.run(check())


def test_cli_wait_prints_lines_and_returns_them(tmp_path, repo, cli):
    path = slow_loop(tmp_path, seconds=0)
    root = tmp_path / "runs"
    first = cli("run", "--loop", path, "--repo", repo, "--run-root", root, "--run-id", "c1", "--wait", plugins=True)
    assert first.code == 0, first.json
    r = first.json["result"]
    assert r["status"] == "paused" and r["seq"] == r["pause"]["seq"]
    events = [json.loads(line) for line in (Path(r["run_dir"]) / "events.jsonl").read_text().splitlines()]
    assert event_seqs(first.stderr) == [e["seq"] for e in events if e["type"] != "node_progress"]
    assert "[3] slow 开始第 1 次尝试" in first.stderr
    assert not any(line.startswith("[3] ") for line in r["lines"])
    assert all("运行中 5 分钟" not in line for line in r["lines"])
    assert first.stderr[-6:] == r["lines"][-6:]   # 停点只补用量、状态和暂停选项，不重打整段事件
    assert sum(x == "[1] 开始运行 slow" for x in first.stderr) == 1
    resumed = cli("resume", r["run_dir"], "--action", "approve", "--pause-seq", r["seq"], "--wait", plugins=True)
    assert resumed.code == 0, resumed.json
    d = resumed.json["result"]
    assert d["status"] == "success" and d["lines"][0] == f"[{r['seq'] + 1}] 从第 {r['seq']} 号事件之后恢复运行 slow"
    final_events = [json.loads(line) for line in (Path(r["run_dir"]) / "events.jsonl").read_text().splitlines()]
    assert event_seqs(resumed.stderr) == [e["seq"] for e in final_events if e["seq"] > r["seq"] and e["type"] != "node_progress"]
    assert resumed.stderr[-2:] == d["lines"][-2:]
    inspected = cli("inspect", r["run_dir"])
    assert inspected.json["result"]["lines"][0] == "[1] 开始运行 slow" and inspected.json["result"]["seq"] == d["seq"]
    # 不带 --wait：行为不变，逐条 `[seq] because`，result 没有 lines
    plain = cli("run", "--loop", path, "--repo", repo, "--run-root", root, "--run-id", "c2", plugins=True)
    assert plain.code == 0 and "lines" not in plain.json["result"]
    assert "[1] 开始运行 slow" in plain.stderr and "暂停：放行吗" in plain.stderr
    # --wait 是开关：把运行目录吃成它的值时，缺必填运行目录，按原有规则报 MISSING_ARG
    eaten = cli("resume", "--wait", r["run_dir"])
    assert eaten.code == 1 and eaten.json["errors"][0]["code"] == "MISSING_ARG"

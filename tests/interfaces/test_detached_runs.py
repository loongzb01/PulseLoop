"""运行独立于会话（long-runs）：run/resume 起独立运行器（services.detach，setsid），日志与 runner.log 在 run_dir。

- MCP 客户端起跑后关掉连接（stdio 客户端会 killpg 服务的进程组），运行照跑到暂停；重连后 wait 拿到暂停，resume 后跑完发布。
- 运行器被杀：日志停在运行中，wait/inspect 的 next 给 resume，resume 接着跑。
- 有运行器在跑时 resume 当场 RUN_DIR_LOCKED，不再起第二个。
- CLI run --detach 初始化完就返回 run_dir 与 pid，不等跑完；--wait 与 --detach 互斥；起跑即失败当场报错、不留目录。
"""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.interfaces.mcp import create_server
from pulseloop.services import detach
from pulseloop.services.progress import progress
from tests.interfaces.test_run_wait import BOOT, call, event_seqs
from tests.services.services_helpers import ROOT, hold_until_released, release, repo  # noqa: F401

pytestmark = pytest.mark.integration


def publish_loop(tmp_path, seconds=3, gate=None):
    """work（程序，写 out.txt）→ approve（merge_review）→ 发布 main。work 默认先睡 seconds 秒；
    给 gate（放行文件路径）时改成等放行文件出现才继续（W3：测试观察完"还在跑"再 release）。"""
    body = "import json, pathlib; pathlib.Path('out.txt').write_text('done'); print(json.dumps({'summary': '写好了'}))"
    argv = [sys.executable, "-c", hold_until_released() + body, str(gate)] if gate else \
        [sys.executable, "-c", "import time; time.sleep(%d)\n" % seconds + body]
    loop = {"schema": "pulseloop.loop/2", "name": "detached", "nodes": {
        "work": {"kind": "program", "timeout_seconds": 60, "params": {"argv": argv}},
        "approve": {"kind": "gate", "params": {"mode": "human", "reason": "merge_review", "prompt": "发布吗"},
                    "ends": "success"}},
        "edges": [{"from": "work", "to": "approve"}], "publish": {"to": "main"}}
    path = tmp_path / (f"detached{seconds}.json" if not gate else "detached-held.json")
    path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    return path


def stdio_params(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PL_PYPROJECT": str(ROOT / "pyproject.toml")}
    return StdioServerParameters(command=sys.executable, args=["-c", BOOT], env=env, cwd=str(tmp_path))


def wait_until(predicate, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return False


def test_closing_mcp_connection_does_not_stop_the_run(tmp_path, repo):
    gate = tmp_path / "release"
    path = publish_loop(tmp_path, gate=gate)
    params = stdio_params(tmp_path)

    async def first():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = {t.name: t for t in (await session.list_tools()).tools}
                assert "detach" not in tools["run"].inputSchema["properties"]   # MCP 的 run 总是独立运行器
                assert "detach" not in tools["resume"].inputSchema["properties"]
                started = await call(session, "run", loop=str(path), repo=str(repo), run_id="d1", wait=0)
                r = started["result"]
                assert started["ok"] and r["status"] == "running", started
                assert started["next"][0]["command"].startswith(f"wait {r['run_dir']}")
                return r
    r = asyncio.run(first())
    run_dir = Path(r["run_dir"])
    # 连接关了、服务进程组被杀了，运行器在自己的会话里照跑
    assert detach.alive(run_dir)
    release(gate)   # 连接已关、运行器仍活着——观察完了，放行让 work 跑完
    assert wait_until(lambda: progress(run_dir)["status"] == "paused")

    async def second():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                waited = await call(session, "wait", run_dir=str(run_dir), since_seq=r["seq"], wait=30)
                w = waited["result"]
                assert w["status"] == "paused" and w["pause"]["reason"] == "merge_review", waited
                assert any("work 第 1 次尝试完成" in x for x in w["lines"])
                assert min(event_seqs(w["lines"])) > r["seq"]
                done = await call(session, "resume", run_dir=str(run_dir), action="approve", pause_seq=w["seq"])
                d = done["result"]
                assert done["ok"] and d["status"] == "success", done
                assert any("已发布到 main" in x for x in d["lines"])
                assert d["lines"][-1] == "状态：已结束（成功，轮次用完：1 轮里接纳 1 轮、发布 1 次）"
    asyncio.run(second())
    assert subprocess.run(["git", "show", "main:out.txt"], cwd=repo, capture_output=True, text=True).stdout == "done"
    log = (run_dir / detach.RUNNER_LOG).read_text()
    assert log.count(detach.OUTCOME) == 2 and "== " in log   # 两次起跑（run、resume）各一行结果
    assert wait_until(lambda: not detach.alive(run_dir), 10)
    assert not (run_dir / "workspace").exists()   # 定局后照常清理


def test_killed_runner_is_resumed_from_log(tmp_path, repo):
    gate = tmp_path / "release"
    path = publish_loop(tmp_path, gate=gate)

    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            started = await call(session, "run", loop=str(path), repo=str(repo), run_id="k1", wait=0)
            run_dir = started["result"]["run_dir"]
            sp = server.runners[run_dir]
            again = await call(session, "resume", run_dir=run_dir)
            assert not again["ok"] and again["errors"][0]["code"] == "RUN_DIR_LOCKED"   # 不起第二个
            assert again["errors"][0]["fix"].startswith("wait ")
            rerun = await call(session, "run", loop=str(path), repo=str(repo), run_id="k1", wait=0)
            assert rerun["errors"][0]["code"] == "RUN_DIR_LOCKED"
            assert wait_until(lambda: "node_started" in (Path(run_dir) / "events.jsonl").read_text(), 30)
            os.killpg(sp.pid, signal.SIGKILL)   # 运行器连同它的节点进程一起没了（机器重启、被 kill）
            sp.proc.wait()
            seen = await call(session, "wait", run_dir=run_dir, wait=5)
            assert seen["result"]["status"] == "running"
            assert seen["next"][0]["command"] == f"resume {run_dir}"   # 没人在跑：给 resume，不给 wait
            resumed = await call(session, "resume", run_dir=run_dir, wait=0)
            assert resumed["ok"] and resumed["result"]["status"] == "running"
            release(gate)   # 被杀的第 1 次尝试一直没放行；第 2 次尝试（已起跑、返回了 running）此刻放行
            paused = await call(session, "wait", run_dir=run_dir, wait=90)
            assert paused["result"]["status"] == "paused", paused
            assert any("work 第 2 次尝试完成" in x for x in paused["result"]["lines"]), paused   # 被杀的尝试记中断，重跑
            done = await call(session, "resume", run_dir=run_dir, action="stop", pause_seq=paused["result"]["seq"])
            assert done["result"]["status"] in ("stopped", "failure"), done
    asyncio.run(check())


def test_bad_answer_is_rejected_before_any_runner_and_note_keeps_pause(tmp_path, repo, monkeypatch):
    path = publish_loop(tmp_path, seconds=0)

    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            r = (await call(session, "run", loop=str(path), repo=str(repo), run_id="b1"))["result"]
            assert r["status"] == "paused"
            assert r["run_dir"] not in server.runners  # 首次运行已到暂停、子进程已退出并回收
            from pulseloop.services import detach

            def unexpected_spawn(*args, **kwargs):
                pytest.fail("拒绝非法回答、留言与只读暂停不得起运行器")

            with monkeypatch.context() as guard:
                guard.setattr(detach, "spawn", unexpected_spawn)
                for kw, code in (({"action": "bogus"}, "BAD_ANSWER"), ({"action": "approve", "pause_seq": r["seq"] + 9}, "STALE_ANSWER")):
                    out = await call(session, "resume", run_dir=r["run_dir"], **kw)
                    assert out["errors"][0]["code"] == code
                note = await call(session, "resume", run_dir=r["run_dir"], note="先等等")
                assert note["result"]["status"] == "paused" and any("先等等" in x for x in note["result"]["lines"])
                plain = await call(session, "resume", run_dir=r["run_dir"])   # 停在没人回答的暂停上：原样返回
                assert plain["result"]["status"] == "paused"
                assert r["run_dir"] not in server.runners   # 以上都没有起运行器
            done = await call(session, "resume", run_dir=r["run_dir"], action="approve", pause_seq=r["seq"])
            assert done["result"]["status"] == "success", done
            finished = await call(session, "resume", run_dir=r["run_dir"], action="approve")
            assert finished["errors"][0]["code"] == "RUN_FINISHED"   # 已定局再带回答：报错不静默丢（C18）
            assert (await call(session, "resume", run_dir=r["run_dir"]))["result"]["status"] == "success"   # 不带回答：原样返回
            # 同一 run_id 再 run：旧日志的停点不算，按运行器的 services 原码当场拒绝
            rerun = await call(session, "run", loop=str(path), repo=str(repo), run_id="b1", wait=0)
            assert not rerun["ok"] and rerun["errors"][0]["code"] == "RUN_DIR_EXISTS", rerun
    asyncio.run(check())


def test_cli_run_detach_returns_run_dir_and_keeps_running(tmp_path, repo, cli):
    gate = tmp_path / "release"
    path = publish_loop(tmp_path, gate=gate)
    root = tmp_path / "root"
    began = time.monotonic()
    out = cli("run", "--loop", path, "--repo", repo, "--run-root", root, "--run-id", "x1", "--detach", plugins=True)
    assert out.code == 0, out.json
    r = out.json["result"]
    assert time.monotonic() - began < 30 and r["status"] == "running" and r["pid"] > 0
    run_dir = Path(r["run_dir"])
    assert run_dir == (root / "runs" / "detached" / "x1").resolve() and r["log"] == str(run_dir / "runner.log")
    assert out.json["next"][0]["command"] == f"inspect {run_dir}"
    assert any("独立运行器" in x for x in out.stderr)
    release(gate)   # 返回时运行器还在跑、日志与 pid 都对——观察完了，放行让 work 跑完
    assert wait_until(lambda: cli("inspect", run_dir).json["result"]["status"] == "paused", 60)
    seq = cli("inspect", run_dir).json["result"]["pause"]["seq"]
    done = cli("resume", run_dir, "--action", "approve", "--pause-seq", seq, plugins=True)
    assert done.json["result"]["status"] == "success", done.json
    again = cli("run", "--loop", path, "--repo", repo, "--run-root", root, "--run-id", "x1", "--detach", plugins=True)
    assert again.code == 1 and again.json["errors"][0]["code"] == "RUN_DIR_EXISTS", again.json
    both = cli("run", "--loop", path, "--repo", repo, "--run-root", root, "--detach", "--wait")
    assert both.code == 1 and both.json["errors"][0]["code"] == "BAD_ARGS"
    plain = tmp_path / "plain"
    plain.mkdir()
    bad = cli("run", "--loop", path, "--repo", plain, "--detach", plugins=True)
    assert bad.code == 1 and bad.json["errors"][0]["code"] == "BAD_REPO"
    assert list(plain.iterdir()) == []   # 为放 runner.log 建的 .pulseloop 删回去了


def test_cli_resume_detach_answers_then_returns_while_running(tmp_path, repo, cli):
    """resume --detach 是开关：回答先写进日志，再起独立运行器接着跑，不等跑完就返回 run_dir 与 pid。"""
    gate = tmp_path / "release"
    code = hold_until_released() + ("import json, pathlib; pathlib.Path('out.txt').write_text('done');"
                                    " print(json.dumps({'summary': '写好了'}))")
    loop = {"schema": "pulseloop.loop/2", "name": "later", "nodes": {
        "ask": {"kind": "gate", "params": {"mode": "human", "reason": "merge_review", "prompt": "开工吗"}},
        "work": {"kind": "program", "timeout_seconds": 60, "params": {"argv": [sys.executable, "-c", code, str(gate)]},
                 "ends": "success"}},
        "edges": [{"from": "ask", "to": "work"}]}
    path = tmp_path / "later.json"
    path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    root = tmp_path / "root"
    first = cli("run", "--loop", path, "--repo", repo, "--run-root", root, "--run-id", "y1", plugins=True)
    assert first.json["result"]["status"] == "paused", first.json
    run_dir, seq = Path(first.json["result"]["run_dir"]), first.json["result"]["pause"]["seq"]
    both = cli("resume", run_dir, "--action", "approve", "--pause-seq", seq, "--detach", "--wait")
    assert both.code == 1 and both.json["errors"][0]["code"] == "BAD_ARGS"
    began = time.monotonic()
    out = cli("resume", run_dir, "--action", "approve", "--pause-seq", seq, "--detach", plugins=True)
    assert out.code == 0, out.json
    r = out.json["result"]
    assert time.monotonic() - began < 30 and r["status"] == "running" and r["pid"] > 0
    assert r["run_dir"] == str(run_dir.resolve()) and r["log"] == str(run_dir.resolve() / "runner.log")
    assert out.json["next"][0]["command"] == f"inspect {run_dir.resolve()}"
    assert any("独立运行器" in x for x in out.stderr)
    release(gate)   # 回答已写进日志、运行器接着在跑——观察完了，放行让 work 跑完
    assert wait_until(lambda: cli("inspect", run_dir).json["result"]["status"] == "success", 60)
    assert wait_until(lambda: not detach.alive(run_dir), 10)
    done = cli("resume", run_dir, "--detach", plugins=True)   # 已定局：原样返回终态，不起运行器
    assert done.code == 0 and done.json["result"]["status"] == "success", done.json
    assert (run_dir / "runner.log").read_text().count(detach.OUTCOME) == 1


def test_alive_is_a_probe_not_a_lock(tmp_path):
    """探测只取共享锁试一下：不挡运行器拿独占锁，也不留下持有。"""
    import fcntl
    run_dir = tmp_path / "r"
    run_dir.mkdir()
    assert not detach.alive(run_dir)
    fd = os.open(run_dir / detach.RUNNER_LOCK, os.O_RDWR | os.O_CREAT)
    try:
        assert not detach.alive(run_dir)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)   # 探测过后仍能拿独占锁
        assert detach.alive(run_dir)
    finally:
        os.close(fd)
    assert not detach.alive(run_dir)

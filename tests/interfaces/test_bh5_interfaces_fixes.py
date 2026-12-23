"""离线回归测试：interfaces bh5 缺陷修复（MCP 并发锁与 null 跳过、CLI detach 判死与前置裸开关、commands 超大整数）。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from pulseloop.interfaces import cli, commands as K, creation, mcp
from pulseloop.services import detach
from pulseloop.services.common import digest
from tests.authoring.test_compile import spec, step

pytestmark = pytest.mark.fast_contract


# ---- [P1-2] MCP 会话级 asyncio.Lock 与 readback 摘要快照校验 ----

def _prepare_validated_server(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    srv = mcp.create_server()
    draft = spec(step("work", "agent"))

    async def setup():
        checked = await srv.execute("design_check", {"draft": draft, "notes": []})
        assert checked["ok"], checked
        confirmed = await srv.execute("confirm_spec", {"digest": checked["result"]["digest"]})
        assert confirmed["ok"], confirmed
        for h in confirmed["result"]["holes"]:
            filled = await srv.execute("fill", {"node": h["node"], "path": h["path"], "value": "完成任务"})
            assert filled["ok"], filled
        validated = await srv.execute("validate", {})
        assert validated["ok"], validated

    asyncio.run(setup())
    return srv


def test_mcp_session_lock_serializes_readback_and_fill(tmp_path, monkeypatch):
    """并发调用 readback 与 fill 时，会话锁保证串行执行，fill 会清空 readback_digest 防止绕过 save 门禁。"""
    srv = _prepare_validated_server(tmp_path, monkeypatch)
    real_readback = creation.readback
    entered = asyncio.Event()
    release = asyncio.Event()
    order = []

    async def slow_readback(*args, **kwargs):
        order.append("readback_start")
        entered.set()
        await release.wait()
        out = await real_readback(*args, **kwargs)
        order.append("readback_end")
        return out

    monkeypatch.setattr(creation, "readback", slow_readback)

    async def scenario():
        t_read = asyncio.create_task(srv.execute("readback", {}))
        await entered.wait()
        t_fill = asyncio.create_task(srv.execute("fill", {"node": "work", "path": "params.task", "value": "改后的任务"}))
        await asyncio.sleep(0.05)
        assert not t_fill.done()  # 被会话级 asyncio.Lock 串行阻塞
        release.set()
        r_read, r_fill = await asyncio.gather(t_read, t_fill)
        assert r_read["ok"] and r_fill["ok"]
        assert order == ["readback_start", "readback_end"]
        assert srv.readback_digest is None
        saved = await srv.execute("save", {"path": str(tmp_path / "out.json")})
        assert not saved["ok"] and saved["errors"][0]["code"] == "PHASE"

    asyncio.run(scenario())


def test_mcp_readback_checks_digest_and_phase_snapshot_after_await(tmp_path, monkeypatch):
    """即使 await 期间绕过锁篡改了 self.loop 或 self.phase，readback 恢复后也会拒绝写入 readback_digest。"""
    srv = _prepare_validated_server(tmp_path, monkeypatch)
    real_readback = creation.readback

    async def mutate_loop(*args, **kwargs):
        out = await real_readback(*args, **kwargs)
        srv.loop["nodes"]["work"]["params"]["task"] = "并发改写"
        return out

    monkeypatch.setattr(creation, "readback", mutate_loop)
    res = asyncio.run(srv.execute("readback", {}))
    assert not res["ok"] and res["errors"][0]["code"] == "PHASE"
    assert srv.readback_digest is None

    # 同样校验 phase 变更
    srv2 = _prepare_validated_server(tmp_path, monkeypatch)

    async def mutate_phase(*args, **kwargs):
        out = await real_readback(*args, **kwargs)
        srv2.phase = "design"
        return out

    monkeypatch.setattr(creation, "readback", mutate_phase)
    res2 = asyncio.run(srv2.execute("readback", {}))
    assert not res2["ok"] and res2["errors"][0]["code"] == "PHASE"
    assert srv2.readback_digest is None


# ---- [P1-4] MCP command_line() 跳过非必填 None 选项 ----

def test_mcp_command_line_skips_optional_none_options():
    """非必填选项值为 None 时必须跳过，避免序列化为 --run-root=null / --note=null；必填 null 与 false/0 照常保留。"""
    specs = {c["name"]: c for c in cli.all_commands()}

    run_line = mcp.command_line(specs["run"], {
        "loop": "my.json", "repo": ".", "run_root": None, "run_id": None, "max_parallel": None, "wait": False,
    })
    assert "null" not in run_line
    assert "--run-root" not in run_line and "--run-id" not in run_line and "--max-parallel" not in run_line
    assert "--wait=false" in run_line

    resume_line = mcp.command_line(specs["resume"], {
        "run_dir": "/tmp/r1", "action": "approve", "pause_seq": 5,
        "note": None, "by": None, "select": None, "restart_from": None,
    })
    assert "null" not in resume_line
    assert "--note" not in resume_line and "--by" not in resume_line

    # set 的必填位置参数 "值" 为 None 时仍保留 null（删除键语义）
    set_line = mcp.command_line(specs["set"], {"target": "a", "path": "retry.mode", "value": None})
    assert set_line == "set a retry.mode null"


# ---- [P1-3] CLI _detach_run 与 _detach_resume ----

def test_detach_run_ignores_stale_progress_and_checks_sp_exited(tmp_path, monkeypatch):
    """_detach_run 复用 run_id 时仅接受 seq > after 的新进度，并用 got['exited'] or sp.exited() 判死。"""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    loop_path = tmp_path / "loop.json"
    loop = {"schema": "pulseloop.loop/2", "name": "demo",
            "nodes": {"a": {"kind": "program", "timeout_seconds": 30, "params": {"argv": ["true"]}}}, "edges": []}
    loop_path.write_text(json.dumps(loop), encoding="utf-8")
    run_dir = tmp_path / "root" / "runs" / "demo" / "r1"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_text("", encoding="utf-8")

    # 1. 旧日志 seq=5，运行器在 until_stop 之后才退出（got["exited"]=False, sp.exited()=True），无新事件 -> 报 EXCEPTION
    class DeadAfter:
        pid = 1001
        created = ()
        claim = None
        proc = None

        def exited(self):
            return True

    monkeypatch.setattr(detach, "alive", lambda _: False)
    monkeypatch.setattr(detach, "has_events", lambda _: True)
    monkeypatch.setattr("pulseloop.services.progress.progress",
                        lambda *a, **k: {"status": "finished", "seq": 5, "lines": ["old"], "pause": None})
    monkeypatch.setattr(detach, "spawn", lambda *a, **k: DeadAfter())

    async def fake_until_stop(*a, **k):
        return {"outcome": None, "exited": False, "progress": None}

    async def fake_claimed(sp, timeout=0):
        return detach.Claim("exited", None)

    monkeypatch.setattr(detach, "until_stop", fake_until_stop)
    monkeypatch.setattr(detach, "claimed", fake_claimed)
    monkeypatch.setattr(detach, "discard_if_unused", lambda sp: None)
    monkeypatch.setattr(detach, "last_line", lambda sp: "boom")

    with pytest.raises(cli.CliError) as exc:
        cli._detach_run(loop_path, loop, {"repo": str(repo_dir), "run_root": str(tmp_path / "root"), "run_id": "r1"}, {}, None)
    assert exc.value.error["code"] == "EXCEPTION"

    # 2. 运行器仍活着且未写出 seq > after 的新事件 -> 返回 starting/seq=0，不拿旧日志充数
    class StillStarting(DeadAfter):
        def exited(self):
            return False

    monkeypatch.setattr(detach, "spawn", lambda *a, **k: StillStarting())

    async def fake_unclaimed(sp, timeout=0):
        return detach.Claim("unclaimed", None)

    monkeypatch.setattr(detach, "claimed", fake_unclaimed)
    out = cli._detach_run(loop_path, loop, {"repo": str(repo_dir), "run_root": str(tmp_path / "root"), "run_id": "r1"}, {}, None)
    assert out["ok"] and out["result"]["status"] == "starting" and out["result"]["seq"] == 0


def test_detach_resume_checks_sp_exited(tmp_path, monkeypatch):
    """_detach_resume 在 got['exited']=False 但 sp.exited()=True 且无新事件无结果行时判死报 EXCEPTION。"""
    run_dir = tmp_path / "r1"
    run_dir.mkdir()

    class DeadAfter:
        pid = 2002

        def exited(self):
            return True

    async def fake_record_answer(*a, **k):
        return None, None

    async def fake_until_stop(*a, **k):
        return {"outcome": None, "exited": False, "progress": None}

    async def fake_claimed(sp, timeout=0):
        return detach.Claim("exited", None)

    monkeypatch.setattr(detach, "alive", lambda _: False)
    monkeypatch.setattr("pulseloop.services.resume.record_answer", fake_record_answer)
    monkeypatch.setattr("pulseloop.services.progress.progress",
                        lambda *a, **k: {"status": "running", "seq": 3, "lines": [], "pause": None})
    monkeypatch.setattr(detach, "spawn", lambda *a, **k: DeadAfter())
    monkeypatch.setattr(detach, "until_stop", fake_until_stop)
    monkeypatch.setattr(detach, "claimed", fake_claimed)
    monkeypatch.setattr(detach, "last_line", lambda sp: "crashed")

    with pytest.raises(cli.CliError) as exc:
        cli._detach_resume(run_dir, None)
    assert exc.value.error["code"] == "EXCEPTION"


# ---- [P2-1] CLI dispatch() 前置裸开关 + --loop 不吞后续位置参数 ----

def test_cli_dispatch_bare_switch_before_loop_does_not_swallow_positional(tmp_path):
    """explain --verbose / var --required / init --force 在 --loop 之前时，不吞掉 --loop 之后的位置参数。"""
    loop_file = tmp_path / "my.json"

    # init --force --loop my.json myloop（文件先存在，验证 force=True 且 name="myloop"）
    loop_file.write_text("{}", encoding="utf-8")
    r_init = cli.dispatch(["init", "--force", "--loop", str(loop_file), "myloop"])
    assert r_init["ok"] and r_init["result"]["name"] == "myloop", r_init

    # init --force --loop my.json false（--force 不把后面的 false 当开关值，仍覆盖且 name="false"）
    r_init_false = cli.dispatch(["init", "--force", "--loop", str(loop_file), "false"])
    assert r_init_false["ok"] and r_init_false["result"]["name"] == "false", r_init_false

    # init --force myloop --loop my.json（紧挨 --force 的非开关词仍按原护栏报 BAD_VALUE）
    with pytest.raises(cli.CliError) as bad_force:
        cli.dispatch(["init", "--force", "myloop", "--loop", str(loop_file)])
    assert bad_force.value.error["code"] == "BAD_VALUE"

    # 添加两个节点（含一个名为 false 的节点）
    assert cli.dispatch(["add", "program", "node1", "--argv", "true", "--timeout-seconds", "10", "--loop", str(loop_file)])["ok"]
    assert cli.dispatch(["add", "program", "false", "--argv", "true", "--timeout-seconds", "10", "--loop", str(loop_file)])["ok"]
    assert cli.dispatch(["then", "node1", "false", "--loop", str(loop_file)])["ok"]

    # explain --verbose --loop my.json node1
    r_exp = cli.dispatch(["explain", "--verbose", "--loop", str(loop_file), "node1"])
    assert r_exp["ok"], r_exp
    assert len(r_exp["result"]["lines"]) == 1 and "1. node1：" in r_exp["result"]["lines"][0]
    assert "edges" in r_exp["result"]  # verbose=True 生效

    # explain --verbose --loop my.json false（不把 false 当 --verbose=false，而是解释节点 false）
    r_exp_f = cli.dispatch(["explain", "--verbose", "--loop", str(loop_file), "false"])
    assert r_exp_f["ok"], r_exp_f
    assert len(r_exp_f["result"]["lines"]) == 1 and "2. false：" in r_exp_f["result"]["lines"][0]
    assert "edges" in r_exp_f["result"]

    # var --required --loop my.json task
    r_var = cli.dispatch(["var", "--required", "--loop", str(loop_file), "task"])
    assert r_var["ok"] and r_var["result"] == {"var": "task"}, r_var
    saved = json.loads(loop_file.read_text(encoding="utf-8"))
    assert saved["vars"]["task"] == {"required": True}


# ---- [P2-2] commands._int() 拒绝不可表示为有限浮点的超大整数 ----

def test_commands_int_rejects_unrepresentable_huge_integers(tmp_path):
    """_int() 拒绝 10**400 等超大整数，避免写出 read_loop() 读不回来的 loop.json。"""
    loop_file = tmp_path / "huge.json"
    assert cli.dispatch(["init", "huge", "--loop", str(loop_file)])["ok"]
    huge = "1" + "0" * 400

    for argv in (
        ["iterate", "--max-rounds", huge, "--loop", str(loop_file)],
        ["boundary", "--budget-tokens", huge, "--loop", str(loop_file)],
        ["add", "program", "p", "--argv", "true", "--timeout-seconds", huge, "--loop", str(loop_file)],
    ):
        resp = cli.dispatch(argv)
        assert not resp["ok"] and resp["errors"][0]["code"] == "BAD_VALUE", (argv, resp)

    # loop.json 仍可正常读回
    assert cli.read_loop(loop_file)["name"] == "huge"
    # 有限大整数仍可正常写入并读回
    ok_big = "1" + "0" * 100
    assert cli.dispatch(["iterate", "--max-rounds", ok_big, "--loop", str(loop_file)])["ok"]
    assert cli.read_loop(loop_file)["iteration"]["max_rounds"] == 10**100

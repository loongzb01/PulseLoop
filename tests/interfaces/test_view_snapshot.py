"""interfaces 审计 F2/F3/F4 的回归（2026-10-27）。

F2 MCP resume 的 wait 无效：在记录人工动作之前拒绝，日志不多一条 human_action，之后普通 resume 也不会按它放行。
F3 一个响应的 status/pause/summary/lines/seq/next 出自同一个事件前缀：services 读一次日志、同一份事件算投影与进度；
   MCP inspect/wait/run/resume 的 report、CLI inspect、CLI run --wait、CLI run --detach 都按同一快照拼。
   时序：services.inspect 读完日志后，另一个写者立刻把后面的事件追加进去（录好的 coding_loop 真跑，35 号暂停之后被批准跑完）。
F4 注册表里某个设计旁文件字段坏了：只给那一条降级并报告，别的 loop 照列，loops 命令与 MCP 服务照常起，同名遮蔽不变。
"""
import asyncio
import json
import shutil
import sys
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.interfaces import cli as CLI, registry
from pulseloop.interfaces.mcp import create_server
from pulseloop.kernel import types
from pulseloop.kernel.store import Store
from pulseloop.kernel.state import fold
from pulseloop.services.common import final_outcome
from pulseloop.services.progress import progress
from pulseloop.services.resume import resume as REAL_RESUME
from tests.interfaces.test_detached_runs import publish_loop
from tests.interfaces.test_executors_interfaces import call
from tests.interfaces.test_loop_registry import hello, put
from tests.interfaces.test_run_wait import event_seqs
from tests.services.services_helpers import ROOT, read_events, repo  # noqa: F401

GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop" / "real_run"
PAUSED_AT = 35   # merge_review 暂停；之后 36–45 是批准、发布、结束


@pytest.fixture(autouse=True)
def _no_dsh_probe(tmp_path, monkeypatch):
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "no-dsh"))


def session(check):
    async def go():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            await check(server, s)
    asyncio.run(go())


# ---------------------------------------------------------------- F3

@pytest.fixture
def racing(tmp_path, monkeypatch):
    """运行目录停在 35 号暂停；services.inspect 第一次读完日志后，另一个写者把 36–45 追加进去。"""
    run_dir = tmp_path / "root" / "runs" / "coding_demo" / "r1"
    shutil.copytree(GOLDEN, run_dir)
    lines = (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines(True)
    (run_dir / "events.jsonl").write_text("".join(lines[:PAUSED_AT]), encoding="utf-8")
    rest = "".join(lines[PAUSED_AT:])
    appended = []

    class Racing(Store):
        def read_events(self, *a, **k):
            out = super().read_events(*a, **k)
            if not appended:
                appended.append(len(out))
                with open(run_dir / "events.jsonl", "a", encoding="utf-8") as f:
                    f.write(rest)
            return out
    monkeypatch.setattr("pulseloop.services.inspect.Store", Racing)
    return run_dir, appended


def paused_snapshot(result, nxt, since=0):
    """响应里每个字段都还是 35 号暂停那一刻。"""
    assert result["status"] == "paused" and result["pause"]["seq"] == PAUSED_AT, result
    assert result["seq"] == PAUSED_AT
    assert not [s for s in event_seqs(result["lines"]) if s > PAUSED_AT or s <= since]
    assert any(line.startswith("状态：暂停等人") for line in result["lines"]), result["lines"]
    assert not any("已结束" in line for line in result["lines"])
    assert any(line.startswith(f"暂停（") and f"第 {PAUSED_AT} 号" in line for line in result["lines"])
    assert nxt and all(f"--pause-seq {PAUSED_AT}" in n["command"] for n in nxt), nxt


@pytest.mark.fast_contract
def test_mcp_inspect_is_one_snapshot(racing):
    racing, appended = racing

    async def check(server, s):
        out = await call(s, "inspect", run_dir=str(racing))
        assert out["ok"] and types.validate("response", out) == [], out
        assert appended == [PAUSED_AT]                       # 读的时候确实只有 35 条，随后被追加
        paused_snapshot(out["result"], out["next"])
        assert out["result"]["summary"]["events"] == PAUSED_AT
        assert out["result"]["summary"]["status"] == "paused" and out["result"]["state"]["last_seq"] == PAUSED_AT
    session(check)


@pytest.mark.fast_contract
def test_mcp_wait_report_is_one_snapshot(racing):
    racing, appended = racing

    async def check(server, s):
        out = await call(s, "wait", run_dir=str(racing), since_seq=30, wait=0)
        assert out["ok"], out
        paused_snapshot(out["result"], out["next"], since=30)
    session(check)


@pytest.mark.fast_contract
def test_cli_inspect_is_one_snapshot(racing, capsys):
    racing, appended = racing
    out = CLI.dispatch(["inspect", str(racing)])
    assert out["ok"], out
    paused_snapshot(out["result"], out["next"])
    assert out["result"]["summary"]["events"] == PAUSED_AT


@pytest.mark.fast_contract
def test_services_inspect_carries_progress_of_the_same_events(tmp_path):
    from pulseloop.services.inspect import inspect
    out = asyncio.run(inspect(GOLDEN, since_seq=40))
    view = out.data["progress"]
    assert view == {k: v for k, v in progress(GOLDEN, 40).items() if k in view}
    assert view["seq"] == out.data["summary"]["events"] == 45
    bad = asyncio.run(inspect(GOLDEN, since_seq=-1))
    assert bad.status == "invalid" and bad.errors[0]["code"] == "BAD_ARGS"


@pytest.mark.fast_contract
def test_progress_can_stop_at_a_known_seq():
    upto = progress(GOLDEN, 0, until_seq=PAUSED_AT)
    assert upto["seq"] == PAUSED_AT and upto["status"] == "paused" and upto["pause"]["seq"] == PAUSED_AT
    assert progress(GOLDEN, 0, until_seq=10_000)["seq"] == 45
    assert progress(GOLDEN, 0, until_seq=0)["status"] == "invalid"


@pytest.mark.fast_contract
def test_cli_run_wait_lines_stop_where_the_runner_stopped(tmp_path, monkeypatch, capsys):
    """前台 run --wait 停在暂停返回、放锁之后，另一个进程又往日志里写了：result 的 lines/seq 仍是运行器停下的那一刻。"""
    run_dir = tmp_path / "root" / "runs" / "coding_demo" / "r1"
    shutil.copytree(GOLDEN, run_dir)                     # 日志里已经有 36–45（别人写的）
    events = [json.loads(x) for x in (run_dir / "events.jsonl").read_text().splitlines()]
    loop = json.loads((run_dir / "loop.json").read_text())
    (tmp_path / "repo").mkdir()

    async def fake_run(path, opts, *, hooks=None, **_):
        for ev in events[:PAUSED_AT]:
            hooks.on_event(ev, None)
        return final_outcome(fold(events[:PAUSED_AT], loop=loop), run_dir)   # 服务真实的结果构造：带 seq
    monkeypatch.setattr("pulseloop.services.run.run", fake_run)
    out = CLI.dispatch(["run", "--loop", str(run_dir / "loop.json"), "--repo", str(tmp_path / "repo"),
                        "--var", "task=x", "--wait"])
    assert out["ok"], out
    assert out["result"]["seq"] == PAUSED_AT and max(event_seqs(out["result"]["lines"])) <= PAUSED_AT
    assert any(line.startswith("状态：暂停等人") for line in out["result"]["lines"])


@pytest.mark.fast_contract
def test_cli_run_detach_status_and_lines_from_one_read(tmp_path, monkeypatch, capsys):
    """运行器起来后先报 running/seq 2，返回前日志已到 35 号暂停：status、seq、lines 都取同一次读。"""
    from pulseloop.services import detach
    root, repo_dir = tmp_path / "root", tmp_path / "repo"
    repo_dir.mkdir()
    run_dir = root / "runs" / "coding_demo" / "r1"
    loop_path = tmp_path / "loop.json"
    shutil.copy2(GOLDEN / "loop.json", loop_path)
    lines = (GOLDEN / "events.jsonl").read_text().splitlines(True)

    class Proc:
        pid = 4242

        def exited(self):
            return False

    monkeypatch.setattr(detach, "spawn", lambda run_dir, request: Proc())

    async def until_stop(*a, **k):
        shutil.copytree(GOLDEN, run_dir, dirs_exist_ok=True)
        (run_dir / "events.jsonl").write_text("".join(lines[:PAUSED_AT]))
        return {"outcome": None, "exited": False, "progress": {"status": "running", "seq": 2, "lines": [], "pause": None}}
    monkeypatch.setattr(detach, "until_stop", until_stop)

    async def claimed(sp, timeout=0):   # 假运行器：当它已拿到 runner.lock（D-14 起握手返回 Claim）
        return detach.Claim("claimed")
    monkeypatch.setattr(detach, "claimed", claimed)
    out = CLI.dispatch(["run", "--loop", str(loop_path), "--repo", str(repo_dir),
                        "--run-root", str(root), "--run-id", "r1", "--var", "task=x", "--detach"])
    assert out["ok"], out
    r = out["result"]
    assert (r["status"], r["seq"]) == ("paused", PAUSED_AT), r
    assert max(event_seqs(r["lines"])) == PAUSED_AT - 1 and any("暂停（" in x for x in r["lines"])


# ---- F3（复审）：CLI resume/run --wait 的 lines/seq 按服务结果自带的 Outcome.seq 截，没发新事件也一样

def paused_run(tmp_path, repo):
    """publish_loop：work → approve（merge_review 暂停）→ 发布 main。services.run 跑到暂停。"""
    from pulseloop.services.run import RunOptions, run
    out = asyncio.run(run(publish_loop(tmp_path, seconds=0), RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="r1")))
    assert out.status == "paused"
    return out, read_events(out.run_dir)[-1]["seq"]


def other_client_approves(run_dir, pause_seq):
    """另一个合法客户端批准这次暂停并跑到结束（真 services.resume，持锁写日志；不经过下面 interleave 包的那层）。"""
    done = asyncio.run(REAL_RESUME(run_dir, {"action": "approve", "by": "other-client", "pause_seq": pause_seq}))
    assert done.status == "success", done
    return done


def interleave(monkeypatch, before=None, after=None):
    """包住 CLI 调的 services.resume：before 在服务读日志之前跑（CLI 已经取过 since），after 在服务返回之后、CLI 渲染之前跑。"""
    module = __import__("pulseloop.services.resume", fromlist=["resume"])
    real, seen = module.resume, {}

    async def wrapped(run_dir, answer=None, **kw):
        if before:
            await asyncio.to_thread(before)
        seen["before"] = read_events(run_dir)[-1]["seq"]
        out = await real(run_dir, answer, **kw)
        seen["out"], seen["after_service"] = out, read_events(run_dir)[-1]["seq"]
        if after:
            await asyncio.to_thread(after)
        return out
    monkeypatch.setattr(module, "resume", wrapped)
    return seen


def one_prefix(result, nxt, seq, status):
    """result 的 status/pause/next/lines/seq 都属于以 seq 结尾的那个前缀。"""
    assert result["seq"] == seq and result["status"] == status, result
    assert all(s <= seq for s in event_seqs(result["lines"]))
    finished = any(line.startswith("状态：已结束") for line in result["lines"])
    assert finished == (status != "paused"), result["lines"]
    if status == "paused":
        assert any(line.startswith("暂停（") and f"第 {result['pause']['seq']} 号" in line for line in result["lines"])
        assert nxt and all(f"--pause-seq {result['pause']['seq']}" in n["command"] for n in nxt), nxt
    else:
        assert result["pause"] is None and nxt and nxt[0]["command"].startswith("inspect ")


@pytest.mark.integration
def test_cli_resume_wait_without_new_events_is_one_prefix_even_if_log_moves_after(tmp_path, repo, monkeypatch, capsys):
    """独立复审反例（test_cli_resume_without_new_events_keeps_one_snapshot）：停在暂停、无回答 resume --wait，
    服务原样返回 paused、没发新事件；服务放锁之后、CLI 拼响应之前，另一个客户端批准跑到结束。
    响应仍是那个暂停的前缀：seq 是暂停时的末条，不是 16 的成功终态。"""
    started, _ = paused_run(tmp_path, repo)
    seen = interleave(monkeypatch, after=lambda: other_client_approves(started.run_dir, started.pause["seq"]))
    out = CLI.dispatch(["resume", str(started.run_dir), "--wait"])
    assert out["ok"], out
    assert seen["out"].status == "paused" and seen["after_service"] == seen["before"]        # 这次确实没发新事件
    assert read_events(started.run_dir)[-1]["type"] == "run_finished"                     # 渲染前日志确实前进了
    one_prefix(out["result"], out["next"], seen["before"], "paused")
    assert seen["out"].seq == seen["before"]


@pytest.mark.integration
def test_cli_resume_wait_counts_events_written_before_the_service_read(tmp_path, repo, monkeypatch, capsys):
    """CLI 取过 since（暂停时）之后、服务读日志之前，另一个客户端已经批准跑完：服务读到的是终态，
    响应就是终态那个前缀，lines 带上这段别人写的事件（不按 since 当结果序号）。"""
    started, since = paused_run(tmp_path, repo)
    seen = interleave(monkeypatch, before=lambda: other_client_approves(started.run_dir, started.pause["seq"]))
    out = CLI.dispatch(["resume", str(started.run_dir), "--wait"])
    assert out["ok"], out
    end = read_events(started.run_dir)[-1]["seq"]
    assert seen["out"].status == "success" and end > since
    one_prefix(out["result"], out["next"], end, "success")
    assert min(event_seqs(out["result"]["lines"])) > since
    assert seen["out"].seq == end


@pytest.mark.integration
def test_cli_resume_wait_of_a_finished_run_emits_nothing_and_stays_one_prefix(tmp_path, repo, capsys):
    started, _ = paused_run(tmp_path, repo)
    other_client_approves(started.run_dir, started.pause["seq"])
    before = (started.run_dir / "events.jsonl").read_bytes()
    out = CLI.dispatch(["resume", str(started.run_dir), "--wait"])
    assert out["ok"] and (started.run_dir / "events.jsonl").read_bytes() == before        # 只读：不写事件
    one_prefix(out["result"], out["next"], read_events(started.run_dir)[-1]["seq"], "success")


@pytest.mark.integration
def test_cli_resume_wait_that_emits_events_still_ends_on_its_own_last_event(tmp_path, repo, monkeypatch, capsys):
    """正常发新事件的 resume --wait：实时打出这次的事件（含 node_started），result 停在它自己的最后一条。"""
    started, paused_at = paused_run(tmp_path, repo)
    seen = interleave(monkeypatch)
    out = CLI.dispatch(["resume", str(started.run_dir), "--wait", "--action", "approve",
                        "--pause-seq", str(started.pause["seq"])])
    assert out["ok"], out
    end = read_events(started.run_dir)[-1]["seq"]
    one_prefix(out["result"], out["next"], end, "success")
    assert min(event_seqs(out["result"]["lines"])) == paused_at + 1
    assert any(f"[{paused_at + 1}]" in line for line in capsys.readouterr().err.splitlines())   # 实时输出照旧
    assert seen["out"].seq == end


@pytest.mark.fast_contract
def test_service_outcomes_carry_their_prefix_seq():
    events = [json.loads(x) for x in (GOLDEN / "events.jsonl").read_text().splitlines()]
    loop = json.loads((GOLDEN / "loop.json").read_text())
    assert final_outcome(fold(events[:PAUSED_AT], loop=loop), GOLDEN).seq == PAUSED_AT
    assert final_outcome(fold(events, loop=loop), GOLDEN).seq == 45
    from pulseloop.services.inspect import inspect
    assert asyncio.run(inspect(GOLDEN)).seq == 45


# ---------------------------------------------------------------- F2

@pytest.mark.integration
@pytest.mark.parametrize("wait", [-1, "abc", "inf"])
def test_bad_wait_is_refused_before_the_answer_is_recorded(tmp_path, repo, wait, monkeypatch):
    path = publish_loop(tmp_path, seconds=0)

    async def check(server, s):
        started = await call(s, "run", loop=str(path), repo=str(repo), run_id="w1", wait=30)
        r = started["result"]
        assert r["status"] == "paused", started
        run_dir = Path(r["run_dir"])
        before = (run_dir / "events.jsonl").read_bytes()
        assert str(run_dir) not in server.runners
        from pulseloop.services import detach
        monkeypatch.setattr(detach, "spawn", lambda *a, **kw: pytest.fail("非法 wait 不得起运行器"))
        bad = await call(s, "resume", run_dir=str(run_dir), action="approve", pause_seq=r["pause"]["seq"], wait=wait)
        assert not bad["ok"] and bad["errors"][0]["code"] == "BAD_ARGS", bad
        assert (run_dir / "events.jsonl").read_bytes() == before      # 没有 human_action
        assert str(run_dir) not in server.runners                    # 没起新的运行器
        plain = await call(s, "resume", run_dir=str(run_dir), wait=0)  # 不带回答：还停在原暂停，不会放行
        assert plain["ok"] and plain["result"]["status"] == "paused", plain
        assert progress(run_dir)["pause"]["answer"] is None
    session(check)


# ---------------------------------------------------------------- F4

BROKEN = {
    "vars_not_list": {"spec": {"goal": "坏", "vars": 1}, "readback": False},
    "goal_not_text": {"spec": {"goal": {"x": 1}}},
    "var_name_unhashable": {"spec": {"vars": [{"name": ["task"]}]}},
    "notes_not_list": {"spec": {"goal": "坏"}, "notes": 5},
    "note_fields_wrong": {"spec": {"goal": "坏", "vars": [{"name": "task"}]}, "notes": [{"at": 1, "text": 2}, 7]},
    "spec_not_object": {"spec": "设计稿"},
}


@pytest.fixture
def shelves(tmp_path, monkeypatch):
    home, cwd = tmp_path / "home", tmp_path / "work"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PULSELOOP_LOOPS", "")
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "no-dsh"))
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    lib = home / ".pulseloop" / "loops"
    put(cwd / "loops" / "bad.json", hello("bad"))
    put(cwd / "loops" / "good.json", hello("good"))
    put(lib / "bad.json", hello("bad_home"))                      # 同名低优先级：仍被 cwd 那份遮住
    put(cwd / "loops" / "good.json.design.json", {"spec": {"goal": "好的"}, "readback": True})
    return {"cwd": cwd, "lib": lib}


@pytest.mark.fast_contract
@pytest.mark.parametrize("case", sorted(BROKEN))
def test_broken_design_record_degrades_only_its_own_entry(shelves, case):
    put(shelves["cwd"] / "loops" / "bad.json.design.json", BROKEN[case])
    loops, skipped = registry.scan()
    by = {(x["name"], x["path"]): x for x in loops}
    bad = by[("bad", str(shelves["cwd"] / "loops" / "bad.json"))]
    good = by[("good", str(shelves["cwd"] / "loops" / "good.json"))]
    assert skipped == []
    assert isinstance(bad["goal"], str) and bad["design_problem"], bad
    assert [v["name"] for v in bad["vars"]] == ["task", "n"]          # 变量照 loop.vars 列
    assert good["goal"] == "好的" and good["design_problem"] is None
    assert by[("bad", str(shelves["lib"] / "bad.json"))]["shadowed_by"] == str(shelves["cwd"] / "loops" / "bad.json")
    assert registry.resolve("bad") == shelves["cwd"] / "loops" / "bad.json"


@pytest.mark.fast_contract
def test_loops_command_and_mcp_server_survive_a_broken_record(shelves, cli):
    put(shelves["cwd"] / "loops" / "bad.json.design.json", BROKEN["vars_not_list"])
    done = cli("loops", cwd=shelves["cwd"], env={"HOME": str(shelves["cwd"].parent / "home"), "PULSELOOP_LOOPS": ""})
    assert done.code == 0, done.json
    assert [x["name"] for x in done.json["result"]["loops"]] == ["bad", "good", "bad"]
    assert done.json["result"]["design_problems"] and "bad.json.design.json" in done.json["result"]["design_problems"][0]
    assert any("设计记录有问题" in line for line in done.stderr)

    async def go():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            prompts = {p.name: p for p in (await s.list_prompts()).prompts}
            assert {"run-bad", "run-good"} <= set(prompts)
            assert prompts["run-good"].description == "好的"
            got = await s.get_prompt("run-bad", {"task": "x"})
            assert "bad.json" in got.messages[0].content.text
    asyncio.run(go())


@pytest.mark.integration
def test_mcp_resume_hands_off_visible_pause_before_runner_exits(tmp_path, repo, monkeypatch):
    import fcntl
    from pulseloop.services import detach

    path = publish_loop(tmp_path, seconds=0)

    async def check(server, client):
        started = await call(client, "run", loop=str(path), repo=str(repo), run_id="handoff", wait=30)
        paused = started["result"]
        assert paused["status"] == "paused", started
        run_dir = Path(paused["run_dir"])
        original = detach.until_stop
        with (run_dir / detach.RUNNER_LOCK).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)

            async def release_during_handoff(*args, **kwargs):
                assert detach.alive(run_dir)
                fcntl.flock(lock, fcntl.LOCK_UN)
                monkeypatch.setattr(detach, "until_stop", original)
                return await original(*args, **kwargs)

            monkeypatch.setattr(detach, "until_stop", release_during_handoff)
            resumed = await call(client, "resume", run_dir=str(run_dir), action="approve", wait=30)
            assert resumed["ok"] and resumed["result"]["status"] == "success", resumed
        human = [event for event in read_events(run_dir) if event["type"] == "human_action"]
        assert [event["payload"]["pause_seq"] for event in human] == [paused["pause"]["seq"]]

    session(check)

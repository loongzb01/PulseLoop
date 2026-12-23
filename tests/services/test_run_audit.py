"""第一批审计打回的场景：目录锁、写树串行、裁决各点崩溃、发布只跟接纳、用户程序改树、node_file env、simulate 模板。"""
import asyncio
import json
import os
import subprocess
import sys

import pytest

from tests.services.services_helpers import ROOT, check_pass, coding_loop, emit_params, fake_deepseek, git, read_events
from pulseloop.kernel import types
from pulseloop.kernel.events import digest
from pulseloop.kernel.store import Store
from pulseloop.services.common import Hooks
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run
from pulseloop.services.simulate import simulate
from tests.services.test_run_variants import _opts, _valid, small_loop

pytestmark = pytest.mark.integration


def _types(run_dir):
    return [e["type"] for e in read_events(run_dir)]


def _crash_on(kind, node=None):
    """在某个事件写进日志之后模拟进程被杀：抛 CancelledError，不写 run_finished。"""
    def on_event(ev, state):
        if ev["type"] == kind and (node is None or ev.get("node") == node):
            raise asyncio.CancelledError()
    return Hooks(on_event=on_event)


# ---- 运行目录独占 ----

def test_second_process_cannot_open_run_dir(tmp_path, repo, fake_dsh, write_loop):
    path = write_loop(small_loop("write:notes.txt write:src/a.py"))
    first = asyncio.run(run(path, _opts(tmp_path)))
    assert first.status == "paused"
    before = read_events(first.run_dir)
    holder = Store.open(first.run_dir)   # 本进程占着目录
    try:
        code = ("import asyncio,sys\nfrom pulseloop.services.resume import resume\n"
                "o = asyncio.run(resume(sys.argv[1], {'action': 'allow', 'by': 'x'}))\n"
                "print(o.status, o.errors[0]['code'])")
        proc = subprocess.run([sys.executable, "-c", code, str(first.run_dir)], capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, timeout=60)
        assert proc.stdout.split() == ["invalid", "RUN_DIR_LOCKED"], proc.stderr
        same = asyncio.run(run(path, _opts(tmp_path)))  # 同一个 run_id 再跑
        assert same.status == "invalid"
    finally:
        holder.close()
    assert read_events(first.run_dir) == before
    done = asyncio.run(resume(first.run_dir, {"action": "allow", "by": "demo-user"}))
    assert done.status == "success"
    again = asyncio.run(run(path, _opts(tmp_path)))  # 目录已有日志：不许重跑
    assert again.status == "invalid" and again.errors[0]["code"] == "RUN_DIR_EXISTS"
    assert again.errors[0]["fix"] == f"resume {first.run_dir}"


def test_run_dir_problems_are_distinguished(tmp_path, repo, fake_dsh, write_loop):
    """不存在、损坏（缺文件 / 日志坏）、被占用：三种 code，各自的 message 与 fix。"""
    from pulseloop.services.inspect import inspect
    missing = asyncio.run(resume(tmp_path / "nope"))
    assert missing.errors[0]["code"] == "RUN_DIR_MISSING" and missing.errors[0]["fix"].startswith("run ")
    assert asyncio.run(inspect(tmp_path / "nope")).errors[0]["code"] == "RUN_DIR_MISSING"
    first = asyncio.run(run(write_loop(small_loop("write:notes.txt write:src/a.py")), _opts(tmp_path)))
    (first.run_dir / "origin.json").rename(first.run_dir / "origin.bak")
    gone = asyncio.run(resume(first.run_dir))
    assert gone.errors[0]["code"] == "RUN_DIR_CORRUPT" and "origin.json" in gone.errors[0]["message"]
    (first.run_dir / "origin.bak").rename(first.run_dir / "origin.json")
    log = first.run_dir / "events.jsonl"
    good = log.read_bytes()
    lines = good.splitlines(keepends=True)
    log.write_bytes(lines[0] + b"{not json}\n" + b"".join(lines[1:]))
    broken = asyncio.run(resume(first.run_dir))
    assert broken.errors[0]["code"] == "RUN_DIR_CORRUPT" and "日志" in broken.errors[0]["message"]
    assert asyncio.run(inspect(first.run_dir)).errors[0]["code"] == "RUN_DIR_CORRUPT"
    log.write_bytes(good)
    with Store.open(first.run_dir):
        busy = asyncio.run(resume(first.run_dir))
    assert busy.errors[0]["code"] == "RUN_DIR_LOCKED" and busy.errors[0]["fix"] == f"inspect {first.run_dir}"   # S2：与 --detach 同口径
    assert len({missing.errors[0]["message"], gone.errors[0]["message"], busy.errors[0]["message"]}) == 3


# ---- 写树节点串行 ----

def test_writers_run_one_at_a_time(tmp_path, repo, fake_dsh, write_loop):
    loop = {"schema": "pulseloop.loop/2", "name": "fan",
            "nodes": {"start": {"kind": "program", "params": emit_params([{}]), "timeout_seconds": 10},
                      "a1": {"kind": "agent", "params": {"task": "write:src/a.py"}},
                      "a2": {"kind": "agent", "params": {"task": "write:src/b.py"}},
                      "done": {"kind": "check", "params": check_pass()}},
            "edges": [{"from": "start", "to": "a1"}, {"from": "start", "to": "a2"},
                      {"from": "a1", "to": "done"}, {"from": "a2", "to": "done"}]}
    out = asyncio.run(run(write_loop(loop), _opts(tmp_path, max_parallel=4)))
    assert out.status == "success"
    events = read_events(out.run_dir)
    _valid(events)
    span = {n: [e["seq"] for e in events if e.get("node") == n and e["type"] in ("node_started", "node_finished")]
            for n in ("a1", "a2")}
    first, second = sorted(span.values())
    assert first[1] < second[0], span     # 第二个写树节点在第一个结束后才开始
    changed = {e["node"]: e["payload"]["result"]["output"]["changed_files"] for e in events
               if e["type"] == "node_finished" and e["node"] in ("a1", "a2")}
    assert changed == {"a1": ["src/a.py"], "a2": ["src/b.py"]}


# ---- 越界裁决各点崩溃后 resume ----

def test_crash_before_boundary_pause(tmp_path, repo, fake_dsh, write_loop):
    path = write_loop(small_loop("write:notes.txt write:src/a.py"))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(path, _opts(tmp_path), hooks=_crash_on("node_finished", "engineer")))
    run_dir = tmp_path / "pl" / "runs" / "small" / "r1"
    assert _types(run_dir)[-2:] == ["boundary_violation", "node_finished"]
    paused = asyncio.run(resume(run_dir))          # 没在暂停中，却有未裁决越界：补暂停
    assert paused.status == "paused" and paused.pause["reason"] == "boundary_violation"
    assert asyncio.run(resume(run_dir, {"action": "revert_files", "by": "demo-user"})).status == "success"
    _valid(read_events(run_dir))


def test_crash_after_human_answer(tmp_path, repo, fake_dsh, write_loop):
    path = write_loop(small_loop("write:notes.txt write:src/a.py"))
    first = asyncio.run(run(path, _opts(tmp_path)))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(resume(first.run_dir, {"action": "revert_files", "by": "demo-user"}, hooks=_crash_on("human_action")))
    assert _types(first.run_dir)[-1] == "human_action"
    out = asyncio.run(resume(first.run_dir))       # 按日志里的回答补 boundary_resolved 与 resumed
    assert out.status == "success"
    events = read_events(first.run_dir)
    _valid(events)
    types_ = [e["type"] for e in events]
    i = types_.index("human_action")
    assert types_[i:i + 5] == ["human_action", "boundary_resolved", "round_candidate", "run_started", "resumed"]
    assert events[i + 1]["payload"]["reverted"] == ["notes.txt"]
    assert "notes.txt" not in git(first.run_dir / "workspace", "ls-tree", "-r", "--name-only", "HEAD").split()


def test_crash_after_resolution_before_resumed(tmp_path, repo, fake_dsh, write_loop):
    path = write_loop(small_loop("write:notes.txt write:src/a.py"))
    first = asyncio.run(run(path, _opts(tmp_path)))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(resume(first.run_dir, {"action": "allow", "by": "demo-user"}, hooks=_crash_on("boundary_resolved")))
    assert _types(first.run_dir)[-1] == "boundary_resolved"
    out = asyncio.run(resume(first.run_dir, {"action": "allow", "by": "demo-user"}))  # 重复回答不报"已经被回答过"
    assert out.status == "success"
    types_ = _types(first.run_dir)
    assert types_.count("human_action") == 1 and types_.count("boundary_resolved") == 1
    assert "notes.txt" in git(first.run_dir / "workspace", "ls-tree", "-r", "--name-only", "HEAD").split()


# ---- 发布只跟在接纳后面 ----

async def _coding(tmp_path, repo, write_loop, monkeypatch, action, before_resume=None):
    loop, values = coding_loop()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key-for-tests")
    async with fake_deepseek(monkeypatch):
        first = await run(write_loop(loop), _opts(tmp_path, vars=values))
        assert first.pause["reason"] == "merge_review"
        if before_resume:
            before_resume()
        return await resume(first.run_dir, {"action": action, "by": "demo-user"})


def test_rejected_round_is_not_published(tmp_path, repo, fake_dsh, write_loop, monkeypatch):
    before = git(repo, "rev-parse", "main")
    out = asyncio.run(_coding(tmp_path, repo, write_loop, monkeypatch, "reject"))
    assert out.status == "failure"
    types_ = _types(out.run_dir)
    assert "published" not in types_ and git(repo, "rev-parse", "main") == before
    rf = next(e for e in read_events(out.run_dir) if e["type"] == "round_finished")["payload"]
    assert not rf["accepted"]


def test_publish_failure_is_unrecoverable(tmp_path, repo, fake_dsh, write_loop, monkeypatch):
    # 起跑时干净（起跑前预检会拒脏树），审阅期间目标工作树变脏，快进被拒
    dirty = lambda: (repo / "dirty.txt").write_text("没提交\n")
    before = git(repo, "rev-parse", "main")
    out = asyncio.run(_coding(tmp_path, repo, write_loop, monkeypatch, "approve", dirty))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    assert "pl/" in out.reason and "merge --ff-only" in out.reason
    events = read_events(out.run_dir)
    assert "published" not in [e["type"] for e in events] and git(repo, "rev-parse", "main") == before
    assert next(e for e in events if e["type"] == "round_finished")["payload"]["accepted"]


# ---- iteration 用户程序 ----

def _accept_loop(argv):
    loop = small_loop("write:src/a.py")
    loop["iteration"] = {"accept": {"program": {"argv": argv, "timeout_seconds": 30}}}
    return loop


def test_user_program_is_logged(tmp_path, repo, fake_dsh, write_loop):
    out = asyncio.run(run(write_loop(_accept_loop(["python3", str(ROOT / "tests/services/emit.py")])),
                          _opts(tmp_path)))
    # emit.py 没有 outputs 参数会失败（exit≠0）：也记一条 invalidated 的 rule_evaluated，然后不可恢复
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    events = read_events(out.run_dir)
    _valid(events)
    rule = next(e for e in events if e["type"] == "rule_evaluated")["payload"]
    assert rule["invalidated"] is True and rule["output"]["error"] == "exit_code" and rule["output"]["message"]
    assert "seconds" in rule["usage"]
    assert [e["type"] for e in events][-3:] == ["rule_evaluated", "round_finished", "run_finished"]
    loop = _accept_loop(["python3", str(ROOT / "tests/services/emit.py")])
    loop["iteration"]["accept"]["program"]["args"] = {"outputs": [{"accept": True, "reason": "够好"}]}
    ok = asyncio.run(run(write_loop(loop, "ok.json"), _opts(tmp_path, run_id="r2")))
    assert ok.status == "success"
    events = read_events(ok.run_dir)
    _valid(events)
    rule = next(e for e in events if e["type"] == "rule_evaluated")
    assert rule["payload"]["slot"] == "accept" and rule["payload"]["key"] == "/iteration/accept"
    assert rule["payload"]["output"] == {"accept": True, "reason": "够好"} and "seconds" in rule["payload"]["usage"]
    assert next(e for e in events if e["type"] == "round_finished")["payload"]["accepted_by"] == "program"


def test_user_program_touching_tree_voids_round(tmp_path, repo, fake_dsh, write_loop):
    code = "import json,pathlib; pathlib.Path('touched.txt').write_text('x'); print(json.dumps({'accept': True}))"
    out = asyncio.run(run(write_loop(_accept_loop(["python3", "-c", code])), _opts(tmp_path)))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    events = read_events(out.run_dir)
    _valid(events)
    types_ = [e["type"] for e in events]
    assert types_[-3:] == ["rule_evaluated", "round_finished", "run_finished"]
    rf = events[-2]["payload"]
    assert not rf["accepted"] and rf["accepted_by"] == "none"
    assert events[-3]["payload"]["invalidated"] is True and events[-3]["payload"]["output"] == {"accept": True}
    ws = out.run_dir / "workspace"
    assert not (ws / "touched.txt").exists() and (ws / "src" / "a.py").exists()  # 只回滚程序改的，本轮产出还在


TOUCH = "import json,pathlib; pathlib.Path('touched.txt').write_text('同样的内容'); print(json.dumps({'accept': True}))"


def test_crash_after_program_wrote_before_rollback(tmp_path, repo, fake_dsh, write_loop, monkeypatch):
    """判定程序写树后崩溃：恢复直接拒绝候选漂移，不重跑程序或静默还原证据。"""
    import pulseloop.services.run as R
    original, calls = R.nodes.run, []

    async def crash_once(ctx, on_progress=None):
        out = await original(ctx, on_progress=on_progress)
        if ctx.node_id == "iteration_program" and not calls:
            calls.append(1)
            raise asyncio.CancelledError()
        return out
    monkeypatch.setattr(R.nodes, "run", crash_once)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(_accept_loop(["python3", "-c", TOUCH])), _opts(tmp_path)))
    run_dir = tmp_path / "pl" / "runs" / "small" / "r1"
    assert (run_dir / "workspace" / "touched.txt").exists() and _types(run_dir)[-1] == "round_candidate"
    # 恢复依据只在日志里：运行目录除了日志、定义、元数据、锁、工作区和产物，没有别的状态文件
    assert {p.name for p in run_dir.iterdir()} <= {".lock", "loop.json", "events.jsonl", "origin.json",
                                                    "workspace", "nodes", "programs"}
    assert all(p.is_dir() for p in (run_dir / "programs").iterdir())
    out = asyncio.run(resume(run_dir))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    events = read_events(run_dir)
    _valid(events)
    assert not any(e["type"] == "rule_evaluated" for e in events)
    violations = [e for e in events if e["type"] == "boundary_violation"]
    assert len(violations) == 1 and violations[0]["payload"]["violations"] == [
        {"rule": "write_paths", "path": "touched.txt", "action": "flagged"}]
    finished = next(e for e in events if e["type"] == "round_finished")["payload"]
    assert finished["outcome"] == "failure" and not finished["accepted"]
    assert (run_dir / "workspace" / "touched.txt").exists()


def test_crash_between_rollback_and_record(tmp_path, repo, fake_dsh, write_loop, monkeypatch):
    """回滚之后、rule_evaluated 之前崩：resume 重跑，再改树再回滚再记 invalidated。"""
    import pulseloop.services.run as R
    original, calls = R.Runner._restore, []

    async def crash_once(self, tree):
        changed = await original(self, tree)
        if changed and not calls:
            calls.append(1)
            raise asyncio.CancelledError()
        return changed
    monkeypatch.setattr(R.Runner, "_restore", crash_once)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(_accept_loop(["python3", "-c", TOUCH])), _opts(tmp_path)))
    run_dir = tmp_path / "pl" / "runs" / "small" / "r1"
    assert "rule_evaluated" not in _types(run_dir) and not (run_dir / "workspace" / "touched.txt").exists()
    out = asyncio.run(resume(run_dir))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    events = read_events(run_dir)
    assert [e["payload"].get("invalidated") for e in events if e["type"] == "rule_evaluated"] == [True]
    assert not (run_dir / "workspace" / "touched.txt").exists()


# ---- 发布窗口：git 已快进、published 还没落盘 ----

@pytest.mark.parametrize("reflog", [True, False])
def test_crash_after_git_publish(tmp_path, repo, fake_dsh, write_loop, monkeypatch, reflog):
    import pulseloop.services.run as R
    original = R.workspace.publish

    async def crash_after(*args, **kwargs):
        await original(*args, **kwargs)
        raise asyncio.CancelledError()
    before = git(repo, "rev-parse", "main")
    loop, values = coding_loop()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key-for-tests")

    async def first():
        async with fake_deepseek(monkeypatch):
            out = await run(write_loop(loop), _opts(tmp_path, vars=values))
            monkeypatch.setattr(R.workspace, "publish", crash_after)
            await resume(out.run_dir, {"action": "approve", "by": "demo-user"})
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(first())
    monkeypatch.setattr(R.workspace, "publish", original)
    run_dir = tmp_path / "pl" / "runs" / "coding_loop" / "r1"
    assert _types(run_dir)[-1] == "round_finished" and git(repo, "rev-parse", "main") != before
    if not reflog:   # 退路：reflog 没了就用 commit 的第一父节点
        git(repo, "reflog", "expire", "--expire=now", "--all")
    out = asyncio.run(resume(run_dir))
    assert out.status == "success"
    events = read_events(run_dir)
    _valid(events)
    pub = next(e for e in events if e["type"] == "published")["payload"]
    assert pub["commit"] == git(repo, "rev-parse", "main") and pub["previous"] == before
    assert [e["type"] for e in events][-4:] == ["run_started", "published", "decision", "run_finished"]


# ---- 读树节点与写树节点互斥（kernel 第四批已合并，原 xfail 转正）----

def test_check_not_blamed_for_parallel_program_write(tmp_path, repo, write_loop):
    slow_write = ("import json,pathlib,sys,time; json.load(sys.stdin); time.sleep(0.5); "
                  "pathlib.Path('src/gen.py').write_text('x'); print('{}')")
    slow_check = "import json,sys,time; json.load(sys.stdin); time.sleep(1.5); print(json.dumps({'status':'pass','findings':[]}))"
    loop = {"schema": "pulseloop.loop/2", "name": "mix",
            "nodes": {"start": {"kind": "program", "params": emit_params([{}]), "timeout_seconds": 10},
                      "gen": {"kind": "program", "params": {"argv": ["python3", "-c", slow_write]}, "timeout_seconds": 10},
                      "look": {"kind": "check", "params": {"provider": "script",
                                                            "args": {"argv": ["python3", "-c", slow_check]}}}},
            "edges": [{"from": "start", "to": "gen"}, {"from": "start", "to": "look"}],
            "boundary": {"write_paths": ["src/"]}}
    out = asyncio.run(run(write_loop(loop), _opts(tmp_path, max_parallel=4)))
    events = read_events(out.run_dir)
    assert "boundary_violation" not in [e["type"] for e in events]
    assert out.status == "success"


# ---- node_file 的 env ----

def test_node_file_env_reaches_child_and_digest(tmp_path, repo, write_loop):
    loops = tmp_path / "loops"
    loops.mkdir(exist_ok=True)
    (loops / "show_env.py").write_text("import json,os,sys\njson.load(sys.stdin)\n"
                                       "print(json.dumps({'token': os.environ.get('MY_TOKEN')}))\n")
    (loops / "show_env.node.yaml").write_text(
        "node_id: show_env\ncommand:\n  argv: [python3, show_env.py]\ninput: json_stdin\noutput: json_stdout\n"
        "timeout_seconds: 30\nenv: [MY_TOKEN]\noutput_schema: {type: object}\n")
    loop = {"schema": "pulseloop.loop/2", "name": "envy",
            "nodes": {"show": {"kind": "program", "params": {"node_file": "show_env.node.yaml"}}}, "edges": []}
    path = write_loop(loop)
    digests = []
    for rid, token in (("r1", "secret-token-123"), ("r2", "secret-token-456")):
        out = asyncio.run(run(path, _opts(tmp_path, run_id=rid, env={"PATH": os.environ["PATH"], "MY_TOKEN": token})))
        assert out.status == "success"
        events = read_events(out.run_dir)
        result = next(e for e in events if e["type"] == "node_finished")["payload"]["result"]
        assert result["output"] == {"token": digest(token)}   # 到了子进程，输出里脱敏
        assert token not in json.dumps(events, ensure_ascii=False)
        digests.append(next(e for e in events if e["type"] == "node_started")["payload"]["input_digest"])
    assert digests[0] != digests[1]   # env 值进了输入身份


# ---- simulate 按有效输入展开模板 ----

def test_simulate_reports_template_on_skipped_input():
    loop = {"schema": "pulseloop.loop/2", "name": "tpl",
            "nodes": {"a": {"kind": "program", "params": {"argv": ["true"]}, "timeout_seconds": 5},
                      "b": {"kind": "program", "params": {"argv": ["true"]}, "timeout_seconds": 5},
                      "c": {"kind": "notify", "params": {"message": "结果 {{inputs.b.x}}"}, "join": "any"}},
            "edges": [{"from": "a", "to": "b", "when": {"field": "found", "equals": True}},
                      {"from": "a", "to": "c", "when": {"else": True}}, {"from": "b", "to": "c"}]}
    assert types.validate("loop", loop) == []
    out = asyncio.run(simulate(loop, outputs={"a": {"found": False}, "b": {"x": 1}}))
    assert out.status == "invalid"
    assert out.errors[0]["code"] == "SKIPPED_ANCESTOR_REF"
    fine = asyncio.run(simulate(loop, outputs={"a": {"found": True}, "b": {"x": 1}}))
    assert fine.status == "invalid" and fine.errors[0]["code"] == "SKIPPED_ANCESTOR_REF"


# ---- 接管旧运行目录：resume(history=True) ----

def test_resume_with_history_replays_then_continues(tmp_path, repo, fake_dsh, write_loop):
    first = asyncio.run(run(write_loop(small_loop("write:notes.txt write:src/a.py")), _opts(tmp_path)))
    old = len(read_events(first.run_dir))
    seen = []
    out = asyncio.run(resume(first.run_dir, {"action": "allow", "by": "demo-user"}, history=True,
                             hooks=Hooks(on_event=lambda e, s: seen.append((e["seq"], e["type"], s.last_seq)))))
    assert out.status == "success"
    total = len(read_events(first.run_dir))
    assert [x[0] for x in seen] == list(range(1, total + 1))          # 先灌历史，再接新事件，seq 连续
    assert all(seq == last for seq, _, last in seen)                 # 每条带的是折叠到它为止的状态
    assert seen[old][1] == "run_started"


# ---- select_frontier：每条候选支线一个选项 ----

def test_select_frontier_options_per_branch(tmp_path, repo, fake_dsh, write_loop):
    loop = small_loop("write:src/a.py")
    loop["iteration"] = {"max_rounds": 2, "select": "ask"}
    first = asyncio.run(run(write_loop(loop), _opts(tmp_path)))
    assert first.status == "paused" and first.pause["reason"] == "select_frontier"
    assert first.pause["options"] == [{"key": "1", "label": "main", "action": "select"},
                                      {"key": "s", "label": "停止运行", "action": "stop"}]
    opt = first.pause["options"][0]
    out = asyncio.run(resume(first.run_dir, {"action": opt["action"], "selection": [opt["label"]], "by": "demo-user"}))
    assert out.status == "success"
    rounds = [e for e in read_events(first.run_dir) if e["type"] == "round_started"]
    assert [(r["round"], r["branch"]) for r in rounds] == [(1, "main"), (2, "main")]


@pytest.mark.parametrize("count", [3, 12, 40])
def test_select_frontier_multiple_branches_resume_selected(tmp_path, repo, fake_dsh, write_loop, count, capsys):
    import shlex
    from pulseloop.kernel import events as E
    from pulseloop.interfaces.cli import _after_run
    loop = small_loop("write:src/a.py")
    loop["iteration"] = {"max_rounds": 2, "select": "ask"}
    opts = RunOptions(repo=repo, run_root=tmp_path / "run root", run_id="r1")
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(loop), opts, hooks=_crash_on("decision")))
    run_dir = tmp_path / "run root" / "runs" / loop["name"] / "r1"
    # 用真实日志构造多支线前沿，随后走正常 resume 和暂停选项。
    with Store.open(run_dir) as store:
        commit = store.state.rounds[-1]["commit"]
        for branch in [f"b{i}" for i in range(1, count)]:
            store.append(E.branch_created(run_id="r1", ts="2026-10-09T22:00:00Z", round=1,
                                          branch=branch, from_branch="main", commit=commit))
    paused = asyncio.run(resume(run_dir))
    assert paused.status == "paused"
    choices = [o for o in paused.pause["options"] if o["action"] == "select"]
    assert [o["label"] for o in choices] == list(paused.pause["frontier"]) == ["main", *[f"b{i}" for i in range(1, count)]]
    assert len({o["key"] for o in paused.pause["options"]}) == count + 1
    assert [o["command"] for o in _after_run(run_dir, paused.pause) if "--select" in o["command"]] == [
        f"resume {shlex.quote(str(run_dir))} --action select --pause-seq {paused.pause['seq']} --select {o['label']}" for o in choices]
    from pulseloop.interfaces import cli as C
    chosen = choices[-1]['label']
    command = next(n['command'] for n in _after_run(run_dir, paused.pause) if n['why'] == chosen)
    assert C.main(shlex.split(command)) == 0
    done = json.loads(capsys.readouterr().out)['result']
    assert done['status'] == 'success'
    rounds = [e for e in read_events(run_dir) if e["type"] == "round_started"]
    assert [(e["round"], e["branch"]) for e in rounds] == [(1, "main"), (2, chosen)]


def test_half_boundary_answer_cannot_refresh_away_external_drift(tmp_path, repo, fake_dsh, write_loop):
    first = asyncio.run(run(write_loop(small_loop("write:notes.txt write:src/a.py")), _opts(tmp_path)))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(resume(first.run_dir, {"action": "revert_files", "by": "test"}, hooks=_crash_on("human_action")))
    (first.run_dir / "workspace/forbidden.txt").write_text("unreviewed during recovery")
    out = asyncio.run(resume(first.run_dir))
    assert out.status == "failure"
    events = read_events(first.run_dir)
    violations = [e for e in events if e["type"] == "boundary_violation"]
    assert len(violations) == 2  # 原节点越界，加恢复发现的候选漂移
    assert violations[-1]["payload"]["violations"] == [
        {"rule": "write_paths", "path": "forbidden.txt", "action": "flagged"}]
    finished = next(e["payload"] for e in events if e["type"] == "round_finished")
    assert finished["outcome"] == "failure" and not finished["accepted"]
    assert not any(e["type"] == "published" for e in events)

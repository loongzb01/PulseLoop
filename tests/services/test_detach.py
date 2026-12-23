"""services.detach 与 resume.record_answer（long-runs）：运行器是独立进程，回答由起它的一方先写进日志。"""
import asyncio
import json
import sys

import pytest

from pulseloop.services import detach
from pulseloop.services.inspect import inspect
from pulseloop.services.progress import HANDOFF, progress
from pulseloop.services.resume import record_answer, resume
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import hold_until_released, read_events, release

pytestmark = pytest.mark.integration


def gate_loop(seconds=0, gate=None):
    """work 默认睡 seconds 秒；给 gate（放行文件路径）时改成等放行文件出现才继续（W3）。"""
    code = "import json, time; time.sleep(%d); print(json.dumps({'summary': 'ok'}))" % seconds
    argv = [sys.executable, "-c", code]
    if gate:
        argv = [sys.executable, "-c", hold_until_released() + "import json; print(json.dumps({'summary': 'ok'}))", str(gate)]
    return {"schema": "pulseloop.loop/2", "name": "gated", "nodes": {
        "work": {"kind": "program", "timeout_seconds": 60, "params": {"argv": argv}},
        "approve": {"kind": "gate", "params": {"mode": "human", "reason": "merge_review", "prompt": "放行吗"},
                    "ends": "success"}},
        "edges": [{"from": "work", "to": "approve"}]}


def paused_run(write_loop, repo, tmp_path):
    out = asyncio.run(run(write_loop(gate_loop()), RunOptions(repo=repo, run_root=tmp_path / "root", run_id="p1")))
    assert out.status == "paused"
    return out


def test_record_answer_writes_then_runner_completes_from_log(write_loop, repo, tmp_path):
    out = paused_run(write_loop, repo, tmp_path)
    seq = out.pause["seq"]
    stale, _ = asyncio.run(record_answer(out.run_dir, {"action": "approve", "by": "人", "pause_seq": seq + 1}))
    assert stale.errors[0]["code"] == "STALE_ANSWER"
    assert read_events(out.run_dir)[-1]["seq"] == seq   # 坏回答一条都不写
    result, passed = asyncio.run(record_answer(out.run_dir, {"action": "approve", "by": "人", "pause_seq": seq}))
    assert result is None and passed is None
    last = read_events(out.run_dir)[-1]
    assert last["type"] == "human_action" and last["payload"]["action"] == "approve"
    p = progress(out.run_dir)   # F-05：回答已落盘、运行器未接手是 running，同一个说法；回答记录在折叠后的暂停里
    assert p["status"] == "running" and p["pause"] is None and HANDOFF in p["tail"][-1] and not detach.settled(p)
    assert asyncio.run(inspect(out.run_dir)).data["summary"]["pause"]["answer"] == "approve"
    done = asyncio.run(resume(out.run_dir))   # 运行器做的事：不带回答，按"答了一半"补齐
    assert done.status == "success"
    types = [e["type"] for e in read_events(out.run_dir)[seq:]]
    assert types[:3] == ["human_action", "run_started", "resumed"] and types[-1] == "run_finished"


def test_record_answer_note_and_plain_keep_pause_without_runner(write_loop, repo, tmp_path):
    out = paused_run(write_loop, repo, tmp_path)
    note, passed = asyncio.run(record_answer(out.run_dir, {"action": "note", "by": "人", "note": "等等"}))
    assert note.status == "paused" and passed is None
    assert read_events(out.run_dir)[-1]["payload"]["note"] == "等等"
    plain, passed = asyncio.run(record_answer(out.run_dir, None))
    assert plain.status == "paused" and passed is None
    missing, _ = asyncio.run(record_answer(tmp_path / "nope", None))
    assert missing.errors[0]["code"] == "RUN_DIR_MISSING"


def test_spawned_runner_runs_to_pause_and_reports_outcome(write_loop, repo, tmp_path):
    root = tmp_path / "root"
    run_dir = root / "runs" / "gated" / "s1"
    gate = tmp_path / "release"
    sp = detach.spawn(run_dir, {"op": "run", "loop": str(write_loop(gate_loop(gate=gate))), "repo": str(repo),
                                "run_root": str(root), "run_id": "s1", "vars": {}, "cleanup": False})
    assert (root / ".gitignore").read_text() == "*\n"   # 先于 runner.log 写好，仓库不脏
    release(gate)   # 起跑后的检查在运行器还在跑时做完了——放行
    got = asyncio.run(detach.until_stop(run_dir, 0, 60, sp))
    assert got["progress"]["status"] == "paused"
    assert asyncio.run(detach.until_stop(run_dir, 0, 5, sp))["exited"]
    outcome = detach.outcome_of(sp)
    assert outcome["status"] == "paused" and outcome["run_dir"] == str(run_dir.resolve())
    assert not detach.alive(run_dir)
    # 第二次起跑：结果行按 log_offset 只认这一次的
    again = detach.spawn(run_dir, {"op": "resume", "run_dir": str(run_dir), "answer": None, "cleanup": False})
    assert again.log_offset > 0
    asyncio.run(detach.until_stop(run_dir, 0, 30, again))
    again.proc.wait(60)
    assert detach.outcome_of(again)["status"] == "paused"
    assert (run_dir / detach.RUNNER_LOG).read_text().count(detach.OUTCOME) == 2


def test_spawn_failure_before_first_event_leaves_nothing(write_loop, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    root = plain / ".pulseloop"
    run_dir = root / "runs" / "gated" / "f1"
    sp = detach.spawn(run_dir, {"op": "run", "loop": str(write_loop(gate_loop())), "repo": str(plain),
                                "run_root": str(root), "run_id": "f1", "vars": {}, "cleanup": True})
    got = asyncio.run(detach.until_stop(run_dir, 0, 30, sp))
    assert got["exited"] and got["progress"] is None
    assert got["outcome"]["status"] == "invalid" and got["outcome"]["errors"][0]["code"] == "BAD_REPO"
    detach.discard_if_unused(sp)
    assert list(plain.iterdir()) == []


def test_second_runner_on_same_dir_reports_locked(write_loop, repo, tmp_path):
    root = tmp_path / "root"
    run_dir = root / "runs" / "gated" / "l1"
    gate = tmp_path / "release"
    first = detach.spawn(run_dir, {"op": "run", "loop": str(write_loop(gate_loop(gate=gate))), "repo": str(repo),
                                   "run_root": str(root), "run_id": "l1", "vars": {}, "cleanup": False})
    asyncio.run(detach.until_stop(run_dir, 0, 0, first, first_event=30))
    assert detach.alive(run_dir)
    second = detach.spawn(run_dir, {"op": "resume", "run_dir": str(run_dir), "answer": None, "cleanup": False})
    second.proc.wait(60)
    assert detach.outcome_of(second)["errors"][0]["code"] == "RUN_DIR_LOCKED"
    release(gate)   # 锁冲突观察完了——放行让第一个跑到暂停
    assert asyncio.run(detach.until_stop(run_dir, 0, 60, first))["progress"]["status"] == "paused"
    first.proc.wait(60)
    assert json.loads(json.dumps(detach.outcome_of(first)))["status"] == "paused"


@pytest.mark.parametrize("with_handle", [False, True])
def test_until_stop_waits_for_paused_runner_to_release_lock(write_loop, repo, tmp_path, with_handle):
    """暂停事件已可见，故意延后进程退出及锁释放。"""
    import subprocess

    out = paused_run(write_loop, repo, tmp_path)
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, sys; "
         "lock = open(sys.argv[1], 'w'); fcntl.flock(lock, fcntl.LOCK_EX); "
         "print('locked', flush=True); sys.stdin.readline()",
         str(out.run_dir / detach.RUNNER_LOCK)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout.readline() == b"locked\n"
        sp = detach.Spawned(out.run_dir, child) if with_handle else None

        async def check():
            waiting = asyncio.create_task(detach.until_stop(out.run_dir, 0, 5, sp))
            await asyncio.sleep(0)
            assert not waiting.done()
            child.stdin.close()
            got = await asyncio.wait_for(waiting, 5)
            assert got["progress"]["status"] == "paused"
            assert got["exited"] and not detach.alive(out.run_dir)

        asyncio.run(check())
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        child.stdin.close()
        child.stdout.close()


def _unused_spawn(root):
    failed = root / "runs" / "bad" / "r1"
    failed.mkdir(parents=True)
    ignore = root / ".gitignore"
    ignore.write_bytes(b"*\n")
    return detach.Spawned(failed, None, created=[root, root / "runs", failed.parent, failed, ignore])


def test_discard_keeps_ignore_when_parent_prevents_reclaim(tmp_path):
    parent = tmp_path / "parent"
    root = parent / "root"
    sp = _unused_spawn(root)
    parent.chmod(0o555)
    try:
        detach.discard_if_unused(sp)
        assert root.is_dir()
        assert (root / ".gitignore").read_bytes() == b"*\n"
        assert not sp.run_dir.exists()
    finally:
        parent.chmod(0o755)


@pytest.mark.parametrize("foreground", [False, True])
def test_new_spawn_reclaims_current_root_after_cleanup_check(tmp_path, repo, write_loop, monkeypatch, foreground):
    import select
    import subprocess

    root = repo / ".pulseloop"
    old = _unused_spawn(root)
    good = root / "runs" / "gated" / "new"
    request = {"op": "run", "loop": str(write_loop(gate_loop())), "repo": str(repo),
               "run_root": str(root), "run_id": "new"}
    code = """
import fcntl, json, sys
from pulseloop.services import detach
lock = fcntl.flock
first = True

def announce(fd, operation):
    global first
    if first:
        first = False
        try:
            lock(fd, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            print("blocked", flush=True)
        else:
            raise AssertionError("cleanup released the root before retirement")
    return lock(fd, operation)

fcntl.flock = announce
request = json.loads(sys.argv[2])
if sys.argv[3] == "foreground":
    import asyncio
    from pulseloop.services.run import RunOptions, run
    options = RunOptions(repo=request["repo"], run_root=request["run_root"], run_id=request["run_id"])
    assert asyncio.run(run(request["loop"], options)).status == "paused"
else:
    spawned = detach.spawn(sys.argv[1], request)
    spawned.proc.wait(timeout=60)
    assert detach.outcome_of(spawned)["status"] == "paused"
"""
    retire = detach._retire_ignored_root
    child = None

    def start_competitor(path, ignore):
        nonlocal child
        mode = "foreground" if foreground else "detached"
        child = subprocess.Popen([sys.executable, "-c", code, str(good), json.dumps(request), mode],
                                 stdout=subprocess.PIPE, text=True)
        assert select.select([child.stdout], [], [], 15)[0]
        assert child.stdout.readline() == "blocked\n"
        # The new process opened the inode after the empty-root check. Its claim is still blocked.
        assert not good.exists()
        retire(path, ignore)

    monkeypatch.setattr(detach, "_retire_ignored_root", start_competitor)
    try:
        detach.discard_if_unused(old)
        assert child is not None and child.wait(timeout=65) == 0
        assert not old.run_dir.exists()
        assert (root / ".gitignore").read_bytes() == b"*\n"
        assert progress(good)["status"] == "paused"
    finally:
        if child is not None:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            child.stdout.close()

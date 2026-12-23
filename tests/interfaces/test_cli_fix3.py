"""bughunt3-cli 报告（docs/audits/2026-10-29-bughunt-retry/cli/report.md）里落在 CLI 的修复，复现命令照报告：
C1 stop 定局后清工作树与 pl/ 分支（前台与 --detach）、C2 仓库被删后 --detach 不塞 traceback、C3 回答写进日志但运行器没起来、
C4 两个 --detach 几乎同时（共用 runner.log 里只认自己 pid 的行）、C8 ~ 展开三处一致、C9 未知开关后面的目录保留、C10 --pause_seq 这类拼法按选项报、
C11 CLI 侧 BAD_ANSWER 带 fix、C13 刚答完 stop 不返回 paused、C14 gc/executors 响应直接过契约、C17 gc 的 stderr 计数、
C18 定局后的留言/回答报 RUN_FINISHED、S3 run 组其它命令的 UNKNOWN_OPTION fix 是完整命令（以 -- 开头的值并成 --opt=值）。零模型调用。"""
import asyncio
import fcntl
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pulseloop.interfaces import cli as C
from pulseloop.kernel import types
from pulseloop.services import detach
from tests.interfaces.test_detached_runs import publish_loop, wait_until
from tests.services.services_helpers import git, hold_until_released, release, repo  # noqa: F401

pytestmark = pytest.mark.integration


def errors(done, code=1):
    assert done.code == code, (done.code, done.json, done.stderr)
    assert types.validate("response", done.json) == [], done.json
    return done.json["errors"]


def paused(cli, repo, path, run_id, **kw):
    done = cli("run", "--loop", path, "--repo", repo, "--run-id", run_id, "--wait", cwd=repo, **kw)
    assert done.code == 0 and done.json["result"]["status"] == "paused", (done.json, done.stderr)
    return Path(done.json["result"]["run_dir"]), done.json["result"]["pause"]["seq"]


def settled(run_dir, seconds=60):
    assert wait_until(lambda: not detach.alive(run_dir), seconds)


def no_leftovers(repo, run_dir):
    assert len(git(repo, "worktree", "list").splitlines()) == 1, git(repo, "worktree", "list")
    assert git(repo, "branch", "--list", "pl/*") == ""
    assert not (run_dir / "workspace").exists()


# ---- C1 ----

@pytest.mark.parametrize("mode", ["foreground", "detach"])
def test_stop_cleans_worktree_and_branch(cli, repo, tmp_path, mode):
    path = publish_loop(tmp_path, seconds=0)
    run_dir, seq = paused(cli, repo, path, f"s-{mode}")
    assert (run_dir / "workspace").is_dir() and git(repo, "branch", "--list", "pl/*")
    args = ["resume", run_dir, "--action", "stop", "--pause-seq", seq] + (["--detach"] if mode == "detach" else [])
    done = cli(*args)
    assert done.code == 0, done.json
    settled(run_dir)
    assert cli("inspect", run_dir).json["result"]["status"] == "stopped"
    no_leftovers(repo, run_dir)


# ---- C2 ----

def test_deleted_repo_with_detach_is_an_environment_error_without_traceback(cli, repo, tmp_path):
    path = publish_loop(tmp_path, seconds=0)
    root = tmp_path / "root"
    done = cli("run", "--loop", path, "--repo", repo, "--run-root", root, "--run-id", "r4", "--wait", cwd=tmp_path)
    run_dir, seq = Path(done.json["result"]["run_dir"]), done.json["result"]["pause"]["seq"]
    shutil.rmtree(repo)
    for extra in (["--detach"], []):
        [e] = errors(cli("resume", run_dir, "--action", "approve", "--pause-seq", seq, *extra, cwd=tmp_path))
        assert e["code"] == "WORKSPACE_MISSING"
        assert "指向的仓库" in e["message"] and str(repo) in e["message"] and "已不存在" in e["message"]
        assert "Traceback" not in e["message"] and "RuntimeFailure" not in e["message"]
        assert "新运行目录重新 run" in e["hint"]
    assert not (run_dir / detach.RUNNER_LOG).exists()


def test_runner_that_dies_at_start_reports_log_path_and_last_line(cli, repo, tmp_path, monkeypatch, capsys):
    """起跑即退出：message 只给 runner.log 位置和最后一行，不塞整段 traceback。"""
    path = publish_loop(tmp_path, seconds=0)
    run_dir, seq = paused(cli, repo, path, "die")
    real_spawn = detach.spawn

    def crashing_spawn(d, request):
        sp = real_spawn(d, {"op": "resume", "run_dir": str(d), "answer": None, "cleanup": True})
        sp.proc.kill()
        sp.proc.wait()
        with open(d / detach.RUNNER_LOG, "ab") as log:
            log.write("Traceback (most recent call last):\n  File \"x.py\", line 1, in <module>\nRuntimeFailure: 子进程执行失败\n".encode())
        return sp
    monkeypatch.setattr(detach, "spawn", crashing_spawn)
    code = C.main(["resume", str(run_dir), "--action", "approve", "--pause-seq", str(seq), "--detach"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and out["errors"][0]["code"] == "EXCEPTION", out
    msg = out["errors"][0]["message"]
    assert msg == f"运行器起跑即退出；输出在 {run_dir / detach.RUNNER_LOG}，最后一行：RuntimeFailure: 子进程执行失败"
    assert "Traceback" not in msg


# ---- C3 ----

def test_recorded_answer_with_unstartable_runner_is_explained(cli, repo, tmp_path):
    path = publish_loop(tmp_path, seconds=0)
    run_dir, seq = paused(cli, repo, path, "r2")
    (run_dir / detach.RUNNER_LOG).mkdir()
    done = cli("resume", run_dir, "--action", "approve", "--pause-seq", seq, "--detach")
    [e] = errors(done)
    tail = json.loads((run_dir / "events.jsonl").read_text().splitlines()[-1])
    assert tail["type"] == "human_action" and tail["payload"]["action"] == "approve"
    assert e["code"] == "RUNNER_NOT_STARTED"
    assert e["message"].startswith(f"回答已记录在日志里（第 {tail['seq']} 号事件），但运行器没起来：")
    assert e["fix"] == f"resume {shlex.quote(str(run_dir))} --detach" and "runner.log" in e["hint"]
    assert done.json["summary"] == {"nodes": 2, "edges": 1, "valid": True, "unreachable": []}   # 实际 loop，不是全 0
    (run_dir / detach.RUNNER_LOG).rmdir()
    again = cli("resume", run_dir, "--detach")
    assert again.code == 0 and again.json["result"]["status"] in ("running", "success"), again.json
    settled(run_dir)
    assert git(repo, "show", "main:out.txt") == "done"
    no_leftovers(repo, run_dir)


# ---- C4 ----

def test_detach_whose_runner_loses_the_lock_reports_locked(cli, repo, tmp_path, monkeypatch, capsys):
    """真实形状（审计复核）：runner.log 是同一运行目录所有运行器共用的。赢家运行器持锁，并在这次的 log_offset 之后写了
    LOCKED <它的 pid> 与它的成功结果行；这次起的运行器 3 秒后以 RUN_DIR_LOCKED 退出。CLI 只认这次子进程 pid 的行，
    报 RUN_DIR_LOCKED、不带 pid。测试进程持锁扮演赢家；until_stop 假装看到了赢家写的新事件。"""
    path = publish_loop(tmp_path, seconds=0)
    run_dir, seq = paused(cli, repo, path, "race")
    winner = os.getpid()   # 不是这次起的子进程
    real_spawn, spawned = detach.spawn, []

    def spawn_then_winner_writes(d, request):
        sp = real_spawn(d, request)
        spawned.append(sp)
        with open(Path(d) / detach.RUNNER_LOG, "a", encoding="utf-8") as f:
            f.write(f"{detach.LOCKED}{winner}\n")
            f.write(detach.OUTCOME + json.dumps({"status": "success", "run_dir": str(run_dir), "errors": [],
                                                 "warning": None, "pid": winner}) + "\n")
        return sp

    async def saw_someone_elses_event(d, since, wait, sp=None, *, after=None, first_event=0.0):
        return {"progress": {"status": "running", "seq": (after or 0) + 5, "lines": [], "pause": None}, "exited": False, "outcome": None}

    fd = os.open(run_dir / detach.RUNNER_LOCK, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        monkeypatch.setattr(detach, "alive", lambda d: False)   # 探测窗口：两个 CLI 都没看到对方
        monkeypatch.setattr(detach, "spawn", spawn_then_winner_writes)
        monkeypatch.setattr(detach, "until_stop", saw_someone_elses_event)
        code = C.main(["resume", str(run_dir), "--action", "approve", "--pause-seq", str(seq), "--detach"])
        out = json.loads(capsys.readouterr().out)
    finally:
        os.close(fd)
    assert code == 1 and out["errors"][0]["code"] == "RUN_DIR_LOCKED", out
    assert out["errors"][0]["fix"] == f"inspect {shlex.quote(str(run_dir))}" and out["errors"][0]["hint"] == "等那个运行器停下再 resume"
    assert "pid" not in json.dumps(out)
    [sp] = spawned
    assert not detach.claimed_lock(sp)
    own = detach.outcome_of(sp)
    assert own["errors"][0]["code"] == "RUN_DIR_LOCKED" and own["pid"] == sp.pid != winner


def event_counts(run_dir, *types_):
    events = [json.loads(l) for l in (run_dir / "events.jsonl").read_text().splitlines() if l.strip()]
    return {t: sum(1 for e in events if e["type"] == t) for t in types_}, events


def answered_once_published_once(run_dir):
    """两个 --detach 争同一个暂停时的不变量：回答只记一次、只恢复一次、只发布一次、只定局一次且为 success。"""
    counts, events = event_counts(run_dir, "human_action", "resumed", "published", "run_finished")
    assert counts == {"human_action": 1, "resumed": 1, "published": 1, "run_finished": 1}, counts
    assert next(e for e in events if e["type"] == "run_finished")["payload"]["status"] == "success"


def detach_argv(run_dir, seq):
    return [sys.executable, "-m", "pulseloop.interfaces.cli", "resume", str(run_dir), "--action", "approve",
            "--pause-seq", str(seq), "--detach"]


def cli_env():
    return {**os.environ, "PYTHONPATH": str(Path(C.__file__).resolve().parents[2])}


@pytest.mark.parametrize("gap", [0.0, 0.05, 0.1])
def test_two_simultaneous_detaches_agree_on_one_runner(cli, repo, tmp_path, gap):
    """审计复核 race3 的形状：两次 resume --detach 相隔 gap 秒，回答只记一次、只发布一次，两个调用方的结果互不矛盾。
    落败的一方只有两种合法结果：RUN_DIR_LOCKED（没起运行器，不带 pid）；或者 ok 且 status=success——赢家已经定局放锁，
    它起的运行器拿到锁时打开的是终态目录（P4 之后 git 变快，这种时序常见；2026-11-12 P2 修订）。
    "恰好一个 RUN_DIR_LOCKED"的形状由下面不靠时序的 test_second_detach_while_first_runner_holds_lock_is_locked 钉住。"""
    path = publish_loop(tmp_path, seconds=0)
    run_dir, seq = paused(cli, repo, path, f"race-{gap}")
    procs = []
    for k in range(2):
        if k:
            time.sleep(gap)
        procs.append(subprocess.Popen(detach_argv(run_dir, seq), cwd=tmp_path, env=cli_env(),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
    results = [json.loads(p.communicate(timeout=120)[0]) for p in procs]
    codes = sorted(r["errors"][0]["code"] if r["errors"] else "ok" for r in results)
    assert codes in (["RUN_DIR_LOCKED", "ok"], ["ok", "ok"]), results
    assert all(r["result"]["status"] in ("running", "success") for r in results if r["ok"]), results
    settled(run_dir)
    assert git(repo, "show", "main:out.txt") == "done"
    answered_once_published_once(run_dir)
    locked = [l for l in (run_dir / detach.RUNNER_LOG).read_text().splitlines() if l.startswith(detach.LOCKED)]
    if codes == ["RUN_DIR_LOCKED", "ok"]:
        winner = next(r for r in results if r["ok"])
        loser = next(r for r in results if not r["ok"])
        assert "pid" not in json.dumps(loser)
        assert locked == [f"{detach.LOCKED}{winner['result']['pid']}"], locked
    else:
        # 两个运行器先后拿到锁：先拿到的定局，后拿到的打开终态目录，它的调用方拿到 success。
        pids = {r["result"]["pid"] for r in results}
        assert len(pids) == 2 and {int(l[len(detach.LOCKED):]) for l in locked} == pids, (locked, results)
        later = int(locked[-1][len(detach.LOCKED):])
        assert next(r for r in results if r["result"]["pid"] == later)["result"]["status"] == "success", results


def slow_after_approve_loop(tmp_path, gate):
    """work → approve（merge_review）→ hold（批准之后等放行文件 gate 出现）→ 发布 main：
    批准后的运行器在 hold 期间一定还占着锁，直到测试 release(gate)。"""
    code = "import json, pathlib; pathlib.Path('out.txt').write_text('done'); print(json.dumps({'summary': 'ok'}))"
    hold = hold_until_released() + "import json; print(json.dumps({'summary': 'held'}))"
    loop = {"schema": "pulseloop.loop/2", "name": "held", "nodes": {
        "work": {"kind": "program", "timeout_seconds": 60, "params": {"argv": [sys.executable, "-c", code]}},
        "approve": {"kind": "gate", "params": {"mode": "human", "reason": "merge_review", "prompt": "发布吗"}},
        "hold": {"kind": "program", "timeout_seconds": 120, "params": {"argv": [sys.executable, "-c", hold, str(gate)]}}},
        "edges": [{"from": "work", "to": "approve"}, {"from": "approve", "to": "hold"}], "publish": {"to": "main"}}
    path = tmp_path / "held.json"
    path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    return path


def test_second_detach_while_first_runner_holds_lock_is_locked(cli, repo, tmp_path):
    """确定性（不靠时序）：第一个 --detach 起的运行器批准后的 hold 等放行文件，一直占着 runner.lock；
    这时第二个 --detach 必是 RUN_DIR_LOCKED、响应里没有 pid，日志里回答只有一条（2026-11-12 P2 修订）。"""
    gate = tmp_path / "release"
    path = slow_after_approve_loop(tmp_path, gate)
    run_dir, seq = paused(cli, repo, path, "held")
    first = subprocess.run(detach_argv(run_dir, seq), cwd=tmp_path, env=cli_env(), capture_output=True, text=True, timeout=120)
    first = json.loads(first.stdout)
    assert first["ok"] and first["result"]["status"] == "running", first
    assert wait_until(lambda: any(l.startswith(detach.LOCKED) for l in
                                  (run_dir / detach.RUNNER_LOG).read_text().splitlines()), 30)
    second = subprocess.run(detach_argv(run_dir, seq), cwd=tmp_path, env=cli_env(), capture_output=True, text=True, timeout=120)
    second = json.loads(second.stdout)
    assert detach.alive(run_dir), "hold 还没跑完，第一个运行器应仍在"
    assert not second["ok"] and second["errors"][0]["code"] == "RUN_DIR_LOCKED", second
    assert "pid" not in json.dumps(second)
    assert event_counts(run_dir, "human_action")[0] == {"human_action": 1}
    release(gate)   # 以上都在 hold 持锁期间观察完了——放行让 hold 结束
    settled(run_dir, 120)
    answered_once_published_once(run_dir)
    locked = [l for l in (run_dir / detach.RUNNER_LOG).read_text().splitlines() if l.startswith(detach.LOCKED)]
    assert locked == [f"{detach.LOCKED}{first['result']['pid']}"], locked


def test_dash_value_after_a_known_option_is_joined_not_dropped(cli, tmp_path):
    """`resume RD --note --Foo`：--Foo 是 --note 的值；fix 写成 --note=--Foo，粘贴不会变成缺值的 --note。"""
    [e] = errors(cli("resume", tmp_path, "--note", "--Foo", "--wait"))
    assert e["code"] == "UNKNOWN_OPTION"
    assert e["fix"] == f"resume {shlex.quote(str(tmp_path))} --note=--Foo --wait"
    assert e["hint"].startswith("以 -- 开头的值写成 --note=值")
    [e] = errors(cli("resume", tmp_path, "--Foo", "--wait"))
    assert e["fix"] == f"resume {shlex.quote(str(tmp_path))} --wait" and "以 -- 开头" not in e["hint"]


# ---- C8 / C9 / C10 / C11 ----

def test_tilde_is_expanded_the_same_way_on_every_resume_path(cli, tmp_path):
    env = {"HOME": str(tmp_path)}
    messages = {errors(cli("resume", *args, env=env))[0]["message"]
                for args in (("~/nope",), ("~/nope", "--detach"), ("--run-dir", "~/nope"))}
    assert messages == {f"运行目录 {tmp_path / 'nope'} 不存在"}


def test_unknown_switch_followed_by_an_existing_directory_keeps_it(cli, tmp_path):
    [e] = errors(cli("resume", "--verbose", tmp_path, "--wait"))
    assert e["code"] == "UNKNOWN_OPTION" and e["fix"] == f"resume {shlex.quote(str(tmp_path))} --wait"
    assert "运行目录 --wait" not in e["fix"]


@pytest.mark.parametrize("args,near", [(("--pause_seq", "3"), "--pause-seq"), (("--Wait",), "--wait"), (("--bogus_opt", "1"), None)])
def test_option_like_words_are_unknown_options_with_a_spelling_hint(cli, tmp_path, args, near):
    [e] = errors(cli("resume", tmp_path, *args))
    assert e["code"] == "UNKNOWN_OPTION" and f"没有选项 {args[0]}" in e["message"]
    assert e["fix"] == f"resume {shlex.quote(str(tmp_path))}"
    assert (f"是不是 {near}？" in e["hint"]) is (near is not None)
    assert "[" not in e["fix"]


def test_cli_side_bad_answer_has_inspect_fix(cli, tmp_path):
    [e] = errors(cli("resume", tmp_path, "--by", "x"))
    assert e["code"] == "BAD_ANSWER" and e["fix"] == f"inspect {shlex.quote(str(tmp_path))}" and e["hint"] == "看当前暂停的选项再回答"


# ---- C13 / C18 ----

def test_detach_stop_never_returns_paused(cli, repo, tmp_path):
    path = publish_loop(tmp_path, seconds=0)
    run_dir, seq = paused(cli, repo, path, "c13")
    done = cli("resume", run_dir, "--action", "stop", "--pause-seq", seq, "--detach")
    assert done.code == 0 and done.json["result"]["status"] == "stopped", done.json
    settled(run_dir)
    # 定局后：留言 / 不带 --pause-seq 的回答都报 RUN_FINISHED 且日志不变（前台与 --detach 一致）
    log = (run_dir / "events.jsonl").read_bytes()
    for args in (("--note", "hi", "--detach"), ("--note", "hi"), ("--action", "approve"), ("--action", "approve", "--detach")):
        [e] = errors(cli("resume", run_dir, *args))
        assert e["code"] == "RUN_FINISHED" and "未记录" in e["message"] and e["fix"] == f"inspect {shlex.quote(str(run_dir))}"
    assert (run_dir / "events.jsonl").read_bytes() == log
    assert cli("resume", run_dir).json["result"]["status"] == "stopped"   # 不带回答：原样返回终态


def test_detach_waits_for_the_event_after_run_started(cli, repo, tmp_path):
    """回答 approve 后返回的状态来自 resumed 之后，不是 run_started 时刻的 paused。"""
    path = publish_loop(tmp_path, seconds=0)   # W3：原来的 2 秒睡眠在第一次暂停之前，paused() 本来就等它跑完，无人观察"还在跑"，去掉
    run_dir, seq = paused(cli, repo, path, "c13b")
    done = cli("resume", run_dir, "--action", "approve", "--pause-seq", seq, "--detach")
    assert done.code == 0 and done.json["result"]["status"] in ("running", "success"), done.json
    types_seen = [json.loads(l)["type"] for l in (run_dir / "events.jsonl").read_text().splitlines()]
    assert types_seen.index("resumed") < len(types_seen)   # 返回时 resumed 已落盘
    settled(run_dir)


# ---- C14 / C17 ----

def test_gc_and_executors_responses_validate_without_a_summary(cli, repo, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "PULSELOOP_EXECUTORS": str(tmp_path / "none.json"), "PULSELOOP_LEDGER": str(tmp_path / "l.jsonl")}
    for done in (cli("gc", "--repo", repo, env=env), cli("gc", "--repo", tmp_path / "nope", env=env),
                 cli("executors", "status", env=env), cli("executors", "bogus", env=env), cli("gc", "--days", "x", "--repo", repo, env=env)):
        assert "summary" not in done.json
        assert types.validate("response", done.json) == [], done.json


def test_gc_stderr_has_one_count_line_and_json_is_unchanged(cli, repo, tmp_path):
    from tests.services.test_gc_services import make_run
    home = tmp_path / "home"
    home.mkdir()
    make_run(repo, "old", age=900)
    plan = cli("gc", "--repo", repo, "--keep", "0", env={"HOME": str(home)})
    assert plan.code == 0
    items = plan.json["result"]["items"]
    n = {k: sum(1 for i in items if i["action"] == k) for k in ("delete", "keep", "manual")}
    assert plan.stderr == [f"gc 清单：共 {len(items)} 项，可删 {n['delete']} 项、保留 {n['keep']} 项、{n['manual']} 项需手动处理；只列清单没有删，加 --apply 才执行"]
    assert n["delete"] >= 1
    applied = cli("gc", "--repo", repo, "--keep", "0", "--apply", env={"HOME": str(home)})
    items = applied.json["result"]["items"]
    assert applied.stderr == [f"gc 已执行：共 {len(items)} 项，已删 {sum(1 for i in items if i['action'] == 'deleted')} 项、"
                              f"保留 {sum(1 for i in items if i['action'] == 'keep')} 项、{sum(1 for i in items if i['action'] == 'manual')} 项需手动处理"]


# ---- S3 ----

def test_unknown_option_fix_is_a_complete_command_for_every_run_group_command(cli, tmp_path, repo):
    loop = publish_loop(tmp_path, seconds=0)
    [e] = errors(cli("run", "--loop", loop, "--repo", repo, "--bogus", "x", "--wait"))
    assert e["code"] == "UNKNOWN_OPTION" and e["fix"] == f"run --loop {shlex.quote(str(loop))} --repo {shlex.quote(str(repo))} --wait"
    assert "按 fix 去掉不认识的选项" in e["hint"] and "用法：" in e["hint"]
    [e] = errors(cli("gc", "--repo", repo, "--verbose"))
    assert e["fix"] == f"gc --repo {shlex.quote(str(repo))}" and "summary" not in e
    [e] = errors(cli("inspect", tmp_path, "--Foo"))
    assert e["fix"] == f"inspect {shlex.quote(str(tmp_path))}"
    [e] = errors(cli("executors", "status", "--foo"))
    assert e["fix"] == "executors status"
    [e] = errors(cli("run", "--Repo", repo, "--loop", loop))
    assert "是不是 --repo？" in e["hint"] and e["fix"] == f"run --loop {shlex.quote(str(loop))}"
    for fix in (e["fix"],):
        assert "[" not in fix and "…" not in fix

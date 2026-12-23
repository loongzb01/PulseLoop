"""bughunt3-cli 报告（docs/audits/2026-10-29-bughunt-retry/cli/report.md）里落在 services 层的修复：
C2 工作树指向的仓库没了、C5 运行目录是文件、C6 指错层级/不是 v2 目录、C7 gc --repo 坏路径、C11 坏回答的 fix/hint、
C12 executors status 没配 probe 的旧快照、C15 gc 对 v1 遗留目录的 reason、C16 explain 的 program 行、
C18 定局后的回答/留言、S2 RUN_DIR_LOCKED 的 fix、C4 共用 runner.log 里按 pid 认结果行。零模型调用：loop 只有 program 与 gate 节点。"""
import asyncio
import json
import shutil
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from pulseloop.kernel import executors as X
from pulseloop.kernel.store import Store
from pulseloop.services import detach
from pulseloop.services import executors as S
from pulseloop.services.common import run_dir_problem
from pulseloop.services.explain import explain
from pulseloop.services.gc import gc
from pulseloop.services.inspect import inspect
from pulseloop.services.resume import record_answer, resume
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import git, repo  # noqa: F401
from tests.services.test_executors_command import CONFIG, NOW, at, env, put  # noqa: F401
from tests.services.test_gc_services import make_run

pytestmark = pytest.mark.integration

PAUSE = {"schema": "pulseloop.loop/2", "name": "pause", "publish": {"to": "main"},
         "nodes": {"work": {"kind": "program", "timeout_seconds": 60, "params": {"argv": [
             sys.executable, "-c", "import json,sys; json.load(sys.stdin); open('out.txt','w').write('x'); print(json.dumps({'done': True}))"]}},
                   "approve": {"kind": "gate", "ends": "success",
                               "params": {"mode": "human", "reason": "merge_review", "prompt": "发布吗"}}},
         "edges": [{"from": "work", "to": "approve"}]}


def _opts(tmp_path, repo, run_id, **more):
    return RunOptions(repo=repo, run_root=tmp_path / "root", run_id=run_id, cleanup=True, **more)


def paused_run(tmp_path, repo, write_loop, run_id="p1"):
    out = asyncio.run(run(write_loop(PAUSE), _opts(tmp_path, repo, run_id)))
    assert out.status == "paused", out
    return Path(out.run_dir), out.pause["seq"]


def err(out):
    assert out.status == "invalid", out
    return out.errors[0]


# ---- C2 ----

def test_deleted_repo_is_workspace_missing_not_exception(tmp_path, repo, write_loop):
    """暂停期间仓库目录被删：工作树的 .git 指针还在，但它指向的仓库没了。前台与 record_answer 都分类成 WORKSPACE_MISSING，
    message 写明是哪个仓库，不写回答、不炸 RuntimeFailure。"""
    run_dir, seq = paused_run(tmp_path, repo, write_loop)
    log = (run_dir / "events.jsonl").read_bytes()
    shutil.rmtree(repo)
    answer = {"action": "approve", "by": "t", "pause_seq": seq}
    for out in (asyncio.run(resume(run_dir, answer, options=RunOptions(cleanup=True))),
                asyncio.run(record_answer(run_dir, answer, options=RunOptions(cleanup=True)))[0],
                asyncio.run(resume(run_dir))):
        e = err(out)
        assert e["code"] == "WORKSPACE_MISSING"
        assert "指向的仓库" in e["message"] and str(repo) in e["message"] and "已不存在" in e["message"]
        assert "新运行目录重新 run" in e["hint"]
    assert (run_dir / "events.jsonl").read_bytes() == log   # 回答没写进日志


def test_deleted_repo_after_recorded_answer_says_the_answer_is_in_the_log(tmp_path, repo, write_loop):
    """回答先落盘（运行器还没接上），然后仓库被删：WORKSPACE_MISSING 的 message 把"回答已写进日志"说出来。"""
    run_dir, seq = paused_run(tmp_path, repo, write_loop)
    got, passed = asyncio.run(record_answer(run_dir, {"action": "approve", "by": "t", "pause_seq": seq}))
    assert got is None and passed is None                    # 回答已写进日志，交运行器接着跑
    shutil.rmtree(repo)
    e = err(asyncio.run(resume(run_dir)))
    assert e["code"] == "WORKSPACE_MISSING"
    assert f"第 {seq} 号暂停的回答（批准" in e["message"] and "已写进日志" in e["message"]


# ---- C5 / C6 ----

def test_run_dir_that_is_a_file_names_its_directory(tmp_path, repo, write_loop):
    run_dir, _ = paused_run(tmp_path, repo, write_loop)
    for out in (asyncio.run(resume(run_dir / "events.jsonl")), asyncio.run(inspect(run_dir / "events.jsonl"))):
        e = err(out)
        assert e["code"] == "RUN_DIR_NOT_DIR"
        assert e["message"] == f"{run_dir / 'events.jsonl'} 是文件不是目录，运行目录是它所在的 {run_dir}"
        assert e["fix"] == f"inspect {run_dir}"


def test_wrong_level_and_v1_directories_are_not_run_dirs(tmp_path, repo, write_loop):
    run_dir, _ = paused_run(tmp_path, repo, write_loop, "p1")
    other, _ = paused_run(tmp_path, repo, write_loop, "p2")
    loop_level, runs_level, root = run_dir.parent, run_dir.parent.parent, run_dir.parent.parent.parent
    # runs/<loop>：列出其中的运行 id，fix 指向其中一个运行
    e = err(asyncio.run(resume(loop_level)))
    assert e["code"] == "NOT_RUN_DIR" and f"是 runs/{loop_level.name} 这一级" in e["message"]
    assert "p1" in e["message"] and "p2" in e["message"] and e["fix"] in (f"inspect {run_dir}", f"inspect {other}")
    assert "损坏" not in e["message"] and "run --loop loop.json" not in e["fix"]
    # runs/：列 loop 名
    e = err(asyncio.run(inspect(runs_level)))
    assert e["code"] == "NOT_RUN_DIR" and "是 runs/ 这一级" in e["message"] and "pause" in e["message"] and e["fix"] == ""
    # Store root
    e = err(asyncio.run(resume(root)))
    assert e["code"] == "NOT_RUN_DIR" and "Store root" in e["message"]
    # v1 遗留目录：有别的文件、三个必需文件一个都没有
    v1 = tmp_path / ".pulseloop" / "runs" / "run-20260713T071748Z-219f8c75"
    v1.mkdir(parents=True)
    (v1 / "state.json").write_text("{}")
    e = err(asyncio.run(resume(v1)))
    assert e["code"] == "NOT_RUN_DIR" and "不是 v2 运行目录（缺 loop.json、events.jsonl、origin.json）" in e["message"]
    assert "v1" in e["hint"] and e["fix"] == ""
    # 只缺一部分仍是损坏（原语义不变）
    (run_dir / "origin.json").unlink()
    assert err(asyncio.run(resume(run_dir)))["code"] == "RUN_DIR_CORRUPT"
    # 空目录：不是 v2 运行目录
    empty = tmp_path / "empty"
    empty.mkdir()
    assert run_dir_problem(empty).errors[0]["code"] == "NOT_RUN_DIR"


# ---- C7 ----

def test_gc_bad_repo_paths_are_told_apart(tmp_path):
    missing = err(asyncio.run(gc(tmp_path / "nope")))
    assert missing["code"] == "BAD_REPO" and missing["message"] == f"--repo 目录 {tmp_path / 'nope'} 不存在" and missing["hint"]
    plain = tmp_path / "plain"
    plain.mkdir()
    not_git = err(asyncio.run(gc(plain)))
    assert not_git["code"] == "BAD_REPO" and "不是 git 仓库" in not_git["message"] and str(plain) in not_git["message"]
    f = tmp_path / "loop.json"
    f.write_text("{}")
    is_file = err(asyncio.run(gc(f)))
    assert is_file["code"] == "BAD_REPO" and "是文件不是目录" in is_file["message"] and is_file["fix"] == f"gc --repo {tmp_path}"
    assert "子进程执行失败" not in missing["message"] + not_git["message"] + is_file["message"]


# ---- C11 / S2 / C18 ----

def test_bad_answers_from_services_carry_inspect_fix_and_hint(tmp_path, repo, write_loop):
    run_dir, seq = paused_run(tmp_path, repo, write_loop)
    log = (run_dir / "events.jsonl").read_bytes()
    cases = [({"action": "select", "by": "t", "pause_seq": seq}, "BAD_ANSWER", "选项里没有 select"),
             ({"pause_seq": seq}, "BAD_ANSWER", "answer 必须有 action 和 by"),
             ({"action": "approve", "by": "t", "pause_seq": seq + 1}, "STALE_ANSWER", "已过期")]
    for answer, code, text in cases:
        for out in (asyncio.run(resume(run_dir, answer)), asyncio.run(record_answer(run_dir, answer))[0]):
            e = err(out)
            assert e["code"] == code and text in e["message"], e
            assert e["fix"] == f"inspect {run_dir}" and e["hint"] == "看当前暂停的选项再回答"
    assert (run_dir / "events.jsonl").read_bytes() == log


def test_locked_run_dir_fix_is_inspect(tmp_path, repo, write_loop):
    run_dir, _ = paused_run(tmp_path, repo, write_loop)
    with Store.open(run_dir):
        e = err(asyncio.run(resume(run_dir)))
    assert e["code"] == "RUN_DIR_LOCKED" and e["fix"] == f"inspect {run_dir}" and e["hint"] == "等那个运行器停下再 resume"


def test_note_or_answer_on_a_finished_run_is_refused_not_dropped(tmp_path, repo, write_loop):
    run_dir, seq = paused_run(tmp_path, repo, write_loop)
    done = asyncio.run(resume(run_dir, {"action": "stop", "by": "t", "pause_seq": seq}, options=RunOptions(cleanup=True)))
    assert done.status == "stopped"
    log = (run_dir / "events.jsonl").read_bytes()
    for answer, what in (({"action": "note", "by": "t", "note": "hi"}, "留言"), ({"action": "approve", "by": "t"}, "回答 approve"),
                         ({"note": "hi"}, "留言")):
        for out in (asyncio.run(resume(run_dir, answer)), asyncio.run(record_answer(run_dir, answer))[0]):
            e = err(out)
            assert e["code"] == "RUN_FINISHED" and f"运行已结束（stopped），{what}未记录" in e["message"]
            assert e["fix"] == f"inspect {run_dir}"
    # 带过期 pause_seq 仍是 STALE_ANSWER；不带回答原样返回终态
    assert err(asyncio.run(resume(run_dir, {"action": "approve", "by": "t", "pause_seq": seq})))["code"] == "STALE_ANSWER"
    assert asyncio.run(resume(run_dir)).status == "stopped"
    assert (run_dir / "events.jsonl").read_bytes() == log


# ---- C12 ----

def test_status_old_snapshot_without_probe_is_display_only_and_stale_probe_is_marked(env):
    cfg = json.loads(Path(env["config_path"]).read_text())
    cfg["subscriptions"]["zen-free"].pop("probe", None)                 # 没配 probe，账本里却有旧快照
    cfg["subscriptions"]["go"]["limits"] = []                            # 配了 probe、没声明上限、快照过期
    cfg["subscriptions"]["go"]["probe"] = {"every": "30m"}
    Path(env["config_path"]).write_text(json.dumps(cfg))
    windows = [{"window": "5h", "used_pct": 42.5}, {"window": "7d", "used_pct": 7}]
    put(env, {"kind": "snapshot", "at": at(180), "subscription": "zen-free", "source": "usage_probe", "windows": windows},
        {"kind": "snapshot", "at": at(180), "subscription": "go", "source": "usage_probe", "windows": windows})
    out = asyncio.run(S.status(**env))
    lines = {l.split("（")[0]: l for l in out.data["lines"]}
    assert "；没有声明窗口上限（有旧探测记录，仅展示）；" in lines["zen-free"]
    assert "按探测" not in lines["zen-free"]
    assert "；无声明上限，按探测（已过期）：5h 窗口 42.5%、7d 窗口 7%；" in lines["go"]
    subs = {s["id"]: s for s in out.data["subscriptions"]}
    assert subs["zen-free"]["snapshot"]["stale"] is False and subs["go"]["snapshot"]["stale"] is True
    # 新鲜的探测快照：头部不带"已过期"
    put(env, {"kind": "snapshot", "at": at(1), "subscription": "go", "source": "usage_probe", "windows": windows})
    fresh = asyncio.run(S.status(**env))
    assert "；无声明上限，按探测：5h 窗口 42.5%、7d 窗口 7%；" in next(l for l in fresh.data["lines"] if l.startswith("go（"))


# ---- C15 ----

def test_gc_reports_v1_directories_as_not_v2_without_errno(repo, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    make_run(repo, "ok", age=900)
    v1root = tmp_path / "v1root"
    legacy = v1root / "runs" / "legacy" / "run-20260713T071748Z-219f8c75"
    legacy.mkdir(parents=True)
    (legacy / "state.json").write_text("{}")
    out = asyncio.run(gc(repo, run_root=v1root))
    assert out.status == "success"
    [item] = [i for i in out.data["items"] if i["path"] == str(legacy)]
    assert item["action"] == "keep" and item["reason"] == "不是 v2 运行目录（缺 events.jsonl），保留"
    assert "Errno" not in json.dumps(out.data, ensure_ascii=False)


# ---- C16 ----

def test_explain_program_argv_reads_like_check(tmp_path):
    """C16：program 与 check 的 argv 同一个写法、引号不丢；2026-11-01（M12）起两边都用 explain.argv_text 念给人读，不再是 shlex 转义。"""
    loop = {"schema": "pulseloop.loop/2", "name": "x", "nodes": {
        "prog": {"kind": "program", "timeout_seconds": 10, "params": {"argv": ["python", "-c", "print('{}')"]}},
        "chk": {"kind": "check", "params": {"provider": "tests", "args": {"command": ["pytest", "-q", "-k", "not slow"]}}}},
        "edges": [{"from": "prog", "to": "chk"}]}
    path = tmp_path / "x.json"
    path.write_text(json.dumps(loop))
    text = "\n".join(asyncio.run(explain(path)).data["lines"])
    assert "跑命令 python -c \"print('{}')\"" in text
    assert "命令：pytest -q -k \"not slow\"" in text


def test_unreadable_children_do_not_turn_not_run_dir_into_corrupt(tmp_path, monkeypatch):
    """`resume /`：/ 下有 stat 不了的项（本机 /.resolve 抛 EINVAL）。遍历每个子项撞错就当它不是运行目录，仍报 NOT_RUN_DIR。"""
    out = run_dir_problem("/")
    assert err(out)["code"] == "NOT_RUN_DIR", out.errors
    (tmp_path / "bad").mkdir()
    (tmp_path / "ok").mkdir()
    real = Path.is_dir

    def is_dir(self):
        if self.name == "bad":
            raise OSError(22, "Invalid argument", str(self))
        return real(self)
    monkeypatch.setattr(Path, "is_dir", is_dir)
    e = err(run_dir_problem(tmp_path))
    assert e["code"] == "NOT_RUN_DIR" and "不是 v2 运行目录" in e["message"] and "Errno" not in e["message"]


def _spawned(run_dir, pid, offset=0):
    return detach.Spawned(run_dir, SimpleNamespace(pid=pid, poll=lambda: 0), offset)


def test_runner_log_lines_are_read_by_pid(tmp_path):
    """runner.log 是同一运行目录所有运行器共用的：LOCKED 与结果行只认这次子进程 pid 的；不带 pid 的旧结果行
    只在这段日志里没有任何带 pid 的行时才认（旧运行器写的日志、MCP wait 读旧目录）。"""
    log = tmp_path / detach.RUNNER_LOG
    mine, theirs = 1001, 1002
    log.write_text("== op ==\n" + f"{detach.LOCKED}{theirs}\n"
                   + detach.OUTCOME + json.dumps({"status": "invalid", "errors": [{"code": "RUN_DIR_LOCKED"}], "pid": mine}) + "\n"
                   + detach.OUTCOME + json.dumps({"status": "success", "errors": [], "pid": theirs}) + "\n")
    sp = _spawned(tmp_path, mine)
    assert not detach.claimed_lock(sp)
    assert detach.outcome_of(sp)["errors"][0]["code"] == "RUN_DIR_LOCKED"
    assert detach.claimed_lock(_spawned(tmp_path, theirs)) and detach.outcome_of(_spawned(tmp_path, theirs))["status"] == "success"
    assert detach.outcome_of(_spawned(tmp_path, 1003)) is None   # 别人的行一条都不借
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / detach.RUNNER_LOG).write_text(detach.OUTCOME + json.dumps({"status": "paused", "errors": []}) + "\n")
    assert detach.outcome_of(_spawned(legacy, 1003))["status"] == "paused"
    with open(legacy / detach.RUNNER_LOG, "a") as f:
        f.write(f"{detach.LOCKED}{theirs}\n")
    assert detach.outcome_of(_spawned(legacy, 1003)) is None   # 有带 pid 的行就不再认旧格式

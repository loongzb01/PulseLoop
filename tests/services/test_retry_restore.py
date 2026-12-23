"""重试恢复到目标节点的 tree_before（§17，2026-10-20；bughunt 第一次真跑 #1）：
judge block 回到 hunt 时，被否候选与其后 repro 写的文件不留给重跑，也不进候选树和接纳的提交。
基础设施原地重跑同样先恢复；崩在恢复之后、候选刷新之前，resume 认得这棵树不是外来漂移。"""
import asyncio
import json

import pytest

from pulseloop.kernel import types
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.support import RuntimeFailure
from pulseloop.services import rounds
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import git, read_events

pytestmark = pytest.mark.integration


def hunt_loop():
    return {"schema": "pulseloop.loop/2", "name": "hunt", "nodes": {
        "hunt": {"kind": "agent", "params": {"task": "hunt"}},
        "repro": {"kind": "agent", "params": {"task": "repro"}},
        "judge_real": {"kind": "judge", "params": {"prompt": "真的吗", "backend": "fake"},
                       "retry": {"from": "hunt", "max": 2}}},
        "edges": [{"from": "hunt", "to": "repro"}, {"from": "repro", "to": "judge_real"}],
        "iteration": {"max_rounds": 1},
        "boundary": {"write_paths": ["tests/"], "network": False}}


def install(monkeypatch, verdicts, *, infra=False):
    """hunt 第 n 次写 tests/cand_<n>.py，repro 第 n 次写 tests/repro_<n>.py；judge 依次给 verdicts。
    seen 记每次 agent 开跑时工作区里已有的 tests/ 文件。infra=True：repro 第 1 次写完文件再报后端失败。"""
    calls, seen = {"hunt": 0, "repro": 0}, []
    class Agent:
        async def run(self, task, cwd, *args, **kwargs):
            # 重跑的 task 后面接着重试 note：按第一行认是哪个节点（2026-11-01 前这里按整段认，带 note 的 hunt 抛 KeyError
            # 记成 invalid_output 原地重跑，靠 M1 丢 note 才拿回原任务，测试是在 M1 之上过的）
            task = task.split("\n", 1)[0]
            calls[task] += 1
            n = calls[task]
            seen.append((task, n, sorted(p.name for p in (cwd / "tests").glob("*.py")) if (cwd / "tests").is_dir() else []))
            (cwd / "tests").mkdir(exist_ok=True)
            (cwd / "tests" / f"{'cand' if task == 'hunt' else 'repro'}_{n}.py").write_text(f"# {task} {n}\n")
            if infra and task == "repro" and n == 1:
                raise RuntimeFailure("backend_error", "假后端断了")
            return BackendResult("s", f"{task} {n}", {}, 0)
    queue = list(verdicts)
    class Judge:
        async def run(self, *args, **kwargs):
            verdict = queue.pop(0)
            return BackendResult("j", json.dumps({"verdict": verdict, "reasons": [] if verdict == "pass" else ["不是真 bug"]}), {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Agent())
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Judge())
    return seen


def opts(tmp_path):
    return RunOptions(repo=tmp_path / "repo", run_root=tmp_path / "pl", run_id="r1")


def started(events, node, attempt):
    return next(e for e in events if e["type"] == "node_started" and e["node"] == node and e["attempt"] == attempt)


def committed_files(repo, commit):
    return sorted(git(repo, "ls-tree", "-r", "--name-only", commit).split())


def assert_clean_retry(out, repo):
    assert out.status == "success", out
    events = read_events(out.run_dir)
    assert all(not types.validate("event", e) for e in events)
    retries = [e for e in events if e["type"] == "retry_scheduled"]
    assert retries and retries[-1]["node"] == "hunt"
    assert retries[-1]["payload"]["restored_tree"] == started(events, "hunt", retries[-1]["attempt"])["payload"]["tree_before"]
    assert "工作树已恢复到 hunt" in retries[-1]["because"]
    finished = next(e for e in events if e["type"] == "round_finished")["payload"]
    files = committed_files(repo, finished["commit"])
    assert "tests/cand_1.py" not in files and "tests/repro_1.py" not in files, files
    candidate = [e for e in events if e["type"] == "round_candidate"][-1]["payload"]
    assert not {"tests/cand_1.py", "tests/repro_1.py"} & set(candidate["changed_files"])
    return events, files


def test_judge_block_back_to_hunt_drops_repro_files(tmp_path, repo, write_loop, monkeypatch):
    seen = install(monkeypatch, ["block", "pass"])
    out = asyncio.run(run(write_loop(hunt_loop()), opts(tmp_path)))
    events, files = assert_clean_retry(out, repo)
    # 第二次 hunt 开跑时 repro.1 写的文件（以及被否的 cand_1）已经不在工作区
    assert seen == [("hunt", 1, []), ("repro", 1, ["cand_1.py"]), ("hunt", 2, []), ("repro", 2, ["cand_2.py"])]
    assert [f for f in files if f.startswith("tests/")] == ["tests/cand_2.py", "tests/repro_2.py"]
    assert started(events, "hunt", 2)["payload"]["tree_before"] == started(events, "hunt", 1)["payload"]["tree_before"]


def test_infra_retry_in_place_restores_partial_writes(tmp_path, repo, write_loop, monkeypatch):
    """repro 第 1 次写了文件后后端失败：原地重跑前恢复到 repro.1 的 tree_before，半成品不留。"""
    seen = install(monkeypatch, ["pass"], infra=True)
    out = asyncio.run(run(write_loop(hunt_loop()), opts(tmp_path)))
    assert out.status == "success", out
    events = read_events(out.run_dir)
    retry = next(e for e in events if e["type"] == "retry_scheduled")
    assert (retry["node"], retry["payload"]["trigger"]) == ("repro", "repro")
    assert retry["payload"]["restored_tree"] == started(events, "repro", 1)["payload"]["tree_before"]
    assert seen[2] == ("repro", 2, ["cand_1.py"])   # repro_1 没留下，hunt 的 cand_1 还在
    files = committed_files(repo, next(e for e in events if e["type"] == "round_finished")["payload"]["commit"])
    assert [f for f in files if f.startswith("tests/")] == ["tests/cand_1.py", "tests/repro_2.py"]


def needs_human_then_reject(tmp_path, repo, write_loop, monkeypatch):
    """judge 先 needs_human（暂停时已发候选树），人驳回 → block → 回到 hunt：候选随恢复刷新，不误判漂移。"""
    seen = install(monkeypatch, ["needs_human", "pass"])
    path = write_loop(hunt_loop())
    paused = asyncio.run(run(path, opts(tmp_path)))
    assert paused.status == "paused" and paused.pause["reason"] != "boundary_violation", paused
    assert [e for e in read_events(paused.run_dir) if e["type"] == "round_candidate"]
    return seen, paused


def test_retry_after_candidate_refreshes_candidate(tmp_path, repo, write_loop, monkeypatch):
    seen, paused = needs_human_then_reject(tmp_path, repo, write_loop, monkeypatch)
    out = asyncio.run(resume(paused.run_dir, {"action": "reject", "by": "t", "pause_seq": paused.pause["seq"]}))
    events, _ = assert_clean_retry(out, repo)
    retry = next(e for e in events if e["type"] == "retry_scheduled")
    refreshed = [e for e in events if e["type"] == "round_candidate" and e["seq"] < retry["seq"]][-1]
    assert refreshed["payload"]["tree"] == retry["payload"]["restored_tree"]
    assert not [e for e in events if e["type"] == "boundary_violation"]


def test_crash_between_restore_and_candidate_is_not_drift(tmp_path, repo, write_loop, monkeypatch):
    """崩在工作树已恢复、候选刷新与 retry_scheduled 都没落盘时：resume 认出工作树是 hunt 的 tree_before，
    补发候选后照常重试，不按"工作树与 round_candidate.tree 不符"判本轮失败。"""
    seen, paused = needs_human_then_reject(tmp_path, repo, write_loop, monkeypatch)
    real = rounds.Rounds._candidate
    crashed = []
    async def crash_once(self, branch, *, refresh=False):
        if refresh and not crashed:
            crashed.append(True)
            raise asyncio.CancelledError()
        return await real(self, branch, refresh=refresh)
    monkeypatch.setattr(rounds.Rounds, "_candidate", crash_once)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(resume(paused.run_dir, {"action": "reject", "by": "t", "pause_seq": paused.pause["seq"]}))
    events = read_events(paused.run_dir)
    assert not [e for e in events if e["type"] == "retry_scheduled"] and crashed
    out = asyncio.run(resume(paused.run_dir))
    assert_clean_retry(out, repo)

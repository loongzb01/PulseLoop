"""engine-fix3（bughunt3-restore 报告 B1–B10、S1，基线 c4a8c47）的直接回归。
全部离线：假 agent/judge 插件、临时 git 仓库、固定时钟；执行者池用 tests/runtime/fake_opencode.py。
硬崩溃用 Crash（BaseException），不走 Runner 的优雅中断收尾，等同进程被杀。"""
import asyncio
import json
from collections import Counter
from pathlib import Path

import pytest

from pulseloop.kernel import types
from pulseloop.kernel.store import Store
from pulseloop.runtime import workspace
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.support import RuntimeFailure
from pulseloop.services.progress import progress
from pulseloop.services.resume import UNAPPLIED, resume
from pulseloop.services.run import WRITERS_SERIAL, RunOptions, Runner, run
from tests.services.services_helpers import git, read_events
from tests.services.test_executor_run import A, B, QUOTA_TASK, exhausted, pool_env, pool_loop, seed  # noqa: F401

pytestmark = pytest.mark.integration

NOW = "2026-10-29T12:00:00Z"


def clock():
    return NOW


class Crash(BaseException):
    """进程在这里死掉：日志停在已落盘的最后一条，没有任何收尾。"""


def opts(tmp_path, repo, **kw):
    return RunOptions(repo=repo, run_root=tmp_path / "pl", run_id="r1", **kw)


def listing(cwd):
    """工作区里的文件和目录（目录带 /），不含 .git。"""
    out = []
    for p in sorted(Path(cwd).rglob("*")):
        rel = p.relative_to(cwd)
        if rel.parts[0] == ".git":
            continue
        out.append(rel.as_posix() + ("/" if p.is_dir() else ""))
    return out


def tree_files(repo, ref):
    return sorted(git(repo, "ls-tree", "-r", "--name-only", ref).split())


def started(events, node, attempt):
    return next(e for e in events if e["type"] == "node_started" and e["node"] == node and e["attempt"] == attempt)


def finished(events, node, attempt):
    return next(e for e in events if e["type"] in ("node_finished", "node_failed") and e["node"] == node
                and e["attempt"] == attempt)


def valid(events):
    assert not [e for e in events if types.validate("event", e)]
    return events


def fakes(monkeypatch, agents, verdicts):
    """agents[任务名](n, cwd)：该任务第 n 次调用做的事；verdicts：judge 依次给出的判决。seen 记每次 agent 开跑时的工作区。"""
    seen, counts, queue = [], Counter(), list(verdicts)

    class Agent:
        async def run(self, task, cwd, *args, on_event=None, **kwargs):
            name = task.split("\n", 1)[0].split()[0]
            counts[name] += 1
            seen.append((name, counts[name], listing(cwd)))
            await agents[name](counts[name], Path(cwd), on_event)
            return BackendResult("s", f"{name} {counts[name]}", {}, 0)

    class Judge:
        async def run(self, task, cwd, *args, **kwargs):
            verdict = queue.pop(0)
            reasons = [] if verdict == "pass" else ["不对"]
            return BackendResult("j", json.dumps({"verdict": verdict, "reasons": reasons}), {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Agent())
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Judge())
    return seen


def write(path, text="x\n"):
    async def act(n, cwd, on_event):
        (cwd / path.format(n=n)).parent.mkdir(parents=True, exist_ok=True)
        (cwd / path.format(n=n)).write_text(text)
    return act


def agent(task):
    return {"kind": "agent", "params": {"task": task, "backend": "fake"}}


def par_loop(retry_max=1):
    """a、b 两个写者是并行入口（同一波），j 判 a，retry.from=a；b 与 j 汇到 done。"""
    return {"schema": "pulseloop.loop/2", "name": "par",
            "nodes": {"a": agent("A"), "b": agent("B"),
                      "j": {"kind": "judge", "params": {"prompt": "A 对吗", "backend": "fake"},
                            "retry": {"from": "a", "max": retry_max}},
                      "done": {"kind": "gate", "params": {"mode": "all_pass"}}},
            "edges": [{"from": "a", "to": "j"}, {"from": "j", "to": "done"}, {"from": "b", "to": "done"}],
            "iteration": {"max_rounds": 1}, "boundary": {"write_paths": ["."], "network": False},
            "publish": {"to": "main", "require_human": False}}


# ---- B1/B2/B4 与裁定：写者也串行 ----

def test_requested_parallel_writers_run_one_at_a_time_with_exact_changes(tmp_path, repo, write_loop, monkeypatch):
    """max_parallel_writers=2 也按 1 跑：b 在 a 结束之后才开始，各自的 changed_files 只含自己的文件；j 否决 a 时
    按路径只撤回 a 的文件（b 的保留），payload 带 restored_paths/kept_writers，because 不说"恢复到…开始前"；
    运行结果带"写者串行"提醒。原先（并行）两者的 changed_files 都含对方的文件，什么都没撤回，被否的 a_1 被发布。"""
    seen = fakes(monkeypatch, {"A": write("a/a_{n}.txt"), "B": write("b/b.txt")}, ["block", "pass"])
    out = asyncio.run(run(write_loop(par_loop()), opts(tmp_path, repo, max_parallel_writers=2), clock=clock))
    assert out.status == "success", out
    assert WRITERS_SERIAL in out.warning
    events = valid(read_events(out.run_dir))
    assert started(events, "b", 1)["seq"] > finished(events, "a", 1)["seq"]
    changed = {n: finished(events, n, 1)["payload"]["result"]["workspace"]["changed_files"] for n in ("a", "b")}
    assert changed == {"a": ["a/a_1.txt"], "b": ["b/b.txt"]}
    retry = next(e for e in events if e["type"] == "retry_scheduled")
    p = retry["payload"]
    assert (p["restored_paths"], p["kept_writers"]) == (["a/a_1.txt"], ["b"])
    assert p["restored_tree"] != started(events, "a", 1)["payload"]["tree_before"]
    assert p["restored_tree"] == started(events, "a", 2)["payload"]["tree_before"]
    assert "已撤回 a 改的 1 个文件（保留 b 的结果）" in retry["because"] and "开始前" not in retry["because"]
    assert "a/a_1.txt" not in next(s for s in seen if s[:2] == ("A", 2))[2]
    assert tree_files(repo, "main") == ["a/a_2.txt", "b/b.txt", "checks/pass_check.py", "params.yaml", "src/app.py"]


def test_whole_tree_retry_keeps_old_because(tmp_path, repo, write_loop, monkeypatch):
    """没有恢复点之后跑完的不作废写者（b 还没跑）时仍是整树恢复：没有 restored_paths，because 照旧"恢复到…开始前"。"""
    loop = par_loop()
    loop["nodes"]["z"] = loop["nodes"].pop("b")   # 改名排到 j 后面：a、j 先跑，j 否决时 z 还没开始
    loop["edges"][-1]["from"] = "z"
    loop["edges"].insert(0, {"from": "j", "to": "z"})
    fakes(monkeypatch, {"A": write("a/a_{n}.txt"), "B": write("b/b.txt")}, ["block", "pass"])
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo), clock=clock))
    assert out.status == "success", out
    assert not out.warning or WRITERS_SERIAL not in out.warning
    events = valid(read_events(out.run_dir))
    retry = next(e for e in events if e["type"] == "retry_scheduled")
    assert "restored_paths" not in retry["payload"] and "kept_writers" not in retry["payload"]
    assert retry["payload"]["restored_tree"] == started(events, "a", 1)["payload"]["tree_before"]
    assert "工作树已恢复到 a 第 1 次尝试开始前" in retry["because"]


def test_shared_file_rewritten_after_rejected_writer_still_fails_closed(tmp_path, repo, write_loop, monkeypatch):
    """S1 / overlap 防线：串行下 b 在被否的 a.1 内容上又改了同一个文件，分不清哪个版本可信——不撤回、不重跑、
    不发布，按不可恢复收尾并点名文件与支路；被否的内容既不在候选里也没发布。"""
    async def a(n, cwd, on_event):
        (cwd / "shared.txt").write_text(f"A{n} 改的\n")

    async def b(n, cwd, on_event):
        (cwd / "shared.txt").write_text((cwd / "shared.txt").read_text() + "B 追加的\n")
    fakes(monkeypatch, {"A": a, "B": b}, ["block", "pass"])
    base = git(repo, "rev-parse", "main")
    out = asyncio.run(run(write_loop(par_loop()), opts(tmp_path, repo), clock=clock))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), out
    assert "shared.txt（b 也改过）" in out.reason
    events = valid(read_events(out.run_dir))
    assert not any(e["type"] in ("retry_scheduled", "published", "round_finished") for e in events)
    assert git(repo, "rev-parse", "main") == base


def test_interrupted_writer_keeps_result_of_writer_before_it(tmp_path, repo, write_loop, monkeypatch):
    """3f 形状：a 已交结果、b 在途时进程死掉。b 的起点含 a 的文件，中断回滚到它不抹掉 a 的结果；
    resume 重跑 b，接纳提交同时有 a 的文件和 b 重跑的文件。原先并行时回滚到共同起点，a 的结果被静默丢掉。"""
    parked = asyncio.Event()

    async def b(n, cwd, on_event):
        (cwd / "b").mkdir(exist_ok=True)
        (cwd / "b" / f"partial_{n}.txt").write_text("半成品\n")
        if n == 1:
            parked.set()
            await asyncio.Event().wait()
        (cwd / "b" / "b.txt").write_text("B\n")
    fakes(monkeypatch, {"A": write("a/a_{n}.txt"), "B": b}, ["pass"])
    original = Runner._wait_one

    async def die_with_b_running(self):
        if (self.state.node("b") or {}).get("status") == "running":
            await parked.wait()
            raise Crash("b 在跑时进程退出")
        return await original(self)
    monkeypatch.setattr(Runner, "_wait_one", die_with_b_running)
    with pytest.raises(Crash):
        asyncio.run(run(write_loop(par_loop()), opts(tmp_path, repo, max_parallel_writers=2), clock=clock))
    monkeypatch.setattr(Runner, "_wait_one", original)
    d = tmp_path / "pl/runs/par/r1"
    out = asyncio.run(resume(d, clock=clock))
    assert out.status == "success", out
    events = valid(read_events(d))
    interrupted = finished(events, "b", 1)["payload"]["result"]
    assert interrupted["error"]["kind"] == "interrupted"
    assert interrupted["workspace"]["tree_after"] == started(events, "b", 1)["payload"]["tree_before"]
    assert interrupted["workspace"]["tree_after"] == finished(events, "a", 1)["payload"]["result"]["workspace"]["tree_after"]
    published = tree_files(repo, "main")
    assert "a/a_1.txt" in published and "b/b.txt" in published and "b/partial_2.txt" in published
    assert "b/partial_1.txt" not in published


def test_crash_after_path_restore_before_candidate_refresh_resumes(tmp_path, repo, write_loop, monkeypatch):
    """B3：按路径回滚之后、候选刷新之前进程死掉。resume 认出工作树正是恢复计划从候选做出来的样子，补候选、
    接着重跑，不按漂移判死；retry_scheduled 带的 restored_paths 与没崩时相同。原先运行直接 unrecoverable。"""
    fakes(monkeypatch, {"A": write("a/a_{n}.txt"), "B": write("b/b.txt")}, ["needs_human", "pass"])
    paused = asyncio.run(run(write_loop(par_loop()), opts(tmp_path, repo), clock=clock))
    assert paused.status == "paused" and paused.pause["reason"] == "blocked"
    original = Runner._restore

    async def die_after_path_restore(self, tree, paths=None, **kw):
        changed = await original(self, tree, paths, **kw)
        if paths is not None:
            raise Crash("按路径恢复之后、候选刷新之前进程退出")
        return changed
    monkeypatch.setattr(Runner, "_restore", die_after_path_restore)
    with pytest.raises(Crash):
        asyncio.run(resume(paused.run_dir, {"action": "reject", "by": "t", "pause_seq": paused.pause["seq"]}, clock=clock))
    monkeypatch.setattr(Runner, "_restore", original)
    assert not (paused.run_dir / "workspace" / "a" / "a_1.txt").exists()
    out = asyncio.run(resume(paused.run_dir, clock=clock))
    assert out.status == "success", out
    events = valid(read_events(paused.run_dir))
    assert not any(e["type"] == "boundary_violation" for e in events)
    retry = next(e for e in events if e["type"] == "retry_scheduled")
    assert (retry["payload"]["restored_paths"], retry["payload"]["kept_writers"]) == (["a/a_1.txt"], ["b"])
    published = tree_files(repo, "main")
    assert "a/a_1.txt" not in published and "a/a_2.txt" in published and "b/b.txt" in published


def test_real_drift_after_path_restore_is_still_rejected(tmp_path, repo, write_loop, monkeypatch):
    """同一窗口里工作树还被外部改过（不只是计划里的路径）：仍按漂移拒收，不放过候选核对。"""
    fakes(monkeypatch, {"A": write("a/a_{n}.txt"), "B": write("b/b.txt")}, ["needs_human", "pass"])
    paused = asyncio.run(run(write_loop(par_loop()), opts(tmp_path, repo), clock=clock))
    original = Runner._restore

    async def die_after_path_restore(self, tree, paths=None, **kw):
        changed = await original(self, tree, paths, **kw)
        if paths is not None:
            raise Crash("按路径恢复之后、候选刷新之前进程退出")
        return changed
    monkeypatch.setattr(Runner, "_restore", die_after_path_restore)
    with pytest.raises(Crash):
        asyncio.run(resume(paused.run_dir, {"action": "reject", "by": "t", "pause_seq": paused.pause["seq"]}, clock=clock))
    monkeypatch.setattr(Runner, "_restore", original)
    (paused.run_dir / "workspace" / "intruder.txt").write_text("外部改动\n")
    out = asyncio.run(resume(paused.run_dir, clock=clock))
    assert out.status == "failure" and "round_candidate.tree 不符" in out.reason
    assert not any(e["type"] == "published" for e in read_events(paused.run_dir))


# ---- B5/B6：恢复不动被忽略文件，清空目录 ----

def ignored_loop():
    return {"schema": "pulseloop.loop/2", "name": "ign",
            "nodes": {"setup": agent("setup"), "work": agent("work"),
                      "j": {"kind": "judge", "params": {"prompt": "对吗", "backend": "fake"},
                            "retry": {"from": "work", "max": 1}}},
            "edges": [{"from": "setup", "to": "work"}, {"from": "work", "to": "j"}],
            "iteration": {"max_rounds": 1}, "boundary": {"write_paths": ["."], "network": False},
            "publish": {"to": "main", "require_human": False}}


@pytest.mark.parametrize("mode", ["infra", "business"])
def test_retry_keeps_ignored_files_and_drops_rejected_ones(tmp_path, repo, write_loop, monkeypatch, mode):
    """上游 setup 装的 .venv/（被忽略）在 work 原地重跑与业务重跑后都还在；被否的 work.1 新建的非忽略文件、
    空目录、只剩空壳的目录都撤回，改过的 .gitignore 先恢复（原先被忽略的 .venv 不会因此被当成多出来的删掉）。"""
    (repo / ".gitignore").write_text(".venv/\nbuild/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "ignore")

    async def setup(n, cwd, on_event):
        (cwd / ".venv" / "lib").mkdir(parents=True)
        (cwd / ".venv" / "lib" / "site.py").write_text("# 装好的依赖\n")
        (cwd / ".venv" / "empty").mkdir()
        (cwd / "setup.txt").write_text("setup\n")

    async def work(n, cwd, on_event):
        if n == 1:
            (cwd / ".gitignore").write_text("build/\n")              # 去掉 .venv/：它的文件会冒成未跟踪
            (cwd / "emptyd").mkdir()                                  # 空目录
            (cwd / "tests" / "deep").mkdir(parents=True)
            (cwd / "tests" / "deep" / "cand.py").write_text("x\n")    # 撤回后只剩空壳目录
            (cwd / "build").mkdir()
            (cwd / "build" / "out.txt").write_text("被忽略的产物\n")
            if mode == "infra":
                raise RuntimeFailure("backend_error", "假后端断了")
        else:
            (cwd / "good.txt").write_text("GOOD\n")
    seen = fakes(monkeypatch, {"setup": setup, "work": work}, ["block", "pass"] if mode == "business" else ["pass"])
    out = asyncio.run(run(write_loop(ignored_loop()), opts(tmp_path, repo), clock=clock))
    assert out.status == "success", out
    events = valid(read_events(out.run_dir))
    retry = next(e for e in events if e["type"] == "retry_scheduled")
    assert retry["payload"]["restored_tree"] == started(events, "work", 1)["payload"]["tree_before"]
    first, second = (next(s for s in seen if s[:2] == ("work", n))[2] for n in (1, 2))
    assert ".venv/lib/site.py" in second and ".venv/empty/" in second      # 被忽略的（含空的被忽略目录）留着
    assert "build/out.txt" in second                                        # 被否尝试的被忽略产物也留着（整轮清理归轮开始）
    for gone in ("emptyd/", "tests/", "tests/deep/", "tests/deep/cand.py"):
        assert gone not in second
    assert [x for x in second if not x.startswith(("build", ".venv"))] == [x for x in first if not x.startswith(".venv")]
    ws = out.run_dir / "workspace"
    assert (ws / ".gitignore").read_text() == ".venv/\nbuild/\n"
    published = tree_files(repo, "main")
    assert "good.txt" in published and "setup.txt" in published
    assert not any(p.startswith((".venv", "build", "tests", "emptyd")) for p in published)


def test_round_start_still_cleans_ignored_files(tmp_path, repo, write_loop, monkeypatch):
    """轮开始的 clean -fdx 不变：第 2 轮看不到第 1 轮留下的被忽略文件。"""
    (repo / ".gitignore").write_text(".venv/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "ignore")

    async def work(n, cwd, on_event):
        (cwd / ".venv").mkdir(exist_ok=True)
        (cwd / ".venv" / f"r{n}.txt").write_text("x\n")
        (cwd / f"r{n}.txt").write_text("x\n")
    seen = fakes(monkeypatch, {"work": work}, [])
    loop = {"schema": "pulseloop.loop/2", "name": "rounds", "nodes": {"work": agent("work")}, "edges": [],
            "iteration": {"max_rounds": 2}, "boundary": {"write_paths": ["."], "network": False}}
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo), clock=clock))
    assert out.status == "success", out
    assert not any(x.startswith(".venv") for x in next(s for s in seen if s[:2] == ("work", 2))[2])


# ---- B8：interrupted 结果带流里已报的用量 ----

def test_interrupted_result_carries_streamed_usage_matching_totals(tmp_path, repo, write_loop, monkeypatch):
    """后端在流里报了用量后被取消：interrupted 结果的 usage 与 totals、progress 一致；resume 跑完后 run_finished
    的 totals 不重复计（同一尝试按最新一条覆盖）。"""
    streaming = asyncio.Event()

    async def work(n, cwd, on_event):
        if n == 1:
            on_event({"type": "usage", "usage": {"input_tokens": 1000, "output_tokens": 50}})
            streaming.set()
            await asyncio.Event().wait()
    fakes(monkeypatch, {"work": work}, [])
    loop = {"schema": "pulseloop.loop/2", "name": "hold", "nodes": {"work": agent("work")}, "edges": [],
            "iteration": {"max_rounds": 1}, "boundary": {"write_paths": ["."], "network": False}}

    async def cancel_once():
        task = asyncio.ensure_future(run(write_loop(loop), opts(tmp_path, repo), clock=clock))
        await streaming.wait()
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(cancel_once())
    d = tmp_path / "pl/runs/hold/r1"
    events = valid(read_events(d))
    result = finished(events, "work", 1)["payload"]["result"]
    assert result["error"]["kind"] == "interrupted"
    assert result["usage"] == {"input_tokens": 1000, "output_tokens": 50}
    store = Store(d)
    state = store.replay()
    store.close()
    assert dict(state.usage) == result["usage"]
    assert any("1000" in line for line in progress(d)["lines"])
    out = asyncio.run(resume(d, clock=clock))
    assert out.status == "success", out
    totals = next(e for e in read_events(d) if e["type"] == "run_finished")["payload"]["totals"]["usage"]
    assert (totals["input_tokens"], totals["output_tokens"]) == (1000, 50)


# ---- B9：暂停中漂移、带回答 resume ----

def test_drift_during_pause_with_answer_does_not_fake_resumed(tmp_path, repo, write_loop, monkeypatch):
    """暂停期间工作树被改，带回答 resume：回答不落盘、不发 resumed（没有 human_action 就不能说暂停已解除），
    响应明说"回答未应用"，运行按漂移以不可恢复收尾。"""
    fakes(monkeypatch, {"A": write("a/a_{n}.txt"), "B": write("b/b.txt")}, ["needs_human"])
    paused = asyncio.run(run(write_loop(par_loop()), opts(tmp_path, repo), clock=clock))
    assert paused.status == "paused"
    (paused.run_dir / "workspace" / "a" / "a_1.txt").unlink()
    out = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "t", "pause_seq": paused.pause["seq"]}, clock=clock))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable"), out
    assert UNAPPLIED in out.warning
    events = valid(read_events(paused.run_dir))
    assert not any(e["type"] in ("human_action", "resumed", "published") for e in events)
    assert events[-1]["type"] == "run_finished" and "round_candidate.tree 不符" in events[-1]["payload"]["reason"]


def test_drift_after_recorded_answer_still_resumes_before_failing(tmp_path, repo, write_loop, monkeypatch):
    """回答已落盘（human_action 在日志里，如 MCP/--detach 先记回答）之后才发现漂移：resumed 有对应的回答，照旧发；
    响应不说"回答未应用"。"""
    from pulseloop.services.resume import record_answer
    fakes(monkeypatch, {"A": write("a/a_{n}.txt"), "B": write("b/b.txt")}, ["needs_human"])
    paused = asyncio.run(run(write_loop(par_loop()), opts(tmp_path, repo), clock=clock))
    result, handoff = asyncio.run(record_answer(paused.run_dir, {"action": "approve", "by": "t", "pause_seq": paused.pause["seq"]},
                                                clock=clock))
    assert result is None and handoff is None
    (paused.run_dir / "workspace" / "a" / "a_1.txt").unlink()
    out = asyncio.run(resume(paused.run_dir, clock=clock))
    assert out.status == "failure"
    assert UNAPPLIED not in (out.warning or "")
    events = valid(read_events(paused.run_dir))
    human = next(e for e in events if e["type"] == "human_action")
    assert next(e for e in events if e["type"] == "resumed")["seq"] > human["seq"]


# ---- B10：换执行者选不出时提醒不重复 ----

def test_switch_pause_prompt_does_not_repeat_selection_warnings(tmp_path, repo, write_loop, pool_env):
    """A 额度用完后换人，B 冷却中且账本里有一条对 usd 不适用的记账：暂停提示里这句选择告警只出现一次。"""
    seed(pool_env, exhausted("go", B),
         {"schema": "pulseloop.ledger/1", "kind": "charge", "at": "2026-10-18T11:55:00Z", "subscription": "go",
          "executor": B, "usage": {"tokens": 10}, "calls": 1})
    options = RunOptions(repo=tmp_path / "repo", run_root=tmp_path / "pl", run_id="r1")
    out = asyncio.run(run(write_loop(pool_loop(QUOTA_TASK, [A, B])), options, clock=lambda: "2026-10-18T12:00:00Z"))
    assert out.status == "paused" and out.pause["no_executor"] is True
    prompt = out.pause["prompt"]
    warning = "记账对 usd 不适用"
    assert prompt.count(warning) == 1, prompt

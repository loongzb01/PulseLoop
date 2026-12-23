"""run-publish 线：bughunt2 realrun R1/R2/R3/R5/R6/R7/R11/R13/R14 与 isolation I2 的复现改写成的回归。"""
import asyncio
import json
import subprocess
import sys

import pytest

from pulseloop.kernel.store import Store
from pulseloop.runtime import workspace
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.support import RuntimeFailure
from pulseloop.services.common import Hooks
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, Runner, run
from tests.services.services_helpers import EMIT, git, read_events

pytestmark = pytest.mark.integration


def prog(code, **extra):
    return {"kind": "program", "timeout_seconds": 20, "params": {"argv": [sys.executable, "-c", code]}, **extra}


def loop_of(nodes, edges=(), **extra):
    return {"schema": "pulseloop.loop/2", "name": "rp", "nodes": nodes, "edges": list(edges), **extra}


def opts(tmp_path, repo):
    return RunOptions(repo=repo, run_root=tmp_path / "root", run_id="r1", env={})


WRITE_DONE = "from pathlib import Path; Path('done.txt').write_text('x'); print('{}')"
PUBLISH = {"to": "main", "require_human": False}


def types_(run_dir):
    return [e["type"] for e in read_events(run_dir)]


# ---- R1：基线是 publish.to 的 tip，HEAD 带着别的提交就拒跑 ----

def test_r1_head_with_commits_off_publish_target_is_refused(tmp_path, repo, write_loop):
    git(repo, "checkout", "-qb", "feature")
    (repo / "wip.txt").write_text("wip")
    git(repo, "add", "wip.txt")
    git(repo, "commit", "-qm", "unfinished feature work")
    main = git(repo, "rev-parse", "main")
    out = asyncio.run(run(write_loop(loop_of({"work": prog(WRITE_DONE)}, publish=PUBLISH)), opts(tmp_path, repo)))
    assert out.status == "invalid" and out.errors[0]["code"] == "BAD_BRANCH"
    assert "feature" in out.errors[0]["message"] and "switch main" in out.errors[0]["fix"]
    assert "publish --to" in out.errors[0]["hint"]
    assert not (tmp_path / "root").exists() and git(repo, "rev-parse", "main") == main


def test_r1_baseline_is_publish_target_tip_not_head(tmp_path, repo, write_loop):
    git(repo, "branch", "old")
    (repo / "more.txt").write_text("more")
    git(repo, "add", "more.txt")
    git(repo, "commit", "-qm", "main moved on")
    tip = git(repo, "rev-parse", "main")
    git(repo, "checkout", "-q", "old")   # HEAD 在 main 上但落后：允许，基线取 main 的 tip
    out = asyncio.run(run(write_loop(loop_of({"work": prog(WRITE_DONE)}, publish=PUBLISH)), opts(tmp_path, repo)))
    assert out.status == "success", out
    events = read_events(out.run_dir)
    assert next(e for e in events if e["type"] == "round_started")["payload"]["base_commit"] == tip
    pub = next(e for e in events if e["type"] == "published")["payload"]
    assert pub["previous"] == tip and git(repo, "rev-parse", "main^") == tip
    assert git(repo, "show", "main:done.txt") == "x"


# ---- R5：起跑前预检；发布失败给出 pl/ 分支和手动快进命令 ----

@pytest.mark.parametrize("problem", ["missing", "dirty"])
def test_r5_publish_target_is_prechecked_before_run(tmp_path, repo, write_loop, problem):
    publish = {**PUBLISH, "to": "absent"} if problem == "missing" else PUBLISH
    if problem == "dirty":
        (repo / "AGENTS.md").write_text("local edit")
    path = write_loop(loop_of({"work": prog(WRITE_DONE)}, publish=publish))
    out = asyncio.run(run(path, opts(tmp_path, repo)))
    assert out.status == "invalid" and not (tmp_path / "root").exists()
    err = out.errors[0]
    if problem == "missing":
        assert err["code"] == "BAD_BRANCH" and "absent 不存在" in err["message"]
        assert err["fix"].startswith("publish --to") and str(path) in err["fix"]
    else:
        assert err["code"] == "PUBLISH_TARGET_DIRTY" and "AGENTS.md" in err["message"]
        assert err["fix"] == f"git -C {repo} status"


def test_r5_publish_failure_reason_gives_branch_and_manual_command(tmp_path, repo, write_loop):
    dirty = repo / "dirty.txt"
    code = f"from pathlib import Path; Path('done.txt').write_text('x'); Path({str(dirty)!r}).write_text('d'); print('{{}}')"
    out = asyncio.run(run(write_loop(loop_of({"work": prog(code)}, publish=PUBLISH)), opts(tmp_path, repo)))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    assert "发布目标工作树不干净" in out.reason and "pl/rp/r1" in out.reason
    accepted = next(e for e in read_events(out.run_dir) if e["type"] == "round_finished")["payload"]["commit"]
    command = out.reason.split("手动快进：", 1)[1]
    assert command == f"git -C {repo} merge --ff-only pl/rp/r1"
    dirty.unlink()
    subprocess.run(command, shell=True, check=True, capture_output=True)
    assert git(repo, "rev-parse", "main") == accepted and (repo / "done.txt").read_text() == "x"


def test_r5_non_fast_forward_reason_gives_rebase_or_rerun(tmp_path, repo, write_loop):
    baseline = git(repo, "rev-parse", "main")
    code = ("from pathlib import Path; import subprocess; Path('done.txt').write_text('x'); "
            f"Path({str(repo / 'advanced.txt')!r}).write_text('a'); "
            f"subprocess.run(['git', '-C', {str(repo)!r}, 'add', 'advanced.txt'], check=True); "
            f"subprocess.run(['git', '-C', {str(repo)!r}, 'commit', '-qm', 'main advanced'], check=True); "
            "print('{}')")
    options = opts(tmp_path, repo)
    options.cleanup = True
    out = asyncio.run(run(write_loop(loop_of({"work": prog(code)}, publish=PUBLISH)), options))
    assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
    moved = git(repo, "rev-parse", "main")
    assert moved != baseline
    events = read_events(out.run_dir)
    accepted = next(e for e in events if e["type"] == "round_finished")["payload"]["commit"]
    finished = next(e for e in events if e["type"] == "run_finished")
    branch = "pl/rp/r1"
    assert "目标分支不能快进到待发布提交" in out.reason
    assert f"main 现在是 {moved[:7]}，本次基线是 {baseline[:7]}" in out.reason
    assert f"main 现在是 {moved[:7]}，本次基线是 {baseline[:7]}" in finished["because"]
    assert f"已接纳的提交 {accepted[:7]} 在分支 {branch}" in out.reason
    rebase = f"git -C {repo} rebase main {branch}"
    switch_merge = f"git -C {repo} switch main && git -C {repo} merge --ff-only {branch}"
    assert rebase in out.reason and switch_merge in out.reason
    assert "直接再跑一次同一个 loop，让它基于新的 main" in out.reason
    assert "处理好原因后手动快进" not in out.reason

    subprocess.run(["git", "-C", str(repo), "rebase", "main", branch], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "switch", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "merge", "--ff-only", branch], check=True, capture_output=True)
    assert git(repo, "show", "main:done.txt") == "x"
    assert git(repo, "show", "main:advanced.txt") == "a"


# ---- R3/R14：0 改动不发布；人工放行到 approve 时卡片标注 ----

def test_r14_unchanged_round_does_not_move_target(tmp_path, repo, write_loop, monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("0 改动的轮不该调 workspace.publish")
    monkeypatch.setattr(workspace, "publish", forbidden)
    base = git(repo, "rev-parse", "main")
    out = asyncio.run(run(write_loop(loop_of({"work": prog("print('{}')")}, publish=PUBLISH)), opts(tmp_path, repo)))
    assert out.status == "success", out
    pub = next(e for e in read_events(out.run_dir) if e["type"] == "published")
    assert pub["payload"]["commit"] == pub["payload"]["previous"] == base
    assert pub["because"] == f"第 1 轮无改动，main 未变（仍是 {base[:7]}）"
    assert git(repo, "rev-parse", "main") == base


def approve_loop(work_code):
    return loop_of({"work": prog(work_code),
                    "ask_work": {"kind": "gate", "params": {"mode": "human", "reason": "plan_review", "prompt": "work 失败，放行？"}},
                    "approve": {"kind": "gate", "join": "any", "ends": "success",
                                "params": {"mode": "human", "reason": "merge_review",
                                           "prompt": "README.md 已通过行数检查与 judge 评审，是否批准合并到 main？"}}},
                   [{"from": "work", "to": "approve"},
                    {"from": "work", "to": "ask_work", "when": {"on_failure": True}},
                    {"from": "ask_work", "to": "approve", "when": {"field": "verdict", "equals": "pass"}}])


@pytest.mark.parametrize("fails", [True, False])
def test_r3_approve_card_marks_human_passed_nodes(tmp_path, repo, write_loop, fails):
    code = "import sys; sys.exit(1)" if fails else WRITE_DONE
    out = asyncio.run(run(write_loop(approve_loop(code)), opts(tmp_path, repo)))
    if fails:
        assert out.pause["node"] == "ask_work" and "注意" not in out.pause["prompt"]
        out = asyncio.run(resume(out.run_dir, {"action": "approve", "by": "t"}))
    assert out.pause["node"] == "approve"
    prompt = "README.md 已通过行数检查与 judge 评审，是否批准合并到 main？"
    assert out.pause["prompt"] == (prompt + "\n注意：work 是人工放行的" if fails else prompt)
    paused = [e for e in read_events(out.run_dir) if e["type"] == "paused"][-1]
    assert paused["because"].endswith("注意：work 是人工放行的") == fails


# ---- R2/R13：越界回滚后冒出的路径重新核对；提示标出增删改 ----

HIDE = ("from pathlib import Path; Path('README.md').write_text('r'); Path('.gitignore').write_text('secret.txt\\n');"
        " Path('secret.txt').write_text('s'); print('{}')")


def test_r2_revert_surfacing_ignored_file_pauses_again(tmp_path, repo, write_loop):
    loop = loop_of({"work": prog(HIDE)}, boundary={"write_paths": ["README.md"]})
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.pause["prompt"] == "work 越界：.gitignore（新增）"
    out = asyncio.run(resume(out.run_dir, {"action": "revert_files", "by": "t"}))
    assert out.status == "paused" and out.pause["prompt"] == "work 越界：secret.txt（新增）"
    out = asyncio.run(resume(out.run_dir, {"action": "revert_files", "by": "t"}))
    assert out.status == "success", out
    events = read_events(out.run_dir)
    assert [len(e["payload"]["violations"]) for e in events if e["type"] == "boundary_violation"] == [1, 1]
    assert [e for e in events if e["type"] == "round_candidate"][-1]["payload"]["changed_files"] == ["README.md"]
    commit = next(e for e in events if e["type"] == "round_finished")["payload"]["commit"]
    assert "secret.txt" not in git(repo, "ls-tree", "-r", "--name-only", commit)
    assert not (out.run_dir / "workspace" / "secret.txt").exists()


def test_r2_forbid_revert_surfacing_ignored_file_is_flagged_in_same_violation(tmp_path, repo, write_loop):
    loop = loop_of({"work": prog(HIDE)}, boundary={"write_paths": ["README.md"], "forbid_paths": [".gitignore"]})
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.pause["prompt"] == "work 越界：.gitignore（已回滚）、secret.txt（新增）"
    v = next(e for e in read_events(out.run_dir) if e["type"] == "boundary_violation")["payload"]["violations"]
    assert v == [{"rule": "forbid_paths", "path": ".gitignore", "action": "reverted"},
                 {"rule": "write_paths", "path": "secret.txt", "action": "flagged"}]


def test_r2_policy_revert_rechecks_surfaced_paths(tmp_path, repo, write_loop):
    loop = loop_of({"work": prog(HIDE)}, boundary={"write_paths": ["README.md"], "on_violation": "revert"})
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.status == "success", out
    events = read_events(out.run_dir)
    assert [[v["path"] for v in e["payload"]["violations"]] for e in events if e["type"] == "boundary_violation"] == \
        [[".gitignore"], ["secret.txt"]]
    assert [e for e in events if e["type"] == "round_candidate"][-1]["payload"]["changed_files"] == ["README.md"]


def test_r13_violation_prompt_marks_add_delete_modify(tmp_path, repo, write_loop):
    code = ("from pathlib import Path; Path('src/app.py').write_text('changed'); Path('NOTES.txt').write_text('n');"
            " Path('params.yaml').unlink(); print('{}')")
    out = asyncio.run(run(write_loop(loop_of({"work": prog(code)}, boundary={"write_paths": ["README.md"]})),
                          opts(tmp_path, repo)))
    assert out.pause["prompt"] == "work 越界：NOTES.txt（新增）、params.yaml（删除）、src/app.py（修改）"


# ---- R11：store 去重返回旧 seq 的事件不再交给 hooks ----

def test_r11_deduplicated_events_are_not_redelivered(tmp_path, repo, write_loop, monkeypatch):
    from pulseloop.services.run import Runner

    seen, dups = [], []
    original = Store.append
    orig_emit = Runner.emit
    replayed = False

    def counting(self, event):
        last = self.state.last_seq
        seq = original(self, event)
        if seq <= last:
            dups.append(event["type"])
        return seq

    async def replay_once(self, event):
        nonlocal replayed
        seq = await orig_emit(self, event)
        if not replayed and event.get("type") == "node_skipped":
            replayed = True
            await orig_emit(self, event)
        return seq

    monkeypatch.setattr(Store, "append", counting)
    monkeypatch.setattr(Runner, "emit", replay_once)
    check = {"kind": "check", "retry": {"from": "write", "max": 2}, "params": {"provider": "script", "args": {
        "argv": [sys.executable, EMIT], "args": {"counter": str(tmp_path / "n"), "outputs": [
            {"status": "fail", "findings": [{"severity": "error", "message": "再来"}]},
            {"status": "fail", "findings": [{"severity": "error", "message": "再来"}]}, {"status": "pass", "findings": []}]}}}}
    loop = loop_of({"write": prog(WRITE_DONE), "lines": check,
                    "ask_write": {"kind": "gate", "params": {"mode": "human", "prompt": "放行？"}}},
                   [{"from": "write", "to": "lines"}, {"from": "write", "to": "ask_write", "when": {"on_failure": True}}])
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo), hooks=Hooks(on_event=lambda e, s: seen.append(e["seq"]))))
    assert out.status == "success", out
    assert dups, "场景必须真的触发去重，否则测试是空的"
    assert seen == sorted(set(seen)) == list(range(1, len(read_events(out.run_dir)) + 1))


# ---- I2：被忽略的产物不跨轮；整树恢复也清掉被忽略文件 ----

def test_i2_ignored_files_do_not_cross_rounds(tmp_path, repo, write_loop):
    (repo / ".gitignore").write_text("build/\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore build")
    code = ("import json, os; seen = os.path.exists('build/cache.txt'); os.makedirs('build', exist_ok=True);"
            " open('build/cache.txt', 'w').write('x'); print(json.dumps({'seen': seen}))")
    reject = {"kind": "check", "params": {"provider": "script", "args": {
        "argv": [sys.executable, EMIT], "args": {"outputs": [{"status": "fail", "findings": []}]}}}}
    loop = loop_of({"work": prog(code), "verify": reject}, [{"from": "work", "to": "verify"}],
                   iteration={"max_rounds": 2})
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    outs = [e["payload"]["result"]["output"] for e in read_events(out.run_dir)
            if e["type"] == "node_finished" and e["node"] == "work"]
    assert outs == [{"seen": False}, {"seen": False}]


def test_i2_restore_keeps_ignored_files_only_round_start_cleans_them(tmp_path, repo, write_loop):
    """2026-10-29 engine-fix3（B5）起整树恢复也不动被忽略文件（原先 clean -X）；只有轮开始前 reentry 的回滚（ignored=True）清。"""
    (repo / ".gitignore").write_text("build/\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore build")
    gate = {"kind": "gate", "params": {"mode": "human", "prompt": "停一下"}}
    out = asyncio.run(run(write_loop(loop_of({"work": prog(WRITE_DONE), "hold": gate},
                                             [{"from": "work", "to": "hold"}])), opts(tmp_path, repo)))
    ws = out.run_dir / "workspace"
    store = Store.open(out.run_dir)
    try:
        runner = Runner(store, RunOptions(env={}))
        tree = asyncio.run(workspace.tree_hash(ws))
        (ws / "build").mkdir()
        (ws / "build" / "cache.txt").write_text("stale")
        asyncio.run(runner._restore(tree, ["done.txt"]))
        assert (ws / "build" / "cache.txt").exists()
        (ws / "done.txt").write_text("changed")
        asyncio.run(runner._restore(tree))
        assert (ws / "build" / "cache.txt").exists() and (ws / "done.txt").read_text() == "x"
        asyncio.run(runner._restore(tree, ignored=True))
        assert not (ws / "build").exists() and (ws / "done.txt").read_text() == "x"
    finally:
        store.close()


# ---- R6/R7：后端/输出故障不生成"请修改"的理由；judge 理由为空也照实告诉 agent（2026-11-01 M2，原为不注入） ----

@pytest.mark.parametrize("case", ["judge_invalid_output", "agent_backend_error", "judge_block_no_reasons"])
def test_r6_r7_infra_failures_do_not_become_fix_requests(tmp_path, repo, write_loop, monkeypatch, case):
    tasks, verdicts = [], []

    class Agent:
        async def run(self, task, *args, **kwargs):
            tasks.append(task)
            if case == "agent_backend_error" and len(tasks) == 1:
                raise RuntimeFailure("backend_error", "claude result 报告失败：API Error: overloaded")
            return BackendResult("session", "写好了", {}, 0)

    class Judge:
        async def run(self, *args, **kwargs):
            verdicts.append(1)
            first = len(verdicts) == 1 and case != "agent_backend_error"
            if first and case == "judge_invalid_output":
                # 围栏 JSON 已合法（runtime-fix R6），用真正不是 JSON 的文本制造 invalid_output。
                return BackendResult("judge", "我觉得还行", {}, 0)
            if first:
                return BackendResult("judge", json.dumps({"verdict": "block", "reasons": []}), {}, 0)
            return BackendResult("judge", json.dumps({"verdict": "pass", "reasons": []}), {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Agent())
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Judge())
    retry = {"from": "write", "max": 1}
    loop = loop_of({"write": {"kind": "agent", "params": {"task": "写 README", "backend": "fake"},
                              **({"retry": retry} if case == "agent_backend_error" else {})},
                    "purpose": {"kind": "judge", "params": {"prompt": "审", "backend": "fake"}, "retry": retry}},
                   [{"from": "write", "to": "purpose"}])
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.status == "success", out
    retry_event = next(e for e in read_events(out.run_dir) if e["type"] == "retry_scheduled")
    note = retry_event["payload"].get("note")
    if case == "judge_block_no_reasons":   # M2：理由为空仍是一次否决，写"未给理由"并交给重跑的 agent
        assert note == "write 在本运行里已被否决 1 次，理由按时间：\n第 1 轮第 1 次尝试，purpose 判 block：未给理由"
        assert retry_event["node"] == "write"
        assert len(tasks) == 2 and tasks[1] == "写 README\n" + note + "\n最近一次的改动已撤回，工作区是它开始前的样子，请避开这些问题重新做"
    else:
        trigger = "purpose" if case == "judge_invalid_output" else "write"
        assert retry_event["node"] == retry_event["payload"]["trigger"] == trigger
        assert note == f"{trigger} 后端/输出失败，原地重跑第 1 次"
        assert len(tasks) == (1 if case == "judge_invalid_output" else 2)
        if case == "agent_backend_error":   # 原地重跑拿到的是原任务，不夹任何"请修改"的理由（旧句式已不存在，改为逐字比）
            assert tasks[1] == tasks[0] == "写 README"

"""第五轮审计 P 线（runtime-fix5）离线回归：用量判定、call.model、git 故障归类、git 轻路径、发布覆盖检查。"""
import asyncio
import json
import os
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from pulseloop.kernel import events as E, scheduler
from pulseloop.kernel.events import digest
from pulseloop.kernel.state import INFRA_ERROR_KINDS, State, reduce
from pulseloop.runtime import supervisor, workspace
from pulseloop.runtime.backends.base import BackendResult, add_usage
from pulseloop.runtime.backends.opencode import _this_turn
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.supervisor import ProcResult
from pulseloop.runtime.support import RuntimeFailure, usable_number, usage as sanitize_usage

HUGE = 10 ** 400   # 超出 float 范围：math.isfinite 会抛 OverflowError


def notes(progress):
    return [p["note"] for p in progress if "note" in p]


# ---- P1：用量里"不可用的数"只有一个判定 ----

@pytest.mark.parametrize("value, usable", [
    (0, True), (7, True), (1.5, True), (10 ** 300, True),
    (HUGE, False), (-HUGE, False), (float("inf"), False), (float("-inf"), False), (float("nan"), False),
    (-1, False), (True, False), (False, False), ("1", False), (None, False), ([1], False),
])
def test_p1_usable_number_single_rule(value, usable):
    assert usable_number(value) is usable


def test_p1_add_usage_drops_huge_int_without_raising():
    total = {"input_tokens": 3}
    dropped = add_usage(total, {"input_tokens": HUGE, "output_tokens": 2, "cache": float("inf")},
                        {"input_tokens": "input_tokens", "output_tokens": "output_tokens", "cache": "cache_read_tokens"})
    assert dropped == ["input_tokens", "cache"]
    assert total == {"input_tokens": 3, "output_tokens": 2}   # 累计不倒退，可用的照加


def test_p1_support_usage_same_rule_for_cost():
    assert sanitize_usage({"input_tokens": HUGE, "output_tokens": 1, "cost": HUGE, "currency": "USD"}) == {"output_tokens": 1}
    assert sanitize_usage({"cost": float("inf"), "currency": "USD"}) == {}
    assert sanitize_usage({"cost": 0.5, "currency": "USD"}) == {"cost": 0.5, "currency": "USD"}


def fake_claude_stream(monkeypatch, result_line):
    lines = [json.dumps({"type": "system", "subtype": "init", "session_id": "s1", "model": "claude-test"}), result_line]

    async def fake(argv, cwd=None, *, on_line=None, **kwargs):
        for line in lines:
            await on_line("stdout", line)
        return ProcResult(0, "\n".join(lines), "", False, False, 0.1)
    monkeypatch.setattr("pulseloop.runtime.backends.claude.run_process", fake)
    monkeypatch.setenv("PULSELOOP_CLAUDE", sys.executable)


def test_p1_claude_huge_usage_node_finishes_and_warns(context, monkeypatch):
    """修前：add_usage 里 math.isfinite(超大整数) 抛 OverflowError，节点被判 provider_error。"""
    fake_claude_stream(monkeypatch, '{"type":"result","subtype":"success","session_id":"s1","result":"ok",'
                                    '"is_error":false,"usage":{"input_tokens":1' + "0" * 400 + ',"output_tokens":5}}')
    result, progress = asyncio.run(run(context("agent", {"task": "t", "backend": "claude"})))
    assert result["status"] == "ok", result.get("error")
    assert "input_tokens" not in result["usage"] and result["usage"]["output_tokens"] == 5
    assert any("input_tokens" in n and "已丢弃" in n for n in notes(progress))


@pytest.mark.parametrize("cost", ["Infinity", "1" + "0" * 400], ids=["inf", "huge"])
def test_p1_claude_unusable_cost_dropped_with_warning(context, monkeypatch, cost):
    """修前：claude 的 cost == cost and cost >= 0 放行正无穷（超大整数则在节点层才被丢）。"""
    fake_claude_stream(monkeypatch, '{"type":"result","subtype":"success","session_id":"s1","result":"ok",'
                                    f'"is_error":false,"usage":{{"output_tokens":5}},"total_cost_usd":{cost}}}')
    result, progress = asyncio.run(run(context("agent", {"task": "t", "backend": "claude"})))
    assert result["status"] == "ok", result.get("error")
    assert "cost" not in result["usage"]
    assert any("total_cost_usd" in n for n in notes(progress))


@pytest.mark.parametrize("cost", [float("inf"), HUGE], ids=["inf", "huge"])
def test_p1_opencode_unusable_cost_dropped(cost):
    record = {"messages": [{"type": "user"}, {"type": "assistant", "agent": "pulseloop-write",
                                               "tokens": {"input": 1, "output": 2}, "cost": cost}]}
    usage, dropped, *_ = _this_turn(record)
    assert "cost" not in usage and "cost" in dropped


# ---- P2：后端没报模型时保留参数里的 model ----

class SilentBackend:
    def __init__(self, result):
        self.result = result

    async def run(self, task, cwd, env, **kwargs):
        return self.result


def no_model_attr(summary):
    return SimpleNamespace(session_id="sid", summary=summary, usage={}, exit_code=0, stdout="", stderr="")


VERDICT = '{"verdict":"pass","reasons":["ok"]}'


@pytest.mark.parametrize("kind, module, summary", [("agent", "agent", "done"), ("judge", "judge", VERDICT)])
@pytest.mark.parametrize("reported, params_model, expected", [
    ("", "kimi-code/k3", "kimi-code/k3"),         # 没报：保留参数
    (None, "kimi-code/k3", "kimi-code/k3"),       # 没有这个属性：保留参数
    ("actual-model", "kimi-code/k3", "actual-model"),   # 报了：用后端报的
    ("", None, ""),                                # 两者都没有：空串
])
def test_p2_call_model_keeps_param_when_backend_silent(context, monkeypatch, kind, module, summary,
                                                       reported, params_model, expected):
    result = no_model_attr(summary) if reported is None else BackendResult("sid", summary, {}, 0, model=reported)
    monkeypatch.setattr(f"pulseloop.runtime.nodes.{module}.plugin", lambda group, name: SilentBackend(result))
    params = {"backend": "x", "task": "t", "prompt": "判"}
    if params_model is not None:
        params["model"] = params_model
    node_result, _ = asyncio.run(run(context(kind, params)))
    assert node_result["status"] == "ok", node_result.get("error")
    assert node_result["call"]["model"] == expected


def test_p2_stream_reported_model_survives_empty_final(context, monkeypatch):
    """流里 model 事件报过实际模型，最终 BackendResult.model 为空时不再被覆盖成空串。"""
    class Streaming:
        async def run(self, task, cwd, env, on_event=None, **kwargs):
            value = on_event({"type": "model", "model": "from-stream"})
            if asyncio.iscoroutine(value):
                await value
            return BackendResult("sid", "done", {}, 0, model="")
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda group, name: Streaming())
    node_result, _ = asyncio.run(run(context("agent", {"backend": "x", "task": "t", "model": "param"})))
    assert node_result["call"]["model"] == "from-stream"


# ---- P3：runtime 自己的 git 故障是基础设施失败（provider_error），不是业务否决 ----

class Done:
    def __init__(self, before=None):
        self.before = before

    async def run(self, task, cwd, env, **kwargs):
        if self.before:
            self.before(cwd)
        return BackendResult("sid", "done", {}, 0)


def break_head(cwd):
    # 节点跑完后的快照（read-tree HEAD）必然失败：HEAD 指向不存在的引用写法
    (cwd / ".git" / "HEAD").write_text("garbage\n")


@pytest.mark.parametrize("where", ["before", "after"])
def test_p3_snapshot_git_failure_is_provider_error(context, monkeypatch, tmp_path, where):
    """修前 error.kind 为 exit_code（不在 INFRA_ERROR_KINDS 里，走业务重试耗 retry.max）。"""
    ctx = context("agent", {"backend": "x", "task": "t"})
    if where == "before":   # 工作区不是 git 仓库：节点前的快照失败
        plain = tmp_path / "plain"
        plain.mkdir()
        ctx = replace(ctx, workspace=plain)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin",
                        lambda group, name: Done(break_head if where == "after" else None))
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "provider_error" and result["error"]["exit_code"] == 128
    assert result["error"]["kind"] in INFRA_ERROR_KINDS


def test_p3_workspace_git_nonzero_is_provider_error(repo):
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(workspace.git(repo, "rev-parse", "--verify", "no-such-ref"))
    assert caught.value.error["kind"] == "provider_error"


def test_p3_program_own_nonzero_exit_still_exit_code(context):
    """program 节点自己的命令非零退出口径不变。"""
    result, _ = asyncio.run(run(context("program", {"argv": [sys.executable, "-c", "import sys; sys.exit(3)"]})))
    assert result["status"] == "failed" and result["error"]["kind"] == "exit_code"


def _infra_loop():
    return {
        "schema": "pulseloop.loop/2", "name": "infra", "nodes": {
            "prepare": {"kind": "agent", "params": {"task": "准备"}},
            "work": {"kind": "agent", "params": {"task": "做"}, "retry": {"from": "prepare", "max": 1}},
            "recover": {"kind": "notify", "params": {"message": "收尾"}, "ends": "failure"},
        },
        "edges": [{"from": "prepare", "to": "work"}, {"from": "work", "to": "recover", "when": {"on_failure": True}}],
    }


def _plan_after(loop, failed):
    c = {"run_id": "r", "ts": "2026-11-12T10:00:00Z", "branch": "main", "round": 1}
    oid = "b" * 40
    ok = {"schema": "pulseloop.result/2", "node": "prepare", "kind": "agent", "attempt": 1, "status": "ok",
          "started_at": c["ts"], "finished_at": c["ts"], "input_digest": "sha256:" + "0" * 64,
          "output": {"summary": "s", "changed_files": [], "session_id": "s"},
          "output_digest": digest({"summary": "s", "changed_files": [], "session_id": "s"}),
          "call": {"provider": "x", "model": "", "temperature": None, "prompt_digest": "sha256:" + "0" * 64},
          "workspace": {"tree_before": oid, "tree_after": oid, "changed_files": []}}
    s = State()
    events = [
        E.run_started(run_id="r", ts=c["ts"], loop_name="infra", loop_digest=digest(loop), vars={},
                      workspace="/w", baseline_commit="a" * 40),
        E.round_started(**{k: c[k] for k in ("run_id", "ts", "branch", "round")}, base_commit="a" * 40, base_tree=oid),
        E.node_started(**c, node="prepare", attempt=1, input_digest=ok["input_digest"]),
        E.node_finished(**c, result=ok),
        E.node_started(**c, node="work", attempt=1, input_digest=failed["input_digest"]),
        E.node_failed(**c, result=failed),
    ]
    for seq, ev in enumerate(events, 1):
        s = reduce(s, {**ev, "seq": seq}, loop=loop)
    return scheduler.plan(loop, s)


def test_p3_snapshot_git_failure_schedules_in_place_rerun(context, monkeypatch):
    """节点级：快照 git 失败的真实结果交给调度，得到原地重跑自身（耗 infra_retries），不是回到 retry.from。"""
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda group, name: Done(break_head))
    failed, _ = asyncio.run(run(replace(context("agent", {"backend": "x", "task": "t"}), node_id="work")))
    assert failed["status"] == "failed" and failed["error"]["kind"] == "provider_error"
    plan = _plan_after(_infra_loop(), failed)
    assert [(r.target, r.trigger, r.infrastructure) for r in plan.retry] == [("work", "work", True)]
    # 对照：同一结果若仍是修前的 exit_code，调度回到 retry.from（prepare），耗业务重试配额
    legacy = {**failed, "error": {**failed["error"], "kind": "exit_code"}}
    plan = _plan_after(_infra_loop(), legacy)
    assert [(r.target, r.trigger, r.infrastructure) for r in plan.retry] == [("prepare", "work", False)]


# ---- P4：workspace 的 git 走轻路径；git 环境关自动维护 ----

def count_session_scans(monkeypatch):
    calls = []
    original = supervisor._session_members

    async def counted(session):
        calls.append(session)
        return await original(session)
    monkeypatch.setattr(supervisor, "_session_members", counted)
    return calls


def test_p4_tree_hash_does_no_session_enumeration(repo, monkeypatch):
    calls = count_session_scans(monkeypatch)
    asyncio.run(workspace.tree_hash(repo))
    assert calls == []


def test_p4_non_git_run_process_still_enumerates(monkeypatch):
    calls = count_session_scans(monkeypatch)
    result = asyncio.run(supervisor.run_process(["true"]))
    assert result.exit_code == 0 and len(calls) == 1


def test_p4_light_path_timeout_still_reclaims_session(monkeypatch):
    calls = count_session_scans(monkeypatch)
    result = asyncio.run(supervisor.run_process([sys.executable, "-c", "import time; time.sleep(30)"],
                                                timeout=0.3, reap_on_exit=False))
    assert result.timed_out and calls   # 超时路径照旧枚举并回收整个会话


def test_p4_light_path_falls_back_when_descendant_holds_pipe(tmp_path):
    """正常退出但后代仍持有管道：2 秒内等不到 EOF，退回整会话回收，后代被杀。"""
    pid_file = tmp_path / "child.pid"
    script = ("import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
              f"open({str(pid_file)!r}, 'w').write(str(p.pid))")
    result = asyncio.run(supervisor.run_process([sys.executable, "-c", script], timeout=30, reap_on_exit=False))
    assert result.exit_code == 0
    child = int(pid_file.read_text())
    assert any(not alive(child) for _ in poll(5))


def alive(pid):
    """僵尸算已死：kill(pid, 0) 对僵尸仍成功，所以看 ps 的状态列。"""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and "Z" not in state


def poll(seconds):
    import time
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        yield
        time.sleep(0.05)


def test_p4_every_workspace_git_env_disables_auto_maintenance(repo, monkeypatch, tmp_path):
    seen = []
    original = workspace.run_process

    async def record(argv, **kwargs):
        seen.append((argv, kwargs.get("env") or {}, kwargs.get("reap_on_exit")))
        return await original(argv, **kwargs)
    monkeypatch.setattr(workspace, "run_process", record)

    async def scenario():
        (repo / "new.txt").write_text("x\n")
        base = await workspace.git(repo, "rev-parse", "HEAD")
        await workspace.changed_files(repo, await workspace.git(repo, "rev-parse", "HEAD^{tree}"))
        await workspace.dirty_paths(repo)
        await workspace.commit(repo, "trunk", "提交")                # parent=None 路径（含 diff --cached --quiet）
        (repo / "more.txt").write_text("y\n")
        await workspace.commit(repo, "trunk", "再提交", parent=base)  # commit-tree 路径
        await workspace.git(repo, "branch", "target", base)
        await workspace.publish(repo, "trunk", "target", ff_only=False)   # merge-base / merge-tree 路径
    asyncio.run(scenario())
    assert {argv[3] for argv, _, _ in seen} >= {"read-tree", "add", "write-tree", "status", "diff", "commit-tree",
                                                 "merge-base", "update-ref"}
    for argv, env, reap in seen:
        assert reap is False, argv
        pairs = {(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))}
        assert {("core.hooksPath", os.devnull), ("gc.auto", "0"), ("maintenance.auto", "false"), ("core.fsmonitor", "false")} <= pairs, argv


# ---- P5：发布前覆盖检查线性化，判定与修前完全相同 ----

def quadratic_reference(untracked, incoming):
    """修前（fa3e8fc）的两两比较，作判定对照。"""
    return any(any(name and (local == name or local.startswith(name + "/") or name.startswith(local + "/"))
                   for name in incoming) for local in filter(None, untracked))


@pytest.mark.parametrize("untracked, incoming, conflict", [
    (["a"], ["a/x.py"], True),            # 未跟踪文件与待发布目录同名
    (["a/x.py"], ["a"], True),            # 未跟踪目录（其中的文件）与待发布文件同名
    (["a"], ["ab/x.py"], False),          # 同前缀互不相干：a 与 ab
    (["ab/y"], ["a/x.py"], False),        # 同前缀互不相干：ab 与 a
    (["b/y"], ["a/x.py"], False),         # 完全无关
    (["a/y"], ["a/x.py"], False),         # 同一目录下的兄弟文件
    (["a"], ["a"], True),
    (["a/b/c/d"], ["a/b"], True), (["a"], ["a/b/c/d"], True),
    (["", "b"], ["", "a"], False),
])
def test_p5_overwrite_verdicts(untracked, incoming, conflict):
    assert workspace._overwrites(untracked, incoming) is conflict
    assert quadratic_reference(untracked, incoming) is conflict


def test_p5_same_verdict_as_quadratic_on_generated_paths():
    import random
    rng = random.Random(5)
    names = ["a", "ab", "a/b", "a/bc", "a/b/c", "b", "b/a", "ab/c", "a.b", "a/b.c"]
    for _ in range(2000):
        untracked = rng.sample(names, rng.randint(0, 3))
        incoming = rng.sample(names, rng.randint(0, 3))
        assert workspace._overwrites(untracked, incoming) == quadratic_reference(untracked, incoming), (untracked, incoming)


def test_p5_check_publish_target_is_linear(monkeypatch):
    import time
    untracked = [f"node_modules/p{i}/f.js" for i in range(4000)]
    incoming = [f"src/m{i}.py" for i in range(4000)]

    async def fake_git(path, *args, env=None, **kwargs):
        return "\0".join(untracked if args[0] == "ls-files" else incoming)
    monkeypatch.setattr(workspace, "git", fake_git)
    started = time.perf_counter()
    asyncio.run(workspace._check_publish_target("/unused", "deadbeef", clean=False))
    assert time.perf_counter() - started < 0.1   # 修前约 1.4–2.1 秒


def test_p5_conflict_error_text_unchanged(repo, monkeypatch):
    async def fake_git(path, *args, env=None, **kwargs):
        return "a" if args[0] == "ls-files" else "a/x.py"
    monkeypatch.setattr(workspace, "git", fake_git)
    with pytest.raises(workspace.PublishError, match="^发布会覆盖目标工作树的 ignored/untracked 文件$"):
        asyncio.run(workspace._check_publish_target("/unused", "deadbeef", clean=False))


# ---- P6：没人用的代码删掉，publish 复用 worktree_for_branch ----

def test_p6_dead_helpers_removed():
    for name in ("revert_files", "_publish_env", "_publish_git"):
        assert not hasattr(workspace, name), name


def test_p6_publish_finds_checked_out_target_via_worktree_for_branch(repo, tmp_path, monkeypatch):
    calls = []
    original = workspace.worktree_for_branch

    async def recorded(path, branch):
        calls.append(branch)
        return await original(path, branch)
    monkeypatch.setattr(workspace, "worktree_for_branch", recorded)

    async def scenario():
        work = await workspace.materialize(repo, "HEAD", tmp_path / "work\nline")   # 路径带换行
        (work / "done").write_text("hi")
        commit = await workspace.commit(work, "candidate", "候选")
        return await workspace.publish(repo, commit, "trunk", True)
    published = asyncio.run(scenario())
    assert calls == ["trunk"]
    assert (repo / "done").read_text() == "hi"   # 检出的目标工作树被同步
    assert published["tree"] == subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True).strip()


# ---- P7：aig 的 JSON 报告 stdout 严格 UTF-8（与 program 同口径，R18） ----

def test_p7_aig_invalid_utf8_report_is_invalid_output(context, tmp_path):
    """修前：非法字节被替换成 U+FFFD 后照常解析，节点 ok。"""
    code = 'import os; os.write(1, b\'{"status":"pass","errors":[],"note":"\\xff"}\'); os.write(2, b"\\xff")'
    result, _ = asyncio.run(run(context("check", {"provider": "aig", "args": {"argv": [sys.executable, "-c", code]}})))
    assert result["status"] == "failed" and result["error"]["kind"] == "invalid_output"
    assert "UTF-8" in result["error"]["message"]
    assert "stdout" in result["artifacts"]   # 原始输出照落产物


def test_p7_aig_valid_utf8_report_still_passes(context):
    code = 'print(\'{"status":"pass","errors":[],"note":"\\u4e2d\\ufffd"}\')'
    result, _ = asyncio.run(run(context("check", {"provider": "aig", "args": {"argv": [sys.executable, "-c", code]}})))
    assert result["status"] == "ok" and result["output"]["status"] == "pass"
    assert result["output"]["data"]["note"] == "中\ufffd"

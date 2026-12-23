"""服务编排与云端接力、中断恢复、并发/回滚/清理/GC/账本/稳健性回归单测（纯离线）。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pulseloop.kernel import events as E, executors as KX
from pulseloop.kernel.state import State, fold
from pulseloop.runtime import executors_config as ec, ledger_io, workspace
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.nodes import agent as agent_node, base as nodes_base, judge as judge_node
from pulseloop.services import executor_run, executors as executors_svc, gc as gc_svc, inspect as inspect_svc
from pulseloop.services import progress as progress_svc, rounds as rounds_svc, run as run_svc, simulate as sim_svc
from pulseloop.services.resume import resume
from pulseloop.services.run import INFRA_NOTE, RunOptions, Runner, _is_pure_cloud_loop, run
from tests.services.services_helpers import git, read_events

pytestmark = pytest.mark.integration


def _sha(ch: str) -> str:
    return ch * 40


def _write_loop(tmp_path: Path, loop: dict, name: str = "loop.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    return path


def _prog(code: str, *, output_schema: dict | None = None) -> dict:
    import sys

    params: dict = {"argv": [sys.executable, "-c", code]}
    if output_schema is not None:
        params["output_schema"] = output_schema
    return {"kind": "program", "params": params, "timeout_seconds": 30, "infra_retries": 0}


# ---------------------------------------------------------------------------
# 1. 纯云端接力编排、默认分支唯一性、redo 隔离、串行 agent/judge、_is_pure_cloud_loop、恢复一致性
# ---------------------------------------------------------------------------

def test_is_pure_cloud_loop_rejects_local_iteration_programs_and_multi_round():
    base = {
        "nodes": {
            "impl": {"kind": "agent", "params": {"backend": "agy-cloud", "model": "gemini-4-neon-high", "task": "x"}},
            "audit": {"kind": "judge", "params": {"backend": "codex-cloud", "model": "gpt-6.3-astra", "prompt": "y"}},
        },
        "edges": [{"from": "impl", "to": "audit"}],
    }
    assert _is_pure_cloud_loop({**base, "iteration": {"max_rounds": 1}}) is True
    assert _is_pure_cloud_loop({**base, "iteration": {"max_rounds": 2}}) is False
    assert _is_pure_cloud_loop({**base, "iteration": {"max_rounds": 1, "decide": {"argv": ["true"], "timeout_seconds": 10}}}) is False
    assert _is_pure_cloud_loop({**base, "iteration": {"max_rounds": 1, "exit": [{"program": {"argv": ["true"], "timeout_seconds": 10}}]}}) is False
    assert _is_pure_cloud_loop({**base, "iteration": {"max_rounds": 1, "accept": {"program": {"argv": ["true"], "timeout_seconds": 10}}}}) is False


def test_cloud_branch_uniqueness_and_redo_infra_isolation(tmp_path: Path, repo: Path):
    def make_runner(loop_name: str, run_id: str, env: dict | None = None) -> Runner:
        r = Runner.__new__(Runner)
        r.loop = {"name": loop_name}
        r.store = SimpleNamespace(dir=tmp_path / run_id)
        r.env_source = dict(env or {})
        return r

    r_a = make_runner("loop_a", "job")
    r_b = make_runner("loop_b", "job")
    r_a_r2 = make_runner("loop_a", "job-r2")
    assert r_a._cloud_branch("main", 1) != r_b._cloud_branch("main", 1)
    assert r_a._cloud_branch("main", 2) != r_a_r2._cloud_branch("main", 1)
    assert r_a._cloud_branch("main", 1) == "pl-cloud/loop_a/job/r1"
    assert r_a._cloud_branch("main", 2) == "pl-cloud/loop_a/job/r2"
    assert r_a_r2._cloud_branch("main", 1) == "pl-cloud/loop_a/job-r2/r1"
    assert r_a._cloud_branch("main", 1, attempt=2) == "pl-cloud/loop_a/job/r1-a2"
    r_exp = make_runner("loop_a", "job", {"PULSELOOP_CLOUD_BRANCH": "refs/heads/feat/custom"})
    assert r_exp._cloud_branch("main", 1) == "feat/custom"
    assert r_exp._cloud_branch("main", 1, attempt=2) == "feat/custom-a2"


def test_serial_cloud_agents_judge_latest_agent_ref_and_redo_isolation(tmp_path: Path, repo: Path, monkeypatch):
    """A -> B -> M(model 带业务 remote_ref) -> J(judge):
    - B 首跑继承 A 的 remote_ref
    - J 忽略 M 的业务 remote_ref，选拓扑最新 agent B 的 remote_ref（而非 A）
    - J 以 redo 打回 A 后，A 第 2 次尝试隔离到 -a2 分支且不带旧 remote_ref，B 第 2 次继承 A 的新分支
    """
    calls: list[dict] = []
    base_sha = _sha("a")
    counter = {"a": 0, "b": 0, "j": 0}

    class FakeCloud:
        async def run(self, task, workspace, env, session_id=None, system=None, model=None, on_event=None,
                      timeout=120, idle_timeout=None, read_only=False, effort=None, network=True,
                      cloud_relay=None, cloud_branch=None, remote_ref=None):
            calls.append({
                "read_only": read_only,
                "cloud_relay": cloud_relay,
                "cloud_branch": cloud_branch,
                "remote_ref": remote_ref,
                "task": task,
                "session_id": session_id,
            })
            if read_only:
                counter["j"] += 1
                verdict = "block" if counter["j"] == 1 else "pass"
                return BackendResult(
                    summary=json.dumps({"verdict": verdict, "reasons": [f"j-{counter['j']}"]}),
                    session_id=f"j-{counter['j']}",
                    exit_code=0,
                    stdout="",
                    stderr="",
                    usage={},
                )
            if "STEP_A" in task:
                counter["a"] += 1
                sha = _sha("1") if counter["a"] == 1 else _sha("3")
                return BackendResult(
                    summary=f"a-{counter['a']}",
                    session_id=f"sa-{counter['a']}",
                    exit_code=0,
                    stdout="",
                    stderr="",
                    usage={},
                    remote_ref={"branch": cloud_branch, "base_sha": base_sha, "commit_sha": sha},
                )
            counter["b"] += 1
            sha = _sha("2") if counter["b"] == 1 else _sha("4")
            return BackendResult(
                summary=f"b-{counter['b']}",
                session_id=f"sb-{counter['b']}",
                exit_code=0,
                stdout="",
                stderr="",
                usage={},
                remote_ref={"branch": cloud_branch, "base_sha": base_sha, "commit_sha": sha},
            )

    class FakeModelProvider:
        default_model = "deepseek-v4-flash"

        async def complete(self, prompt, *, env=None, model=None, system=None, temperature=1,
                           output_schema=None, timeout=120):
            return SimpleNamespace(
                content={"remote_ref": {"branch": "hijack", "base_sha": _sha("9"), "commit_sha": _sha("8")}},
                usage={},
            )

    from pulseloop.runtime import support as rt_support
    orig_plugin = rt_support.plugin

    def fake_plugin(group, name):
        if group == "backends" and name in ("agy-cloud", "codex-cloud"):
            return FakeCloud()
        if group == "models":
            return FakeModelProvider()
        return orig_plugin(group, name)

    monkeypatch.setattr(rt_support, "plugin", fake_plugin)
    monkeypatch.setattr(agent_node, "plugin", fake_plugin)
    monkeypatch.setattr(judge_node, "plugin", fake_plugin)
    from pulseloop.runtime.nodes import model as model_node
    monkeypatch.setattr(model_node, "plugin", fake_plugin)

    loop = {
        "schema": "pulseloop.loop/2",
        "name": "serial_cloud",
        "nodes": {
            "a": {"kind": "agent", "params": {"backend": "agy-cloud", "model": "gemini-4-neon-high", "task": "STEP_A"}, "infra_retries": 0},
            "b": {"kind": "agent", "params": {"backend": "agy-cloud", "model": "gemini-4-neon-high", "task": "STEP_B"}, "infra_retries": 0},
            "m": {"kind": "model", "params": {"provider": "deepseek", "model": "deepseek-v4-flash", "prompt": "extract",
                                              "output_schema": {"type": "object"}}, "infra_retries": 0},
            "j": {
                "kind": "judge",
                "params": {"backend": "codex-cloud", "model": "gpt-6.3-astra", "prompt": "audit"},
                "infra_retries": 0,
                "retry": {"from": "a", "max": 2, "mode": "redo", "when": {"field": "verdict", "equals": "block"}},
            },
        },
        "edges": [
            {"from": "a", "to": "b"},
            {"from": "b", "to": "m"},
            {"from": "m", "to": "j"},
        ],
        "boundary": {"network": True},
        "iteration": {"max_rounds": 1},
    }
    out = asyncio.run(run(_write_loop(tmp_path, loop), RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="r01", env={})))
    assert out.status == "success", out
    assert len(calls) == 6  # a1, b1, j1, a2, b2, j2
    a1, b1, j1, a2, b2, j2 = calls
    assert a1["cloud_relay"] is True and a1["cloud_branch"] == "pl-cloud/serial_cloud/r01/r1" and a1["remote_ref"] is None
    assert b1["cloud_relay"] is True and b1["cloud_branch"] == "pl-cloud/serial_cloud/r01/r1"
    assert b1["remote_ref"]["commit_sha"] == _sha("1")
    # judge 选拓扑最新的 agent B（sha 2），绝不选 M 的 hijack 或更早的 A（sha 1）
    assert j1["remote_ref"]["commit_sha"] == _sha("2") and j1["remote_ref"]["branch"] == "pl-cloud/serial_cloud/r01/r1"
    # redo 打回 A：隔离分支 -a2，从基线起跑（remote_ref=None）
    assert a2["cloud_branch"] == "pl-cloud/serial_cloud/r01/r1-a2" and a2["remote_ref"] is None
    # B 第 2 次是下游首次承接 A2 的新产出：沿用 A2 的 -a2 分支和 commit_sha
    assert b2["cloud_branch"] == "pl-cloud/serial_cloud/r01/r1-a2" and b2["remote_ref"]["commit_sha"] == _sha("3")
    assert j2["remote_ref"]["commit_sha"] == _sha("4") and j2["remote_ref"]["branch"] == "pl-cloud/serial_cloud/r01/r1-a2"


def test_cloud_relay_explicit_zero_overrides_pure_cloud_and_judge_direct(tmp_path: Path, repo: Path, monkeypatch):
    """PULSELOOP_CLOUD_RELAY=0 最高优先：即使纯云端 loop 或显式 cloud_relay=True，也不启用接力。"""
    seen: list[dict] = []

    class FakeCloud:
        async def run(self, task, workspace, env, session_id=None, system=None, model=None, on_event=None,
                      timeout=120, idle_timeout=None, read_only=False, effort=None, network=True,
                      cloud_relay=None, cloud_branch=None, remote_ref=None):
            seen.append({"read_only": read_only, "cloud_relay": cloud_relay, "cloud_branch": cloud_branch,
                         "remote_ref": remote_ref, "task": task})
            if read_only:
                return BackendResult(summary='{"verdict":"pass","reasons":["ok"]}', session_id="j1",
                                     exit_code=0, stdout="", stderr="", usage={})
            return BackendResult(summary="done", session_id="a1", exit_code=0, stdout="", stderr="", usage={},
                                 remote_ref={"branch": "b", "base_sha": _sha("a"), "commit_sha": _sha("b")})

    monkeypatch.setattr(agent_node, "plugin", lambda g, n: FakeCloud())
    monkeypatch.setattr(judge_node, "plugin", lambda g, n: FakeCloud())

    loop = {
        "schema": "pulseloop.loop/2",
        "name": "pure_disabled",
        "nodes": {
            "a": {"kind": "agent", "params": {"backend": "agy-cloud", "model": "gemini-4-neon-high", "task": "go"}, "infra_retries": 0},
            "j": {"kind": "judge", "params": {"backend": "codex-cloud", "model": "gpt-6.3-astra", "prompt": "check"}, "infra_retries": 0},
        },
        "edges": [{"from": "a", "to": "j"}],
        "boundary": {"network": True},
        "iteration": {"max_rounds": 1},
    }
    out = asyncio.run(run(_write_loop(tmp_path, loop),
                          RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="off-1",
                                     env={"PULSELOOP_CLOUD_RELAY": "0"})))
    assert out.status == "success", out
    assert all(c["cloud_relay"] is False and c["remote_ref"] is None and c["cloud_branch"] is None for c in seen)

    # 直接调用 nodes/judge.py：即使传入 cloud_relay=True，env 中 PULSELOOP_CLOUD_RELAY=0 仍最高优先
    ctx = nodes_base.NodeContext(
        loop=loop, node_id="j", node_def=loop["nodes"]["j"], attempt=1,
        params=loop["nodes"]["j"]["params"],
        inputs={"a": {"summary": "done", "remote_ref": {"branch": "b", "base_sha": _sha("a"), "commit_sha": _sha("b")}}},
        vars={}, input_digest="sha256:0", workspace=repo, run_dir=tmp_path, node_dir=tmp_path / "n",
        env={"PULSELOOP_CLOUD_RELAY": "0"}, cloud_relay=True,
        prior_remote_ref={"branch": "b", "base_sha": _sha("a"), "commit_sha": _sha("b")},
    )
    assert judge_node._upstream_remote_ref(ctx) is None


def test_agent_node_converts_non_string_template_with_as_text(tmp_path: Path, repo: Path, monkeypatch):
    captured: list[tuple] = []

    class FakeBackend:
        async def run(self, task, workspace, env, session_id=None, system=None, model=None, on_event=None,
                      timeout=120, idle_timeout=None, effort=None, network=True, **kw):
            captured.append((task, system))
            return BackendResult(summary="ok", session_id="s1", exit_code=0, stdout="", stderr="", usage={})

    monkeypatch.setattr(agent_node, "plugin", lambda g, n: FakeBackend())
    ctx = nodes_base.NodeContext(
        loop={"nodes": {"a": {"kind": "agent"}}, "edges": [], "boundary": {}},
        node_id="a", node_def={"kind": "agent"}, attempt=2,
        params={"backend": "dsh", "task": {"steps": [1, 2]}, "system": ["rule1"]},
        inputs={}, vars={}, input_digest=E.digest("a"), workspace=repo, run_dir=tmp_path, node_dir=tmp_path / "n",
        env={}, retry_note="请修正", retry_mode=None,
    )
    res, _ = asyncio.run(agent_node.run(ctx))
    assert res["status"] == "ok"
    assert captured[0][0].startswith('{"steps":[1,2]}\n请修正')
    assert captured[0][1] == '["rule1"]'


def test_cloud_relay_resume_keeps_upstream_branch_across_env_change(tmp_path: Path, repo: Path, monkeypatch):
    """恢复一致性：第一阶段用 PULSELOOP_CLOUD_BRANCH=feat-orig，暂停后换 PULSELOOP_CLOUD_BRANCH=feat-new 续跑，
    后续串行 agent 与 continue 重试仍沿用 feat-orig。"""
    seen_branches: list[tuple[str, str | None]] = []
    base_sha = _sha("a")

    class FakeCloud:
        async def run(self, task, workspace, env, session_id=None, system=None, model=None, on_event=None,
                      timeout=120, idle_timeout=None, read_only=False, effort=None, network=True,
                      cloud_relay=None, cloud_branch=None, remote_ref=None):
            seen_branches.append((task[:6], cloud_branch))
            sha = _sha("1") if "STEP_A" in task else _sha("2")
            return BackendResult(
                summary="ok", session_id="s1", exit_code=0, stdout="", stderr="", usage={},
                remote_ref={"branch": cloud_branch, "base_sha": base_sha, "commit_sha": sha},
            )

    monkeypatch.setattr(agent_node, "plugin", lambda g, n: FakeCloud())
    loop = {
        "schema": "pulseloop.loop/2",
        "name": "resume_branch_keep",
        "nodes": {
            "a": {"kind": "agent", "params": {"backend": "agy-cloud", "model": "gemini-4-neon-high", "task": "STEP_A"}, "infra_retries": 0},
            "g": {"kind": "gate", "params": {"mode": "human", "reason": "plan_review", "prompt": "go?"}},
            "b": {"kind": "agent", "params": {"backend": "agy-cloud", "model": "gemini-4-neon-high", "task": "STEP_B"}, "infra_retries": 0},
        },
        "edges": [{"from": "a", "to": "g"}, {"from": "g", "to": "b"}],
        "boundary": {"network": True},
        "iteration": {"max_rounds": 1},
    }
    lp = _write_loop(tmp_path, loop)
    paused = asyncio.run(run(lp, RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="res-1",
                                            env={"PULSELOOP_CLOUD_BRANCH": "feat-orig"})))
    assert paused.status == "paused"
    resumed = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "tester"},
                                 options=RunOptions(repo=repo, run_root=tmp_path / "runs",
                                                    env={"PULSELOOP_CLOUD_BRANCH": "feat-changed"})))
    assert resumed.status == "success", resumed
    assert seen_branches == [("STEP_A", "feat-orig"), ("STEP_B", "feat-orig")]


# ---------------------------------------------------------------------------
# 2. [P0-10] 中断恢复漂移核对
# ---------------------------------------------------------------------------

def test_p0_10_interrupted_already_rolled_back_does_not_skip_drift_check(tmp_path: Path, repo: Path):
    """节点曾 interrupted 且已回滚发过 round_candidate 后再发生外来漂移，resume 不得凭 interrupted 跳过漂移核对。"""
    loop = {
        "schema": "pulseloop.loop/2",
        "name": "p0_10_drift",
        "nodes": {
            "work": _prog("from pathlib import Path; Path('work.txt').write_text('ok'); print('{}')"),
            "gate": {"kind": "gate", "params": {"mode": "human", "reason": "plan_review", "prompt": "ok?"}},
        },
        "edges": [{"from": "work", "to": "gate"}],
        "boundary": {"write_paths": ["."]},
        "iteration": {"max_rounds": 1},
    }
    lp = _write_loop(tmp_path, loop)
    opts = RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="p0-10-a")
    paused = asyncio.run(run(lp, opts))
    assert paused.status == "paused"

    # 模拟曾有一次 interrupted 且已完成回滚（随后已有 round_candidate，再暂停）
    from pulseloop.kernel.store import Store
    store = Store.open(paused.run_dir)
    try:
        base_tree = store.state.rounds[0]["base_tree"]
        # 构造另一个带 interrupted + round_candidate 的日志目录测试更直接：
    finally:
        store.close()

    # 干净构造：work attempt 1 interrupted 并已有 round_candidate(base_tree)，此时外人在 workspace 改文件
    d = tmp_path / "runs2" / "runs" / "p0_10_drift" / "synth"
    store2 = Store.create(tmp_path / "runs2", loop, "synth")
    try:
        ws = store2.dir / "workspace"
        base = git(repo, "rev-parse", "HEAD")
        base_tree = git(repo, "rev-parse", f"{base}^{{tree}}")
        git(repo, "worktree", "add", "--detach", str(ws), base)
        (store2.dir / "origin.json").write_text(json.dumps({"loop_path": str(lp), "repo": str(repo)}), encoding="utf-8")
        ts = "2026-12-18T00:00:00Z"
        store2.append(E.run_started(run_id="synth", ts=ts, loop_name="p0_10_drift",
                                    loop_digest=E.digest(loop), vars={}, workspace=str(ws), baseline_commit=base))
        store2.append(E.round_started(run_id="synth", ts=ts, branch="main", round=1,
                                      base_commit=base, base_tree=base_tree, parent_round=None))
        store2.append(E.node_started(run_id="synth", ts=ts, branch="main", round=1,
                                     node="work", attempt=1, input_digest=E.digest("1"), tree_before=base_tree))
        res = {"schema": "pulseloop.result/2", "node": "work", "kind": "program", "attempt": 1,
               "started_at": ts, "finished_at": ts, "input_digest": E.digest("1"), "artifacts": [],
               "status": "failed", "error": {"kind": "interrupted", "message": "interrupted"},
               "workspace": {"tree_before": base_tree, "tree_after": base_tree}}
        store2.append(E.node_failed(run_id="synth", ts=ts, branch="main", round=1, result=res))
        store2.append(E.round_candidate(run_id="synth", ts=ts, branch="main", round=1, tree=base_tree, changed_files=[]))
    finally:
        store2.close()

    # 外来修改落盘
    foreign = store2.dir / "workspace" / "foreign.txt"
    foreign.write_text("intruder\n", encoding="utf-8")

    out = asyncio.run(resume(store2.dir, options=RunOptions(repo=repo, run_root=tmp_path / "runs2", cleanup=True)))
    assert out.status == "failure" and out.stop_reason == "unrecoverable", out
    assert "round_candidate.tree 不符" in (out.reason or "")
    assert foreign.read_text(encoding="utf-8") == "intruder\n"


def test_p0_10_post_rollback_rechecks_candidate_hash(tmp_path: Path, repo: Path, monkeypatch):
    """孤儿回滚完成后强制复核候选树哈希：若回滚后磁盘与目标树仍不符，必须拒收而非放行。"""
    loop = {
        "schema": "pulseloop.loop/2",
        "name": "p0_10_post",
        "nodes": {"work": _prog("print('{}')")},
        "edges": [],
        "boundary": {"write_paths": ["."]},
        "iteration": {"max_rounds": 1},
    }
    lp = _write_loop(tmp_path, loop)
    from pulseloop.kernel.store import Store
    store = Store.create(tmp_path / "runs", loop, "r1")
    try:
        ws = store.dir / "workspace"
        base = git(repo, "rev-parse", "HEAD")
        base_tree = git(repo, "rev-parse", f"{base}^{{tree}}")
        git(repo, "worktree", "add", "--detach", str(ws), base)
        (store.dir / "origin.json").write_text(json.dumps({"loop_path": str(lp), "repo": str(repo)}), encoding="utf-8")
        ts = "2026-12-18T00:00:00Z"
        store.append(E.run_started(run_id="r1", ts=ts, loop_name="p0_10_post",
                                   loop_digest=E.digest(loop), vars={}, workspace=str(ws), baseline_commit=base))
        store.append(E.round_started(run_id="r1", ts=ts, branch="main", round=1,
                                     base_commit=base, base_tree=base_tree, parent_round=None))
        store.append(E.node_started(run_id="r1", ts=ts, branch="main", round=1,
                                    node="work", attempt=1, input_digest=E.digest("1"), tree_before=base_tree))
    finally:
        store.close()

    orig_restore = rounds_svc.Rounds._restore

    async def restore_with_concurrent_tamper(self, tree, paths=None, *, ignored=False):
        done = await orig_restore(self, tree, paths, ignored=ignored)
        (self.ws / "race.txt").write_text("tamper\n", encoding="utf-8")
        return done

    monkeypatch.setattr(rounds_svc.Rounds, "_restore", restore_with_concurrent_tamper)
    out = asyncio.run(resume(store.dir, options=RunOptions(repo=repo, run_root=tmp_path / "runs")))
    assert out.status == "failure" and out.stop_reason == "unrecoverable", out
    assert "round_candidate.tree 不符" in (out.reason or "")
    assert (store.dir / "workspace" / "race.txt").exists()


# ---------------------------------------------------------------------------
# 3. 并发完成顺序不误判漂移
# ---------------------------------------------------------------------------

def test_parallel_program_finishing_before_model_updates_candidate_without_false_drift(tmp_path: Path, repo: Path, monkeypatch):
    """已有 candidate_tree 后，program 先于并行的慢 model 完成，应按 tree_after 立即更新候选树而不误判漂移。"""
    class SlowModel:
        default_model = "deepseek-v4-flash"

        async def complete(self, prompt, *, env=None, model=None, system=None, temperature=1,
                           output_schema=None, timeout=120):
            await asyncio.sleep(0.25)
            return SimpleNamespace(content={"ok": True}, usage={})

    from pulseloop.runtime.nodes import model as model_node
    monkeypatch.setattr(model_node, "plugin", lambda g, n: SlowModel())

    loop = {
        "schema": "pulseloop.loop/2",
        "name": "parallel_candidate",
        "nodes": {
            "g": {"kind": "gate", "params": {"mode": "human", "reason": "plan_review", "prompt": "start?"}},
            "fast_writer": _prog("from pathlib import Path; Path('written.txt').write_text('hi'); print('{}')"),
            "slow_model": {"kind": "model", "params": {"provider": "deepseek", "model": "deepseek-v4-flash", "prompt": "hi",
                                                       "output_schema": {"type": "object"}}, "infra_retries": 0},
            "tail": _prog("print('{}')"),
        },
        "edges": [
            {"from": "g", "to": "fast_writer"},
            {"from": "g", "to": "slow_model"},
            {"from": "fast_writer", "to": "tail"},
            {"from": "slow_model", "to": "tail"},
        ],
        "boundary": {"write_paths": ["."]},
        "iteration": {"max_rounds": 1},
    }
    lp = _write_loop(tmp_path, loop)
    opts = RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="par-1", max_parallel=4)
    paused = asyncio.run(run(lp, opts))
    assert paused.status == "paused"
    out = asyncio.run(resume(paused.run_dir, {"action": "approve", "by": "tester"}, options=opts))
    assert out.status == "success", out
    assert not [e for e in read_events(paused.run_dir) if e["type"] == "boundary_violation"]


# ---------------------------------------------------------------------------
# 4. 按路径回滚双向祖先路径冲突保护
# ---------------------------------------------------------------------------

def test_selective_restore_detects_bidirectional_file_dir_ancestor_conflicts(tmp_path: Path, repo: Path):
    """方向 1：恢复文件 foo 不能递归删掉保留目录 foo/keep.txt；
    方向 2：恢复目录内文件 dir/old.txt 不能删掉保留文件 dir。"""
    # 方向 1：基线有文件 foo
    (repo / "foo").write_text("base-file\n", encoding="utf-8")
    (repo / "d").mkdir()
    (repo / "d" / "old.txt").write_text("base-dir-file\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "add foo and d/old.txt")
    base_tree = git(repo, "rev-parse", "HEAD^{tree}")

    r = Runner.__new__(Runner)
    r.ws = repo

    # 方向 1：磁盘把 foo 换成目录，含 bad.txt（待回滚）和 keep.txt（保留）
    (repo / "foo").unlink()
    (repo / "foo").mkdir()
    (repo / "foo" / "bad.txt").write_text("bad\n", encoding="utf-8")
    (repo / "foo" / "keep.txt").write_text("keep\n", encoding="utf-8")
    with pytest.raises(rounds_svc.Unrecoverable, match="按路径回滚冲突"):
        asyncio.run(r._restore(base_tree, paths={"foo", "foo/bad.txt"}))
    assert (repo / "foo" / "keep.txt").read_text(encoding="utf-8") == "keep\n"

    # 还原 foo 为基线以便测试方向 2
    import shutil
    shutil.rmtree(repo / "foo")
    git(repo, "checkout", base_tree, "--", "foo")

    # 方向 2：磁盘把目录 d 换成普通文件 d（保留），试图按路径恢复 d/old.txt
    shutil.rmtree(repo / "d")
    (repo / "d").write_text("kept-file\n", encoding="utf-8")
    with pytest.raises(rounds_svc.Unrecoverable, match="按路径回滚冲突"):
        asyncio.run(r._restore(base_tree, paths={"d/old.txt"}))
    assert (repo / "d").read_text(encoding="utf-8") == "kept-file\n"


def test_retry_plan_flags_bidirectional_ancestor_overlap():
    r = Runner.__new__(Runner)
    r.loop = {
        "nodes": {
            "a": {"kind": "program"},
            "k": {"kind": "program"},
            "chk": {"kind": "check"},
        },
        "edges": [{"from": "a", "to": "chk"}],
    }
    r.store = SimpleNamespace(state=SimpleNamespace(
        rounds=[{"branch": "main", "round": 1, "finished": False}],
        active_round=lambda b: {"branch": "main", "round": 1, "finished": False},
    ))
    # 方向 1: a 改了 foo，k（保留写者）写了 foo/keep.txt
    events_1 = [
        {"seq": 1, "type": "node_started", "branch": "main", "round": 1, "node": "a", "payload": {"tree_before": "t0"}},
        {"seq": 2, "type": "node_finished", "branch": "main", "round": 1, "node": "a",
         "payload": {"result": {"workspace": {"changed_files": ["foo", "foo/bad.txt"]}}}},
        {"seq": 3, "type": "node_finished", "branch": "main", "round": 1, "node": "k",
         "payload": {"result": {"workspace": {"changed_files": ["foo/keep.txt"]}}}},
    ]
    r._round_events = lambda b, rnd: events_1
    plan1 = r._retry_plan("main", "a")
    assert plan1 is not None and "foo" in plan1.overlap and plan1.overlap["foo"] == ["k"]

    # 方向 2: a 改了 d/old.txt，k（保留写者）写了文件 d
    events_2 = [
        {"seq": 1, "type": "node_started", "branch": "main", "round": 1, "node": "a", "payload": {"tree_before": "t0"}},
        {"seq": 2, "type": "node_finished", "branch": "main", "round": 1, "node": "a",
         "payload": {"result": {"workspace": {"changed_files": ["d/old.txt"]}}}},
        {"seq": 3, "type": "node_finished", "branch": "main", "round": 1, "node": "k",
         "payload": {"result": {"workspace": {"changed_files": ["d"]}}}},
    ]
    r._round_events = lambda b, rnd: events_2
    plan2 = r._retry_plan("main", "a")
    assert plan2 is not None and "d/old.txt" in plan2.overlap and plan2.overlap["d/old.txt"] == ["k"]


# ---------------------------------------------------------------------------
# 5. 轮间人工暂停漂移检查
# ---------------------------------------------------------------------------

def test_between_rounds_pause_drift_preserves_workspace_without_hard_reset(tmp_path: Path, repo: Path):
    """轮间人工暂停期间磁盘被外部改动：resume 核对上一轮树身份，保留现场不执行 reset --hard && clean -ffdx。"""
    loop = {
        "schema": "pulseloop.loop/2",
        "name": "between_round_drift",
        "nodes": {"work": _prog("from pathlib import Path; Path('r.txt').write_text('r1'); print('{}')")},
        "edges": [],
        "boundary": {"write_paths": ["."]},
        "iteration": {"max_rounds": 2, "review_every": 1},
    }
    lp = _write_loop(tmp_path, loop)
    opts = RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="br-1", cleanup=True)
    paused = asyncio.run(run(lp, opts))
    assert paused.status == "paused" and paused.pause["reason"] == "plan_review"

    draft = paused.run_dir / "workspace" / "human_draft.txt"
    draft.write_text("do not wipe me\n", encoding="utf-8")

    out = asyncio.run(resume(paused.run_dir, {"action": "continue", "by": "tester"}, options=opts))
    assert out.status == "failure" and out.stop_reason == "unrecoverable", out
    assert "round_candidate.tree 不符" in (out.reason or "")
    assert "回答未应用" in (out.warning or "")
    # 外来草稿完整保留，未被 reset --hard && clean -ffdx 或 cleanup 删掉
    assert draft.read_text(encoding="utf-8") == "do not wipe me\n"


# ---------------------------------------------------------------------------
# 6. 自动清理安全：遵守 worktree lock、核对分支归属、排除他处检出分支
# ---------------------------------------------------------------------------

def test_cleanup_respects_worktree_lock_foreign_checkout_and_branch_ownership(tmp_path: Path, repo: Path):
    loop = {
        "schema": "pulseloop.loop/2",
        "name": "safe_cleanup",
        "nodes": {"work": _prog("print('{}')")},
        "edges": [],
        "boundary": {"write_paths": ["."]},
        "iteration": {"max_rounds": 1},
    }
    lp = _write_loop(tmp_path, loop)

    # 场景 A：暂停期间锁定工作树，审批后以 cleanup=True 定局 -> cleanup 必须保留工作树和其检出分支，不得 shutil.rmtree
    lock_loop = {
        "schema": "pulseloop.loop/2",
        "name": "safe_cleanup",
        "nodes": {
            "g": {"kind": "gate", "params": {"mode": "human", "reason": "plan_review", "prompt": "go?"}},
            "work": _prog("print('{}')"),
        },
        "edges": [{"from": "g", "to": "work"}],
        "boundary": {"write_paths": ["."]},
        "iteration": {"max_rounds": 1},
    }
    lock_lp = _write_loop(tmp_path, lock_loop, "lock_loop.json")
    opts_a = RunOptions(repo=repo, run_root=tmp_path / "runs_a", run_id="lock-1", cleanup=True)
    paused_a = asyncio.run(run(lock_lp, opts_a))
    assert paused_a.status == "paused"
    ws_a = paused_a.run_dir / "workspace"
    git(repo, "worktree", "lock", str(ws_a))
    res_a = asyncio.run(resume(paused_a.run_dir, {"action": "approve", "by": "tester"}, options=opts_a))
    assert res_a.status == "success"
    assert ws_a.exists()
    assert "已锁定" in (res_a.warning or "")
    assert git(repo, "rev-parse", "--verify", "refs/heads/pl/safe_cleanup/lock-1")
    git(repo, "worktree", "unlock", str(ws_a))

    # 场景 B：分支被另一个 worktree 检出 -> cleanup 删掉本 run 的 ws，但绝不删被他处检出的分支
    opts_b = RunOptions(repo=repo, run_root=tmp_path / "runs_b", run_id="other-wt", cleanup=False)
    done_b = asyncio.run(run(lp, opts_b))
    ws_b = done_b.run_dir / "workspace"
    git(ws_b, "switch", "--detach", "HEAD")
    other_wt = tmp_path / "other_wt"
    git(repo, "worktree", "add", str(other_wt), "pl/safe_cleanup/other-wt")
    res_b = asyncio.run(resume(done_b.run_dir, options=RunOptions(repo=repo, run_root=tmp_path / "runs_b", cleanup=True)))
    assert not ws_b.exists()
    assert "正被其他 worktree 检出" in (res_b.warning or "")
    assert git(repo, "rev-parse", "--verify", "refs/heads/pl/safe_cleanup/other-wt")
    git(repo, "worktree", "remove", "--force", str(other_wt))

    # 场景 C：分支被外部挪到不属于本运行记录的提交（哪怕是基线祖先）-> 归属不符，保留分支
    (repo / "extra.txt").write_text("v2\n", encoding="utf-8")
    git(repo, "add", "extra.txt")
    git(repo, "commit", "-qm", "second commit")
    parent_sha = git(repo, "rev-parse", "HEAD~1")
    opts_c = RunOptions(repo=repo, run_root=tmp_path / "runs_c", run_id="moved-tip", cleanup=False)
    done_c = asyncio.run(run(lp, opts_c))
    git(done_c.run_dir / "workspace", "switch", "--detach", "HEAD")
    git(repo, "update-ref", "refs/heads/pl/safe_cleanup/moved-tip", parent_sha)
    res_c = asyncio.run(resume(done_c.run_dir, options=RunOptions(repo=repo, run_root=tmp_path / "runs_c", cleanup=True)))
    assert "无法确认归属" in (res_c.warning or "")
    assert git(repo, "rev-parse", "--verify", "refs/heads/pl/safe_cleanup/moved-tip") == parent_sha


# ---------------------------------------------------------------------------
# 7. 重复取消保护（drive 循环等待清理完成后再退出）
# ---------------------------------------------------------------------------

def test_drive_repeated_cancellation_waits_for_cleanup_completion():
    started = asyncio.Event()
    release = asyncio.Event()
    cleanup_finished = False

    class StubRunner(Runner):
        def __init__(self):
            pass

        async def _drive(self):
            await asyncio.sleep(60)

        async def _cancel_and_interrupt(self):
            nonlocal cleanup_finished
            started.set()
            await release.wait()
            cleanup_finished = True

    async def exercise():
        runner = StubRunner()
        task = asyncio.create_task(runner.drive())
        await asyncio.sleep(0.01)
        task.cancel()
        await started.wait()
        # 第二次取消不能提前打断清理等待
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done() and not cleanup_finished
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cleanup_finished is True

    asyncio.run(exercise())


# ---------------------------------------------------------------------------
# 8. GC 去重（P1-1：符号链接根路径规范化与 inode 去重）
# ---------------------------------------------------------------------------

def test_gc_deduplicates_symlinked_run_root_without_double_lock_or_keep_drain(tmp_path: Path, repo: Path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    loop = {
        "schema": "pulseloop.loop/2",
        "name": "gc_dedup",
        "nodes": {"work": _prog("print('{}')")},
        "edges": [],
        "boundary": {"write_paths": ["."]},
        "iteration": {"max_rounds": 1},
    }
    lp = _write_loop(tmp_path, loop)
    t1 = "2026-01-01T00:00:00Z"
    t2 = "2026-01-02T00:00:00Z"
    r1 = asyncio.run(run(lp, RunOptions(repo=repo, run_id="r1"), clock=lambda: t1))
    r2 = asyncio.run(run(lp, RunOptions(repo=repo, run_id="r2"), clock=lambda: t2))
    assert r1.status == "success" and r2.status == "success"
    # 确保两个运行都有 nodes 目录和 runner.lock 文件以验证不会重复持锁
    for rd in (r1.run_dir, r2.run_dir):
        (rd / "nodes" / "r1").mkdir(parents=True, exist_ok=True)
        (rd / "nodes" / "r1" / "dummy.txt").write_text("x", encoding="utf-8")
        (rd / "runner.lock").write_text("", encoding="utf-8")

    link_root = tmp_path / "symlink_root"
    link_root.symlink_to(repo / ".pulseloop")

    out = asyncio.run(gc_svc.gc(repo, run_root=link_root, days=1, keep=2, apply=False, clock=lambda: "2026-12-18T00:00:00Z"))
    assert out.status == "success"
    art_items = [it for it in out.data["items"] if it["kind"] == "artifacts"]
    # 两个 run 都只出现一次，既无重复持锁 busy 误报，也未被重复占满 keep=2 名额
    assert len(art_items) == 2
    assert all(it["action"] == "keep" and "最近 2 次" in it["reason"] for it in art_items), art_items


# ---------------------------------------------------------------------------
# 9. 账本与执行者（incapable 区分、Picker 内存缓存防 LedgerBusy、executors.status 复用 snapshot_fresh）
# ---------------------------------------------------------------------------

def test_incapable_stops_after_readonly_mismatch_without_effort_shadowing(monkeypatch):
    class FakeNoRO:
        META = {"read_only_capable": False}

        @classmethod
        def efforts(cls, model):
            return ("low",)

    monkeypatch.setattr("pulseloop.runtime.support.entry_points",
                        lambda *, group, name: [SimpleNamespace(load=lambda: FakeNoRO)])
    cands = [
        {"backend": "noro", "model": "m1", "effort": "high"},
        {"backend": "noro", "model": "m2"},
    ]
    out = ec.incapable(cands, read_only=True, effort="high")
    assert out == {
        "noro:m1": "noro 后端不支持只读模式，不能做只读步骤",
        "noro:m2": "noro 后端不支持只读模式，不能做只读步骤",
    }
    assert "noro:m1@high" not in out


def test_picker_caches_confirmed_entries_against_ledger_busy(tmp_path: Path, monkeypatch):
    ledger_file = tmp_path / "ledger.jsonl"
    config = {
        "subscriptions": {
            "s1": {"backend": "codex", "models": ["m1"], "limits": [{"window": "1h", "unit": "calls", "max": 1}]},
            "s2": {"backend": "codex", "models": ["m2"]},
        }
    }
    picker = executor_run.Picker(config, ledger=ledger_file, clock=lambda: "2026-12-18T12:00:00Z")
    entry = executor_run.charge_entry(
        {"backend": "codex", "model": "m1"}, "s1", {"usage": {}},
        at="2026-12-18T11:59:00Z", run_id="r1", node="n1",
        ident={"branch": "main", "round": 1, "attempt": 1, "charge_id": E.digest("abc")},
    )
    warn = asyncio.run(picker.record(entry))
    assert warn is None

    async def busy_read(*_a, **_kw):
        raise ledger_io.LedgerBusy("账本被占用超过 10 秒")

    monkeypatch.setattr(ledger_io, "read_entries", busy_read)
    monkeypatch.setattr(ec, "incapable", lambda *a, **kw: {})
    sel = asyncio.run(picker.choose([{"backend": "codex", "model": "m1"}, {"backend": "codex", "model": "m2"}],
                                    read_only=False))
    # 虽然 read_entries 抛出 LedgerBusy，Picker 仍记得本运行已确认的 s1 消费，切到 s2
    assert sel["chosen"] == {"backend": "codex", "model": "m2"}
    assert sel["skipped"][0]["reason"] == "window_exhausted"


def test_executors_status_reuses_snapshot_fresh_for_reset_window(tmp_path: Path):
    cfg_path = tmp_path / "executors.json"
    ledger_path = tmp_path / "ledger.jsonl"
    cfg_path.write_text(json.dumps({
        "schema": "pulseloop.executors/1",
        "subscriptions": {
            "s1": {"backend": "codex", "models": ["m1"], "probe": {"every": "30m", "threshold_pct": 95}},
        },
        "pools": {"p": [{"backend": "codex", "model": "m1"}]},
    }), encoding="utf-8")
    snap = {
        "schema": "pulseloop.ledger/1",
        "kind": "snapshot",
        "at": "2026-12-18T12:00:00Z",
        "subscription": "s1",
        "source": "usage_probe",
        "windows": [{"window": "5h", "used_pct": 98.0, "resets_at": "2026-12-18T12:10:00Z"}],
    }
    asyncio.run(ledger_io.append(ledger_path, snap))
    now = datetime(2026, 12, 18, 12, 15, tzinfo=timezone.utc)  # 仅过 15m <= 30m，但 12:10 已重置
    out = asyncio.run(executors_svc.status(config_path=cfg_path, ledger=ledger_path, now=now))
    assert out.status == "success"
    sub = out.data["subscriptions"][0]
    assert sub["snapshot"]["stale"] is True
    assert "已过期" in sub["snapshot"]["text"]


# ---------------------------------------------------------------------------
# 10. 其余稳健性：checker attribution 类型校验、自重试 continue 计数、INFRA_NOTE 文本不分割、
#     _programs/simulate 去 32 上限与空列表校验、inspect/progress 零预算
# ---------------------------------------------------------------------------

def test_custom_checker_malformed_attribution_and_infra_note_literal_and_self_continue_streak():
    r = Runner.__new__(Runner)
    r.loop = {
        "nodes": {
            "chk": {"kind": "check", "retry": {"from": "ag", "max": 3, "mode": "continue"}},
            "ag": {"kind": "agent", "retry": {"from": "ag", "max": 5, "mode": "continue"}},
            "j": {"kind": "judge", "retry": {"from": "ag", "max": 3, "mode": "continue"}},
        }
    }
    r.env_source = {}
    # 1) 畸形 data.attribution 不崩溃
    reasons = r._reasons("chk", {
        "output": {
            "findings": [{"message": "real error"}],
            "data": {"attribution": {"scope": "out_of_scope", "out_of_scope_files": 123, "changed_files": [None, 42]}},
        }
    })
    assert reasons == ["real error"]

    # 2) 自重试 continue 正确累加 streak
    events = [
        {"seq": 1, "type": "node_finished", "branch": "main", "round": 1, "node": "ag", "attempt": 1, "payload": {"result": {}}},
        {"seq": 2, "type": "retry_scheduled", "branch": "main", "round": 1, "node": "ag", "attempt": 1,
         "payload": {"trigger": "ag", "mode": "continue"}},
        {"seq": 3, "type": "node_finished", "branch": "main", "round": 1, "node": "ag", "attempt": 2, "payload": {"result": {}}},
        {"seq": 4, "type": "retry_scheduled", "branch": "main", "round": 1, "node": "ag", "attempt": 2,
         "payload": {"trigger": "ag", "mode": "continue"}},
        {"seq": 5, "type": "node_finished", "branch": "main", "round": 1, "node": "ag", "attempt": 3, "payload": {"result": {}}},
    ]
    assert r._continue_streak(events, "ag") == 2

    # 3) 业务重试意见里含字面 INFRA_NOTE 不被截断
    msg = f"请在日志里去掉「{INFRA_NOTE}」字样并补具体错误码"
    note_text = f"ag 在本运行里已被否决 1 次，理由按时间：\n第 1 轮第 1 次尝试，j 判 block：\n> {msg}"
    hist = [
        {"seq": 1, "type": "node_finished", "branch": "main", "round": 1, "node": "ag", "attempt": 1,
         "payload": {"result": {"call": {"provider": "dsh"}, "output": {"summary": "s", "session_id": "s1"}}}},
        {"seq": 2, "type": "node_finished", "branch": "main", "round": 1, "node": "j", "attempt": 1,
         "payload": {"result": {"output": {"verdict": "block", "reasons": [msg]}}}},
        {"seq": 3, "type": "retry_scheduled", "branch": "main", "round": 1, "node": "ag", "attempt": 1,
         "payload": {"trigger": "j", "mode": "continue", "note": note_text}},
    ]
    r.store = SimpleNamespace(read_history=lambda: hist)
    ctx, fallback = r._continue_context("main", 1, "ag", 2, {"backend": "dsh"})
    assert fallback is None
    assert "并补具体错误码" in ctx["retry_note"]


def test_simulate_rejects_empty_attempt_list_and_supports_over_32_iteration_programs(tmp_path: Path):
    loop = {
        "schema": "pulseloop.loop/2",
        "name": "sim_robust",
        "nodes": {"a": {"kind": "agent", "params": {"backend": "dsh", "task": "x"}}},
        "edges": [],
        "iteration": {
            "max_rounds": 1,
            "exit": [{"program": {"argv": ["true"], "timeout_seconds": 10}} for _ in range(35)],
        },
    }
    lp = _write_loop(tmp_path, loop)
    # 空尝试列表返回 invalid BAD_ARGS 而非 IndexError
    bad = asyncio.run(sim_svc.simulate(lp, outputs={"a": []}))
    assert bad.status == "invalid" and bad.errors[0]["code"] == "BAD_ARGS"
    # 超过 32 条 iteration 用户程序不再撞硬编码上限
    ok = asyncio.run(sim_svc.simulate(lp))
    assert ok.status == "success", ok


def test_rounds_programs_supports_over_32_distinct_keys_and_rejects_non_convergence():
    r = Runner.__new__(Runner)
    r.store = SimpleNamespace(state=SimpleNamespace(round_record=lambda rnd, b: {"invalidated_rules": [], "rules": []}))
    ran: list[str] = []

    async def fake_user_program(req, branch, rnd):
        ran.append(req.key)
        return {"decision": "continue"}

    r._user_program = fake_user_program

    def fn_35(results):
        if len(results) < 35:
            return [SimpleNamespace(key=f"/iteration/exit/{len(results)}")]
        return "converged"

    assert asyncio.run(r._programs(fn_35, "main", 1)) == "converged"
    assert len(ran) == 35

    with pytest.raises(RuntimeError, match="没有收敛"):
        asyncio.run(r._programs(lambda results: [SimpleNamespace(key="/iteration/exit/0")], "main", 1))


def test_inspect_and_progress_display_zero_budgets():
    loop = {
        "schema": "pulseloop.loop/2",
        "name": "zero_budget",
        "nodes": {"a": {"kind": "agent", "params": {"backend": "dsh", "task": "x"}}},
        "edges": [],
        "boundary": {"budget": {"cost": 0, "currency": "USD", "tokens": 0, "minutes": 0}},
    }
    ts = "2026-12-18T12:00:00Z"
    events = [
        {**E.run_started(run_id="zb", ts=ts, loop_name="zero_budget", loop_digest=E.digest(loop),
                         vars={}, workspace="/tmp/w", baseline_commit=_sha("0")), "seq": 1},
    ]
    state = fold(events, loop=loop)
    ratio = inspect_svc.budget_ratio(loop, state, ts)
    assert ratio == {"cost": 1.0, "tokens": 1.0, "minutes": 1.0}
    rendered = progress_svc.render(loop, events, state=state)
    assert any("（预算 0 USD）" in line for line in rendered["tail"]), rendered["tail"]

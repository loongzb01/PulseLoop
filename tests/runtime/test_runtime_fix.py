"""runtime-fix 批回归：bughunt2 realrun（D1-D3、R4、R6-R10）、isolation（I1、I3-I12）、backends（BK1-BK7）
三份报告的复现改写。全部离线：假可执行回放、捕获 argv 的替身 run_process、真实子进程与 git。"""
import asyncio
import json
import os
import signal
import sys
import time
import tracemalloc
from dataclasses import replace
from pathlib import Path

import pytest

from pulseloop.runtime import supervisor
from pulseloop.runtime.backends import base as backend_base
from pulseloop.runtime.backends.base import BackendResult, add_usage
from pulseloop.runtime.backends.claude import ClaudeBackend
from pulseloop.runtime.backends import claude as claude_module
from pulseloop.runtime.backends.codex import CodexBackend
from pulseloop.runtime.backends.dsh import DshBackend
from pulseloop.runtime.backends.opencode import OpencodeBackend
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.supervisor import ProcResult, baseline_env, run_process
from pulseloop.runtime.support import RuntimeFailure, redact

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def fakes(monkeypatch):
    for name in ("DSH", "CODEX", "CLAUDE"):
        monkeypatch.setenv(f"PULSELOOP_{name}", str(ROOT / f"tests/runtime/fake_{name.lower()}.py"))


def capture(monkeypatch, module, lines=()):
    """替身 run_process：记下 argv/env/stdin，把给定 stdout 行喂给适配器的 on_line。"""
    seen = {}

    async def fake(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
        seen.update(argv=argv, env=env, stdin_text=stdin_text, timeout=timeout)
        for line in lines:
            await on_line("stdout", line if isinstance(line, str) else json.dumps(line))
        return ProcResult(0, "\n".join(l if isinstance(l, str) else json.dumps(l) for l in lines), "", False, False, 0.1)
    monkeypatch.setattr(f"pulseloop.runtime.backends.{module}.run_process", fake)
    monkeypatch.setenv(f"PULSELOOP_{module.upper()}", sys.executable)
    return seen


CLAUDE_OK = [{"type": "system", "subtype": "init", "session_id": "s-new", "model": "claude-real"},
             {"type": "result", "subtype": "success", "is_error": False, "session_id": "s-new", "result": "ok",
              "usage": {"input_tokens": 2, "output_tokens": 4}, "total_cost_usd": 0.01}]
CODEX_OK = [{"type": "thread.started", "thread_id": "t-new"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 1}}]
DSH_OK = [{"type": "session", "sessionId": "d-new"}, {"type": "final", "text": "ok"}]


# ---- D3：默认时限 ----

# 2026-10-15 long-runs：一两小时的代码任务要能跑完——agent 4h，judge/check/program 1h；idle 15m 只给 agent 与 CLI judge
# （模型子进程一直在出字），check/program/API judge 的 idle 等于总时限（安静跑的单测、编译不算卡死）。
@pytest.mark.parametrize("kind,params,timeout,idle", [
    ("agent", {"task": "x"}, 14400, 900),
    ("judge", {"prompt": "x", "backend": "claude"}, 3600, 900),
    ("judge", {"prompt": "x"}, 3600, 3600),
    ("check", {"provider": "tests", "args": {"command": "true"}}, 3600, 3600),
    ("program", {"argv": ["true"]}, 3600, 3600),
    ("model", {"prompt": "x"}, 120, 120),
])
def test_default_timeouts(context, kind, params, timeout, idle):
    ctx = context(kind, params)
    assert (ctx.timeout, ctx.idle_timeout) == (timeout, idle)
    assert context(kind, params, timeout_seconds=7).timeout == 7


# ---- R6：CLI judge 输出容忍围栏与杂音 ----

def judge_with(monkeypatch, context, summary):
    class Backend:
        async def run(self, prompt, *args, **kwargs):
            return BackendResult("judge", summary, {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Backend())
    result, _ = asyncio.run(run(context("judge", {"prompt": "审阅", "backend": "fake"})))
    return result


def test_cli_judge_takes_last_complete_json_object(context, monkeypatch):
    # 尾注里不像对象的花括号照样容忍；2026-10-29 起单独一个收尾的 { 算截断的最终对象（R2），见 test_runtime_integrity
    summary = ('先说明。\n```json\n{"verdict":"block","reasons":["旧 {结论}"]}\n```\n更正：\n```json\n'
               '{"verdict":"pass","reasons":["已核对 {x}"]}\n```\n完毕 {见上}')
    result = judge_with(monkeypatch, context, summary)
    assert result["status"] == "ok"
    assert result["output"] == {"verdict": "pass", "reasons": ["已核对 {x}"]}


def test_cli_judge_non_json_message_is_readable(context, monkeypatch):
    result = judge_with(monkeypatch, context, "我觉得挺好的，通过。" * 40)
    assert result["error"]["kind"] == "invalid_output"
    message = result["error"]["message"]
    assert message.startswith("judge 输出不是 JSON 对象：我觉得挺好的，通过。")
    assert "sha256" not in message and len(message) <= len("judge 输出不是 JSON 对象：") + 200


# ---- R7：claude result.is_error 带原因，result 行进 backend.jsonl ----

def test_claude_is_error_message_carries_result_text(context, fakes):
    ctx = context("agent", {"task": "overloaded", "backend": "claude"})
    result, _ = asyncio.run(run(ctx))
    assert result["error"]["kind"] == "backend_error"
    message = result["error"]["message"]
    assert message.startswith("claude result 报告失败：API Error: overloaded")
    assert len(message) <= len("claude result 报告失败：") + 300
    rows = [json.loads(l) for l in (Path(ctx.node_dir) / "backend.jsonl").read_text().splitlines()]
    assert any(row["type"] == "result" and row["is_error"] for row in rows)


# ---- R4：cleanup 被二次取消也要回收整个会话 ----

STUBBORN = """
import os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, "-c",
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(600)"])
open(sys.argv[1], "w").write(str(child.pid))
time.sleep(600)
"""


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_double_cancel_still_reclaims_session(tmp_path, monkeypatch):
    monkeypatch.setattr("pulseloop.runtime.supervisor.RECLAIM_GRACE", 0.5)
    marker = tmp_path / "child.pid"

    async def scenario():
        task = asyncio.create_task(run_process([sys.executable, "-c", STUBBORN, str(marker)], timeout=None))
        for _ in range(200):
            if marker.exists() and marker.read_text():
                break
            await asyncio.sleep(0.05)
        child = int(marker.read_text())
        task.cancel()
        await asyncio.sleep(0.3)  # 回收在 SIGTERM 宽限期里（两个进程都忽略 TERM）
        task.cancel()             # 第二次取消：以前穿透到 cleanup，进程组不回收
        await asyncio.sleep(0.3)
        task.cancel()
        # 回收宽限 5 秒后 SIGKILL；旧实现回收被打断后卡在 proc.wait()，永远等不到忽略 TERM 的进程
        done, _ = await asyncio.wait({task}, timeout=15)
        leaked = [pid for pid in (child, *supervisor_members(child)) if alive(pid)]
        for pid in leaked:  # 先清场再断言，否则 asyncio.run 卡在等子进程退出
            os.kill(pid, signal.SIGKILL)
        with pytest.raises(asyncio.CancelledError):
            await task
        return bool(done), leaked

    assert asyncio.run(scenario()) == (True, []), "二次取消后回收没跑完或会话内进程仍活着"


def supervisor_members(pid):
    try:
        session = os.getsid(pid)
    except ProcessLookupError:
        return []
    return [int(p) for p in os.popen("ps -axo pid=").read().split()
            if int(p) != pid and _sid(int(p)) == session]


def _sid(pid):
    try:
        return os.getsid(pid)
    except (ProcessLookupError, PermissionError):
        return None


# ---- I1/BK1：dsh 的 --session-id 在 -- 之前 ----

def test_dsh_session_option_before_separator(context, fakes):
    result, _ = asyncio.run(run(context("agent", {"task": "resume", "session_from": "plan"},
                                        {"plan": {"session_id": "old-session"}})))
    assert result["status"] == "ok", result.get("error")


def test_dsh_argv_order(monkeypatch, tmp_path):
    seen = capture(monkeypatch, "dsh", DSH_OK)
    asyncio.run(DshBackend().run("任务", tmp_path, {}, session_id="s-1"))
    assert seen["argv"][1:] == [
        "headless", "--json", "--permission-mode", "workspace-write", "--approval-policy", "never",
        "--session-id", "s-1", "--", "任务",
    ]


def test_dsh_030_read_only_worktree_add_dir_and_thinking(monkeypatch, tmp_path):
    """dsh 0.3.0-rc.4：只读 judge 传 read-only + approval=never，worktree 写模式自动加 --add-dir，thinking 仅进 reasoning。"""
    import subprocess
    from pulseloop.runtime.backends import dsh as dsh_mod

    # 1) 只读模式与 thinking 收集
    thinking_stream = [
        {"type": "session", "sessionId": "s-ro"},
        {"type": "thinking", "text": "internal thought step 1"},
        {"type": "thinking", "text": "internal thought step 2"},
        {"type": "final", "sessionId": "s-ro", "reason": {"kind": "completed"}, "text": '{"verdict":"pass","reasons":["ok"]}'},
    ]
    seen_ro = capture(monkeypatch, "dsh", thinking_stream)
    events = []
    res_ro = asyncio.run(DshBackend().run("审阅", tmp_path, {}, read_only=True, on_event=events.append))
    assert seen_ro["argv"][1:] == [
        "headless", "--json", "--permission-mode", "read-only", "--approval-policy", "never", "--", "审阅",
    ]
    assert res_ro.reasoning == "internal thought step 1\n\ninternal thought step 2"
    assert "internal thought" not in res_ro.summary
    assert not any(e.get("type") == "thinking" for e in events)

    # 2) git worktree 写模式自动传 --add-dir <repo/.git>，只读模式不传
    repo = tmp_path / "repo"
    wt = tmp_path / "wt"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-qm", "init"], check=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "wt1", str(wt)], check=True)

    seen_wt = capture(monkeypatch, "dsh", DSH_OK)
    asyncio.run(DshBackend().run("写码", wt, {}, read_only=False))
    argv_wt = seen_wt["argv"][1:]
    assert "--add-dir" in argv_wt
    assert argv_wt[argv_wt.index("--add-dir") + 1] == str((repo / ".git").resolve())

    # 3) macOS App 内置路径兜底：未设 PULSELOOP_DSH 且常规 PATH 找不到 dsh 时返回兜底路径；隔离 PATH 与显式坏路径均报错
    fake_app_dsh = tmp_path / "dsh-app"
    fake_app_dsh.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_app_dsh.chmod(0o755)
    monkeypatch.delenv("PULSELOOP_DSH", raising=False)
    monkeypatch.setattr(dsh_mod, "MACOS_APP_DSH", str(fake_app_dsh))
    monkeypatch.setenv("PATH", "/usr/bin")
    assert dsh_mod.find_dsh_binary() == str(fake_app_dsh)

    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(RuntimeFailure):
        dsh_mod.find_dsh_binary()

    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "missing-dsh"))
    with pytest.raises(RuntimeFailure):
        dsh_mod.find_dsh_binary()


# ---- I3/I9：codex 不读 rules、不注入用户 skills ----

@pytest.mark.parametrize("session_id", [None, "s-1"])
def test_codex_ignores_rules_and_skills(monkeypatch, tmp_path, session_id):
    seen = capture(monkeypatch, "codex", CODEX_OK)
    asyncio.run(CodexBackend().run("任务", tmp_path, {}, session_id=session_id))
    argv = seen["argv"]
    assert "--ignore-rules" in argv and "--ignore-user-config" in argv
    assert "skills.include_instructions=false" in argv


# ---- I4/I5/I10：claude 只读 project settings、关 auto-memory ----

@pytest.mark.parametrize("session_id", [None, "s-1"])
def test_claude_setting_sources_and_memory(monkeypatch, tmp_path, session_id):
    seen = capture(monkeypatch, "claude", CLAUDE_OK)
    asyncio.run(ClaudeBackend().run("任务", tmp_path, {"CLAUDECODE": "1"}, session_id=session_id))
    argv = seen["argv"]
    assert argv[argv.index("--setting-sources") + 1] == "project"
    assert seen["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1" and "CLAUDECODE" not in seen["env"]


# ---- I11/R10：只读真的只读，judge 一律只读，改树提示写 judge ----

def test_claude_read_only_narrows_tools(monkeypatch, tmp_path):
    seen = capture(monkeypatch, "claude", CLAUDE_OK)
    asyncio.run(ClaudeBackend().run("任务", tmp_path, {}, read_only=True))
    argv = seen["argv"]
    assert "--allowedTools" not in argv  # 只放行不收窄，不再用
    assert argv[argv.index("--tools") + 1] == "Read,Glob,Grep"
    assert {"Write", "Edit", "NotebookEdit", "Bash"} <= set(argv[argv.index("--disallowedTools") + 1].split(","))


@pytest.mark.parametrize("backend", ["claude", "codex", "dsh"])
def test_cli_judge_is_read_only(context, fakes, backend):
    # 假可执行看到"只返回 JSON"的 judge 任务就断言只读参数，缺了以断言失败退出
    result, _ = asyncio.run(run(context("judge", {"prompt": "审阅", "backend": backend})))
    assert result["status"] == "ok", result.get("error")


def test_judge_passes_read_only_only_to_capable_backends(context, monkeypatch):
    seen = []
    class Capable:
        async def run(self, prompt, cwd, env, *, read_only=False, network=True, **kwargs):
            seen.append(("capable", read_only, network))
            return BackendResult("j", '{"verdict":"pass","reasons":[]}', {}, 0)
    class Plain:  # dsh 一类：没有 read_only/network 关键字
        async def run(self, prompt, cwd, env, session_id=None, system=None, model=None, on_event=None,
                      timeout=600, idle_timeout=300):
            seen.append(("plain",))
            return BackendResult("j", '{"verdict":"pass","reasons":[]}', {}, 0)
    for backend in (Capable(), Plain()):
        monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args, b=backend: b)
        ctx = replace(context("judge", {"prompt": "审阅", "backend": "fake"}), loop={"boundary": {"network": False}})
        result, _ = asyncio.run(run(ctx))
        assert result["status"] == "ok"
    assert seen == [("capable", True, False), ("plain",)]


def test_cli_judge_tree_change_message(context, fakes):
    result, _ = asyncio.run(run(context("judge", {"prompt": "x", "backend": "dsh"})))
    assert result["status"] == "ok"  # dsh 回放不写文件
    ctx = context("judge", {"prompt": "x", "backend": "fake"})
    class Writer:
        async def run(self, prompt, cwd, env, **kwargs):
            (Path(cwd) / "README.md").write_text("judge 顺手改了\n")
            return BackendResult("j", '{"verdict":"pass","reasons":[]}', {}, 0)
    import pulseloop.runtime.nodes.judge as judge_module
    original = judge_module.plugin
    judge_module.plugin = lambda *args: Writer()
    try:
        result, _ = asyncio.run(run(ctx))
    finally:
        judge_module.plugin = original
    # 改树不改判：判决照用，差异留给宿主回滚（§17 check/judge 不是写者）
    assert result["status"] == "ok" and result["output"]["verdict"] == "pass" and "error" not in result
    assert result["workspace"]["changed_files"] == ["README.md"]


# ---- I6：续接一律 fork ----

def test_claude_resume_forks(monkeypatch, tmp_path):
    seen = capture(monkeypatch, "claude", CLAUDE_OK)
    asyncio.run(ClaudeBackend().run("任务", tmp_path, {}, session_id="s-up"))
    argv = seen["argv"]
    assert argv[argv.index("--resume") + 1:argv.index("--resume") + 3] == ["s-up", "--fork-session"]


def test_codex_resume_forks(monkeypatch, tmp_path):
    seen = capture(monkeypatch, "codex", CODEX_OK)
    asyncio.run(CodexBackend().run("任务", tmp_path, {}, session_id="s-up"))
    argv = seen["argv"]
    assert argv[1:3] == ["exec", "fork"] and "resume" not in argv
    assert argv[-3:] == ["s-up", "--", "任务"]
    assert 'sandbox_mode="workspace-write"' in argv


def test_sibling_agents_fork_same_upstream(context, fakes):
    # a→b、a→c 都 session_from a：各自 fork，拿到的都是 a 的 id，回来的是新 thread
    for node in ("b", "c"):
        ctx = replace(context("agent", {"task": "write", "backend": "codex", "session_from": "a"},
                              {"a": {"session_id": "old-codex-session"}}), node_id=node)
        result, _ = asyncio.run(run(ctx))
        assert result["output"]["session_id"] == "forked-codex-session"


# ---- I7：session_from 节点记本次增量 ----

def test_claude_resumed_cost_is_increment(monkeypatch, tmp_path):
    claude_module._session_cost.clear()
    capture(monkeypatch, "claude", CLAUDE_OK[:1] + [{**CLAUDE_OK[1], "total_cost_usd": 0.03}])
    first = asyncio.run(ClaudeBackend().run("a", tmp_path, {}))
    assert first.usage["cost"] == 0.03
    resumed = [{**CLAUDE_OK[0], "session_id": "s-fork"},
               {**CLAUDE_OK[1], "session_id": "s-fork", "total_cost_usd": 0.05}]
    capture(monkeypatch, "claude", resumed)
    events = []
    second = asyncio.run(ClaudeBackend().run("b", tmp_path, {}, session_id="s-new", on_event=events.append))
    assert second.usage["cost"] == pytest.approx(0.02)
    assert second.usage["input_tokens"] == 2  # result.usage 本来就是本次调用
    assert not [e for e in events if e["type"] == "warning"]


def test_claude_resumed_cost_without_upstream_record_warns(monkeypatch, tmp_path):
    claude_module._session_cost.clear()
    capture(monkeypatch, "claude", CLAUDE_OK)
    events = []
    result = asyncio.run(ClaudeBackend().run("b", tmp_path, {}, session_id="s-unknown", on_event=events.append))
    assert result.usage["cost"] == 0.01
    assert any("含上游累计" in e.get("message", "") for e in events if e["type"] == "warning")


def test_codex_fork_usage_is_increment_from_rollout(context, fakes, monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    ctx = context("agent", {"task": "write", "backend": "codex", "session_from": "a"},
                  {"a": {"session_id": "old-codex-session"}})
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok", result.get("error")
    usage = result["usage"]
    # stdout 的 turn.completed 是 thread 累计 200/80/40；rollout 扣出本次 100/40/20
    assert (usage["input_tokens"], usage["cache_read_tokens"], usage["output_tokens"]) == (100, 40, 20)
    assert usage["total_tokens"] == 120
    assert result["call"]["model"] == "gpt-fake"


def test_codex_fork_without_rollout_warns(context, fakes):
    ctx = context("agent", {"task": "write", "backend": "codex", "session_from": "a"},
                  {"a": {"session_id": "old-codex-session"}})
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok"
    assert any("无法扣出本次增量" in p.get("note", "") for p in progress)


# ---- I8：CLI judge 不拼 diff，长任务走 stdin ----

def test_cli_judge_prompt_has_no_diff(context, monkeypatch, repo):
    (repo / "big.txt").write_text("x" * 2_000_000)
    seen = []
    class Backend:
        async def run(self, prompt, *args, **kwargs):
            seen.append(prompt)
            return BackendResult("j", '{"verdict":"pass","reasons":[]}', {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Backend())
    result, _ = asyncio.run(run(context("judge", {"prompt": "审阅", "backend": "fake"})))
    assert result["status"] == "ok"
    assert len(seen[0].encode()) < backend_base.ARGV_TASK_LIMIT and "xxxx" not in seen[0]


@pytest.mark.parametrize("module,cls,lines", [("claude", ClaudeBackend, CLAUDE_OK), ("codex", CodexBackend, CODEX_OK),
                                              ("dsh", DshBackend, DSH_OK)])
def test_long_task_goes_through_stdin(monkeypatch, tmp_path, module, cls, lines):
    task = "长" * 30_000  # 90KB
    seen = capture(monkeypatch, module, lines)
    asyncio.run(cls().run(task, tmp_path, {}))
    assert seen["stdin_text"] == task and task not in seen["argv"]
    assert seen["argv"][-2:] == ["--", "-"] if module != "claude" else "--" not in seen["argv"]
    seen = capture(monkeypatch, module, lines)
    asyncio.run(cls().run("短任务", tmp_path, {}))
    assert seen["stdin_text"] is None and seen["argv"][-2:] == ["--", "短任务"]


@pytest.mark.parametrize("backend", ["dsh", "codex", "claude"])
def test_long_retry_note_runs_through_fakes(context, fakes, backend):
    ctx = replace(context("agent", {"task": "write", "backend": backend}), retry_note="理由" * 40_000)
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "ok", result.get("error")


# ---- I12：call.model 记实际模型 ----

def test_call_model_records_actual(context, fakes, monkeypatch, tmp_path):
    result, _ = asyncio.run(run(context("agent", {"task": "write", "backend": "claude"})))
    assert result["call"]["model"] == "claude-test"  # claude.jsonl 的 init
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    result, _ = asyncio.run(run(context("agent", {"task": "write", "backend": "codex"})))
    assert result["call"]["model"] == "gpt-fake"  # rollout 的 turn_context
    result, _ = asyncio.run(run(context("agent", {"task": "write"})))
    assert result["call"]["model"] == ""  # dsh 事件里没有模型名


# ---- R8：claude total_tokens 含缓存读写 ----

def test_claude_total_tokens_include_cache(context, fakes):
    result, _ = asyncio.run(run(context("agent", {"task": "write", "backend": "claude"})))
    usage = result["usage"]
    assert usage["total_tokens"] == 5 + 30 + 200 + 100
    assert usage["cache_read_tokens"] == 200 and usage["cache_write_tokens"] == 100


# ---- R9/D4：网络开关 ----

@pytest.mark.parametrize("network", [True, False])
def test_network_flags(monkeypatch, tmp_path, network):
    seen = capture(monkeypatch, "claude", CLAUDE_OK)
    asyncio.run(ClaudeBackend().run("任务", tmp_path, {}, network=network))
    denied = seen["argv"][seen["argv"].index("--disallowedTools") + 1] if "--disallowedTools" in seen["argv"] else ""
    assert ("WebFetch" in denied and "WebSearch" in denied) == (not network)
    seen = capture(monkeypatch, "codex", CODEX_OK)
    asyncio.run(CodexBackend().run("任务", tmp_path, {}, network=network))
    assert ("sandbox_workspace_write.network_access=true" in seen["argv"]) == network


@pytest.mark.parametrize("network,task", [(True, "online"), (False, "offline")])
@pytest.mark.parametrize("backend", ["claude", "codex"])
def test_agent_passes_boundary_network(context, fakes, network, task, backend):
    ctx = replace(context("agent", {"task": task, "backend": backend}), loop={"boundary": {"network": network}})
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "ok", result.get("error")


# ---- D1/D2：基线环境 ----

def test_baseline_empty_lang_falls_back(monkeypatch):
    monkeypatch.setenv("LANG", "")
    assert baseline_env({"LANG": ""})["LANG"] == "C.UTF-8"
    assert baseline_env({"LANG": "zh_CN.UTF-8"})["LANG"] == "zh_CN.UTF-8"


def test_baseline_passes_proxy_and_cli_homes(monkeypatch):
    source = {"HTTPS_PROXY": "http://proxy.example:8080", "NO_PROXY": "localhost", "all_proxy": "socks5://p:1",
              "CODEX_HOME": "/Users/someone/.codex-alt", "CLAUDE_CONFIG_DIR": "/Users/someone/.claude-alt",
              "SSH_AUTH_SOCK": "/tmp/agent.sock", "OPENAI_API_KEY": "sk-should-not-pass"}
    env = baseline_env(source)
    for name in ("HTTPS_PROXY", "NO_PROXY", "all_proxy", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        assert env[name] == source[name]
    assert "SSH_AUTH_SOCK" not in env and "OPENAI_API_KEY" not in env
    assert "HTTP_PROXY" not in env  # 宿主没有就不编造
    # 配置目录是路径，免脱敏；代理 URL 可能带口令，仍按长值脱敏
    text = "home /Users/someone/.codex-alt via http://proxy.example:8080"
    out = redact(text, env)
    assert "/Users/someone/.codex-alt" in out and "proxy.example" not in out


# ---- BK2/BK5：usage 类型漂移 ----

def test_add_usage_drops_drift():
    total = {"input_tokens": 10}
    dropped = add_usage(total, {"in": True, "out": "12", "a": None, "b": float("nan"), "c": -8, "d": 3.0},
                        {"in": "input_tokens", "out": "output_tokens", "a": "x", "b": "y", "c": "input_tokens", "d": "z"})
    assert dropped == ["in", "out", "a", "b", "c"] and total == {"input_tokens": 10, "z": 3.0}
    assert add_usage({}, "坏", {"x": "y"}) == ["usage"] and add_usage({}, None, {}) == []


def test_claude_usage_drift_not_fatal(context, fakes):
    result, progress = asyncio.run(run(context("agent", {"task": "drift", "backend": "claude"})))
    assert result["status"] == "ok", result.get("error")
    notes = [p["note"] for p in progress if "note" in p]
    assert any("input_tokens" in n and "不是非负数值" in n for n in notes)
    assert any("total_cost_usd" in n for n in notes)
    assert "cost" not in result["usage"]


def test_dsh_usage_never_goes_backwards(monkeypatch, context, tmp_path):
    lines = [{"type": "session", "sessionId": "d"},
             {"type": "status", "phase": "step_end", "usage": {"inputTokens": 10, "outputTokens": True}},
             {"type": "status", "phase": "step_end", "usage": {"inputTokens": -8, "outputTokens": "2"}},
             {"type": "status", "phase": "step_end", "usage": {"inputTokens": float("inf")}},
             {"type": "final", "text": "ok"}]
    capture(monkeypatch, "dsh", lines)
    result, progress = asyncio.run(run(context("agent", {"task": "x"})))
    assert result["status"] == "ok", result.get("error")
    inputs = [p["usage"]["input_tokens"] for p in progress if "usage" in p]
    assert inputs and inputs == sorted(inputs) and inputs[-1] == 10
    assert result["usage"]["input_tokens"] == 10 and "output_tokens" not in result["usage"]


# ---- BK3/BK6：输出收集线性 ----

def test_program_8mb_stderr_lines_relative_to_small_input(context):
    """8MB 的 100 字节行收集耗时与小输入同量级（线性收集）；超小输入的数倍就是退化。"""
    def once(lines, tag):
        code = ("import sys\nw=sys.stderr.buffer\nb=b'x'*99+b'\\n'\n"
                f"for _ in range({lines}): w.write(b)\nprint('{{}}')\n")
        ctx = context("program", {"argv": [sys.executable, "-c", code]}, timeout_seconds=30)
        ctx = replace(ctx, node_dir=ctx.node_dir.with_name(f"test.{tag}"))
        started = time.monotonic()
        result, _ = asyncio.run(run(ctx))
        assert result["status"] == "ok", result.get("error")
        return time.monotonic() - started, ctx

    baseline, _ = once(100, 1)  # 10KB：同样的进程启动与收集路径，输出量可忽略
    elapsed, ctx = once(8 * 2**20 // 100, 2)
    assert len((Path(ctx.node_dir) / "stderr").read_bytes()) == 8 * 2**20 // 100 * 100
    assert elapsed < max(5 * baseline, 1.0), f"8MB 100 字节行用了 {elapsed:.2f} 秒，小输入基线 {baseline:.2f} 秒"


def test_single_40mb_line_peak_memory():
    size = 40 * 2**20
    code = f"import sys\nw=sys.stdout.buffer\nb=b'x'*65536\nfor _ in range({size}//65536): w.write(b)\n"
    lengths = []
    tracemalloc.start()
    try:
        proc = asyncio.run(run_process([sys.executable, "-c", code], on_line=lambda s, t: lengths.append(len(t))))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert lengths == [size] and len(proc.stdout) == size
    assert peak < 3 * size, f"峰值 {peak / size:.1f} 倍"


def test_lines_split_across_chunks_are_exact():
    code = ("import sys,time\nw=sys.stdout.buffer\nw.write(b'a'*70000);w.flush();time.sleep(0.05)\n"
            "w.write(b'b\\nc'*3+b'\\n');w.flush();time.sleep(0.05)\nw.write(b'\\xe4\\xb8');w.flush();time.sleep(0.05)\n"
            "w.write(b'\\xad\\ntail')\n")
    lines = []
    proc = asyncio.run(run_process([sys.executable, "-c", code], on_line=lambda s, t: lines.append(t)))
    assert lines == ["a" * 70000 + "b", "cb", "cb", "c", "中", "tail"]
    assert proc.stdout == "a" * 70000 + "b\ncb\ncb\nc\n中\ntail"


# ---- BK4：非 RuntimeFailure 异常也落原始输出 ----

def test_adapter_exception_keeps_streams(context, monkeypatch):
    class Broken:
        async def run(self, task, cwd, env, on_event=None, **kwargs):
            def line(stream, text):
                if "坏" in text:
                    raise AttributeError("'str' object has no attribute 'get'（reason 字段）")
            await run_process([sys.executable, "-c", "print('前面'); print('坏行'); import sys; print('诊断', file=sys.stderr)"],
                              cwd, env=env, on_line=line)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Broken())
    ctx = context("agent", {"task": "x", "backend": "fake"})
    result, _ = asyncio.run(run(ctx))
    assert result["error"]["kind"] == "invalid_output"
    assert result["error"]["message"].startswith("无效输入或输出 AttributeError: 'str' object has no attribute")
    assert "前面" in (Path(ctx.node_dir) / "stdout").read_text()
    assert "诊断" in (Path(ctx.node_dir) / "stderr").read_text()


def test_codex_null_text_is_not_plugin_crash(context, fakes):
    result, _ = asyncio.run(run(context("agent", {"task": "nulltext", "backend": "codex"})))
    assert result["status"] == "ok", result.get("error")


# ---- BK7：PULSELOOP_* 坏路径点名 ----

@pytest.mark.parametrize("variable,cls", [("PULSELOOP_DSH", DshBackend), ("PULSELOOP_CODEX", CodexBackend),
                                          ("PULSELOOP_CLAUDE", ClaudeBackend), ("PULSELOOP_OPENCODE", OpencodeBackend)])
@pytest.mark.parametrize("shape,reason", [("missing", "不存在"), ("dir", "是目录"), ("plain", "不可执行")])
def test_bad_override_path_named(monkeypatch, tmp_path, variable, cls, shape, reason):
    path = tmp_path / "bin-target"
    if shape == "dir":
        path.mkdir()
    elif shape == "plain":
        path.write_text("#!/bin/sh\n")
    monkeypatch.setenv(variable, str(path))
    with pytest.raises(RuntimeFailure) as error:
        asyncio.run(cls().run("x", tmp_path, {}))
    assert error.value.error["kind"] == "provider_error"
    assert error.value.error["message"].startswith(f"{variable}={path} {reason}")

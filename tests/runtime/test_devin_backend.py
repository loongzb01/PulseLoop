"""devin backend（2026-12-10）离线回放：假 devin 吐真跑录下的脱敏 ATIF-v1.7 export JSON，零真实模型调用。
(a) 找二进制；(b) 剥宿主 DEVIN_*/ANTIGRAVITY_*、XDG 配置目录隔离与临时目录清理、项目 .devin/ 预检；
(c) 只读/写命令行与 config.json 权限、system 前置、长任务 --prompt-file、家族型号+强度拼装、续接、无工具拒绝；
(d) 会话/实报型号/含缓存扣除的用量/思考只落产物不进事件与总结、只读事后审计、强度不一致拦截、额度/认证/错误分类、超时与后代回收；
(e) agent（含接着改续接与 reasoning.txt）与 judge 节点联调。"""
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import time

import pytest

from pulseloop.kernel import events, types
from pulseloop.runtime.backends.base import ARGV_TASK_LIMIT
from pulseloop.runtime.backends.devin import DevinBackend
from pulseloop.runtime.nodes import agent
from pulseloop.runtime.nodes.base import call_backend, run
from pulseloop.runtime.support import RuntimeFailure

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
FAKE = ROOT / "tests/runtime/fake_devin.py"
SESSION = "marsh-mimosa"


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("PULSELOOP_DEVIN", str(FAKE))
    return FAKE


def call(tmp_path, task="write", log=True, workspace=None, **kwargs):
    seen = []
    path = tmp_path / "devin-log.json"
    path.unlink(missing_ok=True)
    env = {**kwargs.pop("env", {}), **({"FAKE_DEVIN_LOG": str(path)} if log else {})}
    ws = workspace or (tmp_path / "ws")
    ws.mkdir(parents=True, exist_ok=True)
    try:
        outcome = asyncio.run(DevinBackend().run(task, ws, env, on_event=seen.append, **kwargs))
    except RuntimeFailure as exc:
        outcome = exc
    record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    return outcome, record, seen


def checked(ctx):
    result, progress = asyncio.run(run(ctx))
    assert types.validate("result", result) == []
    for payload in progress:
        event = events.make(
            "node_progress",
            run_id="test",
            ts=result["started_at"],
            round=1,
            branch="main",
            node=ctx.node_id,
            attempt=ctx.attempt,
            payload=payload,
        )
        event["seq"] = 1
        assert types.validate("event", event) == []
    return result, progress


def node(context, kind, params, inputs=None, network=True, **kwargs):
    ctx = context(kind, {"backend": "devin", "model": "swe-2.1", **params}, inputs)
    return replace(ctx, loop={"nodes": {}, "boundary": {"network": network}}, **kwargs)


# ---- (a) 找二进制 ----

def test_find_binary_override_and_path(monkeypatch, tmp_path, fake):
    outcome, record, _ = call(tmp_path)
    assert outcome.summary and record["argv"][:4] == ["--process-model", "in-process", "--respect-workspace-trust", "false"]
    bad = tmp_path / "plain"
    bad.write_text("#!/bin/sh\n", encoding="utf-8")
    bad.chmod(0o644)
    for path, reason in ((tmp_path / "missing", "不存在"), (tmp_path, "是目录"), (bad, "不可执行")):
        monkeypatch.setenv("PULSELOOP_DEVIN", str(path))
        outcome, record, _ = call(tmp_path)
        assert isinstance(outcome, RuntimeFailure) and record is None
        assert outcome.error["kind"] == "provider_error"
        assert f"PULSELOOP_DEVIN={path} {reason}" in outcome.error["message"]
    monkeypatch.delenv("PULSELOOP_DEVIN")
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    outcome, _, _ = call(tmp_path)
    assert outcome.error == {"kind": "provider_error", "message": "找不到 devin；安装 Devin CLI 或设置 PULSELOOP_DEVIN"}


# ---- (b) 环境剥离、XDG 隔离清理与工作区 .devin 预检 ----

def test_host_devin_and_antigravity_vars_stripped_and_temp_cleaned(monkeypatch, tmp_path, fake):
    outer = {
        "DEVIN_PERMISSION_MODE": "dangerous",
        "DEVIN_MODEL": "claude-fable-5-2-max",
        "DEVIN_SANDBOX": "1",
        "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:4100",
        "ANTIGRAVITY_CSRF_TOKEN": "csrf-secret",
    }
    for k, v in outer.items():
        monkeypatch.setenv(k, v)
    outcome, record, _ = call(tmp_path, env={**outer, "KEEP_ME": "kept"}, read_only=True)
    assert outcome.summary, outcome
    child_env = record["env"]
    assert not [k for k in child_env if k.startswith(("DEVIN_", "ANTIGRAVITY_"))]
    assert child_env["KEEP_ME"] == "kept" and child_env["HOME"] == os.environ["HOME"]
    xdg_path = Path(child_env["XDG_CONFIG_HOME"])
    assert not xdg_path.exists(), "单次运行的临时 XDG 与 export 目录必须在 finally 里彻底删掉"


@pytest.mark.parametrize("rel", [".devin/config.json", ".devin/config.local.json",
                                 ".devin/mcp_config.json", ".devin/mcp_config.local.json"])
def test_workspace_devin_configs_refused_in_cwd_and_git_root(tmp_path, repo, fake, rel):
    sub = repo / "packages" / "sub"
    sub.mkdir(parents=True)
    bad_file = repo / rel
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text("{}", encoding="utf-8")
    outcome, record, _ = call(tmp_path, workspace=sub)
    assert record is None and isinstance(outcome, RuntimeFailure)
    assert outcome.error["kind"] == "provider_error" and rel in outcome.error["message"]


# ---- (c) 命令行、权限配置、型号与强度 ----

def test_write_and_network_permissions(tmp_path, fake):
    outcome, record, _ = call(tmp_path, "do it", model="claude-opus-5.5", effort="high", network=True)
    assert outcome.session_id == SESSION
    assert record["model"] == "claude-opus-5-5-high"
    assert "--sandbox" not in record["argv"] and record["argv"][-1] == "-p"
    assert record["config"]["permissions"] == {"deny": ["mcp__*"]}

    _, offline, _ = call(tmp_path, "do it", model="swe-2.1", network=False)
    assert offline["model"] == "swe-2.1"
    assert set(offline["config"]["permissions"]["deny"]) == {"mcp__*", "Fetch(http://*)", "Fetch(https://*)"}


def test_read_only_config_blocks_writes_exec_and_network(tmp_path, fake):
    _, record, _ = call(tmp_path, "readonly-denied-answered", read_only=True, model="swe-2.1", effort="low")
    assert record["model"] == "swe-2-1-low"
    idx = record["argv"].index("--permission-mode")
    assert record["argv"][idx + 1] == "auto"
    perms = record["config"]["permissions"]
    assert perms["allow"] == ["read", "grep", "glob"]
    for rule in ("edit", "exec", "Write(**)", "Write(/**)", "Fetch(http://*)", "Fetch(https://*)", "mcp__*"):
        assert rule in perms["deny"]


def test_system_prefix_dash_task_resume_and_long_prompt_file(tmp_path, fake):
    _, record, _ = call(tmp_path, "-n 任务", system="只说中文", session_id="sess-9")
    assert record["resume"] == "sess-9"
    assert record["task"] == "系统要求：\n只说中文\n\n任务：\n-n 任务"

    long_task = "LONG" + "字" * (ARGV_TASK_LIMIT // 2)
    outcome, record, _ = call(tmp_path, long_task)
    assert outcome.summary == f"收到 {len(long_task.encode('utf-8'))} 字节\n"
    assert record["task"] == long_task


def test_efforts_and_model_resolution():
    assert DevinBackend.efforts() == DevinBackend.efforts("swe-2.1") == ("low", "medium", "high", "max")
    assert DevinBackend.efforts("claude-opus-5.5") == ("low", "medium", "high", "max")
    assert DevinBackend.efforts("gemini-4-carbon") == ("low", "medium", "high")
    assert DevinBackend.efforts("gemini-4-neon") == ("low", "medium", "high")
    assert DevinBackend.efforts("swe-2-1-high") == ("high",)
    assert DevinBackend.efforts("swe-2-1-xhigh") == ()


@pytest.mark.parametrize("model,effort,fragment", [
    ("gemini-4-carbon", "max", "可选 low/medium/high"),
    ("gemini-4-neon", "max", "可选 low/medium/high"),
    ("swe-2-1-high", "low", "改用 swe-2-1-low"),
    ("swe-2-1-xhigh", "high", "不在四档里"),
    (None, "extreme", "可选 low/medium/high/max"),
])
def test_illegal_effort_refused_before_start(tmp_path, fake, model, effort, fragment):
    outcome, record, _ = call(tmp_path, model=model, effort=effort)
    assert record is None
    assert outcome.error["kind"] == "backend_error" and fragment in outcome.error["message"]


def test_effort_without_model_uses_default_family(tmp_path, fake):
    _, record, _ = call(tmp_path, "x", effort="high")
    assert record["model"] == "swe-2-1-high"


def test_no_tools_refused(tmp_path, fake):
    outcome, record, _ = call(tmp_path, no_tools=True)
    assert record is None and outcome.error == {"kind": "backend_error", "message": "devin 不支持无工具模式"}
    assert DevinBackend.META["no_tools_capable"] is False and DevinBackend.META["read_only_capable"] is True
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(call_backend(DevinBackend(), "x", tmp_path, {}, no_tools=True))
    assert caught.value.error == {"kind": "provider_error", "message": "DevinBackend 不支持无工具模式"}


# ---- (d) 轨迹解析、缓存扣除用量、思考隔离、事后审计与失败分类 ----

def test_usage_subtracts_cached_tokens_and_reasoning_is_isolated(tmp_path, fake):
    outcome, _, seen = call(tmp_path, "x", model="swe-2.1")
    assert {"type": "session", "session_id": SESSION} in seen
    assert {"type": "model", "model": "swe-2-1-medium"} in seen and outcome.model == "swe-2-1-medium"
    # step 11: prompt=18057, comp=83; step 12: prompt=18190 (含 cached 18016 → uncached 174), comp=25
    # input = 18057 + 174 = 18231; output = 83 + 25 = 108; cache_read = 18016; total = 36355
    assert {k: v for k, v in outcome.usage.items() if k != "seconds"} == {
        "input_tokens": 18231,
        "output_tokens": 108,
        "cache_read_tokens": 18016,
        "total_tokens": 36355,
    }
    assert outcome.reasoning == "先检查工作区并写入目标文件。\n\n确认写入完毕，输出最终回答。"
    assert "写入目标文件" not in outcome.summary
    assert not any("reasoning_content" in e or "metrics" in e for e in seen if isinstance(e, dict))


def test_resume_counts_only_current_turn_metrics_and_reasoning(tmp_path, fake):
    outcome, record, _ = call(tmp_path, "again", session_id="old-devin-session", model="swe-2.1")
    assert record["resume"] == "old-devin-session" and outcome.session_id == "old-devin-session"
    # step 14: prompt=18258 (含 cached 18000 → uncached 258), completion=20
    assert {k: v for k, v in outcome.usage.items() if k != "seconds"} == {
        "input_tokens": 258,
        "output_tokens": 20,
        "cache_read_tokens": 18000,
        "total_tokens": 18278,
    }
    assert outcome.reasoning == "本轮续接思考。" and "上一轮旧思考" not in outcome.reasoning


def test_final_metrics_fallback_and_resume_missing_user_marker_warning(tmp_path, fake):
    outcome, _, _ = call(tmp_path, "final-only-usage", model="swe-2.1")
    assert outcome.usage["input_tokens"] == 36247 - 18016 and outcome.usage["cache_read_tokens"] == 18016

    resumed, _, seen = call(tmp_path, "resume-no-user-marker", session_id="s1", model="swe-2.1")
    assert {k for k in resumed.usage if k != "seconds"} == set()
    assert any("整会话累计" in e.get("message", "") for e in seen if e.get("type") == "warning")


def test_bad_usage_and_cached_gt_prompt_warn_without_crashing(tmp_path, fake):
    outcome, _, seen = call(tmp_path, "badusage", model="swe-2.1")
    assert outcome.summary == "OK\n"
    # step 2 全非法丢弃；step 3 cached(250) > prompt(100) → cached_tokens 丢弃，保留 input=100, output=10
    assert {k: v for k, v in outcome.usage.items() if k != "seconds"} == {
        "input_tokens": 100, "output_tokens": 10, "total_tokens": 110
    }
    warning = next(e["message"] for e in seen if e.get("type") == "warning")
    for field in ("prompt_tokens", "cached_tokens", "completion_tokens"):
        assert field in warning


def test_readonly_post_audit_catches_undenied_write_and_warns_on_denied(tmp_path, fake):
    ok, _, seen = call(tmp_path, "readonly-denied-answered", read_only=True, model="swe-2.1", effort="low")
    assert "只读了文件" in ok.summary
    assert any("拒绝了 2 个操作：write、exec" in e.get("message", "") for e in seen)

    breach, _, _ = call(tmp_path, "readonly-breach", read_only=True, model="swe-2.1", effort="low")
    assert isinstance(breach, RuntimeFailure) and breach.error["kind"] == "backend_error"
    assert "只读模式检测到写或命令工具实际执行：write" in breach.error["message"]


def test_effort_mismatch_in_reported_model_rejected(tmp_path, fake):
    outcome, _, _ = call(tmp_path, "wrong-effort", model="swe-2.1", effort="high")
    assert isinstance(outcome, RuntimeFailure) and outcome.error["kind"] == "backend_error"
    assert "swe-2-1-low 与请求的 effort=high 不符" in outcome.error["message"]


@pytest.mark.parametrize("task,kind,fragment", [
    ("noexport", "invalid_output", "未写出 export"),
    ("badjson", "invalid_output", "不是合法 JSON"),
    ("nosession", "invalid_output", "缺 session_id 或 steps"),
    ("empty", "invalid_output", "没有给出回答"),
    ("readonly-denied-empty", "invalid_output", "被拒绝的操作：write、exec"),
    ("exit", "backend_error", "退出码 7"),
    ("unknown-session", "backend_error", "No session found"),
    ("auth", "provider_error", "devin 未登录或登录失效"),
])
def test_failures_classified(tmp_path, fake, task, kind, fragment):
    ro = task.startswith("readonly-")
    sid = "missing-1" if task == "unknown-session" else None
    outcome, _, _ = call(tmp_path, task, read_only=ro, session_id=sid)
    assert isinstance(outcome, RuntimeFailure), outcome
    assert outcome.error["kind"] == kind and fragment in outcome.error["message"], outcome.error
    assert outcome.stdout is not None and outcome.stderr is not None


@pytest.mark.parametrize("task,seconds", [("quota", 45), ("quota-acu", 120), ("quota-negative", None)])
def test_quota_exhausted_keeps_only_nonnegative_wait(tmp_path, fake, task, seconds):
    outcome, _, _ = call(tmp_path, task, model="claude-opus-5.5", effort="high")
    assert outcome.error["kind"] == "quota_exhausted" and "claude-opus-5-5-high" in outcome.error["message"]
    assert outcome.error.get("retry_after_seconds") == seconds


def test_timeout_reclaims_whole_session(tmp_path, fake):
    pid_file = tmp_path / "child.pid"
    outcome, _, _ = call(tmp_path, "descendant", timeout=1, env={"FAKE_DEVIN_PID": str(pid_file)})
    assert outcome.error["kind"] == "timeout"
    child = int(pid_file.read_text(encoding="utf-8"))
    for _ in range(100):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(child, signal.SIGKILL)
        pytest.fail(f"超时后后代 {child} 还活着")
    outcome, _, _ = call(tmp_path, "timeout", idle_timeout=1)
    assert outcome.error["kind"] == "idle_timeout"


# ---- (e) 节点联调 ----

def test_agent_node_writes_and_persists_reasoning_artifact(context, fake):
    ctx = node(context, "agent", {"task": "write"})
    result, progress = checked(ctx)
    assert result["status"] == "ok", result.get("error")
    assert result["call"]["provider"] == "devin" and result["call"]["model"] == "swe-2-1-medium"
    assert result["output"] == {
        "summary": '{"verdict":"pass","reasons":["ok"]}\n',
        "session_id": SESSION,
        "changed_files": ["new.txt"],
    }
    assert any(p.get("session_id") == SESSION for p in progress)
    assert result["usage"]["total_tokens"] == 36355 and result["usage"]["cache_read_tokens"] == 18016
    assert "reasoning.txt" in result["artifacts"]
    reasoning_file = Path(ctx.node_dir) / "reasoning.txt"
    assert "先检查工作区并写入目标文件。" in reasoning_file.read_text(encoding="utf-8")


def test_agent_node_keeps_reported_model_and_continue_retry(context, fake, tmp_path):
    result, _ = checked(node(context, "agent", {"task": "othermodel"}))
    assert result["status"] == "ok" and result["call"]["model"] == "claude-opus-5-5-high"

    log = tmp_path / "log.json"
    env = {"env": ["FAKE_DEVIN_LOG"]}
    retry = replace(
        node(context, "agent", {"task": "原任务", **env}, env={"FAKE_DEVIN_LOG": str(log)}),
        retry_note="judge 判 block：\n> 缺测试",
        retry_mode="continue",
        retry_session="sess-1",
    )
    result, _ = checked(retry)
    record = json.loads(log.read_text(encoding="utf-8"))
    assert record["resume"] == "sess-1"
    assert record["task"] == f"judge 判 block：\n> 缺测试\n{agent.CONTINUE_TAIL}"
    assert result["status"] == "ok" and result["output"]["session_id"] == "sess-1"
    assert result["usage"]["input_tokens"] == 258


def test_judge_node_is_read_only_and_returns_verdict(context, fake, tmp_path, repo):
    log = tmp_path / "log.json"
    ctx = node(
        context,
        "judge",
        {"prompt": "看看改动", "model": "gemini-4-neon", "effort": "high", "env": ["FAKE_DEVIN_LOG"]},
        env={"FAKE_DEVIN_LOG": str(log)},
    )
    result, _ = checked(ctx)
    assert result["status"] == "ok", result.get("error")
    assert result["output"] == {"verdict": "pass", "reasons": ["ok"]}
    record = json.loads(log.read_text(encoding="utf-8"))
    assert record["model"] == "gemini-4-neon-high"
    assert record["argv"][record["argv"].index("--permission-mode") + 1] == "auto"
    assert not (repo / "new.txt").exists()

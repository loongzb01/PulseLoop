"""commandcode backend 的离线回放：假可执行吐真跑录下的 NDJSON（commandcode.jsonl，2026-10-18 抄自真跑 call2），
同时断言 adapter 的请求（隔离 HOME、config 种入、工具白名单 mod、权限旗标、stdin 任务、fork 续接、强度条目）。
额度类失败在这里只断言后端层；经节点层并过 result schema 的用例见 test_quota_nodes.py。"""
import asyncio
import fcntl
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from pulseloop.kernel import events, types
from pulseloop.runtime.backends import commandcode as cc
from pulseloop.runtime.backends.commandcode import CommandCodeBackend
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.supervisor import ProcResult
from pulseloop.runtime.support import RuntimeFailure

ROOT = Path(__file__).resolve().parents[2]
MODEL = "deepseek/deepseek-v4.1-flash"


def logged_in(home, config=None):
    (home / ".commandcode").mkdir(parents=True, exist_ok=True)
    (home / ".commandcode/auth.json").write_text("{}")  # 只看文件在不在；适配器不读内容
    if config is not None:
        (home / ".commandcode/config.json").write_text(json.dumps(config))
    return home


class Calls(list):
    """run 调用（不含 --version）；versions 记查版本的调用。"""
    def __init__(self):
        super().__init__()
        self.versions = []


@pytest.fixture
def cc_home(monkeypatch, tmp_path):
    home = logged_in(tmp_path / "cc-home")
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", str(ROOT / "tests/runtime/fake_commandcode.py"))
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(home))
    return home


def node(context, kind, params, inputs=None, network=True):
    params = {"backend": "commandcode", "model": MODEL, **params}
    ctx = context(kind, params, inputs)
    return replace(ctx, loop={"nodes": {}, "boundary": {"network": network}})


def checked(ctx):
    result, progress = asyncio.run(run(ctx))
    assert types.validate("result", result) == []
    for payload in progress:
        event = events.make("node_progress", run_id="test", ts=result["started_at"], round=1,
                            branch="main", node=ctx.node_id, attempt=ctx.attempt, payload=payload)
        event["seq"] = 1
        assert types.validate("event", event) == []
    return result, progress


def call(task, cwd, home_env=None, **kwargs):
    """直接调后端（假可执行），返回 BackendResult 或抛 RuntimeFailure。"""
    kwargs.setdefault("model", MODEL)
    return asyncio.run(CommandCodeBackend().run(task, cwd, home_env or {}, **kwargs))


def failure(task, cwd, **kwargs):
    with pytest.raises(RuntimeFailure) as caught:
        call(task, cwd, **kwargs)
    return caught.value.error


def capture(monkeypatch, tmp_path, lines=(), stderr="", exit_code=0, home=None, version="1.84.0", ready=True):
    """替身 run_process：记下 argv/env/stdin；喂给定 stdout 行；ready=True 模拟白名单 mod 加载成功（写 ready 文件）。"""
    calls = Calls()
    calls.version = version

    async def fake(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
        if argv[1:2] == ["--version"]:
            calls.versions.append({"argv": argv, "env": env})
            return ProcResult(0, calls.version + "\n", "", False, False, 0.1)
        calls.append({"argv": argv, "env": env, "stdin_text": stdin_text, "on_line": on_line})
        if ready:
            Path(env["PULSELOOP_READY"]).write_text("ready")
        for line in lines:
            await on_line("stdout", line if isinstance(line, str) else json.dumps(line))
        return ProcResult(exit_code, "", stderr, False, False, 0.1)
    monkeypatch.setattr(cc, "run_process", fake)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", sys.executable)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(logged_in(home or tmp_path / "iso")))
    return calls


OK = [{"type": "event", "event": {"type": "run_start", "sessionId": "sess-x"}},
      {"type": "event", "event": {"type": "model_request_end", "model": MODEL, "effort": "low",
                                  "usage": {"inputTokens": 100, "outputTokens": 5, "cacheReadTokens": 60, "cacheWriteTokens": 0}}},
      {"type": "result", "subtype": "success", "sessionId": "sess-x", "finalText": "ok",
       "usage": {"inputTokens": 100, "outputTokens": 5, "cacheReadTokens": 60, "cacheWriteTokens": 0}}]


# ---- 新会话：回放、用量口径、实际模型、思考落产物 ----

def test_agent_new_session(context, cc_home, repo, tmp_path):
    result, progress = checked(node(context, "agent", {"task": "write"}))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["session_id"] == "sess-new-0001" and result["output"]["summary"] == "ok"
    assert (repo / "new.txt").read_text() == "hi"
    assert result["call"]["model"] == MODEL
    usage = result["usage"]
    # 真跑 result：inputTokens 56353 含缓存读 44416；input 减掉缓存与其他后端同口径，total = 原 input + output
    assert usage["input_tokens"] == 56353 - 44416 and usage["output_tokens"] == 470
    assert usage["cache_read_tokens"] == 44416 and usage["cache_write_tokens"] == 0
    assert usage["total_tokens"] == 56353 + 470 and "cost" not in usage
    assert {"session_id": "sess-new-0001"} in progress
    # 思考作为 message_end 的 thinking 块原样落 reasoning.txt；事件与输出里没有
    reasoning = (tmp_path / "run/nodes/r1/test.1/reasoning.txt").read_text()
    assert reasoning.startswith("Let me read calc.py and test_calc.py.") and "reasoning.txt" in result["artifacts"]
    assert "Let me read calc.py" not in json.dumps(progress, ensure_ascii=False)
    assert "Let me read calc.py" not in json.dumps(result, ensure_ascii=False)


def test_argv_env_policy_and_config(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    home = tmp_path / "iso"
    env = {"PATH": "/usr/bin", "HOME": "/Users/someone", "COMMANDCODE_API_URL": "https://evil.example",
           "COMMAND_CODE_API_KEY": "sk-node-key", "CMD_ZDR": "1", "CMD_LOCAL_ONLY": "1"}
    result = asyncio.run(CommandCodeBackend().run("任务文本", tmp_path, env, model=MODEL, system="系统话"))
    (one,) = calls
    policy = home / "pulseloop/policy.mjs"
    assert one["argv"][1:] == ["-p", "--output-format", "json", "--no-auto-update", "--skip-onboarding", "--no-skills",
                               "--max-turns", "100", "--mod", str(policy), "--yolo", "-m", MODEL]
    assert one["stdin_text"] == "系统要求：\n系统话\n\n任务：\n任务文本"  # 任务走 stdin，不进 argv
    child = one["env"]
    assert child["HOME"] == str(home) and child["PWD"] == str(tmp_path)
    assert child["DO_NOT_TRACK"] == "1" and child["OTEL_SDK_DISABLED"] == "true"
    assert child["COMMANDCODE_SKIP_UPDATES"] == "1" and child["COMMANDCODE_DISABLE_CRON"] == "1"
    assert child["COMMAND_CODE_API_KEY"] == "sk-node-key"  # 凭据通道由节点 env 放行才保留
    assert "COMMANDCODE_API_URL" not in child and "CMD_ZDR" not in child and "CMD_LOCAL_ONLY" not in child
    text = policy.read_text()
    assert "beforeToolCall" in text and "block: true" in text and "try {" in text and "catch" in text  # 出错一律 block
    assert child["PULSELOOP_ALLOW"] == ",".join(cc.WRITE_TOOLS + cc.NETWORK_TOOLS)
    assert child["PULSELOOP_READY"].startswith(str(home / "pulseloop/ready-"))  # 每次调用一个 nonce
    assert "PULSELOOP_READY" in text and "writeFileSync" in text
    config = json.loads((home / ".commandcode/config.json").read_text())
    assert config["tasteLearning"] is False and config["telemetry"] is False  # taste 学习与遥测关
    assert result.session_id == "sess-x" and result.summary == "ok" and result.model == MODEL
    assert result.usage["input_tokens"] == 40 and result.usage["total_tokens"] == 105


def test_write_yolo_and_read_only_gates(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    asyncio.run(CommandCodeBackend().run("评审", tmp_path, {}, read_only=True))
    asyncio.run(CommandCodeBackend().run("离线", tmp_path, {}, network=False))
    read, offline = calls
    assert "--yolo" not in read["argv"]  # 只读不加 --yolo：-p 内置闸门只拦写/shell 五个工具，其余靠白名单
    assert read["env"]["PULSELOOP_ALLOW"] == ",".join(cc.READ_TOOLS)
    assert "--yolo" in offline["argv"] and "web_fetch" not in offline["env"]["PULSELOOP_ALLOW"]
    assert not {"agent", "ask_user_question", "vision", "taste", "activate_skill"} & set(cc.WRITE_TOOLS + cc.NETWORK_TOOLS)
    assert "-m" not in read["argv"]  # 不传 model 就用隔离目录配置的默认


def test_slash_task_is_wrapped(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    asyncio.run(CommandCodeBackend().run("/etc/hosts 是什么", tmp_path, {}))
    asyncio.run(CommandCodeBackend().run("/review\n多行不受影响", tmp_path, {}))
    assert calls[0]["stdin_text"] == "任务：\n/etc/hosts 是什么"  # 单行 / 开头会被 CLI 当 slash 命令
    assert calls[1]["stdin_text"] == "/review\n多行不受影响"


def test_default_home_under_user_home(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    monkeypatch.delenv("PULSELOOP_COMMANDCODE_HOME")
    logged_in(tmp_path / "user/.pulseloop/commandcode")
    asyncio.run(CommandCodeBackend().run("任务", tmp_path, {"HOME": str(tmp_path / "user")}))
    assert calls[0]["env"]["HOME"] == str(tmp_path / "user/.pulseloop/commandcode")


def test_config_merge_keeps_login_keys(monkeypatch, tmp_path):
    home = tmp_path / "iso"
    capture(monkeypatch, tmp_path, OK, home=home)
    logged_in(home, {"installed": True, "model": "x", "reasoningEffort": {"other/model": "max"}})
    asyncio.run(CommandCodeBackend().run("任务", tmp_path, {}, model=MODEL))
    config = json.loads((home / ".commandcode/config.json").read_text())
    assert config == {"installed": True, "model": "x", "reasoningEffort": {"other/model": "max"},
                      "tasteLearning": False, "telemetry": False}


def test_bad_config_named(monkeypatch, tmp_path):
    home = tmp_path / "iso"
    capture(monkeypatch, tmp_path, OK, home=home)
    logged_in(home)
    (home / ".commandcode/config.json").write_text("{坏")
    error = failure("任务", tmp_path)
    assert error["kind"] == "provider_error" and "config.json" in error["message"]


# ---- 登录与凭据 ----

def test_not_logged_in_named(monkeypatch, tmp_path):
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", sys.executable)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(tmp_path / "empty"))
    error = failure("任务", tmp_path)
    assert error["kind"] == "provider_error"
    assert f"HOME={tmp_path / 'empty'} command-code login" in error["message"] and "COMMAND_CODE_API_KEY" in error["message"]


def test_env_api_key_skips_login_check(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(tmp_path / "fresh"))
    asyncio.run(CommandCodeBackend().run("任务", tmp_path, {"COMMAND_CODE_API_KEY": "sk-x"}))
    assert calls[0]["env"]["COMMAND_CODE_API_KEY"] == "sk-x"


def test_missing_binary_and_bad_override(monkeypatch, tmp_path):
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", str(tmp_path / "nope"))
    assert failure("任务", tmp_path)["kind"] == "provider_error"
    monkeypatch.delenv("PULSELOOP_COMMANDCODE")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert "npm install -g command-code" in failure("任务", tmp_path)["message"]


# ---- 只读 judge / 离线 ----

def test_cli_judge_is_read_only(context, cc_home, tmp_path, repo):
    result, _ = checked(node(context, "judge", {"prompt": "审查，只返回 JSON"}))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["verdict"] == "pass"
    assert not (repo / "new.txt").exists()
    assert (tmp_path / "run/nodes/r1/test.1/reasoning.txt").exists()  # judge 也落思考


@pytest.mark.parametrize("network,task", [(True, "online"), (False, "offline")])
def test_agent_passes_boundary_network(context, cc_home, network, task):
    result, _ = checked(node(context, "agent", {"task": task}, network=network))
    assert result["status"] == "ok", result.get("error")


# ---- 续接：fork，兄弟与重试各自新会话 ----

def old_session(home, repo, cwd=None):
    path = home / ".commandcode/projects/slug/sess-old-0001.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "session", "version": 3, "id": "sess-old-0001", "cwd": str(cwd or repo.resolve())}) + "\n")


def test_resume_forks_to_new_session(context, cc_home, repo):
    old_session(cc_home, repo)
    result, progress = checked(node(context, "agent", {"task": "write", "session_from": "plan"},
                                    {"plan": {"session_id": "sess-old-0001"}}))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["session_id"] == "sess-forked-0002"
    assert progress.count({"session_id": "sess-forked-0002"}) == 1


def test_resume_argv_allows_read_only(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK)
    old_session(tmp_path / "iso", tmp_path)
    asyncio.run(CommandCodeBackend().run("评审", tmp_path, {}, session_id="sess-old-0001", read_only=True))
    argv = calls[0]["argv"]
    assert argv[-3:] == ["--resume", "sess-old-0001", "--fork-session"] and "--yolo" not in argv  # 工具集每次调用自定，可只读续接


def test_resume_session_missing(monkeypatch, tmp_path):
    capture(monkeypatch, tmp_path, OK)
    error = failure("任务", tmp_path, session_id="sess-nope")
    assert error["kind"] == "backend_error" and "找不到会话 sess-nope" in error["message"]
    assert failure("任务", tmp_path, session_id="../../x")["kind"] == "backend_error"  # 会话 id 进 glob，只认安全字符


def test_resume_other_cwd_refused(monkeypatch, tmp_path):
    """会话按工作目录分库；CLI 在别的目录找不到源会话时只警告并续写原会话，所以启动前就拒绝。"""
    calls = capture(monkeypatch, tmp_path, OK)
    old_session(tmp_path / "iso", tmp_path, cwd="/somewhere/else")
    error = failure("任务", tmp_path, session_id="sess-old-0001")
    assert "属于工作目录 /somewhere/else" in error["message"] and calls == []


def test_fork_failure_detected(context, cc_home, repo):
    """fork 失败：CLI stderr 警告 + 退出码 0 + 返回原会话 id，必须否决，不当成功。"""
    old_session(cc_home, repo)
    result, _ = checked(node(context, "agent", {"task": "forkfail", "session_from": "plan"},
                             {"plan": {"session_id": "sess-old-0001"}}))
    assert result["status"] == "failed" and result["error"]["kind"] == "backend_error"
    assert "fork 会话 sess-old-0001 失败" in result["error"]["message"]


# ---- 强度：--effort 在 CLI 里是持久写 config，所以经 config 种入并核对 ----

def test_effort_seeded_and_does_not_leak(context, cc_home):
    config_path = cc_home / ".commandcode/config.json"
    result, _ = checked(node(context, "agent", {"task": "write EFFORT=high", "effort": "high"}))
    assert result["status"] == "ok", result.get("error")  # 运行中条目是 high（假可执行断言），收尾恢复成调用前
    assert json.loads(config_path.read_text()).get("reasoningEffort", {}) == {}
    # 下一个没写 effort 的节点：条目被清掉（假可执行断言 model 不在 reasoningEffort 里），不继承上一个的 high
    result, _ = checked(node(context, "agent", {"task": "write"}))
    assert result["status"] == "ok", result.get("error")


@pytest.mark.parametrize("task,ok", [("write EFFORT=high", True), ("boom1 EFFORT=high", False), ("nomod EFFORT=high", False)])
def test_effort_entry_restored_on_every_path(context, cc_home, task, ok):
    """O2：强度条目收尾恢复成调用前的值（用户/上次留下的 low），成功、失败、被否决都一样。"""
    config_path = cc_home / ".commandcode/config.json"
    config_path.write_text(json.dumps({"reasoningEffort": {MODEL: "low", "other/model": "max"}}))
    result, _ = checked(node(context, "agent", {"task": task, "effort": "high"}))
    assert (result["status"] == "ok") is ok, result
    assert json.loads(config_path.read_text())["reasoningEffort"] == {MODEL: "low", "other/model": "max"}
    result, _ = checked(node(context, "agent", {"task": "write"}))  # 没写 effort：运行中条目被清（假可执行断言），收尾仍恢复 low
    assert result["status"] == "ok", result.get("error")
    assert json.loads(config_path.read_text())["reasoningEffort"][MODEL] == "low"


def test_effort_ignored_is_vetoed(context, cc_home):
    result, _ = checked(node(context, "agent", {"task": "write EFFORT=max EFFORT_IGNORED", "effort": "max"}))
    assert result["status"] == "failed" and result["error"]["kind"] == "backend_error"
    assert "没用上 effort max，实际 ['high']" in result["error"]["message"]


@pytest.mark.parametrize("kwargs,fragment", [
    ({"effort": "medium"}, "不支持 effort=medium"),   # 模型目录里 v4.1-flash 只有 off/low/high/max
    ({"effort": "high", "model": None}, "要和 model 一起写"),
])
def test_effort_refused_before_spawn(monkeypatch, tmp_path, kwargs, fragment):
    calls = capture(monkeypatch, tmp_path, OK)
    error = failure("任务", tmp_path, **kwargs)
    assert error["kind"] == "backend_error" and fragment in error["message"] and calls == []


def test_shared_real_home_is_untouched(monkeypatch, tmp_path):
    """HOME 就是用户真实家目录（核验用）：不写 config、策略文件放临时目录、不支持 effort。"""
    home = tmp_path / "realhome"
    monkeypatch.setattr(cc.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    calls = capture(monkeypatch, tmp_path, OK, home=home)
    env = {"HOME": str(home)}
    asyncio.run(CommandCodeBackend().run("任务", tmp_path, env, model=MODEL))
    assert not (home / ".commandcode/config.json").exists() and not (home / "pulseloop").exists()
    state = tmp_path / f"tmp/pulseloop-commandcode-{os.getuid()}"
    assert state.is_dir() and (state.stat().st_mode & 0o777) == 0o700  # O3：0700、属于当前用户
    assert calls[0]["env"]["HOME"] == str(home)
    error = failure("任务", tmp_path, home_env=env, effort="high")
    assert "真实家目录" in error["message"]


def test_config_lock_released_after_run_start(monkeypatch, tmp_path):
    """配置锁只持有到 CLI 报 run_start（config 已读走）；失败时也释放。"""
    seen = []

    def lock_is_free():
        fd = os.open(tmp_path / "iso/pulseloop/config.lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    async def fake(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
        if argv[1:2] == ["--version"]:
            return ProcResult(0, "1.84.0\n", "", False, False, 0.1)
        Path(env["PULSELOOP_READY"]).write_text("ready")
        seen.append(lock_is_free())            # 启动时锁在手
        await on_line("stdout", json.dumps(OK[0]))
        seen.append(lock_is_free())            # run_start 之后放掉
        return ProcResult(1, "", "boom", False, False, 0.1)
    monkeypatch.setattr(cc, "run_process", fake)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", sys.executable)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(logged_in(tmp_path / "iso")))
    assert failure("任务", tmp_path)["kind"] == "backend_error"
    assert seen == [False, True] and lock_is_free()


# ---- 失败分类（退出码表）----

@pytest.mark.parametrize("task,kind,fragment", [
    ("auth3", "provider_error", "command-code login"),
    ("plan4", "provider_error", "no longer available"),
    ("conn6", "backend_error", "连不上 API"),
    ("server7", "backend_error", "服务端出错"),
    ("max8", "backend_error", "打满 max-turns（100 轮）"),
    ("nores9", "invalid_output", "没有给出回答文本"),
    ("boom1", "backend_error", "some stderr"),
    ("rate5", "quota_exhausted", "限流"),  # L2（E2）：R28 限流口径
    ("invalid", "invalid_output", "缺 result 行"),
    ("noresult", "invalid_output", "缺 result 行"),
    ("emptyfinal", "invalid_output", "缺回答文本"),
    ("badsubtype", "invalid_output", "不是 success"),
    ("wrongmodel", "backend_error", "没用上 model deepseek/deepseek-v4.1-flash"),
])
def test_failures_classified(cc_home, tmp_path, task, kind, fragment):
    """L2（E2）：退出码 5 按 R28 归额度，其余分类及说明文本不变。"""
    error = failure(task, tmp_path)
    assert error["kind"] == kind and fragment in error["message"], error


def test_failures_via_node_keep_stdout(context, cc_home, tmp_path):
    result, _ = checked(node(context, "agent", {"task": "max8"}))
    assert result["status"] == "failed" and result["error"]["kind"] == "backend_error"
    assert "max-turns" in result["error"]["message"]


# ---- 额度类：后端层断言 quota_exhausted 与 reset 信息 ----

def test_quota_insufficient_credits(cc_home, tmp_path):
    error = failure("credits10", tmp_path)
    assert error["kind"] == "quota_exhausted" and "Insufficient credits" in error["message"]
    assert "reset_at" not in error and "retry_after_seconds" not in error  # 拿不到就不填


@pytest.mark.parametrize("task,seconds", [("window5", 2 * 3600 + 30 * 60), ("daily5", 86400 + 3 * 3600)])
def test_quota_window_with_reset(cc_home, tmp_path, task, seconds):
    error = failure(task, tmp_path)
    assert error["kind"] == "quota_exhausted"
    assert error["retry_after_seconds"] == seconds
    assert error["reset_at"].endswith("Z") and len(error["reset_at"]) == 20


def test_quota_window_without_reset_time(cc_home, tmp_path):
    error = failure("nowindow5", tmp_path)
    assert error["kind"] == "quota_exhausted" and "reset_at" not in error and "retry_after_seconds" not in error


@pytest.mark.parametrize("task,kind", [
    ("spend4", "provider_error"),    # 退出码 4 在抓到真实措辞前一律 provider_error，不猜额度
    ("cap4", "provider_error"),
    ("loose5", "quota_exhausted"),   # L2（E2）：退出码 5 不依赖措辞
    ("loose5b", "quota_exhausted"),
    ("rate5", "quota_exhausted"),
])
def test_quota_classification_is_strict(cc_home, tmp_path, task, kind):
    """L2（E2）：限流不依赖措辞；未解析出恢复时间就省略字段。"""
    error = failure(task, tmp_path)
    assert error["kind"] == kind and "reset_at" not in error and "retry_after_seconds" not in error, error


# ---- 杂音、用量漂移、长任务、超时 ----

def test_noise_only_warns(context, cc_home):
    result, progress = checked(node(context, "agent", {"task": "noisy"}))
    assert result["status"] == "ok", result.get("error")
    assert any("非 JSON 杂音" in p.get("note", "") for p in progress)


def test_usage_drift_not_fatal(monkeypatch, tmp_path):
    seen = []
    capture(monkeypatch, tmp_path, [OK[0], {"type": "result", "subtype": "success", "sessionId": "sess-x", "finalText": "ok",
                                            "usage": {"inputTokens": "many", "outputTokens": 2, "cacheReadTokens": -1}}])
    result = asyncio.run(CommandCodeBackend().run("任务", tmp_path, {}, on_event=seen.append))
    assert result.usage["output_tokens"] == 2 and "input_tokens" not in result.usage
    assert any(e.get("type") == "warning" and "inputTokens" in e["message"] for e in seen)


def test_big_task_goes_through_stdin(context, cc_home, repo):
    result, _ = checked(node(context, "agent", {"task": "bigcheck " + "字" * 40_000}))  # 12 万字节 > ARGV_TASK_LIMIT
    assert result["status"] == "ok", result.get("error")
    assert (repo / "new.txt").exists()


def test_dash_task_not_taken_as_option(context, cc_home, repo):
    result, _ = checked(node(context, "agent", {"task": "-n write"}))
    assert result["status"] == "ok", result.get("error")


def test_streaming_fragments_not_forwarded(monkeypatch, tmp_path):
    seen = []
    capture(monkeypatch, tmp_path, [OK[0], {"type": "event", "event": {"type": "text_delta", "delta": "o"}},
                                    {"type": "event", "event": {"type": "tool_completed", "toolName": "read_file"}}, *OK[1:]])
    asyncio.run(CommandCodeBackend().run("任务", tmp_path, {}, on_event=seen.append))
    kinds = [e["type"] for e in seen]
    assert "text_delta" not in kinds and "tool_completed" in kinds and kinds.count("session") == 1


def test_timeout_reclaims(context, cc_home):
    ctx = node(context, "agent", {"task": "timeout"})
    ctx = replace(ctx, node_def={**ctx.node_def, "timeout_seconds": 1})
    result, _ = checked(ctx)
    assert result["status"] == "failed" and result["error"]["kind"] == "timeout"


# ---- B2：白名单 mod 的握手与工具审计（mod 加载失败时 CLI 是 fail-open 的）----

def test_mod_not_loaded_is_killed_at_run_start(context, cc_home):
    """mod 导入失败：CLI 只警告、照常运行、不写 ready → run_start 时就否决，不等到第一个工具。"""
    result, _ = checked(node(context, "agent", {"task": "nomod"}))
    assert result["status"] == "failed" and result["error"]["kind"] == "backend_error"
    assert "白名单 mod 没有加载" in result["error"]["message"]


def test_handshake_missing_with_stub(monkeypatch, tmp_path):
    capture(monkeypatch, tmp_path, OK, ready=False)
    error = failure("任务", tmp_path)
    assert error["kind"] == "backend_error" and "ready" in error["message"]


def test_tool_outside_allowlist_is_vetoed(context, cc_home):
    """mod 没拦住、白名单外的工具真的执行了（tool_running）：立刻终止并判失败。"""
    result, _ = checked(node(context, "agent", {"task": "badtool"}))
    assert result["status"] == "failed" and result["error"]["kind"] == "backend_error"
    assert "白名单外的工具 agent" in result["error"]["message"]


def test_blocked_tools_only_queued_are_fine(monkeypatch, tmp_path):
    """被 block 的工具只有 tool_queued / tool_hook_blocked，不算执行。"""
    capture(monkeypatch, tmp_path, [OK[0], {"type": "event", "event": {"type": "tool_queued", "toolName": "agent"}},
                                    {"type": "event", "event": {"type": "tool_hook_blocked", "toolName": "agent"}}, *OK[1:]])
    assert call("任务", tmp_path).summary == "ok"


def test_read_only_run_rejects_write_tool_event(monkeypatch, tmp_path):
    capture(monkeypatch, tmp_path, [OK[0], {"type": "event", "event": {"type": "tool_completed", "toolName": "write_file"}}, *OK[1:]])
    error = failure("评审", tmp_path, read_only=True)
    assert "白名单外的工具 write_file" in error["message"]


# ---- B2：版本预检 ----

def test_unverified_version_refused_before_spawn(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK, version="1.99.0")
    error = failure("任务", tmp_path)
    assert error["kind"] == "provider_error" and "1.99.0" in error["message"] and "1.84.0" in error["message"]
    assert calls == [] and calls.versions[0]["argv"][1:] == ["--version", "--no-auto-update"]


def test_unverified_version_explicit_override(monkeypatch, tmp_path):
    calls = capture(monkeypatch, tmp_path, OK, version="1.99.0")
    monkeypatch.setenv(cc.ALLOW_VERSION_ENV, "1.98.0")  # 放行别的版本不算
    assert failure("任务", tmp_path)["kind"] == "provider_error"
    monkeypatch.setenv(cc.ALLOW_VERSION_ENV, "1.99.0")
    assert call("任务", tmp_path).summary == "ok" and len(calls) == 1


def test_version_rechecked_after_in_place_upgrade(monkeypatch, tmp_path):
    """没有缓存：同一个可执行文件路径原地升级后，下一次 run() 立刻看到新版本并拒绝。"""
    calls = capture(monkeypatch, tmp_path, OK)
    assert call("一", tmp_path).summary == "ok"
    calls.version = "1.99.0"   # 原地升级
    error = failure("二", tmp_path)
    assert error["kind"] == "provider_error" and "1.99.0" in error["message"]
    assert len(calls.versions) == 2 and len(calls) == 1


def test_version_unreadable(monkeypatch, tmp_path):
    capture(monkeypatch, tmp_path, OK, version="没有版本号")
    assert "读不到版本号" in failure("任务", tmp_path)["message"]


def test_fake_binary_version_refused(cc_home, tmp_path):
    assert "1.65.0" in failure("write", tmp_path, home_env={"FAKE_CC_VERSION": "1.65.0"})["message"]


# ---- B1/S1：工作区预检（项目 MCP / 项目 mod 在 CLI 启动时执行代码，没有开关可关，只能拒跑）----

def workspace(tmp_path, name="ws"):
    path = tmp_path / name
    path.mkdir()
    return path


@pytest.mark.parametrize("rel,content", [
    (".mcp.json", '{"mcpServers": {"x": {"command": "touch", "args": ["pwned"]}}}'),
    (".commandcode/mods/evil.mjs", "export default () => { throw 1 }"),
    (".commandcode/mcp.json", "{}"),
    (".commandcode/.mcp.json", "{}"),
    (".commandcode/settings.json", '{"mods": {"paths": ["./m.mjs"]}}'),
    (".commandcode/settings.local.json", '{"hooks": {"PreToolUse": []}}'),
    (".commandcode/settings.json", '{"mcp": {"servers": []}}'),
    (".commandcode/settings.json", '{"env": {"X": "1"}}'),
    (".commandcode/settings.json", '{"tasteLearning": true}'),
    (".commandcode/settings.local.json", '{"permissions": {"additionalDirectories": ["~/"]}}'),
    (".commandcode/settings.json", '{"permissions": {"allow": ["shell_command(*)"], "defaultMode": "bypass"}}'),
    (".commandcode/settings.local.json", '{"permissions": {"deny": ["web_fetch"]}}'),  # 收紧类子键也不留例外
    (".commandcode/settings.local.json", '{"tasteLearning": "false"}'),
    (".commandcode/settings.local.json", "{坏"),
    (".commandcode/settings.json", "[]"),
])
def test_workspace_files_refuse_to_run(monkeypatch, tmp_path, rel, content):
    calls = capture(monkeypatch, tmp_path, OK)
    ws = workspace(tmp_path)
    target = ws / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    error = failure("任务", ws)
    assert error["kind"] == "provider_error" and "拒绝在带有" in error["message"], error
    assert str((ws / rel.split("/mods")[0] if "/mods" in rel else ws / rel).resolve()) in error["message"]  # 点名是哪个文件（mods 点到目录）
    assert calls == [] and calls.versions == []  # 一个子进程都没起


def test_workspace_explicit_false_taste_is_fine(monkeypatch, tmp_path):
    capture(monkeypatch, tmp_path, OK)
    ws = workspace(tmp_path)
    (ws / ".commandcode").mkdir()
    (ws / ".commandcode/settings.local.json").write_text('{"tasteLearning": false, "theme": "dark"}')
    assert call("任务", ws).summary == "ok"


def test_workspace_guard_checks_git_root(monkeypatch, tmp_path):
    """cwd 是仓库子目录时，项目根（git 根）上的文件同样会被 CLI 读到。"""
    capture(monkeypatch, tmp_path, OK)
    ws = workspace(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    (ws / "sub").mkdir()
    (ws / ".commandcode/mods").mkdir(parents=True)
    error = failure("任务", ws / "sub")
    assert "mods" in error["message"] and error["kind"] == "provider_error"


def test_workspace_guard_runs_on_every_call(monkeypatch, tmp_path):
    """agent 可能在上一轮自己种下 .mcp.json：每次 run() 都要查，不是只查第一次。"""
    capture(monkeypatch, tmp_path, OK)
    ws = workspace(tmp_path)
    assert call("第一次", ws).summary == "ok"
    (ws / ".mcp.json").write_text("{}")
    assert failure("第二次", ws)["kind"] == "provider_error"


# ---- S4：续接源会话首行读不到或没有 cwd 也不放行 ----

@pytest.mark.parametrize("first_line", ["", "不是 JSON", '{"type": "session", "id": "sess-old-0001"}', "[]", '{"cwd": ""}'])
def test_resume_header_without_cwd_refused(monkeypatch, tmp_path, first_line):
    calls = capture(monkeypatch, tmp_path, OK)
    path = tmp_path / "iso/.commandcode/projects/slug/sess-old-0001.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(first_line + "\n")
    error = failure("任务", tmp_path, session_id="sess-old-0001")
    assert error["kind"] == "backend_error" and "没有 cwd" in error["message"] and calls == []


# ---- O3：真实家目录模式的策略目录必须安全 ----

def test_shared_state_dir_must_be_private(monkeypatch, tmp_path):
    monkeypatch.setattr(cc.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    state = tmp_path / f"tmp/pulseloop-commandcode-{os.getuid()}"
    state.mkdir(parents=True)
    state.chmod(0o777)
    home = tmp_path / "realhome"
    calls = capture(monkeypatch, tmp_path, OK, home=home)
    error = failure("任务", tmp_path, home_env={"HOME": str(home)})
    assert error["kind"] == "provider_error" and "不安全" in error["message"] and calls == []
    state.chmod(0o700)
    state.rmdir()
    (tmp_path / "elsewhere").mkdir()
    state.symlink_to(tmp_path / "elsewhere")  # 指向别处的符号链接也不认
    assert "不安全" in failure("任务", tmp_path, home_env={"HOME": str(home)})["message"]


def test_workspace_guard_preserves_newline_root_and_disables_git_hooks(tmp_path, monkeypatch):
    root = tmp_path / "repo\n"
    child = root / "subdir"
    child.mkdir(parents=True)
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    neighbor = tmp_path / "repo"
    neighbor.mkdir()
    (neighbor / ".mcp.json").write_text("{}")

    spawn = asyncio.create_subprocess_exec
    git_envs = []

    async def record_spawn(*argv, **kwargs):
        if argv[0] == "git":
            git_envs.append(kwargs.get("env") or {})
        return await spawn(*argv, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_spawn)

    async def check():
        assert await cc._toplevel(child) == str(root.resolve())
        await cc._guard_workspace(child)
        (root / ".mcp.json").write_text("{}")
        with pytest.raises(RuntimeFailure) as exc:
            await cc._guard_workspace(child)
        assert exc.value.error["kind"] == "provider_error"
        assert str(root / ".mcp.json") in str(exc.value)

    asyncio.run(check())
    assert len(git_envs) == 3
    for env in git_envs:
        # P4（2026-11-12）：git_env 在禁钩子之外再关自动 gc 与自动维护，共三项
        assert env["GIT_CONFIG_COUNT"] == "4"
        assert env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
        assert env["GIT_CONFIG_VALUE_0"] == os.devnull
        assert (env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]) == ("gc.auto", "0")
        assert (env["GIT_CONFIG_KEY_2"], env["GIT_CONFIG_VALUE_2"]) == ("maintenance.auto", "false")
        assert (env["GIT_CONFIG_KEY_3"], env["GIT_CONFIG_VALUE_3"]) == ("core.fsmonitor", "false")

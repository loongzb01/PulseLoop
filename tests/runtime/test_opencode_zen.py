"""opencode 接 Zen 免费模型与 Go（2026-10-18 opencode-zen）：免费模型不要凭据、强度按模型核对、额度/限流识别、未登录给登录命令。
离线：run_process 替身 + fake_opencode 回放真跑录下的失败流；额度类错误的形状取自 opencode 源码的错误分类与 Zen 的公开 issue，
未真实触发（见 runtime/AGENTS.md 功课记录）。后端层只断言 kind 与 reset_at/retry_after_seconds；节点层与 result schema 校验见 test_quota_nodes.py。"""
import asyncio
import json
import sys
from pathlib import Path

import pytest

from pulseloop.runtime.backends import opencode as opencode_module
from pulseloop.runtime.backends.opencode import OpencodeBackend
from pulseloop.runtime.supervisor import ProcResult
from pulseloop.runtime.support import RuntimeFailure

ROOT = Path(__file__).resolve().parents[2]
ZEN_FREE = "opencode/deepseek-v4.1-flash-free"
OK = [{"type": "step_start", "sessionID": "s-new", "part": {}},
      {"type": "text", "sessionID": "s-new", "part": {"text": "ok"}}]


def capture(monkeypatch, stdout_lines, export=None):
    calls = []

    async def fake(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
        calls.append({"argv": argv, "env": env, "stdin_text": stdin_text})
        if argv[1:3] == ["session", "export"]:
            body = json.dumps(export) if export is not None else ""
            return ProcResult(0 if export is not None else 1, body, "", False, False, 0.1)
        for line in stdout_lines:
            await on_line("stdout", json.dumps(line))
        return ProcResult(0, "", "", False, False, 0.1)
    monkeypatch.setattr(opencode_module, "run_process", fake)
    monkeypatch.setenv("PULSELOOP_OPENCODE", sys.executable)
    return calls


def free_record(variant="default"):
    return {"info": {"id": "s-new"}, "messages": [
        {"type": "user"}, {"type": "assistant", "agent": "pulseloop-write",
                           "model": {"providerID": "opencode", "id": "deepseek-v4.1-flash-free", "variant": variant},
                           "cost": 0, "tokens": {"input": 5479, "output": 153, "reasoning": 0,
                                                 "cache": {"read": 11264, "write": 0}}},
        {"type": "idle", "outcome": "succeeded"}]}


@pytest.fixture
def iso(monkeypatch, tmp_path):
    home = tmp_path / "iso"
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(home))
    return home


# ---- 凭据：Zen 免费模型不要，用量 0 也照记 ----

def test_zen_free_model_needs_no_credential_and_records_zero_cost(monkeypatch, tmp_path, iso):
    calls = capture(monkeypatch, OK, free_record())
    result = asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, model=ZEN_FREE))
    assert calls[0]["argv"][calls[0]["argv"].index("-m") + 1] == ZEN_FREE
    assert not [k for k in calls[0]["env"] if k.endswith("_API_KEY")]  # 免费模型不带任何凭据
    assert result.model == ZEN_FREE
    assert result.usage["cost"] == 0 and result.usage["currency"] == "USD"  # 免费模型 0 也照记


# ---- 强度按模型核对 ----

@pytest.mark.parametrize("model,effort,expected", [
    (ZEN_FREE, "high", ZEN_FREE + "#high"),
    (ZEN_FREE, "low", ZEN_FREE + "#low"),
    ("opencode-go/deepseek-v4-pro", "max", "opencode-go/deepseek-v4-pro#max"),
    ("opencode/some-new-model", "high", "opencode/some-new-model#high"),  # 表里没有的模型交给 opencode 自己裁决
])
def test_effort_variant_follows_model(monkeypatch, tmp_path, iso, model, effort, expected):
    calls = capture(monkeypatch, OK, free_record(effort))
    asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, model=model, effort=effort))
    assert calls[0]["argv"][calls[0]["argv"].index("-m") + 1] == expected


@pytest.mark.parametrize("model,effort,fragment", [
    ("opencode-go/deepseek-v4-pro", "low", "high/max"),  # 有变体但没有这一档：点名该模型支持哪些
    ("opencode/longcat-2.5-preview-free", "high", "没有强度变体"),
    ("opencode-go/kimi-k3", "high", "max"),
    (ZEN_FREE, "medium", "low/high/max"),
])
def test_effort_unsupported_by_model_names_supported(monkeypatch, tmp_path, iso, model, effort, fragment):
    calls = capture(monkeypatch, OK, free_record())
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, model=model, effort=effort))
    error = caught.value.error
    assert error["kind"] == "backend_error" and model in error["message"] and fragment in error["message"], error
    assert calls == []  # 启动前就拒绝


# ---- 额度 / 限流 ----

def error_stream(error):
    return [{"type": "step_start", "sessionID": "s-new", "part": {}},
            {"type": "error", "sessionID": "s-new", "error": error}]


def run_failing(monkeypatch, tmp_path, error, model=ZEN_FREE, env=None):
    capture(monkeypatch, error_stream(error))
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(OpencodeBackend().run("任务", tmp_path, env or {}, model=model))
    return caught.value.error


@pytest.mark.parametrize("error,extra", [
    # 类型来自 opencode 源码的错误分类（provider.quota / provider.rate-limit）；文字来自 Zen 的公开 issue
    ({"type": "provider.quota", "message": "Free usage exceeded, subscribe to Go", "status": 429}, {}),
    ({"type": "provider.rate-limit", "message": "Rate limit exceeded. Please try again later.", "status": 429}, {}),
    ({"type": "provider.rate-limit", "message": "Rate limit exceeded, retry in 90 seconds", "status": 429},
     {"retry_after_seconds": 90}),
    ({"type": "provider.rate-limit", "message": "slow down. Try again after 5 minutes"}, {"retry_after_seconds": 300}),
    ({"type": "provider.quota", "message": "limit", "retryAfter": 30}, {"retry_after_seconds": 30}),
    ({"type": "provider.quota", "message": "limit", "resetAt": 1792400000000}, {"reset_at": "2026-10-19T08:53:20Z"}),
    ({"type": "provider.quota", "message": "limit", "resetAt": "2026-10-19T08:53:20Z"}, {"reset_at": "2026-10-19T08:53:20Z"}),
    ({"type": "provider.quota", "message": "limit", "resetAt": "2026-10-19T16:53:20+08:00"},
     {"reset_at": "2026-10-19T08:53:20Z"}),  # 统一成 UTC、带 Z
    ({"type": "provider.quota", "message": "limit", "resetAt": "2026-10-19T08:53:20"}, {"reset_at": "2026-10-19T08:53:20Z"}),
    ({"type": "provider.quota", "message": "limit", "resetAt": "tomorrow morning"}, {}),  # 解析不了就不填
    # 类型缺失 / unknown 时才看文字：专有说法直接认；泛说法要同时有 429 状态码
    ({"message": "Free usage exceeded, subscribe to Go"}, {}),
    ({"message": "insufficient_quota: You exceeded your current quota"}, {}),
    ({"message": "Rate limit exceeded", "status": 429}, {}),
    ({"type": "unknown", "message": "user quota exhausted", "status": 429}, {}),
    ({"type": "unknown", "message": "FreeUsageLimitError: Rate limit exceeded. Please try again later."}, {}),
])
def test_quota_signals_become_quota_exhausted(monkeypatch, tmp_path, error, extra):
    got = run_failing(monkeypatch, tmp_path, error)
    assert got["kind"] == "quota_exhausted" and ZEN_FREE in got["message"], got
    assert {k: v for k, v in got.items() if k not in ("kind", "message")} == extra  # 拿不到的字段不出现


@pytest.mark.parametrize("error", [
    {"type": "provider.internal", "message": "upstream rate limit exceeded", "status": 500},  # 类型明确且不是额度
    {"type": "provider.invalid-request", "message": "context quota too large for this request"},
    {"type": "provider.timeout", "message": "usage limit of the request timer"},
    {"message": "Reconnecting... 2/5 (request timed out)"},
    {"type": "unknown", "message": "Connection reset by peer"},
    {"message": "the quota of your patience"},  # 模糊说法不算
    # 业务报错里碰巧带这些词：不能判成额度
    {"message": "ValueError: usage limit must be positive"},
    {"message": "ValueError: usage limit must be positive", "status": 429},  # usage limit 已不认
    {"message": "Django: user quota exceeded for upload"},
    {"type": "unknown", "message": "Django: user quota exceeded for upload"},  # 泛说法没有 429 不认
    {"message": "rate limit exceeded", "status": 500},
    {"type": "provider.internal", "message": "quota exceeded", "status": 429},  # 类型明确且不是额度
])
def test_vague_errors_stay_backend_error(monkeypatch, tmp_path, error):
    got = run_failing(monkeypatch, tmp_path, error)
    assert got["kind"] == "backend_error" and "retry_after_seconds" not in got and "reset_at" not in got, got


def test_quota_error_then_completed_is_only_a_warning(monkeypatch, tmp_path, iso):
    """先报限流、之后才出回答（重试恢复了）：不失败，只告警，与其他 error 同口径。"""
    error = {"type": "error", "sessionID": "s-new",
             "error": {"type": "provider.rate-limit", "message": "Rate limit exceeded"}}
    capture(monkeypatch, [error, *OK], free_record())
    seen = []
    result = asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, model=ZEN_FREE, on_event=seen.append))
    assert result.summary == "ok" and any(e.get("type") == "warning" for e in seen)


# ---- 未登录 / key 过期（fake_opencode 回放 2026-10-18 真跑录下的流） ----

@pytest.fixture
def fake_home(monkeypatch, tmp_path):
    home = tmp_path / "oc-home"
    monkeypatch.setenv("PULSELOOP_OPENCODE", str(ROOT / "tests/runtime/fake_opencode.py"))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(home))
    return home


@pytest.mark.parametrize("task,fragments", [
    ("auth_expired", ["认证失败", "API key has expired", "OpenCode Console 重新生成 key"]),
    ("unlogged", ["找不到模型 opencode-go/deepseek-v4.1-flash"]),
])
def test_unauthenticated_go_is_provider_error_with_login_command(fake_home, tmp_path, task, fragments):
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(OpencodeBackend().run(task, tmp_path, {}, model="opencode-go/deepseek-v4.1-flash"))
    error = caught.value.error
    assert error["kind"] == "provider_error", error
    assert all(f in error["message"] for f in fragments), error
    assert f"HOME={fake_home} opencode auth login --standalone" in error["message"]  # 可照抄，指向实际用的隔离目录


def test_non_login_provider_no_route_stays_backend_error(fake_home, tmp_path):
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(OpencodeBackend().run("error", tmp_path, {"DEEPSEEK_API_KEY": "sk-fake"},
                                               model="deepseek/deepseek-flash"))
    assert caught.value.error["kind"] == "backend_error"  # deepseek/x 没路由不是登录问题


@pytest.mark.parametrize("kind", ["provider.quota", "provider.rate-limit"])
def test_quota_error_after_text_fails_as_partial_output(monkeypatch, tmp_path, iso, kind):
    """已经出了文字之后才报额度/限流：中途用完，产出是半成品，按 quota_exhausted 失败。"""
    error = {"type": "error", "sessionID": "s-new", "error": {"type": kind, "message": "Rate limit exceeded", "status": 429}}
    capture(monkeypatch, [*OK, error], free_record())
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, model=ZEN_FREE))
    assert caught.value.error["kind"] == "quota_exhausted"


def test_other_error_after_text_is_still_a_warning(monkeypatch, tmp_path, iso):
    error = {"type": "error", "sessionID": "s-new", "error": {"type": "provider.timeout", "message": "Reconnecting 2/5"}}
    capture(monkeypatch, [*OK, error], free_record())
    seen = []
    result = asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, model=ZEN_FREE, on_event=seen.append))
    assert result.summary == "ok" and any(e.get("type") == "warning" for e in seen)


def test_unrecovered_quota_error_before_later_other_error_stays_quota_exhausted(monkeypatch, tmp_path, iso):
    """文字后先报限流、未由后续完整成功步骤恢复就又报普通 error：仍按 quota_exhausted，不得被普通 error 覆盖。"""
    quota = {"type": "error", "sessionID": "s-new", "error": {"type": "provider.rate-limit", "message": "Rate limit exceeded"}}
    other = {"type": "error", "sessionID": "s-new", "error": {"type": "provider.transport", "message": "reset"}}
    capture(monkeypatch, [*OK, quota, other], free_record())
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, model=ZEN_FREE))
    assert caught.value.error["kind"] == "quota_exhausted"


def test_quota_error_after_text_recovered_by_later_complete_step_succeeds(monkeypatch, tmp_path, iso):
    """文字后报限流，但后续新的完整步骤（step_start + 有效正文且无错）恢复时，可成功返回并仅告警。"""
    quota = {"type": "error", "sessionID": "s-new", "error": {"type": "provider.rate-limit", "message": "Rate limit exceeded"}}
    recovered = [{"type": "step_start", "sessionID": "s-new", "part": {}},
                 {"type": "text", "sessionID": "s-new", "part": {"text": "recovered"}}]
    capture(monkeypatch, [*OK, quota, *recovered], free_record())
    seen = []
    result = asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, model=ZEN_FREE, on_event=seen.append))
    assert result.summary == "recovered"
    assert any(e.get("type") == "warning" for e in seen)


# ---- provider.auth：只有 opencode/opencode-go 给登录命令；其余提示检查环境变量 ----

def test_auth_error_for_other_provider_points_to_api_key_env(monkeypatch, tmp_path, iso):
    got = run_failing(monkeypatch, tmp_path, {"type": "provider.auth", "message": "Incorrect API key", "status": 401},
                      model="deepseek/deepseek-flash", env={"DEEPSEEK_API_KEY": "sk-fake"})
    assert got["kind"] == "provider_error" and "认证失败" in got["message"]  # 是 opencode 报的，不是启动前的缺凭据
    assert "DEEPSEEK_API_KEY" in got["message"] and "auth login" not in got["message"]
    other = run_failing(monkeypatch, tmp_path, {"type": "provider.auth", "message": "bad key"}, model="anthropic/x")
    assert other["kind"] == "provider_error" and "*_API_KEY" in other["message"] and "auth login" not in other["message"]

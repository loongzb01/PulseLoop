"""后端的可选方法 auth_status(env, models) -> {ok, account, message}：只跑一条不调模型的登录子命令，
在各自的隔离家目录里跑（遵守 PULSELOOP_*_HOME），不读凭据文件。全部用假可执行文件，不做真实调用
（真实核对 opencode auth list --standalone 与 command-code status --no-auto-update 的输出形状见 tests/AGENTS.md）。"""
import asyncio
import json
import os
import stat
import sys

import pytest

from pulseloop.runtime.backends.commandcode import CommandCodeBackend
from pulseloop.runtime.backends.opencode import OpencodeBackend

pytestmark = pytest.mark.integration

# 假可执行文件：把 argv、HOME、相关环境变量写进 calls.jsonl，stdout/stderr/退出码取自 behavior.json。
# 子进程环境是 baseline_env 加后端放行的变量（宿主变量不进），所以路径在脚本里写死，不走环境变量。
FAKE = """#!{python}
import json, os, sys
with open({log!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "home": os.environ.get("HOME"),
                        "env": {{k: v for k, v in os.environ.items() if k.startswith(("OPENCODE_", "XDG_", "COMMAND", "DO_NOT", "OTEL", "DEEPSEEK"))}}}}) + "\\n")
behavior = json.load(open({behavior!r}))
sys.stdout.write(behavior["stdout"])
sys.stderr.write(behavior["stderr"])
sys.exit(behavior["code"])
"""
BEHAVIOR = None
OPENCODE_TABLE = ("OpenCode Go                    API key                     stored\n"
                  "DeepSeek                       API key                     stored\n"
                  "OpenCode Console               Default                     stored\n")


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """装一个假 opencode 与假 command-code，返回读调用记录的函数；输出由 output() 改写 behavior.json。"""
    log, behavior = tmp_path / "calls.jsonl", tmp_path / "behavior.json"
    log.write_text("")
    behavior.write_text(json.dumps({"stdout": "", "stderr": "", "code": 0}))
    for name, variable in (("opencode", "PULSELOOP_OPENCODE"), ("command-code", "PULSELOOP_COMMANDCODE")):
        path = tmp_path / f"fake-{name}"
        path.write_text(FAKE.format(python=sys.executable, log=str(log), behavior=str(behavior)))
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv(variable, str(path))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "oc-home"))
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(tmp_path / "cc-home"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    global BEHAVIOR
    BEHAVIOR = behavior

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()]
    return calls


def output(monkeypatch, stdout="", code=0, stderr=""):
    BEHAVIOR.write_text(json.dumps({"stdout": stdout, "stderr": stderr, "code": code}))


def status(backend, models=None, env=None):
    return asyncio.run(backend.auth_status({"HOME": os.environ.get("HOME", "/nonexistent"), **(env or {})}, models))


def shape(result):
    assert set(result) == {"ok", "account", "message"} and isinstance(result["ok"], bool) and isinstance(result["message"], str)
    assert result["account"] is None or isinstance(result["account"], str)
    return result


# ---------------------------------------------------------------- opencode

def test_opencode_runs_only_auth_list_in_the_isolated_home(fake, monkeypatch, tmp_path):
    output(monkeypatch, OPENCODE_TABLE)
    result = shape(status(OpencodeBackend(), ["opencode-go/*"], {"OPENCODE_CONFIG": "/user", "XDG_DATA_HOME": "/user"}))
    assert result["ok"] is True and result["account"] is None and "OpenCode Go" in result["message"]
    [call] = fake()                       # 只调了一次，且是登录子命令：不是 run，不调模型
    assert call["argv"] == ["auth", "list", "--standalone"]
    assert call["home"] == str(tmp_path / "oc-home")
    assert call["env"] == {"OPENCODE_DISABLE_AUTOUPDATE": "1"}      # 宿主的 OPENCODE_*/XDG_* 被摘掉
    assert (tmp_path / "oc-home").is_dir()


@pytest.mark.parametrize("models,ok,needle", [
    (["opencode/*-free"], True, "不需要登录"),                  # Zen 免费：不登录也能跑
    (["opencode-go/*"], False, "未登录 OpenCode Go"),
    (["opencode/*"], False, "未登录 OpenCode Console"),          # 付费 Zen 要 Console 凭据
    (["opencode/*-free", "opencode-go/*"], False, "OpenCode Go"),
    (None, False, "没有任何登录凭据"),
])
def test_opencode_empty_credentials_only_block_models_that_need_them(fake, monkeypatch, models, ok, needle):
    output(monkeypatch, "")
    result = shape(status(OpencodeBackend(), models))
    assert result["ok"] is ok and needle in result["message"]
    if not ok:
        assert "opencode auth login --standalone" in result["message"] and "oc-home" in result["message"]


@pytest.mark.parametrize("models,ok", [(["opencode-go/*"], True), (["opencode/*"], True), (["opencode/*-free"], True), (None, True)])
def test_opencode_with_credentials(fake, monkeypatch, models, ok):
    output(monkeypatch, OPENCODE_TABLE)
    assert shape(status(OpencodeBackend(), models))["ok"] is ok


def test_opencode_without_models_only_counts_credentials(fake, monkeypatch):
    """没给 models 时不回显 provider 名原文，只说有几份凭据。"""
    output(monkeypatch, OPENCODE_TABLE)
    result = shape(status(OpencodeBackend()))
    assert result == {"ok": True, "account": None, "message": "已有 3 份凭据"}
    assert not any(name in json.dumps(result, ensure_ascii=False) for name in ("OpenCode", "DeepSeek"))


def test_opencode_deepseek_needs_the_env_key_not_the_auth_list(fake, monkeypatch):
    output(monkeypatch, "")
    assert shape(status(OpencodeBackend(), ["deepseek/*"]))["ok"] is False
    result = shape(status(OpencodeBackend(), ["deepseek/*"], {"DEEPSEEK_API_KEY": "sk-secret-value-123456"}))
    assert result["ok"] is True and "sk-secret" not in json.dumps(result)


def test_opencode_unknown_provider_is_not_blocked_but_says_so(fake, monkeypatch):
    output(monkeypatch, "")
    result = shape(status(OpencodeBackend(), ["mystery/*"]))
    assert result["ok"] is True and "mystery" in result["message"] and "判断不了" in result["message"]


def test_opencode_ansi_codes_are_stripped_and_output_is_never_echoed(fake, monkeypatch):
    output(monkeypatch, "\x1b[1mOpenCode Go\x1b[0m                    API key                     stored\n"
                        "Environment  sk-this-must-not-appear-anywhere\n")
    result = shape(status(OpencodeBackend(), ["opencode-go/*"]))
    assert result["ok"] is True and "sk-this" not in json.dumps(result)


def test_opencode_command_failure_and_missing_binary_are_results_not_exceptions(fake, monkeypatch, tmp_path):
    output(monkeypatch, OPENCODE_TABLE, code=3)
    result = shape(status(OpencodeBackend(), ["opencode-go/*"]))
    assert result["ok"] is False and "退出码 3" in result["message"]
    monkeypatch.setenv("PULSELOOP_OPENCODE", str(tmp_path / "does-not-exist"))
    result = shape(status(OpencodeBackend(), ["opencode-go/*"]))
    assert result["ok"] is False and "PULSELOOP_OPENCODE" in result["message"]


# ---------------------------------------------------------------- commandcode

def test_commandcode_runs_only_status_in_the_isolated_home_and_returns_the_user_name(fake, monkeypatch, tmp_path):
    output(monkeypatch, "✔ Authenticated as alice\n  Provider: Command Code\n", stderr="- Checking authentication status...\n")
    result = shape(status(CommandCodeBackend(), ["deepseek/*"], {"COMMANDCODE_X": "1", "COMMAND_CODE_API_KEY": "cmd-key-0123456789"}))
    assert result == {"ok": True, "account": "alice", "message": "已登录"}
    [call] = fake()
    assert call["argv"] == ["status", "--no-auto-update"]
    assert call["home"] == str(tmp_path / "cc-home")
    assert "COMMANDCODE_X" not in call["env"] and call["env"]["DO_NOT_TRACK"] == "1"
    assert call["env"]["COMMAND_CODE_API_KEY"] == "cmd-key-0123456789"     # 凭据通道照旧放行给子命令
    assert "cmd-key" not in json.dumps(result)


@pytest.mark.parametrize("stdout,code", [("Not authenticated. Run `command-code login`\n", 1), ("", 0), ("Authenticated as alice\n", 2)])
def test_commandcode_anything_but_authenticated_with_exit_zero_is_logged_out(fake, monkeypatch, stdout, code):
    output(monkeypatch, stdout, code=code)
    result = shape(status(CommandCodeBackend()))
    assert result["ok"] is False and result["account"] is None
    assert "command-code login" in result["message"] and "cc-home" in result["message"]
    assert "Not authenticated" not in result["message"]          # 不转述 CLI 原文


def test_commandcode_ansi_stripped_and_missing_binary(fake, monkeypatch, tmp_path):
    output(monkeypatch, "\x1b[32m✔\x1b[0m Authenticated as \x1b[1mbob\x1b[0m\n")
    assert shape(status(CommandCodeBackend()))["account"] == "bob"
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", str(tmp_path / "nope"))
    result = shape(status(CommandCodeBackend()))
    assert result["ok"] is False and "PULSELOOP_COMMANDCODE" in result["message"]


def test_backends_without_a_login_check_do_not_pretend():
    from pulseloop.runtime.backends.claude import ClaudeBackend
    from pulseloop.runtime.backends.codex import CodexBackend
    from pulseloop.runtime.backends.dsh import DshBackend
    from pulseloop.runtime.backends.kimi import KimiBackend
    assert not any(hasattr(b, "auth_status") for b in (ClaudeBackend, CodexBackend, DshBackend, KimiBackend))

"""子进程基线环境与 CLI 后端的创建层隔离：身份变量放行、其它宿主变量不漏、MCP 一个都不加载。"""
import asyncio
import json
import os
from dataclasses import replace

import pytest

from pulseloop.kernel.events import digest
from pulseloop.runtime.backends.claude import ClaudeBackend
from pulseloop.runtime.backends.codex import CodexBackend
from pulseloop.runtime.supervisor import baseline_env, run_process
from pulseloop.runtime.support import redact

HOST = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TMPDIR": "/tmp", "HOME": "/Users/someone-long",
        "USER": "someone-long", "LOGNAME": "someone-long", "SHELL": "/bin/zsh",
        "DEEPSEEK_API_KEY": "sk-host-secret-value", "SSH_AUTH_SOCK": "/private/tmp/agent.sock"}


def test_baseline_env_passes_identity_only(monkeypatch):
    for name, value in HOST.items():
        monkeypatch.setenv(name, value)
    env = baseline_env()
    assert env == {name: HOST[name] for name in ("PATH", "LANG", "TMPDIR", "HOME", "USER", "LOGNAME")}


def test_baseline_env_identity_absent_not_invented(monkeypatch):
    for name in ("HOME", "USER", "LOGNAME"):
        monkeypatch.delenv(name, raising=False)
    env = baseline_env({})
    assert set(env) == {"PATH", "LANG", "TMPDIR"}


def test_baseline_env_source_wins_over_host(monkeypatch):
    monkeypatch.setenv("HOME", "/host/home")
    assert baseline_env({"HOME": "/ctx/home"})["HOME"] == "/ctx/home"


def test_node_environment_identity_without_allowlist(context):
    ctx = replace(context("agent", {"task": "t"}), env_allow=[])
    ctx.env = dict(HOST)
    env = ctx.environment
    assert env["HOME"] == HOST["HOME"] and env["USER"] == HOST["USER"] and env["LOGNAME"] == HOST["LOGNAME"]
    assert not {"SHELL", "DEEPSEEK_API_KEY", "SSH_AUTH_SOCK"} & set(env)


def test_node_environment_allowlist_still_gates_secrets(context):
    ctx = replace(context("agent", {"task": "t"}), env_allow=["DEEPSEEK_API_KEY"])
    ctx.env = dict(HOST)
    env = ctx.environment
    assert env["DEEPSEEK_API_KEY"] == HOST["DEEPSEEK_API_KEY"]
    assert "SHELL" not in env and "SSH_AUTH_SOCK" not in env


def test_redact_keeps_identity_paths():
    # HOME 进了 environment 不能把提示和产物里的家目录路径变成摘要；放行的秘密照旧脱敏。
    text = f"{HOST['HOME']}/repo/README.md by {HOST['USER']} key {HOST['DEEPSEEK_API_KEY']}"
    out = redact(text, {k: HOST[k] for k in ("HOME", "USER", "LOGNAME", "DEEPSEEK_API_KEY")})
    assert out == f"{HOST['HOME']}/repo/README.md by {HOST['USER']} key {digest(HOST['DEEPSEEK_API_KEY'])}"


def test_child_process_sees_identity_not_other_host_vars(monkeypatch):
    for name, value in HOST.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("PATH", os.defpath)
    code = 'import os,json; print(json.dumps(dict(os.environ)))'
    import sys
    result = asyncio.run(run_process([sys.executable, "-c", code], env={}))
    seen = json.loads(result.stdout)
    for name in ("HOME", "USER", "LOGNAME"):
        assert seen[name] == HOST[name]
    assert not {"SHELL", "DEEPSEEK_API_KEY", "SSH_AUTH_SOCK"} & set(seen)


@pytest.fixture
def fakes(monkeypatch):
    root = os.path.dirname(__file__)
    monkeypatch.setenv("PULSELOOP_CODEX", os.path.join(root, "fake_codex.py"))
    monkeypatch.setenv("PULSELOOP_CLAUDE", os.path.join(root, "fake_claude.py"))


@pytest.mark.parametrize("cls", [ClaudeBackend, CodexBackend])
@pytest.mark.parametrize("session_id", [None, "resume"])
def test_backends_isolated_from_user_mcp(fakes, tmp_path, cls, session_id):
    # 假可执行在每次调用里断言隔离参数（claude：--strict-mcp-config + 空 --mcp-config + --disable-slash-commands；
    # codex：--ignore-user-config + --disable plugins/apps），新会话与续接都要带。
    session = {ClaudeBackend: "old-claude-session", CodexBackend: "old-codex-session"}[cls] if session_id else None
    result = asyncio.run(cls().run("resume" if session else "write", tmp_path, {}, session_id=session))
    assert result.exit_code == 0

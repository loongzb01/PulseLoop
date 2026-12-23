"""long-runs（runtime）：claude agent 预先放行 Bash；judge 只读不变；联网工具从不放行。

时限默认值见 test_runtime_fix.py::test_default_timeouts；设计稿时限进节点的路径见 tests/authoring/test_compile_long_runs.py。
"""
import asyncio
import sys

import pytest

from pulseloop.runtime.backends.claude import ClaudeBackend
from pulseloop.runtime.nodes import base
from pulseloop.runtime.nodes.base import run
from tests.runtime.test_runtime_fix import CLAUDE_OK, capture, fakes  # noqa: F401（fixture）


def options(argv, name):
    return argv[argv.index(name) + 1].split(",") if name in argv else []


@pytest.mark.parametrize("network", [True, False])
def test_claude_agent_allows_only_bash(monkeypatch, tmp_path, network):
    seen = capture(monkeypatch, "claude", CLAUDE_OK)
    asyncio.run(ClaudeBackend().run("跑测试", tmp_path, {}, network=network))
    argv = seen["argv"]
    assert options(argv, "--allowedTools") == ["Bash"]
    assert "--tools" not in argv            # 不收窄工具集，只预先放行
    denied = options(argv, "--disallowedTools")
    assert "Bash" not in denied
    assert ({"WebFetch", "WebSearch"} <= set(denied)) == (not network)
    # 放行项在 -- 之前：可变参数选项不能吞掉任务
    assert argv.index("--allowedTools") < argv.index("--")


def test_claude_read_only_never_allows_bash(monkeypatch, tmp_path):
    seen = capture(monkeypatch, "claude", CLAUDE_OK)
    asyncio.run(ClaudeBackend().run("审阅", tmp_path, {}, read_only=True, network=False))
    argv = seen["argv"]
    assert "--allowedTools" not in argv
    assert options(argv, "--tools") == ["Read", "Glob", "Grep"]
    assert {"Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch"} <= set(options(argv, "--disallowedTools"))


@pytest.mark.parametrize("kind,params", [("agent", {"task": "write", "backend": "claude"}),
                                         ("judge", {"prompt": "审阅", "backend": "claude"})])
def test_fake_claude_checks_allowed_tools_through_node(context, fakes, kind, params):
    # 假 claude 对每次调用断言：只读不放行、非只读只放行 Bash；参数不对以断言失败退出
    result, _ = asyncio.run(run(context(kind, params)))
    assert result["status"] == "ok", result.get("error")


# ---- idle 默认只给看输出的模型子进程 ----

def test_quiet_check_with_one_hour_timeout_is_not_idle_killed_after_twenty_minutes(context, monkeypatch):
    """check 总时限 1h、没写 idle：交给子进程的 idle 等于 3600 秒，20 分钟（1200 秒）不出字不会被当卡死。"""
    seen = {}

    async def fake(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, **_):
        seen.update(timeout=timeout, idle_timeout=idle_timeout)
        from pulseloop.runtime.supervisor import ProcResult
        return ProcResult(0, "", "", False, False, 0.1)
    monkeypatch.setattr("pulseloop.runtime.providers.tests.run_process", fake)
    ctx = context("check", {"provider": "tests", "args": {"command": "cargo test"}}, timeout_seconds=3600)
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "ok" and result["output"]["status"] == "pass"
    assert seen == {"timeout": 3600, "idle_timeout": 3600} and seen["idle_timeout"] > 20 * 60
    # 设计稿写了 idle 才收紧
    assert context("check", {"provider": "tests"}, timeout_seconds=3600, idle_timeout_seconds=600).idle_timeout == 600


@pytest.mark.parametrize("kind,params", [
    ("check", {"provider": "tests", "args": {"argv": [sys.executable, "-c", "import time; time.sleep(1.5)"]}}),
    ("program", {"argv": [sys.executable, "-c", "import json, time; time.sleep(1.5); print(json.dumps({}))"]}),
])
def test_silent_check_and_program_outlive_the_agent_idle(context, monkeypatch, kind, params):
    """缩小比例真跑：agent 的 idle 压到 0.5 秒，安静 1.5 秒的 check/program 仍跑完，不按卡死杀。"""
    monkeypatch.setattr(base, "DEFAULT_IDLE", 0.5)
    ctx = context(kind, params, timeout_seconds=10)
    assert context("agent", {"task": "x"}, timeout_seconds=10).idle_timeout == 0.5
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "ok", result.get("error")

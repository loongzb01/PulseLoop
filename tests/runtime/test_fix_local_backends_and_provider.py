"""离线回归单测：本地后端（opencode/codex/commandcode/claude/base）、节点取消收尾与 TestsProvider 失败归因修复。"""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys

import pytest

from pulseloop.runtime import workspace as ws_module
from pulseloop.runtime.backends import base as backend_base
from pulseloop.runtime.backends import claude as claude_module
from pulseloop.runtime.backends import codex as codex_module
from pulseloop.runtime.backends import commandcode as cc_module
from pulseloop.runtime.backends import opencode as opencode_module
from pulseloop.runtime.nodes import base as node_base
from pulseloop.runtime.providers import tests as tests_provider
from pulseloop.runtime.supervisor import ProcResult
from pulseloop.runtime.support import RuntimeFailure


# ---------------------------------------------------------------------------
# 1. providers/tests.py 跨模块失败归因与解析修复
# ---------------------------------------------------------------------------


def _run_py_fail(stderr_text: str) -> list[str]:
    return [sys.executable, "-c", f"import sys; sys.stderr.write({stderr_text!r}); sys.exit(1)"]


def test_p1_2_same_module_test_under_source_only_write_paths_stays_in_scope(context, repo):
    """write_paths 仅含源码目录且改动了该源码目录，本模块测试失败不得误熔断。"""
    src_file = repo / "src/pulseloop/runtime/foo.py"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    src_file.write_text("# src\n", encoding="utf-8")
    own_test = repo / "tests/runtime/test_foo.py"
    own_test.parent.mkdir(parents=True, exist_ok=True)
    own_test.write_text("# test\n", encoding="utf-8")
    other_test = repo / "tests/kernel/test_bar.py"
    other_test.parent.mkdir(parents=True, exist_ok=True)
    other_test.write_text("# other\n", encoding="utf-8")

    # 同模块测试失败 -> in_scope & stop_retry=False
    ctx_own = context(
        "check",
        {"provider": "tests", "args": {"argv": _run_py_fail("FAILED tests/runtime/test_foo.py::test_case\n")}},
        inputs={"implement": {"changed_files": ["src/pulseloop/runtime/foo.py"]}},
    )
    ctx_own = replace(
        ctx_own,
        loop={"boundary": {"write_paths": ["src/pulseloop/runtime"]}, "nodes": {"implement": {"kind": "agent", "params": {}}}},
    )
    res_own, _ = asyncio.run(node_base.run(ctx_own))
    assert res_own["status"] == "ok"
    assert res_own["output"]["findings"][0]["code"] == "TEST_FAILED"
    attr_own = res_own["output"]["data"]["attribution"]
    assert attr_own["scope"] == "in_scope"
    assert attr_own["outside_write_paths"] is False
    assert attr_own["stop_retry"] is False

    # 跨模块测试失败 -> out_of_scope & stop_retry=True
    ctx_other = context(
        "check",
        {"provider": "tests", "args": {"argv": _run_py_fail("FAILED tests/kernel/test_bar.py::test_other\n")}},
        inputs={"implement": {"changed_files": ["src/pulseloop/runtime/foo.py"]}},
    )
    ctx_other = replace(
        ctx_other,
        loop={"boundary": {"write_paths": ["src/pulseloop/runtime"]}, "nodes": {"implement": {"kind": "agent", "params": {}}}},
    )
    res_other, _ = asyncio.run(node_base.run(ctx_other))
    assert res_other["output"]["findings"][0]["code"] == "TEST_FAILED_OUT_OF_SCOPE"
    attr_other = res_other["output"]["data"]["attribution"]
    assert attr_other["scope"] == "out_of_scope"
    assert attr_other["outside_write_paths"] is True
    assert attr_other["stop_retry"] is True


def test_p1_2_parent_source_write_path_matches_changed_module_test(context, repo):
    """write_paths 为父源码目录（src/pulseloop）且改了 runtime 模块时，tests/runtime 仍判 in_scope。"""
    (repo / "src/pulseloop/runtime").mkdir(parents=True, exist_ok=True)
    (repo / "tests/runtime").mkdir(parents=True, exist_ok=True)
    (repo / "tests/runtime/test_x.py").write_text("# test\n", encoding="utf-8")

    ctx = context(
        "check",
        {"provider": "tests", "args": {"argv": _run_py_fail("FAILED tests/runtime/test_x.py::test_x\n")}},
        inputs={"implement": {"changed_files": ["src/pulseloop/runtime/mod.py"]}},
    )
    ctx = replace(
        ctx,
        loop={"boundary": {"write_paths": ["src/pulseloop"]}, "nodes": {}},
    )
    res, _ = asyncio.run(node_base.run(ctx))
    attr = res["output"]["data"]["attribution"]
    assert attr["scope"] == "in_scope"
    assert attr["stop_retry"] is False


def test_consecutive_pytest_and_js_failure_lines_not_dropped(tmp_path):
    """连续相邻两行 FAILED / FAIL 均被采集，不因消费首尾换行漏掉第二行。"""
    pytest_out = (
        "FAILED tests/runtime/test_a.py::test_one\n"
        "FAILED tests/runtime/test_b.py::test_two\n"
        "ERROR tests/runtime/test_c.py::test_three\n"
    )
    files, tests, _, _ = tests_provider._extract_failure_details(pytest_out, tmp_path)
    assert files == ["tests/runtime/test_a.py", "tests/runtime/test_b.py", "tests/runtime/test_c.py"]
    assert tests == ["test_one", "test_two", "test_three"]

    js_out = "FAIL src/a.test.ts\nFAIL src/b.test.tsx\n"
    js_files, _, _, _ = tests_provider._extract_failure_details(js_out, tmp_path)
    assert js_files == ["src/a.test.ts", "src/b.test.tsx"]


def test_path_normalization_rejects_escape_keeps_dotdirs_and_uses_cwd(context, repo):
    """拒绝 ../ 越界仓外，保留 .agent/ 等点目录，相对 cwd 解析再转为工作区相对路径。"""
    dot_test = repo / ".agent/test_check.py"
    dot_test.parent.mkdir(parents=True, exist_ok=True)
    dot_test.write_text("# dot\n", encoding="utf-8")

    sub_test = repo / "packages/app/tests/test_sub.py"
    sub_test.parent.mkdir(parents=True, exist_ok=True)
    sub_test.write_text("# sub\n", encoding="utf-8")

    sib_test = repo / "packages/shared/test_shared.py"
    sib_test.parent.mkdir(parents=True, exist_ok=True)
    sib_test.write_text("# shared\n", encoding="utf-8")

    outside = repo.parent / "outside_escape.py"
    outside.write_text("# outside\n", encoding="utf-8")

    assert tests_provider._normalize_repo_path("../outside_escape.py", repo) is None
    assert tests_provider._normalize_repo_path("tests/../../outside_escape.py", repo) is None
    assert tests_provider._normalize_repo_path(str(outside), repo) is None
    assert tests_provider._normalize_repo_path(".agent/test_check.py", repo) == ".agent/test_check.py"
    assert tests_provider._normalize_repo_path("./.agent/test_check.py", repo) == ".agent/test_check.py"

    cwd = repo / "packages/app"
    assert tests_provider._normalize_repo_path("tests/test_sub.py", repo, cwd=cwd) == "packages/app/tests/test_sub.py"
    assert tests_provider._normalize_repo_path("../shared/test_shared.py", repo, cwd=cwd) == "packages/shared/test_shared.py"
    assert tests_provider._normalize_repo_path("../../../outside_escape.py", repo, cwd=cwd) is None

    # 通过 TestsProvider 实际按 cwd 执行
    ctx = context(
        "check",
        {
            "provider": "tests",
            "cwd": "packages/app",
            "args": {"argv": _run_py_fail("FAILED tests/test_sub.py::test_cwd\n")},
        },
    )
    res, _ = asyncio.run(node_base.run(ctx))
    assert res["output"]["findings"][0]["path"] == "packages/app/tests/test_sub.py"

    # write_paths 保留 .agent/ 前缀
    ctx_dot = replace(ctx, loop={"boundary": {"write_paths": [".agent/"]}, "nodes": {}})
    assert tests_provider._narrowed_write_paths(ctx_dot) == [".agent/"]


def test_per_file_line_numbers_do_not_bleed_across_files(context, repo):
    """按规范化文件路径分别记录行号，不得把 src/b.py:99 拼到 tests/test_a.py 上。"""
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "tests/test_a.py").write_text("# a\n", encoding="utf-8")
    (repo / "src/b.py").write_text("# b\n", encoding="utf-8")

    # tests/test_a.py 无行号，只有 src/b.py 有行号 99 -> finding.path=tests/test_a.py 不得带 line=99
    output_no_a_line = (
        "FAILED tests/test_a.py::test_x\n"
        '  File "src/b.py", line 99, in helper\n'
        "AssertionError: boom\n"
    )
    ctx = context("check", {"provider": "tests", "args": {"argv": _run_py_fail(output_no_a_line)}})
    res, _ = asyncio.run(node_base.run(ctx))
    finding = res["output"]["findings"][0]
    assert finding["path"] == "tests/test_a.py"
    assert "line" not in finding

    # 当 tests/test_a.py 自身有行号 42 时，应取 42 而非 99
    output_with_a_line = (
        "FAILED tests/test_a.py::test_x\n"
        '  File "src/b.py", line 99, in helper\n'
        '  File "tests/test_a.py", line 42, in test_x\n'
        "AssertionError: boom\n"
    )
    ctx2 = context("check", {"provider": "tests", "args": {"argv": _run_py_fail(output_with_a_line)}})
    res2, _ = asyncio.run(node_base.run(ctx2))
    finding2 = res2["output"]["findings"][0]
    assert finding2["path"] == "tests/test_a.py"
    assert finding2["line"] == 42


def test_explicit_empty_write_paths_vs_undeclared(context, repo):
    """显式 write_paths=[] 表示禁止写入（任何失败均为 out_of_scope + stop_retry），区别于未声明写范围。"""
    (repo / "tests/runtime").mkdir(parents=True, exist_ok=True)
    (repo / "tests/runtime/test_a.py").write_text("# a\n", encoding="utf-8")
    argv = _run_py_fail("FAILED tests/runtime/test_a.py::test_x\n")

    # 未声明 write_paths
    ctx_undeclared = replace(
        context("check", {"provider": "tests", "args": {"argv": argv}}),
        loop={"boundary": {}, "nodes": {}},
    )
    res_un, _ = asyncio.run(node_base.run(ctx_undeclared))
    attr_un = res_un["output"]["data"]["attribution"]
    assert attr_un["scope"] == "in_scope"
    assert attr_un["outside_write_paths"] is False
    assert attr_un["stop_retry"] is False

    # 显式 boundary.write_paths=[]
    ctx_empty = replace(
        context("check", {"provider": "tests", "args": {"argv": argv}}),
        loop={"boundary": {"write_paths": []}, "nodes": {}},
    )
    res_empty, _ = asyncio.run(node_base.run(ctx_empty))
    attr_empty = res_empty["output"]["data"]["attribution"]
    assert attr_empty["scope"] == "out_of_scope"
    assert attr_empty["outside_write_paths"] is True
    assert attr_empty["stop_retry"] is True

    # retry.from 节点显式 params.write_paths=[] 覆盖宽 boundary=["."]
    ctx_node_empty = replace(
        context("check", {"provider": "tests", "args": {"argv": argv}}),
        node_def={"kind": "check", "retry": {"from": "impl"}},
        loop={
            "boundary": {"write_paths": ["."]},
            "nodes": {"impl": {"kind": "agent", "params": {"write_paths": []}}},
        },
    )
    res_node_empty, _ = asyncio.run(node_base.run(ctx_node_empty))
    attr_node = res_node_empty["output"]["data"]["attribution"]
    assert attr_node["scope"] == "out_of_scope"
    assert attr_node["outside_write_paths"] is True
    assert attr_node["stop_retry"] is True


def test_signature_preserves_plain_hex_literals_and_normalizes_memory_addresses(tmp_path):
    """不抹平 0x01/0x02 普通字面值，同时归一化错误输出与测试名中的内存地址。"""
    out_hex_1 = "FAILED tests/runtime/test_a.py::test_hex\nAssertionError: 0x01 != 0x02\n"
    out_hex_2 = "FAILED tests/runtime/test_a.py::test_hex\nAssertionError: 0x03 != 0x04\n"
    _, _, _, sig_hex_1 = tests_provider._extract_failure_details(out_hex_1, tmp_path)
    _, _, _, sig_hex_2 = tests_provider._extract_failure_details(out_hex_2, tmp_path)
    assert sig_hex_1 != sig_hex_2

    out_param_1 = "FAILED tests/runtime/test_a.py::test_hex[0x01]\nAssertionError: mismatch\n"
    out_param_2 = "FAILED tests/runtime/test_a.py::test_hex[0x02]\nAssertionError: mismatch\n"
    _, _, _, sig_p1 = tests_provider._extract_failure_details(out_param_1, tmp_path)
    _, _, _, sig_p2 = tests_provider._extract_failure_details(out_param_2, tmp_path)
    assert sig_p1 != sig_p2

    out_addr_1 = (
        "FAILED tests/runtime/test_a.py::test_obj[<Obj object at 0x104a3b2c0>]\n"
        "AssertionError: <Obj object at 0x104a3b2c0> is not None\n"
    )
    out_addr_2 = (
        "FAILED tests/runtime/test_a.py::test_obj[<Obj object at 0x7f8a98765432>]\n"
        "AssertionError: <Obj object at 0x7f8a98765432> is not None\n"
    )
    _, _, _, sig_a1 = tests_provider._extract_failure_details(out_addr_1, tmp_path)
    _, _, _, sig_a2 = tests_provider._extract_failure_details(out_addr_2, tmp_path)
    assert sig_a1 == sig_a2


# ---------------------------------------------------------------------------
# 2. nodes/base.py 取消与收尾保护
# ---------------------------------------------------------------------------


def test_node_cancel_during_post_execute_tree_hash_flushes_artifacts(context, monkeypatch):
    """节点执行完成后的 tree_hash 阶段被取消，仍统一落盘内存产物再传播 CancelledError。"""
    original_tree_hash = ws_module.tree_hash
    calls = 0

    async def cancel_on_second_tree_hash(path):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError()
        return await original_tree_hash(path)

    monkeypatch.setattr(ws_module, "tree_hash", cancel_on_second_tree_hash)

    @node_base.node("program")
    async def dummy(ctx, attempt):
        attempt.line("stdout", "collected-stdout-secret-12345678")
        attempt.record("stderr", "collected-stderr")
        return {"ok": True}

    ctx = context("program", {"env": ["TOKEN"]})
    ctx.env = {"TOKEN": "secret-12345678"}

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(dummy(ctx))

    stdout_file = ctx.node_dir / "stdout"
    stderr_file = ctx.node_dir / "stderr"
    assert stdout_file.is_file() and stderr_file.is_file()
    stdout_text = stdout_file.read_text(encoding="utf-8")
    assert "collected-stdout-" in stdout_text
    assert "secret-12345678" not in stdout_text
    assert stderr_file.read_text(encoding="utf-8") == "collected-stderr"


def test_node_cancel_does_not_schedule_delivery_on_shutting_down_taskgroup(context):
    """回调异常取消节点时，取消分支仅撤销定时器、不调度新交付，不触发 TaskGroup is shutting down 双异常。"""
    gate = asyncio.Event()
    delivered = []

    @node_base.node("model")
    async def dummy(ctx, attempt):
        attempt.line("stdout", "pending-line-in-buffer")
        attempt.emit({"note": "trigger-failure"})
        await gate.wait()
        return {}

    async def bad_progress(payload):
        delivered.append(payload)
        if payload.get("note") == "trigger-failure":
            raise ValueError("progress callback boom")

    ctx = context("model", {})
    with pytest.raises(ExceptionGroup) as caught:
        asyncio.run(dummy(ctx, on_progress=bad_progress))

    excs = caught.value.exceptions
    assert len(excs) == 1
    assert isinstance(excs[0], ValueError) and "progress callback boom" in str(excs[0])
    assert not any(isinstance(e, RuntimeError) for e in excs)
    assert (ctx.node_dir / "stdout").read_text(encoding="utf-8") == "pending-line-in-buffer\n"


# ---------------------------------------------------------------------------
# 3. backends/opencode.py 修复
# ---------------------------------------------------------------------------


def _oc_capture(monkeypatch, tmp_path, lines, *, exit_code=0, killed=False, export=None):
    async def fake(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
        if argv[1:3] == ["session", "export"]:
            body = json.dumps(export) if export is not None else ""
            return ProcResult(0 if export is not None else 1, body, "", False, False, 0.1)
        for line in lines:
            await on_line("stdout", json.dumps(line))
        return ProcResult(exit_code, "", "", False, False, 0.1, killed=killed)

    monkeypatch.setattr(opencode_module, "run_process", fake)
    monkeypatch.setenv("PULSELOOP_OPENCODE", sys.executable)
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "oc-iso"))


def _oc_export():
    return {
        "info": {"id": "s-1"},
        "messages": [
            {"type": "user"},
            {
                "type": "assistant",
                "agent": "pulseloop-write",
                "model": {"providerID": "opencode", "id": "deepseek-v4.1-flash-free", "variant": "default"},
                "cost": 0,
                "tokens": {"input": 10, "output": 2, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            },
            {"type": "idle", "outcome": "succeeded"},
        ],
    }


@pytest.mark.parametrize("trailing", [[], [{"type": "text", "sessionID": "s-1", "part": {"text": "   "}}]])
def test_opencode_empty_final_step_does_not_fallback_to_previous_step(monkeypatch, tmp_path, trailing):
    """最后一步 step_start 后无有效正文时，严禁回退上一步旧正文，必须按 invalid_output 失败。"""
    lines = [
        {"type": "step_start", "sessionID": "s-1", "part": {}},
        {"type": "text", "sessionID": "s-1", "part": {"text": "old step answer"}},
        {"type": "step_start", "sessionID": "s-1", "part": {}},
        *trailing,
    ]
    _oc_capture(monkeypatch, tmp_path, lines, export=_oc_export())
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(opencode_module.OpencodeBackend().run("task", tmp_path, {}, model="opencode/deepseek-v4.1-flash-free"))
    assert caught.value.error["kind"] == "invalid_output"


def test_opencode_late_quota_not_overwritten_by_later_normal_error_even_across_empty_step(monkeypatch, tmp_path):
    """正文之后出现额度错误，后续新步骤未成功输出反而报普通错误时，不得被普通错误覆盖掉额度分类。"""
    lines = [
        {"type": "step_start", "sessionID": "s-1", "part": {}},
        {"type": "text", "sessionID": "s-1", "part": {"text": "partial"}},
        {"type": "error", "sessionID": "s-1", "error": {"type": "provider.quota", "message": "quota exceeded", "status": 429}},
        {"type": "step_start", "sessionID": "s-1", "part": {}},
        {"type": "error", "sessionID": "s-1", "error": {"type": "provider.transport", "message": "socket closed"}},
    ]
    _oc_capture(monkeypatch, tmp_path, lines, export=_oc_export())
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(opencode_module.OpencodeBackend().run("task", tmp_path, {}, model="opencode/deepseek-v4.1-flash-free"))
    assert caught.value.error["kind"] == "quota_exhausted"


def test_opencode_signal_termination_classified_as_killed_before_quota(monkeypatch, tmp_path):
    """进程被信号终止（exit_code < 0）时先走 killed，不误判为 quota_exhausted。"""
    lines = [
        {"type": "step_start", "sessionID": "s-1", "part": {}},
        {"type": "error", "sessionID": "s-1", "error": {"type": "provider.quota", "message": "quota exceeded", "status": 429}},
    ]
    _oc_capture(monkeypatch, tmp_path, lines, exit_code=-9, export=_oc_export())
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(opencode_module.OpencodeBackend().run("task", tmp_path, {}, model="opencode/deepseek-v4.1-flash-free"))
    assert caught.value.error["kind"] == "killed"


@pytest.mark.parametrize(("raw", "expected"), [(0.75, 1), (0.01, 1), (1.2, 2), (0, 0), (0.0, 0), (30, 30)])
def test_opencode_fractional_retry_after_ceiled(tmp_path, raw, expected):
    """显式小数等待秒数向上取整为正整数，不向下截断成 0。"""
    err = opencode_module._failure(
        [{"type": "provider.quota", "message": "limit", "retryAfter": raw}],
        "opencode/deepseek-v4.1-flash-free",
        tmp_path,
    ).error
    assert err["kind"] == "quota_exhausted"
    assert err["retry_after_seconds"] == expected


# ---------------------------------------------------------------------------
# 4. backends/codex.py & backends/base.py 修复
# ---------------------------------------------------------------------------


def _codex_capture(monkeypatch, lines, *, exit_code=0):
    async def fake(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
        for line in lines:
            await on_line("stdout", json.dumps(line))
        return ProcResult(exit_code, "", "", False, False, 0.1)

    monkeypatch.setattr(codex_module, "run_process", fake)
    monkeypatch.setenv("PULSELOOP_CODEX", sys.executable)


def test_codex_turn_started_resets_completion_and_summary(monkeypatch, tmp_path):
    """第二回合 turn.started 后未结束，不得复用第一回合的 saw_completed 与正文。"""
    lines = [
        {"type": "thread.started", "thread_id": "t-1"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "turn 1 text"}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}},
        {"type": "turn.started"},
    ]
    _codex_capture(monkeypatch, lines)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(codex_module.CodexBackend().run("task", tmp_path, {}))
    assert caught.value.error["kind"] == "invalid_output"
    assert "agent_message" in caught.value.error["message"]
    assert "turn.completed" in caught.value.error["message"]


def test_codex_multi_frame_usage_takes_latest_snapshot_without_double_count_or_overflow(monkeypatch, tmp_path):
    """多帧累计 turn.completed.usage 取最新合法快照，不逐帧相加，不因大数触发 OverflowError。"""
    lines = [
        {"type": "thread.started", "thread_id": "t-snap"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "step 1"}},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20, "cached_input_tokens": 30}},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "step 2"}},
        {"type": "turn.completed", "usage": {"input_tokens": 250, "output_tokens": 50, "cached_input_tokens": 80}},
    ]
    _codex_capture(monkeypatch, lines)
    result = asyncio.run(codex_module.CodexBackend().run("task", tmp_path, {}))
    assert result.summary == "step 2"
    assert result.usage["input_tokens"] == 250
    assert result.usage["output_tokens"] == 50
    assert result.usage["cache_read_tokens"] == 80
    assert result.usage["total_tokens"] == 300

    # 超大数多帧与总和溢出：不抛 OverflowError，并丢弃溢出的 total_tokens
    huge = 10**308
    lines_huge = [
        {"type": "thread.started", "thread_id": "t-huge"},
        {"type": "turn.started"},
        {"type": "turn.completed", "usage": {"input_tokens": huge, "output_tokens": 10}},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
        {"type": "turn.completed", "usage": {"input_tokens": huge, "output_tokens": huge}},
    ]
    _codex_capture(monkeypatch, lines_huge)
    seen = []
    res_huge = asyncio.run(codex_module.CodexBackend().run("task", tmp_path, {}, on_event=seen.append))
    assert res_huge.usage["input_tokens"] == huge
    assert res_huge.usage["output_tokens"] == huge
    assert "total_tokens" not in res_huge.usage
    assert any(e.get("type") == "warning" and "total_tokens" in e.get("message", "") for e in seen)

    assert backend_base.safe_sum(10**308, 10**308) is None
    assert backend_base.safe_sum(1e308, 1e308) is None
    assert backend_base.safe_sum(10, 20) == 30


def test_codex_ultrafast_in_turn_not_overwritten_by_later_fast(monkeypatch, tmp_path):
    """同一回合任一 thread_settings_applied 出现 ultrafast 即拒收，不被后续切回 fast 覆盖。"""
    codex_home = tmp_path / "codex-home"
    day = codex_home / "sessions/2026/12/18"
    day.mkdir(parents=True)
    records = [
        {"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}},
        {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": {"service_tier": "ultrafast"}}},
        {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": {"service_tier": "fast"}}},
    ]
    (day / "rollout-2026-12-18T00-00-00-t-uf.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records),
        encoding="utf-8",
    )
    lines = [
        {"type": "thread.started", "thread_id": "t-uf"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}},
    ]
    _codex_capture(monkeypatch, lines)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(codex_module.CodexBackend().run("task", tmp_path, {"CODEX_HOME": str(codex_home)}))
    assert caught.value.error["kind"] == "backend_error"
    assert "ultrafast" in caught.value.error["message"]


def test_codex_resumed_partial_rollout_preserves_prior_valid_fields_and_avoids_incomplete_total(monkeypatch, tmp_path):
    """续接 rollout 若部分字段缺失/非法，不覆盖原先有效的对应字段，也不写出不完整 total_tokens。"""
    codex_home = tmp_path / "codex-home"
    day = codex_home / "sessions/2026/12/18"
    day.mkdir(parents=True)
    records = [
        {"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    # input_tokens 正常扣出 100；output_tokens 缺失/非法
                    "total_token_usage": {"input_tokens": 200, "output_tokens": "bad"},
                    "last_token_usage": {"input_tokens": 100, "output_tokens": 20},
                },
            },
        },
    ]
    (day / "rollout-2026-12-18T00-00-00-t-fork.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records),
        encoding="utf-8",
    )
    lines = [
        {"type": "thread.started", "thread_id": "t-fork"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
        {"type": "turn.completed", "usage": {"input_tokens": 200, "output_tokens": 40, "cached_input_tokens": 80}},
    ]
    _codex_capture(monkeypatch, lines)
    result = asyncio.run(
        codex_module.CodexBackend().run("task", tmp_path, {"CODEX_HOME": str(codex_home)}, session_id="t-parent")
    )
    assert result.usage["input_tokens"] == 100
    assert result.usage["output_tokens"] == 40
    assert result.usage["cache_read_tokens"] == 80
    assert "total_tokens" not in result.usage


# ---------------------------------------------------------------------------
# 5. backends/commandcode.py 修复
# ---------------------------------------------------------------------------


def _prep_cc_home(tmp_path, config=None):
    home = tmp_path / "cc-home"
    (home / ".commandcode").mkdir(parents=True, exist_ok=True)
    (home / ".commandcode/auth.json").write_text("{}", encoding="utf-8")
    if config is not None:
        (home / ".commandcode/config.json").write_text(json.dumps(config), encoding="utf-8")
    return home


def test_commandcode_seed_config_write_failure_rolls_back_holder(tmp_path, monkeypatch):
    """_seed_config 写 config.json 失败时，回滚已登记的 holder（并保留已有兄弟 holder）。"""
    home = _prep_cc_home(tmp_path, {"tasteLearning": False, "telemetry": False, "reasoningEffort": {"m": "low"}})
    sibling = cc_module._seed_config(home, "m", "high")
    before = cc_module._read_holders(home)

    real_write = cc_module._write_if_changed
    config_path = home / ".commandcode/config.json"

    def fail_config(path, text):
        if Path(path) == config_path:
            raise OSError("disk full")
        return real_write(path, text)

    monkeypatch.setattr(cc_module, "_write_if_changed", fail_config)
    with pytest.raises(OSError, match="disk full"):
        cc_module._seed_config(home, "m", "max")

    # 失败调用的 holder 已回滚，兄弟 holder 与 current 保持原样
    assert cc_module._read_holders(home) == before
    assert [h["nonce"] for h in cc_module._read_holders(home)["m"]["holders"]] == [sibling[0]]


@pytest.mark.parametrize("mode", ["timeout", "oserror", "cancel"])
def test_commandcode_finally_lock_failure_or_unlink_error_unregisters_holder(tmp_path, monkeypatch, mode):
    """恢复期等锁超时/文件操作失败/再次取消以及 ready.unlink OSError 时，隔离异常并注销 holder。"""
    home = _prep_cc_home(tmp_path, {"reasoningEffort": {"deepseek/deepseek-v4.1-flash": "low"}})
    model = "deepseek/deepseek-v4.1-flash"
    ws = tmp_path / "ws"
    ws.mkdir()

    ok_lines = [
        {"type": "event", "event": {"type": "run_start", "sessionId": "sess-1"}},
        {"type": "event", "event": {"type": "model_request_end", "model": model, "effort": "high",
                                    "usage": {"inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 40, "cacheWriteTokens": 0}}},
        {"type": "result", "subtype": "success", "sessionId": "sess-1", "finalText": "done",
         "usage": {"inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 40, "cacheWriteTokens": 0}},
    ]

    async def fake_run(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
        if argv[1:2] == ["--version"]:
            return ProcResult(0, "1.84.0\n", "", False, False, 0.1)
        Path(env["PULSELOOP_READY"]).write_text("ready", encoding="utf-8")
        for item in ok_lines:
            await on_line("stdout", json.dumps(item))
        return ProcResult(0, "", "", False, False, 0.1)

    real_lock = cc_module._lock
    lock_calls = 0

    async def flaky_lock(path, *, directory=False):
        nonlocal lock_calls
        lock_calls += 1
        if lock_calls == 2:
            if mode == "timeout":
                raise RuntimeFailure("backend_error", "lock timeout")
            if mode == "oserror":
                raise OSError("lock io error")
            raise asyncio.CancelledError()
        return await real_lock(path, directory=directory)

    real_unlink = Path.unlink

    def fail_ready_unlink(self, *args, **kwargs):
        if self.name.startswith("ready-"):
            raise OSError("unlink denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(cc_module, "run_process", fake_run)
    monkeypatch.setattr(cc_module, "_lock", flaky_lock)
    monkeypatch.setattr(Path, "unlink", fail_ready_unlink)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", sys.executable)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(home))

    if mode == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(cc_module.CommandCodeBackend().run("task", ws, {}, model=model, effort="high"))
    else:
        res = asyncio.run(cc_module.CommandCodeBackend().run("task", ws, {}, model=model, effort="high"))
        assert res.summary == "done"

    holders = cc_module._read_holders(home)
    assert holders.get(model, {}).get("holders", []) == []


def test_commandcode_model_request_end_reports_incremental_usage_before_failure(context, tmp_path, monkeypatch):
    """在 model_request_end 即按规范键名转换并累计上报用量，即使后续超时/失败仍保留已上报用量。"""
    home = _prep_cc_home(tmp_path)
    model = "deepseek/deepseek-v4.1-flash"

    stream = [
        {"type": "event", "event": {"type": "run_start", "sessionId": "sess-u"}},
        {"type": "event", "event": {"type": "model_request_end", "model": model, "effort": "low",
                                    "usage": {"inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 40, "cacheWriteTokens": 5}}},
        {"type": "event", "event": {"type": "model_request_end", "model": model, "effort": "low",
                                    "usage": {"inputTokens": 200, "outputTokens": 20, "cacheReadTokens": 150, "cacheWriteTokens": 0}}},
    ]

    async def fake_timeout(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
        if argv[1:2] == ["--version"]:
            return ProcResult(0, "1.84.0\n", "", False, False, 0.1)
        Path(env["PULSELOOP_READY"]).write_text("ready", encoding="utf-8")
        for item in stream:
            await on_line("stdout", json.dumps(item))
        return ProcResult(1, "", "boom after 2 turns", True, False, 0.2)

    monkeypatch.setattr(cc_module, "run_process", fake_timeout)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", sys.executable)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(home))

    ctx = context("agent", {"backend": "commandcode", "model": model, "task": "write"})
    result, progress = asyncio.run(node_base.run(ctx))
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "timeout"
    # 累计两次 model_request_end：input=(100-45)+(200-150)=105, output=30, cache_read=190, cache_write=5, total=330
    assert result["usage"]["input_tokens"] == 105
    assert result["usage"]["output_tokens"] == 30
    assert result["usage"]["cache_read_tokens"] == 190
    assert result["usage"]["cache_write_tokens"] == 5
    assert result["usage"]["total_tokens"] == 330
    usage_events = [p["usage"] for p in progress if "usage" in p]
    assert len(usage_events) == 2
    assert usage_events[0] == {
        "input_tokens": 55,
        "output_tokens": 10,
        "cache_read_tokens": 40,
        "cache_write_tokens": 5,
        "total_tokens": 110,
    }
    assert usage_events[1] == {
        "input_tokens": 105,
        "output_tokens": 30,
        "cache_read_tokens": 190,
        "cache_write_tokens": 5,
        "total_tokens": 330,
    }
    # 不应出现因 camelCase 键触发的 "usage 不合规" 提示
    assert not any("usage 不合规" in p.get("note", "") for p in progress)


# ---------------------------------------------------------------------------
# 6. backends/claude.py 修复
# ---------------------------------------------------------------------------


def test_claude_same_session_resume_reads_old_cost_before_updating(monkeypatch, tmp_path):
    """同会话续接（returned_session == session_id）时先读旧基准再写入新累计，不误算 cost=0.0。"""
    claude_module._session_cost.clear()

    def set_stream(session_id, total_cost):
        lines = [
            {"type": "system", "subtype": "init", "session_id": session_id, "model": "claude-test"},
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": session_id,
                "result": "ok",
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "total_cost_usd": total_cost,
            },
        ]

        async def fake(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
            for item in lines:
                await on_line("stdout", json.dumps(item))
            return ProcResult(0, "", "", False, False, 0.1)

        monkeypatch.setattr(claude_module, "run_process", fake)
        monkeypatch.setenv("PULSELOOP_CLAUDE", sys.executable)

    # 第 1 次建立基准 0.03
    set_stream("s-same", 0.03)
    r1 = asyncio.run(claude_module.ClaudeBackend().run("turn 1", tmp_path, {}))
    assert r1.usage["cost"] == pytest.approx(0.03)

    # 第 2 次同会话续接（session_id 未变），累计 0.05 -> 增量应为 0.02，而非 0.0
    events2 = []
    set_stream("s-same", 0.05)
    r2 = asyncio.run(claude_module.ClaudeBackend().run("turn 2", tmp_path, {}, session_id="s-same", on_event=events2.append))
    assert r2.usage["cost"] == pytest.approx(0.02)
    assert not any(e.get("type") == "warning" for e in events2)

    # 第 3 次继续同会话续接，累计 0.09 -> 增量应为 0.04
    set_stream("s-same", 0.09)
    r3 = asyncio.run(claude_module.ClaudeBackend().run("turn 3", tmp_path, {}, session_id="s-same"))
    assert r3.usage["cost"] == pytest.approx(0.04)

    # 无上游记录的同会话续接：应警告并按累计值记，而非 0.0
    claude_module._session_cost.clear()
    events_missing = []
    set_stream("s-fresh", 0.07)
    r4 = asyncio.run(
        claude_module.ClaudeBackend().run("turn x", tmp_path, {}, session_id="s-fresh", on_event=events_missing.append)
    )
    assert r4.usage["cost"] == pytest.approx(0.07)
    assert any(e.get("type") == "warning" and "含上游累计" in e.get("message", "") for e in events_missing)

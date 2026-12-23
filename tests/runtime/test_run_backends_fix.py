"""run-backends 批回归（B2-B9 与两条疑点）：locale 回收、usage 宽松解析、argv -- 分隔、
协议失败分类统一、二进制缺失统一 provider_error、env 缺失提示、原始 stdout/stderr 产物、
BAD_SESSION 点名、尾部杂音容忍、idle 按有效输出重置。全部离线：假可执行回放 + 真实进程/git。"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pulseloop.runtime import supervisor
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.supervisor import reclaim, run_process

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def fakes(monkeypatch):
    for name in ("DSH", "CODEX", "CLAUDE"):
        monkeypatch.setenv(f"PULSELOOP_{name}", str(ROOT / f"tests/runtime/fake_{name.lower()}.py"))


@pytest.fixture
def no_binaries(monkeypatch, tmp_path):
    for name in ("DSH", "CODEX", "CLAUDE"):
        monkeypatch.delenv(f"PULSELOOP_{name}", raising=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("git", "ps"):  # tree_hash/会话回收还要用；只摘三个 backend 二进制
        os.symlink(shutil.which(tool), bin_dir / tool)
    monkeypatch.setenv("PATH", str(bin_dir))


# B4：task 以 - 开头也不能被 CLI 当成选项；fake 在 argv 里核对 -- 分隔符，缺了会以断言失败退出
@pytest.mark.parametrize("backend", ["dsh", "codex", "claude"])
def test_dash_task_passes_separator(context, fakes, backend):
    result, _ = asyncio.run(run(context("agent", {"task": "-n 修复 README 错字", "backend": backend})))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["changed_files"] == ["new.txt"]


# B5：协议内自报失败（exit 0、无完整结果）统一 backend_error，不误报 invalid_output
@pytest.mark.parametrize("backend", ["dsh", "codex", "claude"])
def test_turn_failed_is_backend_error(context, fakes, backend):
    result, _ = asyncio.run(run(context("agent", {"task": "turnfailed", "backend": backend})))
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "backend_error", result["error"]


# B6：二进制缺失三个后端统一 provider_error
@pytest.mark.parametrize("backend", ["dsh", "codex", "claude"])
def test_missing_binary_is_provider_error(context, no_binaries, backend):
    result, _ = asyncio.run(run(context("agent", {"task": "write", "backend": backend})))
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "provider_error"
    assert backend in result["error"]["message"]


# B3：usage 类型漂移（浮点 token）不再否决节点；取整入账并记 warning note
def test_float_usage_sanitized_not_fatal(context, fakes):
    result, progress = asyncio.run(run(context("agent", {"task": "float", "backend": "claude"})))
    assert result["status"] == "ok", result.get("error")
    assert result["usage"]["input_tokens"] == 1 and result["usage"]["output_tokens"] == 2
    assert result["workspace"]["changed_files"] == ["new.txt"]  # 已写入的树改动保留
    assert any("usage" in p.get("note", "") for p in progress)


# B7：env 声明了宿主没有的变量，启动前记 note 点名变量名（不带值）
def test_missing_env_var_is_named_in_note(context, fakes):
    ctx = context("agent", {"task": "write", "env": ["PULSELOOP_TEST_NOT_CONFIGURED"]})
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok"
    notes = [p["note"] for p in progress if "note" in p]
    assert any("PULSELOOP_TEST_NOT_CONFIGURED" in n for n in notes), notes


# B8：agent/judge 的子进程原始 stdout/stderr 落产物目录（失败路径见 turnfailed）
@pytest.mark.parametrize("kind,params", [
    ("agent", {"task": "write"}),
    ("judge", {"prompt": "审查", "backend": "dsh"}),
])
def test_raw_streams_landed_as_artifacts(context, fakes, kind, params):
    ctx = context(kind, params)
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "ok", result.get("error")
    assert {"stdout", "stderr"} <= set(result["artifacts"]), result["artifacts"]
    for name in ("stdout", "stderr"):
        assert (Path(ctx.node_dir) / name).is_file()


def test_failed_backend_streams_landed(context, fakes):
    ctx = context("agent", {"task": "exit"})
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "failed"
    assert {"stdout", "stderr"} <= set(result["artifacts"])


# B9：session_from 指错上游时点名节点与上游，不再吞成 sha256
def test_bad_session_names_nodes(context, fakes):
    ctx = context("agent", {"task": "write", "session_from": "prev"}, inputs={"prev": {"summary": "没有会话"}})
    ctx.node_id = "engineer"
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "invalid_output"
    assert "BAD_SESSION" in result["error"]["message"]
    assert "engineer" in result["error"]["message"] and "prev" in result["error"]["message"]


# 疑点 1：完整结果之后的尾部非 JSON 杂音只记 warning，不否决整单；没有完整结果才否决
@pytest.mark.parametrize("backend", ["dsh", "codex", "claude"])
def test_trailing_noise_warns_but_passes(context, fakes, backend):
    result, progress = asyncio.run(run(context("agent", {"task": "noisy", "backend": backend})))
    assert result["status"] == "ok", result.get("error")
    assert any("非 JSON 杂音" in p.get("note", "") for p in progress)


# 疑点 2：idle 按有效输出重置，空行刷屏不算活跃（总时限兜底语义不变）
def test_idle_blank_line_spam_still_times_out():
    proc = asyncio.run(run_process([sys.executable, "-u", "-c",
                                    "import time\nwhile True: print(flush=True); time.sleep(.02)"],
                                   timeout=5, idle_timeout=.2))
    assert proc.idle_timed_out and not proc.timed_out


# B2：非英文 locale 下 reclaim 仍能核对并回收；lstart 解析失败降级为按 pid 存在性判断
def _spawn_sleeper(node_dir):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    node_dir.mkdir(parents=True)
    (node_dir / "process.json").write_text(json.dumps(
        {"pid": child.pid, "pgid": child.pid, "session": child.pid,
         "started_at": datetime.now(timezone.utc).isoformat()}))
    return child


@pytest.mark.parametrize("lang", ["C.UTF-8", "zh_CN.UTF-8"])
def test_reclaim_locale_independent(tmp_path, monkeypatch, lang):
    monkeypatch.setenv("LANG", lang)
    child = _spawn_sleeper(tmp_path / "nodes/r1/test.1")
    try:
        assert asyncio.run(reclaim(tmp_path / "nodes/r1/test.1")) == {"alive": True, "killed": True}
        child.wait(timeout=5)
    finally:
        if child.poll() is None:
            child.kill()


def test_reclaim_lstart_parse_failure_falls_back_to_pid_existence(tmp_path, monkeypatch):
    async def bogus(pgid):
        raise ValueError("time data '二 10月/13 21:52:36 2026' does not match format")
    monkeypatch.setattr(supervisor, "_group_start_time", bogus)
    child = _spawn_sleeper(tmp_path / "nodes/r1/test.1")
    try:
        assert asyncio.run(reclaim(tmp_path / "nodes/r1/test.1")) == {"alive": True, "killed": True}
        child.wait(timeout=5)
    finally:
        if child.poll() is None:
            child.kill()

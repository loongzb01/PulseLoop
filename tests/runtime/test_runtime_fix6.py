"""第六轮 runtime 修复线（L 线 runtime-fix6，2026-11-17，audit6）的离线回归：每条用例名或 docstring 标审计编号。
不调真实模型：后端走 run_process 替身或仓库里的假可执行，DeepSeek 走 httpx.MockTransport，git 用临时仓库。"""
import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from tests.runtime.conftest import git
from pulseloop.kernel import types
from pulseloop.runtime import workspace as ws
from pulseloop.runtime.backends import commandcode
from pulseloop.runtime.backends import opencode as opencode_module
from pulseloop.runtime.backends.base import BackendResult, add_usage
from pulseloop.runtime.backends.opencode import OpencodeBackend
from pulseloop.runtime.models.deepseek import DeepSeekModel
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.supervisor import ProcResult
from pulseloop.runtime.support import RuntimeFailure, usable_number

ZEN_FREE = "opencode/deepseek-v4.1-flash-free"


# ---- OpenCode 收尾判定（C-03、C-04） ----

def oc_capture(monkeypatch, tmp_path, stdout_lines):
    async def fake(argv, cwd=None, *, env=None, timeout=None, idle_timeout=None, on_line=None, stdin_text=None):
        if argv[1:3] == ["session", "export"]:
            return ProcResult(0, json.dumps(oc_record()), "", False, False, 0.1)
        for line in stdout_lines:
            await on_line("stdout", json.dumps(line))
        return ProcResult(0, "", "", False, False, 0.1)
    monkeypatch.setattr(opencode_module, "run_process", fake)
    monkeypatch.setenv("PULSELOOP_OPENCODE", sys.executable)
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "iso"))


def oc_record():
    return {"info": {"id": "s-new"}, "messages": [
        {"type": "user"}, {"type": "assistant", "agent": "pulseloop-write",
                           "model": {"providerID": "opencode", "id": "deepseek-v4.1-flash-free", "variant": "default"},
                           "cost": 0, "tokens": {"input": 5, "output": 1, "reasoning": 0, "cache": {"read": 0, "write": 0}}},
        {"type": "idle", "outcome": "succeeded"}]}


def oc_text(*bodies):
    events = [{"type": "step_start", "sessionID": "s-new", "part": {}}]
    for body in bodies:
        events.append({"type": "text", "sessionID": "s-new", "part": {} if body is None else {"text": body}})
    return events


def oc_error(error):
    return {"type": "error", "sessionID": "s-new", "error": error}


def oc_run(tmp_path):
    return asyncio.run(OpencodeBackend().run("任务", tmp_path, {}, model=ZEN_FREE))


@pytest.mark.fast_contract
@pytest.mark.parametrize("error", [
    {"type": "unknown", "message": "insufficient_quota: You exceeded your current quota"},  # audit6 protocol.py 的形状
    {"message": "FreeUsageLimitError: free usage exceeded"},                                  # 没有 type
    {"type": "", "message": "Rate limit exceeded", "status": 429},                            # 空 type + 429
], ids=["unknown-text", "no-type", "untyped-429"])
def test_c03_untyped_quota_after_partial_text_is_quota_exhausted(monkeypatch, tmp_path, error):
    """C-03：部分正文之后一条没带专用类型、但文字或 429 表明额度耗尽的错误，与单独送入同判 quota_exhausted。"""
    oc_capture(monkeypatch, tmp_path, [*oc_text("半成品"), oc_error(error)])
    with pytest.raises(RuntimeFailure) as caught:
        oc_run(tmp_path)
    assert caught.value.error["kind"] == "quota_exhausted", caught.value.error


@pytest.mark.fast_contract
def test_c03_untyped_quota_alone_still_quota_exhausted(monkeypatch, tmp_path):
    """C-03 对照：同一条错误单独送入（没有正文），修前修后都是 quota_exhausted。"""
    oc_capture(monkeypatch, tmp_path, [oc_error({"type": "unknown", "message": "insufficient_quota: exceeded"})])
    with pytest.raises(RuntimeFailure) as caught:
        oc_run(tmp_path)
    assert caught.value.error["kind"] == "quota_exhausted"


@pytest.mark.fast_contract
@pytest.mark.parametrize("error", [
    {"type": "unknown", "message": "user quota exceeded for upload"},        # 泛泛的额度说法、没有 429：不算额度
    {"type": "provider.timeout", "message": "insufficient_quota"},           # 有别的专用类型：按类型，不看文字
], ids=["vague-no-429", "typed-other"])
def test_c03_non_quota_error_after_text_stays_warning(monkeypatch, tmp_path, error):
    """C-03 边界：文字之后的错误若共用分类函数判为非额度，仍只告警（成功分支保留）。"""
    oc_capture(monkeypatch, tmp_path, [*oc_text("ok"), oc_error(error)])
    result = oc_run(tmp_path)
    assert result.summary == "ok"


def oc_node(context, tmp_path):
    ctx = context("agent", {"backend": "opencode", "model": ZEN_FREE, "task": "写"})
    return replace(ctx, loop={"nodes": {}, "boundary": {"network": True}})


@pytest.mark.fast_contract
@pytest.mark.parametrize("bodies", [(None,), ("",), ("  \n\t",), (None, "")], ids=["missing", "empty", "blank", "both"])
def test_c04_text_event_without_body_is_invalid_output_via_node(monkeypatch, context, tmp_path, bodies):
    """C-04（裁定 7）：有效样本里拿掉正文，经公共节点入口得到 invalid_output，不再是空 summary 的成功。"""
    oc_capture(monkeypatch, tmp_path, oc_text(*bodies))
    result, _ = asyncio.run(run(oc_node(context, tmp_path)))
    assert types.validate("result", result) == []
    assert result["status"] == "failed" and result["error"]["kind"] == "invalid_output", result


@pytest.mark.fast_contract
def test_c04_multiple_text_parts_still_joined(monkeypatch, context, tmp_path):
    """C-04 对照：多段文本照旧按换行拼接，空段跳过。"""
    oc_capture(monkeypatch, tmp_path, oc_text("第一段", "", "第二段"))
    result, _ = asyncio.run(run(oc_node(context, tmp_path)))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["summary"] == "第一段\n第二段"


@pytest.mark.fast_contract
def test_c04_blank_text_before_quota_error_is_not_partial(monkeypatch, tmp_path):
    """C-04 与 C-03 的交界：只有空白的 text 不算"已出过回答"，随后的额度错误仍按没有回答处理。"""
    oc_capture(monkeypatch, tmp_path, [*oc_text("   "), oc_error({"type": "provider.timeout", "message": "boom"})])
    with pytest.raises(RuntimeFailure) as caught:
        oc_run(tmp_path)
    assert caught.value.error["kind"] == "backend_error"


# ---- 接纳提交（C-01、C-02） ----

def snapshot(path):
    """工作树的可观察状态：HEAD 的符号引用与提交、index 内容、porcelain 状态。"""
    return {"head_ref": subprocess.run(["git", "-C", str(path), "symbolic-ref", "-q", "HEAD"],
                                       capture_output=True, text=True).stdout.strip(),
            "head": git(path, "rev-parse", "HEAD"), "index": git(path, "ls-files", "-s"),
            "status": git(path, "status", "--porcelain", "--untracked-files=all")}


def ref_of(repo, branch):
    proc = subprocess.run(["git", "-C", str(repo), "rev-parse", "-q", "--verify", f"refs/heads/{branch}"],
                          capture_output=True, text=True)
    return proc.stdout.strip() or None


@pytest.mark.integration
def test_c01_commit_refuses_branch_checked_out_by_another_worktree(repo, tmp_path):
    """C-01：目标分支正被另一个工作树检出时接纳失败（基础设施失败），原持有者的 HEAD、index、工作树状态不变。"""
    base = git(repo, "rev-parse", "HEAD")
    owner = asyncio.run(ws.materialize(repo, base, tmp_path / "owner"))
    (owner / "a.txt").write_text("A\n")
    first = asyncio.run(ws.commit(owner, "cand", "接纳 A", parent=base))
    other = asyncio.run(ws.materialize(repo, first, tmp_path / "other"))
    (other / "unrelated").write_text("new\n")
    owner_before, other_before = snapshot(owner), snapshot(other)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(ws.commit(other, "cand", "接纳 B", parent=first))
    assert caught.value.error["kind"] == "provider_error" and "另一个工作树" in caught.value.error["message"]
    assert snapshot(owner) == owner_before and owner_before["head_ref"] == "refs/heads/cand"
    assert snapshot(other) == other_before and ref_of(repo, "cand") == first


@pytest.mark.integration
def test_c01_same_worktree_may_advance_its_own_branch(repo, tmp_path):
    """C-01 对照：本工作树自己检出的接纳分支照常前进，父提交只有本轮基线（R37）。"""
    base = git(repo, "rev-parse", "HEAD")
    work = asyncio.run(ws.materialize(repo, base, tmp_path / "work"))
    (work / "a.txt").write_text("A\n")
    first = asyncio.run(ws.commit(work, "cand", "第 1 轮", parent=base))
    (work / "b.txt").write_text("B\n")
    second = asyncio.run(ws.commit(work, "cand", "第 2 轮", parent=first))
    assert git(work, "show", "-s", "--format=%P", second) == first
    assert ref_of(repo, "cand") == second and git(work, "symbolic-ref", "HEAD") == "refs/heads/cand"


@pytest.mark.integration
@pytest.mark.parametrize("exists", [True, False], ids=["branch-moved", "branch-appeared"])
def test_c01_update_ref_carries_expected_old_value(repo, tmp_path, monkeypatch, exists):
    """C-01：读到的旧值与更新时的实际值不同（核对之后被别人移动，或"不存在"之后被别人建出）时，
    update-ref 的旧值条件让接纳失败，别人写下的引用保留；HEAD 不动。"""
    base = git(repo, "rev-parse", "HEAD")
    work = asyncio.run(ws.materialize(repo, base, tmp_path / "work"))
    git(work, "commit", "--allow-empty", "-m", "别人的提交")
    foreign = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "-q", "--detach", base)
    git(repo, "branch", "cand", foreign)
    stale = base if exists else None
    original = ws._git_optional

    async def stale_read(path, *args, env):
        if args[:3] == ("rev-parse", "-q", "--verify"):
            return stale
        return await original(path, *args, env=env)
    monkeypatch.setattr(ws, "_git_optional", stale_read)
    (work / "a.txt").write_text("A\n")
    before = snapshot(work)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(ws.commit(work, "cand", "接纳", parent=base))
    assert caught.value.error["kind"] == "provider_error"
    assert ref_of(repo, "cand") == foreign and snapshot(work) == before


def index_lock(path):
    return Path(git(path, "rev-parse", "--path-format=absolute", "--git-path", "index.lock"))


@pytest.mark.integration
@pytest.mark.parametrize("on_branch", [False, True], ids=["new-branch-detached", "existing-branch"])
def test_c02_index_lock_leaves_branch_and_head_untouched_then_retry_succeeds(repo, tmp_path, on_branch):
    """C-02：index.lock 存在时接纳返回基础设施失败，分支引用与 HEAD 与调用前相同；移走锁后重试成功，
    父提交只有本轮基线、树等于提交前的 tree_hash。"""
    base = git(repo, "rev-parse", "HEAD")
    work = asyncio.run(ws.materialize(repo, base, tmp_path / "work"))
    parent = base
    if on_branch:
        (work / "first.txt").write_text("1\n")
        parent = asyncio.run(ws.commit(work, "cand", "第 1 轮", parent=base))
    (work / "locked.txt").write_text("update\n")
    expected_tree = asyncio.run(ws.tree_hash(work))
    branch_before, head_ref_before, head_before = ref_of(repo, "cand"), snapshot(work)["head_ref"], git(work, "rev-parse", "HEAD")
    lock = index_lock(work)
    lock.touch()
    try:
        with pytest.raises(RuntimeFailure) as caught:
            asyncio.run(ws.commit(work, "cand", "接纳", parent=parent))
        assert caught.value.error["kind"] == "provider_error"
        assert ref_of(repo, "cand") == branch_before
        assert snapshot(work)["head_ref"] == head_ref_before and git(work, "rev-parse", "HEAD") == head_before
    finally:
        lock.unlink()
    new = asyncio.run(ws.commit(work, "cand", "接纳", parent=parent))
    assert git(work, "show", "-s", "--format=%P", new) == parent
    assert git(work, "rev-parse", f"{new}^{{tree}}") == expected_tree and ref_of(repo, "cand") == new


# ---- 发布的旧值条件（H-05） ----

@pytest.mark.integration
@pytest.mark.parametrize("checked_out", [False, True], ids=["temp-branch", "checked-out-trunk"])
def test_h05_publish_rejects_target_moved_right_before_update_ref(repo, tmp_path, monkeypatch, checked_out):
    """H-05：发布更新引用之前，临时目标分支被移到别的提交；update-ref 的旧 OID 条件让发布被拒，目标保留移动后的提交。
    从 publish 的 update-ref 删掉旧 OID（H 线变异 12）时，这条用例变红。"""
    base = git(repo, "rev-parse", "HEAD")
    target = "trunk" if checked_out else "dest"
    if not checked_out:
        git(repo, "branch", "dest", base)
    source_work = asyncio.run(ws.materialize(repo, base, tmp_path / "source"))
    (source_work / "accepted").write_text("A\n")
    source = asyncio.run(ws.commit(source_work, "source", "候选", parent=base))
    foreign_work = asyncio.run(ws.materialize(repo, base, tmp_path / "foreign"))
    (foreign_work / "other").write_text("B\n")
    foreign = asyncio.run(ws.commit(foreign_work, "foreign", "别人", parent=base))
    original, moved = ws.git, []

    async def move_before_update(path, *args, **kw):
        if args[:2] == ("update-ref", f"refs/heads/{target}") and not moved:
            moved.append(True)
            if checked_out:
                git(repo, "reset", "-q", "--hard", foreign)
            else:
                git(repo, "update-ref", f"refs/heads/{target}", foreign)
        return await original(path, *args, **kw)
    monkeypatch.setattr(ws, "git", move_before_update)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(ws.publish(repo, source, target, True))
    assert moved and caught.value.error["kind"] == "provider_error"
    assert ref_of(repo, target) == foreign


# ---- 用量累计（C-05）、模型名（C-06）、DeepSeek 计费（C-07） ----

@pytest.mark.fast_contract
def test_c05_add_usage_checks_candidate_total_before_commit():
    """C-05：三次单值都合格（10**308、10**308、1.0），第二次累加会超出范围：丢弃这一次并返回字段名，已有累计保留，不抛异常。"""
    total = {}
    dropped = [add_usage(total, {"input": value}, {"input": "input_tokens"}) for value in (10**308, 10**308, 1.0)]
    assert dropped == [[], ["input"], []]
    assert usable_number(total["input_tokens"]) and total["input_tokens"] == 10**308 + 1.0


@pytest.mark.fast_contract
def test_c05_float_overflow_to_infinity_is_dropped():
    """C-05：浮点相加溢出成无穷同样丢弃这一次。"""
    total = {"output_tokens": 1e308}
    assert add_usage(total, {"o": 1e308}, {"o": "output_tokens"}) == ["o"] and total == {"output_tokens": 1e308}


@pytest.mark.fast_contract
def test_c05_three_valid_frames_keep_dsh_node_ok_with_usage_warning(monkeypatch, context, tmp_path):
    """C-05：C 线 meter.py 的 dsh 三连形状经公共节点入口：节点为 ok，带一条用量告警。"""
    from pulseloop.runtime.backends import dsh as dsh_module
    frames = [{"type": "status", "phase": "step_end", "usage": {"inputTokens": v}} for v in (10**308, 10**308, 1.0)]
    events = [{"type": "session", "sessionId": "s-dsh"}, *frames, {"type": "final", "text": "已完成任务"}]

    async def fake(argv, cwd=None, *, on_line=None, **kw):
        for event in events:
            await on_line("stdout", json.dumps(event))
        return ProcResult(0, "", "", False, False, 0.1)
    monkeypatch.setattr(dsh_module, "run_process", fake)
    monkeypatch.setenv("PULSELOOP_DSH", sys.executable)
    result, progress = asyncio.run(run(context("agent", {"backend": "dsh", "task": "写"})))
    assert types.validate("result", result) == []
    assert result["status"] == "ok" and result["output"]["summary"] == "已完成任务", result.get("error")
    notes = [p["note"] for p in progress if "inputTokens" in p.get("note", "")]
    assert len(notes) == 1 and "累计后超出范围" in notes[0], progress


@pytest.mark.fast_contract
def test_c06_empty_model_event_does_not_erase_observed_model(monkeypatch, context):
    """C-06：依次上报有效模型名、空模型名、最终空 model，节点结果里的模型名是那个有效值。"""
    class TwoModelUpdates:
        async def run(self, task, cwd, env, on_event=None, **kwargs):
            on_event({"type": "model", "model": "observed"})
            on_event({"type": "model", "model": ""})
            return BackendResult("s", "done", {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *a, **k: TwoModelUpdates())
    result, _ = asyncio.run(run(context("agent", {"task": "写", "model": "requested"})))
    assert result["status"] == "ok" and result["call"]["model"] == "observed"


@pytest.fixture
def deepseek_api(monkeypatch):
    """真实 httpx 客户端 + 内存传输；不连外网。"""
    monkeypatch.setenv("PULSELOOP_DEEPSEEK_BASE_URL", "https://fake.invalid/v1")
    monkeypatch.setenv("PULSELOOP_DEEPSEEK_PRICING", '{"input":1,"output":2,"currency":"USD"}')
    original, body = httpx.AsyncClient, {}
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(
        **kw, transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))))
    return body


def deepseek(body, usage):
    body.clear()
    body["choices"] = [{"finish_reason": "stop", "message": {"content": '{"answer":42}'}}]
    if usage is not None:
        body["usage"] = usage
    return asyncio.run(DeepSeekModel().complete("probe", env={"DEEPSEEK_API_KEY": "fake"}))


@pytest.mark.fast_contract
@pytest.mark.parametrize("usage", [None, {}, {"total_tokens": 7}], ids=["no-usage", "empty", "total-only"])
def test_c07_deepseek_without_priced_usage_has_no_cost(deepseek_api, usage):
    """C-07：配了单价、响应没有可计价用量：结果里没有 cost 与 currency，有一条"缺用量、费用未知"的告警（未知不等于零）。"""
    response = deepseek(deepseek_api, usage)
    assert "cost" not in response.usage and "currency" not in response.usage
    assert [w for w in response.warnings if "费用未知" in w] == ["DeepSeek 响应缺可计价用量，费用未知，已省略 cost"]


@pytest.mark.fast_contract
def test_c07_deepseek_normal_pricing_unchanged(deepseek_api):
    """C-07 对照：正常响应的计费与修前逐位相同（C 线 protocol.py 修前输出 0.000124 USD）。"""
    response = deepseek(deepseek_api, {"prompt_tokens": 100, "completion_tokens": 12})
    assert response.usage == {"input_tokens": 100, "output_tokens": 12, "cost": 0.000124, "currency": "USD"}
    assert response.usage["cost"] == (100 * 1 + 0 * 1 + 12 * 2) / 1_000_000 and response.warnings == ()


@pytest.mark.fast_contract
def test_c07_model_node_without_usage_records_unknown_cost(deepseek_api, context):
    """C-07 经节点入口：model 节点成功，usage 里没有 cost/currency，告警进 progress note。"""
    deepseek_api.update(choices=[{"finish_reason": "stop", "message": {"content": '{"answer":42}'}}])
    ctx = context("model", {"provider": "deepseek", "prompt": "probe", "output_schema": {}, "env": ["DEEPSEEK_API_KEY"]})
    ctx.env = {"DEEPSEEK_API_KEY": "fake"}
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok" and "cost" not in result.get("usage", {}) and "currency" not in result.get("usage", {})
    assert any("费用未知" in p.get("note", "") for p in progress), progress


# ---- Command Code 隔离配置（C-08） ----

CC_STARTS = {
    "no-entry": {"tasteLearning": False, "telemetry": False, "reasoningEffort": {"other/model": "max"}},
    "has-entry": {"tasteLearning": False, "telemetry": False, "reasoningEffort": {"model-a": "low"}},
    "no-section": {"tasteLearning": False, "telemetry": False},
}


def cc_home_with(tmp_path, start):
    config = tmp_path / "cc" / ".commandcode/config.json"
    config.parent.mkdir(parents=True)
    text = json.dumps(start, ensure_ascii=False, indent=2) + "\n"
    config.write_text(text)
    return str(tmp_path / "cc"), config, text


@pytest.mark.fast_contract
@pytest.mark.parametrize("start", sorted(CC_STARTS))
@pytest.mark.parametrize("order", ["AB", "BA"], ids=["A-ends-first", "B-ends-first"])
def test_c08_overlapping_calls_restore_config_byte_for_byte(tmp_path, start, order):
    """C-08：A 启动、B 启动，再按 A、B 或 B、A 结束，调用实际的写入与恢复函数，最终 config.json 与起点逐字相同。"""
    home, config, text = cc_home_with(tmp_path, CC_STARTS[start])
    a = commandcode._seed_config(home, "model-a", "high")
    assert json.loads(config.read_text())["reasoningEffort"]["model-a"] == "high"
    b = commandcode._seed_config(home, "model-a", "max")
    assert json.loads(config.read_text())["reasoningEffort"]["model-a"] == "max"
    for who in order:
        commandcode._restore_effort(home, "model-a", *(a if who == "A" else b))
    assert config.read_text() == text


@pytest.mark.fast_contract
def test_c08_dead_holder_does_not_pin_leaked_effort(tmp_path, monkeypatch):
    """C-08 崩溃自愈：上一个持有者进程已退出、没来得及恢复；下一次调用仍以那次调用前的条目为起点，收尾恢复它。"""
    home, config, text = cc_home_with(tmp_path, CC_STARTS["has-entry"])
    commandcode._seed_config(home, "model-a", "high")          # 不恢复，模拟进程被杀
    record = json.loads(commandcode._holders_path(home).read_text())
    record["model-a"]["holders"][0]["pid"] = 2**31 - 2          # 指向一个不存在的进程
    commandcode._holders_path(home).write_text(json.dumps(record))
    token = commandcode._seed_config(home, "model-a", "max")
    commandcode._restore_effort(home, "model-a", *token)
    assert config.read_text() == text


@pytest.mark.fast_contract
def test_c08_external_edit_during_run_is_not_overwritten(tmp_path):
    """C-08 边界（沿用旧约定）：运行期间条目被外部改成别的值，最后一个持有者离开时不踩它。"""
    home, config, _ = cc_home_with(tmp_path, CC_STARTS["has-entry"])
    token = commandcode._seed_config(home, "model-a", "high")
    data = json.loads(config.read_text())
    data["reasoningEffort"]["model-a"] = "low-user"
    config.write_text(json.dumps(data))
    commandcode._restore_effort(home, "model-a", *token)
    assert json.loads(config.read_text())["reasoningEffort"]["model-a"] == "low-user"


# ---- Command Code 的 R64 疑点（C-疑点）：握手确认与版本身份 ----

CC_MODEL = "deepseek/deepseek-v4.1-flash"
CC_START = {"type": "event", "event": {"type": "run_start", "sessionId": "sess-x"}}
CC_REQUEST = {"type": "event", "event": {"type": "model_request_end", "model": CC_MODEL, "usage": {"inputTokens": 10}}}
CC_RESULT = {"type": "result", "subtype": "success", "sessionId": "sess-x", "finalText": "ok", "usage": {"inputTokens": 10}}


def cc_capture(monkeypatch, tmp_path, lines, *, ready=True, version="1.84.0"):
    async def fake(argv, cwd=None, *, env=None, on_line=None, **kw):
        if argv[1:2] == ["--version"]:
            return ProcResult(0, version + "\n", "", False, False, 0.1)
        if ready:
            Path(env["PULSELOOP_READY"]).write_text("ready")
        for line in lines:
            await on_line("stdout", json.dumps(line))
        return ProcResult(0, "", "", False, False, 0.1)
    home = tmp_path / "cc-iso"
    (home / ".commandcode").mkdir(parents=True)
    (home / ".commandcode/auth.json").write_text("{}")
    monkeypatch.setattr(commandcode, "run_process", fake)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", sys.executable)
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(home))
    work = tmp_path / "cc-work"
    work.mkdir(exist_ok=True)
    return work


def cc_run(work):
    return asyncio.run(commandcode.CommandCodeBackend().run("write", work, {}, model=CC_MODEL))


@pytest.mark.fast_contract
@pytest.mark.parametrize("ready", [True, False], ids=["ready-file-written", "mod-not-loaded"])
@pytest.mark.parametrize("lines", [[CC_RESULT], [CC_REQUEST, CC_RESULT]], ids=["result-only", "request-then-result"])
def test_c_suspect_result_without_run_start_handshake_is_refused(monkeypatch, tmp_path, ready, lines):
    """C-疑点 (a)：流里没有 run_start（ready 握手没被确认）却有 success 的 result 行：修前成功，修后 backend_error。"""
    work = cc_capture(monkeypatch, tmp_path, lines, ready=ready)
    with pytest.raises(RuntimeFailure) as caught:
        cc_run(work)
    assert caught.value.error["kind"] == "backend_error" and "握手" in caught.value.error["message"]


@pytest.mark.fast_contract
def test_c_suspect_handshake_confirmed_result_still_accepted(monkeypatch, tmp_path):
    """C-疑点 (a) 对照：run_start 时 ready 在场，照常成功。"""
    work = cc_capture(monkeypatch, tmp_path, [CC_START, CC_REQUEST, CC_RESULT])
    assert cc_run(work).summary == "ok"


@pytest.mark.fast_contract
@pytest.mark.parametrize("version", ["1.84.0-beta.1", "1.84.0+build.5", "command-code 1.84.0-rc.2", "1.84.0.1", "v1.84.0"])
def test_c_suspect_version_suffix_is_not_the_verified_version(monkeypatch, tmp_path, version):
    """C-疑点 (b)：带预发行/构建后缀或多一段的版本串不当成已核验的 1.84.0（修前前三种与四段号都被放行）。"""
    work = cc_capture(monkeypatch, tmp_path, [CC_START, CC_REQUEST, CC_RESULT], version=version)
    with pytest.raises(RuntimeFailure) as caught:
        cc_run(work)
    assert caught.value.error["kind"] == "provider_error" and "版本" in caught.value.error["message"]


@pytest.mark.fast_contract
@pytest.mark.parametrize("version", ["1.84.0", "command-code/1.84.0"])
def test_c_suspect_plain_verified_version_still_runs(monkeypatch, tmp_path, version):
    work = cc_capture(monkeypatch, tmp_path, [CC_START, CC_REQUEST, CC_RESULT], version=version)
    assert cc_run(work).summary == "ok"


@pytest.mark.fast_contract
def test_c_suspect_prerelease_can_be_allowed_explicitly(monkeypatch, tmp_path):
    """C-疑点 (b)：预发行版要放行就把完整版本串写进 PULSELOOP_COMMANDCODE_ALLOW_VERSION。"""
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_ALLOW_VERSION", "1.84.0-beta.1")
    work = cc_capture(monkeypatch, tmp_path, [CC_START, CC_REQUEST, CC_RESULT], version="1.84.0-beta.1")
    assert cc_run(work).summary == "ok"


# ---- 程序 schema 引用（A-01） ----

@pytest.fixture
def no_network(monkeypatch):
    """引用解析全程离线：任何套接字连接都直接失败。"""
    import socket

    def refuse(*args, **kwargs):
        raise AssertionError("A-01 的引用解析不许联网")
    monkeypatch.setattr(socket.socket, "connect", refuse)


def program_with_ref(context, ref, args, output_ref=None):
    ctx = context("program", {"node_file": "ref.node.yaml", "args": args})
    spec = {"schema": "pulseloop.node/2", "node_id": "ref", "command": {"argv": [sys.executable, "echo.py"]},
            "input": "json_stdin", "output": "json_stdout", "timeout_seconds": 10,
            "params_schema": {"$ref": ref}, "output_schema": {"$ref": output_ref} if output_ref else {}}
    (ctx.workspace / "echo.py").write_text('import json,sys; print(json.dumps(json.load(sys.stdin)["params"]))')
    (ctx.workspace / "ref.node.yaml").write_text(json.dumps(spec))
    return ctx


CHECKER_ARGS = {"status": "pass", "findings": []}


@pytest.mark.integration
@pytest.mark.parametrize("ref", ["checker.schema.json", types.SCHEMA_IDS["checker"]], ids=["file-name", "id"])
def test_a01_params_schema_ref_to_bundled_contract_passes_both_layers(context, no_network, ref):
    """A-01：params_schema.$ref 指向仓库自带契约、参数合法：创建层与运行层都通过，output_schema 同口径。"""
    from pulseloop.authoring import programs
    ctx = program_with_ref(context, ref, CHECKER_ARGS, output_ref=ref)
    assert programs.check(ctx.params, ctx.workspace) == []
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "ok" and result["output"] == CHECKER_ARGS, result.get("error")


@pytest.mark.integration
def test_a01_params_against_bundled_contract_are_still_validated(context, no_network):
    """A-01 对照：引用能解析之后照常校验；不合 checker 契约的参数在运行层仍是 invalid_output。"""
    ctx = program_with_ref(context, "checker.schema.json", {"status": "nope", "findings": []})
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "failed" and result["error"]["kind"] == "invalid_output"


@pytest.mark.integration
def test_a01_ref_to_missing_file_is_refused_by_both_layers(context, no_network):
    """A-01：指向不存在文件的引用，创建层报 NODE_FILE，运行层报 invalid_output（不再抛未分类异常、也不尝试远程取）。"""
    from pulseloop.authoring import programs
    ctx = program_with_ref(context, "missing.schema.json", CHECKER_ARGS)
    assert [e["code"] for e in programs.check(ctx.params, ctx.workspace)] == ["NODE_FILE"]
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "failed" and result["error"]["kind"] == "invalid_output", result.get("error")
    assert "引用解析不了" in result["error"]["message"]

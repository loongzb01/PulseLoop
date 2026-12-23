"""第七轮 H 线离线回归。"""
import asyncio
import copy
import json
import os
import signal
import subprocess
import sys
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from jsonschema import Draft7Validator, Draft202012Validator

from pulseloop.kernel import events
from pulseloop.kernel.events import canonical_json, digest
from pulseloop.kernel.state import fold
from pulseloop.runtime import support, supervisor, usage_probe, workspace
from pulseloop.runtime.backends import commandcode, opencode
from pulseloop.runtime.models import deepseek, openai
from pulseloop.runtime.nodes import base, judge, model
from pulseloop.runtime.support import RuntimeFailure, object_output, schema_errors, validate


def run_async(test):
    @wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))
    return run


def context(path, **params):
    return base.NodeContext(loop={}, node_id="sample", node_def={"kind": "model"}, attempt=1,
                            params={"prompt": "test", "output_schema": {}, **params}, inputs={}, vars={},
                            input_digest=digest("test"), workspace=path, run_dir=path,
                            node_dir=path / "attempt", env={})


def mock_api(monkeypatch, ctx, api, envelope):
    client = httpx.AsyncClient
    payload = json.dumps(envelope).encode("ascii")
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=payload))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    monkeypatch.setattr(model, "plugin", lambda *_: api())
    key = ctx.params["provider"].upper() + "_API_KEY"
    ctx.env_allow = [key]
    ctx.env[key] = "fixture-api-key"


def openai_reply(**message_fields):
    return {"status": "completed", "usage": {"input_tokens": 40, "output_tokens": 10, "total_tokens": 50},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "{}"}], **message_fields}]}


def deepseek_reply(usage, finish_reason="stop"):
    return {"usage": usage, "choices": [{"finish_reason": finish_reason, "message": {"content": "{}"}}]}


@pytest.mark.parametrize("interrupted", ["timeout", "cancel", "group_signal_unavailable"])
@run_async
async def test_b04_session_enumeration_failure_reaps_owned_child(tmp_path, monkeypatch, interrupted):
    child_ready = asyncio.Event()
    process = None
    spawn = asyncio.create_subprocess_exec
    kill_group = os.killpg

    async def capture(*args, **kwargs):
        nonlocal process
        process = await spawn(*args, **kwargs)
        return process

    async def cannot_list(_):
        raise OSError("fixture: ps unavailable")

    monkeypatch.setattr(supervisor.asyncio, "create_subprocess_exec", capture)
    monkeypatch.setattr(supervisor, "_session_members", cannot_list)
    monkeypatch.setattr(supervisor, "RECLAIM_GRACE", 0.1)
    if interrupted == "group_signal_unavailable":
        def cannot_signal_group(*_):
            raise PermissionError("fixture: process group signal unavailable")

        monkeypatch.setattr(supervisor.os, "killpg", cannot_signal_group)
    script = ("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
              "print('ready', flush=True); time.sleep(30)")
    task = asyncio.create_task(supervisor.run_process(
        [sys.executable, "-c", script], cwd=tmp_path,
        timeout=1 if interrupted == "timeout" else 20, on_line=lambda *_: child_ready.set()))
    try:
        await asyncio.wait_for(child_ready.wait(), 5)
        if interrupted != "timeout":
            task.cancel()
        done, _ = await asyncio.wait({task}, timeout=4)
        assert done, "子进程枚举失败后清理没有返回"
        with pytest.raises(OSError, match="ps unavailable"):
            await task
        assert process.returncode == -signal.SIGKILL
    finally:
        if process is not None and process.returncode is None:
            kill_group(process.pid, signal.SIGKILL)
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("source", ["event", "result", "call"])
@pytest.mark.parametrize("exit_code", [0, 1])
@run_async
async def test_d01_call_model_redacted_in_result(tmp_path, monkeypatch, source, exit_code):
    secret = "fixture-private-value"
    ctx = context(tmp_path, backend="fixture", env=["EXAMPLE_SECRET"])
    ctx.env["EXAMPLE_SECRET"] = secret

    class Backend:
        META = {"no_tools_capable": True}

        async def run(self, task, cwd, env, *, no_tools, on_event, **kwargs):
            if source == "event":
                on_event({"type": "model", "model": "reported/" + secret})
            return SimpleNamespace(model="reported/" + secret if source == "result" else "", usage={},
                                   stdout="", stderr="", summary="{}", exit_code=exit_code)

    monkeypatch.setattr(model, "plugin", lambda *_: Backend())
    if source == "call":
        @base.node("model")
        async def direct(ctx, attempt):
            attempt.result["call"]["model"] = "reported/" + secret
            if exit_code:
                raise RuntimeFailure("backend_error", "fixture failure")
            return {}

        result, _ = await direct(ctx)
    else:
        result, _ = await model.run(ctx)
    assert result["status"] == ("failed" if exit_code else "ok")
    assert result["call"]["model"].startswith("reported/sha256:")
    assert secret.encode() not in canonical_json(result)
    if source == "event":
        assert secret not in (ctx.node_dir / "backend.jsonl").read_text()
    validate("result", result)


@run_async
async def test_d01_numeric_call_secret_preserves_contract(tmp_path, monkeypatch):
    ctx = context(tmp_path, provider="openai", web_search={}, temperature=1)
    reply = openai_reply()
    reply["tool_usage"] = {"web_search": {"num_requests": 12345678}}
    mock_api(monkeypatch, ctx, openai.OpenAIModel, reply)
    ctx.env_allow.append("NUMERIC_SECRET")
    ctx.env["NUMERIC_SECRET"] = "12345678"
    result, _ = await model.run(ctx)
    assert result["status"] == "ok"
    assert result["call"]["web_search"] == {"calls": 0, "actions": [], "cited": []}
    assert b"12345678" not in canonical_json(result)
    validate("result", result)


@pytest.mark.parametrize("status", ["incomplete", "in_progress", "", None, "completed"])
@run_async
async def test_d02_openai_message_status(tmp_path, monkeypatch, status):
    ctx = context(tmp_path, provider="openai")
    mock_api(monkeypatch, ctx, openai.OpenAIModel, openai_reply(status=status))
    result, _ = await model.run(ctx)
    if status is None or status == "completed":
        assert result["status"] == "ok"
    else:
        assert result["status"] == "failed"
        assert result["error"]["kind"] == "invalid_output"
        assert result["usage"]["total_tokens"] == 50


def test_d03_commandcode_quota_survives_unrepresentable_reset(tmp_path):
    invalid = commandcode._failure(5, "Resets in 999999999999999d", tmp_path).error
    control = commandcode._failure(5, "Resets in 2m", tmp_path).error
    assert invalid["kind"] == control["kind"] == "quota_exhausted"
    assert "reset_at" not in invalid and "retry_after_seconds" not in invalid
    assert control["retry_after_seconds"] == 120 and control["reset_at"].endswith("Z")


@pytest.mark.parametrize(("fields", "survives", "absent"), [
    ({"resetAt": 10 ** 40, "retryAfter": 12}, ("retry_after_seconds", 12), "reset_at"),
    ({"resetAt": "0001-01-01T00:00:00+01:00", "retryAfter": 12}, ("retry_after_seconds", 12), "reset_at"),
    ({"resetAt": 1000, "retryAfter": float("inf")}, ("reset_at", "1970-01-01T00:00:01Z"), "retry_after_seconds"),
    ({"resetAt": 1000, "retryAfter": 10 ** 40}, ("reset_at", "1970-01-01T00:00:01Z"), "retry_after_seconds"),
])
def test_d03_opencode_bad_quota_field_does_not_erase_good_field(tmp_path, fields, survives, absent):
    error = opencode._failure([{"type": "provider.quota", **fields}], "fixture/model", tmp_path).error
    assert error["kind"] == "quota_exhausted"
    assert error[survives[0]] == survives[1]
    assert absent not in error


@pytest.mark.parametrize("prompt_tokens", [None, 999, 1000])
@run_async
async def test_d04_deepseek_unknown_total_input_cost(tmp_path, monkeypatch, prompt_tokens):
    usage = {"completion_tokens": 10, "prompt_cache_hit_tokens": 1000}
    if prompt_tokens is not None:
        usage["prompt_tokens"] = prompt_tokens
    ctx = context(tmp_path, provider="deepseek")
    monkeypatch.setenv("PULSELOOP_DEEPSEEK_PRICING", '{"input":2,"output":4,"cache_read":2,"currency":"CNY"}')
    mock_api(monkeypatch, ctx, deepseek.DeepSeekModel, deepseek_reply(usage))
    result, progress = await model.run(ctx)
    assert result["status"] == "ok" and result["usage"]["cache_read_tokens"] == 1000
    assert result["usage"].get("input_tokens") == prompt_tokens
    if prompt_tokens == 1000:
        assert result["usage"]["cost"] == pytest.approx(0.00204)
        assert result["usage"]["currency"] == "CNY"
    else:
        assert "cost" not in result["usage"] and "currency" not in result["usage"]
        assert any("计价" in entry.get("note", "") for entry in progress)


@pytest.mark.parametrize("case", ["incomplete", "refusal", "search_failed", "finish_length", "missing_choice"])
@run_async
async def test_d05_usage_survives_api_output_failure(tmp_path, monkeypatch, case):
    options = {}
    if case in ("finish_length", "missing_choice"):
        api, provider = deepseek.DeepSeekModel, "deepseek"
        response = deepseek_reply({"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50}, "length")
        if case == "missing_choice":
            response["choices"] = []
    else:
        api, provider = openai.OpenAIModel, "openai"
        response = openai_reply()
        response["usage"]["input_tokens_details"] = {"cached_tokens": -1}
        if case == "incomplete":
            response["status"] = "incomplete"
        elif case == "refusal":
            response["output"][0]["content"] = [{"type": "refusal"}]
        else:
            options["web_search"] = {}
            response["output"].append({"type": "web_search_call", "status": "failed"})
    ctx = context(tmp_path, provider=provider, **options)
    mock_api(monkeypatch, ctx, api, response)
    result, progress = await model.run(ctx)
    assert result["status"] == "failed"
    assert result["error"]["kind"] == ("provider_error" if case == "search_failed" else "invalid_output")
    for key, expected in (("input_tokens", 40), ("output_tokens", 10), ("total_tokens", 50)):
        assert result["usage"][key] == expected
    assert "cache_read_tokens" not in result["usage"]
    if provider == "openai":
        assert any("usage" in entry.get("note", "") for entry in progress)
    if case == "search_failed":
        assert result["call"]["web_search"]["calls"] == 1
    validate("result", result)


@pytest.mark.parametrize("initial", ["low", None])
def test_d06_failed_effort_restore_can_be_retried(tmp_path, monkeypatch, initial):
    target = tmp_path / ".commandcode" / "config.json"
    if initial is not None:
        target.parent.mkdir()
        target.write_text(json.dumps({"reasoningEffort": {"sample": initial}}))
    first = commandcode._seed_config(tmp_path, "sample", "high")
    last = commandcode._seed_config(tmp_path, "sample", "max")
    commandcode._restore_effort(tmp_path, "sample", *first)
    write = commandcode._write_if_changed

    def fail_config(path, text):
        if Path(path) == target:
            raise OSError("fixture: temporary write failure")
        return write(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(commandcode, "_write_if_changed", fail_config)
        commandcode._restore_effort(tmp_path, "sample", *last)
    assert json.loads(target.read_text())["reasoningEffort"]["sample"] == "max"
    assert commandcode._read_holders(tmp_path)["sample"]["original"] == initial
    retry = commandcode._seed_config(tmp_path, "sample", "high")
    commandcode._restore_effort(tmp_path, "sample", *retry)
    restored = json.loads(target.read_text())
    assert restored.get("reasoningEffort", {}).get("sample") == initial
    assert ("reasoningEffort" in restored) == (initial is not None)
    assert commandcode._read_holders(tmp_path) == {}


@pytest.mark.parametrize("cancel", [False, True])
@run_async
async def test_d10_surrogate_diagnostics_do_not_escape_node(tmp_path, monkeypatch, cancel):
    ctx = context(tmp_path, provider="openai")
    if cancel:
        @base.node("model")
        async def execute(ctx, attempt):
            failure = asyncio.CancelledError()
            failure.stdout = "diagnostic: \ud800"
            raise failure

        with pytest.raises(asyncio.CancelledError):
            await execute(ctx)
        artifact = ctx.node_dir / "stdout"
    else:
        reply = openai_reply(content=[{"type": "output_text", "text": '{"x":"\ud800"}'}])
        mock_api(monkeypatch, ctx, openai.OpenAIModel, reply)
        result, _ = await model.run(ctx)
        assert result["status"] == "failed"
        assert "response" in result["artifacts"]
        validate("result", result)
        artifact = ctx.node_dir / "response"
    assert "\\ud800" in artifact.read_text(encoding="utf-8")


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).rstrip("\n")


@pytest.fixture
def project(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.name", "Fixture")
    git(tmp_path, "config", "user.email", "fixture@example.test")
    git(tmp_path, "commit", "--allow-empty", "-qm", "base")
    return tmp_path


@run_async
async def test_b11_idempotent_publish_reads_reflog_once(project, monkeypatch):
    previous = git(project, "rev-parse", "HEAD")
    git(project, "branch", "release")
    (project / "tracked.txt").write_text("test")
    git(project, "add", ".")
    git(project, "commit", "-qm", "tested commit")
    source = git(project, "rev-parse", "HEAD")
    expected = await workspace.publish(project, source, "release")
    git(project, "switch", "-q", "release")
    original_git, seen = workspace.git, []

    async def track(path, *args, **kwargs):
        seen.append(args)
        return await original_git(path, *args, **kwargs)

    monkeypatch.setattr(workspace, "git", track)
    assert await workspace.publish(project, source, "release") == expected
    assert expected["previous"] == previous
    assert sum(args[:3] == ("reflog", "show", "--format=%H") for args in seen) == 1
    assert ("reflog", "show", "-1", "--format=%H%x00%gs", "refs/heads/release") in seen


@run_async
async def test_e06_equal_tree_skips_diff_for_workspace_and_node(project, monkeypatch):
    tree = git(project, "rev-parse", "HEAD^{tree}")
    original_git, seen = workspace.git, []

    async def track(path, *args, **kwargs):
        seen.append(args)
        return await original_git(path, *args, **kwargs)

    monkeypatch.setattr(workspace, "git", track)
    assert await workspace.changed_files(project, tree) == []
    ctx = context(project)
    ctx.node_def["kind"] = "check"

    @base.node("check")
    async def check(ctx, attempt):
        return {"status": "pass", "findings": [], "summary": "fixture"}

    result, _ = await check(ctx)
    assert result["status"] == "ok"
    assert result["workspace"] == {"tree_before": tree, "tree_after": tree, "changed_files": []}
    assert all(args[0] != "diff" for args in seen)
    (project / "different\nfile").write_text("test")
    assert await workspace.changed_files(project, tree) == ["different\nfile"]


def test_b17_runtime_publish_doc_matches_plumbing():
    root = Path(workspace.__file__).resolve().parents[3]
    description = (root / "docs/architecture/layers/runtime.md").read_text()
    line = next(text for text in description.splitlines() if "publish 检查目标工作树" in text)
    for required in ("update-ref", "HEAD", "index", "read-tree -m -u"):
        assert required in line
    assert "reset --hard" not in line and "merge --no-overwrite-ignore" not in line


@pytest.mark.parametrize(("rows", "valid"), [
    ([{"id": True}, {"id": 1}, {"id": False}, {"id": 0}], True),
    ([{"a": [1, {"b": 0}], "c": None}, {"c": None, "a": [1.0, {"b": -0.0}]}], False),
    ([{"id": {"same": 1}}, {"id": [{"same": 1}]}], True),
    ([{"id": [1, 2]}, {"id": [2, 1]}], True),
    ([{"id": i} for i in range(1024)], True),
])
def test_d07_unique_items_matches_jsonschema(rows, valid):
    schema = {"type": "array", "uniqueItems": True}
    assert Draft202012Validator(schema).is_valid(rows) == valid
    assert (not schema_errors(rows, schema)) == valid
    value, wrapped = {"rows": rows}, {"properties": {"rows": schema}}
    if valid:
        assert object_output(value, wrapped) == value
    else:
        with pytest.raises(RuntimeFailure, match="output_schema"):
            object_output(value, wrapped)


def test_d07_unique_object_array_avoids_quadratic_fallback(monkeypatch):
    keyword = Draft202012Validator.VALIDATORS["uniqueItems"]

    def track(*args):
        raise AssertionError("标准 JSON 对象数组走了逐对比较")

    monkeypatch.setitem(keyword.__globals__, "uniq", track)
    assert not schema_errors([{"id": i} for i in range(256)], {"uniqueItems": True})


def test_d08_screen_text_matches_one_shot_at_each_partial_frame():
    session = usage_probe.PtySession([], cwd=".", env={})
    raw = (b"prefix\r\x1b[?25h\x1b(B" + "额度".encode() + b"\x1b]0;title\x1b\\"
           + b"\xe9\x1b[31m\xa2\x9d\x1b]part\r\x07\x1b]broken\x1b[0m\xff\x1b(\rB\x1b")
    for i, byte in enumerate(raw):
        session.buf.append(byte)
        for mark in (0, 6, 14):
            assert session.text_since(mark) == usage_probe.screen_text(raw[:i + 1][mark:])


@run_async
async def test_d08_waits_reuse_decoded_prefix(monkeypatch):
    session = usage_probe.PtySession([], cwd=".", env={})
    frame = b"x" * 4095 + b"\r"
    inspected = []

    class CountedPattern:
        def __init__(self, pattern):
            self.pattern = pattern

        def __getattr__(self, name):
            method = getattr(self.pattern, name)

            def track(*args, **kwargs):
                inspected.append(len(args[1] if name in ("sub", "subn") else args[0]))
                return method(*args, **kwargs)

            return track

    async def next_frame(_):
        session.buf.extend(frame)

    for name in ("_ANSI", "_ANSI_STREAM"):
        if hasattr(usage_probe, name):
            monkeypatch.setattr(usage_probe, name, CountedPattern(getattr(usage_probe, name)))
    monkeypatch.setattr(usage_probe.asyncio, "sleep", next_frame)
    session.buf.extend(frame)
    assert await session.wait_until(lambda: len(session.text_since(0)) >= len(frame[:-1]) * 32, 2)
    assert await session.wait_stable(lambda: len(session.text_since(0)) >= len(frame[:-1]) * 64, 0, 2)
    assert session.text_since(0) == frame[:-1].decode() * 64
    assert len(frame) * 64 <= sum(inspected) <= len(frame) * 65


@pytest.mark.parametrize("initial", ["low", None])
@pytest.mark.parametrize("external_edit", [False, True])
def test_h2_d06_retry_unregister_and_restore(tmp_path, monkeypatch, initial, external_edit):
    target = tmp_path / ".commandcode" / "config.json"
    target.parent.mkdir()
    target.write_text(json.dumps({"reasoningEffort": {"sample": initial}} if initial else {}))
    first = commandcode._seed_config(tmp_path, "sample", "high")
    last = commandcode._seed_config(tmp_path, "sample", "max")
    commandcode._restore_effort(tmp_path, "sample", *first)
    holders = commandcode._read_holders(tmp_path)
    assert [h["nonce"] for h in holders["sample"]["holders"]] == [last[0]]
    seeded = json.loads(target.read_text())
    assert seeded["reasoningEffort"]["sample"] == "max"
    if external_edit:
        seeded["reasoningEffort"]["sample"] = "medium"
        target.write_text(json.dumps(seeded))
    write = commandcode._write_holders
    injected = False

    def fail_once(home, holders):
        nonlocal injected
        if not injected:
            injected = True
            raise OSError("temporary holder-file write failure")
        write(home, holders)

    with monkeypatch.context() as patch:
        patch.setattr(commandcode, "_write_holders", fail_once)
        commandcode._restore_effort(tmp_path, "sample", *last)
    assert injected
    retry = commandcode._seed_config(tmp_path, "sample", "high")
    commandcode._restore_effort(tmp_path, "sample", *retry)
    assert json.loads(target.read_text()).get("reasoningEffort", {}).get("sample") == (
        "medium" if external_edit else initial)
    assert commandcode._read_holders(tmp_path) == {}


@pytest.mark.parametrize("provider,api", [("openai", openai.OpenAIModel), ("deepseek", deepseek.DeepSeekModel)])
@pytest.mark.parametrize("status,category", [(429, "quota_exhausted"), (500, "provider_error")])
@pytest.mark.parametrize("kind", ["model", "judge"])
@pytest.mark.parametrize("variant", ["counts", "no_usage", "html"])
@run_async
async def test_h2_d05_http_failure_accounted_once(project, monkeypatch, provider, api, status, category, kind, variant):
    ctx = context(project, provider=provider)
    ctx.node_def["kind"] = kind
    key = provider.upper() + "_API_KEY"
    ctx.env_allow = [key]
    ctx.env[key] = "fixture-credential"
    data = {"error": {"code": "fixture_error"}}
    if variant == "counts":
        data["usage"] = ({"input_tokens": 14, "total_tokens": 16, "output_tokens": -3} if provider == "openai" else
                         {"prompt_tokens": 14, "total_tokens": 16, "completion_tokens": -3})
    content = b"<html>fixture</html>" if variant == "html" else json.dumps(data).encode()
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(status, content=content, headers={"Retry-After": "5"}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    monkeypatch.setattr(model, "plugin", lambda *_: api())

    result, progress = await (judge.run(ctx) if kind == "judge" else model.run(ctx))
    validate("result", result)
    assert result["status"] == "failed" and result["error"]["kind"] == category
    if status == 429:
        assert result["error"]["retry_after_seconds"] == 5
    expected = 16 if variant == "counts" else None
    assert result["usage"].get("total_tokens") == expected
    assert result["usage"].get("input_tokens") == (14 if variant == "counts" else None)
    assert "output_tokens" not in result["usage"]
    assert any("usage" in entry.get("note", "") for entry in progress) == (variant == "counts")

    # 以公开的失败事件进入内核账本，再重放同一事件，验证仅计一次。
    ids = {"run_id": "h2", "ts": result["finished_at"], "round": 1, "branch": "main"}
    identity = {"node": ctx.node_id, "attempt": ctx.attempt}
    head = git(project, "rev-parse", "HEAD")
    tree = git(project, "rev-parse", "HEAD^{tree}")
    log = [events.run_started(**ids, loop_name="sample", loop_digest=digest("loop"),
                              vars={}, workspace=str(project), baseline_commit=head),
           events.round_started(**ids, base_commit=head, base_tree=tree),
           events.node_started(**ids, **identity, input_digest=ctx.input_digest, tree_before=tree),
           *(events.node_progress(**ids, **identity, **item) for item in progress),
           events.node_failed(**ids, result=result)]
    log = [{**entry, "seq": seq} for seq, entry in enumerate(log, 1)]
    ledger = fold([*log, log[-1]], loop={"nodes": {ctx.node_id: ctx.node_def}, "edges": []})
    assert ledger.usage.get("total_tokens") == expected
    assert len(ledger.ledger["main"]) == 1


@pytest.mark.parametrize(("text", "seconds"), [("-5", None), ("5", 5), ("+5", 5), ("-0", 0)])
def test_h2_d03_signed_quota_wait(text, seconds, tmp_path):
    result = opencode._failure([{"type": "provider.quota", "message": f"retry in {text} seconds", "resetAt": 1000}],
                               "fixture/model", tmp_path).error
    assert result["kind"] == "quota_exhausted"
    assert result["reset_at"] == "1970-01-01T00:00:01Z"
    assert result.get("retry_after_seconds") == seconds


@pytest.mark.parametrize(("amount", "seconds"), [
    ("-5", None), ("−5", None), ("-.5", None), (".5", None),
    ("-0.5", None), ("0.5", None), ("+5", 300), ("5", 300),
    ("− 5", None), ("--5", None),
])
def test_h3_d03_retry_wait_uses_entire_number(amount, seconds, tmp_path):
    result = opencode._failure([{"type": "provider.quota", "message": f"retry in {amount} minutes", "resetAt": 1000}],
                               "fixture/model", tmp_path).error
    assert result["kind"] == "quota_exhausted"
    assert result["reset_at"] == "1970-01-01T00:00:01Z"
    if seconds is None:
        assert "retry_after_seconds" not in result
    else:
        assert result["retry_after_seconds"] == seconds


@pytest.mark.parametrize("escape", ["osc_bel", "osc_st", "csi"])
def test_h2_d08_only_scans_new_ansi_bytes(monkeypatch, escape):
    middle = b"1" * 4096
    prefix, end = {"osc_bel": (b"\x1b]", b"\x07"),
                   "osc_st": (b"\x1b]", b"\x1b\\"),
                   "csi": (b"\x1b[", b" m")}[escape]
    chunks = [b"start" + prefix + middle, *([middle] * 62), middle, *(bytes([byte]) for byte in end), b"end"]
    session = usage_probe.PtySession([], cwd=".", env={})
    raw = bytearray()
    scanned = 0
    original = usage_probe._ANSI

    class Count:
        def __init__(self, pattern):
            self.pattern = pattern

        def match(self, data, start=0):
            nonlocal scanned
            scanned += len(data) - start
            return self.pattern.match(data, start)

        def finditer(self, data):
            nonlocal scanned
            scanned += len(data)
            return self.pattern.finditer(data)

        def sub(self, replacement, data):
            nonlocal scanned
            scanned += len(data)
            return self.pattern.sub(replacement, data)

    for name in ("_ANSI_STREAM", "_ANSI", "_OSC_PAYLOAD", "_CSI_PARAMETERS", "_CSI_INTERMEDIATES"):
        monkeypatch.setattr(usage_probe, name, Count(getattr(usage_probe, name)))
    for chunk in chunks:
        raw.extend(chunk)
        session.buf.extend(chunk)
        assert session.text_since(0) == original.sub(b"", raw).decode("utf-8", "replace")
    assert session.text_since(0) == "startend"
    assert len(raw) <= scanned <= 2 * len(raw) + 16


@pytest.mark.parametrize("dialect", [Draft202012Validator.META_SCHEMA["$id"], Draft7Validator.META_SCHEMA["$id"]])
def test_h2_d07_referenced_resources_keep_dialect_and_distinguish_collision(monkeypatch, dialect):
    rows = [{"id": 1}, {"id": 1 + sys.hash_info.modulus}]
    assert hash(support._json_key(rows[0])) == hash(support._json_key(rows[1]))
    value = {"rows": rows}
    schema = {"$defs": {"rows": {"$id": "urn:fixture:rows", "$schema": dialect,
                                 "type": "array", "uniqueItems": True}},
              "properties": {"rows": {"$ref": "#/$defs/rows"}}}
    keyword = Draft202012Validator.VALIDATORS["uniqueItems"]
    upstream = keyword.__globals__["uniq"]
    calls = []

    def count(values):
        calls.append(len(values))
        return upstream(values)

    saved = copy.deepcopy((schema, value))
    monkeypatch.setitem(keyword.__globals__, "uniq", count)
    assert object_output(value, schema) is value
    assert (schema, value) == saved
    value["rows"].append({"id": 1.0})
    with pytest.raises(RuntimeFailure, match="output_schema"):
        object_output(value, schema)
    assert calls == ([] if dialect == Draft202012Validator.META_SCHEMA["$id"] else [2, 3])


def test_h2_d07_ordinary_schema_has_no_extra_traversal(monkeypatch):
    visited = []

    class Traced(dict):
        def items(self):
            visited.append(self.get("type"))
            return super().items()

    def unexpected_key(_):
        pytest.fail("ordinary schema visited objects for uniqueItems")

    monkeypatch.setattr(support, "_json_key", unexpected_key)
    schema = Traced(type="array", items=Traced(type="object", properties={"id": Traced(type="integer")}))
    value = [{"id": index} for index in range(32)]
    assert not list(Draft202012Validator(schema).iter_errors(value))
    stock = visited[:]
    visited.clear()
    assert not schema_errors(value, schema)
    assert visited == stock


@pytest.mark.parametrize("declared", [False, True])
def test_h3_d07_only_declared_dialect_uses_selector(monkeypatch, declared):
    selected = []
    validator_for = support.validators.validator_for

    def track(schema, *args, **kwargs):
        if kwargs.get("default") is support.NodeSchemaValidator:
            selected.append(schema)
        return validator_for(schema, *args, **kwargs)

    monkeypatch.setattr(support.validators, "validator_for", track)
    schema = {"type": "object", "properties": {"rows": {
        "type": "array", "items": {"type": "object", "properties": {"id": {"type": "integer"}}}}}}
    if declared:
        resource = {"$id": "urn:h3:rows", "$schema": Draft202012Validator.META_SCHEMA["$id"],
                    "type": "array", "uniqueItems": True}
        schema["$defs"] = {"rows": resource}
        schema["properties"]["rows"] = {"$ref": "#/$defs/rows"}
    data = {"rows": [{"id": i} for i in range(32)]}
    assert object_output(data, schema) is data
    assert selected == ([resource] if declared else [])


@pytest.mark.parametrize("ending", ["ok", "backend_error", "invalid_output", "cancel"])
@run_async
async def test_h2_d01_model_redacted_only_at_public_result(tmp_path, monkeypatch, ending):
    label = "fixture-model-secret"
    ctx = context(tmp_path, backend="fixture", env=["LABEL"], output_schema={"required": ["answer"]})
    ctx.env["LABEL"] = label
    frame = {"type": "model", "model": label}
    final = SimpleNamespace(model=label, stdout="", stderr="", usage={},
                            exit_code=int(ending == "backend_error"),
                            summary="{}" if ending == "invalid_output" else '{"answer":1}')
    before = copy.deepcopy((ctx.params, frame, final))

    class Backend:
        META = {"no_tools_capable": True}

        async def run(self, task, cwd, env, *, no_tools, on_event, **kwargs):
            on_event(frame)
            if ending == "cancel":
                raise asyncio.CancelledError()
            return final

    calls = []
    redact = base.redact

    def observed(value, *args, **kwargs):
        calls.append(value)
        return redact(value, *args, **kwargs)

    monkeypatch.setattr(base, "redact", observed)
    monkeypatch.setattr(model, "plugin", lambda *_: Backend())
    if ending == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await model.run(ctx)
    else:
        result, _ = await model.run(ctx)
        assert result.get("error", {}).get("kind", result["status"]) == ending
        assert result["call"]["model"] == digest(label)
        validate("result", result)
    assert sum(item == label for item in calls) == 0
    assert sum(isinstance(item, dict) and "prompt_digest" in item for item in calls) == (ending != "cancel")
    assert json.loads((ctx.node_dir / "backend.jsonl").read_text())["model"] == digest(label)
    assert (ctx.params, frame, final) == before


@run_async
async def test_h2_e06_explicit_git_refs_keep_errors(project, monkeypatch):
    tree = await workspace.tree_hash(project)
    seen = []
    call_git = workspace.git

    async def tracked(path, *args, **kwargs):
        seen.append(args[0])
        return await call_git(path, *args, **kwargs)

    monkeypatch.setattr(workspace, "git", tracked)
    assert await workspace.changed_files(project, tree) == []
    assert "diff" not in seen
    for ref in (tree, "HEAD", "main"):
        seen.clear()
        assert await workspace.changed_files(project, ref, ref) == []
        assert seen == ["diff"]
    with pytest.raises(RuntimeFailure) as error:
        await workspace.changed_files(project, "a53f" * 10, "a53f" * 10)
    assert error.value.error["kind"] == "provider_error"
    assert seen == ["diff", "diff"]


@run_async
async def test_h2_b17_checks_merge_result_before_cas(project, monkeypatch):
    git(project, "branch", "side")
    (project / "target.txt").write_text("target")
    git(project, "add", ".")
    git(project, "commit", "-qm", "target only")
    git(project, "switch", "side")
    (project / "source.txt").write_text("source")
    git(project, "add", ".")
    git(project, "commit", "-qm", "source only")
    source = git(project, "rev-parse", "HEAD")
    source_tree = git(project, "rev-parse", "HEAD^{tree}")
    git(project, "switch", "main")
    seen = []
    call_git, check = workspace.git, workspace._check_publish_target

    async def tracked(path, *args, **kwargs):
        seen.append((args[0], None))
        return await call_git(path, *args, **kwargs)

    async def check_tree(path, tree, **kwargs):
        seen.append(("coverage", tree))
        return await check(path, tree, **kwargs)

    monkeypatch.setattr(workspace, "git", tracked)
    monkeypatch.setattr(workspace, "_check_publish_target", check_tree)
    published = await workspace.publish(project, source, "main", ff_only=False)
    coverage = ("coverage", published["tree"])
    assert published["tree"] != source_tree
    assert seen.index(("commit-tree", None)) < seen.index(coverage) < seen.index(("update-ref", None))
    assert seen.count(coverage) == 2  # CAS 前覆盖检查，CAS 后同步再检查
    assert (project / "target.txt").read_text() == "target"
    assert (project / "source.txt").read_text() == "source"
    description = Path(workspace.__file__).resolve().parents[3] / "docs/architecture/layers/runtime.md"
    assert "求出实际发布树后、更新目标引用前" in description.read_text()

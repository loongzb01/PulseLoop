"""Codex 底层 fast 开关（PULSELOOP_CODEX_FAST）离线测试：默认关闭、开启仅走 fast、严禁 ultrafast、rollout 事后核对。"""
import asyncio
import json
import sys
from pathlib import Path

import pytest

from pulseloop.runtime.backends.codex import CodexBackend, FAST_ENV, FAST_FLAGS
from pulseloop.runtime.support import RuntimeFailure


def _make_fake_codex(tmp_path, monkeypatch, *, rollout_tier="__unset__", record_path=None):
    """写一个假 codex：记录 argv 并按需写带 thread_settings_applied 的 rollout。"""
    record = record_path or (tmp_path / "argv.json")
    script = tmp_path / "fake-codex.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        f"pathlib.Path({str(record)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        "forked = len(sys.argv) > 2 and sys.argv[2] == 'fork'\n"
        "tid = 'forked-fast-session' if forked else 'fresh-fast-session'\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': tid}), flush=True)\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'OK'}}), flush=True)\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 2}}), flush=True)\n"
        "home = os.environ.get('CODEX_HOME')\n"
        f"tier_mode = {rollout_tier!r}\n"
        "if home:\n"
        "    day = pathlib.Path(home, 'sessions/2026/12/12')\n"
        "    day.mkdir(parents=True, exist_ok=True)\n"
        "    records = [\n"
        "        {'type': 'turn_context', 'payload': {'model': 'gpt-6.3-astra'}},\n"
        "    ]\n"
        "    if tier_mode != '__unset__':\n"
        "        records.append({'type': 'event_msg', 'payload': {\n"
        "            'type': 'thread_settings_applied',\n"
        "            'thread_settings': {'model': 'gpt-6.3-astra', 'service_tier': tier_mode},\n"
        "        }})\n"
        "    records.append({'type': 'event_msg', 'payload': {\n"
        "        'type': 'token_count',\n"
        "        'info': {\n"
        "            'total_token_usage': {'input_tokens': 10, 'cached_input_tokens': 0, 'cache_write_input_tokens': 0, 'output_tokens': 2},\n"
        "            'last_token_usage': {'input_tokens': 10, 'cached_input_tokens': 0, 'cache_write_input_tokens': 0, 'output_tokens': 2},\n"
        "        },\n"
        "    }})\n"
        "    day.joinpath(f'rollout-2026-12-12T00-00-00-{tid}.jsonl').write_text(\n"
        "        ''.join(json.dumps(r) + '\\n' for r in records)\n"
        "    )\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PULSELOOP_CODEX", str(script))
    return record


def _flag_pairs(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag and i + 1 < len(argv)]


def test_codex_fast_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv(FAST_ENV, raising=False)
    record = _make_fake_codex(tmp_path, monkeypatch)
    result = asyncio.run(CodexBackend().run("hi", tmp_path, {}))
    assert result.exit_code == 0
    argv = json.loads(record.read_text())
    assert "fast_mode" not in _flag_pairs(argv, "--enable")
    assert "ultrafast_mode" not in _flag_pairs(argv, "--disable")
    assert not any(c.startswith("service_tier=") for c in _flag_pairs(argv, "-c"))


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " yes ", "on", "fast", "priority"])
def test_codex_fast_enabled_via_host_env(tmp_path, monkeypatch, raw):
    monkeypatch.setenv(FAST_ENV, raw)
    codex_home = tmp_path / "codex-home"
    record = _make_fake_codex(tmp_path, monkeypatch, rollout_tier="priority")
    seen = []
    result = asyncio.run(CodexBackend().run("hi", tmp_path, {"CODEX_HOME": str(codex_home)}, on_event=seen.append))
    assert result.exit_code == 0
    assert result.model == "gpt-6.3-astra"
    argv = json.loads(record.read_text())
    assert "fast_mode" in _flag_pairs(argv, "--enable")
    assert "ultrafast_mode" in _flag_pairs(argv, "--disable")
    assert 'service_tier="fast"' in _flag_pairs(argv, "-c")
    assert not any("ultrafast" in c for c in _flag_pairs(argv, "-c"))
    assert not any(e.get("type") == "warning" for e in seen)


@pytest.mark.parametrize("raw", ["", "0", "false", "NO", "off", "default", "standard", "normal"])
def test_codex_fast_explicit_off_values(tmp_path, monkeypatch, raw):
    monkeypatch.setenv(FAST_ENV, raw)
    record = _make_fake_codex(tmp_path, monkeypatch)
    asyncio.run(CodexBackend().run("hi", tmp_path, {}))
    argv = json.loads(record.read_text())
    assert not any(c.startswith("service_tier=") for c in _flag_pairs(argv, "-c"))
    assert "fast_mode" not in _flag_pairs(argv, "--enable")


@pytest.mark.parametrize("kwargs", [
    {"session_id": "parent-session"},
    {"read_only": True},
    {"no_tools": True},
    {"effort": "high", "model": "gpt-6.3-astra"},
    {"session_id": "parent-session", "read_only": True, "effort": "medium"},
])
def test_codex_fast_applies_to_fork_readonly_notools_and_effort(tmp_path, monkeypatch, kwargs):
    monkeypatch.setenv(FAST_ENV, "1")
    record = _make_fake_codex(tmp_path, monkeypatch)
    result = asyncio.run(CodexBackend().run("hi", tmp_path, {}, **kwargs))
    assert result.exit_code == 0
    argv = json.loads(record.read_text())
    for flag, val in zip(FAST_FLAGS[0::2], FAST_FLAGS[1::2]):
        assert val in _flag_pairs(argv, flag), argv
    if "effort" in kwargs:
        assert f'model_reasoning_effort="{kwargs["effort"]}"' in _flag_pairs(argv, "-c")


def test_codex_fast_node_env_overrides_host_env(tmp_path, monkeypatch):
    monkeypatch.setenv(FAST_ENV, "1")
    record = _make_fake_codex(tmp_path, monkeypatch)
    asyncio.run(CodexBackend().run("hi", tmp_path, {FAST_ENV: "0"}))
    argv_off = json.loads(record.read_text())
    assert not any(c.startswith("service_tier=") for c in _flag_pairs(argv_off, "-c"))

    asyncio.run(CodexBackend().run("hi", tmp_path, {FAST_ENV: ""}))
    argv_empty = json.loads(record.read_text())
    assert not any(c.startswith("service_tier=") for c in _flag_pairs(argv_empty, "-c"))

    monkeypatch.setenv(FAST_ENV, "0")
    asyncio.run(CodexBackend().run("hi", tmp_path, {FAST_ENV: "fast"}))
    argv_on = json.loads(record.read_text())
    assert 'service_tier="fast"' in _flag_pairs(argv_on, "-c")
    assert "ultrafast_mode" in _flag_pairs(argv_on, "--disable")


@pytest.mark.parametrize("raw", ["ultrafast", "ULTRAFAST", "ultra-fast", "ultra_fast", "ultra fast"])
def test_codex_fast_rejects_ultrafast_before_spawn(tmp_path, monkeypatch, raw):
    monkeypatch.setenv("PULSELOOP_CODEX", "/nonexistent-codex-binary")
    monkeypatch.setenv(FAST_ENV, raw)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(CodexBackend().run("hi", tmp_path, {}))
    assert caught.value.error["kind"] == "backend_error"
    assert "ultrafast" in caught.value.error["message"]


@pytest.mark.parametrize("raw", ["flex", "turbo", "2", "speed"])
def test_codex_fast_rejects_unknown_value_before_spawn(tmp_path, monkeypatch, raw):
    monkeypatch.setenv("PULSELOOP_CODEX", "/nonexistent-codex-binary")
    monkeypatch.setenv(FAST_ENV, raw)
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(CodexBackend().run("hi", tmp_path, {}))
    assert caught.value.error["kind"] == "backend_error"
    assert FAST_ENV in caught.value.error["message"]


@pytest.mark.parametrize("fast_val", [None, "1"])
def test_codex_rollout_rejects_ultrafast_applied(tmp_path, monkeypatch, fast_val):
    if fast_val is None:
        monkeypatch.delenv(FAST_ENV, raising=False)
    else:
        monkeypatch.setenv(FAST_ENV, fast_val)
    codex_home = tmp_path / "codex-home"
    _make_fake_codex(tmp_path, monkeypatch, rollout_tier="ultrafast")
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(CodexBackend().run("hi", tmp_path, {"CODEX_HOME": str(codex_home)}))
    assert caught.value.error["kind"] == "backend_error"
    assert "ultrafast" in caught.value.error["message"]


def test_codex_fast_warns_when_rollout_falls_back_to_default(tmp_path, monkeypatch):
    monkeypatch.setenv(FAST_ENV, "1")
    codex_home = tmp_path / "codex-home"
    _make_fake_codex(tmp_path, monkeypatch, rollout_tier=None)
    seen = []
    result = asyncio.run(CodexBackend().run("hi", tmp_path, {"CODEX_HOME": str(codex_home)}, on_event=seen.append))
    assert result.exit_code == 0
    warnings = [e["message"] for e in seen if e.get("type") == "warning"]
    assert any("service_tier=default" in msg for msg in warnings), seen

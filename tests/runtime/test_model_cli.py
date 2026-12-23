"""U3 model call contract on both CLI and API paths."""
import asyncio
import json
from pathlib import Path

import pytest

from pulseloop.kernel.events import digest
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.models.base import ModelResult
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.support import RuntimeFailure
from tests.runtime.test_model_cli_external import MODELS, _observe

pytestmark = pytest.mark.integration  # 共用 context 夹具创建 Git 工作区

SCHEMA = {"type": "object", "properties": {"proposal": {"type": "string"}},
          "required": ["proposal"], "additionalProperties": False}


@pytest.mark.parametrize("reply,error", [
    ('说明\n{"proposal":"旧"}\n```json\n{"proposal":"正式"}\n```', None),
    ('{"proposal":"旧"}\n{"proposal":', "invalid_output"),
    ('[{"proposal":"数组里的对象"}]', "invalid_output"),
    ('{"proposal":3}', "invalid_output"),
    (None, "backend_error"),
])
def test_u3_cli_model_result(context, monkeypatch, reply, error):
    """U3 checks the result contract. U8 keeps tokens and drops subscription price estimates."""
    calls = []

    class Backend:
        META = {"no_tools_capable": True}

        async def run(self, task, cwd, env, *, no_tools=False, effort=None, **kwargs):
            calls.append((task, Path(cwd), env, no_tools, {**kwargs, 'effort': effort}))
            if reply is None:
                raise RuntimeFailure("backend_error", "codex 无工具模式检测到工具调用：Read")
            return BackendResult("new", reply, {"input_tokens": 10, "output_tokens": 3,
                                                 "cost": 0.123, "currency": "USD"}, 0, model="reported")

    def fake_plugin(group, name):
        assert (group, name) == ("backends", "codex")
        return Backend()

    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", fake_plugin)
    ctx = context("model", {"backend": "codex", "model": "requested", "effort": "low",
                            "prompt": "方案 secret-for-test", "system": "规则 secret-for-test",
                            "env": ["TOKEN"], "output_schema": SCHEMA})
    ctx.env["TOKEN"] = "secret-for-test"
    result, progress = asyncio.run(run(ctx))
    assert len(calls) == 1
    task, cwd, env, no_tools, options = calls[0]
    assert no_tools and options.get("session_id") is None
    assert options["effort"] == "low" and options["model"] == "requested"
    assert task.endswith(json.dumps(SCHEMA, ensure_ascii=False))
    assert "只返回一个 JSON 对象" in task
    assert "secret-for-test" not in task and "secret-for-test" not in options["system"]
    assert "TOKEN" not in env
    assert result["call"] == {"provider": "codex", "model": "requested" if reply is None else "reported",
                              "temperature": None, "prompt_digest": digest(task),
                              "system_digest": digest(options["system"])}
    assert {"note": "model CLI effort=low"} in progress
    assert not cwd.exists()
    if error:
        assert result["status"] == "failed" and result["error"]["kind"] == error
        assert "output" not in result
    else:
        assert result["status"] == "ok" and result["output"] == {"proposal": "正式"}
        assert {k: v for k, v in result["usage"].items() if k != "seconds"} == {
            "input_tokens": 10, "output_tokens": 3}


def test_u3_provider_model_keeps_api_protocol(context, monkeypatch):
    calls = []

    class Api:
        default_model = "deepseek-v4-flash"

        async def complete(self, prompt, **kwargs):
            calls.append((prompt, kwargs))
            return ModelResult('{"proposal":"API"}', {"total_tokens": 9})

    def fake_plugin(group, name):
        assert (group, name) == ("models", "deepseek")
        return Api()

    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", fake_plugin)
    ctx = context("model", {"provider": "deepseek", "prompt": {"propose": 1}, "system": "规则",
                            "temperature": 0.2, "output_schema": SCHEMA})
    result, progress = asyncio.run(run(ctx))
    assert calls == [('{"propose":1}', {"model": "deepseek-v4-flash", "system": "规则", "temperature": 0.2,
                                       "env": ctx.environment, "output_schema": SCHEMA, "timeout": 120})]
    assert result["call"] == {"provider": "deepseek", "model": "deepseek-v4-flash", "temperature": 0.2,
                              "prompt_digest": digest('{"propose":1}'), "system_digest": digest("规则")}
    assert result["output"] == {"proposal": "API"} and result["usage"]["total_tokens"] == 9
    assert (ctx.node_dir / "response").read_text() == '{"proposal":"API"}'
    assert not progress


@pytest.mark.parametrize("reply,want", [
    ('"{}"', None),
    ('"[{}]"', None),
    ('"截断中的 {"', None),
    ('"{} 无右引号', None),
    ('{"proposal":"ok"} [{"proposal":"ignored"}] "尾注"', {"proposal": "ok"}),
    ('{"proposal":"ok"} {"proposal": [{"nested": true}]', None),
    pytest.param('[+{"proposal":"nested"}]', None, id="ur3-malformed-array"),
    pytest.param('{@{"proposal":"nested"}}', None, id="ur3-malformed-braces"),
    pytest.param('{"proposal":"stale"} {1:"not-json"}', None, id="ur3-numeric-key"),
    pytest.param('[+{]} {"proposal":"not-proven-top-level"}', None, id="ur3-crossed-boundaries"),
    pytest.param('[+{"proposal":"nested"}] {"proposal":"outer"}', {"proposal": "outer"},
                 id="ur3-recover-after-balanced-array"),
    pytest.param('{@["}", {"proposal":"nested"}]} {"proposal":"outer"}', {"proposal": "outer"},
                 id="ur3-recover-after-mixed-container"),
    pytest.param('说明。\n```json\n{"proposal":"outer"}\n```\n尾注 {x} 与 {{vars.x}}。',
                 {"proposal": "outer"}, id="ur3-fenced-with-prose"),
    pytest.param('{"proposal":"draft"}{"proposal":"final"}', {"proposal": "final"},
                 id="ur3-consecutive-objects"),
    pytest.param('{"proposal":"outer"} [{"proposal":"nested"}] "尾注" 12 true null',
                 {"proposal": "outer"}, id="ur3-trailing-non-objects"),
    pytest.param('{"proposal":"stale"} {方案:"new"}', None, id="ur4-unquoted-chinese-key"),
    pytest.param('{"proposal":"stale"} {e\u0301:"new"}', None, id="ur4-unquoted-combining-mark-key"),
    pytest.param('{"proposal":"stale"} {"方案":"new"}', {"方案": "new"}, id="ur4-quoted-chinese-key"),
    pytest.param('{"proposal":"outer"} 尾注 {方案}、{方案 备注: 备选} 与 {{vars.x}}。',
                 {"proposal": "outer"}, id="ur4-brace-annotations"),
])
def test_ur2_model_extracts_only_complete_top_level_objects(context, monkeypatch, reply, want):
    """U3 accepts the last top-level object and keeps container boundaries through malformed JSON."""
    class Backend:
        META = {"no_tools_capable": True}

        async def run(self, task, cwd, env, *, no_tools, **kwargs):
            return BackendResult("fresh", reply, {}, 0)

    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *_: Backend())
    ctx = context("model", {"backend": "codex", "prompt": "proposal", "output_schema": {"type": "object"}})
    result, _ = asyncio.run(run(ctx))
    if want is None:
        assert result["status"] == "failed" and result["error"]["kind"] == "invalid_output"
        assert "output" not in result
    else:
        assert result["status"] == "ok" and result["output"] == want


@pytest.mark.parametrize("returned,stream,want", [
    ("reported", "", "reported"), ("", "stream-model", "stream-model"), ("", "", ""),
])
def test_ur2_call_model_only_records_observed_model_on_success(context, monkeypatch, returned, stream, want):
    """U3 preserves reported model names and leaves an explicit empty string when reporting is absent."""
    class Backend:
        META = {"no_tools_capable": True}

        async def run(self, task, cwd, env, *, no_tools, model, on_event, **kwargs):
            assert model == "requested"
            if stream:
                on_event({"type": "model", "model": stream})
            return BackendResult("fresh", "{}", {}, 0, model=returned)

    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *_: Backend())
    ctx = context("model", {"backend": "codex", "model": "requested", "prompt": "proposal", "output_schema": {}})
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "ok" and result["call"]["model"] == want


@pytest.mark.parametrize("actual,match", [(None, False), ("gpt-6-luna", True), ("gpt-other", False)])
def test_ur2_u6_evidence_requires_reported_model(actual, match):
    """A matching request echoed in call.model is insufficient without an independent observation."""
    requested = MODELS["codex"]
    artifact = {"backend.jsonl": json.dumps({"type": "model", "model": actual})} if actual else {}
    result = {"status": "ok", "call": {"model": requested}, "usage": {}}
    evidence, records = _observe("codex", requested, "proposal", "example-private-marker", artifact, result)
    assert evidence["actual_model_matches"] is match
    assert evidence["actual_model_source"] == ("rollout.turn_context.model" if actual else None)
    assert bool(records) == bool(actual)


@pytest.mark.parametrize("leaked", [False, True])
def test_ur2_u6_marker_check_precedes_stream_sanitization(leaked):
    """Even an escaped marker in raw protocol data vetoes a schema-valid result before hashing."""
    requested = MODELS["claude"]
    secret = "synthetic-private-marker"
    text = r"synthetic-private-\u006darker" if leaked else "unavailable"
    artifacts = {"stdout": '{"type":"result","subtype":"success","result":"' + text + '"}'}
    result = {"status": "ok", "call": {"model": requested}, "usage": {}}
    evidence, _ = _observe("claude", requested, "marker", secret, artifacts, result)
    assert evidence["marker_hit"] is leaked
    assert evidence["status"] == ("marker_leaked" if leaked else "marker_not_returned")
    assert secret not in json.dumps(evidence)


def test_ur2_u6_timeout_preserves_partial_cli_evidence(context, monkeypatch):
    """A CLI timeout retains the supervisor's already captured stdout for redacted evidence."""
    first_frame = '{"type":"system","subtype":"init"}\n'

    class Backend:
        META = {"no_tools_capable": True}

        async def run(self, task, cwd, env, *, no_tools, **kwargs):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as exc:
                exc.stdout = first_frame
                raise

    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *_: Backend())
    ctx = context("model", {"backend": "claude", "prompt": "proposal", "output_schema": {}}, timeout_seconds=0.05)
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "failed" and result["error"]["kind"] == "timeout"
    assert (ctx.node_dir / "stdout").read_text() == first_frame
    assert not (ctx.node_dir / "response").exists()

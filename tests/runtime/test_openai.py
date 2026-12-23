"""OpenAI Responses provider：本地假服务端与 httpx.MockTransport，不请求真实接口。"""
import asyncio
import json

import httpx
import pytest

from pulseloop.runtime.models.openai import OpenAIModel
from pulseloop.runtime.support import RuntimeFailure
from tests.runtime.test_nodes import checked

KEY = "sk-fake-openai-key-for-tests-0123456789"
SCHEMA = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


def reply(text='{"ok":true}', **extra):
    data = {"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-6.2-astra",
            "output": [{"type": "reasoning", "id": "rs_1", "summary": []},
                       {"type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": text, "annotations": []}]}],
            "usage": {"input_tokens": 93, "input_tokens_details": {"cached_tokens": 40},
                      "output_tokens": 22, "output_tokens_details": {"reasoning_tokens": 8}, "total_tokens": 115}}
    data.update(extra)
    return data


def mock(monkeypatch, handler):
    """所有 AsyncClient 换成走 handler 的 MockTransport；返回收到的请求列表。"""
    seen = []
    original = httpx.AsyncClient
    async def handle(request):
        seen.append(request)
        return handler(request)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handle)))
    return seen


def complete(**kwargs):
    return asyncio.run(OpenAIModel().complete("测试", env={"OPENAI_API_KEY": KEY}, **kwargs))


def test_local_http_request_shape_and_usage(monkeypatch):
    """真实异步 HTTP：路径、鉴权头、请求体只带官方对推理型号有效的参数。"""
    async def scenario():
        seen = []
        async def handle(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            size = int(next(line.split(b":", 1)[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:")))
            seen.append((head, json.loads(await reader.readexactly(size))))
            encoded = json.dumps(reply()).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                         + str(len(encoded)).encode() + b"\r\nConnection: close\r\n\r\n" + encoded)
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        monkeypatch.setenv("PULSELOOP_OPENAI_BASE_URL", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1")
        async with server:
            response = await OpenAIModel().complete("问题", env={"OPENAI_API_KEY": KEY}, system="系统说明", output_schema=SCHEMA)
        head, body = seen[0]
        assert head.startswith(b"POST /v1/responses HTTP/1.1")
        assert b"Authorization: Bearer " + KEY.encode() in head
        assert body["model"] == "gpt-6.2-astra"
        assert body["text"] == {"format": {"type": "json_object"}}
        assert body["store"] is False and body["stream"] is False
        for absent in ("temperature", "top_p", "reasoning", "max_output_tokens", "messages", "response_format"):
            assert absent not in body
        developer, user = body["input"]
        assert developer["role"] == "developer" and developer["content"].startswith("系统说明")
        assert "JSON" in developer["content"] and json.dumps(SCHEMA, ensure_ascii=False) in developer["content"]
        assert user == {"role": "user", "content": "问题"}
        assert json.loads(response.content) == {"ok": True}
        # cached_tokens → cache_read_tokens；reasoning_tokens 已计入 output_tokens，不另记；不估 cost
        assert response.usage == {"input_tokens": 93, "output_tokens": 22, "cache_read_tokens": 40, "total_tokens": 115}
        assert response.warnings == ()
    asyncio.run(scenario())


def test_text_pieces_are_joined_and_model_is_passed(monkeypatch):
    data = reply()
    data["output"][1]["content"] = [{"type": "output_text", "text": '{"ok":'}, {"type": "output_text", "text": "true}"}]
    seen = mock(monkeypatch, lambda request: httpx.Response(200, json=data))
    assert complete(model="gpt-6.2-astra").content == '{"ok":true}'
    assert json.loads(seen[0].content)["model"] == "gpt-6.2-astra"


@pytest.mark.parametrize("data, kind, words", [
    (reply(status="incomplete", incomplete_details={"reason": "max_output_tokens"}), "invalid_output", "max_output_tokens"),
    (reply(status="failed", error={"code": "server_error"}), "provider_error", "status=failed"),
    (reply(status="Bad status with spaces"), "provider_error", "响应未完成"),
    ({**reply(), "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "不行"}]}]}, "invalid_output", "拒绝"),
    ({**reply(), "output": [{"type": "reasoning", "summary": []}]}, "invalid_output", "没有 output_text"),
    ({**reply(), "output": {"type": "message"}}, "invalid_output", "output 列表"),
    ({**reply(), "output": [{"type": "message", "content": "x"}]}, "invalid_output", "content 须为列表"),
    ({**reply(), "output": [{"type": "message", "content": [{"type": "output_text", "text": 3}]}]}, "invalid_output", "须为文本"),
    ([], "invalid_output", "须为对象"),
])
def test_envelope_errors(monkeypatch, data, kind, words):
    mock(monkeypatch, lambda request: httpx.Response(200, json=data))
    with pytest.raises(RuntimeFailure) as caught:
        complete()
    assert caught.value.error["kind"] == kind and words in caught.value.error["message"]
    assert "spaces" not in caught.value.error["message"]   # 非标识符的状态不进消息


def test_non_json_body_is_invalid_output(monkeypatch):
    mock(monkeypatch, lambda request: httpx.Response(200, content=b"not-json"))
    with pytest.raises(RuntimeFailure) as caught:
        complete()
    assert caught.value.error["kind"] == "invalid_output"


def test_quota_and_rate_limit_carry_code_and_retry_after(monkeypatch):
    body = {"error": {"message": "You exceeded your current quota", "type": "insufficient_quota", "code": "credit_balance_exhausted"}}
    mock(monkeypatch, lambda request: httpx.Response(429, json=body, headers={"Retry-After": "30"}))
    with pytest.raises(RuntimeFailure) as caught:
        complete()
    error = caught.value.error
    assert error["kind"] == "quota_exhausted" and error["retry_after_seconds"] == 30 and "reset_at" in error
    assert "HTTP 429" in error["message"] and "credit_balance_exhausted" in error["message"]
    assert "exceeded" not in error["message"]


@pytest.mark.parametrize("status, body", [
    (401, {"error": {"message": f"Incorrect API key provided: {KEY[:8]}****{KEY[-4:]}", "type": "invalid_request_error",
                     "code": "invalid_api_key"}}),
    (404, {"error": {"message": "The model `x` does not exist", "type": "invalid_request_error", "code": "model_not_found"}}),
    (400, {"error": {"message": "Unsupported parameter", "type": "invalid_request_error", "code": None}}),
    (500, None),
])
def test_http_errors_name_status_and_code_but_not_message(monkeypatch, status, body):
    """error.message 可能回显部分密钥或提示词：只收状态码和标识符形状的 code/type。"""
    mock(monkeypatch, lambda request: httpx.Response(status, json=body) if body else httpx.Response(status, content=b"<html>"))
    with pytest.raises(RuntimeFailure) as caught:
        complete()
    error = caught.value.error
    assert error["kind"] == "provider_error" and f"HTTP {status}" in error["message"]
    if body:
        assert (body["error"]["code"] or body["error"]["type"]) in error["message"]
        assert body["error"]["message"] not in error["message"] and KEY[:8] not in error["message"]


def test_temperature_other_than_default_is_rejected_before_http(monkeypatch):
    seen = mock(monkeypatch, lambda request: httpx.Response(200, json=reply()))
    with pytest.raises(RuntimeFailure, match="temperature"):
        complete(temperature=0.2)
    assert seen == []
    complete(temperature=1)
    assert "temperature" not in json.loads(seen[0].content)


def test_key_only_from_node_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-use")
    seen = mock(monkeypatch, lambda request: httpx.Response(200, json=reply()))
    with pytest.raises(RuntimeFailure, match="未放行 OPENAI_API_KEY"):
        asyncio.run(OpenAIModel().complete("x", env={}))
    assert seen == []


@pytest.mark.parametrize("base", ["http://api.openai.com/v1", "ftp://x", "https://", "https://a b"])
def test_bad_base_url_names_variable_without_http(monkeypatch, base):
    monkeypatch.setenv("PULSELOOP_OPENAI_BASE_URL", base)
    seen = mock(monkeypatch, lambda request: httpx.Response(200, json=reply()))
    with pytest.raises(RuntimeFailure) as caught:
        complete()
    assert caught.value.error["kind"] == "provider_error"
    assert "PULSELOOP_OPENAI_BASE_URL" in caught.value.error["message"] and base not in caught.value.error["message"]
    assert seen == []


def test_bad_usage_is_normalized_with_warning(monkeypatch):
    replies = [reply(usage={"input_tokens": -1, "output_tokens": 5}), reply(usage="x")]
    mock(monkeypatch, lambda request: httpx.Response(200, json=replies.pop(0)))
    response = complete()
    assert response.usage == {"output_tokens": 5} and response.warnings
    response = complete()
    assert response.usage == {} and response.warnings


def test_model_node_uses_registered_provider_deadline_usage_and_redaction(context, monkeypatch):
    """经 entry point 找到 openai；节点期限进 httpx；用量记账；回答里回显的密钥被脱敏。"""
    timeouts = []
    def handle(request):
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(200, json=reply(json.dumps({"ok": True, "echo": KEY})))
    seen = mock(monkeypatch, handle)
    schema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}, "echo": {"type": "string"}}}
    ctx = context("model", {"provider": "openai", "model": "gpt-6.2-astra", "prompt": f"问题 {KEY}",
                            "output_schema": schema, "env": ["OPENAI_API_KEY"]}, timeout_seconds=300)
    ctx.env = {"OPENAI_API_KEY": KEY}
    result, _ = checked(ctx)
    assert result["status"] == "ok" and result["output"]["ok"] is True
    assert result["call"]["provider"] == "openai" and result["call"]["model"] == "gpt-6.2-astra"
    assert result["usage"]["input_tokens"] == 93 and "cost" not in result["usage"]
    assert all(value == 300 for value in timeouts[0].values())
    assert KEY not in json.loads(seen[0].content)["input"][1]["content"]   # 提示词先脱敏再发
    assert KEY not in json.dumps(result, ensure_ascii=False)
    for path in ctx.node_dir.rglob("*"):
        if path.is_file():
            assert KEY not in path.read_text(errors="replace")


def test_http_cancellation_closes_connection(monkeypatch):
    async def scenario():
        entered, closed = asyncio.Event(), asyncio.Event()
        async def handle(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            entered.set()
            await reader.read()
            closed.set()
            writer.close()
            await writer.wait_closed()
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        monkeypatch.setenv("PULSELOOP_OPENAI_BASE_URL", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        async with server:
            task = asyncio.create_task(OpenAIModel().complete("问题", env={"OPENAI_API_KEY": KEY}, timeout=180))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(closed.wait(), 2)
    asyncio.run(scenario())


def test_redirect_not_followed_and_proxy_env_ignored(monkeypatch):
    """302 不跟：只发一次请求，密钥不被带到别的主机；代理环境变量不读（trust_env=false）。"""
    created = []
    original = httpx.AsyncClient
    def client(**kwargs):
        created.append(kwargs)
        return original(**kwargs, transport=httpx.MockTransport(handle))
    seen = []
    def handle(request):
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://evil.example/steal"})
    monkeypatch.setattr(httpx, "AsyncClient", client)
    with pytest.raises(RuntimeFailure) as caught:
        complete()
    assert caught.value.error["kind"] == "provider_error" and "HTTP 302" in caught.value.error["message"]
    assert [str(r.url) for r in seen] == ["https://api.openai.com/v1/responses"]
    assert created[0]["follow_redirects"] is False and created[0]["trust_env"] is False


def test_402_is_quota(monkeypatch):
    mock(monkeypatch, lambda request: httpx.Response(402, json={"error": {"type": "insufficient_quota"}}))
    with pytest.raises(RuntimeFailure) as caught:
        complete()
    assert caught.value.error["kind"] == "quota_exhausted" and "insufficient_quota" in caught.value.error["message"]
    assert "retry_after_seconds" not in caught.value.error


@pytest.mark.parametrize("header, expected", [
    ("Wed, 21 Oct 2099 07:28:00 GMT", "2099-10-21T07:28:00Z"),
    ("Wed, 21 Oct 2099 07:28:00 -0000", None),      # 无时区（naive）的日期不猜
    ("soon", None),
])
def test_retry_after_http_date_forms(header, expected):
    from pulseloop.runtime.models.http import quota_details
    details = quota_details(httpx.Response(429, headers={"Retry-After": header}))
    if expected is None:
        assert details == {}
    else:
        assert details["reset_at"] == expected and details["retry_after_seconds"] > 0

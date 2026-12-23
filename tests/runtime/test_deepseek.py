"""本地 asyncio HTTP 服务器，验证真实异步 HTTP的协议。"""
import asyncio
import json

import pytest

from pulseloop.runtime.models.deepseek import DeepSeekModel
from pulseloop.runtime.support import RuntimeFailure


@pytest.mark.parametrize("case", ["success", "http_error", "invalid_json", "length"])
def test_local_http(monkeypatch, case):
    async def scenario():
        seen = []
        async def handle(reader, writer):
            headers = await reader.readuntil(b"\r\n\r\n")
            size = int(next(line.split(b":", 1)[1] for line in headers.split(b"\r\n") if line.lower().startswith(b"content-length:")))
            body = json.loads(await reader.readexactly(size))
            seen.append((headers, body))
            data = {"choices": [{"message": {"content": '{"ok":true}'}, "finish_reason": "length" if case == "length" else "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13, "prompt_cache_hit_tokens": 4}}
            encoded = b"not-json" if case == "invalid_json" else json.dumps(data).encode()
            status = b"500 Error" if case == "http_error" else b"200 OK"
            writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Type: application/json\r\nContent-Length: " + str(len(encoded)).encode() + b"\r\nConnection: close\r\n\r\n" + encoded)
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        monkeypatch.setenv("PULSELOOP_DEEPSEEK_BASE_URL", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        monkeypatch.setenv("PULSELOOP_DEEPSEEK_PRICING", '{"input":2,"output":4,"cache_read":1,"currency":"CNY"}')
        async with server:
            if case != "success":
                with pytest.raises(RuntimeFailure):
                    await DeepSeekModel().complete("测试", env={"DEEPSEEK_API_KEY": "fake-key"})
            else:
                response = await DeepSeekModel().complete("测试", env={"DEEPSEEK_API_KEY": "fake-key"}, output_schema={"type": "object"})
                assert json.loads(response.content) == {"ok": True}
                assert response.usage["total_tokens"] == 13
                assert response.usage["cost"] == pytest.approx(28 / 1_000_000)
                assert response.usage["currency"] == "CNY"
        assert b"Authorization: Bearer fake-key" in seen[0][0]
        assert seen[0][1]["response_format"] == {"type": "json_object"}
        assert "JSON" in seen[0][1]["messages"][0]["content"]
    asyncio.run(scenario())


def test_key_not_read_directly(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "must-not-use")
    with pytest.raises(RuntimeFailure, match="未放行"):
        asyncio.run(DeepSeekModel().complete("x", env={}))


def test_node_timeout_over_120_reaches_httpx(context, monkeypatch):
    import httpx
    from tests.runtime.test_nodes import checked
    original = httpx.AsyncClient
    seen = []
    async def handle(request):
        seen.append(request.extensions['timeout'])
        body = json.loads(request.content)
        assert body['model'] == DeepSeekModel.default_model
        return httpx.Response(200, json={'choices': [{'message': {'content': '{}'}, 'finish_reason': 'stop'}]})
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handle)))
    ctx = context('model', {'prompt': '问题', 'output_schema': {}, 'env': ['DEEPSEEK_API_KEY']}, timeout_seconds=180)
    ctx.env = {'DEEPSEEK_API_KEY': 'fake-key'}
    assert checked(ctx)[0]['status'] == 'ok'
    assert all(value == 180 for value in seen[0].values())


def test_http_cancellation_closes_connection(monkeypatch):
    async def scenario():
        entered, closed = asyncio.Event(), asyncio.Event()
        async def handle(reader, writer):
            await reader.readuntil(b'\r\n\r\n')
            entered.set()
            await reader.read()
            closed.set()
            writer.close()
            await writer.wait_closed()
        server = await asyncio.start_server(handle, '127.0.0.1', 0)
        monkeypatch.setenv('PULSELOOP_DEEPSEEK_BASE_URL', f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}')
        async with server:
            task = asyncio.create_task(DeepSeekModel().complete('问题', env={'DEEPSEEK_API_KEY': 'fake-key'}, timeout=180))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(closed.wait(), 2)
    asyncio.run(scenario())

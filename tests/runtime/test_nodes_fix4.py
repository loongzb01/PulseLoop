"""L 线 L1/L3/L5/L6/L7/L8：API 与 JSON 通道离线回归。"""
import asyncio
import io
import json
import sys

import httpx
import pytest

from pulseloop.runtime.channels.stdout import StdoutChannel
from pulseloop.runtime.models.deepseek import DeepSeekModel
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.support import RuntimeFailure


@pytest.fixture
def api(monkeypatch):
    """真实 httpx 客户端 + 内存传输，捕获请求；不会连外网。"""
    monkeypatch.setenv('PULSELOOP_DEEPSEEK_BASE_URL', 'https://fake.invalid/v1')
    monkeypatch.delenv('PULSELOOP_DEEPSEEK_PRICING', raising=False)
    original = httpx.AsyncClient
    seen = []
    response = {'status': 200, 'body': {'choices': [{'message': {'content': '{"answer":42}'}}]}}

    def handle(request):
        seen.append(request)
        return httpx.Response(response['status'], content=json.dumps(response['body']).encode(), headers=response.get('headers'))

    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(**kw, transport=httpx.MockTransport(handle)))
    return response, seen


def complete():
    return asyncio.run(DeepSeekModel().complete('probe', env={'DEEPSEEK_API_KEY': 'fake'}))


@pytest.mark.parametrize('status', [400, 401, 402, 429, 500, 503])
def test_l1_http_quota_classification(api, status):
    response, seen = api
    response.update(status=status, body={'error': {'message': 'quota'}}, headers={'Retry-After': '12'})
    with pytest.raises(RuntimeFailure) as caught:
        complete()
    assert caught.value.error['kind'] == ('quota_exhausted' if status in (402, 429) else 'provider_error')
    if status in (402, 429):
        assert caught.value.error['retry_after_seconds'] == 12
        assert caught.value.error['reset_at'].endswith('Z')
    assert len(seen) == 1


@pytest.mark.parametrize('usage', [None, [], 'bad', {'prompt_tokens': '100', 'completion_tokens': 10},
                                  {'prompt_tokens': False, 'completion_tokens': -2, 'total_tokens': float('inf')}])
@pytest.mark.parametrize('priced', [False, True])
def test_l3_usage_normalized_before_pricing(api, context, monkeypatch, usage, priced):
    response, seen = api
    response['body']['usage'] = usage
    if priced:
        monkeypatch.setenv('PULSELOOP_DEEPSEEK_PRICING', '{"input":1,"output":2,"currency":"USD"}')
    ctx = context('model', {'provider': 'deepseek', 'prompt': 'probe', 'output_schema': {}, 'env': ['DEEPSEEK_API_KEY']})
    ctx.env = {'DEEPSEEK_API_KEY': 'fake'}
    result, progress = asyncio.run(run(ctx))
    assert result['status'] == 'ok' and result['output'] == {'answer': 42}
    assert any('usage' in p.get('note', '') for p in progress)
    assert 'input_tokens' not in result['usage']
    if priced and isinstance(usage, dict) and usage.get('completion_tokens') == 10:
        assert result['usage']['cost'] == pytest.approx(20 / 1_000_000)
    assert len(seen) == 1


@pytest.mark.parametrize('config', ['x', '[]', 'null', '{}', '{"input":-1,"output":2,"currency":"USD"}',
    '{"input":1,"output":2,"cache_read":-1,"currency":"USD"}',
    '{"input":true,"output":2,"currency":"USD"}', '{"input":1,"output":2,"currency":"usd"}',
    '{"input":NaN,"output":2,"currency":"USD"}'])
def test_l7_bad_pricing_prevents_http(api, monkeypatch, config):
    monkeypatch.setenv('PULSELOOP_DEEPSEEK_PRICING', config)
    with pytest.raises(RuntimeFailure) as caught:
        complete()
    assert caught.value.error['kind'] == 'provider_error'
    assert 'PULSELOOP_DEEPSEEK_PRICING' in str(caught.value)
    assert api[1] == []


@pytest.mark.parametrize('url', ['not a url', 'http://[', 'https://', 'ftp://example.invalid',
                                 'http://example.invalid', 'https://bad host', 'https://host:bad'])
def test_l7_bad_url_prevents_http(api, monkeypatch, url):
    monkeypatch.setenv('PULSELOOP_DEEPSEEK_BASE_URL', url)
    with pytest.raises(RuntimeFailure) as caught:
        complete()
    assert caught.value.error['kind'] == 'provider_error'
    assert 'PULSELOOP_DEEPSEEK_BASE_URL' in str(caught.value)
    assert api[1] == []


@pytest.mark.parametrize('body', [None, [], {}, {'choices': []}, {'choices': None}, {'choices': [None]},
                                 {'choices': [{}]}, {'choices': [{'message': None}]},
                                 {'choices': [{'message': {}}]}, {'choices': [{'message': {'content': None}}]}])
def test_l8_bad_envelope_is_invalid_output(api, body):
    api[0]['body'] = body
    with pytest.raises(RuntimeFailure) as caught:
        complete()
    assert caught.value.error['kind'] == 'invalid_output'
    assert not any(name in str(caught.value) for name in ('IndexError', 'KeyError', 'TypeError', 'AttributeError'))
    assert len(api[1]) == 1


def test_l5_default_notification_uses_stderr(monkeypatch):
    stdout, stderr, explicit = io.StringIO(), io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, 'stdout', stdout)
    monkeypatch.setattr(sys, 'stderr', stderr)
    result = asyncio.run(StdoutChannel().send('notice', args={}, env={}))
    assert result == {'delivered': True, 'channel': 'stdout'}
    assert stdout.getvalue() == '' and stderr.getvalue() == 'notice\n'
    asyncio.run(StdoutChannel(explicit).send('custom', args={}, env={}))
    assert explicit.getvalue() == 'custom\n' and stderr.getvalue() == 'notice\n'


@pytest.mark.parametrize('kind', ['program', 'check'])
def test_l6_json_stdout_requires_utf8(context, kind):
    argv = [sys.executable, '-c', 'import os;os.write(1,b\'{"v":"\\xff"}\');os.write(2,b"\\xff")']
    params = {'argv': argv} if kind == 'program' else {'provider': 'script', 'args': {'argv': argv}}
    result, _ = asyncio.run(run(context(kind, params)))
    assert result['status'] == 'failed' and result['error']['kind'] == 'invalid_output'
    assert 'UTF-8' in result['error']['message']


def test_l6_valid_replacement_character_is_legal_json(context):
    argv = [sys.executable, '-c', 'print(\'{"v":"\\ufffd"}\')']
    result, _ = asyncio.run(run(context('program', {'argv': argv})))
    assert result['status'] == 'ok' and result['output'] == {'v': '\ufffd'}


def test_l4_host_definition_error_is_an_attempt_failure(context):
    ctx = context('program', {'argv': [sys.executable, '-c', 'print("{}")']})
    ctx.program_error = 'node_file schema invalid'
    result, _ = asyncio.run(run(ctx))
    assert result['status'] == 'failed' and result['error'] == {'kind': 'invalid_output', 'message': ctx.program_error}
    assert not (ctx.node_dir / 'process.json').exists()


def test_l3_oversized_usage_keeps_valid_model_output(api, context, monkeypatch):
    response, seen = api
    response['body']['choices'][0]['message']['content'] = '{}'
    response['body']['usage'] = {'prompt_tokens': 10**400, 'completion_tokens': 10}
    monkeypatch.setenv('PULSELOOP_DEEPSEEK_PRICING', '{"input":1,"output":2,"currency":"USD"}')
    ctx = context('model', {'provider': 'deepseek', 'prompt': 'probe', 'output_schema': {}, 'env': ['DEEPSEEK_API_KEY']})
    ctx.env = {'DEEPSEEK_API_KEY': 'fake'}
    result, progress = asyncio.run(run(ctx))
    assert result['status'] == 'ok' and result['output'] == {}
    assert 'input_tokens' not in result['usage']
    assert result['usage']['output_tokens'] == 10
    assert result['usage']['cost'] == pytest.approx(20 / 1_000_000)
    assert any('丢弃无效数值' in event.get('note', '') for event in progress)
    assert len(seen) == 1

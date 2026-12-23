"""N4/A3 回归：仅用合成秘密、真实子进程与离线插件。"""
import asyncio
import json
import sys

import pytest

from pulseloop.kernel import template
from pulseloop.kernel.events import digest
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.models.base import ModelResult
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.support import redact

pytestmark = pytest.mark.integration
SECRET = 'AUDIT_FAKE_"slash\\_secret_中文'
LOWER = ''.join('\\u%04x' % ord(c) for c in SECRET)
UPPER = ''.join('\\u%04X' % ord(c) for c in SECRET)
MIXED = 'AUDIT_FAKE_' + ''.join('\\u%04x' % ord(c) for c in SECRET[11:])


VALUES = [(True, 'True'), (17, '17'), (2.5, '2.5'), ({'中文': [True, 3]}, '{"中文":[true,3]}')]


@pytest.mark.parametrize('value,expected', VALUES)
def test_notify_converts_expanded_values(context, capfd, value, expected):
    params = template.expand({'message': '{{inputs.a.delivered}}'}, {'inputs': {'a': {'delivered': value}}})
    ctx = context('notify', params)
    result, _ = asyncio.run(run(ctx))
    assert result['status'] == 'ok' and result['output']['delivered'] is True
    captured = capfd.readouterr()
    assert captured.err == expected + '\n'  # L5：默认通知输出口随裁定改到 stderr
    assert captured.out == ''
    assert ctx.params['message'] == value


@pytest.mark.parametrize('value,expected', VALUES)
@pytest.mark.parametrize('kind,transport', [('model', 'provider'), ('judge', 'provider'), ('judge', 'backend')])
def test_model_and_judge_convert_expanded_prompt(context, monkeypatch, value, expected, kind, transport):
    seen = []
    answer = {'verdict': 'pass', 'reasons': []}
    class Model:
        default_model = 'offline'
        async def complete(self, prompt, **kwargs):
            assert isinstance(prompt, str)
            seen.append(prompt)
            return ModelResult(answer, {})
    class Backend:
        async def run(self, prompt, *args, **kwargs):
            assert isinstance(prompt, str)
            seen.append(prompt)
            return BackendResult('judge', json.dumps(answer), {}, 0)
    monkeypatch.setattr('pulseloop.runtime.nodes.model.plugin', lambda *args: Model())
    monkeypatch.setattr('pulseloop.runtime.nodes.judge.plugin', lambda *args: Backend())
    params = template.expand({'prompt': '{{inputs.a.value}}'}, {'inputs': {'a': {'value': value}}})
    ctx = context(kind, {**params, transport: 'fake', 'output_schema': {}})
    result, _ = asyncio.run(run(ctx))
    assert result['status'] == 'ok'
    assert seen[0].split('\n任务变量：\n')[0] == expected
    assert result['call']['prompt_digest'] == digest(seen[0])
    assert ctx.params['prompt'] == value

"""提示内容和摘要身份：不请求真实模型。"""
import asyncio
import json
from dataclasses import replace

import pytest

from pulseloop.kernel.events import digest
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.models.base import ModelResult
from pulseloop.runtime.nodes.base import run

pytestmark = pytest.mark.integration


def test_agent_appends_feedback_and_keeps_session(context, monkeypatch):
    seen = []
    class Backend:
        async def run(self, task, *args, **kwargs):
            seen.append((task, kwargs['session_id']))
            return BackendResult('continued', '已修正', {}, 0)
    monkeypatch.setattr('pulseloop.runtime.nodes.agent.plugin', lambda *args: Backend())
    ctx = context('agent', {'task': '实现 power', 'session_from': 'plan'}, {'plan': {'session_id': 'same-session'}})
    ctx = replace(ctx, retry_note='缺少负指数测试')
    result, _ = asyncio.run(run(ctx))
    assert seen == [('实现 power\n缺少负指数测试\n最近一次的改动已撤回，工作区是它开始前的样子，请避开这些问题重新做', 'same-session')]   # note 原样一段，runtime 不再说"上一次"（M9）
    assert result['call']['prompt_digest'] == digest(seen[0][0])
    assert ctx.params['task'] == '实现 power'


@pytest.mark.parametrize('transport', ['provider', 'backend'])
def test_judge_prompt_contains_vars_summaries_then_real_diff(context, monkeypatch, transport):
    seen = []
    class Backend:
        async def run(self, prompt, *args, **kwargs):
            seen.append(prompt)
            return BackendResult('judge', '{"verdict":"pass","reasons":[]}', {}, 0)
    class Model:
        default_model = 'offline'
        async def complete(self, prompt, **kwargs):
            seen.append(prompt)
            return ModelResult({'verdict': 'pass', 'reasons': []}, {})
    monkeypatch.setattr('pulseloop.runtime.nodes.judge.plugin', lambda *args: Backend())
    monkeypatch.setattr('pulseloop.runtime.nodes.model.plugin', lambda *args: Model())
    ctx = replace(context('judge', {'prompt': '审阅', transport: 'fake'}, {'tests': {'status': 'pass', 'findings': []}}),
                  vars={'task': '新增 power', 'count': 2}, agent_summaries={'engineer': '实现幂函数并补测'})
    (ctx.workspace / 'base.txt').write_text('changed\n')
    result, _ = asyncio.run(run(ctx))
    assert result['status'] == 'ok'
    prompt = seen[0]
    assert json.dumps(ctx.vars, ensure_ascii=False) in prompt
    assert json.dumps(ctx.agent_summaries, ensure_ascii=False) in prompt
    if transport == 'provider':
        assert prompt.index('新增 power') < prompt.index('实现幂函数并补测') < prompt.index('diff --git')
        assert '+changed' in prompt
    else:  # CLI 型 judge 自己看工作区，diff 不进 argv（I8）
        assert prompt.index('新增 power') < prompt.index('实现幂函数并补测') < prompt.index('基线树')
        assert 'diff --git' not in prompt and '+changed' not in prompt
    assert result['call']['prompt_digest'] == digest(prompt)

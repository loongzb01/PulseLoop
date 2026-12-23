"""T2/T3：真实公开入口与离线运行器；不调用模型。"""
import asyncio
import json
import os
from pathlib import Path
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from pulseloop.interfaces import cli as C
from pulseloop.interfaces.mcp import create_server
from pulseloop.services import detach
from pulseloop.kernel.state import ReduceError, TerminalError
from pulseloop.services.run import RunOptions, run
from pulseloop.services.inspect import inspect
from pulseloop.services.progress import HANDOFF, progress
from tests.services.services_helpers import repo, EMIT  # noqa: F401

pytestmark = pytest.mark.integration

INJECT = '''import os
if os.environ.get("PL_T2_FAULT"):
    import pulseloop.services.run as r
    async def boom(*args, **kwargs):
        raise LookupError("t2-internal")
    if os.environ["PL_T2_FAULT"] == "early":
        r.run = boom
        import pulseloop.services.resume as resume_module
        resume_module.resume = boom
    elif os.environ["PL_T2_FAULT"] == "handoff":
        import pulseloop.services.resume as resume_module
        resume_module._finish_answer = boom
    else:
        r.Runner._finish_node = boom
'''

def inject(tmp_path, monkeypatch, mode):
    folder = tmp_path / 'inject'
    folder.mkdir(exist_ok=True)
    (folder / 'sitecustomize.py').write_text(INJECT)
    monkeypatch.setenv('PL_T2_FAULT', mode)
    monkeypatch.setenv('PYTHONPATH', str(folder) + os.pathsep + os.environ.get('PYTHONPATH', ''))
    # 等到结果行落盘才检查已退出运行器的响应；不改任何 Git/节点执行路径。
    original = detach.until_stop
    async def finished(run_dir, since, wait, sp=None, **kw):
        return await original(run_dir, since, 20, sp, **kw)
    monkeypatch.setattr(detach, 'until_stop', finished)

def definition(tmp_path, gate=False):
    loop = {'schema': 'pulseloop.loop/2', 'name': 'smallfix5', 'edges': [],
            'nodes': {'step': {'kind': 'program', 'timeout_seconds': 30, 'params': {'argv': ['python3', EMIT], 'args': {'outputs': [{'ok': 1}]}}}}}
    if gate:
        loop['nodes']['approval'] = {'kind': 'gate', 'timeout_seconds': 30, 'params': {'mode': 'human', 'prompt': 'continue?'}}
        loop['edges'] = [{'from': 'approval', 'to': 'step'}]
    path = tmp_path / 'loop.json'
    path.write_text(json.dumps(loop))
    return path

def entry(api, capsys, name, **kw):
    if api in ('cli', 'front'):
        args = [name]
        if name == 'resume':
            args.append(str(kw.pop('run_dir')))
        for k, v in kw.items():
            args.extend(['--' + k.replace('_', '-'), str(v)])
        code = C.main([*args, *(['--detach'] if api == 'cli' else [])])
        response = json.loads(capsys.readouterr().out)
        assert code == (0 if response['ok'] else 2 if response['errors'][0]['code'] == 'EXCEPTION' else 1)
        return response
    async def call():
        async with create_connected_server_and_client_session(create_server()) as session:
            result = await session.call_tool(name, {**{k: str(v) for k,v in kw.items()}, 'wait': 20})
            assert not result.isError
            return json.loads(result.content[0].text)
    return asyncio.run(call())

@pytest.mark.parametrize('api', ['cli', 'mcp'])
@pytest.mark.parametrize('mode', ['late', 'early'])
def test_t2_run_internal_exception_uses_only_new_log_events(tmp_path, repo, monkeypatch, capsys, api, mode):
    path = definition(tmp_path)
    inject(tmp_path, monkeypatch, mode)
    got = entry(api, capsys, 'run', loop=path, repo=repo, run_root=tmp_path/'runs', run_id='r1')
    if mode == 'early':
        assert got['ok'] is False
        assert got['errors'] == [{'code': 'EXCEPTION', 'message': 'LookupError: t2-internal', 'at': '', 'fix': ''}]
    else:
        assert got['ok'] is True, got
        p = progress(got['result']['run_dir'])
        assert got['result']['status'] == p['status'] == 'failure'
        assert 'unrecoverable' in (Path(got['result']['run_dir']) / 'events.jsonl').read_text()
        assert got['next']
        assert 'LookupError: t2-internal' in got['result']['warning']
        assert str(Path(got['result']['run_dir'])/'runner.log') in got['result']['warning']

@pytest.mark.parametrize('api', ['cli', 'mcp'])
@pytest.mark.parametrize('mode', ['early', 'late', 'handoff'])
def test_t2_resume_answer_is_not_a_runner_event(tmp_path, repo, monkeypatch, capsys, api, mode):
    path = definition(tmp_path, gate=True)
    out = asyncio.run(run(path, RunOptions(repo=repo, run_root=tmp_path/'runs', run_id='r1')))
    assert out.status == 'paused'
    before = progress(out.run_dir)['seq']
    inject(tmp_path, monkeypatch, mode)
    got = entry(api, capsys, 'resume', run_dir=out.run_dir, action='approve', by='test')
    p = progress(out.run_dir)
    assert p['seq'] > before  # 人工回答已经落盘
    if mode == 'early':
        assert p['seq'] == before + 1
        assert got['ok'] is False
        assert got['errors'] == [{'code': 'EXCEPTION', 'message': 'LookupError: t2-internal', 'at': '', 'fix': ''}]
    else:
        assert got['ok'] is True, got
        if mode == 'handoff':
            # F-05：回答已落盘、运行器未接手是 running（同一个说法），回答记录在折叠后的暂停里
            assert p['status'] == 'running' and p['pause'] is None and HANDOFF in p['tail'][-1]
            assert asyncio.run(inspect(out.run_dir)).data['summary']['pause']['answer'] == 'approve'
            assert got['result']['status'] == 'running'
            assert got['next'][0]['command'].startswith('resume ')
        else:
            assert got['result']['status'] == p['status'] == 'failure'
        assert got['next'] and 'LookupError' in got['result']['warning'] and 'runner.log' in got['result']['warning']


@pytest.mark.parametrize('api', ['front', 'cli', 'mcp'])
@pytest.mark.parametrize('error_type', [ValueError, ReduceError, TerminalError])
def test_t3_internal_value_error_is_exception(tmp_path, repo, monkeypatch, capsys, api, error_type):
    import pulseloop.services.resume as service
    path = definition(tmp_path, gate=True)
    out = asyncio.run(run(path, RunOptions(repo=repo, run_root=tmp_path/'runs', run_id='r1')))
    assert out.status == 'paused'
    async def boom(*args, **kwargs):
        raise error_type('t3-internal')
    # 前台直接调 resume，两个后台门先调 record_answer；在各自的服务边界注入。
    monkeypatch.setattr(service, 'resume' if api == 'front' else 'record_answer', boom)
    got = entry(api, capsys, 'resume', run_dir=out.run_dir, action='approve', by='test')
    assert got['ok'] is False
    assert got['errors'][0]['code'] == 'EXCEPTION', got
    assert got['errors'][0]['message'] == f'{error_type.__name__}: t3-internal'

@pytest.mark.parametrize('api', ['front', 'cli', 'mcp'])
@pytest.mark.parametrize('case', ['action', 'selection', 'restart'])
def test_t3_bad_answers_keep_baseline_words(tmp_path, repo, capsys, api, case):
    path = definition(tmp_path, gate=True)
    answer = {'action': 'bogus'}
    expected = '当前暂停（action_permission）的选项里没有 bogus'
    if case == 'selection':
        loop = {'schema': 'pulseloop.loop/2', 'name': 'smallfix5', 'edges': [],
                'nodes': {'gate': {'kind': 'gate', 'params': {'mode': 'all_pass'}}},
                'iteration': {'max_rounds': 2, 'select': 'ask'}}
        path.write_text(json.dumps(loop))
        answer = {'action': 'select'}
        expected = 'select 必须带 selection'
    if case == 'restart':
        answer = {'action': 'approve', 'restart_from': 'not-a-commit'}
        expected = 'restart_from 必须是 best、seed 或合法 commit'
    out = asyncio.run(run(path, RunOptions(repo=repo, run_root=tmp_path/'runs', run_id='r1')))
    assert out.status == 'paused', out
    got = entry(api, capsys, 'resume', run_dir=out.run_dir, by='test', **answer)
    assert got['ok'] is False and got['errors'][0]['code'] == 'BAD_ANSWER', got
    assert got['errors'][0]['message'] == expected

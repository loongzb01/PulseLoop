"""L 线交接与服务层重试回归；全部使用假 API/程序。"""
import asyncio
import sys

import httpx
import pytest

from pulseloop.kernel import types
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import read_events


def loop(nodes, edges=None):
    nodes = {key: {'timeout_seconds': 10, **definition} for key, definition in nodes.items()}
    return {'schema': 'pulseloop.loop/2', 'name': 'nodes_fix4', 'nodes': nodes, 'edges': edges or [],
            'boundary': {'write_paths': ['.'], 'network': False}, 'iteration': {'max_rounds': 1}}


@pytest.mark.parametrize('kind', ['program', 'check'])
@pytest.mark.parametrize('text', ['{}', 'node_id: a\nnode_id: b\n', '<<: {node_id: a}\n', '[', None])
def test_l4_bad_node_file_retries_and_takes_failure_edge(tmp_path, repo, write_loop, kind, text):
    broken = tmp_path / 'bad.node.yaml'
    if text is not None:
        broken.write_text(text)
    params = {'node_file': str(broken)}
    if kind == 'check':
        params = {'provider': 'script', 'args': params}
    definition = loop({'test': {'kind': kind, 'params': params, 'infra_retries': 1},
                       'fallback': {'kind': 'notify', 'params': {'message': 'fallback'}, 'ends': 'success'}},
                      [{'from': 'test', 'to': 'fallback', 'when': {'on_failure': True}}])
    outcome = asyncio.run(run(write_loop(definition), RunOptions(repo=repo, run_root=tmp_path / 'runs', run_id='r')))
    events = read_events(outcome.run_dir)
    assert outcome.status == 'success'
    assert len([e for e in events if e['type'] == 'node_started' and e['node'] == 'test']) == 2
    failed = [e['payload']['result'] for e in events if e['type'] == 'node_failed']
    assert len(failed) == 2 and all(r['error']['kind'] == 'invalid_output' for r in failed)
    assert len([e for e in events if e['type'] == 'retry_scheduled']) == 1
    assert any(e['type'] == 'node_finished' and e['node'] == 'fallback' for e in events)
    assert all(types.validate('event', e) == [] for e in events)


@pytest.mark.parametrize('status', [402, 429])
@pytest.mark.parametrize('kind', ['model', 'judge'])
def test_l1_api_quota_never_retries(tmp_path, repo, write_loop, monkeypatch, status, kind):
    """L1（E1）：HTTP 额度错误在完整 services 路径只发一次请求。"""
    original = httpx.AsyncClient
    seen = []
    def handle(request):
        seen.append(request)
        return httpx.Response(status, json={'error': {'message': 'quota'}}, headers={'retry-after': '7'})
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(**kw, transport=httpx.MockTransport(handle)))
    monkeypatch.setenv('PULSELOOP_DEEPSEEK_BASE_URL', 'https://fake.invalid')
    params = {'provider': 'deepseek', 'prompt': 'test', 'env': ['DEEPSEEK_API_KEY']}
    if kind == 'model':
        params['output_schema'] = {}
    definition = loop({'test': {'kind': kind, 'params': params, 'infra_retries': 2, 'retry': {'from': 'test', 'max': 2}}})
    outcome = asyncio.run(run(write_loop(definition), RunOptions(repo=repo, run_root=tmp_path / 'runs', run_id='r',
        env={'DEEPSEEK_API_KEY': 'fake'})))
    events = read_events(outcome.run_dir)
    assert outcome.status == 'failure' and len(seen) == 1
    assert not any(e['type'] == 'retry_scheduled' for e in events)
    failed = [e['payload']['result'] for e in events if e['type'] == 'node_failed']
    assert len(failed) == 1 and failed[0]['error']['kind'] == 'quota_exhausted'
    assert failed[0]['error']['retry_after_seconds'] == 7
    assert all(types.validate('event', e) == [] for e in events)


def test_l6_service_nonutf8_is_invalid_output(tmp_path, repo, write_loop):
    definition = loop({'test': {'kind': 'program', 'params': {'argv': [sys.executable, '-c',
        'import os;os.write(1,b\'{"v":"\\xff"}\')']}, 'infra_retries': 0}})
    outcome = asyncio.run(run(write_loop(definition), RunOptions(repo=repo, run_root=tmp_path / 'runs', run_id='r')))
    assert outcome.status == 'failure'
    failed = [e['payload']['result'] for e in read_events(outcome.run_dir) if e['type'] == 'node_failed']
    assert len(failed) == 1 and failed[0]['error']['kind'] == 'invalid_output'
    assert 'UTF-8' in failed[0]['error']['message']


@pytest.mark.parametrize('kind', ['program', 'check'])
def test_l4_failed_definition_snapshot_cannot_turn_into_unchecked_execution(tmp_path, repo, write_loop, monkeypatch, kind):
    """L4：首次加载失败后即使文件变好，也必须把那次尝试交 runtime 失败，不能跳过 argv 预检执行。"""
    from pulseloop.runtime.nodes import program
    from pulseloop.runtime.support import RuntimeFailure
    calls = []
    marker = tmp_path / 'must-not-run'
    async def load(path):
        calls.append(path)
        if len(calls) == 1:
            raise RuntimeFailure('invalid_output', 'original definition invalid')
        return {'command': {'argv': [sys.executable, '-c', f'from pathlib import Path;Path({str(marker)!r}).touch();print("{{}}")']},
                'output_schema': {}, 'timeout_seconds': 10}
    monkeypatch.setattr(program, 'load_node', load)
    params = {'node_file': str(tmp_path / 'changes.node.yaml')}
    if kind == 'check':
        params = {'provider': 'script', 'args': params}
    outcome = asyncio.run(run(write_loop(loop({'test': {'kind': kind, 'params': params, 'infra_retries': 0}})),
                             RunOptions(repo=repo, run_root=tmp_path / 'runs', run_id='r')))
    failed = [e['payload']['result'] for e in read_events(outcome.run_dir) if e['type'] == 'node_failed']
    assert outcome.status == 'failure' and len(calls) == 1 and not marker.exists()
    assert len(failed) == 1 and failed[0]['error'] == {'kind': 'invalid_output', 'message': 'original definition invalid'}

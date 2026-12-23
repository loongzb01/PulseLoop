"""第二轮逐项复现：真实 CLI 输入与可复制的建议命令。"""
import json
import shlex
from types import SimpleNamespace

import pytest

from pulseloop.interfaces import cli as C
from pulseloop.kernel import types
from tests.interfaces.test_cli import GOLDEN, ok
from tests.services.services_helpers import repo


@pytest.mark.fast_contract
@pytest.mark.parametrize('value', ['1e400', '-1e400', '{"x":[1e400]}', '9' * 400], ids=['positive', 'negative', 'nested', 'large-int'])
def test_overflow_json_is_bad_args(cli, tmp_path, value):
    ok(cli('init', 'finite'))
    before = (tmp_path / 'loop.json').read_bytes()
    out = ok(cli('var', 'v', '--default', value), 1)
    assert out['errors'][0]['code'] == 'BAD_ARGS'
    assert (tmp_path / 'loop.json').read_bytes() == before


@pytest.mark.fast_contract
def test_broken_entry_point_does_not_hide_healthy_plugin(monkeypatch, capsys):
    from pulseloop.runtime import support
    def broken():
        raise ImportError('deliberate broken entry point')
    def entries(*, group):
        if group != 'pulseloop.models':
            return []
        return [SimpleNamespace(name=name, value='pulseloop.runtime.fake:Plugin', load=load)
                for name, load in [('broken', broken), ('healthy', lambda: SimpleNamespace(
                    META={'help': 'available', 'models': ['m'], 'default_model': 'm'}))]]
    monkeypatch.setattr(support, 'entry_points', entries)
    assert C.main(['catalog']) == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)['result']
    assert types.validate('catalog', result) == []
    bad, good = result['installed']['models']
    assert bad['help'] == '未知（加载失败）'
    assert good['help'] == 'available' and good['models'] == ['m']
    assert '未知（加载失败）' in captured.err


@pytest.mark.integration
def test_suggested_commands_execute_with_spaces(cli, tmp_path, repo):
    loop = tmp_path / "loop dir" / "it's a loop，测试（草稿）.json"
    root = tmp_path / "run dir"
    ok(cli('init', 'quoted', '--loop', loop))
    ok(cli('add', 'gate', 'approve', '--mode', 'human', '--ends', 'success', '--loop', loop))
    sim = ok(cli('simulate', '--loop', loop))
    argv = shlex.split(sim['next'][0]['command'])
    assert argv == ['run', '--loop', str(loop), '--repo', '.']
    first = ok(cli(*argv, '--run-root', root, cwd=repo))
    approve = next(n['command'] for n in first['next'] if '--action approve' in n['command'])
    second = ok(cli(*shlex.split(approve)))
    assert second['result']['status'] == 'success'
    assert ok(cli(*shlex.split(second['next'][0]['command'])))['result']['status'] == 'success'
    missing = tmp_path / 'missing loop.json'
    bad = ok(cli('validate', '--loop', missing), 1)
    ok(cli(*shlex.split(bad['errors'][0]['fix'])))
    assert missing.exists()


@pytest.mark.integration
@pytest.mark.parametrize('value', ['1e400', '9' * 400, '9' * 5000], ids=['exponent', 'large-int', 'digit-limit'])
def test_parallel_overflow_has_no_filesystem_effects(cli, tmp_path, repo, value):
    loop = tmp_path / 'loop.json'
    ok(cli('init', 'no_side_effects', '--loop', loop))
    ok(cli('add', 'gate', 'g', '--loop', loop))
    root = tmp_path / 'run root'
    root.mkdir()
    marker = root / 'existing'
    marker.write_text('keep')
    out = ok(cli('run', '--loop', loop, '--repo', repo, '--run-root', root, '--max-parallel', value), 1)
    assert out['errors'][0]['code'] == 'BAD_ARGS'
    assert list(root.iterdir()) == [marker]
    assert marker.read_text() == 'keep'


@pytest.mark.fast_contract
@pytest.mark.parametrize('as_file', [False, True])
def test_demo_error_summary_from_source(cli, tmp_path, as_file):
    from pulseloop.authoring.mutations import validate
    source = tmp_path / 'recorded run'
    source.mkdir()
    loop = json.loads((GOLDEN / 'loop.json').read_text())
    (source / 'loop.json').write_text(json.dumps(loop))
    (source / 'events.jsonl').write_text('')
    out = ok(cli('demo', source / 'events.jsonl' if as_file else source, '--speed', '1e400'), 1)
    assert out['summary'] == validate(loop)['summary']


@pytest.mark.integration
def test_failed_simulation_suggests_quoted_explain(cli, tmp_path):
    path = tmp_path / 'failed loop.json'
    ok(cli('init', 'failed', '--loop', path))
    ok(cli('add', 'gate', 'g', '--ends', 'failure', '--loop', path))
    out = ok(cli('simulate', '--loop', path))
    assert out['result']['status'] == 'failure'
    argv = shlex.split(out['next'][0]['command'])
    assert argv == ['explain', '--loop', str(path)]
    explained = ok(cli(*argv))
    assert ok(cli(*shlex.split(explained['next'][0]['command'])))['summary']['valid']

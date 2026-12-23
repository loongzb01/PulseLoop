"""CLI root 语义；README 命令与命令清单 SSOT 一致。"""
import shlex
from pathlib import Path

import pytest

from pulseloop.interfaces import cli as C, commands as K
from tests.interfaces.test_cli import ok
from tests.services.services_helpers import repo

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.integration
@pytest.mark.parametrize('explicit', [False, True])
def test_cli_root_and_next_paths_have_one_store_runs(cli, tmp_path, repo, explicit):
    path = tmp_path / 'loop.json'
    ok(cli('init', 'layout', '--loop', path))
    ok(cli('add', 'gate', 'approve', '--mode', 'human', '--loop', path))
    root = tmp_path / 'custom root' if explicit else repo / '.pulseloop'
    args = ['--run-root', root] if explicit else []
    first = ok(cli('run', '--loop', path, '--repo', repo, '--run-id', 'r1', *args))
    expected = root / 'runs/layout/r1'
    assert first['result']['run_dir'] == str(expected)
    assert not (root / 'runs/runs').exists()
    command = next(n['command'] for n in first['next'] if '--action approve' in n['command'])
    assert shlex.split(command)[1] == str(expected)
    done = ok(cli(*shlex.split(command)))
    assert done['result']['status'] == 'success'
    assert shlex.split(done['next'][0]['command']) == ['inspect', str(expected)]
    assert ok(cli(*shlex.split(done['next'][0]['command'])))['result']['run_dir'] == str(expected)


@pytest.mark.fast_contract
def test_readme_commands_match_ssot():
    """README 里每一条以 pulseloop 开头的命令：命令名在 .agent/commands.yaml 里，参数按 CLI 同一套规则解析合法。
    只解析不执行：tui 在非终端会退出，run 要真仓库。README 不再承诺 demo 回放。"""
    readme = (ROOT / 'README.md').read_text()
    names = {c['name']: c for c in C.all_commands()}
    commands = [shlex.split(line)[1:] for line in readme.splitlines() if line.startswith('pulseloop ')]
    assert commands, 'README 里没有 pulseloop 命令'
    for argv in commands:
        assert argv[0] in names, f'README 命令 {argv[0]} 不在 .agent/commands.yaml 里'
        group = names[argv[0]]['group']
        if group == 'authoring':   # 与 cli.main 一致：--loop 先摘出来，其余按 authoring 全集解析
            _, rest = C.take_option(argv[1:], '--loop')
            name, _ = K.parse(shlex.join([argv[0], *rest]))
        else:
            name, _ = K.parse(shlex.join(argv), commands={c['name']: c for c in names.values() if c['group'] == group},
                              one_word=True)
        assert name == argv[0]

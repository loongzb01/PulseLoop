import asyncio
import pytest
from pulseloop.runtime import workspace as ws
from tests.runtime.conftest import git
pytestmark = pytest.mark.integration

def test_t1_fsmonitor_disabled_with_positive_control(repo, tmp_path, monkeypatch):
    marker = tmp_path / 'called'
    hook = tmp_path / 'monitor'
    hook.write_text(f'#!/bin/sh\ntouch "{marker}"\nprintf "token\\000"\n')
    hook.chmod(0o755)
    git(repo, 'config', 'core.fsmonitor', str(hook))
    asyncio.run(ws.dirty_paths(repo))
    assert not marker.exists()
    monkeypatch.setattr(ws, 'GIT_CONFIG', tuple(pair for pair in ws.GIT_CONFIG if pair[0] != 'core.fsmonitor'))
    asyncio.run(ws.dirty_paths(repo))
    assert marker.exists(), 'positive control must invoke the monitor'


@pytest.mark.parametrize('backend', ['kimi', 'opencode', 'commandcode'])
@pytest.mark.parametrize('mode', ['custom', 'absolute', 'default', 'fallback', 'missing'])
def test_t5_home_matches_captured_baseline(tmp_path, monkeypatch, backend, mode):
    """T5：基线 t5-before.json 的路径与逐字错误，加绝对覆盖及宿主回退。"""
    from pulseloop.runtime.backends import kimi, opencode, commandcode
    from pulseloop.runtime.support import RuntimeFailure
    modules = {'kimi': kimi, 'opencode': opencode, 'commandcode': commandcode}
    key = 'PULSELOOP_' + backend.upper() + '_HOME'
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv('HOME', raising=False)
    env = {'HOME': str(tmp_path/'home')} if mode != 'missing' else {}
    expected = tmp_path/'home'/'.pulseloop'/backend
    if mode in ('custom', 'absolute'):
        value = 'relative/custom' if mode == 'custom' else str(tmp_path/'absolute')
        monkeypatch.setenv(key, value)
        expected = tmp_path/value
    if mode == 'fallback':
        env = {}
        monkeypatch.setenv('HOME', str(tmp_path/'home'))
    if mode == 'missing':
        with pytest.raises(RuntimeFailure) as caught:
            modules[backend]._home(env)
        assert caught.value.error == {'kind': 'provider_error',
            'message': f'没有 HOME；设置 {key} 指定 {backend} 的隔离目录'}
        assert list(tmp_path.iterdir()) == []
    else:
        assert modules[backend]._home(env) == str(expected)
        assert expected.is_dir()


def test_t5_path_resolver_is_pure(monkeypatch):
    from pulseloop.runtime.backends.base import backend_home
    import builtins
    import os
    def forbidden(*args, **kwargs):
        raise AssertionError('pure resolver must not query filesystem/environment')
    monkeypatch.setattr(os, 'getcwd', forbidden)
    monkeypatch.setattr(os, 'makedirs', forbidden)
    monkeypatch.setattr(builtins, 'open', forbidden)
    monkeypatch.setattr(os, 'environ', {})
    assert backend_home('kimi', {'HOME': 'relative'}, {}, '/base') == '/base/relative/.pulseloop/kimi'
    assert backend_home('kimi', {}, {'PULSELOOP_KIMI_HOME': 'custom'}, '/base') == '/base/custom'

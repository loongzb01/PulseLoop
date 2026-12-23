"""审计反例：真实进程、文件和契约边界。"""
import asyncio
import io
import json
import os
import signal
import sys
from pathlib import Path

import pytest
import yaml

from pulseloop.runtime import workspace as ws
from pulseloop.runtime.nodes.base import Attempt
from pulseloop.runtime.nodes.program import load_node
from pulseloop.runtime.support import redact
from tests.runtime.conftest import git
from tests.runtime.test_nodes import checked, code_params


def test_redact_before_tail(context):
    secret = 'secret-start-UNIQUE-SECRET-END'
    ctx = context('check', {'provider': 'tests', 'env': ['TOKEN'], 'args': code_params(
        'import os,sys; print(os.environ["TOKEN"] + "x"*3980); sys.exit(1)')})
    ctx.env = {'TOKEN': secret}
    result, progress = checked(ctx)
    assert 'UNIQUE-SECRET-END' not in json.dumps([result, progress])
    assert secret not in (ctx.node_dir / 'stdout').read_text()


def test_short_and_baseline_values_not_redacted():
    env = {'TOKEN': '1234567', 'LONG': '12345678', 'PATH': '/long/path', 'LANG': 'zh_CN.UTF-8', 'TMPDIR': '/tmp/long-path'}
    value = '|'.join(env.values())
    result = redact(value, env)
    assert result == value.replace('12345678', __import__('pulseloop.kernel.events', fromlist=['digest']).digest('12345678'))


def test_check_tree_violation(context):
    ctx = context('check', {'provider': 'tests', 'args': code_params('from pathlib import Path; Path("base.txt").write_text("changed")')})
    result, _ = checked(ctx)
    assert result['status'] == 'ok' and result['output']['status'] == 'pass'  # 改树不改判，回滚交宿主
    assert result['workspace']['changed_files'] == ['base.txt']
    assert (ctx.workspace / 'base.txt').read_text() == 'changed'


@pytest.mark.parametrize('kind', ['program', 'check'])
def test_signal_is_killed(context, kind):
    params = code_params('import os,signal; os.kill(os.getpid(),signal.SIGTERM)')
    if kind == 'check':
        params = {'provider': 'tests', 'args': params}
    assert checked(context(kind, params))[0]['error']['kind'] == 'killed'


@pytest.mark.parametrize('detached', [False, True])
def test_empty_commit_does_not_create_branch(repo, detached):
    if detached:
        git(repo, 'checkout', '--detach')
    head = git(repo, 'rev-parse', 'HEAD')
    branch = git(repo, 'branch', '--show-current')
    assert asyncio.run(ws.commit(repo, 'candidate', 'empty')) == head
    assert git(repo, 'branch', '--show-current') == branch
    assert 'candidate' not in git(repo, 'branch', '--list')


def test_commit_refuses_switch_from_attached_branch(repo):
    (repo / 'base.txt').write_text('changed')
    with pytest.raises(ValueError):
        asyncio.run(ws.commit(repo, 'candidate', 'wrong branch'))
    assert git(repo, 'branch', '--show-current') == 'trunk'
    assert git(repo, 'diff', '--cached') == ''


def test_gitignore_invisible_to_boundary(repo):
    (repo / '.gitignore').write_text('ignored/\n')
    git(repo, 'add', '.gitignore')
    git(repo, 'commit', '-m', 'ignore')
    async def scenario():
        before = await ws.tree_hash(repo)
        (repo / 'ignored').mkdir()
        (repo / 'ignored/forbidden').write_text('invisible')
        assert await ws.tree_hash(repo) == before
        assert await ws.diff(repo) == ''
    asyncio.run(scenario())


def test_direction_yaml_and_duplicate_keys(tmp_path):
    direction = Path(__file__).resolve().parents[2] / 'docs/design/pulseloop-v2-direction.md'
    example = direction.read_text().split('## 5.')[1].split('```yaml\n')[1].split('```')[0]
    path = tmp_path / 'example.node.yaml'
    path.write_text(example)
    spec = asyncio.run(load_node(path))
    assert spec['command']['argv'] == ['python3', 'scripts/ground_coarse.py']
    for extra in ('\ntimeout_seconds: 10\n', '\ncommand: {argv: [python3], argv: [bad]}\n'):
        path.write_text(example + extra)
        with pytest.raises(ValueError, match='重复'):
            asyncio.run(load_node(path))


def node_file(ctx, *, timeout=240, idle=None, argv=None):
    spec = {'node_id': 'example', 'command': {'argv': argv or [sys.executable, '-c', 'print("{}")']},
            'input': 'json_stdin', 'output': 'json_stdout', 'timeout_seconds': timeout, 'output_schema': {}}
    if idle is not None:
        spec['idle_timeout_seconds'] = idle
    path = ctx.workspace / 'example.node.yaml'
    path.write_text(yaml.safe_dump(spec))
    return path


@pytest.mark.parametrize('kind', ['program', 'check'])
@pytest.mark.parametrize('outer,node_idle,outer_idle,expected_timeout,expected_idle', [
    (None, None, None, 240, 240), (300, None, None, 240, 240),
    (30, None, None, 30, 30), (None, 20, 10, 240, 20), (None, None, 10, 240, 10),
])
def test_node_file_timeout_and_idle_priority(context, monkeypatch, kind, outer, node_idle, outer_idle, expected_timeout, expected_idle):
    from pulseloop.runtime.supervisor import ProcResult
    params = {'node_file': 'example.node.yaml'}
    if kind == 'check':
        params = {'provider': 'script', 'args': params}
    ctx = context(kind, params)
    if outer is not None:
        ctx.node_def['timeout_seconds'] = outer
    if outer_idle is not None:
        ctx.node_def['idle_timeout_seconds'] = outer_idle
    node_file(ctx, idle=node_idle)
    async def fake_process(argv, cwd, stdin, env, timeout, idle, on_line, *, stdout_errors):
        assert stdout_errors == 'strict'  # L6：程序 JSON 通道的新显式参数
        assert timeout == expected_timeout
        assert idle == expected_idle
        return ProcResult(0, '{"status":"pass","findings":[]}', '', False, False, 0)
    monkeypatch.setattr('pulseloop.runtime.nodes.program.run_process', fake_process)
    assert checked(ctx)[0]['status'] == 'ok'


@pytest.mark.parametrize('kind', ['program', 'check'])
def test_node_file_explicit_outer_timeout_is_enforced(context, kind):
    params = {'node_file': 'example.node.yaml'}
    if kind == 'check':
        params = {'provider': 'script', 'args': params}
    ctx = context(kind, params, timeout_seconds=.15)
    node_file(ctx, timeout=10, argv=[sys.executable, '-c', 'import time; time.sleep(60)'])
    result, _ = checked(ctx)
    assert result['error']['kind'] == 'timeout'
    assert result['usage']['seconds'] < 3


def test_node_file_timeout_without_outer_and_escaped_pipe(context, tmp_path):
    ctx = context('program', {'node_file': 'example.node.yaml'})
    pid = tmp_path / 'escaped.pid'
    code = f'''import os,time,pathlib
if os.fork() == 0:
    os.setsid()
    pathlib.Path({str(pid)!r}).write_text(str(os.getpid()))
    time.sleep(60)
else:
    time.sleep(60)
'''
    node_file(ctx, timeout=1, argv=[sys.executable, '-c', code])
    try:
        result, _ = checked(ctx)
        assert result['error']['kind'] == 'timeout'
        assert result['usage']['seconds'] < 10
    finally:
        if pid.exists():
            os.kill(int(pid.read_text()), signal.SIGKILL)


def test_program_argument_rewrite_only_existing_files(context):
    ctx = context('program', {'node_file': 'example.node.yaml'})
    script = ctx.workspace / 'echo.py'
    script.write_text('import json,sys; print(json.dumps({"argv":sys.argv[1:]}))')
    (ctx.workspace / 'exists').write_text('data')
    node_file(ctx, argv=[sys.executable, 'echo.py', 'application/json', 'missing.py', 'exists', '--flag=value'])
    assert checked(ctx)[0]['output']['argv'] == ['application/json', 'missing.py', str(ctx.workspace / 'exists'), '--flag=value']


def test_dsh_idle_deadline(context, fake_dsh):
    ctx = context('agent', {'task': 'timeout'}, timeout_seconds=10, idle_timeout_seconds=.15)
    assert checked(ctx)[0]['error']['kind'] == 'idle_timeout'
    assert context('agent').idle_timeout == 900
    assert context('program', timeout_seconds=42).idle_timeout == 42


def test_program_node_idle_deadline(context):
    ctx = context('program', code_params('import time;time.sleep(60)'), timeout_seconds=10, idle_timeout_seconds=.15)
    assert checked(ctx)[0]['error']['kind'] == 'idle_timeout'


def test_stdout_injected_sink(monkeypatch):
    from pulseloop.runtime.channels.stdout import StdoutChannel
    sink = io.StringIO()
    async def forbidden(*args, **kwargs):
        raise AssertionError('stdout 不应起子进程')
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', forbidden)
    result = asyncio.run(StdoutChannel(sink).send('通知', args={}, env={}))
    assert result['delivered']
    assert sink.getvalue() == '通知\n'


def test_progress_line_limit_and_time_flush(context):
    async def scenario():
        progress = []
        attempt = Attempt(context('program'), {}, progress)
        for _ in range(10000):
            attempt.line('stdout', '中文')
        assert len(progress) == 100
        assert progress == [{'lines': n * 100, 'bytes': n * 700} for n in range(1, 101)]
        attempt.line('stdout', 'tail')
        await asyncio.sleep(1.05)
        assert len(progress) == 101
        assert progress[-1] == {'lines': 10001, 'bytes': 70005}
        attempt.event({'type': 'session', 'session_id': 'session-one'})
        assert progress[-1] == {'session_id': 'session-one'}
        assert progress[-2]['lines'] == 10002
        attempt.event({'type': 'usage', 'usage': {'total_tokens': 2}})
        assert progress[-1]['usage']['total_tokens'] == 2
        assert progress[-2]['lines'] == 10003
        count = len(progress)
        attempt.event({'type': 'usage', 'usage': {'total_tokens': 2}})
        attempt.event({'type': 'session', 'session_id': 'session-one'})
        assert len(progress) == count
        attempt.flush()
    asyncio.run(scenario())


def test_large_program_output_progress_limit(context):
    ctx = context('program', code_params('print("{\\n" + "\\n"*9998 + "}")'))
    result, progress = checked(ctx)
    assert result['status'] == 'ok'
    assert len(progress) <= 101


def test_small_file_io_does_not_spawn(context, monkeypatch):
    from pulseloop.runtime.support import remove_file, write_artifacts
    ctx = context('program')
    path = node_file(ctx)
    async def forbidden(*args, **kwargs):
        raise AssertionError('小文件 IO 不应起子进程')
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', forbidden)
    async def scenario():
        assert (await load_node(path))['node_id'] == 'example'
        await write_artifacts(ctx.node_dir, {'stdout': 'artifact'})
        assert (ctx.node_dir / 'stdout').read_text() == 'artifact'
        await remove_file(ctx.node_dir / 'stdout')
        assert not (ctx.node_dir / 'stdout').exists()
    asyncio.run(scenario())


def test_event_artifacts_and_progress_use_same_redaction(context):
    from pulseloop.runtime.support import redact, write_artifacts
    async def scenario():
        ctx = context('agent', {'env': ['TOKEN']})
        ctx.env = {'TOKEN': 'long-secret-"with-quote'}
        progress = []
        attempt = Attempt(ctx, {}, progress)
        attempt.event({'type': 'session', 'session_id': ctx.env['TOKEN']})
        attempt.flush()
        await write_artifacts(ctx.node_dir, redact(attempt.collected(), attempt.secrets))
        artifact = json.loads((ctx.node_dir / 'backend.jsonl').read_text())
        assert artifact['session_id'] == progress[1]['session_id']
        assert artifact['session_id'].startswith('sha256:')
    asyncio.run(scenario())


@pytest.mark.parametrize('async_callback', [False, True])
@pytest.mark.parametrize('cancel', [False, True])
def test_progress_callback_receives_session_before_kill(context, monkeypatch, tmp_path, async_callback, cancel):
    from pulseloop.runtime.nodes.base import run
    backend = tmp_path / 'session_backend.py'
    pid_file = tmp_path / 'backend.pid'
    backend.write_text('#!' + sys.executable + '\n' + f'import pathlib,os; pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n' + '''import json,os,time
print(json.dumps({"type":"session", "session_id":"recoverable-session"}), flush=True)
while True: time.sleep(1)
''')
    backend.chmod(0o755)
    monkeypatch.setenv('PULSELOOP_DSH', str(backend))
    ctx = context('agent', {'task': 'run'}, timeout_seconds=10)

    async def scenario():
        received, ready = [], asyncio.Event()
        def record(payload):
            received.append(payload.copy())
            if 'session_id' in payload:
                ready.set()
        async def async_record(payload):
            await asyncio.sleep(.01)
            record(payload)
        task = asyncio.create_task(run(ctx, on_progress=async_record if async_callback else record))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            assert not task.done()
            assert received[0]['lines'] == 1
            assert received[1] == {'session_id': 'recoverable-session'}
            # 宿主已拿到续接 id；分别验证信号终止和取消回收。
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
                result, progress = await task
                assert result['error']['kind'] == 'killed'
                assert received == progress
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid_file.read_text()), 0)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize('async_callback', [False, True])
def test_progress_callback_matches_returned_list(context, fake_dsh, async_callback):
    from pulseloop.runtime.nodes.base import run
    received = []
    async def record(payload):
        await asyncio.sleep(.001)
        received.append(payload.copy())
    result, progress = asyncio.run(run(context('agent', {'task': 'run'}),
                                     on_progress=record if async_callback else received.append))
    assert result['status'] == 'ok'
    assert received == progress
    assert len(progress) > 1

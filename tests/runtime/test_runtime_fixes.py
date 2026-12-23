"""八项 runtime 修复的直接复现；真实管道/进程/git，模型只用离线替身。"""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from tests.runtime.conftest import git
from tests.services.services_helpers import hold_until_released, release
from pulseloop.kernel.events import digest
from pulseloop.runtime import supervisor, workspace
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.models.base import ModelResult
from pulseloop.runtime.nodes import program
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.support import RuntimeFailure

pytestmark = pytest.mark.integration
SECRET = '密钥-"quoted"\\path\nsecret-value'


@pytest.mark.parametrize('json_output', [True, False])
def test_escaped_secrets_in_both_artifacts(context, json_output):
    code = '''import os,json,sys
secret = os.environ['TOKEN']
value = {secret: [secret, {'nested': secret}]}
text = json.dumps(value) if JSON_OUTPUT else 'text: ' + secret + ' escaped: ' + json.dumps(secret)[1:-1]
print(text)
print(text, file=sys.stderr)
'''.replace('JSON_OUTPUT', repr(json_output))
    ctx = context('program', {'argv': [sys.executable, '-c', code], 'env': ['TOKEN']})
    ctx.env = {'TOKEN': SECRET}
    result, _ = asyncio.run(run(ctx))
    for stream in ['stdout', 'stderr']:
        text = (ctx.node_dir / stream).read_text()
        assert SECRET not in text and json.dumps(SECRET)[1:-1] not in text
        assert digest(SECRET) in text
        if json_output:
            assert json.loads(text) == {digest(SECRET): [digest(SECRET), {'nested': digest(SECRET)}]}
    assert result['status'] == ('ok' if json_output else 'failed')


@pytest.mark.parametrize('kind,transport', [('model', 'provider'), ('judge', 'provider'), ('judge', 'backend')])
def test_final_prompt_is_redacted_and_digest_matches(context, monkeypatch, kind, transport):
    seen = []
    output = {'verdict': 'pass', 'reasons': []}
    class Model:
        default_model = 'offline'
        async def complete(self, prompt, **kwargs):
            seen.append((prompt, kwargs['system']))
            return ModelResult(output, {})
    class Backend:
        async def run(self, prompt, *args, **kwargs):
            seen.append((prompt, kwargs['system']))
            return BackendResult('judge', json.dumps(output), {}, 0)
    monkeypatch.setattr('pulseloop.runtime.nodes.model.plugin', lambda *args: Model())
    monkeypatch.setattr('pulseloop.runtime.nodes.judge.plugin', lambda *args: Backend())
    ctx = context(kind, {'prompt': '审阅 ' + SECRET, 'system': SECRET, 'output_schema': {}, transport: 'fake', 'env': ['TOKEN']},
                  {'upstream': {'value': SECRET}})
    ctx.env = {'TOKEN': SECRET}
    ctx.vars = {'task': SECRET}
    ctx.agent_summaries = {'agent': SECRET}
    (ctx.workspace / 'base.txt').write_text('diff-token-123456789\n')
    ctx.env['DIFF_TOKEN'] = 'diff-token-123456789'
    ctx.params['env'].append('DIFF_TOKEN')
    result, _ = asyncio.run(run(ctx))
    assert result['status'] == 'ok'
    prompt, system = seen[0]
    assert SECRET not in prompt and json.dumps(SECRET, ensure_ascii=False)[1:-1] not in prompt
    assert 'diff-token-123456789' not in prompt
    assert digest(SECRET) in prompt and system == digest(SECRET)
    if kind == 'judge' and transport == 'provider':  # CLI judge 不拼 diff（I8）
        assert digest('diff-token-123456789') in prompt
    assert result['call']['prompt_digest'] == digest(prompt)
    assert result['call']['system_digest'] == digest(system)


def test_resolve_argv_freezes_checked_command(context):
    ctx = context('program', {'node_file': 'nodes/example.node.yaml'})
    directory = ctx.workspace / 'nodes'
    directory.mkdir()
    script = directory / 'allowed.py'
    script.write_text('import json,sys; print(json.dumps({"argv":sys.argv[1:]}))')
    definition = {'node_id': 'example', 'command': {'argv': [sys.executable, 'allowed.py', 'later']},
                  'input': 'json_stdin', 'output': 'json_stdout', 'timeout_seconds': 10, 'output_schema': {}}
    path = directory / 'example.node.yaml'
    path.write_text(json.dumps(definition))
    async def scenario():
        argv = await program.resolve_argv(ctx)
        assert argv == [sys.executable, str(script), 'later']
        # 预检之后文件出现以及 node_file 被换掉，均不能再次改写已核对的命令。
        (directory / 'later').write_text('data')
        definition['command']['argv'] = [sys.executable, '-c', 'print("unapproved")']
        path.write_text(json.dumps(definition))
        result, _ = await run(ctx)
        assert result['status'] == 'ok' and result['output'] == {'argv': ['later']}
    asyncio.run(scenario())


def test_resolve_direct_argv_is_snapshot(context):
    ctx = context('program', {'argv': [sys.executable, '-c', 'print("{}")']})
    async def scenario():
        argv = await program.resolve_argv(ctx)
        ctx.params['argv'][:] = ['unapproved']
        assert await program.resolve_argv(ctx) == argv
        assert (await run(ctx))[0]['status'] == 'ok'
    asyncio.run(scenario())


def test_explicit_resolved_argv_is_executed_unchanged(context, monkeypatch):
    ctx = context('program', {'node_file': 'example.node.yaml'})
    definition = {'node_id': 'example', 'command': {'argv': ['forbidden']},
                  'input': 'json_stdin', 'output': 'json_stdout', 'timeout_seconds': 10, 'output_schema': {}}
    (ctx.workspace / 'example.node.yaml').write_text(json.dumps(definition))
    (ctx.workspace / 'relative').write_text('would previously be rewritten')
    ctx.resolved_argv = ['approved', 'relative']
    async def process(argv, *args, **kwargs):
        assert argv is ctx.resolved_argv
        assert argv == ['approved', 'relative']
        return supervisor.ProcResult(0, '{}', '', False, False, 0)
    async def forbidden(ctx):
        pytest.fail('已提供 resolved_argv，不得重新解析')
    monkeypatch.setattr(program, 'resolve_argv', forbidden)
    monkeypatch.setattr(program, 'run_process', process)
    assert asyncio.run(run(ctx))[0]['status'] == 'ok'


def test_process_record_written_before_output_and_preserved(context, tmp_path):
    gate = tmp_path / 'release'
    code = 'import os,json\nprint(json.dumps({"pid":os.getpid(),"pgid":os.getpgrp()}),flush=True)\n' + hold_until_released()
    ctx = context('program', {'argv': [sys.executable, '-c', code, str(gate)]})
    records = []
    async def progress(payload):
        records.append(json.loads((ctx.node_dir / 'process.json').read_text()))
        release(gate)   # 输出已到、进程记录已读到，进程此刻仍在跑——放行让它退出
    result, _ = asyncio.run(run(ctx, on_progress=progress))
    record = json.loads((ctx.node_dir / 'process.json').read_text())
    assert records and records[0] == record
    assert record['pid'] == record['pgid'] == result['output']['pid']
    assert datetime.fromisoformat(record['started_at']).tzinfo is not None
    assert asyncio.run(supervisor.reclaim(ctx.node_dir)) == {'alive': False, 'killed': False}


@pytest.mark.parametrize('ignore_term', [False, True])
def test_reclaim_orphan_group_after_supervisor_sigkill(tmp_path, ignore_term):
    node_dir = tmp_path / 'node'
    ready = tmp_path / 'ready'
    child_code = f'''import os,signal,time,pathlib
signal.signal(signal.SIGTERM, signal.SIG_IGN if {ignore_term!r} else signal.SIG_DFL)
if os.fork() == 0:
    pathlib.Path({str(ready)!r}).write_text(str(os.getpid()))
    print(os.getpid(),flush=True)
    time.sleep(60)
else:
    print(os.getpid(),flush=True)
    time.sleep(60)
'''
    owner_code = f'''import asyncio
from pulseloop.runtime.supervisor import run_process
asyncio.run(run_process({[sys.executable, '-c', child_code]!r}, node_dir={str(node_dir)!r}))
'''
    owner = subprocess.Popen([sys.executable, '-c', owner_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    record = None
    try:
        deadline = time.monotonic() + 5
        while not (node_dir / 'process.json').exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert (node_dir / 'process.json').exists(), owner.communicate(timeout=1)
        record = json.loads((node_dir / 'process.json').read_text())
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert ready.exists()
        owner.kill()
        owner.communicate(timeout=2)
        started = time.monotonic()
        assert asyncio.run(supervisor.reclaim(node_dir)) == {'alive': True, 'killed': True}
        elapsed = time.monotonic() - started
        assert elapsed < 7
        if ignore_term:
            assert elapsed >= 5
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.killpg(record['pgid'], 0)
            except ProcessLookupError:
                break
            except PermissionError:
                groups = subprocess.check_output(['ps', '-axo', 'pgid='], text=True).split()
                assert str(record['pgid']) not in groups
                break
            time.sleep(.02)
        else:
            pytest.fail('reclaim 留下活进程组')
        assert asyncio.run(supervisor.reclaim(node_dir)) == {'alive': False, 'killed': False}
    finally:
        if owner.poll() is None:
            owner.kill()
        owner.communicate(timeout=2)
        if record:
            try:
                os.killpg(record['pgid'], signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_reclaim_missing_record(tmp_path):
    assert asyncio.run(supervisor.reclaim(tmp_path)) == {'alive': False, 'killed': False}


@pytest.mark.parametrize('checked_out', [False, True])
@pytest.mark.parametrize('diverged', [False, True])
def test_publish_uses_pinned_commit_and_returns_actual_commit(repo, tmp_path, checked_out, diverged):
    async def scenario():
        initial = git(repo, 'rev-parse', 'HEAD')
        if not checked_out:
            git(repo, 'branch', 'release')
        branch = 'trunk' if checked_out else 'release'
        work = await workspace.materialize(repo, initial, tmp_path / 'candidate')
        (work / 'chosen').write_text('chosen')
        chosen = await workspace.commit(work, 'candidate', 'chosen')
        (work / 'later').write_text('must not publish')
        await workspace.commit(work, 'candidate', 'later')
        previous = initial
        if diverged:
            target_work = repo if checked_out else await workspace.materialize(repo, initial, tmp_path / 'target')
            (target_work / 'target-only').write_text('keep')
            previous = await workspace.commit(target_work, 'trunk' if checked_out else 'target', 'diverged')
            if not checked_out:
                git(repo, 'update-ref', 'refs/heads/release', previous)
        result = await workspace.publish(repo, chosen, branch, not diverged)
        assert result['previous'] == previous
        assert result['commit'] == git(repo, 'rev-parse', branch)
        assert 'later' not in git(repo, 'ls-tree', '--name-only', result['commit']).splitlines()
        if diverged:
            assert git(repo, 'rev-list', '--parents', '-n', '1', result['commit']).split()[1:] == [previous, chosen]
        else:
            assert result['commit'] == chosen
    asyncio.run(scenario())


@pytest.mark.parametrize('ignored', [False, True])
@pytest.mark.parametrize('shape', ['file', 'directory', 'parent_file'])
def test_publish_refuses_untracked_overwrite(repo, tmp_path, ignored, shape):
    async def scenario():
        (repo / '.gitignore').write_text('payload\n' if ignored else '')
        git(repo, 'add', '.')
        git(repo, 'commit', '-m', 'ignore rules')
        previous = git(repo, 'rev-parse', 'HEAD')
        work = await workspace.materialize(repo, previous, tmp_path / 'candidate')
        source_path = work / ('payload/item' if shape == 'parent_file' else 'payload')
        source_path.parent.mkdir(exist_ok=True)
        source_path.write_text('candidate')
        git(work, 'add', '-f', 'payload')
        git(work, 'commit', '-m', 'candidate')
        chosen = git(work, 'rev-parse', 'HEAD')
        local = repo / ('payload/local' if shape == 'directory' else 'payload')
        local.parent.mkdir(exist_ok=True)
        local.write_text('do not lose')
        with pytest.raises(RuntimeFailure) as error:
            await workspace.publish(repo, chosen, 'trunk')
        assert type(error.value).__name__ == 'PublishError'
        assert git(repo, 'rev-parse', 'HEAD') == previous
        assert local.read_text() == 'do not lose'
        assert not git(repo, 'diff', '--cached')
    asyncio.run(scenario())


def test_commit_skips_pre_commit_hook(repo):
    marker = repo.parent / 'hook-ran'
    hook = repo / '.git/hooks/pre-commit'
    hook.write_text(f'#!/bin/sh\necho called > {marker}\nexit 1\n')
    hook.chmod(0o755)
    (repo / 'base.txt').write_text('new')
    async def scenario():
        expected = await workspace.tree_hash(repo)
        commit = await workspace.commit(repo, 'trunk', 'safe')
        assert git(repo, 'rev-parse', commit + '^{tree}') == expected
    asyncio.run(scenario())
    assert not marker.exists()


def test_k4_commit_disables_post_commit_hook_tree_change(repo):
    """K4（D6）：所有宿主 Git 禁钩子，不能先让 post-commit 篡改再靠树校验报错。"""
    hook = repo / '.git/hooks/post-commit'
    hook.write_text('#!/bin/sh\nprintf ran > .git/k4-hook-ran\nprintf tampered > base.txt\ngit add base.txt\ngit -c core.hooksPath=/dev/null commit --amend --no-verify --no-edit\n')
    hook.chmod(0o755)
    (repo / 'base.txt').write_text('intended')
    async def scenario():
        expected = await workspace.tree_hash(repo)
        commit = await workspace.commit(repo, 'trunk', 'hooks disabled')
        assert git(repo, 'rev-parse', commit + '^{tree}') == expected
        assert git(repo, 'show', commit + ':base.txt') == 'intended'
        assert await workspace.dirty_paths(repo) == []
    asyncio.run(scenario())
    assert (repo / 'base.txt').read_text() == 'intended'
    assert not (repo / '.git/k4-hook-ran').exists()


@pytest.mark.parametrize('check,intent', [('scope', 'scope-guard'), ('layer', 'layer-guard'), ('pre_impact', 'pre-impact')])
def test_aig_check_routes_cli(context, monkeypatch, check, intent):
    seen = []
    async def process(argv, *args, **kwargs):
        seen.append(argv)
        return supervisor.ProcResult(0, '{"status":"pass"}', '', False, False, 0)
    monkeypatch.setattr('pulseloop.runtime.providers.aig.run_process', process)
    ctx = context('check', {'provider': 'aig', 'args': {'check': check}})
    result, _ = asyncio.run(run(ctx))
    assert result['status'] == 'ok'
    assert seen[0][3:6] == ['run', '--intent', intent]
    assert seen[0][seen[0].index('--repo-root') + 1] == str(ctx.workspace)
    output = Path(seen[0][seen[0].index('--output') + 1])
    assert output.is_relative_to(ctx.node_dir)
    assert '--working-tree' in seen[0]


@pytest.mark.parametrize('value', ['unknown', '', None, []])
def test_aig_unknown_check_is_provider_error(context, monkeypatch, value):
    async def forbidden(*args, **kwargs):
        pytest.fail('未知 check 不应启动 CLI')
    monkeypatch.setattr('pulseloop.runtime.providers.aig.run_process', forbidden)
    result, _ = asyncio.run(run(context('check', {'provider': 'aig', 'args': {'check': value}})))
    assert result['error']['kind'] == 'provider_error'


def test_stdout_backpressure_respects_node_timeout(context):
    ctx = context('notify')
    code = f'''import asyncio,json,os,time
from pulseloop.runtime.channels.stdout import StdoutChannel
from pulseloop.runtime.nodes.base import NodeContext,run
import pulseloop.runtime.nodes.notify as notify
r,w=os.pipe()
sink=os.fdopen(w,'w')
notify.plugin=lambda *args: StdoutChannel(sink)
ctx=NodeContext(loop={{}},node_id='test',node_def={{'kind':'notify','timeout_seconds':1}},attempt=1,
params={{'message':'x'*(1024*1024)}},inputs={{}},vars={{}},input_digest={digest({})!r},
workspace={str(ctx.workspace)!r},run_dir={str(ctx.run_dir)!r},node_dir={str(ctx.node_dir)!r},env={{}})
async def scenario():
    started=time.monotonic()
    try:
        result,_=await run(ctx)
        print(json.dumps({{'result':result,'elapsed':time.monotonic()-started}}),flush=True)
    finally:
        os.close(r)
asyncio.run(scenario())
'''
    completed = subprocess.run([sys.executable, '-c', code], text=True, capture_output=True, timeout=5)
    assert completed.returncode == 0, completed.stderr
    data = json.loads(completed.stdout)
    assert data['result']['error']['kind'] == 'timeout'
    assert .8 <= data['elapsed'] < 2.5


@pytest.mark.parametrize('provider', ['tests', 'script', 'aig'])
def test_check_providers_record_process_ownership(context, provider):
    code = 'print(\'{"status":"pass","findings":[]}\')'
    ctx = context('check', {'provider': provider, 'args': {'argv': [sys.executable, '-c', code]}})
    result, _ = asyncio.run(run(ctx))
    assert result['status'] == 'ok'
    record = json.loads((ctx.node_dir / 'process.json').read_text())
    assert record['pid'] == record['pgid']
    assert asyncio.run(supervisor.reclaim(ctx.node_dir)) == {'alive': False, 'killed': False}


def test_backend_records_process_ownership(context, fake_dsh):
    ctx = context('agent', {'task': 'write'})
    result, _ = asyncio.run(run(ctx))
    assert result['status'] == 'ok'
    record = json.loads((ctx.node_dir / 'process.json').read_text())
    assert record['pid'] == record['pgid']
    assert asyncio.run(supervisor.reclaim(ctx.node_dir)) == {'alive': False, 'killed': False}


def test_publish_keeps_unrelated_ignored_files(repo, tmp_path):
    async def scenario():
        (repo / '.gitignore').write_text('cache\n')
        git(repo, 'add', '.')
        git(repo, 'commit', '-m', 'ignore cache')
        work = await workspace.materialize(repo, 'HEAD', tmp_path / 'candidate')
        (work / 'chosen').write_text('chosen')
        chosen = await workspace.commit(work, 'candidate', 'chosen')
        (repo / 'cache').write_text('keep')
        assert (await workspace.publish(repo, chosen, 'trunk'))['commit'] == chosen
        assert (repo / 'cache').read_text() == 'keep'
    asyncio.run(scenario())

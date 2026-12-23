"""fix4: audited recovery windows, identity checks and pre-round guard, real Git/processes."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pulseloop.services.common import Hooks
from pulseloop.services.run import RunOptions, run
from pulseloop.services.resume import resume
from pulseloop.runtime import workspace
from tests.services.services_helpers import git, read_events
from tests.services.test_fix_services import crash_on, opts, program_loop

pytestmark = pytest.mark.integration


def test_interrupted_persisted_and_rolled_back_before_resume(tmp_path, repo, write_loop, monkeypatch):
    from pulseloop.runtime.nodes import base
    loop = program_loop("from pathlib import Path; Path('verified').write_text('GOOD'); print('{}')")
    loop['nodes']['first'] = loop['nodes'].pop('work')
    loop['nodes']['work'] = program_loop("from pathlib import Path; import json,sys; d=Path(json.load(sys.stdin)['run_dir']); "
        "p=Path('partial'); marker=d/'first-run'; "
        "assert not marker.exists() or (not p.exists() and Path('verified').read_text()=='GOOD'); "
        "p.write_text('BAD') if not marker.exists() else None; "
        "Path('verified').write_text('BAD') if not marker.exists() else None; marker.touch(); print('{}')")['nodes']['work']
    loop['edges'] = [{'from':'first','to':'work'}]
    original = base.run
    cut = []
    async def interrupt(ctx, **kw):
        result = await original(ctx, **kw)
        if ctx.node_id == 'work' and not cut:
            cut.append(True)
            raise asyncio.CancelledError()
        return result
    monkeypatch.setattr(base, 'run', interrupt)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    d = tmp_path/'runs/runs/fixes/r1'
    assert not (d/'workspace/partial').exists()
    assert (d/'workspace/verified').read_text() == 'GOOD'
    assert read_events(d)[-1]['type'] == 'node_failed'
    out = asyncio.run(resume(d))
    assert out.status == 'success'
    assert not (d/'workspace/partial').exists()
    assert (d/'workspace/verified').read_text() == 'GOOD'
    assert sum(e['type']=='node_failed' for e in read_events(d)) == 1


@pytest.mark.parametrize('window', ['work', 'gate'])
def test_candidate_refresh_uses_recorded_tree(tmp_path, repo, write_loop, window):
    loop = program_loop("from pathlib import Path; Path('safe').write_text('verified'); print('{}')")
    loop['nodes']['gate'] = {'kind':'gate','params':{'mode':'human'}}
    loop['edges'] = [{'from':'work','to':'gate'}]
    path = write_loop(loop)
    def cut(e, s):
        if e['type']=='node_finished' and e.get('node')==window:
            raise asyncio.CancelledError()
    d = tmp_path/'runs/runs/fixes/r1'
    if window == 'work':
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run(path, opts(tmp_path, repo), hooks=Hooks(on_event=cut)))
    else:
        out = asyncio.run(run(path, opts(tmp_path, repo)))
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(resume(out.run_dir, {'action':'approve','by':'test'}, hooks=Hooks(on_event=cut)))
    (d/'workspace/evil').write_text('UNREVIEWED')
    out = asyncio.run(resume(d))
    assert (out.status, out.stop_reason) == ('failure','unrecoverable')
    assert out.reason.startswith('工作树或提交树与 round_candidate.tree 不符；工作树 ')
    assert not any(e['type']=='round_finished' and e['payload']['accepted'] for e in read_events(d))


@pytest.mark.parametrize('restore_fails', [False, True])
def test_self_commit_forbid_restores_attempt_tree(tmp_path, repo, write_loop, monkeypatch, restore_fails):
    from pulseloop.services.run import Runner
    loop = program_loop("from pathlib import Path; import subprocess; Path('params.yaml').write_text('BAD'); "
        "Path('allowed').write_text('GOOD'); subprocess.run(['git','add','-A'],check=True); "
        "subprocess.run(['git','commit','-qm','self'],check=True); print('{}')")
    loop['boundary'] = {'forbid_paths':['params.yaml'],'on_violation':'revert'}
    if restore_fails:
        async def no_restore(self, tree, paths=None):
            return []
        monkeypatch.setattr(Runner, '_restore', no_restore)
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    events = read_events(out.run_dir)
    if restore_fails:
        assert out.status == 'paused' and out.pause['reason']=='boundary_violation'
        assert any(v['action']=='flagged' for e in events if e['type']=='boundary_violation' for v in e['payload']['violations'])
        assert not any(e['type']=='boundary_resolved' for e in events)
    else:
        assert out.status == 'success'
        assert (out.run_dir/'workspace/params.yaml').read_text() == 'a: 1\n'
        assert (out.run_dir/'workspace/allowed').read_text() == 'GOOD'
        assert git(out.run_dir/'workspace','show','HEAD:params.yaml')=='a: 1'


@pytest.mark.parametrize('origin', ['absent','foreign','same','registered'])
def test_initialization_ownership(tmp_path, repo, write_loop, origin):
    path=write_loop(program_loop("print('{}')"))
    d=tmp_path/'runs/runs/fixes/r1'; ws=d/'workspace';ws.mkdir(parents=True)
    if origin == 'registered':
        ws.rmdir()
        git(repo,'worktree','add','-b','pl/fixes/r1',str(ws),'HEAD')
    marker=ws/'keep';marker.write_text('USER DATA')
    if origin in ('foreign','same'):
        (d/'origin.json').write_text(json.dumps({'loop_path':str(path if origin=='same' else tmp_path/'other.json'),'repo':str(repo)}))
    before={str(p.relative_to(d)):p.read_bytes() for p in d.rglob('*') if p.is_file()}
    out=asyncio.run(run(path,opts(tmp_path,repo)))
    if origin in ('same','registered'):
        assert out.status=='success'
    else:
        assert out.status=='invalid' and out.errors[0]['code']=='RUN_DIR_FOREIGN'
        assert before=={str(p.relative_to(d)):p.read_bytes() for p in d.rglob('*') if p.is_file()}


def test_missing_workspace_is_classified_without_log_write(tmp_path,repo,write_loop):
    loop=program_loop("print('{}')");loop['nodes']['work']={'kind':'gate','params':{'mode':'human'}}
    out=asyncio.run(run(write_loop(loop),opts(tmp_path,repo)))
    before=(out.run_dir/'events.jsonl').read_bytes()
    git(repo,'worktree','remove','--force',str(out.run_dir/'workspace'))
    again=asyncio.run(resume(out.run_dir,{'action':'approve','by':'test'}))
    assert again.status=='invalid' and again.errors[0]['code']=='WORKSPACE_MISSING'
    assert again.run_dir==out.run_dir and before==(out.run_dir/'events.jsonl').read_bytes()


def test_missing_publish_target_keeps_response_identity(tmp_path,repo,write_loop):
    # 起跑前预检要求目标分支存在；这里在节点运行中删掉它，发布时才发现不存在
    git(repo,'branch','target');ref=repo/'.git/refs/heads/target'
    loop=program_loop(f"from pathlib import Path; Path('x').write_text('x'); Path({str(ref)!r}).unlink(); print('{{}}')")
    loop['publish']={'to':'target','require_human':False}
    out=asyncio.run(run(write_loop(loop),opts(tmp_path,repo)))
    assert (out.status,out.stop_reason)==('failure','unrecoverable')
    assert out.run_dir==tmp_path/'runs/runs/fixes/r1'
    assert out.reason.startswith('目标分支 target 不存在；已接纳的提交') and 'fetch . pl/fixes/r1:target' in out.reason
    assert read_events(out.run_dir)[-1]['payload']['reason']==out.reason


def test_drift_reason_propagates(tmp_path,repo,write_loop):
    loop=program_loop("print('{}')");loop['nodes']['work']={'kind':'gate','params':{'mode':'human'}}
    out=asyncio.run(run(write_loop(loop),opts(tmp_path,repo)))
    (out.run_dir/'workspace/drift').write_text('changed')
    out=asyncio.run(resume(out.run_dir,{'action':'approve','by':'test'}))
    es=read_events(out.run_dir)
    assert out.status=='failure' and out.reason.startswith('工作树或提交树与 round_candidate.tree 不符；工作树 ')
    assert es[-1]['payload']['reason']==out.reason and out.reason in es[-1]['because']
    # 2026-10-29 engine-fix3（B9）：暂停没人回答时漂移，回答不落盘、不发 resumed；暂停中不能结束本轮，直接 run_finished
    assert not any(e['type'] in ('human_action','resumed','round_finished') for e in es)
    assert '回答未应用' in out.warning


def test_existing_run_rejected_before_store_create(tmp_path,repo,write_loop,monkeypatch):
    from pulseloop.kernel.store import Store
    path=write_loop(program_loop("print('{}')"));out=asyncio.run(run(path,opts(tmp_path,repo)))
    log=out.run_dir/'events.jsonl';log.write_bytes(log.read_bytes()+b'{"incomplete":')
    before={p.name:p.read_bytes() for p in out.run_dir.iterdir() if p.is_file()}
    def forbidden(*a,**kw):
        pytest.fail('Store.create must not be entered for existing nonempty log')
    monkeypatch.setattr(Store,'create',forbidden)
    again=asyncio.run(run(path,opts(tmp_path,repo)))
    assert again.errors[0]['code']=='RUN_DIR_EXISTS'
    assert before=={p.name:p.read_bytes() for p in out.run_dir.iterdir() if p.is_file()}


@pytest.mark.parametrize('verdict', ['fail','pass','warn'])
def test_reentry_precondition_before_new_round(tmp_path,repo,write_loop,verdict):
    flag=tmp_path/'guard.json';flag.write_text('"pass"')
    loop=program_loop("print('{}')")
    loop['nodes']['guard']={'kind':'check','params':{'provider':'script','args':{'argv':[sys.executable,'-c',
        f"import json; print(json.dumps(dict(status=json.load(open({str(flag)!r})),findings=[])))"]}}}
    loop['nodes']['done']=program_loop("print('{}')")['nodes']['work'];loop['nodes']['done']['ends']='success'
    loop['edges']=[{'from':'work','to':'guard'},{'from':'guard','to':'done','when':{'field':'status','in':['pass','warn','fail']}}]
    loop['iteration']={'max_rounds':2,'pause':['builtin:rounds 1'],'reentry':{'precondition':'guard'}}
    out=asyncio.run(run(write_loop(loop),opts(tmp_path,repo)));assert out.status=='paused'
    flag.write_text(json.dumps(verdict))
    out=asyncio.run(resume(out.run_dir,{'action':'continue','by':'test'}))
    es=read_events(out.run_dir);rounds=[e for e in es if e['type']=='round_started']
    rules=[e for e in es if e['type']=='rule_evaluated' and e['payload']['key']=='/iteration/reentry/precondition']
    assert len(rules)==1 and rules[0]['payload']['output']['passed']==(verdict!='fail')
    if verdict=='fail':
        assert out.status=='failure' and len(rounds)==1
        assert '第 2 轮未开始' in out.reason
    else:
        assert out.status=='success' and len(rounds)==2 and rules[0]['seq']<rounds[1]['seq']


@pytest.mark.parametrize('slot', ['accept','exit','decide'])
def test_iteration_process_reclaimed_on_resume(tmp_path,repo,write_loop,slot):
    loop=program_loop("print('{}')")
    output={'accept':True} if slot=='accept' else {'decision':'stop','stop_reason':'rounds'}
    code=("import os,time,json,sys; from pathlib import Path; d=Path(json.load(sys.stdin)['run_dir']); "
          "p=d/'old.pid'; first=not p.exists(); p.write_text(str(os.getpid())) if first else None; "
          "time.sleep(60) if first else None; "
          "print("+repr(json.dumps(output))+")")
    prog={'argv':[sys.executable,'-c',code],'timeout_seconds':90}
    loop['iteration']={'max_rounds':2, slot:([{'program':prog}] if slot=='exit' else {'program':prog} if slot=='accept' else prog)}
    path=write_loop(loop);d=tmp_path/'runs/runs/fixes/r1'
    launcher=("import asyncio; from pulseloop.services.run import run,RunOptions; "
        f"asyncio.run(run({str(path)!r},RunOptions(repo={str(repo)!r},run_root={str(tmp_path/'runs')!r},run_id='r1')))")
    parent=subprocess.Popen([sys.executable,'-c',launcher],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
    old=None
    try:
        deadline=time.monotonic()+15
        while not (d/'old.pid').exists() and parent.poll() is None and time.monotonic()<deadline:
            time.sleep(.02)
        assert (d/'old.pid').exists(), parent.stderr.read().decode() if parent.poll() is not None else 'not started'
        old=int((d/'old.pid').read_text());parent.kill();parent.wait(timeout=5)
        assert list((d/'programs').glob('*/process.json'))
        out=asyncio.run(resume(d))
        assert out.status=='success'
        with pytest.raises(ProcessLookupError): os.kill(old,0)
    finally:
        if parent.poll() is None: parent.kill();parent.wait()
        if old:
            try:os.killpg(old,signal.SIGKILL)
            except ProcessLookupError:pass


def test_mismatched_empty_run_rejected_before_store(tmp_path,repo,write_loop,monkeypatch):
    from pulseloop.kernel.store import Store
    loop=program_loop("print('{}')");path=write_loop(loop)
    d=tmp_path/'runs/runs/fixes/r1';d.mkdir(parents=True)
    old={**loop,'description':'different'}
    (d/'loop.json').write_text(json.dumps(old));(d/'events.jsonl').write_bytes(b'')
    before={p.name:p.read_bytes() for p in d.iterdir()}
    def forbidden(*a,**kw):
        pytest.fail('Store.create called before definition mismatch refusal')
    monkeypatch.setattr(Store,'create',forbidden)
    out=asyncio.run(run(path,opts(tmp_path,repo)))
    assert out.errors[0]['code']=='RUN_DIR_EXISTS'
    assert before=={p.name:p.read_bytes() for p in d.iterdir()}


def test_unreclaimed_session_keeps_existing_pause(tmp_path,repo,write_loop,monkeypatch):
    from pulseloop.runtime import supervisor
    async def stuck(node_dir):
        return {'alive':True,'killed':False}
    monkeypatch.setattr(supervisor,'reclaim',stuck)
    from pulseloop.services.run import Runner
    graceful=Runner.interrupt_orphans
    async def crash_only(self):
        return None
    monkeypatch.setattr(Runner,'interrupt_orphans',crash_only)  # 模拟 SIGKILL 没来得及收尾
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(program_loop("print('{}')")),opts(tmp_path,repo),hooks=crash_on('node_started')))
    monkeypatch.setattr(Runner,'interrupt_orphans',graceful)
    d=tmp_path/'runs/runs/fixes/r1'
    out=asyncio.run(resume(d));before=(d/'events.jsonl').read_bytes()
    again=asyncio.run(resume(d,{'action':'continue','by':'test'}))
    assert again.status=='paused' and again.pause['seq']==out.pause['seq']
    assert before==(d/'events.jsonl').read_bytes()

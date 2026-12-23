"""fix4：审计反例经真实创建/CLI 路径验证；模型只用本地脚本回复。"""
import asyncio
import copy
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from pulseloop.interfaces import cli, creator
from pulseloop.authoring import programs
from tests.interfaces.test_create import SPEC, GOOD, Scripted, TtyStdin, _design, _patch, _run
from tests.interfaces.test_creator import CATALOG, run_eval

pytestmark = pytest.mark.fast_contract
BUILD = {"fills": GOOD, "done": True}
YES = {"consistent": True}
ROOT = Path(__file__).resolve().parents[2]


def create(replies, **kw):
    return asyncio.run(creator.create('写 README', model_client=Scripted(replies), catalog=CATALOG, env={}, **kw))


def test_readback_verifies_current_loop_after_external_mutation(monkeypatch):
    from pulseloop.interfaces import creation
    original=creation.validate
    def mutate(loop,*args,**kwargs):
        errors=original(loop,*args,**kwargs)
        loop['iteration']['max_rounds']=99
        return errors
    monkeypatch.setattr(creation,'validate',mutate)
    confirmed=[]
    async def confirm(p):confirmed.append(p['stage']);return ''
    out=create([_design(),BUILD],confirm=confirm)
    assert not out.ok and out.reason.startswith('COMPILER_BUG') and confirmed==['spec']


@pytest.mark.parametrize('stdin', ['', '\n'])
def test_eof_at_either_confirmation_cancels_without_files(tmp_path, monkeypatch, capsys, stdin):
    _patch(monkeypatch, Scripted([_design(), BUILD, YES]))
    monkeypatch.setattr(sys, 'stdin', TtyStdin(stdin))
    p, tr = tmp_path/'loop.json', tmp_path/'transcript.jsonl'
    code, response = _run(capsys, 'create', 'x', '--loop', str(p), '--transcript', str(tr))
    assert code == 1 and response['errors'][0]['code'] == 'CANCELLED'
    assert not p.exists() and not p.with_name(p.name+'.design.json').exists()
    entries = [json.loads(line) for line in tr.read_text().splitlines()]
    assert entries and entries[-1]['content'] == '输入结束，取消创建。'


def test_readback_requirement_change_reconfirms_and_persists_final_spec(tmp_path, monkeypatch, capsys):
    first, final = copy.deepcopy(SPEC), copy.deepcopy(SPEC)
    first['boundary']['network'] = True
    final['boundary']['network'] = False
    model = Scripted([_design(first), BUILD, _design(final), {'fills': [], 'done': True}])
    _patch(monkeypatch, model)
    monkeypatch.setattr(sys, 'stdin', TtyStdin('\n改需求：禁止联网\n\n\n'))
    p=tmp_path/'loop.json'
    code, response = _run(capsys, 'create', 'x', '--loop', str(p))
    assert code == 0
    assert response['result']['spec'] == final
    assert json.loads(Path(response['result']['design_path']).read_text())['spec'] == final
    assert response['result']['loop']['boundary']['network'] is False
    assert 'draft / notes / say / ask / ready' in model.prompts[2]


@pytest.mark.parametrize('phase', ['design', 'build'])
def test_ask_takes_priority_over_transition_and_commands(phase):
    asked, executed, confirmations = [], [], []
    async def answer(q):
        asked.append(q)
        assert not executed
        return '回答'
    async def confirm(p):
        confirmations.append(p['stage'])
        if phase == 'design':
            assert asked
        return ''
    replies = ([_design(ask='需要什么？'), _design(), BUILD, YES] if phase == 'design' else
               [_design(), {**BUILD, 'ask':'先回答？'}, BUILD, YES])
    out = create(replies, answer=answer, confirm=confirm,
                 hooks={'fill':lambda line, errors:executed.append(line)})
    assert out.ok and len(asked) == 1 and executed == GOOD
    assert confirmations == ['spec', 'readback']


@pytest.mark.parametrize('key,bad', [('means',[]),('means',{}),('means',False),('back_to',[]),
                                    ('back_to',4),('exhausted',[]),('exhausted',{}),('exhausted',''),
                                    ('max',True)])
def test_malformed_hard_spec_is_feedback_then_recoverable(key,bad):
    draft=copy.deepcopy(SPEC);draft['steps'][0]['on_fail'][key]=bad
    out=create([_design(draft),_design(),BUILD,YES])
    assert out.ok and out.turns == 3
    assert any(key in e['content'] for e in out.transcript if e['role']=='system')


@pytest.mark.parametrize('literal', ['1e999', '1'+'0'*400])
def test_overflow_draft_is_protocol_error_without_partial_files(tmp_path,monkeypatch,capsys,literal):
    raw=json.dumps(_design()).replace('"rounds": 1','"rounds": 1, "budget": {"cost": '+literal+'}')
    _patch(monkeypatch,Scripted([raw]*3))
    p=tmp_path/'loop.json'
    code,response=_run(capsys,'create','x','--auto','--loop',str(p))
    assert code == 1 and response['errors'][0]['code']=='CREATE_FAILED'
    assert '合法 JSON' in response['errors'][0]['message'] and list(tmp_path.iterdir())==[]


def test_sidecars_use_complete_filename_and_collision_is_preflight(tmp_path,monkeypatch,capsys):
    for name in ['shared.yaml','shared.json']:
        _patch(monkeypatch,Scripted([_design(),BUILD,YES]))
        code,response=_run(capsys,'create','x','--auto','--loop',str(tmp_path/name))
        assert code==0 and Path(response['result']['design_path']).name==name+'.design.json'
    p=tmp_path/'other.json'; side=p.with_name(p.name+'.design.json');side.write_text('keep')
    model=Scripted([]);_patch(monkeypatch,model)
    code,response=_run(capsys,'create','x','--auto','--loop',str(p))
    assert code==1 and response['errors'][0]['code']=='FILE_EXISTS'
    assert side.read_text()=='keep' and not p.exists() and model.prompts==[]


def test_design_directory_failure_leaves_no_loop(tmp_path,monkeypatch,capsys):
    p=tmp_path/'loop.json';p.with_name(p.name+'.design.json').mkdir()
    model=Scripted([]);_patch(monkeypatch,model)
    code,response=_run(capsys,'create','x','--auto','--loop',str(p))
    assert code==1 and response['errors'][0]['code']=='BAD_PATH' and not p.exists() and not model.prompts


@pytest.mark.parametrize('existing',[False,True])
def test_pair_second_replace_failure_rolls_back(tmp_path,monkeypatch,existing):
    paths=(tmp_path/'loop.json',tmp_path/'loop.json.design.json')
    if existing:
        for p in paths:p.write_text('old '+p.name);p.chmod(0o640)
    original=os.replace
    def replace(source,target):
        if Path(target)==paths[1]:raise OSError('injected second replacement failure')
        return original(source,target)
    monkeypatch.setattr(os,'replace',replace)
    with pytest.raises(OSError,match='second replacement'):
        cli._write_create_pair(paths,({'loop':1},{'spec':1}),existing)
    assert not list(tmp_path.glob('.*.tmp'))
    for p in paths:
        if existing:
            assert p.read_text()=='old '+p.name and p.stat().st_mode & 0o777==0o640
        else:assert not p.exists()


def test_pair_serializes_both_before_any_write(tmp_path):
    paths=(tmp_path/'loop.json',tmp_path/'loop.json.design.json')
    with pytest.raises(ValueError):cli._write_create_pair(paths,({'ok':1},{'bad':float('inf')}),False)
    assert list(tmp_path.iterdir())==[]


def test_relocated_program_binds_from_saved_loop_directory(tmp_path,monkeypatch,capsys):
    assets=tmp_path/'assets';assets.mkdir();output=tmp_path/'out'/'loop.json'
    doc={'node_id':'demo','command':{'argv':['/usr/bin/true']},'input':'json_stdin',
         'output':'json_stdout','timeout_seconds':5,'output_schema':{'type':'object'},'params_schema':{'type':'object'}}
    (assets/'demo.node.yaml').write_text(json.dumps(doc))
    from tests.authoring.test_compile import step,spec
    source=spec(step('p','program',program={'node_file':'demo.node.yaml'}))
    _patch(monkeypatch,Scripted([_design(source),{'fills':[{'node':'p','path':'params.args','value':{}}],'done':True}]))
    code,response=_run(capsys,'create','x','--auto','--dir',str(assets),'--loop',str(output))
    assert code==0
    saved=json.loads(output.read_text());ref=saved['nodes']['p']['params']['node_file']
    assert ref=='../assets/demo.node.yaml' and programs.check_loop(saved,output.parent)==[]
    assert saved==response['result']['loop'] and any(ref in line for line in response['result']['explain'])


@pytest.mark.integration
def test_sigint_preserves_incremental_transcript(tmp_path):
    child=tmp_path/'child.py'
    child.write_text('''import asyncio,sys,os,signal
signal.signal(signal.SIGINT,signal.default_int_handler)  # W5：从后台 shell 起的 pytest 会让子进程继承“忽略 SIGINT”，先恢复默认
from pathlib import Path
from pulseloop.interfaces import cli
from pulseloop.runtime.models import deepseek
from tests.interfaces.test_create import Scripted,_design,GOOD
root=Path(sys.argv[1])
class Waiting(Scripted):
 async def complete(self,*args,**kwargs):
  if len(self.prompts)==2:
   (root/'ready').write_text('ready')
   await asyncio.Event().wait()
  return await super().complete(*args,**kwargs)
os.environ['DEEPSEEK_API_KEY']='offline-test'
cli._installed=lambda:{}
deepseek.DeepSeekModel=lambda:Waiting([_design(),{'fills':GOOD[:1],'done':False}])
cli.main(['create','x','--auto','--loop',str(root/'loop.json'),'--transcript',str(root/'trace.jsonl')])
''')
    env={**os.environ,'PYTHONPATH':str(ROOT/'src')+os.pathsep+str(ROOT)}
    with subprocess.Popen([sys.executable,str(child),str(tmp_path)],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as proc:
        try:
            deadline=time.monotonic()+10
            while not (tmp_path/'ready').exists():
                assert proc.poll() is None and time.monotonic()<deadline
                time.sleep(.02)
            before=(tmp_path/'trace.jsonl').read_text()
            assert sum(json.loads(x)['role']=='model' for x in before.splitlines())==2
            proc.send_signal(signal.SIGINT);proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:proc.kill();proc.wait()
    assert (tmp_path/'trace.jsonl').read_text()==before
    assert not (tmp_path/'loop.json').exists() and not (tmp_path/'loop.json.design.json').exists()


def test_failure_eval_rejects_audit_mutants():
    fixture=run_eval.FIXTURES/'coding_loop'
    report=asyncio.run(run_eval.eval_fixture(fixture,model='fake'));assert report['ok']
    broken=copy.deepcopy(report['loop'])
    review=next(n for n,nd in broken['nodes'].items() if nd['kind']=='judge')
    next(e for e in broken['edges'] if e['from']==review and 'on_failure' not in e.get('when',{}))['when']={'else':True}
    assert not asyncio.run(run_eval.review_block_path(broken,fixture))
    fixture=run_eval.FIXTURES/'ui-locate'
    report=asyncio.run(run_eval.eval_fixture(fixture,model='fake'));assert report['ok']
    broken=copy.deepcopy(report['loop'])
    fine=next(n for n,nd in broken['nodes'].items() if nd['params'].get('node_file')=='scripts/ground_fine.node.yaml')
    miss=next(e['to'] for e in broken['edges'] if e['from']==fine and e.get('when',{}).get('equals') is False)
    broken['edges']=[e for e in broken['edges'] if not(e['from']==fine and e['to']==miss)]
    assert not asyncio.run(run_eval.fine_miss_path(broken,fixture))
    broken=copy.deepcopy(report['loop']);broken['nodes'][miss]['params']['node_file']='scripts/capture_full.node.yaml'
    assert not asyncio.run(run_eval.coarse_miss_path(broken,fixture))

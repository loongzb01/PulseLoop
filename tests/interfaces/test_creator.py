"""编译创建协议：真实 compiler/verify/schema，脚本模型与本地 HTTP；外部重录单独运行。"""
import asyncio
import copy
import json
import os
import sys
from pathlib import Path

import pytest
from pulseloop.authoring import catalog as C
from pulseloop.interfaces import creator, creation
from pulseloop.kernel import graph, types
from pulseloop.runtime.models.base import ModelResult
from pulseloop.runtime.models.deepseek import DeepSeekModel
from tests.authoring.test_compile import step, spec

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'evals'))
import run_eval
from tests.authoring.test_catalog import INSTALLED as CATALOG_INSTALLED, with_default_backend
INSTALLED = with_default_backend(CATALOG_INSTALLED)   # E-12：缺省 backend 要在清单里
CATALOG = C.build(INSTALLED, [])
SPEC = spec(step('write', maximum=2), step('tests', 'check', maximum=2, back='write'))
GOOD = [{'node':'write','path':'params.task','value':'改代码'},
        {'node':'tests','path':'params.provider','value':'tests'},
        {'node':'tests','path':'params.args','value':{'command':'pytest -q'}}]
# write 的执行者不在其中：agent/judge 的 backend/model 由设计稿 with 决定（缺省 codex + 清单默认），不是洞。
CONSISTENT = {'consistent':True}  # 不会消耗：回读不再调用模型

class Scripted:
    default_model = 'scripted'
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
    async def complete(self, prompt, **kwargs):
        self.calls.append({'prompt':prompt, 'system':kwargs.get('system')})
        reply = self.replies.pop(0)
        return ModelResult(reply if isinstance(reply,str) else json.dumps(reply,ensure_ascii=False),
                           {'input_tokens':100,'output_tokens':10,'total_tokens':110})

def design(draft=SPEC, ready=True, ask='', say='', notes=None):
    return {'draft':draft,'notes':notes or [],'ready':ready,'ask':ask,'say':say}

def build(fills=(), done=False, ask='', say=''):
    return {'fills':list(fills),'done':done,'ask':ask,'say':say}

def create(model, **kw):
    cat=kw.pop('catalog', CATALOG)
    return asyncio.run(creator.create('写 README',model_client=model,catalog=cat,env={},**kw))

def test_compile_fill_readback_context_and_notes():
    draft=copy.deepcopy(SPEC)
    draft['stop']['rounds']={'value':1,'assumed':True}
    notes=[{'at':'/stop/rounds','text':'未说明轮数，assumed 一轮'}]
    said=[]; confirmed=[]
    async def confirm(payload):
        confirmed.append(payload)
        return ''
    m=Scripted([design(draft,notes=notes),build(GOOD,done=True)])
    out=create(m,confirm=confirm,hooks={'say':said.append})
    assert out.ok and out.turns==2 and len(m.calls)==2 and not creation.compiler.verify(out.spec,out.loop)
    assert [c['stage'] for c in confirmed]==['spec','readback']
    lines=confirmed[0]['lines']
    assert lines[0]=='按描述设计了以下 loop' and lines[-1]=='认可就开始创建；要改哪里直接说'
    assert '| 步骤 |' in '\n'.join(lines) and '不严谨的地方与我的补充：' in lines
    assert any('/stop/rounds' in line and 'assumed' in line for line in lines)
    assert out.notes==notes and confirmed[1]['fills']==out.fills
    assert len(creation.render_fills(out.fills))==len(GOOD)
    assert '只能用目录里的命令创建' not in m.calls[0]['system']
    assert '每个 step 字段闭集' in m.calls[0]['system']
    assert 'holes' in m.calls[1]['prompt'] and 'explain' in m.calls[1]['prompt']
    assert '## 用户的描述' not in m.calls[1]['prompt'] and '七条规则' not in m.calls[1]['system']
    assert all(set(h) == {'node','path','kind','hint','prefill'} | ({'choices'} if h['kind'] in {'backend','provider'} else set())
               for h in creation.design_check(draft,CATALOG).holes)

@pytest.mark.parametrize('change,code', [
    (lambda d:d.pop('schema'),'DESIGN_SCHEMA'),
    (lambda d:d['stop'].update(rounds=True),'DESIGN_SCHEMA'),
    (lambda d:d['steps'][0]['on_fail'].update(back_to='missing'),'UNKNOWN_STEP'),
    (lambda d:d['stop'].update(progress='越来越好'),'PROGRESS_NOT_RULE'),
    (lambda d:d['steps'][0].update(kind='gate'),'KIND_NO_FAIL')])
def test_invalid_design_returns_to_model_before_confirmation(change,code):
    bad=copy.deepcopy(SPEC);change(bad);confirmed=[]
    async def confirm(p):confirmed.append(p);return ''
    m=Scripted([design(bad),design(),build(GOOD,done=True)])
    out=create(m,confirm=confirm)
    assert out.ok and code in m.calls[1]['prompt'] and len(confirmed)==2

@pytest.mark.parametrize('node,path,value,code', [
    ('write','retry.max',9,'HOLE_ONLY'),('write','params',{},'HOLE_ONLY'),
    ('missing','params.task','oops','HOLE_ONLY'),('write','params.task',42,'SCHEMA_TYPE'),
    ('tests','params.args',[],'SCHEMA_TYPE')])
def test_hole_only_and_schema_rollback(node,path,value,code):
    bad={'node':node,'path':path,'value':value}
    m=Scripted([design(),build([bad],done=True),build(GOOD,done=True)])
    out=create(m)
    assert out.ok and code in m.calls[2]['prompt']
    assert 'retry' not in out.loop['nodes']['write'] and out.loop['nodes']['write']['infra_retries']==2

@pytest.mark.parametrize('change', [{'revise_spec':True,'say':'改为两轮'}])
def test_structure_revision_reconfirms_and_preserves_fills(change):
    revised=copy.deepcopy(SPEC);revised['stop']['rounds']=2
    m=Scripted([design(),build(GOOD),change,design(revised),build(done=True)])
    confirmations=[]
    async def confirm(p):confirmations.append(p['stage']);return ''
    out=create(m,confirm=confirm)
    assert out.ok and out.loop['iteration']['max_rounds']==2 and out.fills==GOOD
    assert confirmations==['spec','spec','readback'] and '完整 draft' in m.calls[3]['prompt']


def test_missing_hole_or_placeholder_cannot_done():
    m=Scripted([design(),build(GOOD[:1],done=True),build([GOOD[1],{**GOOD[2],'value':{'command':'<待填写>'}}],done=True),build(GOOD[2:],done=True)])
    out=create(m)
    assert out.ok and 'HOLE_REQUIRED' in m.calls[2]['prompt'] and '占位符' in m.calls[3]['prompt']


def test_readback_verifier_mismatch_stops_without_human_confirmation(monkeypatch):
    original=creation.compiler.verify
    def broken(source,loop,executors=None):
        changed=copy.deepcopy(loop);changed['iteration']['max_rounds']=9
        return original(source,changed,executors)
    monkeypatch.setattr(creation.compiler,'verify',broken)
    seen=[]
    async def confirm(p):seen.append(p['stage']);return ''
    out=create(Scripted([design(),build(GOOD,done=True)]),confirm=confirm)
    assert not out.ok and out.reason.startswith('COMPILER_BUG') and seen==['spec'] and not out.explain

@pytest.mark.parametrize('phase',['design','fill'])
def test_ask_priority_and_user_reply(phase):
    asked=[]
    async def answer(q):asked.append(q);return '回答'
    replies=([design(ask='谁审批？'),design(),build(GOOD,done=True)] if phase=='design' else
             [design(),build(GOOD,done=True,ask='检查怎么跑？'),build(GOOD,done=True)])
    m=Scripted(replies);out=create(m,answer=answer)
    assert out.ok and len(asked) == 1
    assert '回答' in m.calls[-1 if phase == 'fill' else 1]['prompt']


def test_auto_asks_and_question_limit():
    out=create(Scripted([design(ask='谁批准？')]*3))
    assert not out.ok and out.turns==3 and 'ask' in out.reason
    asked=[]
    async def answer(q):asked.append(q);return '我'
    m=Scripted([design(ask='a？b？c？'),design(ask='谁？'),design(),build(GOOD,done=True)])
    assert create(m,answer=answer).ok and asked==['谁？']


def test_bad_json_and_budgets():
    out=create(Scripted(['bad','[1]',{'ready':'x'}]))
    assert not out.ok and '连续 3 次' in out.reason
    out=create(Scripted([design(ready=False)]*4),max_turns=3)
    assert not out.ok and out.turns==3 and '轮数上限' in out.reason
    out=create(Scripted([design(ready=False)]*4),max_tokens=200)
    assert not out.ok and out.turns==2 and 'token 上限' in out.reason


def test_catalog_overflow_fallback_and_prompt_metrics():
    installed = copy.deepcopy(INSTALLED)
    installed['providers'][0]['args'][0]['help'] = '说明' * 600
    cat = C.build(installed, [])
    said=[];m=Scripted([design(),build(GOOD,done=True)])
    out=create(m,catalog=cat,hooks={'say':said.append})
    assert out.ok and any('降级' in s for s in said)
    assert out.prompt_tokens['catalog']<=2000 and out.prompt_tokens['system']==C.token_count(m.calls[0]['system'])

@pytest.mark.parametrize('as_text',[True,False])
def test_catalog_still_too_long_fails_before_model(as_text):
    cat='x'*9000 if as_text else C.build({'channels':[{'name':'large','help':'长'*3000}]},[])
    m=Scripted([]);out=create(m,catalog=cat)
    assert not out.ok and out.turns==0 and '超限' in out.reason


def program_catalog(tmp_path):
    doc={'node_id':'demo','command':{'argv':['python3','demo.py']},'input':'json_stdin','output':'json_stdout',
         'timeout_seconds':5,'output_schema':{'type':'object'},'params_schema':{'type':'object','required':['size'],
         'additionalProperties':False,'properties':{'size':{'type':'integer','enum':[256,512],'default':512}}}}
    (tmp_path/'demo.node.yaml').write_text(json.dumps(doc))
    return C.build({},C.scan_node_files(tmp_path))

@pytest.mark.parametrize('value',[128,'bad',None,True])
def test_program_hole_checks_original_parameter_schema(tmp_path,value):
    cat=program_catalog(tmp_path)
    source=spec(step('p','program',program={'node_file':'demo.node.yaml'}))
    bad={'node':'p','path':'params.args.size','value':value}
    m=Scripted([design(source),build([bad],done=True),build([{**bad,'value':512}],done=True)])
    out=create(m,catalog=cat,program_dir=tmp_path)
    assert out.ok and 'PROGRAM_ARGS' in m.calls[2]['prompt'] and out.loop['nodes']['p']['params']['args']=={'size':512}


def test_rendered_catalog_scans_program_contracts(tmp_path):
    cat=program_catalog(tmp_path);source=spec(step('p','program',program={'node_file':'demo.node.yaml'}))
    m=Scripted([design(source),build([{'node':'p','path':'params.args.size','value':512}],done=True)])
    assert create(m,catalog=C.render(cat,'design'),program_dir=tmp_path).ok


@pytest.mark.integration
def test_real_deepseek_client_against_local_http(monkeypatch):
    replies = [design(), build(GOOD, done=True), CONSISTENT]
    bodies = []

    async def scenario():
        async def handle(reader, writer):
            headers = await reader.readuntil(b"\r\n\r\n")
            size = int(next(h.split(b":", 1)[1] for h in headers.split(b"\r\n") if h.lower().startswith(b"content-length:")))
            bodies.append(json.loads(await reader.readexactly(size)))
            data = {"choices": [{"message": {"content": json.dumps(replies.pop(0), ensure_ascii=False)},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050}}
            body = json.dumps(data).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
            writer.close()
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        monkeypatch.setenv("PULSELOOP_DEEPSEEK_BASE_URL", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        async with server:
            return await creator.create("改代码", model_client=DeepSeekModel(), catalog=CATALOG,
                                        env={"DEEPSEEK_API_KEY": "fake-key"})
    out = asyncio.run(scenario())
    assert out.ok and out.turns == 2 and out.usage["total_tokens"] == 2100
    assert bodies[0]["model"] == "deepseek-v4-flash" and bodies[0]["response_format"] == {"type": "json_object"}
    assert "对话协议" in bodies[0]["messages"][0]["content"] and "改代码" in bodies[0]["messages"][1]["content"]


@pytest.mark.fast_contract
def test_run_eval_replays_coding_loop():
    report = asyncio.run(run_eval.run("fake", "coding_loop"))
    assert set(report) == {"model", "fixtures", "passed", "total", "success_rate"}
    assert report["total"] == 1 and report["passed"] == 1 and report["success_rate"] == 1.0
    f = report["fixtures"][0]
    assert set(f) == {"fixture", "ok", "creator_ok", "reason", "validate", "structure", "must", "turns", "usage", "loop", "binding", "prompt_tokens"}
    assert f["ok"] and f["validate"] == [] and f["turns"] >= 1
    meta = json.loads((run_eval.FIXTURES / "coding_loop" / "creator_transcript.jsonl").read_text().splitlines()[0])
    assert meta["model"] == "scripted-offline" and meta["protocol"] == "compile-fill/2"
    assert f["usage"] == {}  # 协议迁移回放没有新模型调用，不沿用原真实录制的 token 用量。
    assert all(set(i) == {"item", "expected", "actual", "ok"} for i in f["structure"])
    assert [m["assertion"] for m in f["must"]] == json.loads(
        (run_eval.FIXTURES / "coding_loop" / "expected.json").read_text())["must"]


@pytest.mark.fast_contract
def test_pattern_counts_and_structure_mismatch():
    loop = json.loads((ROOT / "tests" / "contracts" / "examples" / "loop_ui_locate.json").read_text())
    counts = run_eval.pattern_counts(loop)
    assert counts["branch_field"] == 2 and counts["retry"] == 1 and counts["fanout"] == 0
    items = {i["item"]: i for i in run_eval.structure(loop, {"nodes": {"program": {"min": 9}}, "vars": ["instruction"],
                                                            "boundary": {"network": False}})}
    assert not items["nodes.program"]["ok"] and items["vars"]["ok"] and not items["boundary.network"]["ok"]
    assert run_eval._verdicts('```json\n[{"ok": "true"}]\n```', ["x"])[0]["ok"]
    assert not run_eval._verdicts("乱码", ["x"])[0]["ok"]


EXTERNAL_SKIP = (
    "跳过：运行本 external 用例要设 PULSELOOP_RUN_EXTERNAL=1 与 DEEPSEEK_API_KEY 再跑 pytest，例如 "
    "PULSELOOP_RUN_EXTERNAL=1 PYTHONPATH=src .venv/bin/python -m pytest -m external tests/interfaces/test_creator.py；"
    "这个开关只守 pytest 用例。主动录制另用 PYTHONPATH=src .venv/bin/python evals/run_eval.py "
    "--model deepseek-v4-flash --fixture coding_loop --record，它会调真实模型、产生费用，不受 PULSELOOP_RUN_EXTERNAL 保护")


def assert_fixture_passed(report, name):
    """H-04：评测报告里该夹具最终合格（ok），不只是创建完成；不合格时点出结构、must、绑定里第一个不合格的项。"""
    results = [r for r in report["fixtures"] if r["fixture"] == name]
    assert len(results) == 1 and not results[0].get("skipped"), report["fixtures"]
    result = results[0]
    assert result["creator_ok"], result["reason"]
    assert result["ok"], run_eval.first_failure(result)


@pytest.mark.external
def test_real_model_coding_loop():
    if not os.environ.get("PULSELOOP_RUN_EXTERNAL") or not os.environ.get("DEEPSEEK_API_KEY"):
        pytest.skip(EXTERNAL_SKIP)
    report = asyncio.run(run_eval.run("deepseek-v4-flash", "coding_loop"))
    assert_fixture_passed(report, "coding_loop")


@pytest.mark.parametrize('have,ok', [('.agent/', True), ('.agent', True), ('.', True),
                                   ('.agent/unrelated/', False), ('.agentx/', False)])
def test_expected_paths_require_actual_coverage(have, ok):
    items = run_eval.structure({'boundary': {'forbid_paths': [have]}}, {'boundary': {'forbid_paths_include': ['.agent/']}})
    assert items[0]['ok'] is ok


@pytest.mark.parametrize('publish,ok', [(None, False), ({'to': 'other'}, False), ({'to': 'main'}, True),
                                      ({'to': 'main', 'require_human': False}, False)])
def test_expected_publish_checks_target_and_default_human(publish, ok):
    loop = {'publish': publish} if publish else {}
    items = run_eval.structure(loop, {'publish': {'to': 'main', 'require_human': True}})
    assert all(i['ok'] for i in items) is ok


@pytest.mark.parametrize('expected', [{'typo': True}, {'nodes': {'agent': {'minimum': 1}}},
    {'nodes': {'agnt': {'min': 1}}}, {'patterns': {'retry': {'mn': 1}}}, {'patterns': {'brnch': {'min': 1}}},
    {'iteration': {'accept_include': []}}, {'iteration': {'metrics': {'mn': 1}}},
    {'boundary': {'write_path_include': []}}, {'boundary': {'budget': {'round': 1}}},
    {'publish': {'require_humans': True}}, {'vars': {'mn': 1}}])
def test_unknown_expected_fields_never_pass(expected):
    items = run_eval.structure({}, expected)
    assert items and not all(i['ok'] for i in items)


def test_invalid_expected_stops_before_creator(tmp_path, monkeypatch):
    (tmp_path / 'expected.json').write_text('{"supported": true, "typo": 1}')
    async def forbidden(*a, **kw):
        pytest.fail('invalid expected must not call creator')
    monkeypatch.setattr(creator, 'create', forbidden)
    out = asyncio.run(run_eval.eval_fixture(tmp_path, model='fake'))
    assert not out['ok'] and out['turns'] == 0 and out['reason'] == 'expected 无效'


def test_fake_must_audit_requires_matching_artifact_digest():
    loop = {'schema': 'pulseloop.loop/2', 'name': 'a', 'nodes': {}, 'edges': []}
    raw = json.dumps({'results': [{'assertion': '语义判断', 'ok': True, 'reason': '录制理由'}]})
    async def check(digest, artifact):
        return await run_eval.audit(run_eval.ReplayModel([{'role': 'audit', 'content': raw, 'artifact_digest': digest}]),
                                    artifact, ['语义判断'], model=None)
    digest = run_eval.artifact_digest(loop)
    assert asyncio.run(check(digest, loop))[0][0]['ok']
    for old, artifact in [(None, loop), ('bad', loop), (digest, {**loop, 'name': 'changed'})]:
        verdicts, _, _ = asyncio.run(check(old, artifact))
        assert not verdicts[0]['ok'] and '不可复用' in verdicts[0]['reason']
    assert not run_eval._verdicts(raw, ['另一个断言'])[0]['ok']


def test_deterministic_must_cannot_reuse_stale_positive_audit():
    from evals.checks import deterministic
    loop = {'nodes': {'g': {'kind': 'gate', 'params': {'mode': 'human'}}}}
    assert deterministic(loop, '没有任何人工门禁') is False
    assert deterministic({'nodes': {}}, '没有任何人工门禁') is True
    assert deterministic(loop, '需要语义判读') is None
    exp = json.loads((run_eval.FIXTURES / 'ui-locate/expected.json').read_text())
    good = json.loads((ROOT / 'tests/contracts/examples/loop_ui_locate.json').read_text())
    static = [m for m in exp['must'] if m not in run_eval.SIMULATED_MUST]
    assert len(static) == len(exp['must']) - 2  # 粗定位 miss 和精定位耗尽均由 simulate 检查
    assert all(deterministic(good, m) is True for m in static)
    assert all(deterministic(good, m) is None for m in exp['must'] if m in run_eval.SIMULATED_MUST)
    good['nodes']['not_found'].pop('ends')
    assert deterministic(good, exp['must'][2]) is None
    good['nodes']['ground_fine']['retry'].pop('when')
    assert deterministic(good, exp['must'][1]) is False


def test_fine_retry_exhausted_must_uses_simulate():
    """钉死 ground_fine 两次 found=false：好定义走 miss 收尾；交换精定位出边的变体不许成功。"""
    import copy
    fixture = run_eval.FIXTURES / 'ui-locate'
    good = json.loads((ROOT / 'tests/contracts/examples/loop_ui_locate.json').read_text())
    assert asyncio.run(run_eval.fine_miss_path(good, fixture)) is False  # 仅通知失败不能替代 found=false 返回
    good['nodes']['not_found'] = {'kind': 'program', 'params': {'node_file': 'scripts/convert.node.yaml'}, 'ends': 'failure'}
    assert asyncio.run(run_eval.fine_miss_path(good, fixture)) is True
    no_ends = copy.deepcopy(good)
    no_ends['nodes']['not_found'].pop('ends')
    assert asyncio.run(run_eval.fine_miss_path(no_ends, fixture)) is True  # 返回 false 才是依据
    swapped = copy.deepcopy(good)   # 审计 F8 的最小变体：found=true → not_found，found=false → convert
    for e in swapped['edges']:
        if e['from'] == 'ground_fine':
            e['to'] = 'not_found' if e['to'] == 'convert' else 'convert'
    assert asyncio.run(run_eval.fine_miss_path(swapped, fixture)) is False
    no_fine = copy.deepcopy(good)
    no_fine['nodes']['ground_fine']['params']['node_file'] = 'scripts/renamed.node.yaml'
    assert asyncio.run(run_eval.fine_miss_path(no_fine, fixture)) is False


def test_ui_program_assets_execute_offline_and_simulate_binds(tmp_path):
    import subprocess
    import yaml
    from jsonschema import validate
    fixture = run_eval.FIXTURES / 'ui-locate'
    cat = run_eval.catalog_for(fixture)
    assert len(cat['installed']['programs']) == 5
    assert all(C.token_count(C.render(cat, part)) <= 2000 for part in ('design', 'fill'))  # 五个程序也不必降级

    def execute(name, params, inputs):
        path = fixture / 'scripts' / (name + '.node.yaml')
        doc = yaml.safe_load(path.read_text())
        request = {'params': params, 'inputs': inputs, 'vars': {}, 'workspace': str(tmp_path), 'run_dir': str(tmp_path)}
        result = subprocess.run([sys.executable, str(path.with_suffix('').with_suffix('.py'))], input=json.dumps(request),
                                text=True, capture_output=True, timeout=5, check=True, cwd=tmp_path, env={})
        out = json.loads(result.stdout)
        validate(params, doc['params_schema'])
        validate(out, doc['output_schema'])
        return out
    captured = execute('capture_full', {}, {})
    coarse = execute('ground_coarse', {'instruction': '点击保存'}, {'capture': captured})
    crop = execute('crop', {'size': 512}, {'coarse': coarse})
    fine = execute('ground_fine', {'instruction': '保存'}, {'crop': crop})
    converted = execute('convert', {}, {'fine': fine})
    assert captured['image'] == 'tmp/fake-screen.png'
    assert converted == {'found': True, 'x': 720.0, 'y': 135.0, 'confidence': 1, 'reason': ''}
    missing = execute('ground_coarse', {'instruction': '不存在'}, {'capture': captured})
    assert missing['found'] is False and missing['reason'] and 'point' not in missing
    coarse_miss = execute('convert', {}, {'coarse': missing})
    assert coarse_miss['found'] is False and coarse_miss['reason'] and 'x' not in coarse_miss
    failed_fine = execute('ground_fine', {'instruction': '不存在'}, {'crop': crop})
    failed_convert = execute('convert', {}, {'fine': failed_fine})
    assert failed_convert['found'] is False and failed_convert['reason'] and 'x' not in failed_convert
    assert list(tmp_path.iterdir()) == []  # 假图路径不触碰真实屏幕或写文件。
    loop = json.loads((ROOT / 'tests/contracts/examples/loop_ui_locate.json').read_text())
    bound = asyncio.run(run_eval.simulate_binding(loop, fixture))
    assert bound['ok'] and bound['simulation']['status'] == 'success'
    assert {'capture', 'ground_coarse', 'crop', 'ground_fine', 'convert'} <= {
        x['node'] for x in bound['simulation']['path'] if x['step'] == 'run'}
    loop['nodes']['capture']['params']['node_file'] = 'missing.node.yaml'
    broken = asyncio.run(run_eval.simulate_binding(loop, fixture))
    assert not broken['ok'] and broken['simulation'] is None


def test_recorded_audit_digest_is_bound_at_replay(tmp_path, monkeypatch):
    expected = {'supported': True, 'must': ['消息是否清楚']}
    (tmp_path / 'expected.json').write_text(json.dumps(expected))
    (tmp_path / 'description.md').write_text('发出清楚的消息')
    model = Scripted([design(), build([{'node':'write','path':'params.task','value':'hello'}, *GOOD[1:]], done=True),
                      {'results': [{'assertion': '消息是否清楚', 'ok': True, 'reason': '清楚'}]}])
    class LocalModel:
        META = DeepSeekModel.META
        def __new__(cls):
            return model
    monkeypatch.setattr('pulseloop.runtime.models.deepseek.DeepSeekModel', LocalModel)
    recorded = asyncio.run(run_eval.eval_fixture(tmp_path, model='local-stub', record=True))
    assert recorded['ok']
    path = tmp_path / run_eval.TRANSCRIPT
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    digest = run_eval.artifact_digest(recorded['loop'])
    assert entries[0]['artifact_digest'] == digest
    audit = next(e for e in entries if e['role'] == 'audit')
    assert audit['artifact_digest'] == digest
    assert audit['audit_questions_digest'] == run_eval.audit_questions_digest(expected['must'])
    assert asyncio.run(run_eval.eval_fixture(tmp_path, model='fake'))['ok']
    for entry in entries:
        if entry['role'] == 'model':
            entry['content'] = entry['content'].replace('hello', 'changed')
    path.write_text(''.join(json.dumps(e) + '\n' for e in entries))
    stale = asyncio.run(run_eval.eval_fixture(tmp_path, model='fake'))
    assert not stale['ok'] and '不可复用' in stale['must'][0]['reason']


def test_simulate_binding_catches_broken_input_template():
    loop = {'schema': 'pulseloop.loop/2', 'name': 'bad_input', 'nodes': {
        'a': {'kind': 'model', 'params': {'prompt': 'a', 'output_schema': {'type': 'object', 'required': ['nested'],
            'properties': {'nested': {'type': 'object'}}}}},
        'b': {'kind': 'notify', 'params': {'message': '{{inputs.a.nested.absent}}'}}},
        'edges': [{'from': 'a', 'to': 'b'}]}
    out = asyncio.run(run_eval.simulate_binding(loop, run_eval.FIXTURES / 'coding_loop'))
    assert not out['ok'] and out['simulation']['problems']


def test_analysis_direct_summary_dependency_still_waits_for_approval():
    from pulseloop.authoring import mutations
    from pulseloop.services.simulate import simulate
    loop = mutations.init('analysis', template='analysis')['result']
    out = asyncio.run(simulate(loop, answer=None))
    assert out.status == 'paused' and out.pause['node'] == 'approve'
    assert 'report' not in {s['node'] for s in out.data['path'] if s['step'] == 'run'}
    out = asyncio.run(simulate(loop))
    assert out.status == 'success' and not out.data['problems']


def test_run_eval_replays_ui_locate_with_binding():
    result = asyncio.run(run_eval.run('fake', 'ui-locate'))['fixtures'][0]
    assert result['ok'] and result['binding']['ok']
    assert result['prompt_tokens']['catalog'] <= 2000 < result['prompt_tokens']['system']
    miss = next(m for m in result['must'] if m['assertion'] in run_eval.SIMULATED_MUST)
    assert miss['ok'] and 'simulate' in miss['reason']


def test_deterministic_parallel_and_gate_assertions():
    from evals.checks import deterministic
    nodes = {str(i): {'kind': 'model'} for i in range(4)}
    nodes['start'] = {'kind': 'program'}
    loop = {'nodes': nodes, 'edges': [{'from': 'start', 'to': str(i)} for i in range(4)]}
    assert deterministic(loop, '四个分析 model 并行')
    loop['edges'].append({'from': '0', 'to': '1'})
    assert not deterministic(loop, '四个分析 model 并行')
    loop['edges'].pop()
    nodes['middle'] = {'kind': 'program'}
    loop['edges'].extend([{'from': '0', 'to': 'middle'}, {'from': 'middle', 'to': '1'}])
    assert not deterministic(loop, '四个分析 model 并行')
    del loop['edges'][-2:]
    del nodes['middle']
    loop['edges'].pop()
    assert not deterministic(loop, '四个分析 model 并行')
    loop = {'nodes': {**{str(i): {'kind': 'check'} for i in range(5)}, 'g': {'kind': 'gate'},
                      'n': {'kind': 'notify'}},
            'edges': [{'from': str(i), 'to': 'g'} for i in range(5)] + [
                {'from': 'g', 'to': 'n', 'when': {'field': 'verdict', 'equals': 'pass'}}]}
    assert deterministic(loop, '五个 check 汇入一个 all_pass gate')
    assert deterministic(loop, 'gate pass 才 notify')
    loop['edges'][-1].pop('when')
    assert not deterministic(loop, 'gate pass 才 notify')


@pytest.mark.parametrize("models, join, extra, ready", [
    ("abcde", "all", [{"from": "a", "to": "e"}], "abcd"),
    ("abcd", "any", [{"from": "a", "to": "b", "when": {"field": "flag", "equals": True}}], "abcd"),
    ("abcd", "all", [{"from": "a", "to": "b", "when": {"field": "flag", "equals": True}}], "acd"),
    ("abcd", "all", [{"from": "a", "to": "merge"}, {"from": "b", "to": "merge"}], "abcd"),
], ids=["four-of-five", "join-any", "join-all", "shared-merge"])
def test_f06_parallel_assertion_matches_model_dispatch(models, join, extra, ready):
    from evals.checks import deterministic
    from pulseloop.kernel import scheduler
    from tests.kernel.kernel_helpers import Sim

    program = {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["local"]}}
    nodes = {"start": program}
    for node in models:
        nodes[node] = {"kind": "model", "params": {"prompt": "local",
                       "output_schema": {"type": "object", "properties": {"flag": {"const": False}}}}}
    nodes["b"]["join"] = join
    if extra[0]["to"] == "merge":
        nodes["merge"] = program
    loop = {"schema": "pulseloop.loop/2", "name": "analysis", "nodes": nodes,
            "edges": [{"from": "start", "to": node} for node in models] + extra}
    assert not types.validate("loop", loop)
    assert not graph.check(loop)

    sim = Sim(loop).start()
    sim.run_node("start", 1, {})
    dispatched = {dispatch.node for dispatch in scheduler.plan(loop, sim.s).ready}
    assert dispatched == set(ready)
    assert deterministic(loop, "四个分析 model 并行") == (len(dispatched) >= 4)


@pytest.mark.parametrize("when, ends, skipped, ready", [
    ({"on_failure": True}, None, {"recover"}, {"a", "b", "c", "d"}),
    (None, None, set(), {"a", "c", "d", "recover"}),
    (None, "success", set(), set()),
    (None, "failure", set(), set()),
], ids=["skip-failure-route", "pending-recovery", "success-end", "failure-end"])
def test_f06_parallel_assertion_follows_skip_and_round_end(when, ends, skipped, ready):
    from evals.checks import deterministic
    from pulseloop.kernel import scheduler
    from tests.kernel.kernel_helpers import Sim

    program = {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["local"]}}
    model = {"kind": "model", "params": {"prompt": "local", "output_schema": {"type": "object"}}}
    nodes = {"start": program.copy(), **dict.fromkeys("abcd", model)}
    edges = [{"from": "start", "to": node} for node in "abcd"]
    if ends:
        nodes["start"]["ends"] = ends
    else:
        nodes["recover"] = program
        recovery = {"from": "start", "to": "recover"}
        if when is not None:
            recovery["when"] = when
        edges += [recovery, {"from": "recover", "to": "b"}]
    loop = {"schema": "pulseloop.loop/2", "name": "analysis", "nodes": nodes, "edges": edges}
    assert not types.validate("loop", loop)
    assert not graph.check(loop)

    sim = Sim(loop).start()
    sim.run_node("start", 1, {})
    plan = scheduler.plan(loop, sim.s)
    assert plan.round_outcome == ends
    assert {item.node for item in plan.skip} == skipped
    assert {item.node for item in plan.ready} == ready
    count = sum(nodes[item.node]["kind"] == "model" for item in plan.ready)
    assert deterministic(loop, "四个分析 model 并行") == (count >= 4)


@pytest.mark.parametrize("case, expected, batches", [
    ("prior-already-ready", True, ["prior", "source", "a b c d"]),
    ("prior-ends", False, ["prior"]),
    ("prior-skipped", True, ["prior", "source", "a b c d"]),
    ("pattern-independent", True, ["source", "a c d b"]),
    ("pattern-routed", True, ["prior", "source", "a b c d"]),
    ("human-prior", True, ["prior", "source", "a b c d"]),
])
def test_f06_parallel_uses_reachable_round_states(case, expected, batches, monkeypatch):
    from evals.checks import deterministic
    from pulseloop.kernel import scheduler
    from pulseloop.services.simulate import simulate

    program = {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["local"]}}
    model = {"kind": "model", "params": {"prompt": "local", "output_schema": {"type": "object"}}}
    nodes = {"source": program.copy(), **dict.fromkeys("abcd", model)}
    edges = [{"from": "source", "to": node} for node in "abcd"]
    outputs = {}
    if case.startswith("pattern"):
        schema = {"type": "object", "required": ["code"], "properties": {"code": {"type": "string", "pattern": "^A$"}}}
        sampled = "prior" if case == "pattern-routed" else "source"
        nodes[sampled] = {"kind": "model", "params": {"prompt": "local", "output_schema": schema}}
        outputs[sampled] = {"code": "A"}
        if case == "pattern-routed":
            edges.append({"from": "prior", "to": "source", "when": {"field": "code", "equals": "A"}})
    else:
        nodes["prior"] = program.copy()
        edges.append({"from": "prior", "to": "source"})
        if case == "prior-ends":
            nodes["prior"]["ends"] = "success"
        elif case == "prior-skipped":
            nodes["recover"] = program
            edges += [{"from": "prior", "to": "recover", "when": {"on_failure": True}},
                      {"from": "recover", "to": "b"}]
        elif case == "human-prior":
            nodes["prior"] = {"kind": "gate", "params": {"mode": "human", "prompt": "继续？"}}
        else:
            edges.append({"from": "prior", "to": "b"})
    loop = {"schema": "pulseloop.loop/2", "name": "analysis", "nodes": nodes, "edges": edges}
    assert not types.validate("loop", loop)
    assert not graph.check(loop)

    observed = []
    real_plan = scheduler.plan

    def observe(*args, **kwargs):
        plan = real_plan(*args, **kwargs)
        if plan.ready:
            observed.append({item.node for item in plan.ready})
        return plan

    with monkeypatch.context() as patch:
        patch.setattr(scheduler, "plan", observe)
        outcome = asyncio.run(simulate(loop, outputs=outputs))
    assert outcome.status == "success" and not outcome.errors and outcome.data["problems"] == []
    assert observed == [set(batch.split()) for batch in batches]
    assert deterministic(loop, "四个分析 model 并行") is expected


def _write_fake_eval_fixture(fixture, draft, must=(), *, prompts=None):
    (fixture / "description.md").write_text("按要求处理。")
    (fixture / "expected.json").write_text(json.dumps({
        "supported": True, "milestone": "M1", "must": list(must),
    }, ensure_ascii=False))
    checked = creation.design_check(draft, run_eval.catalog_for(fixture), fixture)
    assert not checked.errors
    fills = []
    for hole in checked.holes:
        values = {"params.args": {}, "params.model": "deepseek-v4-flash", "params.provider": hole.get("choices", [None])[0],
                  "params.message": "done", "params.channel": "stdout",
                  "params.prompt": (prompts or {}).get(hole["node"], "offline"),
                  "params.output_schema": {"type": "object"}}
        fills.append({"node": hole["node"], "path": hole["path"], "value": values[hole["path"]]})
    replies = [design(draft), build(fills, done=True)]
    path = fixture / run_eval.TRANSCRIPT
    path.write_text("".join(json.dumps({"role": "model", "content": json.dumps(reply)}) + "\n" for reply in replies))
    return path


def test_f06_fake_batch_scores_unicode_template_keys(tmp_path, monkeypatch, capsys):
    parents = lambda *nodes: [{"step": node} for node in nodes]
    rule = "四个分析 model 并行"
    for key, name in [("0", "ascii"), ("²", "object-key")]:
        fixture = tmp_path / name
        fixture.mkdir()
        program = {"schema": "pulseloop.node/2", "node_id": "prior", "description": "offline",
                   "command": {"argv": ["local"]}, "input": "json_stdin", "output": "json_stdout",
                   "timeout_seconds": 5, "network": False,
                   "params_schema": {"type": "object", "additionalProperties": False},
                   "output_schema": {"type": "object", "enum": [{"values": {key: "ok"}}, {"values": ["ok"]}]}}
        (fixture / "prior.node.yaml").write_text(json.dumps(program))
        draft = spec(step("prior", "program", after=[], program={"node_file": "prior.node.yaml"}),
                     step("source", "model", after=parents("prior")),
                     *(step(n, "model", after=parents("source")) for n in "abcd"),
                     step("finish", "notify", after=parents(*"abcd"), ends="success"))
        _write_fake_eval_fixture(fixture, draft, [rule], prompts={"source": "{{inputs.prior.values." + key + "}}"})

    monkeypatch.setattr(run_eval, "FIXTURES", tmp_path)
    assert run_eval.main(["--model", "fake"]) == 0
    raw, summary = capsys.readouterr().out.rstrip().rsplit("\n", 1)
    report = json.loads(raw)
    assert (report["passed"], report["total"], summary) == (2, 2, "成功率 2/2")
    assert [item["fixture"] for item in report["fixtures"]] == ["ascii", "object-key"]
    for item in report["fixtures"]:
        assert item["creator_ok"] and item["validate"] == [] and item["binding"]["ok"]
        assert item["must"] == [{"assertion": rule, "ok": True, "reason": "确定性检查"}]


@pytest.mark.parametrize("hold, passed", [(False, True), (True, False)], ids=["equals", "hold"])
def test_f06_fake_cli_uses_bound_output_contract(tmp_path, monkeypatch, capsys, hold, passed):
    fixture = tmp_path / ("hold" if hold else "equals")
    fixture.mkdir()
    node = {
        "schema": "pulseloop.node/2", "node_id": "route", "description": "offline", "command": {"argv": ["local"]},
        "input": "json_stdin", "output": "json_stdout", "timeout_seconds": 5, "network": False,
        "params_schema": {"type": "object", "additionalProperties": False},
        "output_schema": {"type": "object", "required": ["route"], "properties": {"route": {"const": "GO"}}},
    }
    (fixture / "route.node.yaml").write_text(json.dumps(node))

    go = {"step": "prior", "when": {"field": "route", "equals": "GO"}}
    prior = step("prior", "program", after=[{"step": "root"}] if hold else [], program={"node_file": "route.node.yaml"})
    prefix = [step("root", "model", after=[]), prior,
              step("source", "model", after=[{"step": "root"}]), step("hold", "notify", after=[go])] if hold else [
        prior, step("source", "model", after=[go])]
    draft = spec(*prefix, *(step(n, "model", after=[{"step": "source"}, {"step": "hold"}] if hold and n == "b"
                                else [{"step": "source"}]) for n in "abcd"),
                 step("finish", "notify", after=[{"step": n} for n in "abcd"], ends="success"))
    _write_fake_eval_fixture(fixture, draft, ["四个分析 model 并行"])
    monkeypatch.setattr(run_eval, "FIXTURES", tmp_path)

    status = run_eval.main(["--model", "fake"])
    raw, summary = capsys.readouterr().out.rstrip().rsplit("\n", 1)
    report = json.loads(raw)
    [result] = report["fixtures"]
    assert result["creator_ok"] and result["validate"] == [] and result["binding"]["ok"]
    assert result["must"] == [{"assertion": "四个分析 model 并行", "ok": passed, "reason": "确定性检查"}]
    assert (report["passed"], report["total"], status, summary) == (int(passed), 1, int(not passed), f"成功率 {int(passed)}/1")


@pytest.mark.parametrize("route", ["GO", "STOP"], ids=["skipped", "dispatched"])
@pytest.mark.parametrize("default", [False, True], ids=["no-default", "default"])
def test_binding_samples_only_dispatched_programs(tmp_path, monkeypatch, capsys, route, default):
    from pulseloop.services import simulate as simulator

    fixture = tmp_path / "route"
    fixture.mkdir()
    node = {"schema": "pulseloop.node/2", "description": "offline", "command": {"argv": ["local"]},
            "input": "json_stdin", "output": "json_stdout", "timeout_seconds": 5, "network": False,
            "params_schema": {"type": "object", "additionalProperties": False}}
    code = {"type": "string", "pattern": "^[A-Z]{2}$"}
    if default:
        code["default"] = "OK"
    for nid, key, leaf in [("prior", "route", {"const": route}), ("backup", "code", code)]:
        (fixture / f"{nid}.node.yaml").write_text(json.dumps({
            **node, "node_id": nid,
            "output_schema": {"type": "object", "required": [key], "properties": {key: leaf}},
        }))
    def from_prior(value):
        return [{"step": "prior", "when": {"field": "route", "equals": value}}]

    draft = spec(step("prior", "program", after=[], program={"node_file": "prior.node.yaml"}),
                 step("done", "notify", after=from_prior("GO"), ends="success"),
                 step("backup", "program", after=from_prior("STOP"), ends="success",
                      program={"node_file": "backup.node.yaml"}))
    _write_fake_eval_fixture(fixture, draft)
    minimal = simulator.minimal
    backup_samples = []

    def observed(schema):
        if schema.get("required") == ["code"]:
            backup_samples.append(schema)
        return minimal(schema)

    monkeypatch.setattr(simulator, "minimal", observed)
    monkeypatch.setattr(run_eval, "FIXTURES", tmp_path)
    status = run_eval.main(["--model", "fake"])
    raw, summary = capsys.readouterr().out.rstrip().rsplit("\n", 1)
    result = json.loads(raw)["fixtures"][0]
    assert result["creator_ok"] and result["validate"] == []
    passed = route == "GO" or default
    assert (status, summary, result["binding"]["ok"]) == (int(not passed), f"成功率 {int(passed)}/1", passed)
    assert len(backup_samples) == int(route == "STOP")
    if passed:
        trace = [(item["step"], item.get("node")) for item in result["binding"]["simulation"]["path"]]
        assert ("skip" if route == "GO" else "run", "backup") in trace
    else:
        assert any("backup" in error and "输出未通过 output_schema" in error for error in result["binding"]["errors"])
    if route == "GO":
        (fixture / "backup.node.yaml").unlink()
        broken = asyncio.run(run_eval.simulate_binding(result["loop"], fixture))
        assert not broken["ok"] and any(error["code"] == "NODE_FILE" for error in broken["errors"])


@pytest.mark.parametrize("indirect", [False, True], ids=["direct", "indirect"])
def test_f06_hard_dependency_rejects_bound_positive_audit(tmp_path, monkeypatch, capsys, indirect):
    fixture = tmp_path / "hard-dependency"
    fixture.mkdir()
    rule = "四个分析 model 并行"
    parents = lambda *nodes: [{"step": node} for node in nodes]
    predecessor = "relay" if indirect else "a"
    relay = [step("relay", "model", after=parents("a"))] if indirect else []
    draft = spec(step("prior", "gate", after=[]), step("source", "model", after=parents("prior")),
                 *(step(n, "model", after=parents("source", predecessor) if n == "b" else parents("source"))
                   for n in "abcd"),
                 *relay, step("finish", "notify", after=parents(*"abcd"), ends="success"))
    path = _write_fake_eval_fixture(fixture, draft, [rule])
    original = asyncio.run(run_eval.eval_fixture(fixture, model="fake"))
    assert original["creator_ok"] and not original["validate"] and original["binding"]["ok"]
    entry = {"role": "audit", "artifact_digest": run_eval.artifact_digest(original["loop"]),
             "audit_questions_digest": run_eval.audit_questions_digest([rule]),
             "content": json.dumps({"results": [{"assertion": rule, "ok": True, "reason": "本地肯定对照"}]})}
    with path.open("a") as file:
        file.write(json.dumps(entry) + "\n")
    monkeypatch.setattr(run_eval, "FIXTURES", tmp_path)
    assert run_eval.main(["--model", "fake"]) == 1
    raw, summary = capsys.readouterr().out.rstrip().rsplit("\n", 1)
    assert summary == "成功率 0/1"
    [result] = json.loads(raw)["fixtures"]
    assert result["binding"]["ok"]
    assert result["must"] == [{"assertion": rule, "ok": False, "reason": "确定性检查"}]


def test_creator_and_eval_reject_network_node_file(tmp_path):
    doc = {"node_id": "net", "command": {"argv": ["true"]}, "input": "json_stdin", "output": "json_stdout",
           "timeout_seconds": 5, "output_schema": {"type": "object"}, "params_schema": {"type":"object"}, "network": True}
    (tmp_path / "net.node.yaml").write_text(json.dumps(doc))
    cat = C.build({}, C.scan_node_files(tmp_path))
    source = spec(step('net', 'program', program={'node_file':'net.node.yaml'}))
    m = Scripted([design(source), build([{'node':'net','path':'params.args','value':{}}], done=True), build(done=True)])
    out = create(m, catalog=cat, program_dir=tmp_path, max_turns=3)
    assert not out.ok and 'NETWORK_CONFLICT' in m.calls[-1]['prompt']
    binding = asyncio.run(run_eval.simulate_binding(out.loop, tmp_path))
    assert not binding['ok'] and binding['simulation'] is None


def test_design_and_fill_phases_use_their_own_catalog():
    """设计段 system 只带设计段目录；填空段 system 带填空段目录与填空协议，不带设计稿字段表。各自 ≤2000。"""
    m=Scripted([design(),build(GOOD,done=True)])
    out=create(m)
    assert out.ok, out.reason
    design_part, fill_part = C.render(CATALOG,'design'), C.render(CATALOG,'fill')
    design_system, fill_system = m.calls[0]['system'], m.calls[1]['system']
    assert design_part in design_system and fill_part not in design_system
    assert fill_part in fill_system and creator.PROTOCOL_FILL in fill_system and '设计稿字段' not in fill_system
    assert out.prompt_tokens['catalog'] == C.token_count(design_part) <= 2000
    assert out.prompt_tokens['fill_catalog'] == C.token_count(fill_part) <= 2000
    assert out.prompt_tokens['fill_system'] == C.token_count(fill_system)

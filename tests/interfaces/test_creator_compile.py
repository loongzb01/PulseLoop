"""用户 README 场景与 MCP 阶段闸的跨路径回归。"""
import asyncio
import copy
import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from pulseloop.interfaces import creation
from pulseloop.interfaces.mcp import create_server
from pulseloop.services.common import digest
from tests.authoring.test_compile import step, spec
from tests.interfaces.test_create import Scripted, _design, _patch, _run
from tests.interfaces.test_mcp import build, call


def test_readme_cli_persists_failure_edges_from_lines_and_purpose(tmp_path, monkeypatch, capsys):
    source = spec(step('write', does='写 README'),
                  step('lines', 'check', maximum=2, back='write', exhausted='ask'),
                  step('purpose', 'judge', maximum=2, back='write', exhausted='ask'))
    source['boundary']['write'] = ['README.md']
    source['approve_before_publish'] = True
    holes = creation.design_check(source, {}).holes
    fills = [{'node': h['node'], 'path': h['path'],
              'value': {'command': 'test $(wc -l < README.md) -le 100'} if h['path'] == 'params.args'
              else h['prefill']} for h in holes]
    notes = [{'at': '/stop/rounds', 'text': '未要求继续迭代，assumed 一轮'}]
    _patch(monkeypatch, Scripted([{**_design(source), 'notes': notes}, {'fills': fills, 'done': True}]))
    target = tmp_path / 'readme.json'
    code, response = _run(capsys, 'create', 'README 不超过一百行，讲清用途；耗尽请人决定', '--auto', '--loop', str(target))
    assert code == 0, response
    loop = json.loads(target.read_text())
    record = json.loads(target.with_name(target.name + '.design.json').read_text())
    assert set(record) == {'spec', 'notes', 'holes', 'loop_digest', 'readback'}
    assert record == creation.record(source, notes, fills, loop)
    assert record['loop_digest'] == digest(loop) and record['readback'] is True
    assert creation.compiler.verify(record['spec'], loop) == []
    failures = [e for e in loop['edges'] if e.get('when') == {'on_failure': True}]
    assert failures == [{'from': 'lines', 'to': 'ask_lines', 'when': {'on_failure': True}},
                        {'from': 'purpose', 'to': 'ask_purpose', 'when': {'on_failure': True}}]
    assert loop['nodes']['lines']['retry']['from'] == loop['nodes']['purpose']['retry']['from'] == 'write'


def test_mcp_structure_commands_not_tools_after_compile():
    """R2：十一个结构命令不注册成 MCP 工具（编译后调用也只得到 UNKNOWN_COMMAND）；init 仍按阶段拒绝。"""
    async def scenario():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            await build(session)
            listed = {t.name for t in (await session.list_tools()).tools}
            before = copy.deepcopy(server.loop)
            for name in ('add', 'remove', 'then', 'branch', 'retry', 'fanout', 'iterate', 'boundary', 'publish', 'set', 'var'):
                assert name not in listed and name not in server.definitions
                result = await call(session, name, a='a')
                assert result['errors'][0]['code'] == 'UNKNOWN_COMMAND', (name, result)
            result = await call(session, 'init', name='a')
            assert result['errors'][0]['code'] == 'PHASE' and '改结构请 revise_spec' in result['errors'][0]['message']
            assert server.loop == before
    asyncio.run(scenario())


def test_mcp_verify_failure_stops_session(tmp_path):
    async def scenario():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            await build(session)
            server.loop['iteration']['max_rounds'] = 2
            assert (await call(session, 'validate'))['ok']
            result = await call(session, 'readback')
            assert result['errors'][0]['code'] == 'COMPILER_BUG'
            assert (await call(session, 'save', path=str(tmp_path / 'bad.json')))['errors'][0]['code'] == 'COMPILER_BUG'
            assert not list(tmp_path.iterdir())
    asyncio.run(scenario())


def test_mcp_schema_and_compile_errors_are_design_feedback():
    async def scenario():
        async with create_connected_server_and_client_session(create_server()) as session:
            for source, code in [({}, 'DESIGN_SCHEMA'),
                (spec(step('x', back='missing')), 'UNKNOWN_STEP'),
                ({**spec(step('x')), 'stop': {'rounds': 1, 'progress': '逐渐变好'}}, 'PROGRESS_NOT_RULE')]:
                result = await call(session, 'design_check', draft=source)
                assert result['errors'][0]['code'] == code
                assert not (await call(session, 'confirm_spec', digest='x'))['ok']
    asyncio.run(scenario())


def test_mcp_program_catalog_fill_and_save_relocation(tmp_path, monkeypatch):
    from tests.interfaces.test_creator import program_catalog
    from pulseloop.authoring import programs
    assets = tmp_path / 'assets'
    assets.mkdir()
    program_catalog(assets)
    monkeypatch.chdir(tmp_path)
    async def scenario():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            assert (await call(session, 'catalog', dir=str(assets)))['ok']
            source = spec(step('p', 'program', program={'node_file': 'demo.node.yaml'}))
            checked = await call(session, 'design_check', draft=source)
            assert checked['ok'], checked
            assert (await call(session, 'confirm_spec', digest=checked['result']['digest']))['ok']
            rejected = await call(session, 'fill', node='p', path='params.args.size', value=7)
            assert rejected['errors'][0]['code'] == 'PROGRAM_ARGS'
            assert (await call(session, 'fill', node='p', path='params.args.size', value=512))['ok']
            assert (await call(session, 'validate'))['ok']
            assert (await call(session, 'readback'))['ok']
            target = tmp_path / 'output' / 'program.json'
            assert (await call(session, 'save', path=str(target)))['ok']
            loop = json.loads(target.read_text())
            record = json.loads(target.with_name(target.name + '.design.json').read_text())
            assert loop['nodes']['p']['params']['node_file'] == '../assets/demo.node.yaml'
            assert programs.check_loop(loop, target.parent) == []
            assert creation.compiler.verify(record['spec'], loop) == []
    asyncio.run(scenario())


def test_missing_program_rejected_during_design(tmp_path):
    from tests.interfaces.test_creator import Scripted, create, design
    source = spec(step('p', 'program', program={'node_file': 'missing.node.yaml'}))
    out = create(Scripted([design(source)]), max_turns=1, program_dir=tmp_path)
    assert not out.ok and not out.loop['nodes']
    assert 'PROGRAM_UNAVAILABLE' in out.transcript[-1]['content']


def test_changed_program_contract_is_rechecked_before_readback(tmp_path):
    from tests.interfaces.test_creator import program_catalog, Scripted, create, design, build
    cat = program_catalog(tmp_path)
    source = spec(step('p', 'program', program={'node_file': 'demo.node.yaml'}))
    async def filled(*_):
        (tmp_path / 'demo.node.yaml').unlink()
    out = create(Scripted([design(source), build([{'node': 'p', 'path': 'params.args.size', 'value': 512}], done=True)]),
                 catalog=cat, program_dir=tmp_path, hooks={'fill': filled}, max_turns=2)
    assert not out.ok and not out.explain and 'NODE_FILE' in out.transcript[-1]['content']


def test_recompile_drops_values_that_no_longer_fit_program_schema(tmp_path):
    from tests.interfaces.test_creator import program_catalog
    cat = program_catalog(tmp_path)
    source = spec(step('p', 'program', program={'node_file': 'demo.node.yaml'}))
    old = [{'node': 'p', 'path': 'params.args.size', 'value': 512}]
    cat['installed']['programs'][0]['params_schema']['properties']['size']['enum'] = [256]
    compiled = creation.design_check(source, cat)
    assert creation.restore(compiled.loop, compiled.holes, old, cat) == []
    assert any(e['code'] == 'HOLE_REQUIRED' for e in creation.validate(compiled.loop, compiled.holes, [], tmp_path))


@pytest.mark.parametrize('value,valid', [({'count': None}, True), ({'count': 2}, True),
                                       ({'count': 'bad'}, False), ({'count': 2, 'extra': 1}, False)])
def test_program_object_hole_preserves_refs_null_and_closed_schema(tmp_path, value, valid):
    from pulseloop.authoring import catalog as C
    schema = {'type': 'object', '$defs': {'count': {'type': ['integer', 'null'], 'minimum': 1}},
              'properties': {'count': {'$ref': '#/$defs/count'}}, 'required': ['count'],
              'additionalProperties': False, 'allOf': [{'required': ['count']}]}
    doc = {'node_id': 'object', 'command': {'argv': ['true']}, 'input': 'json_stdin', 'output': 'json_stdout',
           'timeout_seconds': 5, 'output_schema': {'type': 'object'}, 'params_schema': schema}
    (tmp_path / 'object.node.yaml').write_text(json.dumps(doc))
    cat = C.build({}, C.scan_node_files(tmp_path))
    compiled = creation.design_check(spec(step('p', 'program', program={'node_file': 'object.node.yaml'})), cat)
    before = copy.deepcopy(compiled.loop)
    fills = []
    errors = creation.fill(compiled.loop, compiled.holes, fills, 'p', 'params.args', value, cat)
    assert bool(errors) is not valid
    if valid:
        assert compiled.loop['nodes']['p']['params']['args'] == value
        assert not creation.validate(compiled.loop, compiled.holes, fills, tmp_path)
    else:
        assert compiled.loop == before and fills == []


def test_program_fill_context_carries_confirmed_task_and_runtime_variables(tmp_path):
    from tests.interfaces.test_creator import program_catalog, Scripted, create, design, build
    cat = program_catalog(tmp_path)
    source = spec(step('p', 'program', does='按调用方指定的尺寸处理', program={'node_file': 'demo.node.yaml'}),
                  vars=[{'name': 'size', 'required': True}])
    compiled = creation.design_check(source, cat)
    assert all('{{vars.size}}' in h['hint'] and '按调用方指定的尺寸处理' in h['hint'] for h in compiled.holes)
    model = Scripted([design(source), build([{'node': 'p', 'path': 'params.args.size', 'value': '{{vars.size}}'}], done=True)])
    out = create(model, catalog=cat, program_dir=tmp_path)
    assert out.ok and '{{vars.size}}' in model.calls[1]['prompt'] and '按调用方指定的尺寸处理' in model.calls[1]['prompt']
    assert 'draft' not in json.loads(model.calls[1]['prompt'].split('\n')[0])



def test_executor_choices_shared_by_cli_and_mcp(tmp_path, monkeypatch, capsys):
    from tests.authoring.test_compile import executor_catalog
    from pulseloop.interfaces import cli
    from pulseloop.interfaces.creator import render_spec, PROTOCOL
    from pulseloop.interfaces.mcp import FLOW
    from tests.authoring.test_catalog import with_default_backend
    catalog = executor_catalog()
    catalog['installed'] = with_default_backend(catalog['installed'])   # E-12：缺省 backend 要在清单里
    catalog['installed']['models'] = catalog['installed']['models'][:1]
    catalog['installed']['providers'] = []
    catalog['installed']['channels'] = []
    source = spec(step('write', **{'with': {'backend': 'claude'}}), step('review', 'judge'))
    compiled = creation.design_check(source, catalog)
    fills = [{'node': h['node'], 'path': h['path'], 'value': h['prefill']} for h in compiled.holes]
    _patch(monkeypatch, Scripted([_design(source), {'fills': fills, 'done': True}]))
    monkeypatch.setattr(cli, '_installed', lambda: catalog['installed'])
    target = tmp_path / 'claude.json'
    code, response = _run(capsys, 'create', '用 claude 写 README', '--auto', '--loop', str(target))
    assert code == 0, response
    assert json.loads(target.read_text())['nodes']['write']['params']['backend'] == 'claude'
    lines = '\n'.join(render_spec(source, catalog))
    assert '谁来做' in lines and 'backend=claude' in lines and '默认 backend=codex；默认 model=gpt-6.1-sol' in lines
    assert all('必须写进 with，不能当备注' in text for text in (PROTOCOL, FLOW))
    async def scenario():
        server = create_server()
        server.catalog = catalog
        async with create_connected_server_and_client_session(server) as session:
            checked = await call(session, 'design_check', draft=source)
            assert checked['ok'], checked
            assert (await call(session, 'confirm_spec', digest=checked['result']['digest']))['ok']
            before = copy.deepcopy(server.loop)
            # judge 的执行者由设计决定，不是洞：任何改写都按 HOLE_ONLY 拒绝且不改 loop
            rejected = await call(session, 'fill', node='review', path='params.provider', value='invented')
            assert rejected['errors'][0]['code'] == 'HOLE_ONLY'
            assert server.loop == before
            assert (await call(session, 'fill', node='write', path='params.backend', value='dsh'))['errors'][0]['code'] == 'HOLE_ONLY'
            for item in fills:
                assert (await call(session, 'fill', **item))['ok']
            assert (await call(session, 'validate'))['ok']
            assert (await call(session, 'readback'))['ok']
    asyncio.run(scenario())


def test_provider_change_updates_model_choices_and_requires_new_confirmation(tmp_path):
    from tests.authoring.test_compile import executor_catalog
    catalog = executor_catalog()
    compiled = creation.design_check(spec(step('m', 'model')), catalog)
    records = []
    for h in list(compiled.holes):
        assert not creation.fill(compiled.loop, compiled.holes, records, h['node'], h['path'], h['prefill'], catalog)
    assert not creation.validate(compiled.loop, compiled.holes, records, tmp_path)
    assert not creation.fill(compiled.loop, compiled.holes, records, 'm', 'params.provider', 'other', catalog)
    hole = next(h for h in compiled.holes if h['path'] == 'params.model')
    assert hole['choices'] == ['other-model'] and hole['prefill'] == 'other-model'
    assert any(e['code'] == 'HOLE_REQUIRED' and e['at'] == 'm.params.model'
               for e in creation.validate(compiled.loop, compiled.holes, records, tmp_path))
    assert creation.fill(compiled.loop, compiled.holes, records, 'm', 'params.model', 'deepseek-v4-flash', catalog)
    assert not creation.fill(compiled.loop, compiled.holes, records, 'm', 'params.model', 'other-model', catalog)
    assert not creation.validate(compiled.loop, compiled.holes, records, tmp_path)



def test_mcp_provider_fill_returns_refreshed_model_options():
    from tests.authoring.test_compile import executor_catalog
    async def scenario():
        server = create_server()
        server.catalog = executor_catalog()
        async with create_connected_server_and_client_session(server) as session:
            checked = await call(session, 'design_check', draft=spec(step('m', 'model')))
            assert checked['ok'], checked
            assert (await call(session, 'confirm_spec', digest=checked['result']['digest']))['ok']
            result = await call(session, 'fill', node='m', path='params.provider', value='other')
            assert result['ok'], result
            model = next(h for h in result['result']['holes'] if h['path'] == 'params.model')
            assert model['choices'] == ['other-model'] and model['prefill'] == 'other-model'
    asyncio.run(scenario())

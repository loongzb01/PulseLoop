"""程序 args 以源 params_schema 校验，模板仅延迟值校验。"""
import json

import pytest

from pulseloop.authoring import programs

pytestmark = pytest.mark.fast_contract


@pytest.fixture
def definition(tmp_path):
    doc = {'node_id': 'sample', 'command': {'argv': ['python3', 'sample.py']},
           'input': 'json_stdin', 'output': 'json_stdout', 'timeout_seconds': 5,
           'output_schema': {'type': 'object'},
           'params_schema': {'type': 'object', 'additionalProperties': False, 'required': ['size'],
                             'properties': {'size': {'type': 'integer', 'enum': [256, 512], 'default': 512},
                                            'labels': {'type': 'array', 'items': {'type': 'string'}}}}}
    (tmp_path / 'sample.node.yaml').write_text(json.dumps(doc))
    return tmp_path


@pytest.mark.parametrize('args', [{}, {'size': '512'}, {'size': 128}, {'size': 512, 'extra': 1}, {'size': 512, 'labels': [1]}])
def test_invalid_program_args_have_location_and_fix(definition, args):
    errors = programs.check({'node_file': 'sample.node.yaml', 'args': args}, definition)
    assert errors and all(e['code'] == 'PROGRAM_ARGS' and e['at'].startswith('/params/args') and e['fix'] for e in errors)


@pytest.mark.parametrize('args', [{'size': 512}, {'size': '{{vars.size}}'}, {'size': 256, 'labels': ['{{vars.label}}']}])
def test_valid_or_deferred_program_args(definition, args):
    assert not programs.check({'node_file': 'sample.node.yaml', 'args': args}, definition)


def test_node_file_errors_and_schema_data_not_treated_as_references(definition):
    assert programs.check({'node_file': 'missing.node.yaml'}, definition)[0]['code'] == 'NODE_FILE'
    assert programs.check({'node_file': 'sample.node.yaml'}, definition, available=set())[0]['code'] == 'UNKNOWN_PROGRAM'
    loop = {'nodes': {'m': {'params': {'output_schema': {'properties': {'node_file': {'type': 'string'}}}}}}}
    assert programs.check_loop(loop, definition) == []
    (definition / 'bad.node.yaml').write_text('[]')
    assert programs.check({'node_file': 'bad.node.yaml'}, definition)[0]['code'] == 'NODE_FILE'


def test_unresolvable_params_schema_reports_error_without_network(definition):
    path = definition / 'sample.node.yaml'
    doc = json.loads(path.read_text())
    doc['params_schema'] = {'$ref': 'https://invalid.example/params.json'}
    path.write_text(json.dumps(doc))
    errors = programs.check({'node_file': 'sample.node.yaml', 'args': {}}, definition)
    assert errors and errors[0]['code'] == 'NODE_FILE' and 'params_schema' in errors[0]['message']


@pytest.mark.parametrize("network,allowed", [(True, False), (True, True), (False, False)])
def test_node_file_network_boundary_shared_by_creator_and_eval(definition, network, allowed):
    path = definition / 'sample.node.yaml'
    doc = json.loads(path.read_text()); doc['network'] = network; path.write_text(json.dumps(doc))
    params = {'node_file': 'sample.node.yaml', 'args': {'size': 512}}
    loop = {'nodes': {'work': {'kind': 'program', 'params': params}}, 'boundary': {'network': allowed}}
    errors = programs.check_loop(loop, definition)
    assert errors == programs.check(params, definition, at='/nodes/work/params', boundary=loop['boundary'])
    assert [e['code'] for e in errors] == (['NETWORK_CONFLICT'] if network and not allowed else [])


def test_node_file_output_type_must_allow_object(definition):
    path = definition / 'sample.node.yaml'
    doc = json.loads(path.read_text()); doc['output_schema'] = {'type': 'array'}; path.write_text(json.dumps(doc))
    errors = programs.check({'node_file': 'sample.node.yaml', 'args': {'size': 512}}, definition)
    assert errors[0]['code'] == 'OUTPUT_NOT_OBJECT'

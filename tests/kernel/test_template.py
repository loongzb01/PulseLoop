"""template.py：独占模板保留类型、插值、递归、缺路径报错带位置、input_digest 稳定。"""
from types import MappingProxyType

import pytest

from pulseloop.kernel.template import TemplateError, expand, input_digest

pytestmark = pytest.mark.fast_contract

CTX = {"vars": {"n": 3, "name": "解析器", "on": True},
       "inputs": {"a": {"x": {"k": [1, 2]}, "ok": False, "s": "hi"}, "b": MappingProxyType({"t": (1, 2)})},
       "workspace": "/w", "run_dir": "/r"}


@pytest.mark.parametrize("tpl,want", [
    ("{{vars.n}}", 3), ("{{vars.on}}", True), (" {{ vars.n }} ", 3), ("{{inputs.a.x}}", {"k": [1, 2]}),
    ("{{inputs.a.x.k.1}}", 2), ("{{inputs.a.ok}}", False), ("{{inputs.b.t}}", [1, 2]), ("{{workspace}}", "/w"),
])
def test_whole_template_keeps_type(tpl, want):
    assert expand(tpl, CTX) == want


def test_interpolation_writes_json_for_non_strings():
    assert expand("改 {{vars.name}} 第 {{vars.n}} 次，ok={{inputs.a.ok}}，x={{inputs.a.x}}", CTX) == \
        '改 解析器 第 3 次，ok=false，x={"k":[1,2]}'
    assert expand("{{run_dir}}/out-{{vars.n}}.json", CTX) == "/r/out-3.json"
    assert expand("没有模板", CTX) == "没有模板"


def test_recurses_and_skips_output_schema():
    params = {"argv": ["python3", "{{workspace}}/x.py", "--n", "{{vars.n}}"], "args": {"deep": ["{{inputs.a.s}}"]},
              "output_schema": {"description": "{{vars.nope}} 不展开"}, "timeout": 5}
    assert expand(params, CTX) == {"argv": ["python3", "/w/x.py", "--n", 3], "args": {"deep": ["hi"]},
                                   "output_schema": {"description": "{{vars.nope}} 不展开"}, "timeout": 5}


@pytest.mark.parametrize("value,at,needle", [
    ({"task": "{{vars.nope}}"}, "/task", "vars.nope"),
    ({"a": ["x", "{{inputs.ghost.x}}"]}, "/a/1", "ghost"),
    ({"p": "{{inputs.a.x.missing}}"}, "/p", "x.missing"),
    ({"p": "{{inputs.a.x.k.9}}"}, "/p", "x.k.9"),
    ({"p": "{{secrets.KEY}}"}, "/p", "secrets.KEY"),
])
def test_missing_reference_raises_with_position(value, at, needle):
    with pytest.raises(TemplateError) as e:
        expand(value, CTX)
    assert e.value.at == at and needle in str(e.value)


def test_input_digest_is_stable_and_sensitive():
    node = {"kind": "program", "params": {"argv": ["x"]}}
    a = input_digest(node, {"argv": ["x"]}, {"u": {"b": 1, "a": 2}}, {"n": 3}, "b" * 40, {"KEY": "s"})
    b = input_digest(dict(reversed(list(node.items()))), {"argv": ["x"]}, {"u": MappingProxyType({"a": 2, "b": 1})},
                     {"n": 3}, "b" * 40, {"KEY": "s"})
    assert a == b and a.startswith("sha256:")
    assert a != input_digest(node, {"argv": ["x"]}, {"u": {"b": 1, "a": 2}}, {"n": 3}, "c" * 40, {"KEY": "s"})
    assert a != input_digest(node, {"argv": ["x"]}, {"u": {"b": 1, "a": 2}}, {"n": 3}, "b" * 40, {"KEY": "t"})

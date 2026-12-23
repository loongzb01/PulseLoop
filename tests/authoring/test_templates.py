"""四个模板各过 loop.schema 与 graph.check。"""
import json
from pathlib import Path

import pytest

from pulseloop.kernel import graph, types

pytestmark = pytest.mark.fast_contract

TEMPLATES = Path(__file__).resolve().parents[2] / "src" / "pulseloop" / "authoring" / "templates"


@pytest.mark.parametrize("name", ["coding", "analysis", "pipeline", "blank"])
def test_template_valid(name):
    doc = json.loads((TEMPLATES / f"{name}.json").read_text())
    assert not types.validate("loop", doc), [e.message for e in types.validate("loop", doc)]
    errors = graph.check(doc)
    if name == "blank":
        # 空模板是真空的：过 schema，graph 只报 EMPTY（init 后的默认状态）
        assert [e["code"] for e in errors] == ["EMPTY"]
    else:
        assert not errors, errors

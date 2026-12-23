"""设计源码契约：标注不改变类型约束，错误不能溜进编译阶段。"""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from pulseloop.kernel import types

EXAMPLES = Path(__file__).parent / "examples"
pytestmark = pytest.mark.fast_contract


def example():
    return json.loads((EXAMPLES / "design_readme.json").read_text())


def wrap(value):
    if isinstance(value, dict):
        value = {k: wrap(v) for k, v in value.items()}
    elif isinstance(value, list):
        value = [wrap(v) for v in value]
    return {"value": value, "assumed": True}


def full():
    spec = example()
    spec["steps"].extend([
        {"id": "data", "kind": "program", "does": "读数据", "program": {"node_file": "data.node.yaml"},
         "after": [{"step": "purpose", "when": {"field": "verdict", "in": ["pass"]}}],
         "on_fail": {"means": "缺数据", "back_to": "data", "max": 1, "exhausted": "failure",
                     "when": {"field": "found", "equals": False}}, "ends": "success"},
        {"id": "approve", "kind": "gate", "does": "确认", "after": [], "ends": "failure"},
    ])
    spec["stop"].update(progress="builtin:rounds 2", stall=2, budget={"cost": 1.5, "minutes": 10})
    spec["boundary"].update(forbid_paths=[".agent/"], forbid_commands=["git commit"], human_before=["publish"])
    spec.update(publish={"to": "main", "fast_forward_only": False},
                vars=[{"name": "task", "default": "任务", "required": False}])
    return spec


@pytest.mark.parametrize("make", [example, full, lambda: json.loads((EXAMPLES / "design_with.json").read_text()),
                                  lambda: json.loads((EXAMPLES / "design_long_run.json").read_text())])
@pytest.mark.parametrize("marked", [False, True])
def test_design_examples_and_every_value_annotation(make, marked):
    spec = make()
    assert not types.validate("design", wrap(spec) if marked else spec)


def set_at(spec, path, value):
    for part in path[:-1]:
        spec = spec[part]
    spec[path[-1]] = value


@pytest.mark.parametrize("path,value", [
    (("schema",), "pulseloop.design/2"),
    (("goal",), 3), (("verify",), []), (("steps",), []),
    (("steps", 0, "id"), "Bad"), (("steps", 0, "kind"), "loop"),
    (("steps", 0, "does"), {}), (("steps", 0, "on_fail", "max"), -1),
    (("steps", 0, "on_fail", "max"), True), (("steps", 0, "on_fail", "exhausted"), "continue"),
    (("steps", 0, "on_fail", "means"), []), (("steps", 0, "on_fail", "back_to"), []),
    (("steps", 0, "on_fail", "when"), {"field": "found", "equals": False, "in": [False]}),
    (("steps", 0, "on_fail", "when"), {"field": "found"}),
    (("steps", 0, "on_fail", "when"), {"field": "found", "in": []}),
    (("steps", 0, "on_fail", "when"), {"field": "found", "equals": {"nested": True}}),
    (("steps", 0, "on_fail", "when"), {"field": "found", "in": [None]}),
    (("steps", 0, "after"), [{"step": "write", "extra": 1}]),
    (("steps", 0, "ends"), "ask"),
    (("stop", "rounds"), 0), (("stop", "rounds"), True),
    (("stop", "stall"), 0), (("stop", "budget"), {"cost": -1}),
    (("stop", "budget"), {"minutes": -1}), (("stop", "progress"), "测试通过就停"),
    (("boundary", "write"), ["../outside"]), (("boundary", "write"), "/tmp"),
    (("boundary", "forbid_paths"), ["/absolute"]), (("boundary", "forbid_commands"), [3]),
    (("boundary", "network"), "false"), (("boundary", "human_before"), "publish"),
    (("approve_before_publish",), 1), (("publish",), {}),
    (("publish",), {"to": "main", "fast_forward_only": "false"}),
    (("vars",), [{"name": "task", "default": {}}]),
    (("vars",), [{"name": "task", "required": 1}]),
    (("goal",), {"value": "任务", "assumed": False}),
    (("goal",), {"value": "任务", "assumed": True, "hidden": 1}),
    (("unknown",), "extra"),
    (("steps", 0, "with"), "claude"),
    (("steps", 0, "with"), {"backend": 3}),
    (("steps", 0, "with"), {"provider": True}),
    (("steps", 0, "with"), {"model": []}),
    (("steps", 0, "with"), {"backend": ""}),
    (("steps", 0, "with"), {"secret": "no"}),
    # 步骤级时限与写路径（long-runs）：只认数字加 h/m/s，没有"无限"；write 与 boundary.write 同形
    (("steps", 0, "timeout"), "forever"), (("steps", 0, "timeout"), "0"), (("steps", 0, "timeout"), 7200),
    (("steps", 0, "timeout"), "2 h"), (("steps", 0, "timeout"), "30m1h"), (("steps", 0, "timeout"), ""),
    (("steps", 0, "idle"), "15min"), (("steps", 0, "idle"), None),
    (("steps", 0, "write"), "src/"), (("steps", 0, "write"), ["../up"]), (("steps", 0, "write"), ["/abs"]),
])
def test_invalid_design_fields(path, value):
    spec = example()
    set_at(spec, path, value)
    assert types.validate("design", spec)


@pytest.mark.parametrize("path", [("goal",), ("verify",), ("steps", 0, "on_fail"),
                                     ("steps", 0, "does"), ("stop", "rounds"),
                                     ("boundary", "human_before"), ("approve_before_publish",)])
def test_required_fields(path):
    spec = example()
    target = spec
    for part in path[:-1]:
        target = target[part]
    del target[path[-1]]
    assert types.validate("design", spec)


def test_gate_and_program_rules():
    assert types.validate("design", json.loads((EXAMPLES / "design_invalid_gate.json").read_text()))
    spec = full()
    spec["steps"][3].pop("program")
    assert types.validate("design", spec)
    spec = example()
    spec["steps"][0]["program"] = {"node_file": "no.node.yaml"}
    assert types.validate("design", spec)


def test_catalog_carries_complete_program_schema():
    from pulseloop.authoring.catalog import build, scan_node_files
    programs = scan_node_files(EXAMPLES.parents[2] / "evals/fixtures/ui-locate")
    assert programs and all("params_schema" in p for p in programs)
    assert not types.validate("catalog", build({}, programs))
    broken = deepcopy(programs)
    broken[0]["params_schema"] = {"type": "bogus"}
    catalog = build({}, programs)
    catalog["installed"]["programs"] = broken
    assert types.validate("catalog", catalog)

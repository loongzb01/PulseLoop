"""types.py：生成器可重复、与 contracts 无漂移、枚举与 schema 一致、validate 能解析跨文件引用。"""
import importlib.util
import json
import typing
from enum import Enum
from pathlib import Path

import pytest

from tests.kernel.kernel_helpers import example
from pulseloop.kernel import types

pytestmark = pytest.mark.fast_contract

ROOT = Path(__file__).resolve().parents[2]


def _gen():
    spec = importlib.util.spec_from_file_location("gen_types", ROOT / "tools" / "gen_types.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_generator_is_reproducible():
    gen = _gen()
    first, second = gen.render(), gen.render()
    assert first == second


def test_types_py_matches_contracts():
    gen = _gen()
    on_disk = (ROOT / "src" / "pulseloop" / "kernel" / "types.py").read_text(encoding="utf-8")
    assert on_disk == gen.render(), "types.py 与 contracts 不一致，运行 python3 tools/gen_types.py"
    assert on_disk.startswith('"""由 tools/gen_types.py 生成，不手改')


def _read(schema: str, pointer: str):
    node = json.loads((ROOT / "contracts" / f"{schema}.schema.json").read_text(encoding="utf-8"))
    for part in [p for p in pointer.split("/") if p]:
        node = node[int(part)] if isinstance(node, list) else node[part]
    return node


def test_enums_match_schema():
    for name, schema, pointer in _gen().ENUMS:
        cls = getattr(types, name)
        assert issubclass(cls, str) and issubclass(cls, Enum), name
        assert [m.value for m in cls] == _read(schema, pointer)["enum"], name


def test_required_enums_exist():
    for name in ["Kind", "EventType", "PauseReason", "StopReason", "HumanAction", "CheckStatus", "JudgeVerdict",
                 "GateVerdict", "ResultStatus", "Decision", "AcceptedBy", "Resolution"]:
        assert issubclass(getattr(types, name), Enum), name


def test_event_type_covers_schema_dispatch():
    """event.schema 里每个 if/then 分支用到的类型都在 EventType 里。"""
    used = set()
    for branch in _read("event", "/allOf"):
        t = branch["if"]["properties"]["type"]
        used |= {t["const"]} if "const" in t else set(t["enum"])
    assert used <= {e.value for e in types.EventType}


def test_typeddict_keys_match_schema():
    """每个 TypedDict：必填键 = schema required，NotRequired 键 = 其余 properties。"""
    for name, schema, pointer in _gen().TYPEDDICTS:
        node = _read(schema, pointer)
        props, required = set(node.get("properties", {})), set(node.get("required", []))
        td = getattr(types, name)
        assert td.__required_keys__ == props & required, name
        assert td.__optional_keys__ == props - required, name
        typing.get_type_hints(td)  # 前向引用都能解析


@pytest.mark.parametrize("name,required,optional", [
    ("Event", {"schema", "id", "seq", "ts", "run_id", "type", "round", "branch", "because", "payload"},
     {"node", "attempt"}),
    ("PausedPayload", {"reason", "prompt", "options", "after_seq"},
     {"frontier", "no_executor", "earliest_recovery"}),
    ("HumanActionPayload", {"action", "by", "after_seq"},
     {"pause_seq", "via", "note", "selection", "restart_from"}),
    ("RetryPayload", {"trigger", "next_attempt", "remaining"},
     {"note", "switch", "restored_tree", "restored_paths", "kept_writers"}),
    ("Edge", {"from", "to"}, {"when"}),
    ("ResponseError", {"code", "message", "at", "fix"}, {"hint"}),
])
def test_key_contracts_the_kernel_relies_on(name, required, optional):
    td = getattr(types, name)
    assert td.__required_keys__ == required
    assert td.__optional_keys__ == optional


def test_unions_cover_oneof_variants():
    assert typing.get_args(types.Condition) == (types.ConditionEquals, types.ConditionIn, types.ConditionElse,
                                               types.ConditionOnFailure)
    assert types.NodeResult.__optional_keys__ >= {"call", "usage", "output", "error"}


def test_schema_ids():
    assert set(types.SCHEMA_IDS) == {"loop", "node", "event", "result", "checker", "catalog", "design", "executors"}
    for name, sid in types.SCHEMA_IDS.items():
        assert _read(name, "")["$id"] == sid


@pytest.mark.parametrize("schema,fname", [
    ("loop", "loop_coding.json"), ("loop", "loop_iterative.json"), ("loop", "loop_ui_locate.json"),
    ("node", "node_ground_coarse.json"), ("checker", "checker_tests_fail.json"),
    ("result", "result_agent_ok.json"), ("result", "result_check_ok.json"), ("catalog", "catalog_min.json"),
    ("response", "response_error.json"),
])
def test_validate_examples(schema, fname):
    assert types.validate(schema, example(fname)) == []


def test_validate_reports_errors_sorted():
    bad = example("loop_coding.json")
    bad["nodes"]["engineer"]["params"].pop("task")
    bad["boundary"]["on_violation"] = "ignore"
    errors = types.validate("loop", bad)
    assert len(errors) >= 2
    paths = ["/".join(map(str, e.absolute_path)) for e in errors]
    assert paths == sorted(paths)


def test_validate_subschema_and_format():
    assert types.validate("loop#/$defs/edge", {"from": "a", "to": "b"}) == []
    assert types.validate("loop#/$defs/edge", {"from": "a"})
    r = example("result_agent_ok.json")
    r["started_at"] = "2026-02-30T10:00:00Z"
    assert types.validate("result", r)
    with pytest.raises(KeyError):
        types.validate("nope", {})


def test_h14_ledger_entry_union_members_are_named_typeddicts():
    """H-14：账本联合的每个成员都是具名 TypedDict，字段集合等于对应 oneOf 成员的 properties（不退化成 dict[str, Any]）。"""
    members = typing.get_args(types.LedgerEntry)
    variants = _read("executors", "/$defs/ledger_entry")["oneOf"]
    assert len(members) == len(variants)
    for td, variant in zip(members, variants):
        assert typing.is_typeddict(td), td
        node = _read("executors", variant["$ref"].removeprefix("#"))
        assert set(typing.get_type_hints(td)) == set(node["properties"]), td.__name__
        assert td.__required_keys__ == set(node["required"]), td.__name__
    assert types.LedgerSnapshot in members
    assert typing.get_type_hints(types.LedgerSnapshot)["windows"] == list[types.LedgerSnapshotWindow]

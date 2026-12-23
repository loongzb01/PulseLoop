"""L0 自检：八份 schema 合法、跨文件引用可解析、正例通过、反例被拒。"""
import copy
import json
from pathlib import Path

import pytest

from jsonschema import Draft202012Validator
from jsonschema_specifications import REGISTRY as SPECS
from referencing import Registry, Resource

# date-time 的格式校验用生产实现（kernel/types.py，由 tools/gen_types.py 生成），不在这里抄一份（H-03）；
# 它判得对不对由 test_contracts_fix6.py 的独立正反例表直接断言。
from pulseloop.kernel.types import FORMAT_CHECKER as FORMATS

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts"
EXAMPLES = Path(__file__).parent / "examples"
SCHEMAS = ["loop", "node", "event", "result", "checker", "catalog", "design", "executors"]


def load(name: str) -> dict:
    return json.loads((CONTRACTS / f"{name}.schema.json").read_text())


def registry() -> Registry:
    reg = SPECS
    for name in SCHEMAS:
        schema = load(name)
        res = Resource.from_contents(schema)
        reg = reg.with_resource(schema["$id"], res)
        reg = reg.with_resource(f"{name}.schema.json", res)
    return reg


def validator(name: str, pointer: str = "") -> Draft202012Validator:
    schema = load(name)
    if pointer:
        schema = {"$ref": f"{schema['$id']}#{pointer}"}
    return Draft202012Validator(schema, registry=registry(), format_checker=FORMATS)


def example(fname: str):
    return json.loads((EXAMPLES / fname).read_text())


@pytest.mark.fast_contract
@pytest.mark.parametrize("name", SCHEMAS)
def test_schema_is_valid_draft_2020_12(name):
    Draft202012Validator.check_schema(load(name))


@pytest.mark.fast_contract
@pytest.mark.parametrize(
    "schema,fname",
    [
        ("loop", "loop_coding.json"),
        ("loop", "loop_ui_locate.json"),
        ("loop", "loop_iterative.json"),
        ("loop", "loop_fix6_effort.json"),
        ("node", "node_ground_coarse.json"),
        ("checker", "checker_tests_fail.json"),
        ("result", "result_agent_ok.json"),
        ("result", "result_check_ok.json"),
        ("result", "result_program_timeout.json"),
        ("catalog", "catalog_min.json"),
    ],
)
def test_examples_pass(schema, fname):
    errors = sorted(validator(schema).iter_errors(example(fname)), key=lambda e: e.path)
    assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)


@pytest.mark.fast_contract
def test_response_example_passes():
    v = validator("catalog", "/$defs/response")
    errors = list(v.iter_errors(example("response_error.json")))
    assert not errors, "\n".join(e.message for e in errors)


@pytest.mark.fast_contract
def test_event_log_passes():
    v = validator("event")
    lines = (EXAMPLES / "events_coding.jsonl").read_text().splitlines()
    assert len(lines) >= 10
    seen = set()
    for i, line in enumerate(lines, 1):
        ev = json.loads(line)
        errors = list(v.iter_errors(ev))
        assert not errors, f"line {i} ({ev['type']}): " + "; ".join(e.message for e in errors)
        assert ev["seq"] == i
        assert ev["id"] not in seen
        seen.add(ev["id"])


def _mutate(obj, fn):
    o = copy.deepcopy(obj)
    fn(o)
    return o


@pytest.mark.fast_contract
@pytest.mark.parametrize(
    "why,mutate",
    [
        ("agent 没有 params", lambda o: o["nodes"]["engineer"].pop("params")),
        ("agent 缺 task", lambda o: o["nodes"]["engineer"]["params"].pop("task")),
        ("未知节点种类", lambda o: o["nodes"]["engineer"].update(kind="tool")),
        ("条件同时 equals 和 in", lambda o: o["edges"][1]["when"].update(equals="pass")),
        ("条件 else 不是 true", lambda o: o["edges"].append({"from": "tests", "to": "merge", "when": {"else": False}})),
        ("节点 id 大写", lambda o: o["nodes"].update(Bad=o["nodes"]["tests"])),
        ("retry max 为 0", lambda o: o["nodes"]["tests"]["retry"].update(max=0)),
        ("on_violation 不在枚举", lambda o: o["boundary"].update(on_violation="ignore")),
        ("多余顶层字段", lambda o: o.update(dag_id="x")),
        ("schema 版本串错", lambda o: o.update(schema="pulseloop.dag/v0.1")),
        ("gate reason 不在枚举", lambda o: o["nodes"]["approve"]["params"].update(reason="blocked")),
        ("judge 同时给 provider 和 backend", lambda o: o["nodes"]["review"]["params"].update(provider="deepseek", backend="dsh")),
        ("retry.when 不是合法条件", lambda o: o["nodes"]["tests"]["retry"].update(when={"field": "x"})),
        ("program 二选一给了两个", lambda o: o["nodes"]["tests"].update(kind="program", params={"node_file": "x.node.yaml", "argv": ["ls"]})),
        ("program 用了已删除的 builtin", lambda o: o["nodes"].update(merge={"kind": "program", "params": {"builtin": "publish", "args": {"to": "main"}}})),
        ("publish 缺 to", lambda o: o.update(publish={})),
        ("publish 有未知字段", lambda o: o["publish"].update(branch="main")),
        ("on_failure 不是 true", lambda o: o["edges"].append({"from": "engineer", "to": "tests", "when": {"on_failure": False}})),
        ("write_paths 含 ..", lambda o: o["boundary"]["write_paths"].append("../secrets")),
        ("write_paths 绝对路径", lambda o: o["boundary"]["write_paths"].append("/etc")),
        ("budget 币种格式错", lambda o: o["boundary"]["budget"].update(currency="rmb")),
        ("model 内嵌 output_schema 不是合法 schema", lambda o: o["nodes"].update(cls={"kind": "model", "params": {"prompt": "x", "output_schema": {"type": 7}}})),
        ("内联 argv 程序没声明超时", lambda o: o["nodes"].update(ls={"kind": "program", "params": {"argv": ["ls"]}})),
        ("decide 内联 argv 没超时", lambda o: o.update(iteration={"decide": {"argv": ["python3", "d.py"]}})),
    ],
)
def test_loop_rejects(why, mutate):
    bad = _mutate(example("loop_coding.json"), mutate)
    assert not validator("loop").is_valid(bad), why


@pytest.mark.fast_contract
@pytest.mark.parametrize(
    "why,mutate",
    [
        ("iteration accept 不是合法 builtin", lambda o: o["iteration"].update(accept="builtin:magic")),
        ("select 不在枚举", lambda o: o["iteration"].update(select="random")),
        ("metrics.from 没有节点前缀", lambda o: o["iteration"]["metrics"][0].update(**{"from": "sharpe"})),
        ("pause 不是列表", lambda o: o["iteration"].update(pause="builtin:stall 5")),
        ("builtin:rounds 负数", lambda o: o["iteration"]["exit"].append("builtin:rounds -5")),
        ("builtin:improve 缺 metric", lambda o: o["iteration"].update(accept="builtin:improve")),
        ("builtin:reached 参数乱写", lambda o: o["iteration"]["exit"].append("builtin:reached --nonsense")),
    ],
)
def test_iteration_rejects(why, mutate):
    bad = _mutate(example("loop_iterative.json"), mutate)
    assert not validator("loop").is_valid(bad), why


@pytest.mark.fast_contract
@pytest.mark.parametrize(
    "why,mutate",
    [
        ("ok 却没有 output", lambda o: o.pop("output")),
        ("agent output 缺 session_id", lambda o: o["output"].pop("session_id")),
        ("agent 缺 call", lambda o: o.pop("call")),
        ("digest 格式错", lambda o: o.update(input_digest="abc")),
        ("status 不在枚举", lambda o: o.update(status="timeout")),
        ("ok 却带 error", lambda o: o.update(error={"kind": "timeout", "message": "x"})),
        ("call 缺 temperature", lambda o: o["call"].pop("temperature")),
        ("usage 有 cost 没 currency", lambda o: o["usage"].pop("currency")),
        ("agent 成功却没有 workspace", lambda o: o.pop("workspace")),
        ("时间戳不是 RFC3339", lambda o: o.update(started_at="2026-10-08 14:02")),
        ("时间戳日期不存在", lambda o: o.update(started_at="2026-02-30T10:00:00Z")),
    ],
)
def test_result_rejects(why, mutate):
    bad = _mutate(example("result_agent_ok.json"), mutate)
    assert not validator("result").is_valid(bad), why


@pytest.mark.fast_contract
def test_program_result_rejects_call():
    bad = _mutate(example("result_check_ok.json"), lambda o: o.update(call={"provider": "x", "model": "y", "prompt_digest": "sha256:" + "0" * 64, "temperature": None}))
    assert not validator("result").is_valid(bad)


@pytest.mark.fast_contract
def test_judge_decision_is_typed():
    good = _mutate(example("result_agent_ok.json"), lambda o: (o.update(kind="judge"), o.pop("workspace"), o.update(output={"verdict": "pass", "reasons": [], "decision": {"accept": True, "exit": False, "reason": "涨了"}})))
    assert validator("result").is_valid(good), list(validator("result").iter_errors(good))
    bad = _mutate(good, lambda o: o["output"].update(decision={"accept": "yes", "exit": 17}))
    assert not validator("result").is_valid(bad)


@pytest.mark.fast_contract
def test_result_failed_requires_error():
    bad = _mutate(example("result_program_timeout.json"), lambda o: o.pop("error"))
    assert not validator("result").is_valid(bad)


@pytest.mark.fast_contract
def test_check_output_must_be_checker_result():
    bad = _mutate(example("result_check_ok.json"), lambda o: o["output"].update(status="maybe"))
    assert not validator("result").is_valid(bad)


@pytest.mark.fast_contract
@pytest.mark.parametrize(
    "why,mutate",
    [
        ("未知事件类型", lambda e: e.update(type="node_crashed")),
        ("缺 because", lambda e: e.pop("because")),
        ("node 事件缺 node", lambda e: e.pop("node")),
        ("paused 原因不在枚举", lambda e: e.update(type="paused", payload={"reason": "coffee", "prompt": "x", "after_seq": 2, "options": [{"key": "a", "label": "x", "action": "approve"}]})),
        ("decision stop 没有原因", lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="decision", payload={"action": "stop", "by": "builtin"}))),
        ("decision restart 没有起点", lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="decision", payload={"action": "restart", "by": "builtin"}))),
        ("round_finished 接纳却没 commit", lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="round_finished", payload={"outcome": "success", "tree": "c" * 40, "accepted": True, "accepted_by": "builtin"}))),
        ("round_finished 接纳者 none", lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="round_finished", payload={"outcome": "success", "tree": "c" * 40, "commit": "d" * 40, "accepted": True, "accepted_by": "none"}))),
        ("run_finished 没有 stop_reason", lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="run_finished", payload={"status": "success", "totals": {"rounds": 1, "usage": {}}}))),
        ("human approve 没有 pause_seq", lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="human_action", payload={"action": "approve", "by": "demo-user", "after_seq": 2}))),
        ("human 没有 after_seq", lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="human_action", payload={"action": "stop", "by": "demo-user"}))),
        ("失败的 model 没有 call", lambda e: e.update(type="node_failed", payload={"result": {"node": "engineer", "kind": "model", "attempt": 1, "status": "failed", "started_at": "2026-10-08T14:02:03Z", "finished_at": "2026-10-08T14:02:04Z", "input_digest": "sha256:" + "0" * 64, "error": {"kind": "provider_error", "message": "x"}}})),
        ("human select 没有 selection", lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="human_action", payload={"action": "select", "by": "demo-user", "pause_seq": 1, "after_seq": 2}))),
        ("human restart 没有起点", lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="human_action", payload={"action": "restart", "by": "demo-user", "pause_seq": 1, "after_seq": 2}))),
        ("boundary_resolved 没绑定越界事件", lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="boundary_resolved", payload={"resolver": "judge", "resolution": "allow", "reasons": ["x"]}))),
        ("node_finished 却带 failed 结果", lambda e: e.update(type="node_finished", payload={"result": {"node": "engineer", "kind": "program", "attempt": 1, "status": "failed", "started_at": "2026-10-08T14:02:03Z", "finished_at": "2026-10-08T14:02:04Z", "input_digest": "sha256:" + "0" * 64, "error": {"kind": "timeout", "message": "x"}}})),
    ],
)
def test_event_rejects(why, mutate):
    lines = (EXAMPLES / "events_coding.jsonl").read_text().splitlines()
    base = json.loads(lines[2])  # node_started
    bad = _mutate(base, mutate)
    assert not validator("event").is_valid(bad), why


# A-10：上面三条"缺 X"的事件反例只缺 X 一处；这里把 X 修回，断言通过，证明它们检验的正是那条约束。
SINGLE_POINT = {
    "decision restart 没有起点": ("restart_from", "best"),
    "human select 没有 selection": ("selection", ["main"]),
    "human restart 没有起点": ("restart_from", "best"),
}


@pytest.mark.fast_contract
@pytest.mark.parametrize("why", sorted(SINGLE_POINT))
def test_event_reject_is_single_point(why):
    """A-10：从合法事件单点变异——缺那一点被拒，修回那一点就通过。"""
    cases = dict(next(m for m in test_event_rejects.pytestmark if m.name == "parametrize").args[1])
    base = json.loads((EXAMPLES / "events_coding.jsonl").read_text().splitlines()[2])
    bad = _mutate(base, cases[why])
    assert not validator("event").is_valid(bad), why
    key, value = SINGLE_POINT[why]
    fixed = _mutate(bad, lambda e: e["payload"].update({key: value}))
    assert validator("event").is_valid(fixed), (why, [e.message for e in validator("event").iter_errors(fixed)])


@pytest.mark.fast_contract
def test_human_can_stop_without_reference():
    """N5 起人工 pause 不在闭集里（没有产出路径），主动发出的样例改用 stop。
    A-05（裁定 4）起 restart 只能回答暂停：不带 pause_seq 被拒，带上照过。"""
    lines = (EXAMPLES / "events_coding.jsonl").read_text().splitlines()
    base = json.loads(lines[2])
    ok = _mutate(base, lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="human_action", payload={"action": "stop", "by": "demo-user", "via": "tui", "after_seq": 2})))
    assert validator("event").is_valid(ok), list(validator("event").iter_errors(ok))
    unpaused = _mutate(base, lambda e: (e.pop("node"), e.pop("attempt"), e.update(type="human_action", payload={"action": "restart", "by": "demo-user", "restart_from": "best", "after_seq": 2})))
    assert not validator("event").is_valid(unpaused)
    ok = _mutate(unpaused, lambda e: e["payload"].update(pause_seq=2))
    assert validator("event").is_valid(ok), list(validator("event").iter_errors(ok))


@pytest.mark.fast_contract
def test_subloop_outcome_needs_stop_reason():
    base = {"node": "sub", "kind": "loop", "attempt": 1, "status": "ok", "started_at": "2026-10-08T14:02:03Z", "finished_at": "2026-10-08T14:02:04Z",
            "input_digest": "sha256:" + "0" * 64, "output_digest": "sha256:" + "1" * 64, "output": {"outcome": {"status": "success", "run_id": "r2"}}}
    assert not validator("result").is_valid(base)
    base["output"]["outcome"]["stop_reason"] = "rounds"
    assert validator("result").is_valid(base), list(validator("result").iter_errors(base))


@pytest.mark.fast_contract
def test_node_file_rejects_interactive_shapes():
    good = example("node_ground_coarse.json")
    assert not validator("node").is_valid(_mutate(good, lambda o: o.update(input="tty")))
    assert not validator("node").is_valid(_mutate(good, lambda o: o.pop("timeout_seconds")))
    assert not validator("node").is_valid(_mutate(good, lambda o: o.pop("output_schema")))


@pytest.mark.fast_contract
def test_catalog_needs_every_kind_pattern_and_command():
    good = example("catalog_min.json")
    v = validator("catalog")
    assert not v.is_valid(_mutate(good, lambda o: o["nodes"].pop("notify")))
    assert not v.is_valid(_mutate(good, lambda o: o["patterns"].pop("fanout")))
    assert not v.is_valid(_mutate(good, lambda o: o["commands"].pop()))
    assert not v.is_valid(_mutate(good, lambda o: o["nodes"]["agent"].pop("example")))
    assert not v.is_valid(_mutate(good, lambda o: o["installed"].pop("programs")))


@pytest.mark.fast_contract
def test_response_ok_and_errors_are_coupled():
    v = validator("catalog", "/$defs/response")
    good = example("response_error.json")
    assert not v.is_valid(_mutate(good, lambda o: o.update(ok=True)))
    assert not v.is_valid(_mutate(good, lambda o: o["errors"][0].pop("at")))
    # summary 可选：与 loop 无关的命令（CLI 的 gc、executors）按设计不带，契约不再要求（2026-10-29 审计 C14）
    assert v.is_valid(_mutate(good, lambda o: o.pop("summary")))
    assert not v.is_valid(_mutate(good, lambda o: o.update(summary={"nodes": 1})))   # 给了就得是完整形状
    ok = {"ok": True, "result": {"added": "review"}, "errors": [], "next": [{"command": "validate"}], "summary": {"nodes": 3, "edges": 2, "valid": False}}
    assert v.is_valid(ok), list(v.iter_errors(ok))
    assert v.is_valid({"ok": True, "result": {"items": []}, "errors": [], "next": []})


@pytest.mark.fast_contract
@pytest.mark.parametrize("key,valid", [("1", True), ("10", True), ("100", True), ("s", True), ("", False)])
def test_pause_option_keys_allow_large_frontier(key, valid):
    payload = {"reason": "select_frontier", "prompt": "选择支线", "after_seq": 1,
               "options": [{"key": key, "label": "b10", "action": "select"}]}
    assert validator("event", "/$defs/p_paused").is_valid(payload) is valid

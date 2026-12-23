"""第六轮 I 线（contracts-fix6）的契约回归。每条测试名或 docstring 标审计编号。"""
import copy
import json
from itertools import product

import pytest

from tests.contracts.test_schemas import EXAMPLES, example, validator

pytestmark = pytest.mark.fast_contract


def _events():
    return [json.loads(line) for line in (EXAMPLES / "events_coding.jsonl").read_text().splitlines()]


def _event(type_):
    return copy.deepcopy(next(e for e in _events() if e["type"] == type_))


def _valid(schema, obj, pointer=""):
    v = validator(schema, pointer)
    return v.is_valid(obj), [f"{list(e.absolute_path)}: {e.message}" for e in v.iter_errors(obj)]


# ---- A-03：轮末用户程序不许返回 pause_reason=boundary_violation（裁定 3）----

@pytest.mark.parametrize("reason", ["plan_review", "action_permission", "blocked", "merge_review",
                                    "select_frontier", "budget_exceeded", "no_progress"])
def test_a03_user_program_pause_reasons_still_accepted(reason):
    ok, errors = _valid("loop", {"decision": "pause", "pause_reason": reason}, "/$defs/user_program_returns")
    assert ok, errors


def test_a03_user_program_cannot_return_boundary_violation():
    """越界暂停只能由引擎在有前置越界事件时发出；用户程序返回它在 driver 的形状校验处被拒。"""
    ok, _ = _valid("loop", {"decision": "pause", "pause_reason": "boundary_violation"}, "/$defs/user_program_returns")
    assert not ok
    enum = json.loads((EXAMPLES.parents[2] / "contracts" / "loop.schema.json").read_text())[
        "$defs"]["user_program_returns"]["oneOf"][1]["properties"]["pause_reason"]["enum"]
    assert "boundary_violation" not in enum


# ---- A-05：人工 restart 只能回答暂停，必带 pause_seq（裁定 4）----

def _human(payload):
    ev = _event("node_started")
    ev.pop("node"), ev.pop("attempt")
    ev.update(type="human_action", payload=payload)
    return ev


def test_a05_restart_without_pause_seq_rejected():
    ok, _ = _valid("event", _human({"action": "restart", "by": "demo-user", "restart_from": "seed", "after_seq": 2}))
    assert not ok


def test_a05_restart_answering_pause_passes():
    ok, errors = _valid("event", _human({"action": "restart", "by": "demo-user", "restart_from": "seed",
                                         "pause_seq": 2, "after_seq": 2}))
    assert ok, errors


@pytest.mark.parametrize("payload", [
    {"action": "stop", "by": "demo-user", "after_seq": 2},
    {"action": "note", "by": "demo-user", "note": "先看看", "after_seq": 2},
])
def test_a05_stop_and_note_still_unsolicited(payload):
    ok, errors = _valid("event", _human(payload))
    assert ok, errors


# ---- A-16：两条单事件内可判的约束进 schema ----

def test_a16_failure_round_cannot_be_accepted():
    """A 线 cases.py 的形状：合法轮末事件改成 outcome=failure 但仍 accepted=true。"""
    ev = _event("round_finished")
    assert ev["payload"]["accepted"] is True
    ev["payload"]["outcome"] = "failure"
    ok, _ = _valid("event", ev)
    assert not ok


def test_a16_failure_round_not_accepted_passes():
    ev = _event("round_finished")
    p = ev["payload"]
    p.update(outcome="failure", accepted=False, accepted_by="none")
    p.pop("commit", None)
    ok, errors = _valid("event", ev)
    assert ok, errors


def _paused(**outer):
    ev = _event("node_started")
    ev.pop("node"), ev.pop("attempt")
    ev.update(type="paused", payload={"reason": "action_permission", "prompt": "批准吗", "after_seq": 2,
                                      "options": [{"key": "y", "label": "批准", "action": "approve"}]})
    ev.update(outer)
    return ev


@pytest.mark.parametrize("outer", [{"node": "approve"}, {"attempt": 1}])
def test_a16_paused_node_and_attempt_must_pair(outer):
    """A 线 cases.py 的形状：只带 node 不带 attempt（以及反过来）被拒。"""
    ok, _ = _valid("event", _paused(**outer))
    assert not ok


@pytest.mark.parametrize("outer", [{"node": "approve", "attempt": 1}, {}])
def test_a16_paused_node_attempt_both_or_neither_passes(outer):
    ok, errors = _valid("event", _paused(**outer))
    assert ok, errors


# ---- H-03：date-time 的时区偏移分量（独立正反例表，不复制实现）----

DATE_TIMES = [
    ("2026-10-08T14:02:03Z", True),
    ("2026-10-08T14:02:03z", True),
    ("2026-10-08t14:02:03Z", True),
    ("2026-10-08T14:02:03.123456Z", True),
    ("2026-10-08T14:02:03+23:59", True),
    ("2026-10-08T14:02:03-23:59", True),
    ("2026-10-08T14:02:03-00:00", True),
    ("2026-10-08T14:02:03+00:00", True),
    ("2026-10-08T14:02:03+01:59", True),
    ("2026-10-08T14:02:03+01:60", False),
    ("2026-10-08T14:02:03+01:99", False),
    ("2026-10-08T14:02:03+24:00", False),
    ("2026-10-08T14:02:03-24:00", False),
    ("2026-10-08T14:02:03+99:00", False),
    ("2026-10-08T14:02:03+1:00", False),
    ("2026-10-08T14:02:03+0100", False),
    ("2026-10-08T14:02:03", False),
    ("2026-10-08 14:02:03Z", False),
    ("2026-02-30T10:00:00Z", False),
    ("2026-10-08T24:00:00Z", False),
    ("2026-10-08T14:60:00Z", False),
]


@pytest.mark.parametrize("value,valid", DATE_TIMES)
def test_h03_date_time_table(value, valid):
    """生产格式校验器（kernel/types.FORMAT_CHECKER）与整条事件校验对同一张表给出同一结论。"""
    from pulseloop.kernel import types
    assert types.FORMAT_CHECKER.conforms(value, "date-time") is valid
    ev = dict(_events()[0], ts=value)
    assert (types.validate("event", ev) == []) is valid


# ---- A-14：没有引用的 llm_call 定义已删 ----

def test_a14_no_unreferenced_llm_call_def():
    """agent/model/judge 的参数各自声明字段；loop.schema 不再留一份没人 $ref 的公共定义。"""
    text = (EXAMPLES.parents[2] / "contracts" / "loop.schema.json").read_text()
    assert "llm_call" not in json.loads(text)["$defs"]
    assert "#/$defs/llm_call" not in text


# ---- H-09：七处合法边界各补"刚好合法"与"刚好越界" ----
# H 线变异表 61、64、65、66、67、69、70。64 原落在已删的 llm_call（A-14），同义边界在 model 与 judge 的 temperature。

def _loop_node(kind, params, **node):
    def build():
        loop = example("loop_coding.json")
        loop["nodes"]["probe"] = {"kind": kind, "params": params, **node}
        return loop
    return build


def _set(path, value):
    def apply(obj):
        *head, last = path
        for k in head:
            obj = obj[k]
        obj[last] = value
    return apply


def _ledger_login():
    return next(json.loads(line) for line in (EXAMPLES / "ledger_entries.jsonl").read_text().splitlines()
                if json.loads(line)["kind"] == "login" and "message" in json.loads(line))


EXECUTOR = {"backend": "opencode", "model": "opencode-go/deepseek-v4.1-flash"}
BOUNDARIES = [
    # (变异号, 说明, schema, pointer, 造基础对象, 路径, 刚好合法, 刚好越界)
    ("m61", "节点 timeout_seconds 最小 1", "loop", "", lambda: example("loop_coding.json"),
     ["nodes", "tests", "timeout_seconds"], 1, 0),
    ("m64m", "model temperature 上限 2", "loop", "", _loop_node("model", {"prompt": "x", "output_schema": {"type": "object"}}),
     ["nodes", "probe", "params", "temperature"], 2, 2.001),
    ("m64m-min", "model temperature 下限 0", "loop", "", _loop_node("model", {"prompt": "x", "output_schema": {"type": "object"}}),
     ["nodes", "probe", "params", "temperature"], 0, -0.001),
    ("m64j", "judge temperature 上限 2", "loop", "", lambda: example("loop_coding.json"),
     ["nodes", "review", "params", "temperature"], 2, 2.001),
    ("m65", "agent executors 至少 1 个候选", "loop", "", _loop_node("agent", {"task": "x", "executors": []}),
     ["nodes", "probe", "params", "executors"], [EXECUTOR], []),
    ("m66", ".node.yaml argv 至少 1 个元素", "node", "", lambda: example("node_ground_coarse.json"),
     ["command", "argv"], ["python3"], []),
    ("m67", ".node.yaml timeout_seconds 最小 1", "node", "", lambda: example("node_ground_coarse.json"),
     ["timeout_seconds"], 1, 0),
    ("m69", "probe threshold_pct 上界 100", "executors", "", lambda: example("executors_config.json"),
     ["subscriptions", "commandcode-goat", "probe", "threshold_pct"], 100, 100.001),
    ("m69-min", "probe threshold_pct 下界不含 0", "executors", "", lambda: example("executors_config.json"),
     ["subscriptions", "commandcode-goat", "probe", "threshold_pct"], 0.001, 0),
    ("m70", "login message 最长 500 字符", "executors", "/$defs/ledger_entry", _ledger_login,
     ["message"], "说" * 500, "说" * 501),
]


@pytest.mark.parametrize("mid,why,schema,pointer,base,path,legal,illegal", BOUNDARIES, ids=[b[0] for b in BOUNDARIES])
def test_h09_boundary_just_legal_and_just_outside(mid, why, schema, pointer, base, path, legal, illegal):
    good = base()
    _set(path, legal)(good)
    ok, errors = _valid(schema, good, pointer)
    assert ok, (mid, why, errors)
    bad = base()
    _set(path, illegal)(bad)
    ok, _ = _valid(schema, bad, pointer)
    assert not ok, (mid, why)


# ---- F-07：loop 与设计稿的搜索次数边界 ----


def _leaf_errors(errors):
    for error in errors:
        if error.context:
            yield from _leaf_errors(error.context)
        else:
            yield error


def _assumed(value, wrap):
    return {"value": value, "assumed": True} if wrap else value


@pytest.mark.parametrize("schema, wraps", [
    pytest.param("loop", (), id="loop"),
    *(pytest.param("design", flags, id="design-" + "".join(str(int(flag)) for flag in flags))
      for flags in product((False, True), repeat=3)),
])
@pytest.mark.parametrize("max_calls, violation", [(0, "minimum"), (1, None), (100, None), (101, "maximum")])
def test_f07_web_search_max_calls_boundary(schema, wraps, max_calls, violation):
    if schema == "loop":
        search = {"provider": "openai", "web_search": {"max_calls": max_calls}}
        obj = _loop_node("model", {"prompt": "x", "output_schema": {"type": "object"}, **search})()
        path = ["nodes", "probe", "params", "web_search", "max_calls"]
    else:
        wrap_with, wrap_search, wrap_calls = wraps
        obj = example("design_model_cli.json")
        search = _assumed({"max_calls": _assumed(max_calls, wrap_calls)}, wrap_search)
        obj["steps"][0]["with"] = _assumed({"provider": "openai", "web_search": search}, wrap_with)
        path = ["steps", 0]
        for field, wrapped in zip(("with", "web_search", "max_calls"), wraps, strict=True):
            path.append(field)
            if wrapped:
                path.append("value")
    errors = list(validator(schema).iter_errors(obj))
    if violation is None:
        assert not errors, errors
    else:
        leaves = [(list(error.absolute_path), error.validator) for error in _leaf_errors(errors)]
        assert (path, violation) in leaves, leaves


# ---- 只改文字与 description 的项：守住说法不回退 ----

ROOT = EXAMPLES.parents[2]


def _schema(name):
    return json.loads((ROOT / "contracts" / f"{name}.schema.json").read_text())


def _agents():
    return (ROOT / "contracts" / "AGENTS.md").read_text()


def test_a17_quota_exhausted_three_cases_written():
    """A-17：额度耗尽分三种情形——有池且有下一个候选换执行者、无池终结失败、候选耗尽轮级暂停。"""
    sw = _schema("event")["$defs"]["p_retry"]["properties"]["switch"]["description"]
    assert "--fail" in sw and "no_executor" in sw
    line = next(x for x in _agents().splitlines() if "quota_exhausted（额度用完" in x)
    assert "原地换执行者" in line and "终结失败" in line and "no_executor=true" in line


def test_a22_publish_describes_both_results():
    """A-22：发布说明区分快进（目标得到被接纳的提交）与允许非快进（目标得到没经本轮检查的合并提交）。"""
    pub = _schema("loop")["properties"]["publish"]
    for text in (pub["description"], pub["properties"]["fast_forward_only"]["description"]):
        assert "合并提交" in text and "不经本轮检查" in text.replace("没经本轮检查", "不经本轮检查")
    assert "把该轮的 commit 快进到" not in pub["description"]
    assert "允许非快进时目标得到一个合并 commit" in _agents()


def test_a12_store_io_no_longer_lists_snapshot_writes():
    """A-12：Store 已不写快照（R81）；契约语义清单不再把写快照列为它的 IO，golden 的 snapshot.json 说明保留。"""
    line = next(x for x in _agents().splitlines() if "kernel 允许的阻塞 IO" in x)
    assert "写快照" not in line.replace("不写快照", "")
    assert "snapshot.json" in line


def test_a21_g09_event_descriptions_and_catalog_example_are_current():
    """A-21 + G-09：because 是构造时写入；via 举例不再列已删的飞书通道而有 mcp；run_finished.outcome 的子 loop
    说法是历史兼容；catalog 正例的通道只留本机登记的 stdout。via 仍是开放字符串。"""
    ev = _schema("event")
    assert "reducer" not in ev["properties"]["because"]["description"]
    assert "构造时写入" in ev["properties"]["because"]["description"]
    via = ev["$defs"]["p_human"]["properties"]["via"]
    assert "feishu" not in via["description"] and "mcp" in via["description"]
    assert via["type"] == "string" and "enum" not in via
    assert "历史兼容" in ev["$defs"]["p_run_finished"]["properties"]["outcome"]["description"]
    catalog = example("catalog_min.json")
    assert [c["name"] for c in catalog["installed"]["channels"]] == ["stdout"]
    notify_choices = [p.get("choices") for p in catalog["nodes"]["notify"]["params"] if p.get("choices")]
    assert notify_choices == [["stdout"]]


def test_a15_fields_without_producer_marked_read_only_compat():
    """A-15：node_started.session_id 与 run_finished.totals.per_branch 有读者没有生产者；不删，只标只读兼容。"""
    ev = _schema("event")["$defs"]
    started = ev["p_node_started"]["properties"]["session_id"]
    per_branch = ev["p_run_finished"]["properties"]["totals"]["properties"]["per_branch"]
    for field in (started, per_branch):
        assert "只读兼容" in field["description"] and "不产生" in field["description"]
    assert started["type"] == "string" and per_branch["type"] == "object"   # 字段仍在，形状不变


# ---- A-19：新增字段在规定的示例目录里有实例 ----

def test_a19_examples_cover_charge_id_no_executor_and_effort():
    """events_fix6_fields.jsonl：节点结果事件带 charge_id、paused 带 no_executor 与 earliest_recovery；
    loop_fix6_effort.json：agent 与 judge 带 params.effort。每条事件过 schema 且 id 是按内容算出的真 id。"""
    from pulseloop.kernel.events import event_id
    events = [json.loads(line) for line in (EXAMPLES / "events_fix6_fields.jsonl").read_text().splitlines()]
    for ev in events:
        ok, errors = _valid("event", ev)
        assert ok, (ev["type"], errors)
        assert ev["id"] == event_id(ev["run_id"], ev["type"], ev["round"], ev["branch"], ev.get("node"),
                                    ev.get("attempt"), ev["payload"])
    result = next(e for e in events if e["type"] in ("node_finished", "node_failed"))
    assert result["payload"]["charge_id"].startswith("sha256:")
    paused = next(e for e in events if e["type"] == "paused")
    assert paused["payload"]["no_executor"] is True and paused["payload"]["earliest_recovery"]
    assert "node" not in paused and "attempt" not in paused   # 轮级暂停
    loop = example("loop_fix6_effort.json")
    ok, errors = _valid("loop", loop)
    assert ok, errors
    kinds = {n["kind"]: n["params"].get("effort") for n in loop["nodes"].values() if n["kind"] in ("agent", "judge")}
    assert kinds["agent"] and kinds["judge"]

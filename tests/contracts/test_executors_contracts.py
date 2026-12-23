"""第八份 schema executors：本机配置（额度源、池）、账本条目；loop 的 executors/pool；event 的 executor_selected。"""
import json
from copy import deepcopy
from pathlib import Path

import pytest

from tests.contracts.test_schemas import EXAMPLES, ROOT, example, load, validator

pytestmark = pytest.mark.fast_contract

CONFIG = lambda: example("executors_config.json")  # noqa: E731
LEDGER = lambda: [json.loads(l) for l in (EXAMPLES / "ledger_entries.jsonl").read_text().splitlines()]  # noqa: E731
ENTRY = "/$defs/ledger_entry"


def cfg_ok(c):
    return validator("executors").is_valid(c)


def entry_ok(e):
    return validator("executors", ENTRY).is_valid(e)


# ---------------------------------------------------------------- 配置

def test_example_config_passes_and_docs_copy_is_identical():
    assert cfg_ok(CONFIG())
    docs = ROOT / "docs/plans/2026-10-18-executors/executors.example.json"
    if docs.exists():
        assert json.loads(docs.read_text()) == CONFIG()


def test_minimal_config():
    assert cfg_ok({"schema": "pulseloop.executors/1", "subscriptions": {}})
    assert cfg_ok({"schema": "pulseloop.executors/1",
                   "subscriptions": {"a": {"backend": "codex", "models": ["*"]}}})


@pytest.mark.parametrize("why,mutate", [
    ("缺 schema", lambda c: c.pop("schema")),
    ("schema 版本不对", lambda c: c.update(schema="pulseloop.executors/2")),
    ("缺 subscriptions", lambda c: c.pop("subscriptions")),
    ("顶层多余键", lambda c: c.update(extra=1)),
    ("额度源缺 backend", lambda c: c["subscriptions"]["opencode-go"].pop("backend")),
    ("额度源缺 models", lambda c: c["subscriptions"]["opencode-go"].pop("models")),
    ("models 为空", lambda c: c["subscriptions"]["opencode-go"].update(models=[])),
    ("额度源多余键", lambda c: c["subscriptions"]["opencode-go"].update(quota=1)),
    ("额度源 id 大写", lambda c: c["subscriptions"].update({"Bad": {"backend": "x", "models": ["m"]}})),
    ("模型模式含 ?", lambda c: c["subscriptions"]["opencode-go"].update(models=["opencode-go/?"])),
    ("模型模式含 []", lambda c: c["subscriptions"]["opencode-go"].update(models=["opencode-go/[ab]"])),
    ("模型模式含 {}", lambda c: c["subscriptions"]["opencode-go"].update(models=["{a,b}"])),
    ("模型模式含空白", lambda c: c["subscriptions"]["opencode-go"].update(models=["a b"])),
    ("模型模式为空串", lambda c: c["subscriptions"]["opencode-go"].update(models=[""])),
    ("limit 缺 window", lambda c: c["subscriptions"]["opencode-go"]["limits"][0].pop("window")),
    ("limit 缺 unit", lambda c: c["subscriptions"]["opencode-go"]["limits"][0].pop("unit")),
    ("limit 缺 max", lambda c: c["subscriptions"]["opencode-go"]["limits"][0].pop("max")),
    ("unit 未知", lambda c: c["subscriptions"]["opencode-go"]["limits"][0].update(unit="eur")),
    ("max 为 0", lambda c: c["subscriptions"]["opencode-go"]["limits"][0].update(max=0)),
    ("max 为负", lambda c: c["subscriptions"]["opencode-go"]["limits"][0].update(max=-1)),
    ("max 是字符串", lambda c: c["subscriptions"]["opencode-go"]["limits"][0].update(max="12")),
    ("window 不是时长", lambda c: c["subscriptions"]["opencode-go"]["limits"][0].update(window="five hours")),
    ("window 带空格", lambda c: c["subscriptions"]["opencode-go"]["limits"][0].update(window="5 h")),
    ("window 次序颠倒", lambda c: c["subscriptions"]["opencode-go"]["limits"][0].update(window="30m1h")),
    ("cooldown 不是时长", lambda c: c["subscriptions"]["opencode-go"].update(cooldown="soon")),
    ("limit 多余键", lambda c: c["subscriptions"]["opencode-go"]["limits"][0].update(currency="USD")),
    ("池为空数组", lambda c: c["pools"].update({"empty": []})),
    ("池名大写", lambda c: c["pools"].update({"Cheap": [{"backend": "a", "model": "b"}]})),
    ("池成员缺 model", lambda c: c["pools"]["cheap-agent"][0].pop("model")),
    ("池成员缺 backend", lambda c: c["pools"]["cheap-agent"][0].pop("backend")),
    ("池成员 model 通配", lambda c: c["pools"]["cheap-agent"][0].update(model="opencode/*-free")),
    ("池成员 effort 不在枚举", lambda c: c["pools"]["cheap-agent"][0].update(effort="ultra")),
    ("池成员多余键", lambda c: c["pools"]["cheap-agent"][0].update(provider="x")),
    ("池不是数组", lambda c: c["pools"].update({"x": {"backend": "a", "model": "b"}})),
])
def test_bad_config_is_rejected(why, mutate):
    c = CONFIG()
    mutate(c)
    assert not cfg_ok(c), why


@pytest.mark.parametrize("scope,ok", [("subscription", True), ("model", True), ("executor", False), ("", False), (None, False)])
def test_cooldown_scope(scope, ok):
    c = CONFIG()
    c["subscriptions"]["opencode-go"]["cooldown_scope"] = scope
    assert cfg_ok(c) is ok


def test_example_config_scopes_and_schema_wording():
    subs = CONFIG()["subscriptions"]
    assert subs["commandcode-goat"]["cooldown_scope"] == "model"
    assert "cooldown_scope" not in subs["opencode-go"] and "cooldown_scope" not in subs["opencode-zen-free"]
    props = load("executors")["$defs"]["subscription"]["properties"]
    assert props["cooldown_scope"]["default"] == "subscription" and "窗口累计" in props["cooldown_scope"]["description"]
    ex = load("executors")["$defs"]["ledger_exhausted"]["description"]
    assert "retry_after_seconds" in ex and "30 天" in ex and "最大值" in ex


@pytest.mark.parametrize("window", ["5h", "1d", "7d", "30d", "90s", "1h30m", "2d12h", "45m"])
def test_duration_forms_accepted(window):
    c = CONFIG()
    c["subscriptions"]["opencode-go"]["limits"][0]["window"] = window
    c["subscriptions"]["opencode-go"]["cooldown"] = window
    assert cfg_ok(c)


@pytest.mark.parametrize("unit", ["usd", "credits", "calls", "tokens"])
def test_every_unit_accepted(unit):
    c = CONFIG()
    c["subscriptions"]["commandcode-goat"]["limits"] = [{"window": "5h", "unit": unit, "max": 1.5}]
    assert cfg_ok(c)


def test_schema_says_usd_counts_only_usd_and_never_zero():
    desc = load("executors")["$defs"]["limit"]["properties"]["unit"]["description"]
    assert "USD" in desc and "不当 0" in desc and "不适用" in desc
    assert "tokens 或 calls" in desc and "cost 恒为 0" in desc


# ---------------------------------------------------------------- 账本

def test_ledger_examples_pass_and_cover_five_kinds():
    rows = LEDGER()
    assert {r["kind"] for r in rows} == {"charge", "exhausted", "login", "reset", "snapshot"}
    for r in rows:
        assert entry_ok(r), r


def _row(kind):
    return deepcopy(next(r for r in LEDGER() if r["kind"] == kind))


@pytest.mark.parametrize("kind,mutate", [
    ("charge", lambda e: e.pop("schema")),
    ("charge", lambda e: e.update(schema="pulseloop.ledger/2")),
    ("charge", lambda e: e.pop("at")),
    ("charge", lambda e: e.update(at="2026-10-18T09:00:00+08:00")),   # 账本的 at 必须 Z
    ("charge", lambda e: e.update(at="2026-10-18 09:00:00Z")),
    ("charge", lambda e: e.pop("calls")),
    ("charge", lambda e: e.update(calls=0)),
    ("charge", lambda e: e.update(calls=1.5)),
    ("charge", lambda e: e.pop("usage")),
    ("charge", lambda e: e["usage"].pop("currency")),            # cost 必须带币种
    ("charge", lambda e: e["usage"].update(currency="usd")),
    ("charge", lambda e: e["usage"].update(cost=-0.1)),
    ("charge", lambda e: e["usage"].update(tokens=-1)),
    ("charge", lambda e: e["usage"].update(tokens=1.5)),
    ("charge", lambda e: e["usage"].update(extra=1)),
    ("charge", lambda e: e.pop("subscription")),
    ("charge", lambda e: e.pop("executor")),
    ("charge", lambda e: e.update(extra=1)),
    ("exhausted", lambda e: e.pop("message_digest")),
    ("exhausted", lambda e: e.update(message_digest="quota exceeded")),   # 只记 digest，不记原话
    ("exhausted", lambda e: e.update(reset_at="tomorrow")),
    ("exhausted", lambda e: e.update(retry_after_seconds=-1)),
    ("exhausted", lambda e: e.update(retry_after_seconds=1.5)),
    ("exhausted", lambda e: e.update(message="原话")),
    ("login", lambda e: e.pop("ok")),
    ("login", lambda e: e.update(ok="yes")),
    ("login", lambda e: e.update(message="x" * 501)),
    ("reset", lambda e: e.pop("by")),
    ("reset", lambda e: e.update(by="")),
    ("reset", lambda e: e.update(executor={"backend": "a", "model": "b"})),
    ("snapshot", lambda e: e.pop("windows")),
    ("snapshot", lambda e: e.pop("source")),
    ("snapshot", lambda e: e.update(source="manual")),          # 探测来源是闭集
    ("snapshot", lambda e: e["windows"][0].update(window="1h")),  # 窗口名是闭集 5h/7d/1d
    ("snapshot", lambda e: e["windows"][0].update(used_pct=-1)),
    ("snapshot", lambda e: e["windows"][0].update(resets_at="6d 4h")),   # 必须是 UTC ISO，不许存相对时间
    ("snapshot", lambda e: e["windows"][0].pop("used_pct")),
    ("snapshot", lambda e: e.update(requests_this_period=1.5)),
    ("snapshot", lambda e: e.update(username="alice")),          # 用户名不进账本
    ("snapshot", lambda e: e.update(extra=1)),
])
def test_bad_ledger_entry_is_rejected(kind, mutate):
    e = _row(kind)
    mutate(e)
    assert not entry_ok(e)


def test_unknown_kind_and_kind_mismatch_rejected():
    e = _row("charge")
    e["kind"] = "refund"
    assert not entry_ok(e)
    e = _row("reset")
    e["kind"] = "charge"
    assert not entry_ok(e)


def test_fractional_seconds_allowed_in_at():
    e = _row("charge")
    e["at"] = "2026-10-18T09:00:00.123456Z"
    assert entry_ok(e)


def test_usage_may_omit_everything_but_not_lie_with_zero():
    e = _row("charge")
    e["usage"] = {}
    assert entry_ok(e)     # 后端什么都没报：不写，调度器按"不适用"处理
    desc = load("executors")["$defs"]["ledger_usage"]["description"]
    assert "不能写 0 冒充" in desc


# ---------------------------------------------------------------- 探测（usage-probe，2026-10-19）

def test_example_config_has_probe_on_commandcode():
    probe = CONFIG()["subscriptions"]["commandcode-goat"]["probe"]
    assert probe == {"every": "30m", "threshold_pct": 95}
    desc = load("executors")["$defs"]["subscription"]["properties"]["probe"]["description"]
    assert "quota_status" in desc and "没配 probe" in desc


@pytest.mark.parametrize("probe,ok", [
    ({"every": "30m", "threshold_pct": 95}, True),
    ({"every": "1h30m"}, True),                       # threshold 缺省 95
    ({"threshold_pct": 50}, True),
    ({}, True),                                       # 全缺省
    ({"every": "soon"}, False),                       # 不是人话时长
    ({"every": "0s"}, True),                          # schema 只管形状；大于 0 由 check_config 查（kernel 测试）
    ({"threshold_pct": 0}, False),
    ({"threshold_pct": 100.5}, False),
    ({"threshold_pct": "95"}, False),
    ({"every": "30m", "extra": 1}, False),
    ("30m", False),                                   # probe 必须是对象
])
def test_probe_field(probe, ok):
    c = CONFIG()
    c["subscriptions"]["commandcode-goat"]["probe"] = probe
    assert cfg_ok(c) is ok


def test_snapshot_optional_fields_may_be_omitted():
    e = _row("snapshot")
    e.pop("credits_used_pct"), e.pop("requests_this_period")
    assert entry_ok(e)


# ---------------------------------------------------------------- loop

def _loop_with(node, params):
    loop = example("loop_coding.json")
    loop["nodes"][node]["params"] = params
    return loop


POOL = [{"backend": "opencode", "model": "opencode/deepseek-v4.1-flash-free"},
        {"backend": "commandcode", "model": "deepseek/deepseek-v4.1-flash", "effort": "high"}]


def test_agent_executors_accepted_with_pool_and_task():
    v = validator("loop")
    assert v.is_valid(_loop_with("engineer", {"task": "t", "executors": POOL}))
    assert v.is_valid(_loop_with("engineer", {"task": "t", "executors": POOL, "pool": "cheap-agent", "effort": "low"}))


def test_old_agent_without_executors_unchanged():
    v = validator("loop")
    assert v.is_valid(example("loop_coding.json"))
    assert v.is_valid(_loop_with("engineer", {"task": "t", "backend": "dsh", "model": "deepseek-v4-flash"}))
    assert v.is_valid(_loop_with("engineer", {"task": "t"}))


@pytest.mark.parametrize("extra", [{"backend": "dsh"}, {"model": "m"}, {"backend": "dsh", "model": "m"}])
def test_agent_executors_excludes_backend_and_model(extra):
    assert not validator("loop").is_valid(_loop_with("engineer", {"task": "t", "executors": POOL, **extra}))


@pytest.mark.parametrize("params", [
    {"task": "t", "pool": "cheap-agent"},                         # pool 只作记录，必须伴随 executors
    {"task": "t", "executors": []},
    {"task": "t", "executors": [{"backend": "x"}]},
    {"task": "t", "executors": [{"backend": "x", "model": "m", "effort": "ultra"}]},
    {"task": "t", "executors": [{"backend": "x", "model": "a*"}]},
    {"task": "t", "executors": POOL, "pool": "Bad Name"},
])
def test_agent_bad_executors_rejected(params):
    assert not validator("loop").is_valid(_loop_with("engineer", params))


def test_judge_executors_accepted_and_exclusive():
    v = validator("loop")
    assert v.is_valid(_loop_with("review", {"prompt": "p", "executors": POOL, "pool": "strong-judge", "effort": "high"}))
    for extra in ({"provider": "dsh"}, {"backend": "codex"}, {"model": "m"}):
        assert not v.is_valid(_loop_with("review", {"prompt": "p", "executors": POOL, **extra})), extra
    assert not v.is_valid(_loop_with("review", {"prompt": "p", "pool": "strong-judge"}))
    # 老写法不变：provider 与 backend 仍互斥
    assert v.is_valid(_loop_with("review", {"prompt": "p", "backend": "codex", "model": "m"}))
    assert not v.is_valid(_loop_with("review", {"prompt": "p", "backend": "codex", "provider": "dsh"}))


# ---------------------------------------------------------------- event

def _selected(**payload_over):
    payload = {"executor": {"backend": "opencode", "model": "opencode/deepseek-v4.1-flash-free"},
               "subscription": "opencode-zen-free", "skipped": []}
    payload.update(payload_over)
    return {"schema": "pulseloop.event/2", "id": "sha256:" + "0" * 64, "seq": 4, "ts": "2026-10-18T09:00:00Z",
            "run_id": "r1", "type": "executor_selected", "round": 1, "branch": "main", "node": "engineer",
            "attempt": 1, "because": "选定", "payload": payload}


SKIP = {"executor": {"backend": "opencode", "model": "opencode-go/x"}, "subscription": "opencode-go",
        "reason": "window_exhausted", "detail": "opencode-go 5 小时窗口已用 $11.80 / $12"}


def test_executor_selected_accepted():
    v = validator("event")
    assert v.is_valid(_selected())
    assert v.is_valid(_selected(pool="cheap-agent", skipped=[SKIP]))
    no_sub = {k: v for k, v in SKIP.items() if k != "subscription"}
    assert v.is_valid(_selected(skipped=[{**no_sub, "reason": "not_in_any_subscription", "detail": "x"}]))


def test_skip_reasons_are_the_closed_five():
    assert set(load("executors")["$defs"]["skip_reason"]["enum"]) == {
        "not_logged_in", "cooling_down", "window_exhausted", "capability_mismatch", "not_in_any_subscription"}
    assert not validator("event").is_valid(_selected(skipped=[{**SKIP, "reason": "rate_limited"}]))


@pytest.mark.parametrize("mutate", [
    lambda e: e["payload"].pop("executor"),
    lambda e: e["payload"].pop("subscription"),
    lambda e: e["payload"].pop("skipped"),
    lambda e: e["payload"].update(extra=1),
    lambda e: e["payload"]["skipped"].append({**SKIP, "detail": ""}),
    lambda e: e["payload"]["skipped"].append({k: v for k, v in SKIP.items() if k != "reason"}),
    lambda e: e["payload"]["executor"].pop("model"),
    lambda e: e.pop("node"),
    lambda e: e.pop("attempt"),
])
def test_executor_selected_rejections(mutate):
    e = _selected()
    mutate(e)
    assert not validator("event").is_valid(e)


def test_paused_no_executor_marker_and_recovery():
    """2026-10-19 executor-polish：paused payload 的可选字段 no_executor（const true）与
    earliest_recovery（date-time）——调度器选不出执行者的轮级暂停的结构化标记。"""
    v = validator("event", "/$defs/p_paused")
    payload = {"reason": "budget_exceeded", "prompt": "没有可用的执行者", "after_seq": 3,
               "options": [{"key": "c", "label": "恢复后继续", "action": "continue"},
                           {"key": "s", "label": "停止运行", "action": "stop"}],
               "no_executor": True, "earliest_recovery": "2026-10-19T04:20:00Z"}
    assert v.is_valid(payload), list(v.iter_errors(payload))
    assert not v.is_valid({**payload, "no_executor": False})               # const true
    assert not v.is_valid({**payload, "earliest_recovery": "改天再说"})     # date-time
    assert not v.is_valid({**payload, "earliest_recovery": None})          # 不许显式 null


# ---------------------------------------------------------------- 消费身份与时刻精度（2026-10-29 executor-accounting）

def _identified():
    return deepcopy(next(r for r in LEDGER() if r["kind"] == "charge" and "charge_id" in r))


def test_identified_charge_example_is_valid_and_keeps_millisecond_precision():
    e = _identified()
    assert entry_ok(e) and e["at"].endswith(".125Z")
    desc = load("executors")["$defs"]["ledger_charge"]["description"]
    assert "charge_id" in desc and "不按内容合并" in desc
    assert "不向上取整" in load("executors")["$defs"]["utc"]["description"]


@pytest.mark.parametrize("drop", ["run_id", "node", "branch", "round", "attempt"])
def test_charge_id_requires_the_whole_identity(drop):
    e = _identified()
    e.pop(drop)
    assert not entry_ok(e)


@pytest.mark.parametrize("mutate", [
    lambda e: e.update(charge_id="attempt-2"),                   # 必须是 digest
    lambda e: e.update(charge_id="sha256:" + "C" * 64),
    lambda e: e.update(round=0),
    lambda e: e.update(attempt=0),
    lambda e: e.update(attempt=1.5),
    lambda e: e.update(branch=""),
])
def test_bad_charge_identity_rejected(mutate):
    e = _identified()
    mutate(e)
    assert not entry_ok(e)


def test_identity_fields_without_charge_id_stay_optional():
    e = _identified()
    e.pop("charge_id")
    assert entry_ok(e)            # 没有身份就按旧条目处理（每条单独算），附带的 branch/round/attempt 只作显示


def test_empty_probe_documented_as_configured():
    desc = load("executors")["$defs"]["subscription"]["properties"]["probe"]["description"]
    assert "写 {} 与把两个字段都写成缺省值等价" in desc and "不写 probe 键才是不探测" in desc


def test_node_result_payload_accepts_optional_charge_id():
    from pulseloop.kernel import events as E
    result = example("result_agent_ok.json")
    cid = "sha256:" + "c" * 64
    base = dict(run_id="r1", ts="2026-10-18T09:00:05.250Z", round=1, branch="main", result=result)
    v = validator("event")
    with_id = {**E.node_finished(**base, charge_id=cid), "seq": 9}
    assert v.is_valid(with_id), list(v.iter_errors(with_id))
    assert with_id["payload"]["charge_id"] == cid
    failed = {**result, "status": "failed", "error": {"kind": "backend_error", "message": "x"}}
    failed.pop("output"), failed.pop("output_digest")
    assert v.is_valid({**E.node_failed(**{**base, "result": failed}, charge_id=cid), "seq": 9})
    # 旧日志：不给 charge_id 时 payload 只有 result，事件 id 与改动前的公式逐字相同
    old = E.node_finished(**base)
    assert old["payload"] == {"result": result}
    assert old["id"] == E.event_id("r1", "node_finished", 1, "main", result["node"], result["attempt"], {"result": result})
    assert with_id["id"] != old["id"]
    for bad in ("attempt-1", "sha256:" + "C" * 64, None):
        e = deepcopy(with_id)
        e["payload"]["charge_id"] = bad
        assert not v.is_valid(e), bad
    e = deepcopy(with_id)
    e["payload"]["extra"] = 1
    assert not v.is_valid(e)

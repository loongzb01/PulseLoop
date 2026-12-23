"""第六轮 K 线（kernel-rules6）的直接回归：数值比较、图校验、执行者选择与账本。每条测试的名字或 docstring 标编号。"""
import decimal

import pytest

from tests.kernel.kernel_helpers import D0, Sim, result
from pulseloop.kernel import driver as D
from pulseloop.kernel import events as E
from pulseloop.kernel import state as R

pytestmark = pytest.mark.fast_contract


def _loop(nodes, edges=(), **extra):
    return {"schema": "pulseloop.loop/2", "name": "rules6", "nodes": nodes, "edges": list(edges), **extra}


MODEL = {"kind": "model", "params": {"prompt": "x", "output_schema": {"type": "object"}}}


# ---------------------------------------------------------------- B-07：十进制累加与比较

def _spend(loop, costs, currency="USD"):
    """每轮一次 model 尝试，各花一笔 cost；返回折叠后的状态。"""
    s = Sim(loop)
    for i, cost in enumerate(costs, 1):
        s.start(i)
        c = {**s.c, "round": i}
        s.add(E.node_started(**c, node="p", attempt=1, input_digest=D0))
        s.add(E.node_finished(**c, result=result("p", "model", usage={"cost": cost, "currency": currency})))
        s.finish_round()
    return s.s


def test_b07_budget_exactly_spent_by_decimal_sum_is_reached():
    """B-07：0.1 + 0.7 USD 恰好用完 0.8 的预算，算到限（修前浮点和 0.7999999999999999 没命中）。"""
    loop = _loop({"p": MODEL}, iteration={"max_rounds": 3}, boundary={"budget": {"cost": 0.8, "currency": "USD"}})
    st = _spend(loop, [0.1, 0.7])
    assert st.usage["costs"]["USD"] == 0.8
    assert D.budget_exceeded(loop, st) == "cost"
    other = dict(loop, boundary={"budget": {"cost": 0.8, "currency": "CNY"}})
    assert D.budget_exceeded(other, st) is None          # 分币种比较不变
    under = dict(loop, boundary={"budget": {"cost": 0.81, "currency": "USD"}})
    assert D.budget_exceeded(under, st) is None


def test_b07_sum_usage_keeps_json_number_types_and_round_trips_single_values():
    """B-07：累加结果仍是 JSON 数——全整数是 int，有小数是 float；单笔原样往返（旧日志 totals 逐字不变）。"""
    assert R.sum_usage([{"cost": 1}, {"cost": 2}])["costs"]["USD"] == 3
    assert type(R.sum_usage([{"cost": 1}, {"cost": 2}])["costs"]["USD"]) is int
    mixed = R.sum_usage([{"cost": 1}, {"cost": 0.5}])["costs"]["USD"]
    assert mixed == 1.5 and type(mixed) is float
    for x in (0.7999999999999999, 0.30000000000000004, 1e-07, 123456789.12345679, 5e-324):
        assert R.sum_usage([{"cost": x}])["costs"]["USD"] == x
    assert R.sum_usage([{"cost": 0.1}, {"cost": 0.2}])["costs"]["USD"] == 0.3
    # token 计数与 seconds 照旧用 + 累加
    agg = R.sum_usage([{"input_tokens": 3, "seconds": 0.1}, {"input_tokens": 4, "seconds": 0.2}])
    assert agg["input_tokens"] == 7 and agg["seconds"] == 0.1 + 0.2


def test_b07_sum_usage_ignores_caller_decimal_context():
    """B-07：调用方把 Decimal 精度改成 2 不影响累加。"""
    with decimal.localcontext() as ctx:
        ctx.prec = 2
        assert R.sum_usage([{"cost": 0.125}, {"cost": 0.001}])["costs"]["USD"] == 0.126


def _metric_loop(rule, goal="max"):
    return _loop({"p": MODEL}, iteration={"metrics": [{"name": "v", "from": "p.x", "goal": goal}],
                                          "max_rounds": 3, "accept": rule})


def _two_rounds(loop, first, second):
    s = Sim(loop).start()
    s.run_node("p", 1, {"x": first})
    s.finish_round(metrics={"v": first})
    s.start(2)
    s.run_node("p", 1, {"x": second})
    return s.s


@pytest.mark.parametrize("goal,first,second", [("max", 0.2, 0.3), ("min", 0.3, 0.2), ("max", 1.1, 1.2)])
def test_b07_improvement_exactly_equal_to_min_delta_is_reached(goal, first, second):
    """B-07：提升恰好等于 --min-delta 算达标（修前 0.3-0.2=0.09999999999999998 不达标）。"""
    loop = _metric_loop("builtin:improve --metric v --min-delta 0.1", goal)
    st = _two_rounds(loop, first, second)
    assert D.evaluate_accept(loop, st, D.collect_metrics(loop, st))[0] is True
    stricter = _metric_loop("builtin:improve --metric v --min-delta 0.10000000000000001", goal)
    assert D.evaluate_accept(stricter, st, D.collect_metrics(stricter, st))[0] is False   # 原文十进制，不先变 float


def test_b07_reached_and_budget_compare_user_decimal_text():
    """B-07：reached 的 --value 按原文十进制比较；minutes 预算按微秒精确比较。"""
    loop = _metric_loop("builtin:reached --metric v --value 0.3")
    s = Sim(loop).start()
    s.run_node("p", 1, {"x": 0.1 + 0.2})        # 0.30000000000000004 > 0.3
    assert D.evaluate_accept(loop, s.s, D.collect_metrics(loop, s.s))[0] is True
    rule = D.parse_rule("builtin:improve --metric v --min-delta 0.01")
    assert rule.min_delta == 0.01 and rule.exact_min_delta == decimal.Decimal("0.01")   # 显示用的 float 字段不变
    timed = _loop({"p": MODEL}, boundary={"budget": {"minutes": 0.1}})
    st = Sim(timed).start().s                   # 10:00:00 开始；0.1 分钟 = 6 秒
    assert D.budget_exceeded(timed, st, "2026-10-09T10:00:05.999999Z") is None
    assert D.budget_exceeded(timed, st, "2026-10-09T10:00:06Z") == "minutes"


def _reached(goal, metric, value):
    loop = _metric_loop(f"builtin:reached --metric v --value {value}", goal)
    s = Sim(loop).start()
    s.run_node("p", 1, {"x": metric})
    return D.evaluate_accept(loop, s.s, D.collect_metrics(loop, s.s))[0]


@pytest.mark.parametrize("goal,metric,value,reached", [
    ("max", 2 ** 53, "9007199254740993", False),           # 浮点下 --value 变成 2**53，会误判达到
    ("min", 2 ** 53 + 1, "9007199254740993", True),        # 浮点下 2**53+1 > 2**53，会误判未达
    ("max", 0.3, "0.30000000000000001", False),            # 浮点下 --value 变成 0.3，会误判达到
])
def test_b07_k2_reached_value_compares_rule_text_not_its_float(goal, metric, value, reached):
    """B-07（K2）：reached 比较规则原文的十进制 --value（exact_value），不是它的 float；这些样例上两种比较结论相反。"""
    assert _reached(goal, metric, value) is reached


def test_b07_k2_minutes_budget_compares_exact_microseconds():
    """B-07（K2）：minutes 预算按微秒整数与 minutes×60 000 000 精确比较；9.10106 分钟 = 546.0636 秒，
    浮点除法 546.0636/60 < 9.10106 会漏判恰好到限。"""
    timed = _loop({"p": MODEL}, boundary={"budget": {"minutes": 9.10106}})
    st = Sim(timed).start().s                   # 10:00:00 开始
    assert D.budget_exceeded(timed, st, "2026-10-09T10:09:06.0636Z") == "minutes"
    assert D.budget_exceeded(timed, st, "2026-10-09T10:09:06.063599Z") is None


# ---------------------------------------------------------------- B-19：不能表示成有限数的阈值

def test_b19_threshold_beyond_float_range_fails_graph_check_with_bad_rule():
    """B-19：reached 阈值 10^320 解析成无穷大——现在 parse_rule 拒绝，graph.check 报 BAD_RULE 并给可执行的替换。"""
    from pulseloop.kernel import graph, types
    rule = "builtin:reached --metric v --value " + str(10 ** 320)
    loop = _metric_loop(rule)
    assert not types.validate("loop", loop)
    errs = graph.check(loop)
    assert [e["code"] for e in errs] == ["BAD_RULE"]
    assert errs[0]["at"] == "/iteration/accept" and "有限数" in errs[0]["message"]
    assert errs[0]["fix"] == "set iteration.accept builtin:no_regress"
    with pytest.raises(D.RuleError):
        D.parse_rule("builtin:improve --metric v --min-delta " + str(10 ** 320))
    for ok in (str(10 ** 308), "1" + "7" * 308):      # 1e308 以内照旧
        assert graph.check(_metric_loop("builtin:reached --metric v --value " + ok)) == []
        assert D.parse_rule("builtin:reached --metric v --value " + ok).exact_value == decimal.Decimal(ok)


# ---------------------------------------------------------------- B-08：指标重名

def _dup_loop(extra=()):
    metrics = [{"name": "v", "from": "p.x", "goal": "max"}, {"name": "w", "from": "p.x"},
               {"name": "v", "from": "p.y", "goal": "min"}, *extra]
    return _loop({"p": MODEL}, iteration={"metrics": metrics, "accept": "builtin:improve --metric v"})


def test_b08_duplicate_metric_name_rejected_at_the_second_occurrence():
    """B-08：两个指标同名、方向相反，schema 放行，graph.check 报 DUPLICATE_METRIC 并定位到第二个同名指标。"""
    from pulseloop.kernel import graph, types
    loop = _dup_loop()
    assert not types.validate("loop", loop)
    errs = graph.check(loop)
    assert [(e["code"], e["at"]) for e in errs] == [("DUPLICATE_METRIC", "/iteration/metrics/2/name")]
    assert "iteration.metrics[0]" in errs[0]["message"]
    assert errs[0]["fix"] == "set iteration.metrics.2.name v_2"
    third = graph.check(_dup_loop([{"name": "v", "from": "p.z"}, {"name": "v_2", "from": "p.z"}]))
    assert [e["at"] for e in third if e["code"] == "DUPLICATE_METRIC"] == ["/iteration/metrics/2/name",
                                                                           "/iteration/metrics/3/name"]
    # T3（smallfix6）随新口径改：修前是 v_3，与 third[0] 的 v_3 撞名；同一次 check 的 fix 互相避让
    assert third[0]["fix"] == "set iteration.metrics.2.name v_3"
    assert third[1]["fix"] == "set iteration.metrics.3.name v_4"
    names = [m["name"] for m in _dup_loop()["iteration"]["metrics"]] + ["x" * 64]
    long = graph._fresh_metric("x" * 64, 7, names)
    assert long == "x" * 62 + "_7" and not types.validate("loop#/$defs/id", long)


def test_b08_doctor_fix_executes_verbatim_and_clears_the_error():
    """B-08：doctor 给的 fix 原样执行（与 test_doctor 同一个入口），执行后不再重名、错误不变多。"""
    from pulseloop.authoring import doctor
    from pulseloop.interfaces import commands
    from pulseloop.kernel import graph
    loop = _dup_loop()
    before = graph.check(loop)
    fix = doctor.translate(loop, before[0])["fix"]
    assert fix == before[0]["fix"]
    response = commands.run(loop, fix)
    assert response["ok"], response
    assert [m["name"] for m in loop["iteration"]["metrics"]] == ["v", "w", "v_2"]
    assert graph.check(loop) == []


# ---------------------------------------------------------------- A-04：check 输出字段表

def test_a04_check_output_fields_equal_checker_schema_top_level_properties():
    """A-04：graph 认的 check 输出字段集合 = checker.schema.json 顶层 properties（从 kernel.types 内嵌的 schema 读）。"""
    from pulseloop.kernel import graph, types
    assert set(graph.FIXED_OUTPUT["check"]["properties"]) == set(types.SCHEMAS["checker"]["properties"])


def test_a04_downstream_can_read_check_schema_field():
    """A-04：下游读 {{inputs.c.schema}} 不再报 BAD_FIELD；没声明的字段照旧报。"""
    from pulseloop.kernel import graph, types
    check = {"kind": "check", "params": {"provider": "tests"}}
    out = {"schema": "pulseloop.checker/2", "status": "pass", "findings": []}
    assert not types.validate("checker", out)
    for field, codes in (("schema", []), ("nope", ["BAD_FIELD"])):
        notify = {"kind": "notify", "params": {"message": "{{inputs.c.%s}}" % field}}
        loop = _loop({"c": check, "n": notify}, [{"from": "c", "to": "n"}])
        assert [e["code"] for e in graph.check(loop)] == codes, field


# ---------------------------------------------------------------- B-10：数组下标只认 ASCII 数字

@pytest.mark.parametrize("seg", ["²", "٣", "４", "1²"])
def test_b10_non_ascii_digit_index_raises_template_error_like_out_of_range(seg):
    """B-10：下标 "²"（过 isdigit）不再抛原生 ValueError，与越界下标同一口径抛带参数位置的 TemplateError；
    int() 认的其它 Unicode 数字（"٣"、"４"）也不再悄悄当下标取值。"""
    from pulseloop.kernel import template as T
    ctx = {"inputs": {"p": {"v": [{"k": 2}, 1, 2, 3, 4]}}}
    assert T.expand("{{inputs.p.v.0.k}}", ctx, "/nodes/n/params/message") == 2
    with pytest.raises(T.TemplateError) as out_of_range:
        T.expand("{{inputs.p.v.9}}", ctx, "/nodes/n/params/message")
    with pytest.raises(T.TemplateError) as bad:
        T.expand("x {{inputs.p.v.%s}}" % seg, ctx, "/nodes/n/params/message")
    assert bad.value.at == out_of_range.value.at == "/nodes/n/params/message"
    assert str(bad.value) == f"/nodes/n/params/message：{{{{inputs.p.v.{seg}}}}} p 的输出里没有 v.{seg}"


def test_b10_graph_local_ref_with_non_ascii_index_is_unconfirmed_not_a_crash():
    """B-10：graph 解析本地 $ref 时路径段 "²" 落在列表上，同越界一样判"无法确认"，不抛 ValueError。"""
    from pulseloop.kernel import graph
    root = {"prefixItems": [{"type": "object", "additionalProperties": False}]}
    assert graph._deref(root, {"$ref": "#/prefixItems/0"}) == root["prefixItems"][0]
    assert graph._deref(root, {"$ref": "#/prefixItems/²"}) is None
    assert graph._deref(root, {"$ref": "#/prefixItems/9"}) is None


# ---------------------------------------------------------------- H-08a：快照保鲜的等号

def _probe_cfg(every="30m"):
    return {"schema": "pulseloop.executors/1",
            "subscriptions": {"cc": {"backend": "commandcode", "models": ["deepseek/*"], "cooldown": "1h",
                                     "probe": {"every": every, "threshold_pct": 95}}}}


CC = {"backend": "commandcode", "model": "deepseek/x"}
NEED = {"read_only": False, "effort": None}


def _snapshot(at, used=97, resets_at=None):
    from pulseloop.kernel import executors as X
    w = {"window": "5h", "used_pct": used, **({"resets_at": X.iso(resets_at)} if resets_at else {})}
    return {"schema": "pulseloop.ledger/1", "kind": "snapshot", "at": X.iso_exact(at), "subscription": "cc",
            "source": "usage_probe", "windows": [w]}


def test_h08a_snapshot_age_exactly_probe_every_is_fresh_one_microsecond_more_is_stale():
    """H-08a：快照年龄恰好等于 probe.every 算新鲜（仍按快照跳过），多 1 微秒算过期（忽略快照，能选中）。
    snapshot_fresh 与 select 两处都守：把任一处的过期比较从 > 改成 >=（或 <= 改成 <）都会让本测试变红。"""
    from datetime import datetime, timedelta, timezone
    from pulseloop.kernel import executors as X
    at = datetime(2026, 10, 19, 12, 0, 0, 250000, tzinfo=timezone.utc)
    cfg = _probe_cfg()
    state = X.fold([_snapshot(at, resets_at=at + timedelta(hours=4))])
    snap = state.get("cc").snapshot
    edge, after = at + timedelta(minutes=30), at + timedelta(minutes=30, microseconds=1)
    assert X.snapshot_fresh(cfg["subscriptions"]["cc"], snap, edge) is True
    assert X.snapshot_fresh(cfg["subscriptions"]["cc"], snap, after) is False
    assert X.select([CC], cfg, state, edge, NEED)["chosen"] is None
    assert X.select([CC], cfg, state, after, NEED)["chosen"] == CC


# ---------------------------------------------------------------- B-09：额度比较的十进制上下文

def _zen(limit):
    return {"schema": "pulseloop.executors/1",
            "subscriptions": {"zen": {"backend": "opencode", "models": ["opencode/*"], "limits": [limit]}}}


ZEN = {"backend": "opencode", "model": "opencode/m"}


def _charge(at, n=1, sub="zen", **usage):
    from pulseloop.kernel import executors as X
    return {"schema": "pulseloop.ledger/1", "kind": "charge", "at": X.iso_exact(at), "subscription": sub,
            "executor": dict(ZEN), "usage": usage, "calls": 1, "run_id": "r", "node": "n",
            "branch": "main", "round": 1, "attempt": 1, "charge_id": "sha256:" + f"{n:x}" * 64}


def test_b09_huge_integer_quota_one_below_limit_is_selectable():
    """B-09：额度 10^29、已用 10^29−1 时可选（修前默认 28 位精度把和舍入成 1E+29，误判用完）。"""
    from datetime import datetime, timezone
    from pulseloop.kernel import executors as X, ledger as L
    now = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
    cfg = _zen({"unit": "tokens", "window": "1h", "max": 10 ** 29})
    row = _charge(now, tokens=10 ** 29 - 1)
    assert X.check_config(cfg) == [] and L.check_entry(row) == []
    assert X.select([ZEN], cfg, X.fold([row]), now, NEED)["chosen"] == ZEN
    full = _charge(now, tokens=10 ** 29)
    assert X.select([ZEN], cfg, X.fold([full]), now, NEED)["chosen"] is None
    used, _, _ = X.usage_in_window(X.fold([row]).get("zen"), "tokens", 3600, now)
    assert used == 10 ** 29 - 1


def test_b09_caller_decimal_precision_does_not_change_the_choice():
    """B-09：用量 9.99、额度 10，调用方把 Decimal 精度改成 2 时仍可选；显示与用默认精度时逐字相同。"""
    from datetime import datetime, timezone
    from pulseloop.kernel import executors as X
    now = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
    cfg = _zen({"unit": "credits", "window": "1h", "max": 10})
    state = X.fold([_charge(now, credits=9.99)])
    blocked = X.fold([_charge(now, credits=10.004)])
    base = X.select([ZEN], cfg, blocked, now, NEED)
    for prec in (28, 2, 1):
        with decimal.localcontext() as ctx:
            ctx.prec = prec
            assert X.select([ZEN], cfg, state, now, NEED)["chosen"] == ZEN, prec
            assert X.select([ZEN], cfg, blocked, now, NEED) == base, prec
    assert base["skipped"][0]["detail"] == "zen 1 小时窗口已用 10.004 / 10 credits"


# ---------------------------------------------------------------- B-12：最早恢复时间 = 最早可重新选择（裁定 5）

def test_b12_earliest_recovery_is_snapshot_expiry_and_window_reset_is_reported_separately():
    """B-12：12:00 的快照保鲜 30 分钟、窗口 16:00 重置——earliest_recovery 是 12:30:01，
    window_resets_at 另给 16:00；12:30 之后重新选择能选中。"""
    from datetime import datetime, timedelta, timezone
    from pulseloop.kernel import executors as X
    noon = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
    state = X.fold([_snapshot(noon, resets_at=noon.replace(hour=16))])
    cfg = _probe_cfg()
    out = X.select([CC], cfg, state, noon + timedelta(minutes=10), NEED)
    assert out["chosen"] is None
    assert out["earliest_recovery"] == "2026-10-19T12:30:01Z"
    assert out["window_resets_at"] == "2026-10-19T16:00:00Z"
    assert X.select([CC], cfg, state, X.parse_time(out["earliest_recovery"]), NEED)["chosen"] == CC
    assert X.select([CC], cfg, state, noon + timedelta(minutes=30), NEED)["chosen"] is None      # 等号仍新鲜（H-08a）
    assert X.select([CC], cfg, state, noon + timedelta(minutes=30, microseconds=1), NEED)["chosen"] == CC


def test_b12_cooldown_or_window_slide_still_bound_recovery_and_no_reset_key_without_snapshot():
    """B-12：冷却早于快照过期时取冷却；没有探测快照的暂停不带 window_resets_at（返回形状对旧调用方不变）。"""
    from datetime import datetime, timedelta, timezone
    from pulseloop.kernel import executors as X
    noon = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
    cfg = _probe_cfg(every="2h")
    cfg["subscriptions"]["cc"]["cooldown"] = "20m"
    state = X.fold([_snapshot(noon, resets_at=None)])               # 没给 resets_at：按 at + cooldown 估
    out = X.select([CC], cfg, state, noon + timedelta(minutes=5), NEED)
    assert out["earliest_recovery"] == "2026-10-19T12:20:00Z" and "window_resets_at" not in out
    ex = {"schema": "pulseloop.ledger/1", "kind": "exhausted", "at": X.iso_exact(noon), "subscription": "cc",
          "executor": dict(CC), "message_digest": D0}
    out = X.select([CC], _probe_cfg(), X.fold([ex]), noon, NEED)
    assert set(out) == {"chosen", "subscription", "skipped", "earliest_recovery", "warnings"}
    assert out["earliest_recovery"] == "2026-10-19T13:00:00Z"


# ---------------------------------------------------------------- B-13：charge_id 全局唯一（裁定 6）

def test_b13_same_charge_id_under_two_subscriptions_counts_once_with_conflict_warning():
    """B-13：同一 charge_id 只改了额度源的两条记录——折叠只计先出现的那条（修前两个额度源各计 1 笔），
    带一条冲突诊断；ledger.contains/missing 的"已记"结论与折叠一致。"""
    from datetime import datetime, timezone
    from pulseloop.kernel import executors as X, ledger as L
    now = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
    row, other = _charge(now, tokens=5), _charge(now, sub="second", tokens=5)
    assert L.check_entry(row) == [] and L.check_entry(other) == []
    st = X.fold([row, other])
    assert len(st.get("zen").charges) == 1 and st.get("second").charges == ()
    assert st.conflicts == ((row["charge_id"], "zen", "second"),)
    flipped = X.fold([other, row])                       # 先出现的那条所在的额度源计入
    assert len(flipped.get("second").charges) == 1 and flipped.get("zen").charges == ()
    assert L.contains([row], other) is True and L.missing([row], [other]) == []   # 补账侧：已记
    cfg = {"schema": "pulseloop.executors/1",
           "subscriptions": {"zen": {"backend": "opencode", "models": ["opencode/m"]},
                             "second": {"backend": "opencode", "models": ["opencode/n"]}}}
    sel = X.select([ZEN], cfg, st, now, NEED)
    assert sel["chosen"] == ZEN
    assert sel["warnings"] == [X.conflict_warning(st.conflicts[0])]
    assert "同时记在额度源 zen 与 second 下" in sel["warnings"][0] and "没有计入" in sel["warnings"][0]


def test_b13_same_source_same_id_still_counts_once_without_conflict():
    """B-13：同源同 id 只计一次（内容不一致取 sort_key 大的、与顺序无关）的既有行为不变，也不报冲突。"""
    from datetime import datetime, timedelta, timezone
    from pulseloop.kernel import executors as X
    now = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
    a, b = _charge(now, tokens=5), _charge(now + timedelta(seconds=1), tokens=7)
    for entries in ([a, b], [b, a], [a, a, b]):
        st = X.fold(entries)
        assert [c.tokens for c in st.get("zen").charges] == [7] and st.conflicts == ()
    distinct = X.fold([a, _charge(now, n=2, tokens=5)])
    assert len(distinct.get("zen").charges) == 2


# ---------------------------------------------------------------- A-13：Decision.by 的说明

def test_a13_decision_by_comment_lists_the_current_closed_set():
    """A-13：Decision.by 的行内说明列现行闭集 builtin/program/judge，不再列已删的 human。"""
    import inspect
    from pulseloop.kernel import types
    line = next(l for l in inspect.getsource(D.Decision).splitlines() if l.strip().startswith("by: str"))
    listed = line.split("#", 1)[1].split("（")[0].split("|")
    assert {x.strip() for x in listed} == {e.value for e in types.DecisionBy} == {"builtin", "program", "judge"}


# ---------------------------------------------------------------- B-15：两处现行文字

def test_b15_scheduler_docstring_writers_match_writers_and_agents_text_is_current():
    """B-15：_admit 文档串里的写者只列 WRITERS（agent、program，不再有 loop）；kernel/AGENTS 不再说"同跑多层会撞 conftest"。"""
    import re
    from pathlib import Path
    from pulseloop.kernel import scheduler as S
    listed = re.search(r"写树（([a-z/]+)", S._admit.__doc__).group(1).split("/")
    assert tuple(listed) == S.WRITERS == ("agent", "program")
    agents = (Path(__file__).resolve().parents[2] / "src/pulseloop/kernel/AGENTS.md").read_text(encoding="utf-8")
    assert "撞 conftest" not in agents and "整棵 tests 可一次收集" in agents

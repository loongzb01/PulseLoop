"""第七轮 G 线的修复与增量路径回归。"""
import builtins
from dataclasses import fields
from datetime import datetime, timedelta, timezone
import json
from types import MappingProxyType

import pytest

from pulseloop.kernel import driver, events as E, executors, graph, ledger, scheduler, state, store, types
from tests.kernel.kernel_helpers import D0, FAIL, OID, Sim, fixture_events, result
from tests.kernel.test_kernel_rules6 import CC, MODEL, NEED, _loop, _probe_cfg, _snapshot, _spend

pytestmark = pytest.mark.fast_contract


def test_a01_finished_failure_cannot_be_accepted():
    """[A-01] 普通节点重试耗尽、调度器明确失败时，接纳约束在 reducer 也成立。"""
    sim = Sim(_loop({"p": {**MODEL, "retry": {"from": "p", "max": 1}}})).start()
    sim.run_node("p", 1, FAIL)
    assert scheduler.plan(sim.loop, sim.s).retry
    sim.step({})
    sim.run_node("p", 2, FAIL)
    settled = scheduler.plan(sim.loop, sim.s)
    assert settled.round_outcome == "failure" and not settled.ready and settled.ended_by is None
    with pytest.raises(state.ReduceError, match="已判失败"):
        sim.finish_round("success", accepted=True)
    sim.finish_round("failure", accepted=False)
    assert sim.s.rounds[-1]["accepted"] is False


def test_a02_holder_history_isolated_recursively(tmp_path):
    """[A-02] 模拟回调修改读到的事件，后续持锁读取与磁盘、State 都一致。"""
    loop = _loop({"p": MODEL})
    sim = Sim(loop).start(vars={"nested": [{"value": "original"}]})
    with store.Store.create(tmp_path, loop, sim.c["run_id"]) as holder:
        for event in sim.events:
            holder.append(event)
        def callback(event):
            event["payload"]["vars"]["nested"][0]["value"] = "callback edit"
            event["extra"] = True
        callback(holder.read_events()[0])
        assert holder.read_events() == store.read_events_strict(holder.events_path) == sim.events
        assert holder.state.run["vars"]["nested"][0]["value"] == "original"
        root = holder.dir
    with store.Store.open(root) as holder:
        callback(holder.read_events()[0])
        assert holder.read_events() == sim.events


def test_a03_budget_uses_exact_amount_while_projection_is_json_number():
    """[A-03] JSON float 仍舍入为 0.3，但低于阈值时迭代继续。"""
    loop = _loop({"p": MODEL}, iteration={"max_rounds": 3},
                 boundary={"budget": {"cost": 0.3, "currency": "USD"}})
    spent = _spend(loop, [0.1, 0.19999999999999998])
    assert E.canonical_json(state.run_totals(spent)["costs"]) == b'{"USD":0.3}'
    assert driver.decide(loop, spent, spent.rounds[-1]).action == "continue"


def test_a03_rejects_unrepresentable_sum_before_updating_state():
    """[A-03] 两笔有限费用不得把 State 或 JSON totals 污染成 Infinity。"""
    loop = _loop({"p": MODEL})
    with pytest.raises(state.ReduceError, match="USD 费用总额"):
        state.sum_usage([{"cost": 1e308}, {"cost": 1e308}])
    with pytest.raises(state.ReduceError, match="USD 费用总额"):
        _spend(loop, [1e308, 1e308])


def _ledger_row(kind, value):
    base = {"schema": ledger.SCHEMA, "kind": kind, "subscription": "cc", "at": "2026-10-09T10:00:00Z"}
    who = {"backend": CC["backend"], "model": CC["model"]}
    match kind:
        case "charge":
            return {**base, "executor": who, "calls": 1.0, "usage": {"tokens": value}}
        case "exhausted":
            return {**base, "executor": who, "message_digest": D0, "retry_after_seconds": value}
        case "snapshot":
            return {**base, "source": "usage_probe", "windows": [{"window": "5h", "used_pct": 75}],
                    "requests_this_period": value}


@pytest.mark.parametrize(("kind", "amount"), [("charge", 105000), ("exhausted", 6600), ("snapshot", 56)])
def test_a04_fold_accepts_integer_json_spellings(kind, amount):
    """[A-04] 经过 schema 与字节解析的数学整数，到调度边界无损变成 int。"""
    sample = _ledger_row(kind, float(amount))
    parsed = ledger.parse(ledger.line_of(sample))
    assert parsed.problems == []
    [entry] = parsed.entries
    if kind == "charge":
        assert type(entry["calls"]) is type(entry["usage"]["tokens"]) is int
    elif kind == "exhausted":
        assert type(entry["retry_after_seconds"]) is int
    else:
        assert type(entry["requests_this_period"]) is int
    sub = executors.fold([sample]).get("cc")  # 不经字节解析的调用也遵守同样约定
    if kind == "charge":
        actual = sub.charges[0].tokens
        assert type(sub.charges[0].calls) is int
    elif kind == "exhausted":
        actual = sub.exhausted[0].retry_after_seconds
    else:
        actual = sub.snapshot.requests_this_period
    assert type(actual) is int and actual == amount
    for invalid in (True, 1.5, float("inf"), float("nan")):
        bad = _ledger_row(kind, invalid)
        assert ledger.check_entry(bad)
        with pytest.raises(executors.ExecutorsError, match="必须是整数"):
            executors.fold([bad])


def test_a05_e01_seen_shares_old_history_and_preserves_projection_order():
    """[A-05/E-01] 跨桶的历史保留、重复短路与 JSON 投影顺序。"""
    sim = Sim(_loop({"p": MODEL})).start()
    c = {**sim.c, "round": 1, "node": "p", "attempt": 1}
    sim.add(E.node_started(**c, input_digest=D0))
    for i in range(120):
        sim.add(E.node_progress(**c, lines=i))
    prefix = sim.s
    ids = [ev["id"] for ev in sim.events]
    sim.add(E.node_progress(**c, lines=120))
    assert sim.s.seen.tail.previous is prefix.seen.tail
    assert any(part is sim.s.seen.tree.children[bucket]
               for bucket, part in prefix.seen.tree.children.items())
    assert list(state.to_plain(prefix)["seen"]) == ids
    assert list(state.to_plain(sim.s)["seen"]) == ids + [sim.events[-1]["id"]]
    assert state.reduce(sim.s, sim.events[0], loop=sim.loop) is sim.s
    with pytest.raises(TypeError):
        prefix.seen[ids[0]] = 0


def test_a06_round_lookup_survives_interleaved_branches_and_old_snapshots():
    """[A-06] 同轮号分支独立、有活动轮索引，轮记录就地替换仍保留声明顺序。"""
    sim = Sim(_loop({"p": MODEL})).start()
    other = {**sim.c, "branch": "other", "round": 1}
    sim.add(E.branch_created(**other, from_branch="main", from_round=1, commit=OID["a"]))
    sim.add(E.round_started(**other, base_commit=OID["a"], base_tree=OID["b"]))
    old = sim.s
    sim.finish_round("failure", accepted=False)
    sim.add(E.round_candidate(**other, tree=OID["c"], changed_files=["updated"]))
    assert old.round_record(1, "main")["finished"] is False
    assert old.round_record(1, "other")["candidate_tree"] is None
    assert sim.s.round_record(1, "main")["finished"] is True
    assert scheduler.active_round(sim.s, "main") is None
    assert scheduler.active_round(sim.s, "other")["candidate_tree"] == OID["c"]
    assert [r["branch"] for r in state.to_plain(sim.s)["rounds"]] == ["main", "other"]


def test_a07_usage_updates_original_attempt_position_and_keeps_prior_states():
    """[A-07] 交错累计上报可覆盖、换币种、增字段；顺序与顺扫账本一致。"""
    sim = Sim(_loop({name: MODEL for name in ("a", "b", "c")})).start()
    expected = {}
    for name in sim.loop["nodes"]:
        expected[name] = {}
        sim.add(E.node_started(**sim.c, round=1, node=name, attempt=1, input_digest=D0))

    def progress(name, **usage):
        sim.add(E.node_progress(**sim.c, round=1, node=name, attempt=1, usage=usage))
        expected[name].update(usage)
        total = state.sum_usage(expected.values())
        assert sim.s.usage == total
        assert list(sim.s.usage_by_branch["main"]) == list(total)
        assert list(sim.s.usage) == [k for k in (*state.USAGE_KEYS, "costs") if k in total]
        assert list(sim.s.usage["costs"]) == list(total["costs"])
        assert sim.s.node(name)["usage"] == state.sum_usage([expected[name]])

    progress("a", cost=0.1, seconds=0.1)
    progress("b", cost=1.0, currency="EUR", input_tokens=2)
    progress("c", cost=0.19999999999999998, seconds=0.2)
    old = sim.s
    progress("a", output_tokens=4, cost=3, currency="EUR", seconds=0.2)
    progress("b", seconds=0.1)
    progress("c", cost=2, currency="EUR")
    assert list(old.usage["costs"]) == ["USD", "EUR"]
    assert old.node("a")["usage"]["seconds"] == 0.1


def test_a08_b08_e03_incremental_io_and_same_size_middle_rewrite(tmp_path, monkeypatch):
    """[G2-4] 每次分块核对旧前缀，半行续写只校验完成的新行，中段改写触发严格全读。"""
    path = tmp_path / "events.jsonl"
    seeds = fixture_events()
    sample = {**seeds[0], "because": "x" * 340}
    lines = [E.canonical_json({**sample, "seq": i}) + b"\n" for i in range(1, 41)]
    before = b"".join(lines)
    path.write_bytes(before)
    reader = store.EventReader(path)
    assert reader.read()[1]
    amounts = []
    validated = []
    original_check = store._check_event

    def check(event, where):
        validated.append(event["seq"])
        original_check(event, where)

    monkeypatch.setattr(store, "_check_event", check)

    class ObservedFile:
        def __init__(self, file):
            self.file = file

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.file.close()

        def __getattr__(self, key):
            return getattr(self.file, key)

        def read(self, n=-1):
            data = self.file.read(n)
            amounts.append(len(data))
            return data

    monkeypatch.setattr(store, "open", lambda *a, **kw: ObservedFile(builtins.open(*a, **kw)), raising=False)
    assert reader.read() == ([], False)
    assert sum(amounts) == len(before) and not validated
    addition = E.canonical_json({**sample, "seq": 41}) + b"\n"
    with path.open("ab") as f:
        f.write(addition[:100])
    amounts.clear()
    assert reader.read() == ([], False) and reader.torn_tail == addition[:100]
    assert sum(amounts) == len(before) + 100 and not validated
    with path.open("ab") as f:
        f.write(addition[100:])
    amounts.clear()
    new, reset = reader.read()
    assert not reset and new == [json.loads(addition)] and reader.torn_tail is None
    assert sum(amounts) == len(before) + len(addition) and validated == [41]
    validated.clear()
    changed = lines[20].replace(b"xxx", b"yyy", 1)
    with path.open("r+b") as f:
        f.seek(sum(map(len, lines[:20])))
        f.write(changed)
    new, reset = reader.read()
    assert reset and new[20] == json.loads(changed)
    assert validated == list(range(1, 42))
    assert new == store.read_events_strict(path)


def test_a09_c06_wave_order_and_cycle_diagnostics():
    """[A-09/C-06] 相同波内按声明顺序；线性图可达性与 SCC 的错误定位保留。"""
    loop = _loop({n: MODEL for n in ("join", "right", "left", "root")}, [
        {"from": "root", "to": "left"}, {"from": "root", "to": "right"},
        {"from": "left", "to": "join"}, {"from": "right", "to": "join"},
    ])
    assert graph.topological_waves(loop) == [["root"], ["right", "left"], ["join"]]
    assert graph.ancestors(loop, "join") == {"root", "right", "left"}
    sim = Sim(loop).start()
    sim.run_node("root", 1, {"root": True})
    assert [r.node for r in scheduler.plan(loop, sim.s).ready] == ["right", "left"]
    cyclic = {**loop, "edges": [*loop["edges"], {"from": "join", "to": "right"}]}
    assert [(e["at"], e["message"]) for e in graph.check(cyclic) if e["code"] == "CYCLE"] == [
        ("/edges/3", "join、right 互相可达，普通边成环")
    ]
    with pytest.raises(ValueError, match="join、right"):
        graph.topological_waves(cyclic)

    class ObservedEdges(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    edges = ObservedEdges(loop["edges"])
    assert scheduler.plan({**loop, "edges": edges}, sim.s).ready
    assert edges.scans == 1


def test_a10_b12_legacy_rows_match_once_in_input_order():
    """[A-10/B-12] 对象键序忽略，浮点整数等价，布尔值与数字严格区分。"""
    old = {"kind": "snapshot", "data": [{"used": 1, "flag": False}]}
    equal = {"data": [{"flag": False, "used": 1.0}], "kind": "snapshot"}
    boolean = {"kind": "snapshot", "data": [{"used": True, "flag": False}]}
    absent = {"kind": "snapshot", "data": []}
    charge = {"kind": "charge", "charge_id": D0}
    assert list(map(E.canonical_json, ledger.missing([old, charge], [equal, boolean, equal, absent, charge]))) == [
        E.canonical_json(e) for e in (boolean, equal, absent)
    ]
    assert not ledger.contains([old], boolean)
    assert ledger.missing([], [charge, dict(charge, subscription="other")]) == [charge]


def test_a12_local_pointer_empty_segments_and_rfc_escapes():
    """[A-12] root、空段与转义路径可读；空键下未声明的字段必须报错。"""
    closed = {"type": "object", "properties": {"count": {"type": "integer"}}, "additionalProperties": False}
    schema = {"type": "object", "$defs": {"": {"a/b~c": closed}},
              "properties": {"data": {"$ref": "#/$defs//a~1b~0c"}}}
    source = {"kind": "program", "params": {"argv": ["true"], "output_schema": schema}, "timeout_seconds": 1}
    def build(field):
        return _loop({"src": source, "next": {"kind": "agent", "params": {"task": "{{inputs.src.data." + field + "}}"}}},
                     [{"from": "src", "to": "next"}])
    assert not graph.check(build("count"))
    assert [e["code"] for e in graph.check(build("typo"))] == ["BAD_FIELD"]
    assert graph._deref({"": closed}, {"$ref": "#/"}) == closed
    assert graph._deref(closed, {"$ref": "#"}) is closed


@pytest.mark.parametrize("kind", [[], {}, True, None])
def test_a13_reduce_rejects_invalid_type_after_identity_and_terminal_checks(kind):
    """[A-13] 错型 type 走 ReduceError；同 ID 幂等与终态优先级保持。"""
    sim = Sim(_loop({"p": MODEL})).start()
    invalid = {**sim.events[-1], "id": D0, "seq": sim.s.last_seq + 1, "type": kind}
    with pytest.raises(state.ReduceError, match="type 必须是字符串"):
        state.reduce(sim.s, invalid, loop=sim.loop)
    duplicate = dict(invalid, id=sim.events[-1]["id"])
    assert state.reduce(sim.s, duplicate, loop=sim.loop) is sim.s
    sim.finish_round("failure", accepted=False)
    sim.add(E.run_finished(**sim.c, round=1, status="failure", stop_reason="rounds",
                           totals={"rounds": 1, "usage": {}}))
    with pytest.raises(state.TerminalError):
        state.reduce(sim.s, invalid, loop=sim.loop)


@pytest.mark.parametrize("micros", [0, 123456])
def test_a15_reported_instant_can_be_reselected_without_moving_fresh_edge(micros):
    """[A-15] 等号仍被快照挡住，返回第一个可重选的整秒。"""
    at = datetime(2026, 10, 19, 12, tzinfo=timezone.utc, microsecond=micros)
    view = executors.fold([_snapshot(at, resets_at=at + timedelta(hours=4))])
    cfg = _probe_cfg()
    boundary = at + timedelta(minutes=30)
    blocked = executors.select([CC], cfg, view, boundary, NEED)
    assert blocked["chosen"] is None and blocked["earliest_recovery"] == "2026-10-19T12:30:01Z"
    assert executors.select([CC], cfg, view, executors.parse_time(blocked["earliest_recovery"]), NEED)["chosen"] == CC


def test_e05_crawled_schema_registry_keeps_dynamic_metaschema(monkeypatch):
    """[G2-7] 普通事件校验不建预索引，元模式校验惰性建立并复用。"""
    monkeypatch.setattr(types, "_VALIDATORS", {})
    types._meta_registry.cache_clear()
    assert not types.validate("event", fixture_events()[0])
    assert types._meta_registry.cache_info().currsize == 0
    node = {"schema": "pulseloop.node/2", "node_id": "example", "command": ["true"],
            "input": "json", "output": "json", "timeout_seconds": 1,
            "output_schema": {"properties": {"nested": {"required": False}}}}
    errors = types.validate("node", node)
    assert any(list(e.path) == ["output_schema", "properties", "nested", "required"]
               and e.message == "False is not of type 'array'" for e in errors)

    assert types._meta_registry.cache_info().misses == 1
    assert types.validator("loop")._registry is types.validator("node")._registry
    assert types._meta_registry.cache_info().misses == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_g2_snapshot_ties_use_the_same_order_with_or_without_parsing(reverse):
    """[G2-1] fold、parse 后 fold 和 compact 使用同一份快照顺序。"""
    now = datetime(2026, 10, 19, 12, tzinfo=timezone.utc)
    busy = {**_snapshot(now, used=98), "requests_this_period": 1}
    idle = {**_snapshot(now, used=12), "requests_this_period": 1.0}
    raw = [idle, busy] if reverse else [busy, idle]
    parsed = ledger.parse(b"".join(ledger.line_of(row) for row in raw))
    assert not parsed.problems
    assert executors.compact(raw, now, 3600) == executors.compact(parsed.entries, now, 3600) == [busy]
    for entries in (raw, parsed.entries, executors.compact(raw, now, 3600)):
        view = executors.fold(entries)
        assert view.get("cc").snapshot.windows[0].used_pct == 98
        assert executors.select([CC], _probe_cfg(), view, now, NEED)["chosen"] is None


def test_g2_terminal_budget_uses_final_totals_and_keeps_live_state():
    """[G2-2] 终态覆盖对展示和预算同时生效。"""
    loop = _loop({"p": MODEL}, boundary={"budget": {"cost": 1, "currency": "USD"}})
    sim = Sim(loop).start()
    c = {**sim.c, "round": 1}
    sim.add(E.node_started(**c, node="p", attempt=1, input_digest=D0))
    sim.add(E.node_finished(**c, result=result("p", "model", usage={"cost": 0.05, "currency": "USD"})))
    sim.finish_round()
    running = sim.s
    sim.add(E.run_finished(**c, status="success", stop_reason="rounds",
                           totals={"rounds": 1, "usage": {"cost": 2, "currency": "USD"}}))
    assert sim.s.usage["costs"] == state.run_totals(sim.s)["costs"] == {"USD": 2}
    assert driver.budget_exceeded(loop, sim.s) == "cost"
    assert running.usage["costs"] == {"USD": 0.05}
    assert driver.budget_exceeded(loop, running) is None


def test_g2_fold_from_plain_seen_mapping():
    """[G2-5] 公开 Mapping 输入能继续折叠、保留键序和幂等。"""
    loop = _loop({"p": MODEL})
    sim = Sim(loop).start()
    original = state.State(seen=MappingProxyType({"prior": 0}))
    after = state.fold(sim.events, original, loop=loop)
    assert list(after.seen) == ["prior", *(e["id"] for e in sim.events)]
    assert dict(original.seen) == {"prior": 0}
    assert state.reduce(after, sim.events[0], loop=loop) is after


def test_g2_legacy_rows_in_a_dense_bucket_still_use_multiset_semantics():
    """[G2-6] 同一时刻的大桶也保持布尔类型与逐条抵消。"""
    common = {"kind": "snapshot", "at": "2026-10-19T12:00:00Z", "subscription": "cc"}
    number, boolean = dict(common, data=[1]), dict(common, data=[True])
    entries = [dict(common, data=[i + 2]) for i in range(12)]
    pending = [boolean, dict(common, data=[1.0]), number, dict(common, data=[99])]
    assert list(map(E.canonical_json, ledger.missing(entries + [number], pending))) == [
        E.canonical_json(e) for e in (boolean, number, pending[-1])
    ]


@pytest.mark.parametrize("field", ["ledger", "usage_by_branch"])
def test_g3_fold_usage_from_an_explicit_empty_mapping(field):
    """[G3-2] 公开账本和按支线投影接受普通 Mapping。"""
    loop = _loop({"p": MODEL})
    sim = Sim(loop).start()
    ctx = {**sim.c, "round": 1, "node": "p", "attempt": 1}
    sim.add(E.node_started(**ctx, input_digest=D0))
    sim.add(E.node_progress(**ctx, usage={"cost": 0.2, "currency": "USD"}))
    sim.add(E.node_progress(**ctx, usage={"input_tokens": 3}))
    empty = state.State(**{field: MappingProxyType({})})
    folded = state.fold(sim.events, empty, loop=loop)
    assert state.to_plain(folded) == state.to_plain(sim.s)
    assert not getattr(empty, field)


@pytest.mark.parametrize("plain", [False, True], ids=["indexed-ledger", "plain-ledger"])
def test_g3_rebuilt_state_keeps_previous_usage_and_budget_on_partial_report(plain):
    """[G3-2] 相同的公开状态续报 token，仍保留此前费用及旧状态。"""
    loop = _loop({"p": MODEL}, boundary={"budget": {"cost": 0.2, "currency": "USD"}})
    sim = Sim(loop).start()
    ctx = {**sim.c, "round": 1, "node": "p", "attempt": 1}
    sim.add(E.node_started(**ctx, input_digest=D0))
    sim.add(E.node_progress(**ctx, usage={"cost": 0.2, "currency": "USD"}))
    old = sim.s
    projection = state.to_plain(old)
    public = {f.name: getattr(old, f.name) for f in fields(old) if not f.name.startswith("_")}
    if plain:
        public["rounds"] = tuple(old.rounds)
        public["ledger"] = projection["ledger"]
        public["usage_by_branch"] = projection["usage_by_branch"]
    restored = state.State(**public)
    assert state.to_plain(restored) == projection

    follow = E.node_progress(**ctx, usage={"input_tokens": 3})
    follow["seq"] = old.last_seq + 1
    original = state.reduce(old, follow, loop=loop)
    rebuilt = state.reduce(restored, follow, loop=loop)
    for current in (original, rebuilt):
        want = {"input_tokens": 3, "costs": {"USD": 0.2}}
        assert current.node("p")["usage"] == current.usage_by_branch["main"] == current.usage == want
        assert state.run_totals(current)["costs"] == {"USD": 0.2}
        assert driver.budget_exceeded(loop, current) == "cost"
    assert state.to_plain(original) == state.to_plain(rebuilt)
    assert state.to_plain(old) == state.to_plain(restored) == projection

"""执行者额度记账的四个审计问题（2026-10-29 executor-accounting，审计基线 0827461）在真实 run/resume 调用链上的回归。

F1 毫秒完成的调用，同一秒里的下一次选择必须算上它（charge.at 原样保留精度）。
F2 补写按消费身份 charge_id 去重：同一尝试补写多少次只算一次，不同尝试用量与时刻完全相同也各算一次。
F3 probe: {} 与显式缺省值等价（运行时选择、status 的过期判断同一口径），缺键才是不探测。
F4 账本写失败后正常暂停/换运行器：结果事件带 charge_id，resume 按日志补记，重复 resume 不重复收费。

全部用假后端（tests/runtime/fake_opencode.py）、tmp_path 里的配置与账本、固定时钟；IO 故障由 Faults 按条注入，
注入点是 ledger_io.append：'before' 写入前报错（什么都没写），'after' 写完才报错（fsync 失败那种，其实已落盘）。"""
import asyncio
import copy
import json

import pytest

from tests.services.services_helpers import read_events
from tests.services.test_executor_run import A, B, CONFIG, NOW, clock, entries, go, pool_env, pool_loop  # noqa: F401
from pulseloop.kernel import events as E
from pulseloop.kernel import executors as X
from pulseloop.kernel.ledger import LedgerError
from pulseloop.runtime import ledger_io
from pulseloop.services import executor_run as ER
from pulseloop.services.executors import status
from pulseloop.services.resume import resume
from pulseloop.services.run import Runner

pytestmark = pytest.mark.integration

APPROVE = {"action": "approve", "by": "test"}


class Faults:
    """ledger_io.append 的可解释故障注入。schedule 按顺序给 kinds 里的条目用：'before' 写入前报 EIO（文件不动），
    'after' 写完并落盘后才报错（模拟 fsync 报错），None 正常写；用完之后一律正常。down=True 时这些条目全部写入前失败
    （磁盘一直坏着），直到测试把它改回 False。log 记下每次追加 (kind, charge_id, 注入方式)。"""

    def __init__(self, monkeypatch, *schedule, kinds=("charge",)):
        self.real = ledger_io.append
        self.schedule, self.kinds, self.down, self.log = list(schedule), kinds, False, []
        monkeypatch.setattr(ledger_io, "append", self)

    async def __call__(self, path, entry, **kw):
        mode = None
        if entry["kind"] in self.kinds:
            mode = "before" if self.down else (self.schedule.pop(0) if self.schedule else None)
        self.log.append((entry["kind"], entry.get("charge_id"), mode))
        if mode == "before":
            raise LedgerError("注入：写入前 EIO，什么都没写")
        await self.real(path, entry, **kw)
        if mode == "after":
            raise LedgerError("注入：写完后 fsync 报错（其实已落盘）")


def charges(ledger):
    return [e for e in entries(ledger) if e["kind"] == "charge"]


def results(run_dir, node=None):
    return [e for e in read_events(run_dir) if e["type"] in ("node_finished", "node_failed")
            and (node is None or e["node"] == node)]


def limited(tmp_path, max_calls):
    cfg = copy.deepcopy(CONFIG)
    cfg["subscriptions"]["zen"]["limits"] = [{"window": "1h", "unit": "calls", "max": max_calls}]
    (tmp_path / "executors.json").write_text(json.dumps(cfg))


def chain(*, gate=False):
    """implement →（人工 gate approve →）second，两个 agent 都只有候选 A（额度源 zen）。"""
    loop = pool_loop("做事", [A])
    loop["nodes"]["second"] = copy.deepcopy(loop["nodes"]["implement"])
    del loop["nodes"]["tests"]
    if gate:
        loop["nodes"]["approve"] = {"kind": "gate", "params": {"mode": "human", "prompt": "继续？"}}
        loop["edges"] = [{"from": "implement", "to": "approve"}, {"from": "approve", "to": "second"}]
    else:
        loop["edges"] = [{"from": "implement", "to": "second"}]
    return loop


def ids_match_events(run_dir, ledger):
    """账本里每条有身份的 charge 都能在日志里找到同一 charge_id 的结果事件，且 at 就是那条事件的 ts。"""
    by_id = {e["payload"]["charge_id"]: e for e in results(run_dir) if e["payload"].get("charge_id")}
    for c in charges(ledger):
        ev = by_id[c["charge_id"]]
        assert (c["node"], c["attempt"], c["round"], c["branch"], c["at"]) == \
               (ev["node"], ev["attempt"], ev["round"], ev["branch"], ev["ts"])
    return by_id


# ---------------------------------------------------------------- F1

def test_f1_millisecond_charge_blocks_next_node_in_the_same_second(tmp_path, repo, write_loop, pool_env):
    limited(tmp_path, 1)
    out = go(tmp_path, write_loop, chain(), clk=lambda: "2026-10-18T12:00:00.100Z")
    assert out.status == "paused" and out.pause["no_executor"] is True
    picks = [e["node"] for e in read_events(out.run_dir) if e["type"] == "executor_selected"]
    assert picks == ["implement"]                                 # second 没被放行
    [c] = charges(pool_env)
    assert c["at"] == "2026-10-18T12:00:00.100Z" and c["node"] == "implement"
    assert "1 / 1 次调用" in out.pause["prompt"]


# ---------------------------------------------------------------- F2

def _retry_twice():
    """同一 agent 两次真实调用：summary=ok 触发一次业务重试，假后端两次报的用量逐字相同，固定时钟让 at 也相同。"""
    return pool_loop("做事", [A], retry={"from": "implement", "max": 1, "when": {"field": "summary", "equals": "ok"}})


@pytest.mark.parametrize("schedule", [(), ("before",), ("after",), ("before", "after")],
                         ids=["no-fault", "first-before", "first-after", "both"])
def test_f2_distinct_attempts_with_identical_usage_both_count(tmp_path, repo, write_loop, pool_env, monkeypatch, schedule):
    faults = Faults(monkeypatch, *schedule)
    out = go(tmp_path, write_loop, _retry_twice())
    done = results(out.run_dir, "implement")
    assert [e["attempt"] for e in done] == [1, 2]
    cs = charges(pool_env)
    assert sorted(c["attempt"] for c in cs) == [1, 2] and sum(c["calls"] for c in cs) == 2
    assert len({c["charge_id"] for c in cs}) == 2
    same = [{k: v for k, v in c.items() if k not in ("attempt", "charge_id")} for c in cs]
    assert same[0] == same[1]                                     # 除身份外逐字相同，仍然是两次调用
    ids_match_events(out.run_dir, pool_env)
    assert all(mode in (None, "before", "after") for _, _, mode in faults.log)


def test_same_attempt_replay_is_idempotent(tmp_path, repo, write_loop, pool_env):
    """同一尝试补写重放：settled 按日志复原出的条目与当时写的逐字相同，reconcile 多少次、resume 已定局的运行都不加行。"""
    out = go(tmp_path, write_loop, _retry_twice())
    before = pool_env.read_bytes()
    events = read_events(out.run_dir)
    canon = lambda rows: sorted(json.dumps(r, sort_keys=True) for r in rows)   # noqa: E731
    assert canon(ER.settled(events)) == canon(entries(pool_env))
    picker = ER.Picker(CONFIG, ledger=pool_env, clock=clock)
    for _ in range(3):
        asyncio.run(picker.reconcile(events))
    asyncio.run(resume(out.run_dir, clock=clock))
    asyncio.run(resume(out.run_dir, clock=clock))
    assert pool_env.read_bytes() == before
    # 账本被人为写进重复的一行（比如两个进程各补了一次）：fold 按身份仍只算一次
    with pool_env.open("a") as f:
        f.write(json.dumps(charges(pool_env)[0]) + "\n")
    used, _, _ = X.usage_in_window(X.fold(entries(pool_env)).get("zen"), "calls", 3600, X.parse_time(NOW))
    assert used == 2


@pytest.mark.parametrize("order", [("zen", "go"), ("go", "zen")], ids=["zen-first", "go-first"])
def test_r60_cross_subscription_charge_counts_once_and_warns(tmp_path, order):
    first, second = order
    candidates = {"zen": A, "go": B}
    config = copy.deepcopy(CONFIG)
    charge_id = "sha256:" + "a" * 64
    rows = []
    for sid in order:
        config["subscriptions"][sid]["limits"] = [{"window": "1h", "unit": "calls", "max": 1}]
        rows.append({"schema": "pulseloop.ledger/1", "kind": "charge", "at": NOW, "subscription": sid,
                     "executor": candidates[sid], "usage": {"tokens": 5}, "calls": 1, "run_id": "r1",
                     "node": "implement", "branch": "main", "round": 1, "attempt": 1, "charge_id": charge_id})
    config_path, ledger = tmp_path / "executors.json", tmp_path / "ledger.jsonl"
    config_path.write_text(json.dumps(config))
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))

    out = asyncio.run(status(config_path=config_path, ledger=ledger, now=X.parse_time(NOW)))
    assert out.status == "success", out
    limits = {sub["id"]: sub["limits"] for sub in out.data["subscriptions"]}
    assert (limits[first][0]["used"], limits[second][0]["used"]) == (1, 0)
    picker = ER.Picker(config, ledger=ledger, clock=clock, env={})
    selection = asyncio.run(picker.choose([A, B], read_only=False))
    assert (selection["chosen"], selection["subscription"]) == (candidates[second], second)
    assert selection["warnings"] == [X.conflict_warning((charge_id, first, second))]


# ---------------------------------------------------------------- F4

def test_f4_failure_until_pause_is_reconciled_on_resume_exactly_once(tmp_path, repo, write_loop, pool_env, monkeypatch):
    faults = Faults(monkeypatch)
    faults.down = True                         # 整个第一段都写不进：_account 与收尾 flush 都失败
    first = go(tmp_path, write_loop, chain(gate=True))
    assert first.status == "paused" and charges(pool_env) == []
    events = read_events(first.run_dir)
    [done] = results(first.run_dir, "implement")
    assert done["payload"]["charge_id"].startswith("sha256:")
    assert any(e["type"] == "node_progress" and "账本写入失败" in e["payload"].get("note", "") for e in events)
    faults.down = False                        # 磁盘好了；新运行器（resume）先按日志补记
    second = asyncio.run(resume(first.run_dir, APPROVE, clock=clock))
    assert second.status == "success"
    cs = charges(pool_env)
    assert sorted(c["node"] for c in cs) == ["implement", "second"]
    by_id = ids_match_events(first.run_dir, pool_env)
    assert by_id[done["payload"]["charge_id"]]["node"] == "implement"
    after = pool_env.read_bytes()
    asyncio.run(resume(first.run_dir, clock=clock))                   # 重复恢复：已定局，什么都不补
    asyncio.run(ER.Picker(CONFIG, ledger=pool_env, clock=clock).reconcile(read_events(first.run_dir)))
    assert pool_env.read_bytes() == after


def test_f4_transient_failure_is_flushed_before_the_runner_stops(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """只坏一次：暂停返回前运行器收尾再补写一次，不必等 resume，账本在暂停期间就是准的。"""
    Faults(monkeypatch, "before")
    first = go(tmp_path, write_loop, chain(gate=True))
    assert first.status == "paused"
    assert [c["node"] for c in charges(pool_env)] == ["implement"]
    ids_match_events(first.run_dir, pool_env)
    assert asyncio.run(resume(first.run_dir, APPROVE, clock=clock)).status == "success"
    assert sorted(c["node"] for c in charges(pool_env)) == ["implement", "second"]


def test_f4_written_despite_fsync_error_is_not_charged_twice(tmp_path, repo, write_loop, pool_env, monkeypatch):
    Faults(monkeypatch, "after")               # 第一条 charge 写进去了，append 却报错：内存里也留了一份待写
    first = go(tmp_path, write_loop, chain(gate=True))
    assert first.status == "paused" and [c["node"] for c in charges(pool_env)] == ["implement"]
    assert asyncio.run(resume(first.run_dir, APPROVE, clock=clock)).status == "success"
    assert sorted(c["node"] for c in charges(pool_env)) == ["implement", "second"]
    ids_match_events(first.run_dir, pool_env)


def _cancel_before_result(monkeypatch, node="implement"):
    """在 _account 记完账、结果事件落盘之前中断（CancelledError，同 Ctrl-C 的收尾路径：在跑的尝试记 interrupted）。"""
    emit, hit = Runner.emit, {"n": 0}

    async def cut(self, ev):
        if ev["type"] in ("node_finished", "node_failed") and ev["node"] == node and not hit["n"]:
            hit["n"] += 1
            raise asyncio.CancelledError()
        return await emit(self, ev)
    monkeypatch.setattr(Runner, "emit", cut)
    return hit


def test_interrupt_between_charge_and_result_event_neither_loses_nor_doubles(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """charge 已落盘、结果事件没落：这次调用真实发生过，账本那一条就是它；尝试按 interrupted 收尾、resume 以新尝试号重跑，
    新尝试是新身份。日志里中断收尾的结果不带 charge_id，reconcile 不会再补一条。"""
    hit = _cancel_before_result(monkeypatch)
    with pytest.raises(asyncio.CancelledError):
        go(tmp_path, write_loop, pool_loop("做事", [A]))
    assert hit["n"] == 1
    rd = tmp_path / "pl/runs/pool/r1"
    [cut] = results(rd, "implement")
    assert cut["payload"]["result"]["error"]["kind"] == "interrupted" and "charge_id" not in cut["payload"]
    [c1] = charges(pool_env)
    assert c1["attempt"] == 1
    assert asyncio.run(resume(rd, clock=clock)).status == "success"
    cs = charges(pool_env)
    assert sorted(c["attempt"] for c in cs) == [1, 2] and len({c["charge_id"] for c in cs}) == 2


def test_interrupt_after_failed_write_cannot_be_recovered_and_is_not_guessed(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """charge 写失败（只在内存）且结果事件没落就中断：用量只在丢掉的内存里，日志里没有完整结果与身份，恢复不了也不猜；
    这是已知限制（与中断尝试的部分用量同一类），resume 只记重跑那次。"""
    Faults(monkeypatch, "before")
    _cancel_before_result(monkeypatch)
    with pytest.raises(asyncio.CancelledError):
        go(tmp_path, write_loop, pool_loop("做事", [A]))
    rd = tmp_path / "pl/runs/pool/r1"
    assert charges(pool_env) == []
    assert asyncio.run(resume(rd, clock=clock)).status == "success"
    assert [c["attempt"] for c in charges(pool_env)] == [2]


def test_reconcile_restores_exhausted_too_and_survives_unreadable_ledger(tmp_path, monkeypatch):
    """额度用完的尝试：补记 charge 与 exhausted 两条。账本读不了时什么都不写，条目留内存照算；能读了再补，只补一次。"""
    head = E.run_started(run_id="r9", ts="2026-10-18T11:00:00.000Z", loop_name="pool", loop_digest="sha256:" + "0" * 64,
                         vars={}, workspace="/w/r9", baseline_commit="0" * 40, round=1, branch="main")
    cid = ER.charge_id(head, "main", 1, "implement", 1)
    result = {"schema": "pulseloop.result/2", "node": "implement", "kind": "agent", "attempt": 1, "status": "failed",
              "started_at": "2026-10-18T11:59:00Z", "finished_at": "2026-10-18T12:00:00.250Z",
              "input_digest": "sha256:" + "1" * 64, "artifacts": [], "usage": {"total_tokens": 40},
              "error": {"kind": "quota_exhausted", "message": "limit", "retry_after_seconds": 60}}
    c = dict(run_id="r9", round=1, branch="main")
    events = [head,
              E.executor_selected(**c, ts="2026-10-18T11:59:00Z", node="implement", attempt=1, executor=A,
                                  subscription="zen", skipped=[]),
              E.node_failed(**c, ts="2026-10-18T12:00:00.250Z", result=result, charge_id=cid)]
    expected = ER.settled(events)
    assert [e["kind"] for e in expected] == ["charge", "exhausted"]
    assert expected[0]["charge_id"] == cid and expected[0]["at"] == expected[1]["at"] == "2026-10-18T12:00:00.250Z"
    ledger = tmp_path / "quota" / "ledger.jsonl"
    picker = ER.Picker(CONFIG, ledger=ledger, clock=lambda: "2026-10-18T12:00:01Z")
    real_read = ledger_io.read_entries

    async def unreadable(path, **kw):
        raise LedgerError("注入：账本读不了")
    monkeypatch.setattr(ledger_io, "read_entries", unreadable)
    asyncio.run(picker.reconcile(events))
    assert not ledger.exists() and len(picker.unwritten) == 2
    sel = asyncio.run(picker.choose([A], read_only=False))
    assert sel["chosen"] is None and sel["skipped"][0]["reason"] == "cooling_down"   # 待写的 exhausted 照算
    assert any("账本补记 2 条没写进去" in w for w in sel["warnings"])
    monkeypatch.setattr(ledger_io, "read_entries", real_read)
    asyncio.run(picker.reconcile(events))
    asyncio.run(picker.reconcile(events))
    assert [e["kind"] for e in entries(ledger)] == ["charge", "exhausted"] and picker.unwritten == []


# ---------------------------------------------------------------- 兼容：旧账本、旧日志

def test_legacy_ledger_entries_are_counted_individually_and_never_rewritten(tmp_path, repo, write_loop, pool_env):
    old = {"schema": "pulseloop.ledger/1", "kind": "charge", "at": "2026-10-18T11:30:00Z", "subscription": "zen",
           "executor": A, "usage": {"tokens": 7}, "calls": 1, "run_id": "old", "node": "implement"}
    pool_env.parent.mkdir(parents=True, exist_ok=True)
    seeded = (json.dumps(old) + "\n") * 2                     # 两次旧调用，内容逐字相同、没有身份
    pool_env.write_text(seeded)
    limited(tmp_path, 3)
    out = go(tmp_path, write_loop, chain())
    assert out.status == "paused"                              # 2 条旧的各算一次 + implement = 3，second 被挡
    assert pool_env.read_text().startswith(seeded)              # 只追加，不迁移、不改写旧行
    assert [("charge_id" in c) for c in charges(pool_env)] == [False, False, True]


def test_legacy_result_events_without_charge_id_are_not_backfilled():
    """旧日志的结果事件没有 charge_id：当时已按旧口径记过（或已丢），补了会和旧条目重复，所以一律不补。"""
    c = dict(run_id="r1", round=1, branch="main")
    result = {"schema": "pulseloop.result/2", "node": "implement", "kind": "agent", "attempt": 1, "status": "ok",
              "started_at": NOW, "finished_at": NOW, "input_digest": "sha256:" + "1" * 64, "artifacts": [],
              "usage": {"total_tokens": 7}, "output": {}, "output_digest": "sha256:" + "2" * 64}
    events = [E.executor_selected(**c, ts=NOW, node="implement", attempt=1, executor=A, subscription="zen", skipped=[]),
              E.node_finished(**c, ts=NOW, result=result)]
    assert "charge_id" not in events[1]["payload"] and ER.settled(events) == []
    # 带 charge_id 却找不到选择记录的不猜
    assert ER.settled([E.node_finished(**c, ts=NOW, result=result, charge_id="sha256:" + "a" * 64)]) == []


# ---------------------------------------------------------------- F3

class FakeProbe:
    def __init__(self):
        self.calls = 0

    async def quota_status(self, env):
        self.calls += 1
        return {"ok": True, "windows": [{"window": "5h", "used_pct": 99, "resets_at": "2026-10-18T13:00:00Z"}]}


@pytest.mark.parametrize("probe,probes,status", [
    ({}, 1, "paused"),
    ({"every": "30m", "threshold_pct": 95}, 1, "paused"),
    (None, 0, "success"),
], ids=["empty", "explicit-defaults", "absent"])
def test_f3_empty_probe_runs_the_default_probe(tmp_path, repo, write_loop, pool_env, monkeypatch, probe, probes, status):
    cfg = copy.deepcopy(CONFIG)
    if probe is not None:
        cfg["subscriptions"]["zen"]["probe"] = probe
    (tmp_path / "executors.json").write_text(json.dumps(cfg))
    fake = FakeProbe()
    monkeypatch.setattr(ER, "load_backend", lambda _: fake)
    out = go(tmp_path, write_loop, pool_loop("做事", [A]))
    assert (fake.calls, out.status) == (probes, status)


@pytest.mark.parametrize("probe,stale", [({}, True), ({"every": "30m", "threshold_pct": 95}, True), (None, False)],
                         ids=["empty", "explicit-defaults", "absent"])
def test_f3_status_marks_stale_snapshot_the_same_way(tmp_path, probe, stale):
    cfg = copy.deepcopy(CONFIG)
    if probe is not None:
        cfg["subscriptions"]["zen"]["probe"] = probe
    path, ledger = tmp_path / "executors.json", tmp_path / "ledger.jsonl"
    path.write_text(json.dumps(cfg))
    ledger.write_text(json.dumps({"schema": "pulseloop.ledger/1", "kind": "snapshot", "at": "2026-10-18T11:20:00.500Z",
                                  "subscription": "zen", "source": "usage_probe",
                                  "windows": [{"window": "5h", "used_pct": 40}]}) + "\n")
    out = asyncio.run(status(config_path=path, ledger=ledger, now=X.parse_time(NOW)))
    zen = next(s for s in out.data["subscriptions"] if s["id"] == "zen")
    assert zen["snapshot"]["stale"] is stale and zen["snapshot"]["at"] == "2026-10-18T11:20:00.500Z"

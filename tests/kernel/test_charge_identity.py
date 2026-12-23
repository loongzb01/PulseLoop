"""额度账本的消费身份与时刻精度（2026-10-29 executor-accounting，审计 F1/F2/F3 的纯函数部分）。

F1：已发生的时刻（charge.at 等）原样保留精度，不再向上取整到下一秒；窗口仍是 (now - window, now]，未来条目照旧不算。
F2：charge 带 charge_id 时按身份只算一次，不同身份即使内容逐字相同也分别累计；没有 charge_id 的旧条目每条单独算。
F3：probe 写 {} 与写全缺省值等价，只有缺键才是没配。
纯函数，now 显式传入，不读时钟不读文件。"""
import itertools
from datetime import datetime, timedelta, timezone

import pytest

from pulseloop.kernel import executors as X
from pulseloop.kernel import ledger as L

pytestmark = pytest.mark.fast_contract

UTC = timezone.utc
NOW = datetime(2026, 10, 18, 12, 0, 0, 100000, tzinfo=UTC)   # 服务时钟的毫秒精度：12:00:00.100
ZEN = {"backend": "opencode", "model": "opencode/a-free"}
NEED = {"read_only": False, "effort": None}
ONE_CALL = {"schema": "pulseloop.executors/1",
            "subscriptions": {"zen": {"backend": "opencode", "models": ["opencode/*-free"],
                                      "limits": [{"window": "1h", "unit": "calls", "max": 1}]}}}


def charge(at, cid=None, tokens=5739, attempt=1, **kw):
    e = {"schema": "pulseloop.ledger/1", "kind": "charge", "at": at, "subscription": "zen", "executor": ZEN,
         "usage": {"cost": 0.00082245, "currency": "USD", "tokens": tokens}, "calls": 1, "run_id": "r1", "node": "implement"}
    if cid is not None:
        e.update(branch="main", round=1, attempt=attempt, charge_id=cid)
    e.update(kw)
    assert L.check_entry(e) == [], L.check_entry(e)
    return e


def cid(n):
    return "sha256:" + f"{n:x}" * 64


def calls(entries, now=NOW):
    used, _, _ = X.usage_in_window(X.fold(entries).get("zen"), "calls", 3600, now)
    return int(used)


# ---------------------------------------------------------------- F1 时刻精度

@pytest.mark.parametrize("dt,text", [
    (datetime(2026, 10, 18, 12, 0, 0, tzinfo=UTC), "2026-10-18T12:00:00Z"),            # 整秒与旧条目逐字相同
    (datetime(2026, 10, 18, 12, 0, 0, 100000, tzinfo=UTC), "2026-10-18T12:00:00.100Z"),  # 整毫秒写 3 位
    (datetime(2026, 10, 18, 12, 0, 0, 123456, tzinfo=UTC), "2026-10-18T12:00:00.123456Z"),
    (datetime(2026, 10, 18, 20, 0, 0, 999000, tzinfo=timezone(timedelta(hours=8))), "2026-10-18T12:00:00.999Z"),
])
def test_iso_exact_keeps_precision_and_round_trips(dt, text):
    assert X.iso_exact(dt) == text
    assert X.parse_time(text) == dt
    assert L.check_entry(charge(text)) == []


def test_iso_for_future_times_still_rounds_up():
    assert X.iso(NOW) == "2026-10-18T12:00:01Z"   # 恢复时刻：按它恢复不会早一步
    assert X.iso_exact(NOW) == "2026-10-18T12:00:00.100Z"


def test_charge_in_the_same_second_is_counted_by_the_next_selection():
    """F1 最小反例的纯函数版：12:00:00.100 完成的调用，同一时刻的下一次选择必须看到它。"""
    done = charge(X.iso_exact(NOW))
    sel = X.select([ZEN], ONE_CALL, X.fold([done]), NOW, NEED)
    assert sel["chosen"] is None and sel["skipped"][0]["reason"] == "window_exhausted"
    # 旧口径（向上取整到 12:00:01）在这一秒里被当成未来条目漏算——这正是要修的错
    assert X.select([ZEN], ONE_CALL, X.fold([charge(X.iso(NOW))]), NOW, NEED)["chosen"] == ZEN


def test_window_still_rejects_entries_from_the_future():
    """修 F1 不是放宽窗口：晚于 now 的条目（时钟漂移、伪造）仍不计入。"""
    later = charge(X.iso_exact(NOW + timedelta(milliseconds=1)))
    assert calls([later]) == 0
    assert X.select([ZEN], ONE_CALL, X.fold([later]), NOW, NEED)["chosen"] == ZEN
    edge = charge(X.iso_exact(NOW - timedelta(hours=1)))       # 恰好 now - window：已滑出
    assert calls([edge]) == 0 and calls([charge(X.iso_exact(NOW))]) == 1


# ---------------------------------------------------------------- F2 消费身份

def test_identical_charges_with_different_ids_accumulate():
    at = "2026-10-18T12:00:00Z"
    a, b = charge(at, cid(1), attempt=1), charge(at, cid(2), attempt=2)
    assert {k: v for k, v in a.items() if k not in ("charge_id", "attempt")} == \
           {k: v for k, v in b.items() if k not in ("charge_id", "attempt")}
    assert calls([a, b]) == 2


def test_same_charge_id_counts_once_whatever_the_order():
    at = "2026-10-18T12:00:00Z"
    a = charge(at, cid(1))
    for rows in itertools.permutations([a, dict(a), charge(at, cid(2), attempt=2)]):
        assert calls(list(rows)) == 2


def test_conflicting_copies_of_one_charge_id_keep_the_larger_regardless_of_order():
    small, big = charge("2026-10-18T12:00:00Z", cid(1), tokens=10), charge("2026-10-18T12:00:00Z", cid(1), tokens=99)
    for rows in ([small, big], [big, small]):
        st = X.fold(rows).get("zen")
        assert len(st.charges) == 1 and st.charges[0].tokens == 99


def test_legacy_charges_without_id_are_never_merged():
    """旧账本：没有 charge_id 的条目内容逐字相同也是两次调用，fold 不去重（与修复前一致）。"""
    old = charge("2026-10-18T12:00:00Z")
    assert calls([old, dict(old)]) == 2
    assert calls([old, dict(old), charge("2026-10-18T12:00:00Z", cid(1))]) == 3


def test_compact_keeps_fold_equivalent_with_duplicate_ids():
    rows = [charge("2026-10-18T11:30:00Z", cid(1)), charge("2026-10-18T11:30:00Z", cid(1)),
            charge("2026-10-18T11:30:00Z"), charge("2026-10-18T09:00:00Z", cid(2))]
    kept = X.compact(rows, NOW, X.keep_windows(ONE_CALL))
    for t in (NOW, NOW + timedelta(minutes=20)):
        assert X.select([ZEN], ONE_CALL, X.fold(kept), t, NEED) == X.select([ZEN], ONE_CALL, X.fold(rows), t, NEED)


def test_ledger_identity_helpers():
    a, a2, b = charge("2026-10-18T12:00:00Z", cid(1)), charge("2026-10-18T12:00:01Z", cid(1)), charge("2026-10-18T12:00:00Z", cid(2))
    legacy = charge("2026-10-18T12:00:00Z")
    assert L.charge_key(a) == cid(1) and L.charge_key(legacy) is None
    assert L.charge_key({"kind": "exhausted", "charge_id": cid(1)}) is None    # 只有 charge 有身份
    assert L.contains([a], a2) and not L.contains([a], b)                       # 按身份，不按内容
    assert L.contains([legacy], dict(legacy)) and not L.contains([a], legacy)
    # missing：身份在就算已写（哪怕 at 不同）；同一身份只留一条；没身份的逐字一条抵一条
    assert L.missing([a], [a2, b, b]) == [b]
    assert L.missing([legacy], [legacy, legacy]) == [legacy]
    assert L.missing([], [a, b]) == [a, b]


# ---------------------------------------------------------------- F3 probe {}

SNAP99 = {"schema": "pulseloop.ledger/1", "kind": "snapshot", "at": "2026-10-18T11:59:00Z", "subscription": "zen",
          "source": "usage_probe", "windows": [{"window": "5h", "used_pct": 99, "resets_at": "2026-10-18T13:00:00Z"}]}


def _with_probe(probe):
    sub = {"backend": "opencode", "models": ["opencode/*-free"]}
    if probe is not None:
        sub["probe"] = probe
    return {"schema": "pulseloop.executors/1", "subscriptions": {"zen": sub}}


def test_empty_probe_is_configured_and_equals_explicit_defaults():
    empty, explicit, absent = _with_probe({}), _with_probe({"every": "30m", "threshold_pct": 95}), _with_probe(None)
    assert X.check_config(empty) == [] and X.check_config(explicit) == []
    assert X.probe_configured(empty["subscriptions"]["zen"]) and X.probe_configured(explicit["subscriptions"]["zen"])
    assert not X.probe_configured(absent["subscriptions"]["zen"])
    assert X.probe_params(empty["subscriptions"]["zen"]) == X.probe_params(explicit["subscriptions"]["zen"]) == (1800, 95.0)
    state = X.fold([SNAP99])
    picks = [X.select([ZEN], cfg, state, NOW, NEED) for cfg in (empty, explicit, absent)]
    assert picks[0] == picks[1] and picks[0]["chosen"] is None and picks[0]["skipped"][0]["reason"] == "window_exhausted"
    assert picks[2]["chosen"] == ZEN                                     # 没配 probe：快照只显示，不参与跳过
    for cfg in (empty, explicit):
        sub = cfg["subscriptions"]["zen"]
        snapshot = state.get("zen").snapshot
        assert X.snapshot_fresh(sub, snapshot, NOW) and not X.snapshot_fresh(sub, snapshot, NOW + timedelta(minutes=31))

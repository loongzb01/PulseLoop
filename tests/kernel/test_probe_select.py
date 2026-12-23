"""额度探测快照进调度（2026-10-19 usage-probe）：fold 记每个额度源最近一条 snapshot；
select 在"配了 probe + 快照新鲜 + 任一窗口达到阈值"时以 window_exhausted 跳过（恢复时间取窗口 resets_at，
没有就取快照 at + 额度源 cooldown）；快照过期就忽略；credits 只显示不参与；compact 只留最新一条。
纯函数，不读时钟不读文件，now 显式传入。"""
from datetime import datetime, timedelta, timezone

import pytest

from pulseloop.kernel import executors as X

pytestmark = pytest.mark.fast_contract

NOW = datetime(2026, 10, 19, 12, 0, 0, tzinfo=timezone.utc)
CC = {"backend": "commandcode", "model": "deepseek/x"}
OC = {"backend": "opencode", "model": "opencode/y"}
NEED = {"read_only": False, "effort": None}
CONFIG = {
    "schema": "pulseloop.executors/1",
    "subscriptions": {
        "cc": {"backend": "commandcode", "models": ["deepseek/*"], "cooldown": "1h",
               "probe": {"every": "30m", "threshold_pct": 95}},
        "oc": {"backend": "opencode", "models": ["opencode/*"]},   # 没配 probe：快照不参与
    },
}
# 保鲜期比窗口重置与冷却都长：快照不先过期，恢复点由窗口 resets_at 或 at + cooldown 决定
LONG_PROBE = {"schema": "pulseloop.executors/1",
              "subscriptions": {"cc": {**CONFIG["subscriptions"]["cc"], "probe": {"every": "2h", "threshold_pct": 95}},
                                "oc": CONFIG["subscriptions"]["oc"]}}
NO_PROBE = {"schema": "pulseloop.executors/1",
            "subscriptions": {"cc": {"backend": "commandcode", "models": ["deepseek/*"], "cooldown": "1h"}}}


def snap(minutes_ago, windows, sub="cc", **kw):
    return {"schema": "pulseloop.ledger/1", "kind": "snapshot",
            "at": X.iso(NOW - timedelta(minutes=minutes_ago)), "subscription": sub,
            "source": "usage_probe", "windows": windows, **kw}


def win(window, pct, resets_in_seconds=None):
    w = {"window": window, "used_pct": pct}
    if resets_in_seconds is not None:
        w["resets_at"] = X.iso(NOW + timedelta(seconds=resets_in_seconds))
    return w


def select(entries, config=CONFIG, candidates=(CC, OC), now=NOW):
    return X.select(list(candidates), config, X.fold(entries), now, NEED)


# ---------------------------------------------------------------- fold

def test_fold_keeps_only_the_latest_snapshot_regardless_of_order():
    older = snap(10, [win("5h", 10)])
    newer = snap(5, [win("5h", 20)], credits_used_pct=3, requests_this_period=7)
    for entries in ([older, newer], [newer, older]):
        st = X.fold(entries).get("cc").snapshot
        assert st is not None and st.windows[0].used_pct == 20.0
        assert st.credits_used_pct == 3.0 and st.requests_this_period == 7
    assert X.fold([older]).get("oc").snapshot is None


def test_fold_rejects_bad_snapshot_content():
    with pytest.raises(X.ExecutorsError):
        X.fold([snap(5, [{"window": "1h", "used_pct": 1}])])
    with pytest.raises(X.ExecutorsError):
        X.fold([snap(5, [{"window": "5h", "used_pct": float("nan")}])])
    with pytest.raises(X.ExecutorsError):
        X.fold([snap(5, [win("5h", 1)], requests_this_period=1.5)])


# ---------------------------------------------------------------- select 的探测跳过规则

def test_fresh_snapshot_below_threshold_does_not_skip():
    out = select([snap(5, [win("5h", 94.9), win("7d", 10)])])
    assert out["chosen"] == CC and out["skipped"] == []


def test_window_at_threshold_skips_with_probe_detail_and_reset_recovery():
    out = select([snap(5, [win("5h", 95), win("7d", 10, resets_in_seconds=6 * 86400 + 4 * 3600)])])
    assert out["chosen"] == OC
    [skip] = out["skipped"]
    assert skip["reason"] == "window_exhausted" and skip["subscription"] == "cc"
    assert skip["detail"] == "cc 5 小时窗口已用 95%（/usage 11:55 UTC 探测）"
    single = select([snap(5, [win("5h", 97, resets_in_seconds=3600)])], candidates=(CC,))
    assert single["chosen"] is None
    # K 线 B-12（裁定 5）：最早可重新选择 = 快照 11:55 + every 30m 过期；窗口重置时刻另给
    assert single["earliest_recovery"] == X.iso(NOW + timedelta(minutes=25, seconds=1))
    assert single["window_resets_at"] == X.iso(NOW + timedelta(seconds=3600))
    single = select([snap(5, [win("5h", 97, resets_in_seconds=3600)])], config=LONG_PROBE, candidates=(CC,))
    assert single["earliest_recovery"] == X.iso(NOW + timedelta(seconds=3600))   # 快照还没过期：恢复时间取窗口的 resets_at


def test_snapshot_without_resets_at_recovers_at_snapshot_age_plus_cooldown():
    single = select([snap(5, [win("7d", 100)])], candidates=(CC,))
    # K 线 B-12（裁定 5）：快照 11:55 + every 30m 先过期，早于 at + cooldown 1h；没有 resets_at 就不给窗口重置
    assert single["earliest_recovery"] == X.iso(NOW + timedelta(minutes=25, seconds=1))
    assert "window_resets_at" not in single
    single = select([snap(5, [win("7d", 100)])], config=LONG_PROBE, candidates=(CC,))
    assert single["earliest_recovery"] == X.iso(NOW - timedelta(minutes=5) + timedelta(hours=1))   # at + cooldown 1h


def test_multiple_windows_over_threshold_join_details_and_take_the_latest_recovery():
    out = select([snap(5, [win("5h", 96, resets_in_seconds=600), win("7d", 99, resets_in_seconds=3600)])],
                 candidates=(CC,))
    [skip] = out["skipped"]
    assert "5 小时窗口已用 96%" in skip["detail"] and "每周窗口已用 99%" in skip["detail"] and "；" in skip["detail"]
    # K 线 B-12（裁定 5）：两个窗口的阻碍各到 min(resets_at, 快照过期后一微秒)，向上取整为 NOW+25m+1s；窗口重置取最晚的
    assert out["earliest_recovery"] == X.iso(NOW + timedelta(minutes=25, seconds=1))
    assert out["window_resets_at"] == X.iso(NOW + timedelta(seconds=3600))
    out = select([snap(5, [win("5h", 96, resets_in_seconds=600), win("7d", 99, resets_in_seconds=3600)])],
                 config=LONG_PROBE, candidates=(CC,))
    assert out["earliest_recovery"] == X.iso(NOW + timedelta(seconds=3600))   # 最晚的恢复点才真的可用


def test_stale_snapshot_is_ignored_and_original_rules_apply():
    out = select([snap(31, [win("5h", 100)])])          # every=30m：31 分钟前的快照过期
    assert out["chosen"] == CC and out["skipped"] == []
    edge = select([snap(30, [win("5h", 100)])])         # 恰好 30 分钟：仍在保鲜期内（<= every）
    assert edge["chosen"] == OC


def test_snapshot_without_probe_config_has_no_effect():
    out = select([snap(1, [win("5h", 100)])], config=NO_PROBE, candidates=(CC,))
    assert out["chosen"] == CC and out["skipped"] == []
    # 别的额度源的快照不影响 cc；cc 的快照不影响没配 probe 的 oc
    out = select([snap(1, [win("5h", 100)], sub="oc"), snap(1, [win("5h", 10)])])
    assert out["chosen"] == CC
    out = select([snap(1, [win("5h", 100)])], candidates=(OC,))
    assert out["chosen"] == OC


def test_credits_and_requests_never_skip():
    out = select([snap(1, [win("5h", 10)], credits_used_pct=100, requests_this_period=999)])
    assert out["chosen"] == CC


def test_probe_skip_is_deterministic_across_entry_orders():
    entries = [snap(5, [win("5h", 97, resets_in_seconds=900)]),
               {"schema": "pulseloop.ledger/1", "kind": "charge", "at": X.iso(NOW), "subscription": "cc",
                "executor": CC, "usage": {"tokens": 5}, "calls": 1},
               snap(6, [win("5h", 10)])]     # 旧快照被新快照取代，与顺序无关
    results = {repr(select(list(reversed(entries)) if r else entries)) for r in (0, 1)}
    assert len(results) == 1 and "97%" in results.pop()


# ---------------------------------------------------------------- check_config 的 probe 校验

@pytest.mark.parametrize("probe,bad", [
    ({"every": "30m", "threshold_pct": 95}, False),
    ({"every": "0s"}, True),                    # 时长大于 0 由 check_config 查（schema 只管形状）
    ({"every": "soon"}, True),
    ({"every": "400d"}, True),                  # 超 366d 上限
    ({"threshold_pct": 0}, True),
    ({"threshold_pct": 101}, True),
    ({"threshold_pct": float("inf")}, True),
    ("30m", True),
])
def test_check_config_probe(probe, bad):
    c = {"schema": "pulseloop.executors/1",
         "subscriptions": {"cc": {"backend": "commandcode", "models": ["deepseek/*"], "probe": probe}}}
    problems = [p for p in X.check_config(c) if p["code"] == "BAD_PROBE"]
    assert bool(problems) is bad


# ---------------------------------------------------------------- compact

def test_compact_keeps_only_the_latest_snapshot_per_subscription():
    entries = [snap(60, [win("5h", 1)]), snap(5, [win("5h", 97)]), snap(30, [win("5h", 50)]),
               snap(5, [win("5h", 2)], sub="oc")]
    kept = X.compact(entries, NOW, X.keep_windows(CONFIG))
    snaps = [e for e in kept if e["kind"] == "snapshot"]
    assert [(e["subscription"], e["windows"][0]["used_pct"]) for e in snaps] == [("cc", 97), ("oc", 2)]
    # 保证：压缩后任何时刻的选择结果不变
    assert select(kept) == select(entries)


# ---------------------------------------------------------------- K1：已重置的窗口不再拦

def test_window_whose_resets_at_has_passed_no_longer_skips():
    # 5 分钟前探到 97%，窗口在 2 分钟前重置：快照还新鲜，但那个窗口早已重置，不能再跳过
    entries = [snap(5, [{"window": "5h", "used_pct": 97, "resets_at": X.iso(NOW - timedelta(minutes=2))}])]
    out = select(entries)
    assert out["chosen"] == CC and out["skipped"] == [] and out["earliest_recovery"] is None
    # resets_at 恰好等于 now 也算已重置
    entries = [snap(5, [{"window": "5h", "used_pct": 97, "resets_at": X.iso(NOW)}])]
    assert select(entries)["chosen"] == CC


def test_only_the_reset_window_is_ignored_other_windows_still_skip():
    entries = [snap(5, [{"window": "5h", "used_pct": 97, "resets_at": X.iso(NOW - timedelta(minutes=2))},
                        win("7d", 99, 3600)])]
    out = select(entries, candidates=(CC,))
    assert out["chosen"] is None and "每周" in out["skipped"][0]["detail"]
    assert X.parse_time(out["earliest_recovery"]) > NOW      # 恢复时间永远在未来


def test_estimated_recovery_in_the_past_is_not_a_block():
    # 没给 resets_at，按 snapshot.at + cooldown 估恢复点；cooldown 比快照年龄短时，估出来的点已过去，不再拦
    cfg = {"schema": "pulseloop.executors/1",
           "subscriptions": {"cc": {"backend": "commandcode", "models": ["deepseek/*"], "cooldown": "2m",
                                    "probe": {"every": "30m", "threshold_pct": 95}}}}
    out = select([snap(10, [win("5h", 99)])], config=cfg, candidates=(CC,))
    assert out["chosen"] == CC and out["earliest_recovery"] is None


def test_snapshot_fresh_helper():
    sub = CONFIG["subscriptions"]["cc"]
    st = lambda entries: X.fold(entries).get("cc").snapshot       # noqa: E731
    assert X.snapshot_fresh(sub, None, NOW) is False
    assert X.snapshot_fresh(sub, st([snap(5, [win("5h", 10)])]), NOW) is True
    assert X.snapshot_fresh(sub, st([snap(31, [win("5h", 10)])]), NOW) is False                 # 过期
    reset_past = {"window": "5h", "used_pct": 97, "resets_at": X.iso(NOW - timedelta(minutes=1))}
    assert X.snapshot_fresh(sub, st([snap(5, [reset_past])]), NOW) is False                    # 达阈值窗口已过重置点
    low_past = {"window": "5h", "used_pct": 10, "resets_at": X.iso(NOW - timedelta(minutes=1))}
    assert X.snapshot_fresh(sub, st([snap(5, [low_past])]), NOW) is True                       # 没达阈值，不必重探


# ---------------------------------------------------------------- K2：reset 之后旧快照不再跳过

def reset_at(minutes_ago, sub="cc"):
    return {"schema": "pulseloop.ledger/1", "kind": "reset", "at": X.iso(NOW - timedelta(minutes=minutes_ago)),
            "subscription": sub, "by": "human"}


def test_snapshot_not_later_than_a_reset_is_ignored():
    entries = [snap(10, [win("5h", 99, 3600)]), reset_at(5)]
    assert select(entries)["chosen"] == CC
    assert X.fold(entries).get("cc").snapshot is None
    # 与 reset 同一时刻的快照也不算数；晚于 reset 的才算
    same = [snap(5, [win("5h", 99, 3600)]), reset_at(5)]
    assert select(same)["chosen"] == CC
    later = [snap(3, [win("5h", 99, 3600)]), reset_at(5)]
    assert select(later, candidates=(CC,))["chosen"] is None


@pytest.mark.parametrize("entries", [
    [snap(10, [win("5h", 99, 3600)]), reset_at(5)],
    [snap(10, [win("5h", 99, 3600)]), reset_at(5), snap(3, [win("5h", 99, 3600)])],
    [snap(10, [win("5h", 99, 3600)]), snap(6, [win("5h", 1)]), reset_at(5), reset_at(20)],
    [snap(5, [win("5h", 99, 3600)]), reset_at(5), reset_at(30, sub="oc")],
])
def test_compact_is_equivalent_around_resets(entries):
    kept = X.compact(entries, NOW, X.keep_windows(CONFIG))
    for minutes in (0, 1, 10, 29, 31, 90):
        t = NOW + timedelta(minutes=minutes)
        assert select(kept, now=t) == select(entries, now=t)
    assert X.fold(kept).get("cc").snapshot == X.fold(entries).get("cc").snapshot

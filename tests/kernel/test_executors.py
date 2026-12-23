"""kernel/executors.py：check_config、fold、select、compact。纯函数，不读文件不读时钟。"""
import copy
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pulseloop.kernel import executors as X
from pulseloop.kernel import types

pytestmark = pytest.mark.fast_contract

UTC = timezone.utc
NOW = datetime(2026, 10, 18, 12, 0, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "tests/contracts/examples/executors_config.json"
DIGEST = "sha256:" + "d" * 64

ZEN = {"backend": "opencode", "model": "opencode/deepseek-v4.1-flash-free"}
GO = {"backend": "opencode", "model": "opencode-go/deepseek-v4.1-flash"}
CC = {"backend": "commandcode", "model": "deepseek/deepseek-v4.1-flash"}


def config():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def t(delta_seconds=0, base=NOW):
    return (base + timedelta(seconds=delta_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ent(kind, sub, at, **kw):
    return {"schema": "pulseloop.ledger/1", "kind": kind, "subscription": sub, "at": at, **kw}


def charge(sub, at, executor=GO, cost=None, currency="USD", tokens=None, credits=None, calls=1):
    usage = {}
    if cost is not None:
        usage.update(cost=cost, currency=currency)
    if tokens is not None:
        usage["tokens"] = tokens
    if credits is not None:
        usage["credits"] = credits
    return ent("charge", sub, at, executor=executor, usage=usage, calls=calls)


def exhausted(sub, at, executor=GO, reset_at=None, retry_after=None):
    e = ent("exhausted", sub, at, executor=executor, message_digest=DIGEST)
    if reset_at:
        e["reset_at"] = reset_at
    if retry_after is not None:
        e["retry_after_seconds"] = retry_after
    return e


def login(sub, at, ok, message=None):
    e = ent("login", sub, at, ok=ok)
    if message:
        e["message"] = message
    return e


def reset(sub, at, by="demo-user"):
    return ent("reset", sub, at, by=by)


NEED = {"read_only": False, "effort": None}


def pick(cands, entries=(), now=NOW, cfg=None, incapable=None, need=NEED):
    return X.select(cands, cfg or config(), X.fold(entries), now, need, incapable)


def reasons(sel):
    return [(s["executor"]["model"], s["reason"]) for s in sel["skipped"]]


# ================================================================ 辅助

@pytest.mark.parametrize("text,seconds", [("5h", 18000), ("1d", 86400), ("7d", 604800), ("30d", 2592000),
                                          ("1h30m", 5400), ("90s", 90), ("2d12h", 216000), ("45m", 2700)])
def test_parse_duration(text, seconds):
    assert X.parse_duration(text) == seconds


@pytest.mark.parametrize("bad", ["", "0h", "0s", "00m", "5", "h", "5 h", "1.5h", "30m1h", "-1h", "5H", None, 5, "367d",
                                 "99999999999999d"])
def test_parse_duration_rejects(bad):
    with pytest.raises(X.ExecutorsError):
        X.parse_duration(bad)


@pytest.mark.parametrize("seconds,text", [(18000, "5 小时"), (604800, "7 天"), (86400, "1 天"), (2592000, "30 天"),
                                          (5400, "1 小时 30 分"), (90, "1 分 30 秒"), (59, "59 秒")])
def test_fmt_duration(seconds, text):
    assert X.fmt_duration(seconds) == text


@pytest.mark.parametrize("pattern,model,ok", [
    ("opencode/deepseek-v4.1-flash-free", "opencode/deepseek-v4.1-flash-free", True),
    ("opencode/deepseek-v4.1-flash-free", "opencode/deepseek-v4.1-flash", False),
    ("opencode/*-free", "opencode/deepseek-v4.1-flash-free", True),
    ("opencode/*-free", "opencode-go/deepseek-v4.1-flash-free", False),
    ("opencode/*-free", "opencode/x-free-not", False),
    ("opencode-go/*", "opencode-go/a/b/c", True),         # * 匹配任意字符，含 /
    ("opencode-go/*", "opencode-go/", True),              # 含空串
    ("opencode-go/*", "opencode/x", False),
    ("*", "anything/at-all", True),
    ("a*b*c", "aXXbYYc", True),
    ("a*b*c", "aXXbYY", False),
    ("a.b", "axb", False),                                # 除 * 外没有元字符
    ("a.b", "a.b", True),
    ("a+b", "aab", False),
    ("a(b)", "a(b)", True),
])
def test_model_matches(pattern, model, ok):
    assert X.model_matches(pattern, model) is ok


def test_model_matches_is_not_exponential_on_many_stars():
    import time
    start = time.monotonic()
    assert X.model_matches("*a" * 8 + "b", "a" * 60) is False
    assert X.model_matches("*" * 8, "a" * 60) is True
    assert X.model_matches("a*" * 8 + "*c", "a" * 60 + "d") is False
    assert X.model_matches("*a*a*a*a*a*a*a*a*", "xa" * 30) is True
    assert time.monotonic() - start < 1.0


def test_model_matches_agrees_with_regex_reference_on_random_inputs():
    import re
    rng = random.Random(5)
    for _ in range(3000):
        pat = "".join(rng.choice("ab*/") for _ in range(rng.randrange(0, 8)))
        s = "".join(rng.choice("ab/") for _ in range(rng.randrange(0, 9)))
        ref = re.fullmatch(".*".join(re.escape(x) for x in pat.split("*")), s, re.S) is not None
        assert X.model_matches(pat, s) is ref, (pat, s)


# ================================================================ check_config

def codes(problems):
    return [(p["code"], p["path"]) for p in problems]


def test_example_config_passes_schema_and_check_config():
    c = config()
    assert types.validate("executors", c) == []
    assert X.check_config(c) == []
    docs = ROOT / "docs/plans/2026-10-18-executors/executors.example.json"
    if docs.exists():
        d = json.loads(docs.read_text(encoding="utf-8"))
        assert types.validate("executors", d) == [] and X.check_config(d) == []


def test_pool_member_in_exactly_one_subscription_is_fine_and_zero_is_named():
    c = config()
    c["pools"]["p"] = [{"backend": "codex", "model": "gpt-6.1-sol"}]
    probs = X.check_config(c)
    assert codes(probs) == [("POOL_MEMBER_UNOWNED", "pools.p[0]")]
    assert "池 p" in probs[0]["message"] and "codex:gpt-6.1-sol" in probs[0]["message"]


def test_backend_must_match_for_ownership():
    c = config()
    c["pools"]["p"] = [{"backend": "claude", "model": "opencode-go/deepseek-v4.1-flash"}]
    assert codes(X.check_config(c)) == [("POOL_MEMBER_UNOWNED", "pools.p[0]")]


def test_pool_member_in_two_subscriptions_is_ambiguous_and_both_named():
    c = config()
    c["subscriptions"]["go-too"] = {"backend": "opencode", "models": ["opencode-go/deepseek-*"]}
    probs = X.check_config(c)
    amb = [p for p in probs if p["code"] == "POOL_MEMBER_AMBIGUOUS"]
    assert {p["path"] for p in amb} == {"pools.cheap-agent[1]", "pools.strong-judge[1]"}
    assert "go-too、opencode-go" in amb[0]["message"]


def test_duplicate_pool_member_but_different_effort_is_not_duplicate():
    c = config()
    c["pools"]["p"] = [ZEN, ZEN]
    assert codes(X.check_config(c)) == [("POOL_DUPLICATE_MEMBER", "pools.p[1]")]
    c["pools"]["p"] = [{**GO, "effort": "low"}, {**GO, "effort": "high"}, GO]
    assert X.check_config(c) == []
    c["pools"]["p"] = [{**GO, "effort": "low"}, {**GO, "effort": "low"}]
    assert codes(X.check_config(c)) == [("POOL_DUPLICATE_MEMBER", "pools.p[1]")]


def test_same_executor_in_two_different_pools_is_fine():
    c = config()
    c["pools"]["other"] = list(c["pools"]["cheap-agent"])
    assert X.check_config(c) == []


@pytest.mark.parametrize("pattern", ["a b", "a?", "a[1]", "{a,b}", ""])
def test_bad_model_patterns(pattern):
    c = config()
    c["subscriptions"]["opencode-go"]["models"] = [pattern]
    assert ("BAD_MODEL_PATTERN", "subscriptions.opencode-go.models[0]") in codes(X.check_config(c))


@pytest.mark.parametrize("window", ["0h", "0s", "00m", "abc"])
def test_zero_or_unparsable_window(window):
    c = config()
    c["subscriptions"]["opencode-go"]["limits"][0]["window"] = window
    assert ("BAD_WINDOW", "subscriptions.opencode-go.limits[0].window") in codes(X.check_config(c))


def test_zero_cooldown_and_bad_max_and_duplicate_limit():
    c = config()
    c["subscriptions"]["opencode-go"]["cooldown"] = "0m"
    c["subscriptions"]["opencode-go"]["limits"][1]["max"] = 0
    c["subscriptions"]["opencode-go"]["limits"].append({"window": "5h", "unit": "usd", "max": 5})
    got = codes(X.check_config(c))
    assert ("BAD_COOLDOWN", "subscriptions.opencode-go.cooldown") in got
    assert ("BAD_LIMIT_MAX", "subscriptions.opencode-go.limits[1].max") in got
    assert ("DUPLICATE_LIMIT", "subscriptions.opencode-go.limits[3]") in got


def test_duplicate_limit_compares_parsed_seconds():
    c = config()
    c["subscriptions"]["opencode-go"]["limits"].append({"window": "300m", "unit": "usd", "max": 5})     # = 5h
    assert codes(X.check_config(c)) == [("DUPLICATE_LIMIT", "subscriptions.opencode-go.limits[3]")]
    c = config()
    c["subscriptions"]["opencode-go"]["limits"].append({"window": "1d", "unit": "usd", "max": 5})
    c["subscriptions"]["opencode-go"]["limits"].append({"window": "24h", "unit": "usd", "max": 5})
    assert codes(X.check_config(c)) == [("DUPLICATE_LIMIT", "subscriptions.opencode-go.limits[4]")]


@pytest.mark.parametrize("value,ok", [("366d", True), ("8784h", True), ("367d", False), ("8785h", False), ("99999999d", False)])
def test_durations_are_capped_at_366_days(value, ok):
    for field in ("window", "cooldown"):
        c = config()
        if field == "window":
            c["subscriptions"]["opencode-go"]["limits"][0]["window"] = value
            bad = ("BAD_WINDOW", "subscriptions.opencode-go.limits[0].window")
        else:
            c["subscriptions"]["opencode-go"]["cooldown"] = value
            bad = ("BAD_COOLDOWN", "subscriptions.opencode-go.cooldown")
        assert (bad in codes(X.check_config(c))) is (not ok), (field, value)


def test_cooldown_scope_must_be_known():
    c = config()
    c["subscriptions"]["opencode-go"]["cooldown_scope"] = "executor"
    assert ("BAD_COOLDOWN_SCOPE", "subscriptions.opencode-go.cooldown_scope") in codes(X.check_config(c))
    assert types.validate("executors", c) != []        # schema 也拒
    c["subscriptions"]["opencode-go"]["cooldown_scope"] = "model"
    assert X.check_config(c) == [] and types.validate("executors", c) == []


def test_same_window_different_unit_is_not_duplicate():
    c = config()
    c["subscriptions"]["opencode-go"]["limits"].append({"window": "5h", "unit": "calls", "max": 5})
    assert X.check_config(c) == []


def test_wildcard_in_pool_member_is_a_problem():
    c = config()
    c["pools"]["p"] = [{"backend": "opencode", "model": "opencode/*-free"}]
    assert codes(X.check_config(c)) == [("BAD_EXECUTOR", "pools.p[0]")]


def test_check_config_output_is_stable_and_does_not_mutate():
    c = config()
    c["pools"]["z"] = [{"backend": "x", "model": "y"}]
    c["pools"]["a"] = [{"backend": "x", "model": "y"}]
    before = copy.deepcopy(c)
    a, b = X.check_config(c), X.check_config(c)
    assert a == b and [p["path"] for p in a] == ["pools.a[0]", "pools.z[0]"]
    assert c == before


# ================================================================ fold

def test_charges_accumulate_per_unit():
    st = X.fold([charge("opencode-go", t(-60), cost=1.25, tokens=100),
                 charge("opencode-go", t(-30), cost=2.5, tokens=50, calls=2)])
    sub = st.get("opencode-go")
    used, items, unmeasured = X.usage_in_window(sub, "usd", 18000, NOW)
    assert str(used) == "3.75" and len(items) == 2 and unmeasured == 0
    assert X.usage_in_window(sub, "tokens", 18000, NOW)[0] == 150
    assert X.usage_in_window(sub, "calls", 18000, NOW)[0] == 3


def test_usd_counts_only_usd_and_other_currency_or_missing_cost_is_not_zero():
    es = [charge("opencode-go", t(-60), cost=1, currency="USD"),
          charge("opencode-go", t(-50), cost=999, currency="CNY"),      # 别的币种：不适用
          charge("opencode-go", t(-40), tokens=500),                    # 缺 cost：不适用
          charge("opencode-go", t(-30))]                                # 什么都没报：不适用
    used, items, unmeasured = X.usage_in_window(X.fold(es).get("opencode-go"), "usd", 18000, NOW)
    assert used == 1 and len(items) == 1 and unmeasured == 3
    # calls 对所有条目都适用
    assert X.usage_in_window(X.fold(es).get("opencode-go"), "calls", 18000, NOW)[2] == 0


def test_decimal_sums_are_exact():
    es = [charge("opencode-go", t(-i), cost=0.1) for i in range(1, 11)]
    used = X.usage_in_window(X.fold(es).get("opencode-go"), "usd", 18000, NOW)[0]
    assert str(used) == "1.0"


def test_window_is_sliding_with_exact_boundaries():
    sub = lambda es: X.fold(es).get("opencode-go")  # noqa: E731
    five_h = 5 * 3600
    at_edge = [charge("opencode-go", t(-five_h), cost=1)]                 # now - window：已滑出
    inside = [charge("opencode-go", t(-five_h + 1), cost=1)]              # 再晚一秒：仍在窗口
    assert X.usage_in_window(sub(at_edge), "usd", five_h, NOW)[0] == 0
    assert X.usage_in_window(sub(inside), "usd", five_h, NOW)[0] == 1
    now_exact = [charge("opencode-go", t(0), cost=1)]                     # at == now：在窗口内
    future = [charge("opencode-go", t(1), cost=1)]                        # at > now：不计
    assert X.usage_in_window(sub(now_exact), "usd", five_h, NOW)[0] == 1
    assert X.usage_in_window(sub(future), "usd", five_h, NOW)[0] == 0


def test_all_uncleared_exhausted_are_kept_and_reset_clears_only_earlier():
    e1 = exhausted("s", t(-300), reset_at=t(600))
    e2 = exhausted("s", t(-200), reset_at=t(1200))
    st = X.fold([e1, e2]).get("s")
    assert [x.at for x in st.exhausted] == [X.parse_time(t(-300)), X.parse_time(t(-200))]
    assert X.fold([e2, e1]) == X.fold([e1, e2])
    # reset 清掉它之前的
    assert X.fold([e1, e2, reset("s", t(-100))]).get("s").exhausted == ()
    # 只清严格更早的：reset 夹在两条中间，只剩后一条
    mid = X.fold([e1, e2, reset("s", t(-250))]).get("s").exhausted
    assert [x.at for x in mid] == [X.parse_time(t(-200))]
    # 同一时刻的 reset 不清（保守）
    assert len(X.fold([e2, reset("s", t(-200))]).get("s").exhausted) == 1
    # reset 之后再 exhausted，之前的 reset 不影响
    e3 = exhausted("s", t(-50))
    assert len(X.fold([e1, e2, reset("s", t(-100)), e3]).get("s").exhausted) == 1
    # 完全相同的条目去重
    assert len(X.fold([e1, dict(e1)]).get("s").exhausted) == 1


def test_reset_is_per_subscription_and_keeps_login_and_charges():
    es = [exhausted("a", t(-100)), exhausted("b", t(-100)), login("a", t(-90), False, "未登录"),
          charge("a", t(-80), cost=1), reset("a", t(-10))]
    st = X.fold(es)
    assert st.get("a").exhausted == () and len(st.get("b").exhausted) == 1
    assert st.get("a").login.ok is False and len(st.get("a").charges) == 1


def test_login_latest_overrides():
    assert X.fold([login("s", t(-20), False), login("s", t(-10), True)]).get("s").login.ok is True
    assert X.fold([login("s", t(-20), True), login("s", t(-10), False)]).get("s").login.ok is False
    # 同一时刻：失败压过成功（保守），且与出现先后无关
    a, b = login("s", t(-5), True), login("s", t(-5), False)
    assert X.fold([a, b]).get("s").login.ok is False and X.fold([b, a]).get("s").login.ok is False


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 1e400])
def test_fold_rejects_non_finite_numbers_with_executors_error(bad):
    for e in (charge("opencode-go", t(-5), cost=bad), charge("opencode-go", t(-5), credits=bad),
              charge("opencode-go", t(-5), tokens=bad), charge("opencode-go", t(-5), calls=bad)):
        with pytest.raises(X.ExecutorsError):
            X.fold([e])
    with pytest.raises(X.ExecutorsError):
        X.fold([exhausted("opencode-go", t(-5), retry_after=bad)])


def test_non_finite_config_max_is_rejected_not_crashing():
    c = config()
    c["subscriptions"]["opencode-go"]["limits"][0]["max"] = float("nan")
    assert ("BAD_LIMIT_MAX", "subscriptions.opencode-go.limits[0].max") in codes(X.check_config(c))
    c["subscriptions"]["opencode-go"]["limits"][0]["max"] = float("inf")
    assert ("BAD_LIMIT_MAX", "subscriptions.opencode-go.limits[0].max") in codes(X.check_config(c))
    with pytest.raises(X.ExecutorsError):
        pick([GO], [charge("opencode-go", t(-5), cost=1)], cfg=c)


def test_select_rejects_wildcard_candidates():
    for model in ("opencode/*-free", "*"):
        with pytest.raises(X.ExecutorsError, match="不许通配"):
            pick([{"backend": "opencode", "model": model}])
    with pytest.raises(X.ExecutorsError):
        pick([GO, {"backend": "opencode", "model": "opencode-go/*"}])    # 后面的也查（即使前面的已能选中也要拒绝）


def test_fold_unknown_or_malformed_entry_raises():
    with pytest.raises(X.ExecutorsError):
        X.fold([{"kind": "refund", "subscription": "s", "at": t()}])
    with pytest.raises(X.ExecutorsError):
        X.fold([{"kind": "charge", "subscription": "s"}])


def test_fold_is_independent_of_entry_order():
    rng = random.Random(7)
    es = random_entries(rng, 80)
    base = X.fold(es)
    for _ in range(20):
        shuffled = es[:]
        rng.shuffle(shuffled)
        assert X.fold(shuffled) == base


# ================================================================ select

def test_first_available_candidate_wins_in_order():
    sel = pick([ZEN, GO, CC])
    assert sel["chosen"] == ZEN and sel["subscription"] == "opencode-zen-free" and sel["skipped"] == []
    assert sel["earliest_recovery"] is None
    sel = pick([CC, GO, ZEN])
    assert sel["chosen"] == CC and sel["subscription"] == "commandcode-goat"


def test_effort_is_carried_but_does_not_affect_ownership():
    sel = pick([{**CC, "effort": "high"}])
    assert sel["chosen"] == {**CC, "effort": "high"} and sel["subscription"] == "commandcode-goat"


def test_not_in_any_subscription():
    sel = pick([{"backend": "codex", "model": "gpt-6.1-sol"}, GO])
    assert sel["chosen"] == GO
    (s,) = sel["skipped"]
    assert s == {"executor": {"backend": "codex", "model": "gpt-6.1-sol"}, "reason": "not_in_any_subscription",
                 "detail": "codex:gpt-6.1-sol 不属于任何额度源"}


def test_ambiguous_membership_is_skipped_not_guessed():
    c = config()
    c["subscriptions"]["go-too"] = {"backend": "opencode", "models": ["opencode-go/*"]}
    sel = pick([GO, ZEN], cfg=c)
    assert sel["chosen"] == ZEN
    assert sel["skipped"][0]["reason"] == "not_in_any_subscription"
    assert "同时属于多个额度源：go-too、opencode-go" in sel["skipped"][0]["detail"]
    assert "subscription" not in sel["skipped"][0]


def test_not_logged_in_until_a_later_ok_login():
    es = [login("opencode-go", t(-600), False, "token expired")]
    sel = pick([GO, ZEN], es)
    assert sel["chosen"] == ZEN
    s = sel["skipped"][0]
    assert s["reason"] == "not_logged_in" and s["subscription"] == "opencode-go"
    assert s["detail"] == "opencode-go 未登录：最近一次登录检查失败（11:50 UTC）"
    assert "token expired" not in json.dumps(sel, ensure_ascii=False)       # 后端消息原文不进事件
    assert pick([GO, ZEN], es + [login("opencode-go", t(-60), True)])["chosen"] == GO


def test_cooling_down_with_reset_at_names_the_time():
    es = [exhausted("commandcode-goat", t(-1800), executor=CC, reset_at="2026-10-18T14:05:00Z")]
    sel = pick([CC, GO], es)
    assert sel["chosen"] == GO
    assert sel["skipped"] == [{"executor": CC, "subscription": "commandcode-goat", "reason": "cooling_down",
                               "detail": "commandcode-goat 的 deepseek/deepseek-v4.1-flash 冷却到 14:05 UTC"}]   # 示例配置里它是 cooldown_scope=model


def test_cooling_down_boundary_is_exclusive_at_reset_time():
    es = [exhausted("commandcode-goat", t(-1800), executor=CC, reset_at=t(60))]
    assert pick([CC], es, now=NOW + timedelta(seconds=59))["chosen"] is None      # now < reset_at
    assert pick([CC], es, now=NOW + timedelta(seconds=60))["chosen"] == CC         # now == reset_at 即可用
    assert pick([CC], es, now=NOW + timedelta(seconds=61))["chosen"] == CC


def test_cooldown_default_when_no_reset_at_uses_at_plus_cooldown():
    es = [exhausted("opencode-zen-free", t(-900), executor=ZEN)]      # zen cooldown 30m → 12:15
    sel = pick([ZEN], es)
    assert sel["chosen"] is None and sel["skipped"][0]["detail"] == "opencode-zen-free 冷却到 12:15 UTC"
    assert pick([ZEN], es, now=NOW + timedelta(seconds=899))["chosen"] is None
    assert pick([ZEN], es, now=NOW + timedelta(seconds=900))["chosen"] == ZEN


def test_cooldown_default_is_one_hour_when_not_configured():
    c = config()
    del c["subscriptions"]["opencode-zen-free"]["cooldown"]
    es = [exhausted("opencode-zen-free", t(-3599), executor=ZEN)]
    assert pick([ZEN], es, cfg=c)["chosen"] is None
    assert pick([ZEN], [exhausted("opencode-zen-free", t(-3600), executor=ZEN)], cfg=c)["chosen"] == ZEN


def test_stale_reset_at_does_not_cancel_cooldown():
    # 后端给的恢复时间不晚于记录时间：视为没给，按默认冷却
    es = [exhausted("opencode-zen-free", t(-60), executor=ZEN, reset_at=t(-120))]
    assert pick([ZEN], es)["chosen"] is None
    es = [exhausted("opencode-zen-free", t(-60), executor=ZEN, reset_at=t(-60))]
    assert pick([ZEN], es)["chosen"] is None


def test_retry_after_seconds_beats_default_cooldown():
    # zen 默认冷却 30m；后端说 5 分钟后再试
    es = [exhausted("opencode-zen-free", t(-60), executor=ZEN, retry_after=300)]
    sel = pick([ZEN], es)
    assert sel["chosen"] is None and sel["earliest_recovery"] == t(240)          # at + 300s
    assert pick([ZEN], es, now=NOW + timedelta(seconds=239))["chosen"] is None
    assert pick([ZEN], es, now=NOW + timedelta(seconds=240))["chosen"] == ZEN
    # retry_after 比默认冷却长时也用 retry_after
    es = [exhausted("opencode-zen-free", t(-60), executor=ZEN, retry_after=7200)]
    assert pick([ZEN], es, now=NOW + timedelta(seconds=3600))["chosen"] is None


def test_retry_after_zero_counts_as_not_given():
    es = [exhausted("opencode-zen-free", t(-60), executor=ZEN, retry_after=0)]
    sel = pick([ZEN], es)
    assert sel["chosen"] is None and sel["earliest_recovery"] == t(-60 + 1800)   # 回到默认 cooldown


def test_retry_after_is_capped_at_30_days():
    es = [exhausted("opencode-zen-free", t(-60), executor=ZEN, retry_after=10**9)]
    assert pick([ZEN], es)["earliest_recovery"] == t(-60 + 30 * 86400)


def test_cooldown_priority_reset_at_over_retry_after_over_default():
    # reset_at 晚于 at：用 reset_at，不看 retry_after
    es = [exhausted("opencode-zen-free", t(-60), executor=ZEN, reset_at=t(600), retry_after=5)]
    assert pick([ZEN], es)["earliest_recovery"] == t(600)
    # reset_at 陈旧：退到 retry_after
    es = [exhausted("opencode-zen-free", t(-60), executor=ZEN, reset_at=t(-60), retry_after=300)]
    assert pick([ZEN], es)["earliest_recovery"] == t(240)
    # 两者都没有：默认 cooldown
    es = [exhausted("opencode-zen-free", t(-60), executor=ZEN)]
    assert pick([ZEN], es)["earliest_recovery"] == t(1740)


def test_cooldown_is_max_over_all_uncleared_exhausted_in_any_order():
    # e1 10:00 带 reset_at=15:00；e2 11:00 没有恢复信息，冷却 1h（到 12:00）。12:30 时仍不可用（e1 说 15:00）
    e1 = exhausted("opencode-go", "2026-10-18T10:00:00Z", reset_at="2026-10-18T15:00:00Z")
    e2 = exhausted("opencode-go", "2026-10-18T11:00:00Z")
    now = datetime(2026, 10, 18, 12, 30, tzinfo=UTC)
    for es in ([e1, e2], [e2, e1]):
        sel = pick([GO], es, now=now)
        assert sel["chosen"] is None and sel["skipped"][0]["detail"] == "opencode-go 冷却到 15:00 UTC"
        assert sel["earliest_recovery"] == "2026-10-18T15:00:00Z"
        assert pick([GO], es, now=datetime(2026, 10, 18, 15, 0, tzinfo=UTC))["chosen"] == GO
    # 一条被 reset 清掉后只看剩下的
    r = reset("opencode-go", "2026-10-18T10:30:00Z")
    assert pick([GO], [e1, e2, r], now=now)["chosen"] == GO       # e1 被清，e2 的冷却 12:00 已过


def test_cooldown_scope_model_only_cools_the_same_model():
    c = config()
    assert c["subscriptions"]["commandcode-goat"]["cooldown_scope"] == "model"
    other = {"backend": "commandcode", "model": "deepseek/other"}
    es = [exhausted("commandcode-goat", t(-60), executor=CC, reset_at=t(3600))]
    sel = pick([CC, other], es, cfg=c)
    assert sel["chosen"] == other
    assert sel["skipped"] == [{"executor": CC, "subscription": "commandcode-goat", "reason": "cooling_down",
                               "detail": "commandcode-goat 的 deepseek/deepseek-v4.1-flash 冷却到 13:00 UTC"}]
    # 缺省 subscription：另一个模型也被冷却
    c["subscriptions"]["commandcode-goat"].pop("cooldown_scope")
    assert pick([other], es, cfg=c)["chosen"] is None
    c["subscriptions"]["commandcode-goat"]["cooldown_scope"] = "subscription"
    assert pick([other], es, cfg=c)["chosen"] is None


def test_cooldown_scope_model_still_shares_window_and_login():
    c = config()
    c["subscriptions"]["commandcode-goat"]["limits"] = [{"window": "5h", "unit": "calls", "max": 100}]
    other = {"backend": "commandcode", "model": "deepseek/other"}
    es = [charge("commandcode-goat", t(-i), executor=CC, tokens=1) for i in range(1, 101)]      # 100 次调用，窗口按额度源算
    sel = pick([other], es, cfg=c)
    assert sel["chosen"] is None and sel["skipped"][0]["reason"] == "window_exhausted"
    assert pick([other], [login("commandcode-goat", t(-5), False)], cfg=c)["skipped"][0]["reason"] == "not_logged_in"


def test_cooldown_scope_model_takes_max_among_same_model_only():
    c = config()
    other = {"backend": "commandcode", "model": "deepseek/other"}
    es = [exhausted("commandcode-goat", t(-60), executor=CC, reset_at=t(100)),
          exhausted("commandcode-goat", t(-30), executor=other, reset_at=t(5000)),
          exhausted("commandcode-goat", t(-20), executor=CC, reset_at=t(400))]
    assert pick([CC], es, cfg=c)["earliest_recovery"] == t(400)
    assert pick([other], es, cfg=c)["earliest_recovery"] == t(5000)


def test_reset_entry_clears_cooling():
    es = [exhausted("opencode-zen-free", t(-60), executor=ZEN), reset("opencode-zen-free", t(-30))]
    assert pick([ZEN], es)["chosen"] == ZEN


def test_window_exhausted_detail_matches_the_documented_wording():
    es = [charge("opencode-go", t(-3600), cost=7.25), charge("opencode-go", t(-1800), cost=5.25)]   # 12.50
    sel = pick([GO, CC], es)
    assert sel["chosen"] == CC
    assert sel["skipped"] == [{"executor": GO, "subscription": "opencode-go", "reason": "window_exhausted",
                               "detail": "opencode-go 5 小时窗口已用 $12.50 / $12"}]


def test_window_at_limit_is_exhausted_and_just_below_is_not():
    below = [charge("opencode-go", t(-60), cost=11.8)]
    assert pick([GO], below)["chosen"] == GO
    at_max = [charge("opencode-go", t(-60), cost=11.8), charge("opencode-go", t(-30), cost=0.2)]
    sel = pick([GO], at_max)
    assert sel["chosen"] is None and sel["skipped"][0]["detail"] == "opencode-go 5 小时窗口已用 $12.00 / $12"


def test_second_and_third_windows_also_bind():
    es = [charge("opencode-go", t(-6 * 3600 - i), cost=1.0) for i in range(30)]   # 5h 之外，7d 内共 $30
    sel = pick([GO], es)
    assert sel["chosen"] is None
    assert sel["skipped"][0]["detail"] == "opencode-go 7 天窗口已用 $30.00 / $30"
    es = [charge("opencode-go", t(-8 * 86400 - i * 60), cost=1.0) for i in range(60)]  # 30 天内共 $60
    assert pick([GO], es)["skipped"][0]["detail"] == "opencode-go 30 天窗口已用 $60.00 / $60"


def test_several_exhausted_windows_are_all_listed_in_config_order():
    es = [charge("opencode-go", t(-60), cost=60)]
    d = pick([GO], es)["skipped"][0]["detail"]
    assert d == ("opencode-go 5 小时窗口已用 $60.00 / $12；opencode-go 7 天窗口已用 $60.00 / $30；"
                 "opencode-go 30 天窗口已用 $60.00 / $60")


def test_window_edge_one_second_before_and_after():
    five_h = 5 * 3600
    edge = [charge("opencode-go", t(-five_h), cost=12)]
    assert pick([GO], edge)["chosen"] == GO                                    # 刚好滑出
    inside = [charge("opencode-go", t(-five_h + 1), cost=12)]
    sel = pick([GO], inside)
    assert sel["chosen"] is None and sel["earliest_recovery"] == t(1)           # 下一秒滑出
    assert pick([GO], inside, now=NOW + timedelta(seconds=1))["chosen"] == GO


def test_future_charge_does_not_count():
    assert pick([GO], [charge("opencode-go", t(1), cost=100)])["chosen"] == GO


def test_limitless_subscription_only_cools_down():
    es = [charge("opencode-zen-free", t(-i), executor=ZEN, cost=0) for i in range(1, 500)]
    assert pick([ZEN], es)["chosen"] == ZEN


def test_calls_and_tokens_units_for_commandcode():
    c = config()
    c["subscriptions"]["commandcode-goat"]["limits"] = [{"window": "5h", "unit": "calls", "max": 100}]
    es = [charge("commandcode-goat", t(-i), executor=CC, tokens=10, calls=1) for i in range(1, 100)]
    assert pick([CC], es, cfg=c)["chosen"] == CC                                # 99 次 < 100
    es.append(charge("commandcode-goat", t(-200), executor=CC, tokens=10))
    sel = pick([CC], es, cfg=c)
    assert sel["skipped"][0]["detail"] == "commandcode-goat 5 小时窗口已用 100 / 100 次调用"
    c["subscriptions"]["commandcode-goat"]["limits"] = [{"window": "7d", "unit": "tokens", "max": 1000}]
    sel = pick([CC], es, cfg=c)
    assert sel["skipped"][0]["detail"] == "commandcode-goat 7 天窗口已用 1000 / 1000 token"


def test_credits_unit_uses_usage_credits_only():
    c = config()
    c["subscriptions"]["commandcode-goat"]["limits"] = [{"window": "5h", "unit": "credits", "max": 2.5}]
    es = [charge("commandcode-goat", t(-60), executor=CC, credits=2.5)]
    assert pick([CC], es, cfg=c)["skipped"][0]["detail"] == "commandcode-goat 5 小时窗口已用 2.5 / 2.5 credits"
    assert pick([CC], [charge("commandcode-goat", t(-60), executor=CC, tokens=10**9)], cfg=c)["chosen"] == CC


def test_unmeasurable_charges_are_not_counted_as_zero_and_are_reported():
    es = [charge("opencode-go", t(-60), cost=11.9),
          charge("opencode-go", t(-50), cost=500, currency="CNY"),
          charge("opencode-go", t(-40), tokens=10**6)]
    sel = pick([GO], es)
    assert sel["chosen"] == GO     # 11.9 < 12：别的币种与缺 cost 的两条没有被当作花费
    assert sel["warnings"] == ["opencode-go 5 小时窗口内有 2 条记账对 usd 不适用（缺对应用量或币种不是 USD），未计入已用量",
                               "opencode-go 7 天窗口内有 2 条记账对 usd 不适用（缺对应用量或币种不是 USD），未计入已用量",
                               "opencode-go 30 天窗口内有 2 条记账对 usd 不适用（缺对应用量或币种不是 USD），未计入已用量"]
    # 能计的那部分照样判满
    es.append(charge("opencode-go", t(-30), cost=0.1))
    assert pick([GO], es)["chosen"] is None


def test_tokens_unit_with_charges_lacking_tokens_warns_instead_of_zero():
    c = config()
    c["subscriptions"]["commandcode-goat"]["limits"] = [{"window": "5h", "unit": "tokens", "max": 100}]
    es = [charge("commandcode-goat", t(-60), executor=CC), charge("commandcode-goat", t(-50), executor=CC, tokens=100)]
    sel = pick([CC], es, cfg=c)
    assert sel["chosen"] is None and sel["skipped"][0]["detail"] == "commandcode-goat 5 小时窗口已用 100 / 100 token"
    assert pick([CC], es[:1], cfg=c)["warnings"] == [
        "commandcode-goat 5 小时窗口内有 1 条记账对 tokens 不适用（缺对应用量或币种不是 USD），未计入已用量"]


def test_precedence_of_skip_reasons_is_fixed():
    # 同时：不在额度源 / 能力不符+未登录+冷却+窗口满 —— 只报第一个命中的
    es = [login("opencode-go", t(-100), False), exhausted("opencode-go", t(-90), reset_at=t(600)),
          charge("opencode-go", t(-80), cost=99)]
    assert pick([GO], es)["skipped"][0]["reason"] == "not_logged_in"
    assert pick([GO], es[1:])["skipped"][0]["reason"] == "cooling_down"
    assert pick([GO], es[2:])["skipped"][0]["reason"] == "window_exhausted"
    assert pick([GO], es, incapable={"opencode:opencode-go/deepseek-v4.1-flash": "不支持只读"})["skipped"][0]["reason"] == "capability_mismatch"


def test_capability_mismatch_from_collection_and_mapping_and_effort_form():
    sel = pick([GO, ZEN], incapable={"opencode:opencode-go/deepseek-v4.1-flash"})
    assert sel["chosen"] == ZEN
    assert sel["skipped"][0] == {"executor": GO, "subscription": "opencode-go", "reason": "capability_mismatch",
                                 "detail": "opencode:opencode-go/deepseek-v4.1-flash 能力不符：不满足本次步骤的要求"}
    sel = pick([{**GO, "effort": "max"}, {**GO, "effort": "low"}], incapable={"opencode:opencode-go/deepseek-v4.1-flash@max": "不支持 max"})
    assert sel["chosen"] == {**GO, "effort": "low"}
    assert sel["skipped"][0]["detail"].endswith("能力不符：不支持 max")


def test_all_unavailable_gives_earliest_recovery_across_cooldown_and_window():
    es = [exhausted("commandcode-goat", t(-600), executor=CC, reset_at=t(7200)),           # 冷却到 14:00
          charge("opencode-go", t(-3600), cost=7), charge("opencode-go", t(-1800), cost=6)]   # 13 ≥ 12，最早的 7 美元 1h 后滑出
    sel = pick([CC, GO], es)
    assert sel["chosen"] is None and sel["subscription"] is None
    assert reasons(sel) == [(CC["model"], "cooling_down"), (GO["model"], "window_exhausted")]
    assert sel["earliest_recovery"] == "2026-10-18T14:00:00Z"        # min(冷却到 14:00, 窗口 16:00 才滑出一笔)


def test_earliest_recovery_is_min_over_candidates():
    es = [exhausted("commandcode-goat", t(-600), executor=CC, reset_at=t(7200)),
          charge("opencode-go", t(-5 * 3600 + 600), cost=13)]        # 10 分钟后滑出
    sel = pick([CC, GO], es)
    assert sel["earliest_recovery"] == t(600)
    es = [exhausted("commandcode-goat", t(-600), executor=CC, reset_at=t(300)),
          charge("opencode-go", t(-5 * 3600 + 600), cost=13)]
    assert pick([CC, GO], es)["earliest_recovery"] == t(300)


def test_candidate_with_two_blockers_recovers_at_the_later_one():
    es = [exhausted("opencode-go", t(-60), reset_at=t(600)),                 # 10 分钟后冷却结束
          charge("opencode-go", t(-5 * 3600 + 3000), cost=13)]               # 50 分钟后窗口才滑出
    sel = pick([GO], es)
    assert sel["skipped"][0]["reason"] == "cooling_down"
    assert sel["earliest_recovery"] == t(3000)
    assert pick([GO], es, now=NOW + timedelta(seconds=3000))["chosen"] == GO


def test_window_recovery_removes_oldest_charges_until_below_limit():
    es = [charge("opencode-go", t(-4 * 3600), cost=5), charge("opencode-go", t(-3 * 3600), cost=5),
          charge("opencode-go", t(-2 * 3600), cost=5)]                       # 15 ≥ 12；去掉最早一笔后 10 < 12
    sel = pick([GO], es)
    assert sel["earliest_recovery"] == t(3600)                                # -4h + 5h
    es.append(charge("opencode-go", t(-1 * 3600), cost=5))                    # 20：要去掉两笔
    assert pick([GO], es)["earliest_recovery"] == t(2 * 3600)


def test_unrecoverable_blockers_give_no_recovery_time():
    es = [login("commandcode-goat", t(-10), False)]
    sel = pick([CC, {"backend": "codex", "model": "x"}], es)
    assert sel["chosen"] is None and sel["earliest_recovery"] is None
    sel = pick([GO], [], incapable=["opencode:opencode-go/deepseek-v4.1-flash"])
    assert sel["chosen"] is None and sel["earliest_recovery"] is None
    # 一个会自己恢复的候选足以给出时间；不会恢复的不拉低也不抬高
    es = [login("commandcode-goat", t(-10), False), exhausted("opencode-zen-free", t(-60), executor=ZEN)]
    sel = pick([CC, ZEN], es)
    assert sel["earliest_recovery"] == t(-60 + 1800)


def test_login_failure_plus_cooldown_never_recovers_by_itself():
    es = [login("opencode-go", t(-10), False), exhausted("opencode-go", t(-5), reset_at=t(60))]
    assert pick([GO], es)["earliest_recovery"] is None


def test_selecting_at_earliest_recovery_succeeds():
    rng = random.Random(11)
    for _ in range(40):
        es = random_entries(rng, 40)
        cands = [ZEN, GO, CC]
        sel = pick(cands, es)
        if sel["chosen"] is not None or sel["earliest_recovery"] is None:
            continue
        again = pick(cands, es, now=X.parse_time(sel["earliest_recovery"]))
        assert again["chosen"] is not None


def test_empty_candidates():
    sel = pick([])
    assert sel == {"chosen": None, "subscription": None, "skipped": [], "earliest_recovery": None, "warnings": []}


def test_fractional_recovery_rounds_up_to_the_second():
    at = NOW - timedelta(hours=5) + timedelta(seconds=10, microseconds=500000)
    es = [charge("opencode-go", at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), cost=13)]
    sel = pick([GO], es)
    assert sel["earliest_recovery"] == t(11)
    assert pick([GO], es, now=X.parse_time(sel["earliest_recovery"]))["chosen"] == GO


def test_detail_clock_shows_date_when_not_today():
    es = [exhausted("commandcode-goat", t(-60), executor=CC, reset_at="2026-10-19T02:30:30Z")]
    assert pick([CC], es)["skipped"][0]["detail"] == "commandcode-goat 的 deepseek/deepseek-v4.1-flash 冷却到 10-19 02:31 UTC"


def test_clock_rounding_boundaries():
    """整分（xx:xx:00）两个方向结果相同；xx:xx:59 向上进一分钟、向下不进。"""
    now = datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc)
    exact = datetime(2026, 10, 18, 4, 17, 0, tzinfo=timezone.utc)
    assert X._clock(exact, now, future=True) == X._clock(exact, now, future=False) == "04:17 UTC"
    late = datetime(2026, 10, 18, 4, 17, 59, tzinfo=timezone.utc)
    assert X._clock(late, now, future=True) == "04:18 UTC"
    assert X._clock(late, now, future=False) == "04:17 UTC"
    edge = datetime(2026, 10, 18, 23, 59, 59, tzinfo=timezone.utc)   # 向上跨日要带月日
    assert X._clock(edge, now, future=True) == "10-19 00:00 UTC"
    assert X._clock(edge, now, future=False) == "23:59 UTC"


def test_need_is_validated_and_now_must_be_aware():
    with pytest.raises(X.ExecutorsError):
        pick([ZEN], need={"read_only": True, "efort": "high"})
    with pytest.raises(X.ExecutorsError):
        X.select([ZEN], config(), X.fold([]), datetime(2026, 10, 18, 12), NEED)
    assert pick([ZEN], need={"read_only": True, "effort": "high"})["chosen"] == ZEN
    assert pick([ZEN], need={})["chosen"] == ZEN


def test_bad_candidate_raises():
    with pytest.raises(X.ExecutorsError):
        pick([{"backend": "opencode"}])


def test_select_is_deterministic_and_independent_of_ledger_order():
    rng = random.Random(3)
    for _ in range(30):
        es = random_entries(rng, 60)
        cands = [ZEN, GO, CC, {**GO, "effort": "high"}]
        base = pick(cands, es)
        assert pick(cands, es) == base
        shuffled = es[:]
        rng.shuffle(shuffled)
        assert pick(cands, shuffled) == base
        cfg2 = config()
        cfg2["subscriptions"] = dict(reversed(list(cfg2["subscriptions"].items())))   # 字典顺序不影响
        assert pick(cands, es, cfg=cfg2) == base


def test_select_does_not_mutate_inputs_and_result_is_json():
    c, es = config(), [charge("opencode-go", t(-60), cost=99), login("commandcode-goat", t(-5), False, "x")]
    cands = [GO, CC, ZEN]
    before = copy.deepcopy((c, es, cands))
    sel = X.select(cands, c, X.fold(es), NOW, NEED)
    assert (c, es, cands) == before
    json.dumps(sel)
    sel["chosen"]["model"] = "tampered"     # 返回的是副本，不污染候选
    assert cands == before[2]


def test_skipped_items_fit_the_event_schema():
    es = [charge("opencode-go", t(-60), cost=99), login("commandcode-goat", t(-5), False)]
    sel = pick([{"backend": "x", "model": "y"}, GO, CC, ZEN], es, incapable={})
    payload = {"executor": sel["chosen"], "subscription": sel["subscription"], "skipped": sel["skipped"]}
    assert types.validate("event#/$defs/p_executor_selected", payload) == []
    assert {s["reason"] for s in sel["skipped"]} == {"not_in_any_subscription", "window_exhausted", "not_logged_in"}


# ================================================================ compact

def random_entries(rng, n, span_days=40):
    subs = {"opencode-zen-free": ZEN, "opencode-go": GO, "commandcode-goat": CC}
    out = []
    for _ in range(n):
        sub = rng.choice(list(subs))
        ex = subs[sub]
        at = t(-rng.randrange(0, span_days * 86400, 7))
        kind = rng.choices(["charge", "exhausted", "login", "reset"], [10, 2, 2, 1])[0]
        if kind == "charge":
            e = rng.choice([
                charge(sub, at, executor=ex, cost=rng.choice([0, 0.5, 1.25, 3, 7]), tokens=rng.randrange(1, 10**6)),
                charge(sub, at, executor=ex, tokens=rng.randrange(1, 10**6)),
                charge(sub, at, executor=ex, cost=2, currency="CNY"),
                charge(sub, at, executor=ex),
            ])
        elif kind == "exhausted":
            ex2 = rng.choice([ex, {**ex, "model": ex["model"] + "-b"}]) if sub == "commandcode-goat" else ex
            e = exhausted(sub, at, executor=ex2, reset_at=rng.choice([None, t(rng.randrange(-100000, 100000))]),
                          retry_after=rng.choice([None, None, 0, rng.randrange(1, 200000)]))
        elif kind == "login":
            e = login(sub, at, rng.random() < 0.5)
        else:
            e = reset(sub, at)
        out.append(e)
    return out


def test_compact_keeps_only_what_can_still_matter():
    cfg = config()
    keep = X.keep_windows(cfg)
    assert keep == {"opencode-zen-free": 0, "opencode-go": 30 * 86400, "commandcode-goat": 0}
    es = [
        charge("opencode-go", t(-31 * 86400), cost=1),        # 滑出最长窗口：丢
        charge("opencode-go", t(-29 * 86400), cost=1),        # 窗口内：留
        charge("opencode-go", t(+100), cost=1),               # 未来：留
        charge("opencode-zen-free", t(-5), executor=ZEN, cost=0),   # 无 limits：丢
        exhausted("commandcode-goat", t(-7200), executor=CC),       # 被取代：丢
        exhausted("commandcode-goat", t(-3600), executor=CC),       # 最近一次：留
        exhausted("opencode-go", t(-3000)),                          # 被之后的 reset 清掉：丢
        reset("opencode-go", t(-2000)),                              # 没有可清对象：丢
        login("opencode-go", t(-900), False),                        # 被之后的成功登录覆盖：丢
        login("opencode-go", t(-800), True),                         # 成功等价于没有记录：丢
        login("commandcode-goat", t(-700), False, "x"),              # 最近一次失败：留
    ]
    got = X.compact(es, NOW, keep)
    assert got == [es[1], es[2], es[5], es[10]]


def test_compact_unknown_subscription_keeps_charges_and_scalar_keep():
    es = [charge("mystery", t(-100 * 86400), cost=1), charge("opencode-go", t(-100), cost=1)]
    assert X.compact(es, NOW, {"opencode-go": 60}) == [es[0]]
    assert X.compact(es, NOW, 3600) == [es[1]]


def test_compact_preserves_order_and_does_not_mutate():
    es = [charge("opencode-go", t(-i), cost=1) for i in (50, 10, 30)]
    before = copy.deepcopy(es)
    got = X.compact(es, NOW, 3600)
    assert got == es and es == before and got[0] is not es[0]


def test_compact_never_changes_what_select_decides_now_or_later():
    cfg = config()
    keep = X.keep_windows(cfg)
    rng = random.Random(99)
    for i in range(120):
        es = random_entries(rng, rng.randrange(1, 150), span_days=40 if i % 2 else 2)   # 偶数轮压在 2 天内，更容易触顶
        small = X.compact(es, NOW, keep)
        assert len(small) <= len(es)
        full_state, small_state = X.fold(es), X.fold(small)
        for later in (0, 1, 600, 3600, 5 * 3600, 86400, 8 * 86400, 31 * 86400):
            now = NOW + timedelta(seconds=later)
            for cands in ([ZEN, GO, CC], [CC, GO], [GO], [ZEN]):
                a = X.select(cands, cfg, full_state, now, NEED)
                b = X.select(cands, cfg, small_state, now, NEED)
                # 对已丢弃的账目只影响"警告"（无限期 charge 不再计数）：决定与理由必须一致
                assert (a["chosen"], a["subscription"], a["skipped"], a["earliest_recovery"]) == \
                       (b["chosen"], b["subscription"], b["skipped"], b["earliest_recovery"])


def test_compact_exhausted_keeps_exactly_the_non_dominated_ones():
    cool_old = exhausted("opencode-go", t(-7200))                              # 到期点 = at + 未知 cooldown
    cool_new = exhausted("opencode-go", t(-3600))                              # 压过 cool_old
    fixed_far = exhausted("opencode-go", t(-7200), reset_at=t(5 * 86400))      # 固定到期点；cool 不一定压得过
    fixed_near = exhausted("opencode-go", t(-5000), reset_at=t(3600))          # 被 fixed_far 压过
    fixed_ra = exhausted("opencode-go", t(-3000), retry_after=100)             # retry_after 到期点 = -2900，被 fixed_near 压过
    expired_fixed = exhausted("opencode-go", t(-9000), reset_at=t(-10))        # 已过期
    expired_cool = exhausted("opencode-go", t(-400 * 86400))                   # at + 366d 也已过期
    other_model = exhausted("opencode-go", t(-100), executor={**GO, "model": "opencode-go/other"})   # 不同模型各算各的
    es = [cool_old, cool_new, fixed_far, fixed_near, fixed_ra, expired_fixed, expired_cool, other_model]
    got = X.compact(es, NOW, 10**9)
    assert got == [cool_new, fixed_far, other_model]
    # 一条被 reset 清掉的不留，且 reset 本身也不留
    assert X.compact([cool_old, reset("opencode-go", t(-3600))], NOW, 10**9) == []
    # 同一条重复写了两遍：只留一条
    assert X.compact([cool_new, dict(cool_new)], NOW, 10**9) == [cool_new]


def test_past_moments_round_down_and_future_moments_round_up():
    """2026-10-19 executor-polish：已发生的时刻向下取整（04:17:33 → 04:17，不显示成还没到的未来时刻）；
    冷却到期这类未来时刻仍向上取整（按显示的时刻恢复不会早一步）。"""
    es = [login("opencode-zen-free", "2026-10-18T11:58:33Z", False)]
    assert pick([ZEN], es)["skipped"][0]["detail"] == "opencode-zen-free 未登录：最近一次登录检查失败（11:58 UTC）"
    es = [exhausted("opencode-zen-free", "2026-10-18T11:58:33Z", executor=ZEN, retry_after=90)]
    # 11:58:33 + 90 秒 = 12:00:03，向上取整到 12:01
    assert pick([ZEN], es)["skipped"][0]["detail"] == "opencode-zen-free 冷却到 12:01 UTC"


def test_past_moment_on_another_day_carries_the_date():
    """不是当天的时刻带月日（已发生的也一样）；当天的未来时刻只写 HH:MM。"""
    es = [login("opencode-zen-free", "2026-10-16T09:01:40Z", False)]
    assert "（10-16 09:01 UTC）" in pick([ZEN], es)["skipped"][0]["detail"]

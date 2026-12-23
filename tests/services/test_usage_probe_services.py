"""usage-probe 的 services 侧（2026-10-19）：executors check 探测用量并记 snapshot（失败只报告不写账本）；
status 显示最近一次快照（窗口百分比、重置时间、查询时间、是否过期）；Picker 在选择前对快照过期的额度源探测一次
（同运行不并发、失败只告警按原规则选、成功写账本供其他运行复用）；simulate 缺省不探测。假后端，不做真实调用。"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from pulseloop.kernel import executors as X
from pulseloop.kernel.ledger import check_entry
from pulseloop.runtime import ledger_io
from pulseloop.services import executor_run
from pulseloop.services import executors as S
from pulseloop.services.simulate import simulate

pytestmark = pytest.mark.fast_contract

NOW = datetime(2026, 10, 19, 12, 0, 0, tzinfo=timezone.utc)
CC = {"backend": "commandcode", "model": "deepseek/x"}
OC = {"backend": "opencode", "model": "opencode/y"}
CONFIG = {
    "schema": "pulseloop.executors/1",
    "subscriptions": {
        "cc": {"backend": "commandcode", "models": ["deepseek/*"], "cooldown": "1h",
               "probe": {"every": "30m", "threshold_pct": 95}},
        "oc": {"backend": "opencode", "models": ["opencode/*"]},
    },
    "pools": {"p": [CC, OC]},
}
QUOTA_OK = {"ok": True, "plan": "GOAT Plan", "active": True, "credits_used_pct": 0.0,
            "requests_this_period": 56, "days_to_renew": 28,
            "windows": [{"window": "5h", "used_pct": 12.0, "resets_at": None},
                        {"window": "7d", "used_pct": 40.0, "resets_at": "2026-10-25T16:00:00Z"}],
            "version": "1.84.0", "message": "GOAT Plan，生效中"}


def run(coro):
    return asyncio.run(coro)


class ProbeBackend:
    """带 quota_status 的假后端：记录调用次数，回答可配。"""

    def __init__(self, quota=None):
        self.quota = quota if quota is not None else QUOTA_OK
        self.quota_calls = 0

    async def auth_status(self, env, models=None):
        return {"ok": True, "account": None, "message": "已登录"}

    async def quota_status(self, env):
        self.quota_calls += 1
        if isinstance(self.quota, BaseException):
            raise self.quota
        if callable(self.quota):
            return self.quota()
        return self.quota


class AuthOnlyBackend:
    async def auth_status(self, env, models=None):
        return {"ok": True, "account": None, "message": "已登录"}


def loader(**backends):
    def load(name):
        if name not in backends:
            raise S.support.RuntimeFailure("provider_error", f"插件未安装：{name}")
        return backends[name]
    return load


@pytest.fixture
def env(tmp_path):
    config = tmp_path / "executors.json"
    config.write_text(json.dumps(CONFIG), encoding="utf-8")
    return {"config_path": config, "ledger": tmp_path / "quota" / "ledger.jsonl", "now": NOW}


def clock():
    return X.iso(NOW)


def entries(path):
    return run(ledger_io.read_entries(path)).entries if path.exists() else []


# ---------------------------------------------------------------- executors check

def test_check_probes_quota_and_appends_a_snapshot(env):
    cc = ProbeBackend()
    out = run(S.check(**env, load_backend=loader(opencode=AuthOnlyBackend(), commandcode=cc)))
    assert out.status == "success" and cc.quota_calls == 1
    snaps = [e for e in entries(env["ledger"]) if e["kind"] == "snapshot"]
    [snap] = snaps
    assert check_entry(snap) == []
    assert snap["subscription"] == "cc" and snap["source"] == "usage_probe" and snap["at"] == X.iso(NOW)
    assert snap["windows"] == [{"window": "5h", "used_pct": 12.0},
                               {"window": "7d", "used_pct": 40.0, "resets_at": "2026-10-25T16:00:00Z"}]
    assert snap["credits_used_pct"] == 0.0 and snap["requests_this_period"] == 56
    assert "tester" not in json.dumps(out.data) and "GOAT Plan，生效中" not in json.dumps(snaps)
    item = next(r for r in out.data["results"] if r["subscription"] == "cc")
    assert item["snapshot"]["windows"][1]["resets_at"] == "2026-10-25T16:00:00Z"
    assert any("探测了 cc 的 /usage：5 小时 12%，每周 40%；月度 credits 0%（已记账）" in l for l in out.data["lines"])
    # 没实现 quota_status 的后端（opencode 假）不探测也不报错
    assert all("oc" not in l or "探测" not in l for l in out.data["lines"])


def test_check_probe_failure_is_reported_without_writing_the_ledger(env):
    bad = ProbeBackend({"ok": False, "message": "解析不了 /usage 输出（command-code 1.84.0）：没找到 USAGE"})
    out = run(S.check(**env, load_backend=loader(opencode=AuthOnlyBackend(), commandcode=bad)))
    assert out.status == "success"
    item = next(r for r in out.data["results"] if r["subscription"] == "cc")
    assert item["ok"] is True and item["probe"]["ok"] is False and "解析不了" in item["probe"]["message"]
    assert any("用量探测失败（不写账本）" in l for l in out.data["lines"])
    assert [e["kind"] for e in entries(env["ledger"])] == ["login", "login"]   # 只有 login，没有 snapshot


def test_check_survives_a_probe_that_raises(env):
    out = run(S.check(**env, load_backend=loader(opencode=AuthOnlyBackend(),
                                                 commandcode=ProbeBackend(RuntimeError("boom")))))
    assert out.status == "success"
    assert any("额度探测出错：RuntimeError" in l for l in out.data["lines"])
    assert not any(e["kind"] == "snapshot" for e in entries(env["ledger"]))


# ---------------------------------------------------------------- executors status

def snap_entry(minutes_ago, windows, sub="cc", **kw):
    return {"schema": "pulseloop.ledger/1", "kind": "snapshot",
            "at": X.iso(NOW - timedelta(minutes=minutes_ago)), "subscription": sub,
            "source": "usage_probe", "windows": windows, **kw}


def seed(env, *items):
    async def go():
        for e in items:
            await ledger_io.append(env["ledger"], e)
    run(go())


def test_status_shows_the_latest_snapshot_with_stale_flag(env):
    seed(env, snap_entry(10, [{"window": "5h", "used_pct": 12.0},
                              {"window": "7d", "used_pct": 40.0, "resets_at": "2026-10-25T16:00:00Z"}],
                         credits_used_pct=0.0, requests_this_period=56),
         snap_entry(80, [{"window": "5h", "used_pct": 99.0}]),        # 更旧的被取代，不显示
         snap_entry(10, [{"window": "5h", "used_pct": 1.0}], sub="oc"))
    out = run(S.status(**env))
    subs = {s["id"]: s for s in out.data["subscriptions"]}
    cc, oc = subs["cc"], subs["oc"]
    assert cc["snapshot"]["at"] == X.iso(NOW - timedelta(minutes=10)) and cc["snapshot"]["stale"] is False
    assert [w["window"] for w in cc["snapshot"]["windows"]] == ["5h", "7d"]
    assert "最近一次 /usage 探测（11:50 UTC）：5 小时窗口 12%、每周窗口 40%（10-25 16:00 UTC 重置）" in cc["snapshot"]["text"]
    assert "月度 credits 已用 0%，本期 56 次请求" in cc["snapshot"]["text"]
    # oc 没配 probe：快照只展示、不谈过期
    assert oc["snapshot"]["stale"] is False and "已过期" not in oc["snapshot"]["text"]


def test_status_marks_a_snapshot_stale_once_older_than_probe_every(env):
    seed(env, snap_entry(45, [{"window": "5h", "used_pct": 12.0}]))
    cc = {s["id"]: s for s in run(S.status(**env)).data["subscriptions"]}["cc"]
    assert cc["snapshot"]["stale"] is True and "已过期：超过探测间隔 30m" in cc["snapshot"]["text"]


# ---------------------------------------------------------------- Picker 探测

def picker(env, backend, **kw):
    return executor_run.Picker(CONFIG, ledger=env["ledger"], clock=clock,
                               probe_backend=loader(commandcode=backend, opencode=AuthOnlyBackend()), **kw)


def test_picker_probes_a_stale_subscription_before_selecting_and_records_the_snapshot(env):
    cc = ProbeBackend()
    p = picker(env, cc)
    out = run(p.choose([CC, OC], read_only=False))
    assert out["chosen"] == CC and cc.quota_calls == 1
    assert any("探测了 cc 的 /usage：5 小时 12%，每周 40%；月度 credits 0%" in w for w in out["warnings"])
    assert [e["kind"] for e in entries(env["ledger"])] == ["snapshot"]
    # 快照新鲜：同一个 Picker 再选不再探测
    out2 = run(p.choose([CC, OC], read_only=False))
    assert out2["chosen"] == CC and cc.quota_calls == 1


def test_picker_reuses_a_snapshot_written_by_another_run(env):
    cc = ProbeBackend()
    run(picker(env, cc).choose([CC, OC], read_only=False))
    assert cc.quota_calls == 1

    class Exploding(ProbeBackend):
        async def quota_status(self, env):
            raise AssertionError("不该再探测")

    out = run(picker(env, Exploding()).choose([CC, OC], read_only=False))   # 另一个"运行"：新 Picker
    assert out["chosen"] == CC and out["warnings"] == []


def test_picker_probe_result_over_threshold_skips_the_subscription(env):
    hot = dict(QUOTA_OK, windows=[{"window": "5h", "used_pct": 97.0, "resets_at": "2026-10-19T13:00:00Z"}])
    out = run(picker(env, ProbeBackend(hot)).choose([CC, OC], read_only=False))
    assert out["chosen"] == OC
    [skip] = out["skipped"]
    assert skip["reason"] == "window_exhausted" and skip["subscription"] == "cc"
    assert "cc 5 小时窗口已用 97%（/usage 12:00 UTC 探测）" == skip["detail"]


def test_picker_probe_failure_only_warns_and_backs_off_by_probe_every_then_retries(env):
    now = [NOW]
    cc = ProbeBackend({"ok": False, "message": "探测失败：超时"})
    p = executor_run.Picker(CONFIG, ledger=env["ledger"], clock=lambda: X.iso(now[0]),
                            probe_backend=loader(commandcode=cc, opencode=AuthOnlyBackend()))
    out = run(p.choose([CC, OC], read_only=False))
    assert out["chosen"] == CC      # 探测失败按原有规则选（账本里没有阻碍）
    assert any("探测 cc 的用量失败（按账本原有规则继续选）：探测失败：超时" in w for w in out["warnings"])
    now[0] = NOW + timedelta(minutes=29)
    run(p.choose([CC, OC], read_only=False))
    assert cc.quota_calls == 1      # probe.every(30m) 之内退避，不重探
    now[0] = NOW + timedelta(minutes=31)
    run(p.choose([CC, OC], read_only=False))
    assert cc.quota_calls == 2      # 退避期过了再试
    assert not entries(env["ledger"])
    cc.quota = QUOTA_OK             # 后端恢复：下一次退避期过后探测成功，写账本
    now[0] = NOW + timedelta(minutes=70)
    out = run(p.choose([CC, OC], read_only=False))
    assert cc.quota_calls == 3 and [e["kind"] for e in entries(env["ledger"])] == ["snapshot"]
    assert any("探测了 cc 的 /usage" in w for w in out["warnings"])


def test_picker_probes_lazily_in_candidate_order(env):
    config = {"schema": "pulseloop.executors/1",
              "subscriptions": {"cc": CONFIG["subscriptions"]["cc"],
                                "oc": {"backend": "opencode", "models": ["opencode/*"],
                                       "probe": {"every": "30m", "threshold_pct": 95}}}}
    a, b = ProbeBackend(), ProbeBackend()

    def mk():
        return executor_run.Picker(config, ledger=env["ledger"], clock=clock,
                                   probe_backend=loader(commandcode=a, opencode=b))
    out = run(mk().choose([CC, OC], read_only=False))
    assert out["chosen"] == CC and (a.quota_calls, b.quota_calls) == (1, 0)    # 已选中 cc，排在后面的 oc 不探测
    env["ledger"].unlink()
    a.quota = dict(QUOTA_OK, windows=[{"window": "5h", "used_pct": 97.0, "resets_at": "2026-10-19T13:00:00Z"}])
    out = run(mk().choose([CC, OC], read_only=False))
    assert out["chosen"] == OC and (a.quota_calls, b.quota_calls) == (2, 1)    # cc 过阈值选不上，才轮到探测 oc


def test_picker_reprobes_when_a_hot_window_has_already_reset(env):
    seed(env, snap_entry(5, [{"window": "5h", "used_pct": 97.0, "resets_at": X.iso(NOW - timedelta(minutes=1))}]))
    cc = ProbeBackend()
    out = run(picker(env, cc).choose([CC, OC], read_only=False))
    assert cc.quota_calls == 1 and out["chosen"] == CC      # 快照没过期但说的是过去：重新探测，不拿它跳过


def test_none_prompt_carries_probe_warnings(env):
    seed(env, snap_entry(5, [{"window": "5h", "used_pct": 99.0, "resets_at": "2026-10-19T13:00:00Z"}]))
    sel = run(picker(env, ProbeBackend()).choose([CC], read_only=False))
    assert sel["chosen"] is None
    sel["warnings"].append("探测 cc 的用量失败（按账本原有规则继续选）：超时")
    prompt = executor_run.none_prompt("implement", sel)
    assert "另：探测 cc 的用量失败" in prompt and "cc 5 小时窗口已用 99%" in prompt
    assert "另：" not in executor_run.none_prompt("implement", {**sel, "warnings": []})


def test_progress_note_line_is_truncated():
    from pulseloop.kernel import events as E
    from pulseloop.services.progress import event_lines
    ev = E.node_progress(run_id="r", ts="2026-10-19T12:00:00Z", round=1, branch="main", node="n", attempt=1,
                         note="探测" + "很长" * 400)
    ev = {**ev, "seq": 3}
    [line] = event_lines(ev)
    assert line.startswith("[3] n：探测") and len(line) <= 310 and line.endswith("…")


def test_picker_probes_only_once_under_concurrency(env):
    slow = ProbeBackend(lambda: (time_sleep(), QUOTA_OK)[1])
    p = picker(env, slow)

    async def both():
        return await asyncio.gather(p.choose([CC, OC], read_only=False), p.choose([CC], read_only=False))

    first, second = run(both())
    assert slow.quota_calls == 1 and first["chosen"] == CC and second["chosen"] == CC


def time_sleep():
    import time
    time.sleep(0.2)


def test_picker_without_probe_backend_never_probes(env):
    p = executor_run.Picker(CONFIG, ledger=env["ledger"], clock=clock)   # simulate / 测试的缺省
    out = run(p.choose([CC, OC], read_only=False))
    assert out["chosen"] == CC and out["warnings"] == [] and not entries(env["ledger"])


def test_picker_probe_of_backend_without_quota_status_is_skipped(env):
    p = picker(env, AuthOnlyBackend())   # commandcode 名下挂了一个没有 quota_status 的假后端
    out = run(p.choose([CC, OC], read_only=False))
    assert out["chosen"] == CC and not any("探测" in w for w in out["warnings"])


# ---------------------------------------------------------------- simulate 不做真实探测

SIM_LOOP = {"schema": "pulseloop.loop/2", "name": "probe_sim",
            "nodes": {"implement": {"kind": "agent", "params": {"task": "t", "executors": [CC, OC],
                                                                "pool": "p", "write_paths": ["src/"]}}},
            "edges": []}


def test_simulate_never_probes_for_real():
    calls = []

    def fake_loader(name):
        calls.append(name)
        return ProbeBackend()

    out = run(simulate(SIM_LOOP, executors=CONFIG))          # 缺省 quota_probe=None：连加载器都不碰
    assert out.status == "success" and calls == []
    out = run(simulate(SIM_LOOP, executors=CONFIG, quota_probe=fake_loader))   # 注入假的才探测
    assert out.status == "success" and calls == ["commandcode"]


# ---------------------------------------------------------------- 真跑接入（假后端执行，探测走注入的假 quota_status）

@pytest.mark.integration
def test_run_probes_before_first_attempt_and_the_line_is_in_progress(tmp_path, repo, write_loop, monkeypatch):
    from tests.services.services_helpers import ROOT, check_pass, read_events
    from pulseloop.services.progress import progress
    from pulseloop.services.run import RunOptions, run as run_service

    monkeypatch.setenv("PULSELOOP_OPENCODE", str(ROOT / "tests/runtime/fake_opencode.py"))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "oc-home"))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(tmp_path / "quota" / "ledger.jsonl"))
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(tmp_path / "executors.json"))
    free = {"backend": "opencode", "model": "opencode/a-free"}
    config = {"schema": "pulseloop.executors/1",
              "subscriptions": {"zen": {"backend": "opencode", "models": ["opencode/*-free"], "cooldown": "30m",
                                        "probe": {"every": "30m", "threshold_pct": 95}}}}
    (tmp_path / "executors.json").write_text(json.dumps(config))
    cc = ProbeBackend()
    monkeypatch.setattr(executor_run, "load_backend", loader(opencode=cc))   # 探测用假后端；节点执行仍走假 opencode
    loop = {"schema": "pulseloop.loop/2", "name": "probe_run",
            "nodes": {"implement": {"kind": "agent", "params": {"task": "做事", "executors": [free], "pool": "cheap",
                                                                "write_paths": ["src/"]}},
                      "tests": {"kind": "check", "params": check_pass()}},
            "edges": [{"from": "implement", "to": "tests"}]}
    out = run(run_service(write_loop(loop),
                          RunOptions(repo=tmp_path / "repo", run_root=tmp_path / "pl", run_id="r1"), clock=clock))
    assert out.status == "success" and cc.quota_calls == 1
    snaps = [e for e in entries(tmp_path / "quota" / "ledger.jsonl") if e["kind"] == "snapshot"]
    assert len(snaps) == 1 and snaps[0]["subscription"] == "zen" and check_entry(snaps[0]) == []
    lines = progress(out.run_dir)["lines"]
    assert any("探测了 zen 的 /usage：5 小时 12%，每周 40%；月度 credits 0%" in line for line in lines)
    sel = next(e for e in read_events(out.run_dir) if e["type"] == "executor_selected")
    assert sel["payload"]["executor"] == free and sel["payload"]["subscription"] == "zen"


@pytest.mark.integration
def test_run_pauses_with_probe_detail_when_the_only_candidate_is_over_threshold(tmp_path, repo, write_loop, monkeypatch):
    from tests.services.services_helpers import ROOT, check_pass, read_events
    from pulseloop.services.run import RunOptions, run as run_service

    monkeypatch.setenv("PULSELOOP_OPENCODE", str(ROOT / "tests/runtime/fake_opencode.py"))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "oc-home"))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(tmp_path / "quota" / "ledger.jsonl"))
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(tmp_path / "executors.json"))
    free = {"backend": "opencode", "model": "opencode/a-free"}
    config = {"schema": "pulseloop.executors/1",
              "subscriptions": {"zen": {"backend": "opencode", "models": ["opencode/*-free"], "cooldown": "30m",
                                        "probe": {"every": "30m", "threshold_pct": 95}}}}
    (tmp_path / "executors.json").write_text(json.dumps(config))
    hot = dict(QUOTA_OK, windows=[{"window": "5h", "used_pct": 97.0, "resets_at": "2026-10-19T13:00:00Z"}])
    monkeypatch.setattr(executor_run, "load_backend", loader(opencode=ProbeBackend(hot)))
    loop = {"schema": "pulseloop.loop/2", "name": "probe_run",
            "nodes": {"implement": {"kind": "agent", "params": {"task": "做事", "executors": [free], "pool": "cheap",
                                                                "write_paths": ["src/"]}},
                      "tests": {"kind": "check", "params": check_pass()}},
            "edges": [{"from": "implement", "to": "tests"}]}
    out = run(run_service(write_loop(loop),
                          RunOptions(repo=tmp_path / "repo", run_root=tmp_path / "pl", run_id="r1"), clock=clock))
    assert out.status == "paused" and out.pause["reason"] == "budget_exceeded"
    assert "zen 5 小时窗口已用 97%（/usage 12:00 UTC 探测）" in out.pause["prompt"]
    # 快照在 12:30:00 仍新鲜，恢复时刻取下一个整秒；窗口 13:00 重置另写。
    assert "最早 2026-10-19 12:31 UTC 恢复" in out.pause["prompt"]
    assert "额度窗口 2026-10-19 13:00 UTC 重置" in out.pause["prompt"]
    recovery = out.pause["earliest_recovery"]
    assert recovery == "2026-10-19T12:30:01Z"
    recorded = X.fold(entries(tmp_path / "quota" / "ledger.jsonl"))
    assert X.select([free], config, recorded, X.parse_time(recovery), {})["chosen"] == free
    assert not [e for e in read_events(out.run_dir) if e["type"] == "node_started"]   # 没跑任何节点

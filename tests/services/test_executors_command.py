"""services/executors：executors 命令的四个用例。配置与账本都指向 tmp_path，时间显式传入，后端用假对象。

守住的行为：status 与 pick 纯读（不建账本、不改账本）；check 每个额度源追加一条 login 且只交最少的环境；
reset 追加 by=human 的 reset 并真的让调度重新可用；失败路径不写账本；MCP 路径拒绝 reset。
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pulseloop.kernel import executors as X
from pulseloop.runtime import ledger_io
from pulseloop.services import executors as S

pytestmark = pytest.mark.fast_contract

NOW = datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc)
FREE = {"backend": "opencode", "model": "opencode/deepseek-v4.1-flash-free"}
GO = {"backend": "opencode", "model": "opencode-go/deepseek-v4.1-flash"}
CC = {"backend": "commandcode", "model": "deepseek/deepseek-v4.1-flash"}
CONFIG = {
    "schema": "pulseloop.executors/1",
    "subscriptions": {
        "zen-free": {"backend": "opencode", "models": ["opencode/*-free"], "cooldown": "30m"},
        "go": {"backend": "opencode", "models": ["opencode-go/*"], "cooldown": "1h",
               "limits": [{"window": "5h", "unit": "usd", "max": 12}, {"window": "7d", "unit": "usd", "max": 30}]},
        "cc": {"backend": "commandcode", "models": ["deepseek/*"], "cooldown": "1h", "cooldown_scope": "model",
               "limits": [{"window": "5h", "unit": "calls", "max": 100}]},
    },
    "pools": {"cheap": [FREE, GO, CC], "judge": [{**CC, "effort": "high"}, GO]},
}


@pytest.fixture
def env(tmp_path):
    config = tmp_path / "executors.json"
    config.write_text(json.dumps(CONFIG), encoding="utf-8")
    return {"config_path": config, "ledger": tmp_path / "quota" / "ledger.jsonl", "now": NOW}


def run(coro):
    return asyncio.run(coro)


def at(minutes_ago):
    return X.iso(NOW.replace(microsecond=0) - timedelta(minutes=minutes_ago))


def put(env, *entries):
    async def go():
        for e in entries:
            await ledger_io.append(env["ledger"], {"schema": "pulseloop.ledger/1", **e})
    run(go())


def charge(sub, executor, minutes_ago, **usage):
    return {"kind": "charge", "at": at(minutes_ago), "subscription": sub, "executor": executor, "usage": usage, "calls": 1}


def exhausted(sub, executor, minutes_ago, **more):
    return {"kind": "exhausted", "at": at(minutes_ago), "subscription": sub, "executor": executor,
            "message_digest": "sha256:" + "0" * 64, **more}


def snapshot(env):
    p = env["ledger"]
    return p.read_bytes() if p.exists() else None


# ---------------------------------------------------------------- status

def test_status_without_config_is_ok_and_creates_nothing(tmp_path):
    out = run(S.status(config_path=tmp_path / "none.json", ledger=tmp_path / "q" / "l.jsonl", now=NOW))
    assert out.status == "success" and out.data["configured"] is False and out.data["subscriptions"] == []
    assert "executors.example.json" in out.data["lines"][0]
    assert not (tmp_path / "q").exists()


def test_status_reports_login_windows_cooldown_and_last_exhausted(env):
    put(env,
        {"kind": "login", "at": at(90), "subscription": "go", "ok": True, "message": "已登录 OpenCode Go"},
        charge("go", GO, 60, cost=3.2, currency="USD"), charge("go", GO, 600, cost=5, currency="USD"),   # 第二条在 5h 窗外、7d 窗内
        charge("cc", CC, 10, tokens=500),
        exhausted("go", GO, 20, retry_after_seconds=3600),
        exhausted("cc", CC, 5), exhausted("cc", {**CC, "model": "deepseek/other"}, 400))
    before = snapshot(env)
    out = run(S.status(**env))
    assert snapshot(env) == before                          # 纯读
    subs = {s["id"]: s for s in out.data["subscriptions"]}
    assert set(subs) == {"zen-free", "go", "cc"}
    go = subs["go"]
    assert go["login"] == {"ok": True, "at": at(90), "message": "已登录 OpenCode Go"}
    assert [(l["window"], l["used"], l["max"]) for l in go["limits"]] == [("5h", 3.2, 12.0), ("7d", 8.2, 30.0)]
    assert go["cooldown"] == [{"scope": "subscription", "until": at(-40)}]       # 20 分钟前 + 1h
    assert go["last_exhausted"] == at(20)
    cc = subs["cc"]
    assert cc["limits"][0]["used"] == 1.0 and cc["limits"][0]["text"] == "5h 窗口已用 1 / 100 次调用"
    assert cc["cooldown"] == [{"scope": "model", "backend": "commandcode", "model": "deepseek/deepseek-v4.1-flash", "until": at(-55)}]
    assert cc["last_exhausted"] == at(5)
    assert subs["zen-free"]["login"] is None and subs["zen-free"]["cooldown"] == [] and subs["zen-free"]["last_exhausted"] is None
    text = "\n".join(out.data["lines"])
    assert "go（opencode：opencode-go/*）：登录正常" in text and "5h 窗口已用 $3.20 / $12" in text
    assert "最近一次额度用完" in text and "登录未检查" in text


def test_status_shows_failed_login_and_reset_clears_the_cooldown_but_not_the_last_time(env):
    put(env, {"kind": "login", "at": at(30), "subscription": "go", "ok": False, "message": "未登录"},
        exhausted("go", GO, 20, retry_after_seconds=3600), {"kind": "reset", "at": at(10), "subscription": "go", "by": "human"})
    go = {s["id"]: s for s in run(S.status(**env)).data["subscriptions"]}["go"]
    assert go["login"]["ok"] is False and go["cooldown"] == [] and go["last_exhausted"] == at(20)


def test_status_surfaces_bad_ledger_lines_and_unmeasured_charges_without_failing(env):
    put(env, charge("go", GO, 5, tokens=10))                   # 对 usd 窗口不适用
    env["ledger"].write_bytes(env["ledger"].read_bytes() + b"not json\n")
    out = run(S.status(**env))
    assert out.status == "success"
    assert any("第 2 行" in l for l in out.data["ledger_problems"])
    assert any("对 usd 不适用" in w for w in out.data["warnings"])


def test_status_with_a_broken_config_names_the_file(env):
    env["config_path"].write_text("{", encoding="utf-8")
    out = run(S.status(**env))
    assert out.status == "invalid" and out.errors[0]["code"] == "EXECUTORS_CONFIG" and str(env["config_path"]) in out.errors[0]["message"]


# ---------------------------------------------------------------- check

class Backend:
    def __init__(self, answer=None, boom=False):
        self.answer, self.boom, self.calls = answer or {"ok": True, "account": None, "message": "ok"}, boom, []

    async def auth_status(self, env, models=None):
        self.calls.append((dict(env), models))
        if self.boom:
            raise RuntimeError("secret-in-trace")
        return self.answer


class NoCheck:
    pass


def loader(**backends):
    def load(name):
        if name not in backends:
            raise S.support.RuntimeFailure("provider_error", f"插件未安装：{name}")
        return backends[name]
    return load


def test_check_appends_one_login_entry_per_subscription_with_the_models_to_check(env, monkeypatch):
    monkeypatch.setenv("HOME", "/home/u")
    monkeypatch.setenv("SOME_OTHER_SECRET", "must-not-pass")
    monkeypatch.setenv("COMMAND_CODE_API_KEY", "cc-key-0123456789")
    oc = Backend({"ok": False, "account": None, "message": "未登录 OpenCode Go：由用户执行 login"})
    cc = Backend({"ok": True, "account": "alice", "message": "已登录"})
    out = run(S.check(**env, load_backend=loader(opencode=oc, commandcode=cc)))
    assert out.status == "success"
    results = {r["subscription"]: r for r in out.data["results"]}
    assert results["cc"] == {"subscription": "cc", "backend": "commandcode", "ok": True, "account": "alice",
                             "recorded": True, "message": "已登录（账号 alice）"}
    assert results["go"]["ok"] is False and results["zen-free"]["ok"] is False
    entries = run(ledger_io.read_entries(env["ledger"])).entries
    assert sorted((e["subscription"], e["ok"]) for e in entries) == [("cc", True), ("go", False), ("zen-free", False)]
    assert all(e["kind"] == "login" and e["at"] == X.iso(NOW) and len(e["message"]) <= 500 for e in entries)
    # 每个额度源按自己覆盖的模型问一次；环境里只有登录需要的变量
    assert sorted(m for _, m in oc.calls) == [["opencode-go/*"], ["opencode/*-free"]]
    seen_env = oc.calls[0][0]
    assert set(seen_env) <= {"HOME", "DEEPSEEK_API_KEY", "COMMAND_CODE_API_KEY"} and seen_env["HOME"] == "/home/u"
    assert "SOME_OTHER_SECRET" not in json.dumps(oc.calls)
    # 登录结果真的进了调度：两个 opencode 额度源都未登录，cheap 池跳到 commandcode
    picked = run(S.pick("cheap", **env)).data
    assert picked["chosen"] == CC
    assert [(s["executor"], s["reason"]) for s in picked["skipped"]] == [(FREE, "not_logged_in"), (GO, "not_logged_in")]


def test_check_skips_backends_without_a_check_and_survives_a_broken_backend(env):
    out = run(S.check(**env, load_backend=loader(opencode=NoCheck(), commandcode=Backend(boom=True))))
    assert out.status == "success"
    results = {r["subscription"]: r for r in out.data["results"]}
    assert results["go"]["ok"] is None and results["go"]["recorded"] is False and "没有登录检查" in results["go"]["message"]
    assert results["cc"]["ok"] is False and results["cc"]["recorded"] is True
    assert "secret-in-trace" not in json.dumps(out.data)
    entries = run(ledger_io.read_entries(env["ledger"])).entries
    assert [e["subscription"] for e in entries] == ["cc"]          # 没有检查的不追加，也不假装已登录


def test_check_survives_a_backend_that_is_not_installed(env):
    out = run(S.check(**env, load_backend=loader(commandcode=Backend())))
    results = {r["subscription"]: r for r in out.data["results"]}
    assert results["go"]["recorded"] is False and "未安装" in results["go"]["message"] and results["cc"]["recorded"] is True


def test_check_redacts_env_secrets_and_truncates_long_messages(env):
    env_vars = {"HOME": "/home/u", "DEEPSEEK_API_KEY": "sk-very-secret-key-0000"}
    noisy = Backend({"ok": False, "account": None, "message": "失败 sk-very-secret-key-0000 " + "长" * 900})
    out = run(S.check(**env, load_backend=loader(opencode=noisy, commandcode=Backend()), env=env_vars))
    entries = run(ledger_io.read_entries(env["ledger"])).entries
    go = next(e for e in entries if e["subscription"] == "go")
    assert "sk-very-secret" not in go["message"] and len(go["message"]) == 500
    assert "sk-very-secret" not in json.dumps(out.data)


def test_check_without_config_or_with_a_dead_ledger_writes_nothing(env, tmp_path):
    none = run(S.check(config_path=tmp_path / "none.json", ledger=env["ledger"], now=NOW, load_backend=loader()))
    assert none.status == "invalid" and none.errors[0]["code"] == "NO_EXECUTORS_CONFIG" and not env["ledger"].exists()
    blocked = tmp_path / "blocked"
    blocked.write_text("a file, not a directory")
    bad = run(S.check(config_path=env["config_path"], ledger=blocked / "ledger.jsonl", now=NOW,
                      load_backend=loader(opencode=Backend(), commandcode=Backend())))
    assert bad.status == "invalid" and bad.errors[0]["code"] == "LEDGER_ERROR"


# ---------------------------------------------------------------- pick

def test_pick_returns_the_select_result_and_writes_nothing(env):
    out = run(S.pick("cheap", **env))
    assert out.status == "success" and not env["ledger"].exists()
    assert out.data["chosen"] == FREE and out.data["subscription"] == "zen-free" and out.data["skipped"] == []
    assert out.data["pool"] == "cheap" and out.data["read_only"] is False
    want = X.select(CONFIG["pools"]["cheap"], CONFIG, X.QuotaState(), NOW, {"read_only": False, "effort": None},
                    S.E.incapable(CONFIG["pools"]["cheap"], read_only=False))
    assert {k: out.data[k] for k in want} == want


def test_pick_skips_exhausted_and_reports_why_in_order(env):
    put(env, exhausted("zen-free", FREE, 5), charge("go", GO, 1, cost=12.0, currency="USD"))
    before = snapshot(env)
    out = run(S.pick("cheap", **env))
    assert snapshot(env) == before
    assert out.data["chosen"] == CC
    assert [(s["executor"], s["reason"]) for s in out.data["skipped"]] == [(FREE, "cooling_down"), (GO, "window_exhausted")]
    assert any("跳过 opencode:opencode/deepseek-v4.1-flash-free" in l for l in out.data["lines"])


def test_pick_when_everything_is_out_gives_the_earliest_recovery(env):
    put(env, exhausted("zen-free", FREE, 5), exhausted("go", GO, 5), exhausted("cc", CC, 5))
    out = run(S.pick("cheap", **env)).data
    assert out["chosen"] is None and out["earliest_recovery"] == at(-25)      # zen-free 30m 冷却最早
    assert "没有可用的候选" in out["lines"][0]


def test_pick_read_only_uses_backend_capability(env):
    out = run(S.pick("cheap", read_only=True, incapable=lambda cands, read_only: {"opencode:opencode/deepseek-v4.1-flash-free": "测试：不能只读"}, **env))
    assert out.data["chosen"] == GO and out.data["skipped"][0]["reason"] == "capability_mismatch"
    real = run(S.pick("judge", read_only=True, **env)).data       # 真实后端：commandcode 与 opencode 都可只读
    assert real["chosen"] == {**CC, "effort": "high"}


def test_pick_errors(env, tmp_path):
    assert run(S.pick(None, **env)).errors[0]["code"] == "MISSING_ARG"
    unknown = run(S.pick("nope", **env))
    assert unknown.errors[0]["code"] == "UNKNOWN_POOL" and "cheap" in unknown.errors[0]["message"]
    assert run(S.pick("cheap", config_path=tmp_path / "x.json", ledger=env["ledger"], now=NOW)).errors[0]["code"] == "NO_EXECUTORS_CONFIG"
    assert not env["ledger"].exists()


# ---------------------------------------------------------------- reset

def test_reset_appends_a_human_reset_and_scheduling_recovers(env):
    put(env, exhausted("zen-free", FREE, 5))
    assert run(S.pick("cheap", **env)).data["chosen"] == GO
    out = run(S.reset("zen-free", **env))
    assert out.status == "success" and out.data["cleared"] == 1 and out.data["by"] == "human"
    entries = run(ledger_io.read_entries(env["ledger"])).entries
    assert entries[-1] == {"schema": "pulseloop.ledger/1", "kind": "reset", "at": X.iso(NOW), "subscription": "zen-free", "by": "human"}
    # reset 比 exhausted 晚一点才算"严格早于"：账本里 exhausted 在 5 分钟前
    assert run(S.pick("cheap", **env)).data["chosen"] == FREE


def test_reset_does_not_clear_login_failures_or_window_usage(env):
    put(env, {"kind": "login", "at": at(30), "subscription": "go", "ok": False}, charge("go", GO, 3, cost=12.5, currency="USD"))
    run(S.reset("go", **env))
    out = run(S.pick("judge", **env)).data
    assert out["chosen"] == {**CC, "effort": "high"}      # judge 池第一个是 commandcode，没受影响
    put(env, exhausted("zen-free", FREE, 1))        # 让 cheap 池越过 free，露出 go 的状态
    picked = run(S.pick("cheap", **env)).data
    assert [(s["executor"], s["reason"]) for s in picked["skipped"]] == [(FREE, "cooling_down"), (GO, "not_logged_in")]


def test_reset_errors_write_nothing(env, tmp_path):
    assert run(S.reset(None, **env)).errors[0]["code"] == "MISSING_ARG"
    bad = run(S.reset("nope", **env))
    assert bad.errors[0]["code"] == "UNKNOWN_SUBSCRIPTION" and "go" in bad.errors[0]["message"]
    assert not env["ledger"].exists()


# ---------------------------------------------------------------- 分发

@pytest.mark.parametrize("kw,code", [
    ({"action": "bogus"}, "BAD_ARGS"), ({"action": None}, "BAD_ARGS"),
    ({"action": "status", "pool": "cheap"}, "BAD_ARGS"), ({"action": "status", "read_only": True}, "BAD_ARGS"),
    ({"action": "pick", "pool": "cheap", "source": "go"}, "BAD_ARGS"), ({"action": "reset", "source": "go", "pool": "cheap"}, "BAD_ARGS"),
])
def test_command_rejects_wrong_argument_combinations_before_touching_anything(env, kw, code):
    out = run(S.command(**kw, **env))
    assert out.status == "invalid" and out.errors[0]["code"] == code and not env["ledger"].exists()


def test_command_dispatches_and_refuses_reset_for_the_model(env):
    assert run(S.command("status", **env)).data["configured"] is True
    assert run(S.command("pick", pool="cheap", **env)).data["chosen"] == FREE
    refused = run(S.command("reset", source="go", allow_reset=False, **env))
    assert refused.errors[0]["code"] == "HUMAN_ONLY" and not env["ledger"].exists()
    assert run(S.command("reset", source="go", **env)).status == "success" and env["ledger"].exists()


def test_status_past_moments_round_down_and_reset_marks_last_exhausted(env):
    """2026-10-19 executor-polish：登录检查与额度用完是已发生的时刻，向下取整不显示成未来；
    reset 之后"最近一次额度用完"改写成"曾于 … 额度用完（已重置）"；跨天的时刻带月日。"""
    put(env,
        {"kind": "login", "at": "2026-10-18T11:58:33Z", "subscription": "go", "ok": True},
        {"kind": "exhausted", "at": "2026-10-18T11:59:20Z", "subscription": "go", "executor": GO,
         "message_digest": "sha256:" + "0" * 64},
        {"kind": "reset", "at": "2026-10-18T11:59:50Z", "subscription": "go", "by": "human"},
        {"kind": "login", "at": "2026-10-16T09:01:40Z", "subscription": "zen-free", "ok": True})
    text = "\n".join(run(S.status(**env)).data["lines"])
    assert "登录正常（11:58 UTC 检查）" in text              # 11:58:33 向下取整，不是 11:59
    assert "曾于 11:59 UTC 额度用完（已重置）" in text        # 11:59:20 向下取整；被之后的 reset 清掉
    assert "最近一次额度用完 没有记录" in text                # zen-free/cc 没有用完记录
    assert "登录正常（10-16 09:01 UTC 检查）" in text         # 跨天带月日


def test_status_last_exhausted_without_reset_keeps_the_plain_wording(env):
    """对照：没被 reset 清掉的额度用完仍写"最近一次额度用完"；冷却到期是未来时刻，向上取整。"""
    put(env, {"kind": "exhausted", "at": "2026-10-18T11:59:20Z", "subscription": "go", "executor": GO,
              "message_digest": "sha256:" + "0" * 64})
    text = "\n".join(run(S.status(**env)).data["lines"])
    assert "最近一次额度用完 11:59 UTC" in text and "曾于" not in text
    assert "冷却到 13:00 UTC" in text                        # 11:59:20 + 1h = 12:59:20，向上取整到 13:00

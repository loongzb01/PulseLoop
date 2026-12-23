"""D1 executor-run：节点 params 带 executors 时，每次尝试前由程序选执行者，结束后记账，额度用完自动换下一个。
全部用假后端（tests/runtime/fake_opencode.py、fake_claude.py）；配置和账本都指向 tmp_path，时钟固定。不做真实调用。"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.services.services_helpers import ROOT, check_pass, read_events
from pulseloop.kernel import events as E
from pulseloop.kernel import executors as X
from pulseloop.kernel import types
from pulseloop.kernel.ledger import check_entry
from pulseloop.runtime import ledger_io
from pulseloop.services import executor_run
from pulseloop.services.progress import progress
from pulseloop.services.resume import record_answer, resume
from pulseloop.services.run import RunOptions, Runner, run
from pulseloop.services.simulate import simulate

pytestmark = pytest.mark.integration

NOW = "2026-10-18T12:00:00Z"
A = {"backend": "opencode", "model": "opencode/a-free"}            # 额度源 zen
B = {"backend": "opencode", "model": "opencode-go/b"}               # 额度源 go
CONFIG = {
    "schema": "pulseloop.executors/1",
    "subscriptions": {
        "zen": {"backend": "opencode", "models": ["opencode/*-free"], "limits": [], "cooldown": "30m"},
        "go": {"backend": "opencode", "models": ["opencode-go/*"], "cooldown": "1h",
               "limits": [{"window": "5h", "unit": "usd", "max": 12}]},
        "sonnet": {"backend": "claude", "models": ["claude-sonnet-5-5"]},
    },
}


def clock():
    return NOW


def later(minutes):
    return lambda: (datetime(2026, 10, 18, 12, 0, tzinfo=timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def pool_env(monkeypatch, tmp_path):
    monkeypatch.setenv("PULSELOOP_OPENCODE", str(ROOT / "tests/runtime/fake_opencode.py"))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "oc-home"))
    monkeypatch.setenv("PULSELOOP_CLAUDE", str(ROOT / "tests/runtime/fake_claude.py"))
    config, ledger = tmp_path / "executors.json", tmp_path / "quota" / "ledger.jsonl"
    config.write_text(json.dumps(CONFIG))
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(config))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(ledger))
    return ledger


def pool_loop(task, executors, **node_extra):
    node = {"kind": "agent", "params": {"task": task, "executors": executors, "pool": "cheap", "write_paths": ["src/"]},
            **node_extra}
    return {"schema": "pulseloop.loop/2", "name": "pool",
            "nodes": {"implement": node, "tests": {"kind": "check", "params": check_pass()}},
            "edges": [{"from": "implement", "to": "tests"}]}


def go(tmp_path, write_loop, loop, *, clk=clock, **opts):
    options = RunOptions(repo=tmp_path / "repo", run_root=tmp_path / "pl", run_id="r1", **opts)
    return asyncio.run(run(write_loop(loop), options, clock=clk))


def entries(ledger):
    return [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.exists() else []


def seed(ledger, *items):
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("".join(json.dumps(i) + "\n" for i in items))


def exhausted(sub, executor, at="2026-10-18T11:50:00Z", **kw):
    return {"schema": "pulseloop.ledger/1", "kind": "exhausted", "at": at, "subscription": sub, "executor": executor,
            "message_digest": "sha256:" + "d" * 64, **kw}


def types_of(events, *names):
    return [e for e in events if e["type"] in names]


# ---------------------------------------------------------------- 选择

def test_first_candidate_available_is_selected_before_node_started_and_charged(tmp_path, repo, write_loop, pool_env):
    out = go(tmp_path, write_loop, pool_loop("做事", [A, B]))
    assert out.status == "success"
    events = read_events(out.run_dir)
    assert all(types.validate("event", e) == [] for e in events)
    kinds = [(e["type"], e.get("node"), e.get("attempt")) for e in events if e["type"] in ("executor_selected", "node_started")
             and e.get("node") == "implement"]
    assert kinds == [("executor_selected", "implement", 1), ("node_started", "implement", 1)]   # 选择在 node_started 之前
    sel = types_of(events, "executor_selected")[0]["payload"]
    assert sel["executor"] == A and sel["subscription"] == "zen" and sel["skipped"] == [] and sel["pool"] == "cheap"
    # runtime 节点只看到换进去的 backend/model：结果里记的是被选中的执行者
    done = next(e for e in events if e["type"] == "node_finished" and e["node"] == "implement")["payload"]["result"]
    assert done["call"]["provider"] == "opencode"
    # 一次调用记一条 charge：额度源、执行者、run、节点都对，成功也记
    charges = [x for x in entries(pool_env) if x["kind"] == "charge"]
    assert len(charges) == 1 and not [x for x in entries(pool_env) if x["kind"] == "exhausted"]
    c = charges[0]
    assert (c["subscription"], c["executor"], c["calls"], c["run_id"], c["node"]) == ("zen", A, 1, "r1", "implement")
    assert check_entry(c) == [] and c["at"] == NOW
    assert out.warning is None or "账本" not in out.warning
    lines = progress(out.run_dir)["lines"]
    assert any("implement 第 1 次尝试选用 opencode:opencode/a-free（额度源 zen）" in line for line in lines)


def test_first_candidate_cooling_second_is_selected_and_skip_reason_is_human(tmp_path, repo, write_loop, pool_env):
    seed(pool_env, exhausted("zen", A))   # zen 冷却 30 分钟：11:50 → 12:20，现在 12:00
    out = go(tmp_path, write_loop, pool_loop("做事", [A, B]))
    assert out.status == "success"
    events = read_events(out.run_dir)
    sel = types_of(events, "executor_selected")[0]["payload"]
    assert sel["executor"] == B and sel["subscription"] == "go"
    assert [(s["executor"], s["reason"]) for s in sel["skipped"]] == [(A, "cooling_down")]
    assert "12:20 UTC" in sel["skipped"][0]["detail"]
    lines = progress(out.run_dir)["lines"]
    assert any("跳过 1 个候选：opencode:opencode/a-free（冷却中）" in line for line in lines)
    assert any("跳过 opencode:opencode/a-free：zen 冷却到 12:20 UTC" in line for line in lines)   # 原因细节单列一行
    assert [x["subscription"] for x in entries(pool_env) if x["kind"] == "charge"] == ["go"]


def test_window_exhausted_candidate_is_skipped_with_amounts(tmp_path, repo, write_loop, pool_env):
    seed(pool_env, {"schema": "pulseloop.ledger/1", "kind": "charge", "at": "2026-10-18T10:00:00Z", "subscription": "go",
                    "executor": B, "usage": {"cost": 11.8, "currency": "USD"}, "calls": 1},
         {"schema": "pulseloop.ledger/1", "kind": "charge", "at": "2026-10-18T11:00:00Z", "subscription": "go",
          "executor": B, "usage": {"cost": 0.2, "currency": "USD"}, "calls": 1})
    out = go(tmp_path, write_loop, pool_loop("做事", [B, A]))
    sel = types_of(read_events(out.run_dir), "executor_selected")[0]["payload"]
    assert sel["executor"] == A
    assert sel["skipped"][0]["reason"] == "window_exhausted" and "$12.00 / $12" in sel["skipped"][0]["detail"]


# ---------------------------------------------------------------- 额度用完切换

QUOTA_TASK = "OC_QUOTA OC_QUOTA_ON=opencode/a-free 做事"


def test_quota_exhausted_switches_to_next_candidate_without_spending_any_retry_quota(tmp_path, repo, write_loop, pool_env):
    loop = pool_loop(QUOTA_TASK, [A, B], infra_retries=1)
    loop["nodes"]["implement"]["retry"] = {"from": "implement", "max": 2}   # 连指向自身的业务重试也不许为额度用完触发
    out = go(tmp_path, write_loop, loop)
    assert out.status == "success"
    events = read_events(out.run_dir)
    assert all(types.validate("event", e) == [] for e in events)
    seq = [(e["type"], e.get("attempt")) for e in events if e.get("node") == "implement"
           and e["type"] in ("executor_selected", "node_started", "node_failed", "retry_scheduled", "node_finished")]
    assert seq == [("executor_selected", 1), ("node_started", 1), ("node_failed", 1), ("retry_scheduled", 1),
                   ("executor_selected", 2), ("node_started", 2), ("node_finished", 2)]
    picks = [e["payload"] for e in types_of(events, "executor_selected")]
    assert [p["executor"] for p in picks] == [A, B]
    assert [s["reason"] for s in picks[1]["skipped"]] == ["cooling_down"]      # 刚用完的 A 在冷却
    failed = next(e for e in events if e["type"] == "node_failed")["payload"]["result"]
    assert failed["error"]["kind"] == "quota_exhausted"
    retry = types_of(events, "retry_scheduled")[0]
    assert retry["payload"]["switch"] is True and retry["node"] == retry["payload"]["trigger"] == "implement"
    assert retry["payload"]["note"] == "implement 的 zen（opencode/a-free）额度用完，换 go（opencode-go/b）"
    # 换执行者重跑前同样恢复到 implement 的 tree_before（§17，2026-10-20）
    assert retry["because"] == retry["payload"]["note"] + \
        f"；工作树已恢复到 implement 第 1 次尝试开始前（{retry['payload']['restored_tree'][:7]}）"
    # 不消耗 infra_retries，也不消耗 retry.max；另记切换次数
    from pulseloop.kernel.store import Store
    st = Store(out.run_dir)
    node = st.replay().node("implement", "main")
    assert node["switches"] == 1 and node["retries"] == 0 and "infra_retries" not in node
    # 重跑的 agent 没有被告知“上次没通过”：换执行者不是业务理由，任务原文一字不加
    second = next(e for e in events if e["type"] == "node_finished" and e["node"] == "implement")["payload"]["result"]
    assert second["attempt"] == 2 and second["call"]["prompt_digest"] == E.digest(QUOTA_TASK)
    lines = progress(out.run_dir)["lines"]
    assert any("implement 的 zen（opencode/a-free）额度用完，换 go（opencode-go/b）" in line for line in lines)


def test_charge_and_exhausted_are_ledgered_with_recovery_info(tmp_path, repo, write_loop, pool_env):
    out = go(tmp_path, write_loop, pool_loop(QUOTA_TASK, [A, B]))
    assert out.status == "success"
    led = entries(pool_env)
    assert all(check_entry(x) == [] for x in led)
    by_kind = {k: [x for x in led if x["kind"] == k] for k in ("charge", "exhausted")}
    # 失败的尝试也记一次调用，成功的也记；额度用完的恢复信息原样进 exhausted
    assert [(x["subscription"], x["executor"]) for x in by_kind["charge"]] == [("zen", A), ("go", B)]
    assert len(by_kind["exhausted"]) == 1
    ex = by_kind["exhausted"][0]
    assert (ex["subscription"], ex["executor"]) == ("zen", A)
    assert ex["reset_at"] == "2026-10-19T08:53:20Z" and ex["retry_after_seconds"] == 90
    assert ex["message_digest"].startswith("sha256:") and "Free usage exceeded" not in json.dumps(ex)   # 只记 digest
    assert by_kind["charge"][1]["usage"].get("cost", 0) >= 0 and by_kind["charge"][1]["usage"]["currency"] == "USD"


def test_all_candidates_exhausted_pauses_with_recovery_time_then_resume_selects_recovered(tmp_path, repo, write_loop, pool_env):
    seed(pool_env, exhausted("go", B))   # B 所在的 go 冷却 1 小时：11:50 → 12:50
    out = go(tmp_path, write_loop, pool_loop(QUOTA_TASK, [A, B]))
    assert out.status == "paused" and out.pause["reason"] == "budget_exceeded"
    # 暂停信息带每个候选被跳过的理由和最早恢复时间（A 的 reset_at 在明天，B 的冷却 12:50 最早）
    prompt = out.pause["prompt"]
    assert "额度用完" in prompt and "opencode:opencode/a-free（冷却中）" in prompt and "opencode:opencode-go/b（冷却中）" in prompt
    assert "最早 2026-10-18 12:50 UTC 恢复" in prompt
    assert {o["action"] for o in out.pause["options"]} == {"continue", "stop"}
    events = read_events(out.run_dir)
    assert not types_of(events, "retry_scheduled")                      # 选不出就不发重跑
    assert [e["payload"]["executor"] for e in types_of(events, "executor_selected")] == [A]
    assert out.pause["node"] is None                                     # 轮级暂停，不挂节点
    # 账本里 A 的额度用完已经入账（换人之前就记了）
    assert [x["subscription"] for x in entries(pool_env) if x["kind"] == "exhausted"] == ["go", "zen"]
    # 一小时后恢复运行：resume 重新 select，B 的冷却已过
    done = asyncio.run(resume(out.run_dir, {"action": "continue", "by": "tester"}, clock=later(70)))
    assert done.status == "success"
    events = read_events(out.run_dir)
    assert [e["payload"]["executor"] for e in types_of(events, "executor_selected")] == [A, B]
    retry = types_of(events, "retry_scheduled")
    assert len(retry) == 1 and retry[0]["payload"]["switch"] is True
    # 进程不记得的失败被按日志补记，且不重复写入同一条
    zen_exhausted = [x for x in entries(pool_env) if x["kind"] == "exhausted" and x["subscription"] == "zen"]
    assert len(zen_exhausted) == 1


def test_resume_while_still_unavailable_pauses_again_with_fresh_reasons(tmp_path, repo, write_loop, pool_env):
    seed(pool_env, exhausted("go", B))
    out = go(tmp_path, write_loop, pool_loop(QUOTA_TASK, [A, B]))
    assert out.status == "paused"
    again = asyncio.run(resume(out.run_dir, {"action": "continue", "by": "tester"}, clock=later(5)))
    assert again.status == "paused" and again.pause["reason"] == "budget_exceeded"
    assert again.pause["seq"] > out.pause["seq"]
    stopped = asyncio.run(resume(out.run_dir, {"action": "stop", "by": "tester"}, clock=later(6)))
    assert stopped.status == "stopped"


def test_nobody_recovers_by_itself_says_needs_human(tmp_path, repo, write_loop, pool_env):
    seed(pool_env, *({"schema": "pulseloop.ledger/1", "kind": "login", "at": "2026-10-18T11:00:00Z",
                      "subscription": sub, "ok": False} for sub in ("zen", "go")))
    out = go(tmp_path, write_loop, pool_loop("做事", [A, B]))
    assert out.status == "paused" and out.pause["reason"] == "budget_exceeded"
    assert "需要人处理" in out.pause["prompt"] and "未登录" in out.pause["prompt"]
    events = read_events(out.run_dir)
    assert not types_of(events, "executor_selected", "node_started")      # 没选出就什么都没开始
    assert [x["kind"] for x in entries(pool_env)] == ["login", "login"]   # 没跑就没有记账


def test_switch_count_is_capped_by_candidate_count(tmp_path, repo, write_loop, pool_env):
    # 两个候选都会报额度用完：A 用完 → 换 B → B 也用完 → 全部在冷却 → 暂停（不是无限换）
    out = go(tmp_path, write_loop, pool_loop("OC_QUOTA 做事", [A, B]))
    assert out.status == "paused" and out.pause["reason"] == "budget_exceeded"
    events = read_events(out.run_dir)
    assert [e["payload"]["executor"] for e in types_of(events, "executor_selected")] == [A, B]
    assert len(types_of(events, "retry_scheduled")) == 1
    assert "没有别的可用执行者" in out.pause["prompt"]


# ---------------------------------------------------------------- 账本失败

def test_ledger_unwritable_only_warns_and_in_memory_entries_prevent_reselecting_exhausted(tmp_path, repo, write_loop,
                                                                                         pool_env, monkeypatch):
    bad = tmp_path / "ledger-is-a-dir"
    bad.mkdir()
    monkeypatch.setenv("PULSELOOP_LEDGER", str(bad))
    out = go(tmp_path, write_loop, pool_loop(QUOTA_TASK, [A, B]))
    assert out.status == "success"                                          # 账本坏了不让运行失败
    events = read_events(out.run_dir)
    notes = [e["payload"]["note"] for e in types_of(events, "node_progress") if "note" in e["payload"]]
    assert any("账本" in n for n in notes)                                  # 进度里有 warning
    # 刚报额度用完的 A 没写进文件，但本运行内存里记着：换的是 B，不是又选回 A
    assert [e["payload"]["executor"] for e in types_of(events, "executor_selected")] == [A, B]
    assert not bad.is_file()


def test_ledger_bad_lines_are_skipped_with_warning_note(tmp_path, repo, write_loop, pool_env):
    pool_env.parent.mkdir(parents=True, exist_ok=True)
    pool_env.write_text("这不是 json\n")
    out = go(tmp_path, write_loop, pool_loop("做事", [A, B]))
    assert out.status == "success"
    notes = [e["payload"]["note"] for e in types_of(read_events(out.run_dir), "node_progress") if "note" in e["payload"]]
    assert any("1 行读不了" in n for n in notes)


# ---------------------------------------------------------------- 启动前检查

def test_missing_config_fails_before_anything_is_written(tmp_path, repo, write_loop, pool_env, monkeypatch):
    missing = tmp_path / "nope.json"
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(missing))
    out = go(tmp_path, write_loop, pool_loop("做事", [A]))
    assert out.status == "invalid" and out.errors[0]["code"] == "NO_EXECUTORS_CONFIG"
    assert str(missing) in out.errors[0]["message"] and "loop 用了执行者池" in out.errors[0]["message"]
    assert not (tmp_path / "pl").exists()


def test_broken_config_names_the_path(tmp_path, repo, write_loop, pool_env, monkeypatch):
    broken = tmp_path / "broken.json"
    broken.write_text("{坏")
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(broken))
    out = go(tmp_path, write_loop, pool_loop("做事", [A]))
    assert out.status == "invalid" and out.errors[0]["code"] == "BAD_EXECUTORS_CONFIG"
    assert str(broken) in out.errors[0]["message"] and "loop 用了执行者池" in out.errors[0]["message"]


def test_candidate_outside_every_subscription_fails_before_start(tmp_path, repo, write_loop, pool_env):
    stranger = {"backend": "opencode", "model": "other/zzz"}
    out = go(tmp_path, write_loop, pool_loop("做事", [A, stranger]))
    assert out.status == "invalid" and out.errors[0]["code"] == "EXECUTOR_NO_SUBSCRIPTION"
    assert "other/zzz" in out.errors[0]["message"] and out.errors[0]["at"] == "/nodes/implement/params/executors"
    assert not (tmp_path / "pl").exists()


def test_resume_checks_config_before_writing_events(tmp_path, repo, write_loop, pool_env, monkeypatch):
    seed(pool_env, exhausted("go", B))
    out = go(tmp_path, write_loop, pool_loop(QUOTA_TASK, [A, B]))
    assert out.status == "paused"
    before = len(read_events(out.run_dir))
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(tmp_path / "gone.json"))
    bad = asyncio.run(resume(out.run_dir, {"action": "continue", "by": "t"}, clock=later(70)))
    assert bad.status == "invalid" and bad.errors[0]["code"] == "NO_EXECUTORS_CONFIG"
    assert len(read_events(out.run_dir)) == before


def test_loop_without_executors_needs_no_config_and_ledger_is_untouched(tmp_path, repo, write_loop, monkeypatch, fake_dsh):
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(tmp_path / "nope.json"))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(tmp_path / "quota" / "ledger.jsonl"))
    loop = pool_loop("write:src/x.py", [A])
    del loop["nodes"]["implement"]["params"]["executors"], loop["nodes"]["implement"]["params"]["pool"]
    loop["nodes"]["implement"]["params"].update(backend="dsh")
    out = go(tmp_path, write_loop, loop)
    assert out.status == "success"
    events = read_events(out.run_dir)
    assert not types_of(events, "executor_selected", "retry_scheduled")
    assert not (tmp_path / "quota").exists()


def test_judge_with_executors_runs_read_only_through_the_selected_cli_backend(tmp_path, repo, write_loop, pool_env):
    loop = {"schema": "pulseloop.loop/2", "name": "judged",
            "nodes": {"first": {"kind": "agent", "params": {"task": "做事", "backend": "opencode", "model": "opencode/a-free",
                                                              "write_paths": ["src/"]}},
                      "review": {"kind": "judge", "params": {"prompt": "审查 EFFORT=high", "executors": [A, B], "effort": "high"}}},
            "edges": [{"from": "first", "to": "review"}]}
    seed(pool_env, exhausted("zen", A))
    out = go(tmp_path, write_loop, loop)
    assert out.status == "success"
    events = read_events(out.run_dir)
    sel = next(e for e in types_of(events, "executor_selected") if e["node"] == "review")["payload"]
    assert sel["executor"] == B and sel["skipped"][0]["reason"] == "cooling_down"
    verdict = next(e for e in events if e["type"] == "node_finished" and e["node"] == "review")["payload"]["result"]
    assert verdict["output"]["verdict"] == "pass" and verdict["call"]["provider"] == "opencode"
    assert [(x["node"], x["subscription"]) for x in entries(pool_env) if x["kind"] == "charge"] == [("review", "go")]   # 固定执行者的节点不记账


# ---------------------------------------------------------------- 会话续接

def test_session_from_other_backend_starts_new_session_with_upstream_summary(tmp_path, repo, write_loop, pool_env):
    first = {"kind": "agent", "params": {"task": "第一步", "backend": "opencode", "model": "opencode/a-free",
                                          "write_paths": ["src/"]}}
    second = {"kind": "agent", "params": {"task": "第二步", "session_from": "first", "write_paths": ["src/"],
                                           "executors": [{"backend": "claude", "model": "claude-sonnet-5-5"}]}}
    loop = {"schema": "pulseloop.loop/2", "name": "cross", "nodes": {"first": first, "second": second},
            "edges": [{"from": "first", "to": "second"}]}
    out = go(tmp_path, write_loop, loop)
    assert out.status == "success"
    events = read_events(out.run_dir)
    up = next(e for e in events if e["type"] == "node_finished" and e["node"] == "first")["payload"]["result"]
    assert up["output"]["session_id"]
    res = next(e for e in events if e["type"] == "node_finished" and e["node"] == "second")["payload"]["result"]
    assert res["call"]["provider"] == "claude"
    expected = f"第二步\n\n上游 first 用 opencode 完成，它的会话不能跨后端续接，这是新会话。\n上游 first 的总结：\n{up['output']['summary']}"
    assert res["call"]["prompt_digest"] == E.digest(expected)


def test_foreign_session_helper_keeps_same_backend_fork_and_unknown_upstream():
    chosen = {"backend": "opencode", "model": "m"}
    params = {"task": "做", "session_from": "up"}
    assert executor_run.foreign_session(params, chosen, "opencode", {"summary": "s"}) == params   # 同 backend 照旧 fork
    assert executor_run.foreign_session(params, chosen, None, {"summary": "s"}) == params         # 不知道上游用谁：不改
    moved = executor_run.foreign_session(params, chosen, "claude", {"summary": "上游做了 X"})
    assert "session_from" not in moved and "上游做了 X" in moved["task"] and moved["task"].startswith("做\n\n")
    assert executor_run.foreign_session(params, chosen, "claude", {})["task"].count("总结") == 0


# ---------------------------------------------------------------- 纯函数与 Picker

def test_apply_executor_drops_pool_and_executor_effort_wins():
    params = {"task": "t", "executors": [A], "pool": "p", "effort": "low", "write_paths": ["src/"]}
    assert executor_run.apply_executor(params, {**A, "effort": "high"}) == {
        "task": "t", "effort": "high", "write_paths": ["src/"], "backend": "opencode", "model": "opencode/a-free"}
    assert "effort" not in executor_run.apply_executor({"task": "t"}, A)
    assert executor_run.apply_executor(params, A)["effort"] == "low"


def test_picker_read_only_step_skips_backend_that_cannot_be_read_only(monkeypatch):
    # Simulate a write-only adapter. Real dsh now supports read-only mode.
    from pulseloop.runtime import executors_config
    original = executors_config._backend_meta
    def metadata(backend):
        if backend == "dsh":
            return {"read_only_capable": False}, None
        return original(backend)
    monkeypatch.setattr(executors_config, "_backend_meta", metadata)
    cfg = {**CONFIG, "subscriptions": {**CONFIG["subscriptions"], "dsh": {"backend": "dsh", "models": ["*"]}}}
    picker = executor_run.Picker(cfg, ledger=[], clock=clock)
    sel = asyncio.run(picker.choose([{"backend": "dsh", "model": "deepseek-v4-flash"}, A], read_only=True))
    assert sel["chosen"] == A and sel["skipped"][0]["reason"] == "capability_mismatch"
    write = asyncio.run(picker.choose([{"backend": "dsh", "model": "deepseek-v4-flash"}, A], read_only=False))
    assert write["chosen"]["backend"] == "dsh"


def test_usage_and_entries_shape():
    result = {"usage": {"cost": 0.5, "currency": "USD", "input_tokens": 10, "output_tokens": 5, "seconds": 3.0}}
    assert executor_run.usage_of(result) == {"cost": 0.5, "currency": "USD", "tokens": 15}
    assert executor_run.usage_of({"usage": {"total_tokens": 99, "input_tokens": 1}}) == {"tokens": 99}
    assert executor_run.usage_of({"usage": {"seconds": 1}}) == {} and executor_run.usage_of({}) == {}   # 没报的字段不写
    bad = {"error": {"kind": "quota_exhausted", "message": "m", "reset_at": "不是时间", "retry_after_seconds": 12.2}}
    ex = executor_run.exhausted_entry(A, "zen", bad, at="2026-10-18T12:00:00.4Z")
    # at 是已发生的时刻：原样保留精度（2026-10-29 起不再向上取整到 12:00:01，见 test_executor_accounting.py）
    assert "reset_at" not in ex and ex["retry_after_seconds"] == 13 and ex["at"] == "2026-10-18T12:00:00.400Z"
    assert check_entry(ex) == []


# ---------------------------------------------------------------- simulate

def test_simulate_uses_injected_config_and_ledger_and_writes_nothing(tmp_path):
    loop = pool_loop("做事", [A, B])
    ledger = [exhausted("zen", A)]
    out = asyncio.run(simulate(loop, executors=CONFIG, ledger=ledger, clock=clock))
    assert out.status == "success"
    run_step = next(s for s in out.data["path"] if s["step"] == "run" and s["node"] == "implement")
    assert run_step["executor"] == "opencode:opencode-go/b" and run_step["subscription"] == "go"
    assert len(ledger) == 1                                                  # 注入的列表不被改（simulate 用副本）
    assert not list(tmp_path.iterdir())


def test_simulate_switches_on_quota_and_pauses_when_nobody_is_left():
    loop = pool_loop("做事", [A, B])
    out = asyncio.run(simulate(loop, executors=CONFIG, ledger=[], clock=clock,
                               outputs={"implement": ["quota_exhausted", {"summary": "ok", "changed_files": [], "session_id": "s"}]}))
    assert out.status == "success"
    path = out.data["path"]
    assert [s["executor"] for s in path if s["step"] == "run" and s["node"] == "implement"] == [
        "opencode:opencode/a-free", "opencode:opencode-go/b"]
    sw = next(s for s in path if s["step"] == "retry")
    assert sw["switch"] is True and sw["executor"] == "opencode:opencode-go/b"
    allgone = asyncio.run(simulate(loop, executors=CONFIG, ledger=[exhausted("go", B, at="2026-10-18T11:55:00Z")], clock=clock,
                                   outputs={"implement": "quota_exhausted"}))
    assert allgone.status == "paused" and allgone.pause["reason"] == "budget_exceeded"
    assert allgone.data["pauses"][0]["reason"] == "budget_exceeded" and "最早" in allgone.data["pauses"][0]["prompt"]


def test_simulate_without_config_reports_the_same_error_as_run(tmp_path, monkeypatch):
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(tmp_path / "nope.json"))
    out = asyncio.run(simulate(pool_loop("做事", [A])))
    assert out.status == "invalid" and out.errors[0]["code"] == "NO_EXECUTORS_CONFIG"


def test_ledger_io_roundtrip_matches_what_runs_write(tmp_path, repo, write_loop, pool_env):
    go(tmp_path, write_loop, pool_loop(QUOTA_TASK, [A, B]))
    read = asyncio.run(ledger_io.read_entries(pool_env))
    assert not read.problems and len(X.fold(read.entries).subs) == 2


# ---------------------------------------------------------------- 审计修订

def test_record_answer_checks_config_before_writing_human_action(tmp_path, repo, write_loop, pool_env, monkeypatch):
    seed(pool_env, exhausted("go", B))
    out = go(tmp_path, write_loop, pool_loop(QUOTA_TASK, [A, B]))
    assert out.status == "paused"
    before = len(read_events(out.run_dir))
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(tmp_path / "gone.json"))
    res, passed = asyncio.run(record_answer(out.run_dir, {"action": "continue", "by": "t"}))
    assert res.status == "invalid" and res.errors[0]["code"] == "NO_EXECUTORS_CONFIG" and passed is None
    assert len(read_events(out.run_dir)) == before            # 一个事件都没写
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(tmp_path / "executors.json"))
    res, passed = asyncio.run(record_answer(out.run_dir, {"action": "continue", "by": "t"}))
    assert res is None or res.status != "invalid"             # 配置好了照常写回答
    assert any(e["type"] == "human_action" for e in read_events(out.run_dir))


def test_candidate_without_the_node_effort_is_skipped_not_tried(tmp_path, repo, write_loop, pool_env, fake_dsh):
    cfg = {**CONFIG, "subscriptions": {**CONFIG["subscriptions"], "dsh": {"backend": "dsh", "models": ["*"]}}}
    (tmp_path / "executors.json").write_text(json.dumps(cfg))
    dsh = {"backend": "dsh", "model": "deepseek-v4-flash"}
    loop = pool_loop("做事 EFFORT=high", [dsh, A])
    loop["nodes"]["implement"]["params"]["effort"] = "high"
    out = go(tmp_path, write_loop, loop)
    assert out.status == "success"
    events = read_events(out.run_dir)
    picks = [e["payload"] for e in types_of(events, "executor_selected")]
    assert [p["executor"] for p in picks] == [A]               # dsh 不支持 effort：直接跳过，不是选中后失败
    assert picks[0]["skipped"][0]["reason"] == "capability_mismatch"
    assert "dsh（deepseek-v4-flash）不支持 effort=high" in picks[0]["skipped"][0]["detail"]
    assert not types_of(events, "node_failed", "retry_scheduled")


def test_candidate_own_effort_is_judged_per_executor_not_node_effort(tmp_path, repo, write_loop, pool_env, fake_dsh):
    cfg = {**CONFIG, "subscriptions": {**CONFIG["subscriptions"], "dsh": {"backend": "dsh", "models": ["*"]}}}
    (tmp_path / "executors.json").write_text(json.dumps(cfg))
    dsh = {"backend": "dsh", "model": "deepseek-v4-flash"}
    out = go(tmp_path, write_loop, pool_loop("做事", [{**dsh, "effort": "low"}, A]))   # 候选自带 effort=low：dsh 一档都不支持
    sel = types_of(read_events(out.run_dir), "executor_selected")[0]["payload"]
    assert sel["executor"] == A and sel["skipped"][0]["reason"] == "capability_mismatch"


def test_no_executor_pause_is_worded_as_such_not_as_budget(tmp_path, repo, write_loop, pool_env):
    seed(pool_env, exhausted("go", B))
    out = go(tmp_path, write_loop, pool_loop(QUOTA_TASK, [A, B]))
    assert out.status == "paused"
    paused = types_of(read_events(out.run_dir), "paused")[0]
    assert paused["because"].startswith("暂停（没有可用的执行者）：") and "预算" not in paused["because"]
    # B2（2026-10-19）：结构化字段——不再只靠选项文字识别；最早恢复时间进 payload 并进 inspect
    assert paused["payload"]["no_executor"] is True
    # A（zen）报的 quota 带 resetAt=次日 08:53（优先于冷却），B（go）11:50 + 冷却 1h = 12:50，取最早
    assert paused["payload"]["earliest_recovery"] == "2026-10-18T12:50:00Z"
    assert out.pause["no_executor"] is True and out.pause["earliest_recovery"] == "2026-10-18T12:50:00Z"
    from pulseloop.services.inspect import inspect
    info = asyncio.run(inspect(out.run_dir))
    assert info.pause["no_executor"] is True and info.pause["earliest_recovery"] == "2026-10-18T12:50:00Z"
    tail = progress(out.run_dir)["tail"]
    assert any(line.startswith("暂停（没有可用的执行者，") for line in tail)
    # 轮间 decide 的真预算暂停仍叫预算超了
    budget = E.paused(run_id="r", ts=NOW, round=1, branch="main", after_seq=3, reason="budget_exceeded", prompt="超了",
                      options=[{"key": "c", "label": "继续", "action": "continue"}])
    assert budget["because"] == "暂停（预算超了）：超了"


def test_picker_dedupes_entries_that_were_written_despite_an_error(tmp_path, monkeypatch):
    ledger = tmp_path / "l.jsonl"
    picker = executor_run.Picker(CONFIG, ledger=ledger, clock=clock)
    real = ledger_io.append
    calls = {"n": 0}

    async def append_then_fail(path, entry, **kw):    # 写进去了，fsync 才报错
        await real(path, entry, **kw)
        calls["n"] += 1
        if calls["n"] == 1:
            raise ledger_io.LedgerError("fsync 失败")
    monkeypatch.setattr(ledger_io, "append", append_then_fail)
    entry = executor_run.charge_entry(B, "go", {"usage": {"cost": 11.0, "currency": "USD"}}, at=NOW, run_id="r", node="n")
    warn = asyncio.run(picker.record(entry))
    assert warn and "账本写入失败" in warn and picker.unwritten == [entry]
    entries_, _ = asyncio.run(picker._entries())
    assert entries_.count(entry) == 1                                     # 文件里有，内存里的不再重复算
    sel = asyncio.run(picker.choose([B], read_only=False))
    assert sel["chosen"] == B                                              # $11 < $12，没被算成 $22


def test_picker_flushes_unwritten_entries_on_next_successful_append(tmp_path, monkeypatch):
    ledger = tmp_path / "l.jsonl"
    picker = executor_run.Picker(CONFIG, ledger=ledger, clock=clock)
    real = ledger_io.append
    state = {"down": True}

    async def flaky(path, entry, **kw):
        if state["down"]:
            raise ledger_io.LedgerError("写不了")
        return await real(path, entry, **kw)
    monkeypatch.setattr(ledger_io, "append", flaky)
    first = executor_run.charge_entry(B, "go", {"usage": {"cost": 1.0, "currency": "USD"}}, at=NOW, run_id="r", node="a")
    second = executor_run.charge_entry(B, "go", {"usage": {"cost": 2.0, "currency": "USD"}}, at=NOW, run_id="r", node="b")
    assert asyncio.run(picker.record(first)) and picker.unwritten == [first]
    state["down"] = False
    assert asyncio.run(picker.record(second)) is None
    assert picker.unwritten == []                                          # 补写成功后从内存移除
    assert sorted(x["node"] for x in entries(ledger)) == ["a", "b"]        # 两条都在文件里，各一次
    asyncio.run(picker.record(executor_run.charge_entry(B, "go", {}, at=NOW, run_id="r", node="c")))
    assert len(entries(ledger)) == 3


def test_early_exit_does_not_leave_selection_warnings_behind(tmp_path, repo, write_loop, pool_env, monkeypatch):
    pool_env.parent.mkdir(parents=True, exist_ok=True)
    pool_env.write_text("这不是 json\n")                                     # 选择时会产生一条"账本有 1 行读不了"的提醒
    seen = []
    drive = Runner.drive

    async def spy(self):
        seen.append(self)
        return await drive(self)
    monkeypatch.setattr(Runner, "drive", spy)
    from pulseloop.kernel import template
    expand = template.expand

    def broken(value, ctx, *a, **kw):
        if isinstance(value, dict) and value.get("executors"):
            raise template.TemplateError("模拟展开失败", "vars.x", "/task")
        return expand(value, ctx, *a, **kw)
    monkeypatch.setattr(template, "expand", broken)                        # 模板展开失败：早退，没有 node_progress
    out = go(tmp_path, write_loop, pool_loop("做事", [A, B]))
    runner = seen[0]
    assert out.status == "failure" and read_events(out.run_dir)
    assert runner._notes == {} and runner._warned == set()                 # 没残留，也没被当成"说过"
    assert not [e for e in read_events(out.run_dir) if e["type"] == "node_progress" and "账本" in e["payload"].get("note", "")]


def test_simulate_pause_after_seq_is_the_state_last_seq():
    seen = []
    from pulseloop.services.common import Hooks
    loop = pool_loop("做事", [A])
    out = asyncio.run(simulate(loop, executors=CONFIG, ledger=[exhausted("zen", A)], clock=clock,
                               hooks=Hooks(on_event=lambda e, st: seen.append(e))))
    assert out.status == "paused"
    paused = next(e for e in seen if e["type"] == "paused")
    assert paused["payload"]["after_seq"] == paused["seq"] - 1 and paused["because"].startswith("暂停（没有可用的执行者）")
    assert paused["payload"]["no_executor"] is True
    assert paused["payload"]["earliest_recovery"] == "2026-10-18T12:20:00Z"   # zen 11:50 + 冷却 30m
    assert out.data["pauses"][0]["no_executor"] is True


def test_dsh_declares_read_only_support():
    from pulseloop.runtime.backends.dsh import DshBackend
    assert DshBackend.META["read_only_capable"] is True

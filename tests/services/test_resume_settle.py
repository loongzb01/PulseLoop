"""公共恢复入口的额度账本补记（2026-10-29 executor-accounting 第二轮，审计复核 P2）。

问题：补记只接在 _resume 里；MCP resume 与 CLI resume --detach 先走 record_answer，运行已定局（或停在没人回答的暂停、
只留言）时 record_answer 直接返回，不起运行器，日志里完整的消费事实（结果事件的 charge_id、usage 与 executor_selected）
永远补不进账本。修复后 resume 与 record_answer 在 _prepare（目录与回答校验、持锁）之后都调同一个 _settle_ledger。

这里在 services 层钉住各条提前返回的路径；MCP、CLI 前台与 --detach 的公开入口在 tests/interfaces/test_resume_settle.py。
配置、账本都在 tmp_path，后端是假的；"持续读写失败"把账本路径换成目录（打开即 EISDIR），"写后报错"用 Faults('after')。"""
import asyncio
import json
import shutil

import pytest

from tests.services.services_helpers import check_pass, read_events
from tests.services.test_executor_accounting import Faults, chain, charges, ids_match_events
from tests.services.test_executor_run import A, clock, go, pool_env, pool_loop  # noqa: F401
from pulseloop.kernel.ledger import LedgerError
from pulseloop.runtime import ledger_io
from pulseloop.services.resume import record_answer, resume
from pulseloop.services.run import RunOptions, run

pytestmark = pytest.mark.integration

INCOMPLETE = "额度账本补记未完成"


def finished_without_charge(tmp_path, write_loop, pool_env, monkeypatch, run_id="r1", **opts):
    """一次完整跑完的运行：调用真实完成、结果事件带 charge_id，但账本追加与收尾 flush 一直失败 → 账本 0 条。"""
    faults = Faults(monkeypatch)
    faults.down = True
    options = RunOptions(repo=tmp_path / "repo", run_root=tmp_path / "pl", run_id=run_id, **opts)
    out = asyncio.run(run(write_loop(pool_loop("做事", [A]), name=f"{run_id}.json"), options, clock=clock))
    faults.down = False
    monkeypatch.setattr(ledger_io, "append", faults.real)
    assert out.status == "success" and charges(pool_env) == []
    [done] = [e for e in read_events(out.run_dir) if e["type"] == "node_finished" and e["node"] == "implement"]
    assert done["payload"]["charge_id"].startswith("sha256:")
    return out, done["payload"]["charge_id"]


def settled_ok(out):
    """没有"补记未完成"的提醒（resume 另有的设计记录提醒与补账无关，照旧）。"""
    return INCOMPLETE not in (out.warning or "")


def same_business(a, b):
    return (a.status, a.stop_reason, a.reason, a.pause) == (b.status, b.stop_reason, b.reason, b.pause)


def test_record_answer_on_finished_run_settles_exactly_once(tmp_path, repo, write_loop, pool_env, monkeypatch):
    out, cid = finished_without_charge(tmp_path, write_loop, pool_env, monkeypatch)
    log = (out.run_dir / "events.jsonl").read_bytes()
    for _ in range(3):   # MCP 与 --detach 的入口：定局直接返回，不起运行器
        got, passed = asyncio.run(record_answer(out.run_dir, None))
        assert passed is None and same_business(got, out) and got.warning is None
        assert [c["charge_id"] for c in charges(pool_env)] == [cid]          # 不经 _resume 也已补上，且只一条
    for _ in range(2):   # 交替走 CLI 前台 / TUI / 派生运行器的入口
        assert same_business(asyncio.run(resume(out.run_dir, clock=clock)), out)
    [c] = charges(pool_env)
    assert c["charge_id"] == cid and c["node"] == "implement"
    ids_match_events(out.run_dir, pool_env)
    assert (out.run_dir / "events.jsonl").read_bytes() == log   # 补账不写事件：不重跑、不发布、不加人工动作


def test_unanswered_pause_and_note_settle_without_touching_the_pause(tmp_path, repo, write_loop, pool_env, monkeypatch):
    faults = Faults(monkeypatch)
    faults.down = True
    first = go(tmp_path, write_loop, chain(gate=True))
    faults.down = False
    assert first.status == "paused" and charges(pool_env) == []
    log = (first.run_dir / "events.jsonl").read_bytes()
    got, passed = asyncio.run(record_answer(first.run_dir, None))          # 只看不答
    assert passed is None and got.status == "paused" and got.pause["seq"] == first.pause["seq"]
    assert [c["node"] for c in charges(pool_env)] == ["implement"]
    assert (first.run_dir / "events.jsonl").read_bytes() == log
    got, _ = asyncio.run(record_answer(first.run_dir, {"action": "note", "by": "t", "note": "先看看"}))   # 留言：暂停还在
    assert got.status == "paused" and [c["node"] for c in charges(pool_env)] == ["implement"]
    notes = [e for e in read_events(first.run_dir) if e["type"] == "human_action"]
    assert [e["payload"]["action"] for e in notes] == ["note"]
    got, passed = asyncio.run(record_answer(first.run_dir, {"action": "approve", "by": "t", "pause_seq": first.pause["seq"]}))
    assert got is None and passed is None                                   # 回答已写：交运行器接着跑
    assert asyncio.run(resume(first.run_dir, clock=clock)).status == "success"
    assert sorted(c["node"] for c in charges(pool_env)) == ["implement", "second"]
    approvals = [e for e in read_events(first.run_dir) if e["type"] == "human_action" and e["payload"]["action"] == "approve"]
    assert len(approvals) == 1                                              # 补账没有重放审批


@pytest.mark.parametrize("bad", [
    {"action": "approve", "by": "t", "pause_seq": 999},     # 过期暂停
    {"action": "select", "by": "t"},                        # 不在选项里
    {"action": "approve"},                                  # 缺 by
], ids=["stale", "not-an-option", "no-by"])
def test_invalid_answer_is_rejected_before_any_settling(tmp_path, repo, write_loop, pool_env, monkeypatch, bad):
    faults = Faults(monkeypatch)
    faults.down = True
    first = go(tmp_path, write_loop, chain(gate=True))
    faults.down = False
    log = (first.run_dir / "events.jsonl").read_bytes()
    for call in (lambda: asyncio.run(record_answer(first.run_dir, bad))[0], lambda: asyncio.run(resume(first.run_dir, bad, clock=clock))):
        got = call()
        assert got.status == "invalid"
        assert charges(pool_env) == [] and (first.run_dir / "events.jsonl").read_bytes() == log


def test_persistent_ledger_failure_is_reported_then_settled_once_after_recovery(tmp_path, repo, write_loop, pool_env, monkeypatch):
    out, cid = finished_without_charge(tmp_path, write_loop, pool_env, monkeypatch)
    pool_env.unlink(missing_ok=True)
    pool_env.mkdir(parents=True)                                            # 账本路径是目录：读写都 EISDIR
    for got in (asyncio.run(resume(out.run_dir, clock=clock)), asyncio.run(record_answer(out.run_dir, None))[0]):
        assert same_business(got, out)                                     # 业务终态不变
        assert INCOMPLETE in (got.warning or "") and "1 条" in got.warning   # 但明说没补完
    pool_env.rmdir()
    for _ in range(2):
        got = asyncio.run(resume(out.run_dir, clock=clock))
        assert same_business(got, out) and settled_ok(got)
    assert [c["charge_id"] for c in charges(pool_env)] == [cid]


def test_fsync_error_while_settling_is_judged_by_read_back_and_never_doubled(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """补记那次写进去了、append 却报错：返回前按身份读回核对，账本里已有就是补完了，不报未完成，也不再写第二遍。"""
    out, cid = finished_without_charge(tmp_path, write_loop, pool_env, monkeypatch)
    faults = Faults(monkeypatch, "after")
    for got in (asyncio.run(record_answer(out.run_dir, None))[0], asyncio.run(resume(out.run_dir, clock=clock))):
        assert same_business(got, out) and settled_ok(got)
    assert [c["charge_id"] for c in charges(pool_env)] == [cid]
    assert [mode for kind, _, mode in faults.log if kind == "charge"] == ["after"]   # 只写过一次


def test_fsync_error_then_unreadable_ledger_stays_reported(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """写入报错之后账本又读不了：没法确认落盘，这次调用结束时仍报未完成；不会因为读不到就再写一遍。"""
    out, cid = finished_without_charge(tmp_path, write_loop, pool_env, monkeypatch)
    Faults(monkeypatch, "after")
    real_read = ledger_io.read_entries

    async def unreadable_once_written(path, **kw):
        if pool_env.exists() and pool_env.stat().st_size:
            raise LedgerError("注入：账本写进去之后读不了")
        return await real_read(path, **kw)
    monkeypatch.setattr(ledger_io, "read_entries", unreadable_once_written)
    got = asyncio.run(resume(out.run_dir, clock=clock))
    assert same_business(got, out) and INCOMPLETE in got.warning and "1 条" in got.warning
    assert "没走过设计和回读" in got.warning                                    # 别的提醒照旧并列
    assert [c["charge_id"] for c in charges(pool_env)] == [cid]               # 文件里恰好一条
    monkeypatch.setattr(ledger_io, "read_entries", real_read)
    for got in (asyncio.run(resume(out.run_dir, clock=clock)), asyncio.run(record_answer(out.run_dir, None))[0]):
        assert settled_ok(got)
    assert [c["charge_id"] for c in charges(pool_env)] == [cid]


def test_entry_failure_healed_later_in_the_same_resume_leaves_no_stale_warning(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """审计复核 P3 反例：入口补记遇一次写前失败，同一次 resume 里运行器的 reconcile 补齐了——最终不报未完成，
    设计记录提醒照旧；只写成功一次，返回前的核对读到已在就不再写。"""
    out, cid = finished_without_charge(tmp_path, write_loop, pool_env, monkeypatch)
    faults = Faults(monkeypatch, "before")
    got = asyncio.run(resume(out.run_dir, clock=clock))
    assert same_business(got, out) and settled_ok(got) and "没走过设计和回读" in got.warning
    assert [c["charge_id"] for c in charges(pool_env)] == [cid]
    assert [mode for kind, _, mode in faults.log if kind == "charge"] == ["before", None]


def test_entry_failure_on_record_answer_is_retried_once_before_returning(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """record_answer（MCP、--detach）补记之后没有别的步骤：返回前的核对再试写一次，瞬时失败就此补齐，不报未完成。"""
    out, cid = finished_without_charge(tmp_path, write_loop, pool_env, monkeypatch)
    faults = Faults(monkeypatch, "before")
    got, _ = asyncio.run(record_answer(out.run_dir, None))
    assert same_business(got, out) and got.warning is None
    assert [c["charge_id"] for c in charges(pool_env)] == [cid]
    assert [mode for kind, _, mode in faults.log if kind == "charge"] == ["before", None]


def test_partial_backfill_reports_only_what_is_still_missing(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """两笔缺账，只有 second 那笔一直写不进：报"1 条"（不说全部完成，也不把补上的算进去）；恢复后补齐、不重复。"""
    faults = Faults(monkeypatch)
    faults.down = True
    out = go(tmp_path, write_loop, chain())
    faults.down = False
    assert out.status == "success" and charges(pool_env) == []
    real = faults.real

    async def second_stuck(path, entry, **kw):
        if entry.get("node") == "second":
            raise LedgerError("注入：second 那笔一直写不进")
        return await real(path, entry, **kw)
    monkeypatch.setattr(ledger_io, "append", second_stuck)
    for got in (asyncio.run(resume(out.run_dir, clock=clock)), asyncio.run(record_answer(out.run_dir, None))[0]):
        assert same_business(got, out) and INCOMPLETE in got.warning and "：1 条" in got.warning
    assert [c["node"] for c in charges(pool_env)] == ["implement"]
    monkeypatch.setattr(ledger_io, "append", real)
    for got in (asyncio.run(resume(out.run_dir, clock=clock)), asyncio.run(resume(out.run_dir, clock=clock))):
        assert settled_ok(got)
    assert sorted(c["node"] for c in charges(pool_env)) == ["implement", "second"]
    ids_match_events(out.run_dir, pool_env)


def test_settling_does_not_need_the_executors_config(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """补记只读日志、只写账本，本机配置坏了也照补；没定局的运行仍按原口径因配置拒绝回答，不写人工动作。"""
    out, cid = finished_without_charge(tmp_path, write_loop, pool_env, monkeypatch)
    (tmp_path / "executors.json").unlink()
    assert same_business(asyncio.run(record_answer(out.run_dir, None))[0], out)
    assert [c["charge_id"] for c in charges(pool_env)] == [cid]


def test_paused_run_with_broken_config_still_settles_but_takes_no_answer(tmp_path, repo, write_loop, pool_env, monkeypatch):
    faults = Faults(monkeypatch)
    faults.down = True
    first = go(tmp_path, write_loop, chain(gate=True))
    faults.down = False
    (tmp_path / "executors.json").write_text("{坏的")
    log = (first.run_dir / "events.jsonl").read_bytes()
    approve = {"action": "approve", "by": "t", "pause_seq": first.pause["seq"]}
    for got in (asyncio.run(resume(first.run_dir, approve, clock=clock)), asyncio.run(record_answer(first.run_dir, approve))[0]):
        assert got.status == "invalid" and got.errors[0]["code"] == "BAD_EXECUTORS_CONFIG"
    assert (first.run_dir / "events.jsonl").read_bytes() == log            # 没有人工动作落盘
    assert [c["node"] for c in charges(pool_env)] == ["implement"]           # 账照补，只补一次


def test_finished_run_with_cleaned_worktree_settles_from_the_log(tmp_path, repo, write_loop, pool_env, monkeypatch):
    out, cid = finished_without_charge(tmp_path, write_loop, pool_env, monkeypatch, cleanup=True)
    assert not (out.run_dir / "workspace").exists()                         # 定局后工作树已清理
    got, _ = asyncio.run(record_answer(out.run_dir, None))
    assert same_business(got, out) and [c["charge_id"] for c in charges(pool_env)] == [cid]
    assert same_business(asyncio.run(resume(out.run_dir, clock=clock)), out)
    assert len(charges(pool_env)) == 1 and not (out.run_dir / "workspace").exists()


def test_terminal_call_without_missing_charges_keeps_everything(tmp_path, repo, write_loop, pool_env):
    out = go(tmp_path, write_loop, pool_loop("做事", [A]))
    ledger, log = pool_env.read_bytes(), (out.run_dir / "events.jsonl").read_bytes()
    for got in (asyncio.run(record_answer(out.run_dir, None))[0], asyncio.run(resume(out.run_dir, clock=clock))):
        assert same_business(got, out) and settled_ok(got)
    assert pool_env.read_bytes() == ledger and (out.run_dir / "events.jsonl").read_bytes() == log


def test_loop_without_executor_pool_never_touches_the_ledger(tmp_path, repo, write_loop, pool_env):
    loop = {"schema": "pulseloop.loop/2", "name": "plain", "nodes": {"tests": {"kind": "check", "params": check_pass()}},
            "edges": []}
    out = asyncio.run(run(write_loop(loop), RunOptions(repo=repo, run_root=tmp_path / "pl", run_id="p1"), clock=clock))
    assert out.status == "success"
    shutil.rmtree(pool_env.parent, ignore_errors=True)
    for got in (asyncio.run(record_answer(out.run_dir, None))[0], asyncio.run(resume(out.run_dir, clock=clock))):
        assert same_business(got, out) and settled_ok(got)
    assert not pool_env.parent.exists()                                     # 连账本目录都没建


def test_old_log_without_charge_ids_is_left_alone(tmp_path, repo, write_loop, pool_env, monkeypatch):
    """旧日志（结果事件没有 charge_id）：按兼容策略不补，公开入口也一样。"""
    out, _ = finished_without_charge(tmp_path, write_loop, pool_env, monkeypatch)
    path = out.run_dir / "events.jsonl"
    from pulseloop.kernel import events as E
    rows = []
    for e in read_events(out.run_dir):   # 改写成旧格式：去掉 charge_id 并按旧公式重算 id（模拟升级前写下的日志）
        if e["type"] in ("node_finished", "node_failed"):
            e["payload"].pop("charge_id", None)
            e["id"] = E.event_id(e["run_id"], e["type"], e["round"], e["branch"], e.get("node"), e.get("attempt"), e["payload"])
        rows.append(json.dumps(e, ensure_ascii=False))
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    for got in (asyncio.run(record_answer(out.run_dir, None))[0], asyncio.run(resume(out.run_dir, clock=clock))):
        assert got.status == "success" and settled_ok(got)
    assert charges(pool_env) == []

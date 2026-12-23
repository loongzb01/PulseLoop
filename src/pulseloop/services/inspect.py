"""inspect：读运行目录，返回状态投影、摘要和进度文字。只读：不截断半行、不执行。
三者出自同一次读日志、同一次折叠：调用方拼一个响应时不必（也不该）再读第二次，否则中间别人追加的事件会让各字段对不上。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from pulseloop.kernel import driver
from pulseloop.kernel.state import EMPTY, State, fold, thaw, to_plain
from pulseloop.kernel.store import Store, StoreError

from .common import Outcome, parse_ts, check_definition, make_clock, run_dir_problem, usage_out
from .progress import TORN_WARNING, bad_cursor, render, status_of

def _ratio(used: float, limit: float) -> float:
    if limit == 0:
        return 1.0 if used >= 0 else 0.0
    return used / limit


def budget_ratio(loop: dict, state: State, now: str) -> dict:
    """每项预算用了多少（0~1+）；零预算按已达上限（1.0，保持有限 JSON 数）计。"""
    budget = (loop.get("boundary") or {}).get("budget") or {}
    out: dict = {}
    if budget.get("cost") is not None:
        out["cost"] = _ratio(state.usage.get("costs", EMPTY).get(budget.get("currency", "USD"), 0), budget["cost"])
    if budget.get("tokens") is not None:
        out["tokens"] = _ratio(driver._tokens(state), budget["tokens"])
    if budget.get("minutes") is not None and state.run:
        elapsed = (parse_ts(now) - parse_ts(state.run["started_at"])).total_seconds() / 60
        out["minutes"] = _ratio(elapsed, budget["minutes"])
    if budget.get("rounds") is not None:
        out["rounds"] = _ratio(driver.finished_rounds(state), budget["rounds"])
    return out

async def inspect(run_dir: str | Path, *, since_seq: int = 0, clock: Callable | None = None,
                  hooks: Any = None) -> Outcome:
    """data = {summary, state, progress}；progress 是 progress.render(同一批事件, since_seq) 的 {lines, tail, seq, status, pause}。"""
    if bad_cursor(since_seq):
        return Outcome("invalid", errors=bad_cursor(since_seq))
    run_dir = Path(run_dir).resolve()
    problem = run_dir_problem(run_dir, origin=False)
    if problem is not None:
        return problem
    store = Store(Path(run_dir))
    try:
        events = store.read_events()
        if not events:
            raise ValueError("日志为空")
        loop = store.loop()
        check_definition(events, loop)
        state = fold(events, loop=loop)
    except (StoreError, ValueError) as e:
        return run_dir_problem(run_dir, e, origin=False)
    now = events[-1]["ts"] if state.status == "finished" else make_clock(clock)()
    currency = ((loop.get("boundary") or {}).get("budget") or {}).get("currency", "USD")
    nodes = {b: {n: {"status": ns["status"], "attempts": ns["attempts"], "usage": thaw(ns["usage"]),
                     "session_id": ns["session_id"]} for n, ns in branch.items()}
             for b, branch in state.nodes.items()}
    summary = {
        "status": status_of(state), "run": thaw(state.run), "events": len(events), "torn_tail": store.torn_tail is not None,
        "nodes": nodes, "pause": thaw(state.pause), "frontier": list(state.frontier), "pruned": list(state.pruned),
        "rounds": [thaw(r) for r in state.rounds], "decision": thaw(state.last_decision),
        "usage": usage_out(state.usage, currency),
        "usage_by_branch": {b: usage_out(u, currency) for b, u in state.usage_by_branch.items()},
        "budget": budget_ratio(loop, state, now), "result": thaw(state.result),
    }
    return Outcome(summary["status"], store.dir, stop_reason=state.stop_reason, reason=state.run.get("reason"), pause=summary["pause"],
                   seq=state.last_seq, warning=TORN_WARNING if store.torn_tail is not None else None,
                   data={"summary": summary, "state": to_plain(state),
                         "progress": render(loop, events, since_seq, torn_tail=store.torn_tail is not None, state=state)})

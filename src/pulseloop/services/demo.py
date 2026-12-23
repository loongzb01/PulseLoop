"""demo：回放录好的事件日志，不需要 key。按原始时间间隔除以 speed 逐条等待，经 hooks.on_event(event, state) 吐出。"""
from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from pathlib import Path
from typing import Any, Awaitable, Callable

from pulseloop.kernel import store
from pulseloop.kernel.state import State, reduce, to_plain

from .common import Outcome, parse_ts, call_hook, check_definition, run_dir_problem
from .inspect import status_of

async def feed(events: list[dict], loop: dict | None, hooks: Any, *, speed: float = 0.0, max_gap: float | None = None,
               sleep: Callable[[float], Awaitable] = asyncio.sleep, where: str = "") -> State:
    """逐条折叠事件并以 (event, state) 交给 hooks.on_event；speed>0 时按原始间隔 / speed 等待。demo、replay、resume(history) 共用。
    events 必须已经严格读过（read_events_strict 或 Store.read_events：逐行过 schema、核对 id），这里不再重复过 schema；
    where 现在不用了，留着让现有调用方（resume）不必改。"""
    check_definition(events, loop)
    state, prev = State(), None
    for ev in events:
        if prev is not None and speed > 0:
            gap = max(0.0, (parse_ts(ev["ts"]) - parse_ts(prev)).total_seconds() / speed)
            await sleep(min(gap, max_gap) if max_gap is not None else gap)
        prev = ev["ts"]
        state = reduce(state, ev, loop=loop)
        await call_hook(hooks, "on_event", ev, state)
    return state

async def demo(source: str | Path, *, speed: float = 20.0, max_gap: float | None = None,
               sleep: Callable[[float], Awaitable] = asyncio.sleep, clock: Callable | None = None,
               hooks: Any = None) -> Outcome:
    """source：events.jsonl 文件，或含 events.jsonl 的运行目录（有 loop.json 就核对作废依据）。max_gap 封顶单次等待秒数。"""
    return await _demo(source, speed=speed, max_gap=max_gap, sleep=sleep, hooks=hooks)


async def _demo(source: str | Path, *, speed: float, max_gap: float | None, sleep: Callable[[float], Awaitable],
                hooks: Any, dir_checked: bool = False) -> Outcome:
    """dir_checked：调用方（replay）已经对这个运行目录做过 run_dir_problem，不再做第二遍。"""
    if speed < 0:
        return Outcome("invalid", errors=[{"code": "BAD_ARGS", "message": f"speed 不能为负：{speed}",
                                           "at": "", "fix": "--speed 取 0（不等）或正数"}])
    path = Path(source).resolve()
    events_path = path / "events.jsonl" if path.is_dir() else path
    loop_path = events_path.parent / "loop.json"
    if not events_path.exists():
        return Outcome("invalid", errors=[{"code": "BAD_PATH", "message": f"{events_path} 不存在", "at": "", "fix": ""}])
    if not path.is_dir() and path.name != "events.jsonl":
        return Outcome("invalid", errors=[{"code": "BAD_PATH", "message": f"{path} 是普通文件，不是运行目录或 events.jsonl",
                                           "at": "", "fix": ""}])
    if path.is_dir() and not dir_checked:
        problem = run_dir_problem(path, origin=False)
        if problem is not None:
            return problem
    try:
        loop = json.loads(loop_path.read_text(encoding="utf-8")) if loop_path.exists() else None
        source_store = store.Store(events_path.parent)
        events = source_store.read_events()
        if source_store.torn_tail:
            raise ValueError("日志尾行不完整")
        if not events:
            raise ValueError("events.jsonl 为空")
        state = await feed(events, loop, hooks, speed=speed, max_gap=max_gap, sleep=sleep, where=str(events_path))
    except (OSError, ValueError, store.StoreError) as e:
        return run_dir_problem(events_path.parent, e, origin=False)
    plain = to_plain(state)
    return Outcome(status_of(state), events_path.parent, stop_reason=state.stop_reason, pause=deepcopy(plain["pause"]),
                   data={"events": len(events), "state": plain})

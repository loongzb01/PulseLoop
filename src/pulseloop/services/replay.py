"""只读回放完整运行目录；与 demo 共用定义、日志校验和事件交付。"""
import asyncio
from pathlib import Path
from typing import Any, Callable

from .common import Outcome, run_dir_problem
from .demo import _demo

async def replay(run_dir: str | Path, *, speed: float = 0.0, clock: Callable | None = None, hooks: Any = None) -> Outcome:
    """目录只过一遍 run_dir_problem：这里查过，交给 demo 时不再查。"""
    run_dir = Path(run_dir).resolve()
    problem = run_dir_problem(run_dir, origin=False)
    if problem is not None:
        return problem
    return await _demo(run_dir, speed=speed, max_gap=None, sleep=asyncio.sleep, hooks=hooks, dir_checked=True)

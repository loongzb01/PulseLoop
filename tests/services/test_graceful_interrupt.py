"""优雅中断当场收尾；写失败仍由 resume 补齐。"""
import asyncio
import os
import selectors
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from pulseloop.kernel import types
from pulseloop.kernel.state import fold
from pulseloop.services.common import Hooks
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, Runner, run
from tests.services.services_helpers import read_events
from tests.services.test_fix_services import opts, program_loop

pytestmark = pytest.mark.integration
SRC = str(Path(__file__).resolve().parents[2] / "src")  # S4：子进程用绝对路径，不依赖 pytest 的启动目录


def gate_loop():
    return {"schema": "pulseloop.loop/2", "name": "audit", "nodes": {
        "g": {"kind": "gate", "params": {"mode": "all_pass"}, "ends": "success"}}, "edges": []}


def test_sigint_persists_interrupted_and_resume_is_idempotent(tmp_path, repo, write_loop):
    loop = gate_loop()
    path = write_loop(loop)
    root = tmp_path / "sigint runs"
    code = '''
import asyncio, signal, sys
signal.signal(signal.SIGINT, signal.default_int_handler)  # W5：从后台 shell 起的 pytest 会让子进程继承“忽略 SIGINT”，先恢复默认
from pulseloop.services.run import run, RunOptions
from pulseloop.services.common import Hooks
async def hold(event, state):
    if event['type'] == 'node_started':
        print('INT_READY', flush=True)
        await asyncio.Event().wait()
try:
    asyncio.run(run(sys.argv[1], RunOptions(repo=sys.argv[2], run_root=sys.argv[3], run_id='sigint'), hooks=Hooks(on_event=hold)))
except KeyboardInterrupt:
    pass
'''
    proc = subprocess.Popen([sys.executable, "-c", code, str(path), str(repo), str(root)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, "PYTHONPATH": SRC})
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            assert selector.select(20), "run 未到 node_started 握手"
            assert proc.stdout.readline().strip() == "INT_READY"
        os.kill(proc.pid, signal.SIGINT)
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=10)

    run_dir = root / "runs/audit/sigint"
    before = read_events(run_dir)
    assert before[-1]["type"] == "node_failed"
    assert before[-1]["payload"]["result"]["error"]["kind"] == "interrupted"
    assert not any(e["type"] == "run_finished" for e in before)

    done = asyncio.run(resume(run_dir))
    assert done.status == "success"
    events = read_events(run_dir)
    assert events[:len(before)] == before
    failed = [e for e in events if e["type"] == "node_failed"]
    assert len(failed) == 1 and failed[0]["payload"]["result"]["error"]["kind"] == "interrupted"
    assert [(e["node"], e["attempt"]) for e in events if e["type"] == "node_started"] == [("g", 1), ("g", 2)]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert fold(events, loop=loop).status == "finished"
    assert all(not types.validate("event", e) for e in events)


def test_interrupted_write_failure_is_backfilled_by_resume(tmp_path, repo, write_loop, monkeypatch):
    from pulseloop.runtime.nodes import base

    loop = program_loop(
        "from pathlib import Path; import json,sys; d=Path(json.load(sys.stdin)['run_dir']); "
        "p=Path('partial'); marker=d/'rerun'; assert not marker.exists() or not p.exists(); "
        "p.write_text('BAD') if not marker.exists() else None; marker.touch(); print('{}')")
    original_node_run = base.run
    cut = []

    async def interrupt(ctx, **kwargs):
        result = await original_node_run(ctx, **kwargs)
        if not cut:
            cut.append(True)
            raise asyncio.CancelledError()
        return result

    monkeypatch.setattr(base, "run", interrupt)
    original_emit = Runner.emit
    failed = []

    async def fail_once(self, event):
        error = (event["payload"].get("result") or {}).get("error") or {}
        if event["type"] == "node_failed" and error.get("kind") == "interrupted" and not failed:
            failed.append(True)
            raise OSError("disk full")
        return await original_emit(self, event)

    monkeypatch.setattr(Runner, "emit", fail_once)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    run_dir = tmp_path / "runs/runs/fixes/r1"
    assert not [e for e in read_events(run_dir) if e["type"] == "node_failed"]
    assert (run_dir / "workspace/partial").exists()
    assert failed == [True]

    monkeypatch.setattr(Runner, "emit", original_emit)
    done = asyncio.run(resume(run_dir))
    assert done.status == "success"
    assert not (run_dir / "workspace/partial").exists()
    events = read_events(run_dir)
    failed_events = [e for e in events if e["type"] == "node_failed"]
    assert len(failed_events) == 1
    assert failed_events[0]["payload"]["result"]["error"]["kind"] == "interrupted"
    assert [(e["node"], e["attempt"]) for e in events if e["type"] == "node_started"] == [("work", 1), ("work", 2)]
    assert all(not types.validate("event", e) for e in events)

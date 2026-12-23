"""审计剩余项：坏元数据、作废规则恢复、真实 SIGKILL 窗口。"""
import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from pulseloop.kernel import types
from pulseloop.kernel.state import fold
from pulseloop.services.common import Hooks
from pulseloop.services.inspect import inspect
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import read_events

pytestmark = pytest.mark.integration
SRC = str(Path(__file__).resolve().parents[2] / "src")  # T7：不依赖 pytest 启动目录


def gate_loop():
    return {'schema': 'pulseloop.loop/2', 'name': 'audit', 'nodes': {
        'g': {'kind': 'gate', 'params': {'mode': 'all_pass'}, 'ends': 'success'}}, 'edges': []}


@pytest.mark.parametrize('file', ['origin.json', 'loop.json'])
@pytest.mark.parametrize('bad', ['{', '{}', '[]'])
def test_corrupt_metadata_is_classified(tmp_path, repo, write_loop, file, bad):
    out = asyncio.run(run(write_loop(gate_loop()), RunOptions(repo=repo, run_root=tmp_path / 'run root')))
    target = out.run_dir / file
    target.write_text(bad)
    before = (out.run_dir / 'events.jsonl').read_bytes()
    for service in (resume, inspect):
        broken = asyncio.run(service(out.run_dir))
        assert broken.status == 'invalid'
        assert broken.errors[0]['code'] == 'RUN_DIR_CORRUPT'
        assert broken.errors[0]['hint'] and 'run ' in broken.errors[0]['fix']
    assert (out.run_dir / 'events.jsonl').read_bytes() == before


@pytest.mark.parametrize('slot', ['accept', 'decide'])
@pytest.mark.parametrize('behavior', ['exit', 'shape', 'wrong_slot'])
def test_invalid_rule_record_survives_resume_without_rerun(tmp_path, repo, write_loop, slot, behavior):
    counter = tmp_path / 'program calls'
    output = {'decision': 'continue'} if slot == 'accept' else {'accept': True}
    code = (f"from pathlib import Path; p=Path({str(counter)!r}); "
            "p.write_text(p.read_text()+'x' if p.exists() else 'x'); " +
            ('raise SystemExit(7)' if behavior == 'exit' else
             f'print({json.dumps(output) if behavior == "wrong_slot" else "{}"!r})'))
    loop = gate_loop()
    program = {'argv': [sys.executable, '-c', code], 'timeout_seconds': 10}
    loop['iteration'] = {'max_rounds': 2, slot: {'program': program} if slot == 'accept' else program}
    path = write_loop(loop)
    def crash(event, state):
        if event['type'] == 'rule_evaluated':
            raise asyncio.CancelledError()
    opts = RunOptions(repo=repo, run_root=tmp_path / 'runs', run_id='invalid-rule')
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(path, opts, hooks=Hooks(on_event=crash)))
    run_dir = tmp_path / 'runs/runs/audit/invalid-rule'
    before = read_events(run_dir)
    rule = before[-1]
    assert rule['type'] == 'rule_evaluated' and rule['payload']['invalidated'] is True
    assert rule['payload']['output']['error'] == ('exit_code' if behavior == 'exit' else 'invalid_output')
    assert rule['seq'] in fold(before, loop=loop).rounds[-1]['invalidated_rules']
    done = asyncio.run(resume(run_dir))
    assert (done.status, done.stop_reason) == ('failure', 'unrecoverable')
    assert counter.read_text() == 'x'
    after = read_events(run_dir)
    assert sum(e['type'] == 'rule_evaluated' for e in after) == 1
    assert all(not types.validate('event', e) for e in after)
    assert asyncio.run(resume(run_dir)).status == 'failure'
    assert read_events(run_dir) == after


def test_sigkill_run_process_resumes_orphan(tmp_path, repo, write_loop):
    loop = gate_loop()
    path = write_loop(loop)
    root = tmp_path / 'killed runs'
    # 握手在 node_started 已经 fsync 之后；等待父进程 SIGKILL，不靠睡眠猜窗口。
    code = '''
import asyncio, sys
from pulseloop.services.run import run, RunOptions
from pulseloop.services.common import Hooks
async def hold(event, state):
    if event['type'] == 'node_started':
        print('ORPHAN_READY', flush=True)
        await asyncio.Event().wait()
asyncio.run(run(sys.argv[1], RunOptions(repo=sys.argv[2], run_root=sys.argv[3], run_id='killed'), hooks=Hooks(on_event=hold)))
'''
    proc = subprocess.Popen([sys.executable, '-c', code, str(path), str(repo), str(root)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, 'PYTHONPATH': SRC})
    import selectors
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            assert selector.select(20), 'run 未到 node_started 握手'
            assert proc.stdout.readline().strip() == 'ORPHAN_READY'
        os.kill(proc.pid, signal.SIGKILL)
        assert proc.wait(timeout=10) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=10)
    run_dir = root / 'runs/audit/killed'
    before = read_events(run_dir)
    assert before[-1]['type'] == 'node_started'
    done = asyncio.run(resume(run_dir))
    assert done.status == 'success'
    events = read_events(run_dir)
    assert events[:len(before)] == before
    assert [e['seq'] for e in events] == list(range(1, len(events) + 1))
    assert len({e['id'] for e in events}) == len(events)
    failed = [e for e in events if e['type'] == 'node_failed']
    assert len(failed) == 1 and failed[0]['payload']['result']['error']['kind'] == 'interrupted'
    assert [(e['node'], e['attempt']) for e in events if e['type'] == 'node_started'] == [('g', 1), ('g', 2)]
    assert fold(events, loop=loop).status == 'finished'
    assert all(not types.validate('event', e) for e in events)

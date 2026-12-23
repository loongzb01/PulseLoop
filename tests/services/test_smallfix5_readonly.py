"""T8：公开 services 真跑，持锁方释放前逐条核对缓存与严格磁盘读取；仅测试。"""
import asyncio
import pytest
from pulseloop.kernel.state import freeze, thaw
from pulseloop.kernel.store import Store, read_events_strict
from pulseloop.services.common import Hooks
from pulseloop.services.run import RunOptions, run
from pulseloop.services.resume import record_answer, resume
from tests.services.services_helpers import read_events
from tests.services.test_run_variants import ui_loop

pytestmark = pytest.mark.integration


def assert_cache_matches_disk(store):
    assert store._lock_fd is not None and store._events is not None
    assert [thaw(e) for e in store._events] == read_events_strict(store.events_path), 'T8: event cache mutated'


def watch_close(monkeypatch, corrupt=False):
    original = Store.close
    checked = []
    def checked_close(store):
        try:
            if store._lock_fd is not None and store._events:
                if corrupt:
                    event = thaw(store._events[0])
                    event['payload']['vars']['t8-corruption'] = True
                    store._events[0] = freeze(event)
                assert_cache_matches_disk(store)
                checked.append((store.dir, len(store._events)))
        finally:
            original(store)
    monkeypatch.setattr(Store, 'close', checked_close)
    return checked


def gate_loop(mode='all_pass'):
    return {'schema': 'pulseloop.loop/2', 'name': 'readonly', 'edges': [],
            'nodes': {'gate': {'kind': 'gate', 'params': {'mode': mode, 'prompt': 'continue?'}}}}


@pytest.mark.parametrize('scenario', ['rounds_retry', 'pause_resume', 'parallel'])
def test_t8_service_consumers_preserve_locked_events(tmp_path, repo, write_loop, monkeypatch, scenario):
    checked = watch_close(monkeypatch)
    loop = gate_loop()
    variables = {}
    if scenario == 'rounds_retry':
        loop = ui_loop(tmp_path, [{'found': True}], [{'found': False}, {'found': True}])
        loop['iteration'] = {'max_rounds': 2}
        variables = {'instruction': 'test'}
        read_public = Store.read_events

        def require_readonly(store):
            assert store._events is None, "无 Hooks 的持锁运行应共享只读日志"
            return read_public(store)

        monkeypatch.setattr(Store, "read_events", require_readonly)
    elif scenario == 'pause_resume':
        loop = gate_loop('human')
    else:
        loop['nodes'].update({name: {'kind': 'notify', 'params': {'message': name}} for name in ('left', 'right')})
        loop['nodes']['join'] = {'kind': 'gate', 'params': {'mode': 'all_pass'}}
        loop['edges'] = [{'from': 'gate', 'to': n} for n in ('left', 'right')] + [
                        {'from': n, 'to': 'join'} for n in ('left', 'right')]
    out = asyncio.run(run(write_loop(loop), RunOptions(repo=repo, run_root=tmp_path/'runs', run_id='t8',
                                                     vars=variables, max_parallel=2)))
    if scenario == 'pause_resume':
        assert out.status == 'paused'
        recorded, passed = asyncio.run(record_answer(out.run_dir, {'action': 'approve', 'by': 'test'}))
        assert recorded is None
        observed = []

        def edit_history(event, _state):
            if event["type"] == "run_started":
                event["payload"]["vars"]["callback-only"] = [{"value": 1}]
                event["payload"]["vars"]["callback-only"][0]["value"] = 2
                observed.append(event["seq"])

        out = asyncio.run(resume(out.run_dir, passed, history=True, hooks=Hooks(on_event=edit_history)))
        assert observed[0] == 1
        assert len(checked) >= 3  # run、record_answer、resume 各自持锁释放前都比较
    assert out.status == 'success', out
    events = read_events(out.run_dir)
    assert checked and checked[-1] == (out.run_dir, len(events))
    if scenario == 'rounds_retry':
        assert sum(e['type'] == 'round_finished' for e in events) == 2
        assert any(e['type'] == 'retry_scheduled' for e in events)
    if scenario == 'parallel':
        starts = [e['seq'] for e in events if e['type'] == 'node_started' and e.get('node') in ('left', 'right')]
        finishes = [e['seq'] for e in events if e['type'] == 'node_finished' and e.get('node') in ('left', 'right')]
        assert len(starts) == len(finishes) == 2
        assert max(starts) < min(finishes), 'both parallel legs must actually be in flight'


def test_t8_oracle_detects_deliberate_cache_mutation(tmp_path, repo, write_loop, monkeypatch):
    watch_close(monkeypatch, corrupt=True)
    with pytest.raises(AssertionError, match='T8: event cache mutated'):
        asyncio.run(run(write_loop(gate_loop()), RunOptions(repo=repo, run_root=tmp_path/'runs', run_id='t8-control')))

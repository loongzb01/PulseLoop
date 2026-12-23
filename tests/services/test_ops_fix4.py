"""J 线 ops-fix4：回答、并发额度、GC、共享运行根与 torn-tail 直接回归。"""
import asyncio
import json
import sys
from pathlib import Path

import pytest

from pulseloop.kernel.events import digest
from pulseloop.kernel.store import Store
from pulseloop.services import detach, executor_run
from pulseloop.services.inspect import inspect
from pulseloop.services.progress import progress
from pulseloop.services.resume import _safe_answer, record_answer, resume
from pulseloop.services.run import Runner, RunOptions, run
from tests.services.services_helpers import git, read_events
from tests.services.test_detach import gate_loop
from tests.services.test_gc_services import NOW, collect, make_run
from tests.services.test_usage_probe_services import CC, OC, CONFIG

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('entry', ['resume', 'record_answer'])
@pytest.mark.parametrize('node_file', [False, True])
def test_j1_answer_note_redacts_allowed_environment(repo, write_loop, tmp_path, monkeypatch, entry, node_file):
    """J1（C2）：两入口按整份 loop/env（含 node_file）脱敏，because 同步脱敏。"""
    secret = 'j1-synthetic-secret-0123456789'
    monkeypatch.setenv('J1_SECRET', secret)
    loop = gate_loop()
    file = write_loop(loop)
    if node_file:
        definition = {'schema': 'pulseloop.node/2', 'node_id': 'work', 'input': 'json_stdin', 'output': 'json_stdout', 'command': {'argv': [sys.executable, '-c', "print('{}')"]},
                      'timeout_seconds': 30, 'output_schema': {'type': 'object'}, 'env': ['J1_SECRET']}
        # node_file paths resolve relative to the original loop file.
        (file.parent / 'work.node.json').write_text(json.dumps(definition))
        loop['nodes']['work']['params'] = {'node_file': 'work.node.json'}
    else:
        loop['nodes']['work']['params']['env'] = ['J1_SECRET']
    file.write_text(json.dumps(loop))
    out = asyncio.run(run(file, RunOptions(repo=repo, run_root=tmp_path/'root', run_id='j1')))
    assert out.status == 'paused', out
    answer = {'action': 'note', 'by': 'human', 'note': 'checked '+secret}
    if entry == 'resume':
        result = asyncio.run(resume(out.run_dir, answer))
    else:
        result, _ = asyncio.run(record_answer(out.run_dir, answer))
    assert result.status == 'paused'
    raw = (out.run_dir/'events.jsonl').read_text()
    assert secret not in raw
    human = [e for e in read_events(out.run_dir) if e['type'] == 'human_action'][-1]
    assert human['payload']['note'] == 'checked '+digest(secret)
    assert digest(secret) in human['because']
    free_text = {'action': 'restart', 'by': secret, 'via': secret, 'note': secret,
                 'selection': [secret], 'restart_from': secret}
    safe = asyncio.run(_safe_answer(Runner(Store(out.run_dir)), free_text))
    assert safe == {**dict.fromkeys(('by', 'via', 'note', 'restart_from'), digest(secret)),
                    'action': 'restart', 'selection': [digest(secret)]}
    assert asyncio.run(_safe_answer(Runner(Store(out.run_dir)), {'action': 'note', 'note': 'ordinary comment'})) == {
        'action': 'note', 'note': 'ordinary comment'}


@pytest.mark.parametrize('file_ledger', [False, True])
@pytest.mark.parametrize('failure', [False, True])
def test_j2_waiting_picker_refreshes_and_obeys_failure_backoff(tmp_path, monkeypatch, file_ledger, failure):
    """J2（C3）：锁内发布探测结果，排队者刷新快照或遵守失败退避。"""
    monkeypatch.setattr(executor_run.cfg, 'incapable', lambda *a, **kw: {})
    class Backend:
        calls = 0
        async def quota_status(self, env):
            self.calls += 1
            await asyncio.sleep(.02)
            return {'ok': False, 'message': 'offline'} if failure else {'ok': True, 'windows': [{'window':'5h','used_pct':99}]}
    async def scenario():
        backend = Backend()
        picker = executor_run.Picker(CONFIG, ledger=tmp_path/'ledger.jsonl' if file_ledger else [],
                                     clock=lambda: NOW.isoformat(), probe_backend=lambda _:backend)
        choices = await asyncio.gather(*(picker.choose([CC,OC], read_only=False) for _ in range(2)))
        assert backend.calls == 1
        assert [c['chosen'] for c in choices] == [CC if failure else OC]*2
        await picker.choose([CC,OC], read_only=False)
        assert backend.calls == 1
    asyncio.run(scenario())


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path/'home'; home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    return home


@pytest.mark.parametrize('container', [False, True])
def test_j3_scan_failure_keeps_path_and_other_candidates_continue(repo, isolated_home, monkeypatch, container):
    """J3（C4）：扫描失败记 keep，其他候选删除完整记账。"""
    p = make_run(repo, 'old'); nodes = p/'nodes'
    good = nodes/'a-sentinel'; good.write_text('eligible')
    bad = nodes/'z-unreadable'; bad.mkdir(); (bad/'payload').write_text('keep')
    original = Path.iterdir
    denied = nodes if container else bad
    def iterdir(path):
        if path == denied: raise PermissionError('denied '+str(path))
        return original(path)
    monkeypatch.setattr(Path, 'iterdir', iterdir)
    out = collect(repo, days=0, keep=0, apply=True)
    assert out.status == 'success' and not out.errors
    items = out.data['items']
    assert any(i['action']=='keep' and str(denied) in i['reason'] for i in items)
    assert (bad/'payload').exists()
    assert good.exists() == container
    if not container:
        assert any(i['path']==str(good) and i['action']=='deleted' for i in items)
    assert all((p/n).exists() for n in ('loop.json','events.jsonl','origin.json'))


def test_j3_runs_symlink_is_structured_keep(repo, isolated_home, tmp_path):
    """J3（C4）：runs 容器链接保持不变，返回带路径 keep。"""
    target=tmp_path/'target'; target.mkdir(); (target/'sentinel').write_text('keep')
    root=repo/'.pulseloop'; root.mkdir(); (root/'runs').symlink_to(target, target_is_directory=True)
    out=collect(repo, days=0, keep=0, apply=True)
    assert out.status == 'success'
    assert any(i['action']=='keep' and str(root/'runs') in i['reason'] for i in out.data['items'])
    assert (target/'sentinel').read_text() == 'keep'


def test_j3_apply_failure_records_previous_and_later_deletions(repo, isolated_home, monkeypatch):
    """J3（C4）：逐候选失败 GC_FAILED，既有删除与后续删除都保留。"""
    p=make_run(repo,'old'); nodes=p/'nodes'
    candidates=[nodes/name for name in ('a-first','b-failed','c-last')]
    for path in candidates: path.write_text('eligible')
    original=Path.unlink
    def unlink(path, *a, **kw):
        if path == candidates[1]: raise PermissionError('injected '+str(path))
        return original(path,*a,**kw)
    monkeypatch.setattr(Path,'unlink',unlink)
    out=collect(repo,days=0,keep=0,apply=True)
    assert out.status=='invalid'
    assert [e['code'] for e in out.errors]==['GC_FAILED']
    assert out.errors[0]['at']==str(candidates[1])
    items={i['path']:i for i in out.data['items']}
    assert [items[str(p)]['action'] for p in candidates]==['deleted','error','deleted']
    assert [p.exists() for p in candidates]==[False,True,False]


def test_j4_failed_spawn_preserves_shared_ignore_and_other_run_publishes(repo, write_loop, tmp_path):
    """J4（C6）：真实独立运行器交错，失败者清理后 good 仍可发布。"""
    root=repo/'.pulseloop'
    bad={'schema':'pulseloop.loop/2','name':'bad','nodes':{'a':{'kind':'agent','params':{'task':'never','executors':[OC]}}},'edges':[]}
    good={'schema':'pulseloop.loop/2','name':'good','nodes':{
        'g':{'kind':'gate','params':{'mode':'human','prompt':'approve?'}},
        'w':{'kind':'program','timeout_seconds':30,'params':{'argv':[sys.executable,'-c',"from pathlib import Path;Path('out.txt').write_text('approved');print('{}')"]}}},
        'edges':[{'from':'g','to':'w'}],'publish':{'to':'main'}}
    async def scenario():
        spawned=[]
        try:
            for name,loop in [('bad',bad),('good',good)]:
                file=write_loop(loop, name+'.json')
                sp=detach.spawn(root/'runs'/name/'r1',{'op':'run','loop':str(file),'repo':str(repo),'run_root':str(root),'run_id':'r1','cleanup':True})
                spawned.append(sp)
                await detach.until_stop(sp.run_dir,0,30,sp)
                sp.proc.wait(10)
            a,b=spawned
            assert not detach.has_events(a.run_dir)
            assert progress(b.run_dir)['status']=='paused'
            detach.discard_if_unused(a)
            assert (root/'.gitignore').read_text()=='*\n'
            assert not a.run_dir.exists()
            assert git(repo,'status','--porcelain')==''
            await record_answer(b.run_dir,{'action':'approve','by':'human'})
            done=await resume(b.run_dir,options=RunOptions(cleanup=True))
            assert done.status=='success', done
            assert 'out.txt' in git(repo,'ls-tree','--name-only','main').splitlines()
        finally:
            for sp in spawned:
                if sp.proc.poll() is None: sp.proc.kill()
                sp.proc.wait(10)
    asyncio.run(scenario())


@pytest.mark.parametrize('tail', [b'{"seq":', b'{}', b'\xff'])
def test_j6_torn_tail_warns_in_inspect_and_progress_without_writing(repo, write_loop, tmp_path, tail):
    """J6（C-S2）：完全复用 Store 的未换行尾段定义，两个只读入口同提示。"""
    out=asyncio.run(run(write_loop(gate_loop()), RunOptions(repo=repo,run_root=tmp_path/'root',run_id='torn')))
    assert out.status=='paused'
    path=out.run_dir/'events.jsonl'; original=path.read_bytes(); path.write_bytes(original+tail)
    before={p.name:(p.read_bytes(),p.stat().st_mtime_ns) for p in out.run_dir.iterdir() if p.is_file()}
    inspected=asyncio.run(inspect(out.run_dir)); rendered=progress(out.run_dir)
    warning='日志末行不完整，下次写入时修复'
    assert inspected.status=='paused' and inspected.warning==warning
    assert inspected.data['summary']['torn_tail'] is True
    assert warning in inspected.data['progress']['lines']
    assert rendered['status']=='paused' and warning in rendered['lines']
    assert rendered==inspected.data['progress']
    assert {p.name:(p.read_bytes(),p.stat().st_mtime_ns) for p in out.run_dir.iterdir() if p.is_file()}==before
    # A newline makes the same bytes a corrupt middle/complete line, not a recoverable tail.
    path.write_bytes(original+b'bad-json\n'+tail)
    assert asyncio.run(inspect(out.run_dir)).errors[0]['code']=='RUN_DIR_CORRUPT'
    assert progress(out.run_dir)['errors'][0]['code']=='RUN_DIR_CORRUPT'


def test_j1_unexecuted_invalid_node_file_does_not_block_plain_note(repo, write_loop, tmp_path):
    """J1（C2）：采集环境不能让尚未执行的坏 node_file 阻断原有留言。"""
    loop = {'schema': 'pulseloop.loop/2', 'name': 'invalidnode', 'nodes': {
        'g': {'kind': 'gate', 'params': {'mode': 'human', 'prompt': 'approve?'}},
        'p': {'kind': 'program', 'timeout_seconds': 30, 'params': {'node_file': 'bad.node.json'}}},
        'edges': [{'from': 'g', 'to': 'p'}]}
    file = write_loop(loop)
    (file.parent / 'bad.node.json').write_text('{}')
    out = asyncio.run(run(file, RunOptions(repo=repo, run_root=tmp_path / 'root', run_id='invalid')))
    assert out.status == 'paused'
    noted, _ = asyncio.run(record_answer(out.run_dir, {'action': 'note', 'by': 'human', 'note': 'ordinary comment'}))
    assert noted.status == 'paused'
    assert read_events(out.run_dir)[-1]['payload']['note'] == 'ordinary comment'


@pytest.mark.parametrize("mode", ["direct", "recorded", "legacy"])
def test_j1_restart_executes_original_commit_across_answer_recovery(repo, write_loop, tmp_path, mode):
    """J1：从环境值命中的提交摘要恢复实际目标，并接受旧日志的原始提交。"""
    import os
    import subprocess

    baseline = git(repo, "rev-parse", "HEAD")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    target = git(repo, "commit-tree", tree, "-p", baseline, "-m", "unreferenced restart target")
    # 部分命中也必须保存整条规范引用的摘要。显式 options.env 与宿主环境不同。
    secret = target[:16]
    loop = {
        "schema": "pulseloop.loop/2",
        "name": "restart_redaction",
        "nodes": {"work": {"kind": "program", "timeout_seconds": 30,
                           "params": {"argv": [sys.executable, "-c", "print('{}')"],
                                      "env": ["J1_RESTART_SECRET"]}}},
        "edges": [],
        "iteration": {"max_rounds": 2, "review_every": 1},
    }
    options = RunOptions(repo=repo, run_root=tmp_path / "root", run_id="r1",
                         env={"J1_RESTART_SECRET": secret})
    first = asyncio.run(run(write_loop(loop), options))
    assert first.status == "paused"
    answer = {"action": "restart", "by": "human", "restart_from": target,
              "note": "restart " + secret, "pause_seq": first.pause["seq"]}
    if mode == "direct":
        outcome = asyncio.run(resume(first.run_dir, answer, options=options))
        assert (outcome.status, outcome.stop_reason) == ("success", "rounds")
    else:
        recording_options = None if mode == "legacy" else options
        assert asyncio.run(record_answer(first.run_dir, answer, options=recording_options)) == (None, None)
        log = first.run_dir / "events.jsonl"
        before = log.read_bytes()
        # 比较来自同一个规范提交，即使此次进程没有原秘密，或使用提交缩写。
        retry = {**answer, "restart_from": target[:12]}
        assert asyncio.run(record_answer(first.run_dir, retry)) == (None, None)
        conflict, passed = asyncio.run(record_answer(first.run_dir, {**answer, "restart_from": baseline}))
        assert passed is None and conflict.errors[0]["code"] == "ANSWER_CONFLICT"
        assert log.read_bytes() == before
        child = subprocess.run(
            [sys.executable, "-c",
             "import asyncio,sys; from pulseloop.services.resume import resume; "
             "o=asyncio.run(resume(sys.argv[1])); assert (o.status,o.stop_reason)==('success','rounds'),o",
             str(first.run_dir)],
            env={key: value for key, value in os.environ.items() if key != "J1_RESTART_SECRET"},
            capture_output=True, text=True, timeout=120,
        )
        assert child.returncode == 0, child.stderr
    events = read_events(first.run_dir)
    human, = [event for event in events if event["type"] == "human_action"]
    assert human["payload"]["restart_from"] == (target if mode == "legacy" else digest(target))
    if mode != "legacy":
        assert secret not in json.dumps(human)
        assert digest(secret) in human["because"]
    second, = [event for event in events if event["type"] == "round_started" and event["round"] == 2]
    assert second["payload"]["base_commit"] == target


@pytest.fixture
def long_frontier_pause(repo, write_loop, tmp_path):
    """运行到轮末决定，在日志里加一条长支线，再按正常入口暂停选前沿。"""
    from pulseloop.kernel import events as E
    from pulseloop.services.common import Hooks

    branch = "review_sensitive_branch"
    secret = "sensitive_branch"
    loop = {
        "schema": "pulseloop.loop/2",
        "name": "select_redaction",
        "nodes": {"work": {"kind": "program", "timeout_seconds": 30,
                           "params": {"argv": [sys.executable, "-c", "print('{}')"],
                                      "env": ["J3_SELECT_SECRET"]}}},
        "edges": [],
        "iteration": {"max_rounds": 2, "select": "ask"},
    }
    options = RunOptions(repo=repo, run_root=tmp_path / "root", run_id="r1",
                         env={"J3_SELECT_SECRET": secret})

    def stop_at_decision(event, state):
        if event["type"] == "decision":
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(loop), options, hooks=Hooks(on_event=stop_at_decision)))
    run_dir = tmp_path / "root" / "runs" / loop["name"] / "r1"
    with Store.open(run_dir) as store:
        last = store.state.rounds[-1]
        store.append(E.branch_created(run_id="r1", ts=store.read_events()[-1]["ts"], round=1,
                                      branch=branch, from_branch="main", commit=last["commit"]))
    paused = asyncio.run(resume(run_dir))
    assert paused.status == "paused" and paused.pause["frontier"] == ["main", branch]
    return paused, options, branch, secret


@pytest.mark.parametrize("mode", ["direct", "recorded", "legacy"])
def test_j3_select_replays_original_frontier_branch(long_frontier_pause, mode):
    import os
    import subprocess

    paused, options, branch, secret = long_frontier_pause
    run_dir = paused.run_dir
    answer = {"action": "select", "by": "human", "selection": [branch],
              "pause_seq": paused.pause["seq"], "note": "choose " + secret}
    log = run_dir / "events.jsonl"
    before = log.read_bytes()
    invalid, _ = asyncio.run(record_answer(run_dir, {**answer, "selection": [digest(branch)]}, options=options))
    assert invalid.errors[0]["code"] == "BAD_ANSWER"
    assert log.read_bytes() == before

    if mode == "direct":
        done = asyncio.run(resume(run_dir, answer, options=options))
        assert (done.status, done.stop_reason) == ("success", "rounds")
    else:
        first_options = None if mode == "legacy" else options
        assert asyncio.run(record_answer(run_dir, answer, options=first_options)) == (None, None)
        before = log.read_bytes()
        assert asyncio.run(record_answer(run_dir, answer)) == (None, None)
        conflict, passed = asyncio.run(record_answer(run_dir, {**answer, "selection": ["main"]}))
        assert passed is None and conflict.errors[0]["code"] == "ANSWER_CONFLICT"
        assert log.read_bytes() == before
        child = subprocess.run(
            [sys.executable, "-c",
             "import asyncio,sys; from pulseloop.services.resume import resume; "
             "o=asyncio.run(resume(sys.argv[1])); assert (o.status,o.stop_reason)==('success','rounds'),o",
             str(run_dir)],
            env={key: value for key, value in os.environ.items() if key != "J3_SELECT_SECRET"},
            capture_output=True, text=True, timeout=120,
        )
        assert child.returncode == 0, child.stderr

    events = read_events(run_dir)
    human, = [event for event in events if event["type"] == "human_action"]
    assert human["payload"]["selection"] == [branch if mode == "legacy" else digest(branch)]
    if mode != "legacy":
        assert secret not in json.dumps(human)
        assert digest(secret) in human["because"]
    replayed = Store(run_dir).replay()
    assert replayed.selection == (branch,)
    assert replayed.human[-1]["selection"] == (branch,)
    next_round, = [event for event in events if event["type"] == "round_started" and event["round"] == 2]
    assert next_round["branch"] == branch

"""services 审计直接回归：真实 Store、Git、离线程序与恢复窗口。"""
import asyncio
import json
import sys
from pathlib import Path

import pytest

from pulseloop.services.common import Hooks
from pulseloop.services.run import RunOptions, run
from pulseloop.services.resume import resume
from pulseloop.services.inspect import inspect
from pulseloop.services.demo import demo
from tests.services.services_helpers import git, read_events, emit_params

pytestmark = pytest.mark.integration


def gate_loop(human=False):
    return {"schema": "pulseloop.loop/2", "name": "fixes", "nodes": {
        "g": {"kind": "gate", "params": {"mode": "human" if human else "all_pass"}}}, "edges": []}


def opts(tmp_path, repo, **kw):
    return RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="r1", **kw)


def crash_on(kind):
    def crash(ev, state):
        if ev["type"] == kind:
            raise asyncio.CancelledError()
    return Hooks(on_event=crash)


def test_stale_answer_does_not_write(tmp_path, repo, write_loop):
    out = asyncio.run(run(write_loop(gate_loop(True)), opts(tmp_path, repo)))
    log = out.run_dir / "events.jsonl"
    before = log.read_bytes()
    result = asyncio.run(resume(out.run_dir, {"action": "approve", "by": "test", "pause_seq": out.pause["seq"] - 1}))
    assert result.status == "invalid" and result.errors[0]["code"] == "STALE_ANSWER"
    assert log.read_bytes() == before


@pytest.mark.parametrize("extra", [{"restart_from": "not-a-commit"}, {"by": []}, {"selection": ["missing"]}])
def test_bad_answer_does_not_write(tmp_path, repo, write_loop, extra):
    out = asyncio.run(run(write_loop(gate_loop(True)), opts(tmp_path, repo)))
    log = out.run_dir / "events.jsonl"
    before = log.read_bytes()
    result = asyncio.run(resume(out.run_dir, {"action": "approve", "by": "test", **extra}))
    assert result.status == "invalid" and result.errors[0]["code"] == "BAD_ANSWER"
    assert log.read_bytes() == before


@pytest.mark.parametrize("bad", ["empty", "id", "tail"])
def test_bad_logs_are_corrupt_without_writes(tmp_path, repo, write_loop, bad):
    out = asyncio.run(run(write_loop(gate_loop(True)), opts(tmp_path, repo)))
    log = out.run_dir / "events.jsonl"
    events = read_events(out.run_dir)
    if bad == "empty":
        log.write_bytes(b"")
    elif bad == "id":
        events[-1]["id"] = "0" * 64
        log.write_text("".join(json.dumps(e) + "\n" for e in events))
    else:
        log.write_bytes(log.read_bytes() + b'{"half":')
    before = log.read_bytes()
    for service in (inspect, demo):
        result = asyncio.run(service(out.run_dir))
        if bad == "tail" and service is inspect:  # J6（C-S2）：Store 的可恢复尾段，读前缀并告警
            assert result.status == "paused" and result.warning == "日志末行不完整，下次写入时修复"
            assert result.data["summary"]["torn_tail"] is True
        else:
            assert result.status == "invalid" and result.errors[0]["code"] == "RUN_DIR_CORRUPT"
        assert log.read_bytes() == before
    if bad == "empty":  # 零字节日志 = 崩在初始化中途的残留，删掉重跑
        result = asyncio.run(resume(out.run_dir))
        assert result.errors[0]["code"] == "RUN_DIR_UNINITIALIZED"
    elif bad != "tail":  # resume 仍允许 Store 修复崩溃留下的半行
        result = asyncio.run(resume(out.run_dir))
        assert result.errors[0]["code"] == "RUN_DIR_CORRUPT"


@pytest.mark.parametrize("slot", ["accept", "decide"])
def test_persisted_rule_not_reexecuted(tmp_path, repo, write_loop, slot):
    counter = tmp_path / "counter"
    output = {"accept": True} if slot == "accept" else {"decision": "stop", "stop_reason": "goal_reached"}
    program = {**emit_params([output], counter), "timeout_seconds": 10}
    loop = gate_loop()
    loop["iteration"] = {"max_rounds": 1 if slot == "accept" else 2, slot: {"program": program} if slot == "accept" else program}
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(loop), opts(tmp_path, repo), hooks=crash_on("rule_evaluated")))
    out = asyncio.run(resume(tmp_path / "runs/runs/fixes/r1"))
    assert out.status == "success"
    assert counter.read_text() == "1"
    assert sum(e["type"] == "rule_evaluated" for e in read_events(out.run_dir)) == 1


def program_loop(code, **params):
    loop = gate_loop()
    loop['nodes'] = {'work': {'kind': 'program', 'timeout_seconds': 10,
                            'params': {'argv': [sys.executable, '-c', code], **params}}}
    return loop


def test_publish_uses_accepted_commit_after_branch_moves(tmp_path, repo, write_loop):
    loop = program_loop("from pathlib import Path; Path('accepted').write_text('yes'); print('{}')")
    loop['publish'] = {'to': 'main', 'require_human': False}
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(loop), opts(tmp_path, repo), hooks=crash_on('round_finished')))
    d = tmp_path / 'runs/runs/fixes/r1'
    accepted = read_events(d)[-1]['payload']['commit']
    ws = d / 'workspace'
    (ws / 'unreviewed').write_text('not accepted')
    git(ws, 'add', '.'); git(ws, 'commit', '-qm', 'unreviewed branch advance')
    out = asyncio.run(resume(d))
    assert out.status == 'success'
    pub = next(e['payload'] for e in read_events(d) if e['type'] == 'published')
    assert pub['source'] == pub['commit'] == accepted == git(repo, 'rev-parse', 'HEAD')
    assert not (repo / 'unreviewed').exists()


@pytest.mark.parametrize('window', ['before_commit', 'after_commit', 'dirty_after_commit', 'commit_only'])
def test_candidate_tree_is_bound_to_acceptance(tmp_path, repo, write_loop, monkeypatch, window):
    from pulseloop.runtime import workspace
    from pulseloop.services.run import Runner
    loop = program_loop("from pathlib import Path; Path('accepted').write_text('yes'); print('{}')")
    if window == 'before_commit':
        original = Runner._programs
        async def corrupt(self, *args):
            value = await original(self, *args)
            (self.ws / 'unreviewed').write_text('late write')
            return value
        monkeypatch.setattr(Runner, '_programs', corrupt)
    else:
        original = workspace.commit
        async def corrupt(ws, *args, **kwargs):   # kwargs：接纳时带 parent=本轮基线（2026-10-29）
            if window == 'dirty_after_commit':
                commit = await original(ws, *args, **kwargs)
                (ws / 'unreviewed').write_text('dirty after commit')
                return commit
            (ws / 'unreviewed').write_text('race during commit')
            commit = await original(ws, *args, **kwargs)
            if window == 'commit_only':
                (ws / 'unreviewed').unlink()
            return commit
        monkeypatch.setattr(workspace, 'commit', corrupt)
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    finished = next(e for e in read_events(out.run_dir) if e['type'] == 'round_finished')
    assert out.status == 'failure'
    assert finished['payload']['outcome'] == 'failure' and finished['payload']['accepted'] is False
    assert '不符' in finished['because'] and 'commit' not in finished['payload']
    violations = [e for e in read_events(out.run_dir) if e['type'] == 'boundary_violation']
    assert len(violations) == 1
    assert violations[0]['payload']['violations'] == [{'rule': 'write_paths', 'path': 'unreviewed', 'action': 'flagged'}]
    assert finished['payload']['tree'] == asyncio.run(workspace.tree_hash(out.run_dir / 'workspace'))


def test_interrupted_write_restored_and_diff_rechecked(tmp_path, repo, write_loop, monkeypatch):
    from pulseloop.runtime.nodes import base
    original, before = base.run, []
    async def interrupted(ctx, on_progress=None):
        before.append((Path(ctx.workspace) / 'forbidden').exists())
        result = await original(ctx, on_progress=on_progress)
        if len(before) == 1:
            raise asyncio.CancelledError()
        return result
    monkeypatch.setattr(base, 'run', interrupted)
    loop = program_loop("from pathlib import Path; Path('forbidden').write_text('same'); print('{}')")
    loop['boundary'] = {'write_paths': ['src/'], 'on_violation': 'ask'}
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    d = tmp_path / 'runs/runs/fixes/r1'
    assert not (d / 'workspace/forbidden').exists()
    out = asyncio.run(resume(d))
    assert before == [False, False]
    assert out.status == 'paused' and out.pause['reason'] == 'boundary_violation'
    violations = [e for e in read_events(d) if e['type'] == 'boundary_violation']
    assert violations[0]['payload']['violations'][0]['path'] == 'forbidden'


@pytest.mark.parametrize('unsafe', [False, True])
def test_reclaim_and_nonidempotent_require_human(tmp_path, repo, write_loop, monkeypatch, unsafe):
    from pulseloop.runtime import supervisor
    calls = []
    async def reclaim(node_dir):
        calls.append(node_dir)
        return {'alive': not unsafe, 'killed': False}
    monkeypatch.setattr(supervisor, 'reclaim', reclaim)
    from pulseloop.services.run import Runner
    graceful = Runner.interrupt_orphans
    async def crash_only(self):
        return None
    monkeypatch.setattr(Runner, 'interrupt_orphans', crash_only)  # 模拟 SIGKILL 没来得及收尾
    loop = program_loop("print('{}')", **({'idempotent': False} if unsafe else {}))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(loop), opts(tmp_path, repo), hooks=crash_on('node_started')))
    monkeypatch.setattr(Runner, 'interrupt_orphans', graceful)
    d = tmp_path / 'runs/runs/fixes/r1'
    # 使用 Store 的真实目录约定（nodes/r<round>/<node>.<attempt>/），旧进程记录给暂停 prompt 提供 pid。
    from pulseloop.kernel.store import Store
    with Store.open(d) as store:
        node_dir = store.node_dir('work', 1, 1)
    node_dir.mkdir(parents=True, exist_ok=True)
    (node_dir / 'process.json').write_text(json.dumps({'pid': 424242, 'pgid': 424242}))
    out = asyncio.run(resume(d))
    assert out.status == 'paused' and out.pause['reason'] == 'blocked'
    assert ('idempotent=false' if unsafe else '424242') in out.pause['prompt']
    # 恢复入口先对所有孤儿 reclaim；idempotent=false 的阻塞发生在重派前，那时已 reclaim 两次
    assert calls == [node_dir] * (2 if unsafe else 1)
    assert sum(e['type'] == 'node_started' for e in read_events(d)) == 1
    async def gone(node_dir):
        return {'alive': False, 'killed': False}
    monkeypatch.setattr(supervisor, 'reclaim', gone)
    out = asyncio.run(resume(d, {'action': 'continue', 'by': 'test', 'pause_seq': out.pause['seq']}))
    assert out.status == 'success'


def test_ancestor_retry_feedback_reaches_agent(tmp_path, repo, write_loop, monkeypatch):
    """祖先重跑带起的下游重跑不注入旧理由：只有 retry_scheduled 直接触发的重跑才带 note（fix3）。"""
    import json as jsonlib
    from pulseloop.runtime.backends.base import BackendResult
    from tests.services.test_feedback import feedback_loop, REASONS
    tasks = []

    class Agent:
        async def run(self, task, *args, **kwargs):
            tasks.append(task)
            return BackendResult("session", "完成", {}, 0)

    class Judge:
        async def run(self, *args, **kwargs):
            ok = len(tasks) > 1
            return BackendResult("judge", jsonlib.dumps(
                {"verdict": "pass" if ok else "block", "reasons": [] if ok else REASONS}), {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Agent())
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Judge())
    loop = feedback_loop('judge')
    loop['nodes']['prepare'] = {'kind': 'gate', 'params': {}}
    loop['edges'].insert(0, {'from': 'prepare', 'to': 'engineer'})
    loop['nodes']['verify']['retry']['from'] = 'prepare'
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.status == 'success' and len(tasks) == 2
    assert not any(r in tasks[-1] for r in REASONS)  # engineer 是被 prepare 的重跑带起来的，不带旧理由


@pytest.mark.parametrize('bad_id', ['../escape', 'bad/name', 'bad\\name', '', 'bad space'])
def test_run_id_rejected_before_root_created(tmp_path, repo, write_loop, bad_id):
    options = opts(tmp_path, repo)
    options.run_id = bad_id
    before = git(repo, 'worktree', 'list', '--porcelain')
    out = asyncio.run(run(write_loop(gate_loop()), options))
    assert out.status == 'invalid'
    assert not options.run_root.exists()
    assert before == git(repo, 'worktree', 'list', '--porcelain')


def test_resume_relative_run_dir(tmp_path, repo, write_loop, monkeypatch):
    out = asyncio.run(run(write_loop(gate_loop(True)), opts(tmp_path, repo)))
    monkeypatch.chdir(tmp_path)
    done = asyncio.run(resume(out.run_dir.relative_to(tmp_path), {'action': 'approve', 'by': 'test'}))
    assert done.status == 'success' and done.run_dir == out.run_dir
    assert asyncio.run(inspect(done.run_dir.relative_to(tmp_path))).run_dir.is_absolute()


@pytest.mark.parametrize('kind', ['program', 'check', 'rule'])
def test_resolved_argv_is_checked_before_runtime(tmp_path, repo, write_loop, monkeypatch, kind):
    from pulseloop.runtime.nodes import program, base
    from pulseloop.runtime import workspace
    seen = []
    approved = ['allowed', 'resolved-argument']
    async def resolve(ctx, definition=None):   # C-09：宿主把已读入的 node_file 定义一并交给 resolve_argv
        seen.append(ctx)
        return approved
    monkeypatch.setattr(program, 'resolve_argv', resolve)
    async def execute(ctx, on_progress=None):
        assert ctx is seen[-1] and ctx.resolved_argv is approved
        output = {'accept': True} if ctx.node_id == 'iteration_program' else ({'status': 'pass', 'findings': []} if kind == 'check' else {})
        from pulseloop.kernel.events import digest
        tree = await workspace.tree_hash(ctx.workspace)
        result = {'schema': 'pulseloop.result/2', 'node': ctx.node_id, 'kind': ctx.node_def['kind'], 'attempt': ctx.attempt,
                  'input_digest': ctx.input_digest, 'started_at': '2026-10-10T00:00:00Z', 'finished_at': '2026-10-10T00:00:01Z',
                  'status': 'ok', 'output': output, 'output_digest': digest(output), 'artifacts': [],
                  'workspace': {'tree_before': tree, 'tree_after': tree, 'changed_files': []}}
        return result, []
    monkeypatch.setattr(base, 'run', execute)
    loop = gate_loop() if kind == 'rule' else program_loop('unused')
    if kind == 'check':
        loop['nodes']['work'] = {'kind': 'check', 'params': {'provider': 'script', 'args': {'argv': ['raw']}}}
    if kind == 'rule':
        loop['iteration'] = {'accept': {'program': {'argv': ['raw'], 'timeout_seconds': 10}}}
    loop['boundary'] = {'commands': {'allow': ['allowed']}}
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.status == 'success' and len(seen) == 1
    approved[:] = ['forbidden']
    options = opts(tmp_path, repo); options.run_id = 'r2'
    out = asyncio.run(run(write_loop(loop), options))
    assert out.status == 'failure'
    assert any('boundary_violation' in json.dumps(e) for e in read_events(out.run_dir))


@pytest.mark.parametrize('origin', ['best', 'seed', 'commit', 'missing'])
def test_restart_origin_prevalidated(tmp_path, repo, write_loop, origin):
    loop = gate_loop()
    loop['iteration'] = {'max_rounds': 2, 'review_every': 1}
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.status == 'paused'
    commit = git(repo, 'rev-parse', 'HEAD')
    ref = commit if origin == 'commit' else ('0' * 40 if origin == 'missing' else origin)
    before = (out.run_dir / 'events.jsonl').read_bytes()
    done = asyncio.run(resume(out.run_dir, {'action': 'restart', 'by': 'test', 'restart_from': ref}))
    if origin == 'missing':
        assert done.status == 'invalid' and done.errors[0]['code'] == 'BAD_ANSWER'
        assert (out.run_dir / 'events.jsonl').read_bytes() == before
    else:
        assert done.status == 'success'
        created = next(e for e in read_events(out.run_dir) if e['type'] == 'branch_created')
        assert created['payload']['commit'] == commit


def test_gate_prompt_uses_expanded_plan(tmp_path, repo, write_loop):
    loop = gate_loop(True)
    loop['vars'] = {'task': {'default': '提交改动'}}
    loop['nodes']['g']['params']['prompt'] = '确认 {{vars.task}}？'
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.status == 'paused' and out.pause['prompt'] == '确认 提交改动？'
    assert read_events(out.run_dir)[-1]['payload']['prompt'] == out.pause['prompt']


@pytest.mark.parametrize('window', ['before_publish', 'after_publish'])
def test_nonff_publish_records_actual_merge_and_recovers(tmp_path, repo, write_loop, monkeypatch, window):
    from pulseloop.runtime import workspace
    loop = program_loop("from pathlib import Path; Path('accepted').write_text('yes'); print('{}')")
    loop['publish'] = {'to': 'main', 'require_human': False, 'fast_forward_only': False}
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(loop), opts(tmp_path, repo), hooks=crash_on('round_finished')))
    d = tmp_path / 'runs/runs/fixes/r1'
    source = read_events(d)[-1]['payload']['commit']
    (repo / 'other').write_text('divergence')
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'target advance')
    previous = git(repo, 'rev-parse', 'HEAD')
    original = workspace.publish
    calls = []
    async def publish(*args, **kwargs):
        calls.append(args)
        result = await original(*args, **kwargs)
        if window == 'after_publish' and len(calls) == 1:
            raise asyncio.CancelledError()
        return result
    monkeypatch.setattr(workspace, 'publish', publish)
    if window == 'after_publish':
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(resume(d))
    before_resume_log = git(repo, 'reflog', 'show', '--format=%H', 'main')
    out = asyncio.run(resume(d))
    # 恢复也经过 runtime 的锁与 HEAD/index/工作树核对，但不能重复移动分支。
    assert out.status == 'success' and len(calls) == (2 if window == 'after_publish' else 1)
    if window == 'after_publish':
        assert git(repo, 'reflog', 'show', '--format=%H', 'main') == before_resume_log
        assert git(repo, 'status', '--porcelain') == ''
    published = next(e['payload'] for e in read_events(d) if e['type'] == 'published')
    assert published == {'to': 'main', 'source': source, 'commit': git(repo, 'rev-parse', 'HEAD'), 'previous': previous}
    assert published['commit'] != source
    assert git(repo, 'show', '-s', '--format=%P', 'HEAD').split() == [previous, source]


@pytest.mark.parametrize('field', ['commit', 'previous'])
def test_publish_response_is_verified(tmp_path, repo, write_loop, monkeypatch, field):
    from pulseloop.runtime import workspace
    original = workspace.publish
    async def bad(*args, **kwargs):
        result = await original(*args, **kwargs)
        return {**result, field: '0' * 40}
    monkeypatch.setattr(workspace, 'publish', bad)
    loop = program_loop("from pathlib import Path; Path('accepted').write_text('yes'); print('{}')")
    loop['publish'] = {'to': 'main', 'require_human': False}
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert (out.status, out.stop_reason) == ('failure', 'unrecoverable')
    assert not any(e['type'] == 'published' for e in read_events(out.run_dir))


@pytest.mark.parametrize('answer', [{'action': 'approve', 'by': 'test', 'pause_seq': 999},
                                  {'action': 'approve', 'by': 'test', 'restart_from': 'bad'}])
def test_bad_answer_does_not_truncate_torn_tail(tmp_path, repo, write_loop, answer):
    out = asyncio.run(run(write_loop(gate_loop(True)), opts(tmp_path, repo)))
    log = out.run_dir / 'events.jsonl'
    log.write_bytes(log.read_bytes() + b'{"half":')
    before = log.read_bytes()
    out = asyncio.run(resume(out.run_dir, answer))
    assert out.status == 'invalid' and log.read_bytes() == before


def test_unchanged_acceptance_publishes_current_as_previous(tmp_path, repo, write_loop):
    (repo / 'before').write_text('existing commit')
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'existing')
    head = git(repo, 'rev-parse', 'HEAD')
    loop = gate_loop()
    loop['publish'] = {'to': 'main', 'require_human': False}
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    payload = next(e['payload'] for e in read_events(out.run_dir) if e['type'] == 'published')
    assert payload == {'to': 'main', 'source': head, 'commit': head, 'previous': head}


def test_source_descendant_does_not_count_as_recovered_publish(tmp_path, repo, write_loop):
    loop = program_loop("from pathlib import Path; Path('accepted').write_text('yes'); print('{}')")
    loop['publish'] = {'to': 'main', 'require_human': False, 'fast_forward_only': False}
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(loop), opts(tmp_path, repo), hooks=crash_on('round_finished')))
    d = tmp_path / 'runs/runs/fixes/r1'
    source = read_events(d)[-1]['payload']['commit']
    git(repo, 'merge', '--ff-only', source)
    (repo / 'descendant').write_text('not a publication merge')
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'unrelated descendant')
    head_before = git(repo, 'rev-parse', 'HEAD')
    out = asyncio.run(resume(d))
    # 裁定（2026-10-11）：source 已是目标分支的祖先就视为已发布；目标分支自己的后续提交不是本 run 的产出，
    # 既不被合并进来，也不让恢复失败。记录 commit=source，不动 git。
    assert (out.status, out.stop_reason) == ('success', 'rounds')
    pub = next(e['payload'] for e in read_events(d) if e['type'] == 'published')
    assert pub['source'] == source and pub['commit'] == source
    assert git(repo, 'rev-parse', 'HEAD') == head_before


def test_bad_answer_after_recorded_action_does_not_write(tmp_path, repo, write_loop):
    out = asyncio.run(run(write_loop(gate_loop(True)), opts(tmp_path, repo)))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(resume(out.run_dir, {'action': 'approve', 'by': 'test'}, hooks=crash_on('human_action')))
    log = out.run_dir / 'events.jsonl'
    before = log.read_bytes()
    bad = asyncio.run(resume(out.run_dir, {'action': 'approve', 'by': 'test', 'restart_from': 'bad'}))
    assert bad.status == 'invalid' and bad.errors[0]['code'] == 'BAD_ANSWER'
    assert log.read_bytes() == before
    assert asyncio.run(resume(out.run_dir)).status == 'success'


def reviewed_loop():
    loop = program_loop("from pathlib import Path; Path('accepted').write_text('yes'); print('{}')")
    loop['nodes']['verify'] = {'kind': 'check', 'params': {'provider': 'script', 'args': {
        'argv': [sys.executable, '-c', "from pathlib import Path; assert Path('accepted').read_text() == 'yes'; print('{\"status\":\"pass\",\"findings\":[]}')"]}}}
    loop['nodes']['approve'] = {'kind': 'gate', 'params': {'mode': 'human'}, 'ends': 'success'}
    loop['edges'] = [{'from': 'work', 'to': 'verify'}, {'from': 'verify', 'to': 'approve'}]
    loop['boundary'] = {'write_paths': ['.'], 'forbid_paths': ['forbidden.txt']}
    loop['publish'] = {'to': 'main'}
    return loop


@pytest.mark.parametrize('window', ['pause', 'resume_without_answer', 'gate_finished', 'violation_crash'])
def test_candidate_precedes_pause_and_rejects_late_write(tmp_path, repo, write_loop, window):
    from pulseloop.runtime import workspace
    out = asyncio.run(run(write_loop(reviewed_loop()), opts(tmp_path, repo)))
    assert out.status == 'paused'
    events = read_events(out.run_dir)
    candidate = next(e for e in events if e['type'] == 'round_candidate')
    checked = next(e for e in events if e['type'] == 'node_finished' and e['node'] == 'verify')
    assert checked['seq'] < candidate['seq'] < out.pause['seq']
    assert candidate['payload']['tree'] == asyncio.run(workspace.tree_hash(out.run_dir / 'workspace'))
    before = git(repo, 'rev-parse', 'HEAD')
    bad = out.run_dir / 'workspace/forbidden.txt'
    def tamper(ev, state):
        if ev['type'] == 'node_finished' and ev['node'] == 'approve':
            bad.write_text('unreviewed')
    if window != 'gate_finished':
        bad.write_text('unreviewed')
    answer = {'action': 'approve', 'by': 'test', 'pause_seq': out.pause['seq']}
    if window == 'violation_crash':
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(resume(out.run_dir, answer, hooks=crash_on('boundary_violation')))
        bad.unlink()  # 已经落盘的失败，恢复原树也不能抹掉
    result = asyncio.run(resume(out.run_dir, None if window == 'resume_without_answer' else answer,
                                hooks=Hooks(on_event=tamper)))
    assert result.status == 'failure'
    events = read_events(out.run_dir)
    violations = [e for e in events if e['type'] == 'boundary_violation']
    assert len(violations) == 1
    assert violations[0]['payload']['violations'] == [{'rule': 'write_paths', 'path': 'forbidden.txt', 'action': 'flagged'}]
    if window == 'gate_finished':   # 回答已落盘、门已通过后才被改树：照旧本轮失败
        finished = next(e['payload'] for e in events if e['type'] == 'round_finished')
        assert finished['outcome'] == 'failure' and finished['accepted'] is False
    else:   # 2026-10-29 engine-fix3（B9）：暂停没人回答时漂移，不发冒充人解除的 resumed，暂停中直接不可恢复定局
        assert not any(e['type'] in ('resumed', 'round_finished') for e in events)
        assert events[-1]['type'] == 'run_finished' and events[-1]['payload']['stop_reason'] == 'unrecoverable'
    assert not any(e['type'] == 'published' for e in events)
    assert git(repo, 'rev-parse', 'HEAD') == before and not (repo / 'forbidden.txt').exists()
    assert asyncio.run(inspect(out.run_dir)).status == 'failure'


def test_precommit_hook_cannot_replace_candidate(tmp_path, repo, write_loop):
    out = asyncio.run(run(write_loop(reviewed_loop()), opts(tmp_path, repo)))
    marker = tmp_path / 'hook-ran'
    hook = repo / '.git/hooks/pre-commit'
    hook.write_text(f'#!/bin/sh\nprintf bad > accepted\ngit add accepted\ntouch "{marker}"\n')
    hook.chmod(0o755)
    result = asyncio.run(resume(out.run_dir, {'action': 'approve', 'by': 'test'}))
    assert result.status == 'success' and not marker.exists()
    assert (repo / 'accepted').read_text() == 'yes'
    candidate = next(e['payload']['tree'] for e in read_events(out.run_dir) if e['type'] == 'round_candidate')
    assert candidate == git(repo, 'rev-parse', 'HEAD^{tree}')


@pytest.mark.parametrize('change', ['gate', 'iteration', 'format_only'])
def test_readonly_binds_definition_before_delivering_history(tmp_path, repo, write_loop, change):
    from pulseloop.services.replay import replay
    loop = gate_loop()
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    if change == 'gate':
        loop['nodes']['g']['params']['mode'] = 'human'
    elif change == 'iteration':
        loop['iteration'] = {'max_rounds': 2}
    (out.run_dir / 'loop.json').write_text(json.dumps(loop, indent=4, sort_keys=True))
    before = {p: p.read_bytes() for p in out.run_dir.iterdir() if p.is_file()}
    for service, source in ((inspect, out.run_dir), (replay, out.run_dir), (demo, out.run_dir),
                            (demo, out.run_dir / 'events.jsonl')):
        seen = []
        kw = {'speed': 0} if service in (replay, demo) else {}
        result = asyncio.run(service(source, hooks=Hooks(on_event=lambda *args: seen.append(args)), **kw))
        if change == 'format_only':
            assert result.status == 'success'
        else:
            assert result.status == 'invalid' and result.errors[0]['code'] == 'RUN_DIR_CORRUPT'
            assert not seen
        assert {p: p.read_bytes() for p in out.run_dir.iterdir() if p.is_file()} == before


def test_demo_bare_events_skips_definition_digest_only(tmp_path):
    from pulseloop.kernel import events as E
    c = {'run_id': 'bare', 'ts': '2026-10-10T00:00:00Z', 'round': 1, 'branch': 'main'}
    event = E.run_started(**c, loop_name='bare', loop_digest=E.digest({}), vars={}, workspace='/unused', baseline_commit='a' * 40)
    path = tmp_path / 'events.jsonl'
    path.write_text(json.dumps({**event, 'seq': 1}) + '\n')
    assert asyncio.run(demo(path, speed=0)).status == 'running'
    assert asyncio.run(demo(tmp_path, speed=0)).errors[0]['code'] == 'RUN_DIR_CORRUPT'


@pytest.mark.parametrize('hook_name', ['prepare-commit-msg', 'post-commit'])
def test_commit_hook_drift_reports_boundary_failure(tmp_path, repo, write_loop, hook_name):
    """2026-10-29 起接纳提交走 commit-tree（以本轮基线为唯一父，整条路径不跑钩子，同发布）：提交钩子根本不运行，
    没有机会改树；原先断言的是钩子改树后按漂移拒收。不变的是：没审过的 forbidden.txt 不会被发布，发布的就是候选树。"""
    out = asyncio.run(run(write_loop(reviewed_loop()), opts(tmp_path, repo)))
    marker = tmp_path / 'hook-ran'
    hook = repo / '.git/hooks' / hook_name
    hook.write_text(f'#!/bin/sh\nprintf bad > forbidden.txt\ngit add forbidden.txt\ntouch "{marker}"\n')
    hook.chmod(0o755)
    result = asyncio.run(resume(out.run_dir, {'action': 'approve', 'by': 'test'}))
    assert result.status == 'success' and not marker.exists()
    events = read_events(out.run_dir)
    assert not any(e['type'] == 'boundary_violation' for e in events)
    candidate = [e['payload']['tree'] for e in events if e['type'] == 'round_candidate'][-1]
    assert git(repo, 'rev-parse', 'HEAD^{tree}') == candidate
    assert not (repo / 'forbidden.txt').exists() and (repo / 'accepted').read_text() == 'yes'


def test_permission_gate_then_work_refreshes_candidate(tmp_path, repo, write_loop):
    loop = reviewed_loop()
    loop['nodes']['permission'] = {'kind': 'gate', 'params': {'mode': 'human'}}
    loop['edges'].insert(0, {'from': 'permission', 'to': 'work'})
    first = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert first.pause['node'] == 'permission'
    second = asyncio.run(resume(first.run_dir, {'action': 'approve', 'by': 'test'}))
    assert second.pause['node'] == 'approve'
    events = read_events(second.run_dir)
    candidates = [e for e in events if e['type'] == 'round_candidate']
    verified = next(e for e in events if e['type'] == 'node_finished' and e['node'] == 'verify')
    assert candidates[0]['seq'] < first.pause['seq']
    assert candidates[-1]['seq'] < second.pause['seq'] and verified['seq'] < second.pause['seq']
    assert candidates[-1]['payload']['tree'] == verified['payload']['result']['workspace']['tree_after']
    assert candidates[0]['payload']['tree'] != candidates[-1]['payload']['tree']
    result = asyncio.run(resume(first.run_dir, {'action': 'approve', 'by': 'test'}))
    assert result.status == 'success' and (repo / 'accepted').read_text() == 'yes'


def test_candidate_marker_does_not_collide_with_real_node(tmp_path, repo, write_loop):
    loop = program_loop("from pathlib import Path; Path('outside').write_text('bad'); print('{}')")
    loop['nodes']['candidate_0'] = loop['nodes'].pop('work')
    loop['boundary'] = {'write_paths': ['src/'], 'on_violation': 'revert'}
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.status == 'success'
    violations = [e for e in read_events(out.run_dir) if e['type'] == 'boundary_violation']
    assert len(violations) == 1 and violations[0]['node'] == 'candidate_0'
    assert not (out.run_dir / 'workspace/outside').exists()


def test_commit_error_without_drift_preserves_original_failure(tmp_path, repo, write_loop, monkeypatch):
    from pulseloop.runtime import workspace
    async def fail(*args, **kwargs):
        raise workspace.RuntimeFailure('provider_error', 'git commit unavailable')
    monkeypatch.setattr(workspace, 'commit', fail)
    loop = program_loop("from pathlib import Path; Path('accepted').write_text('yes'); print('{}')")
    with pytest.raises(workspace.RuntimeFailure, match='git commit unavailable'):
        asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    events = read_events(tmp_path / 'runs/runs/fixes/r1')
    assert not any(e['type'] == 'boundary_violation' for e in events)
    assert events[-1]['type'] == 'run_finished' and events[-1]['payload']['status'] == 'failure'

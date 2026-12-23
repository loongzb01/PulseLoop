"""fix3-services 审计直接回归：孤儿按次回滚（R1）、恢复先 reclaim（R2）、候选窗口补发（R4）、
初始化残留分类、重试理由只给直接触发者、judge 带 base_tree、ended_by/outcome、unrecoverable 带 reason。"""
import asyncio
import json
import sys

import pytest

from pulseloop.services.common import Hooks
from pulseloop.services.run import RunOptions, run
from pulseloop.services.resume import resume
from tests.services.services_helpers import git, read_events
from tests.services.test_fix_services import crash_on, opts, program_loop

pytestmark = pytest.mark.integration


def test_orphan_rollback_keeps_verified_output(tmp_path, repo, write_loop, monkeypatch):
    """R1：孤儿尝试只回滚到它自己的 tree_before；前面节点已验证的产出（first.txt）保留。"""
    from pulseloop.runtime.nodes import base
    loop = program_loop("from pathlib import Path; Path('first.txt').write_text('FIRST'); print('{}')")
    loop['nodes'] = {
        'first': loop['nodes']['work'],
        'verify': {'kind': 'program', 'timeout_seconds': 10, 'params': {'argv': [sys.executable, '-c',
                   "from pathlib import Path; assert Path('first.txt').read_text() == 'FIRST'; print('{}')"]}},
        'second': {'kind': 'program', 'timeout_seconds': 10, 'params': {'argv': [sys.executable, '-c',
                   "from pathlib import Path; Path('second.txt').write_text('SECOND'); print('{}')"]}}}
    loop['edges'] = [{'from': 'first', 'to': 'verify'}, {'from': 'verify', 'to': 'second'}]
    original, crashed = base.run, []

    async def cut(ctx, on_progress=None):
        result = await original(ctx, on_progress=on_progress)
        if ctx.node_id == 'second' and not crashed:
            crashed.append(True)
            raise asyncio.CancelledError()  # second 已写 second.txt，取消时立刻收尾并回滚
        return result
    monkeypatch.setattr(base, 'run', cut)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    d = tmp_path / 'runs/runs/fixes/r1'
    assert not (d / 'workspace/second.txt').exists()
    out = asyncio.run(resume(d))
    assert out.status == 'success'
    events = read_events(d)
    assert [e['type'] for e in events if e.get('node') == 'second'].count('node_failed') == 1
    assert sum(e['type'] == 'node_started' and e.get('node') == 'first' for e in events) == 1  # first 不重跑
    assert sum(e['type'] == 'node_finished' and e.get('node') == 'verify' for e in events) == 1
    ws = d / 'workspace'
    assert (ws / 'first.txt').read_text() == 'FIRST'   # 回滚到 tree_before，不是整轮 base_tree
    assert (ws / 'second.txt').read_text() == 'SECOND'  # 重跑后的产出
    started = [e for e in events if e['type'] == 'node_started' and e.get('node') == 'second']
    assert started[0]['payload']['tree_before'] == started[1]['payload']['tree_before']


@pytest.mark.parametrize('unkillable', [False, True])
def test_resume_reclaims_orphans_first(tmp_path, repo, write_loop, monkeypatch, unkillable):
    """R2：恢复入口先 reclaim 所有孤儿（不论是否重跑）；alive 且杀不掉就 paused(blocked)，不写 interrupted。"""
    from pulseloop.runtime import supervisor
    calls = []

    async def reclaim(node_dir):
        calls.append(node_dir)
        return {'alive': True, 'killed': not unkillable}
    monkeypatch.setattr(supervisor, 'reclaim', reclaim)
    from pulseloop.services.run import Runner
    graceful = Runner.interrupt_orphans
    async def crash_only(self):
        return None
    monkeypatch.setattr(Runner, 'interrupt_orphans', crash_only)  # 模拟 SIGKILL 没来得及收尾
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(write_loop(program_loop("print('{}')")), opts(tmp_path, repo), hooks=crash_on('node_started')))
    monkeypatch.setattr(Runner, 'interrupt_orphans', graceful)
    d = tmp_path / 'runs/runs/fixes/r1'
    out = asyncio.run(resume(d))
    if unkillable:
        assert out.status == 'paused' and out.pause['reason'] == 'blocked'
        assert '未回收' in out.pause['prompt']
        types = [e['type'] for e in read_events(d)]
        assert 'node_failed' not in types and types[-1] == 'paused'  # 杀不掉就不许收尾重跑
        monkeypatch.setattr(supervisor, 'reclaim', lambda node_dir: asyncio.sleep(0, {'alive': False, 'killed': False}))
        out = asyncio.run(resume(d, {'action': 'continue', 'by': 'test', 'pause_seq': out.pause['seq']}))
    assert out.status == 'success'
    assert calls  # 恢复入口 reclaim 过


def test_candidate_window_republished_before_check(tmp_path, repo, write_loop):
    """R4：node_finished 已落盘而候选未刷新时，恢复先用当前工作树补发 round_candidate 再核对。"""
    loop = program_loop("from pathlib import Path; Path('allowed.txt').write_text('VALID'); print('{}')")
    loop['nodes'] = {'permit': {'kind': 'gate', 'params': {'mode': 'human'}}, 'work': loop['nodes']['work']}
    loop['edges'] = [{'from': 'permit', 'to': 'work'}]
    loop['boundary'] = {'write_paths': ['allowed.txt'], 'network': False}
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.status == 'paused'

    def cut(ev, state):
        if ev['type'] == 'node_finished' and ev.get('node') == 'work':
            raise asyncio.CancelledError()  # 崩在 node_finished 与 round_candidate 之间
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(resume(out.run_dir, {'action': 'approve', 'by': 'test'}, hooks=Hooks(on_event=cut)))
    done = asyncio.run(resume(out.run_dir))
    assert done.status == 'success'
    events = read_events(out.run_dir)
    assert not [e for e in events if e['type'] == 'boundary_violation']  # 不误报漂移
    fin = max(e['seq'] for e in events if e['type'] == 'node_finished' and e.get('node') == 'work')
    assert any(e['type'] == 'round_candidate' and e['seq'] > fin for e in events)
    assert [e['payload']['accepted'] for e in events if e['type'] == 'round_finished'] == [True]


def test_uninitialized_run_dir_classified_and_rerun_cleans(tmp_path, repo, write_loop):
    """启动残留：worktree 已建、日志零字节 → resume 报 RUN_DIR_UNINITIALIZED 并给 fix；同 run_id 重跑先清理再物化。"""
    from pulseloop.kernel.store import Store
    from pulseloop.runtime import workspace
    path = write_loop(program_loop("from pathlib import Path; Path('ok.txt').write_text('yes'); print('{}')"))
    loop = json.loads(path.read_text(encoding='utf-8'))
    store = Store.create(tmp_path / 'runs', loop, 'r1')
    (store.dir / 'origin.json').write_text(json.dumps({'loop_path': str(path.resolve()), 'repo': str(repo)}))
    asyncio.run(workspace.materialize(repo, git(repo, 'rev-parse', 'HEAD'), store.dir / 'workspace'))
    d = store.dir
    store.close()
    assert (d / 'events.jsonl').stat().st_size == 0 and (d / 'workspace/.git').exists()
    out = asyncio.run(resume(d))
    assert out.status == 'invalid' and out.errors[0]['code'] == 'RUN_DIR_UNINITIALIZED'
    assert 'rm -rf' in out.errors[0]['fix'] and str(d) in out.errors[0]['fix']
    done = asyncio.run(run(path, opts(tmp_path, repo)))  # 同 run_id：先清残留 worktree 再物化
    assert done.status == 'success' and done.run_dir == d
    assert (d / 'workspace/ok.txt').read_text() == 'yes'


def test_retry_note_only_for_direct_trigger(tmp_path, repo, write_loop, monkeypatch):
    """retry_stale_note：链式 first→second→verify(retry from first)。verify 触发 first 重跑带理由；
    被带起的 second 重跑不注入旧理由。"""
    from pulseloop.runtime.backends.base import BackendResult
    from tests.services.test_feedback import REASONS
    tasks = []

    class Agent:
        async def run(self, task, *args, **kwargs):
            tasks.append(task)
            return BackendResult('session', '总结', {}, 0)

    class Judge:
        async def run(self, *args, **kwargs):
            ok = len(tasks) >= 4
            return BackendResult('judge', json.dumps(
                {'verdict': 'pass' if ok else 'block', 'reasons': [] if ok else REASONS}), {}, 0)
    monkeypatch.setattr('pulseloop.runtime.nodes.agent.plugin', lambda *args: Agent())
    monkeypatch.setattr('pulseloop.runtime.nodes.judge.plugin', lambda *args: Judge())
    loop = {'schema': 'pulseloop.loop/2', 'name': 'chain', 'nodes': {
        'first': {'kind': 'agent', 'params': {'task': 'FIRST_TASK'}},
        'second': {'kind': 'agent', 'params': {'task': 'SECOND_TASK'}},
        'verify': {'kind': 'judge', 'params': {'prompt': '审阅', 'backend': 'fake'},
                   'retry': {'from': 'first', 'max': 1}}},
        'edges': [{'from': 'first', 'to': 'second'}, {'from': 'second', 'to': 'verify'}]}
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.status == 'success' and len(tasks) == 4
    assert all(r in tasks[2] for r in REASONS)        # first 的重跑由 retry_scheduled 直接触发
    assert not any(r in tasks[3] for r in REASONS)    # second 是祖先重跑带起的，不带旧理由


def test_judge_context_carries_round_base_tree(tmp_path, repo, write_loop, monkeypatch):
    """provider_self_commit：节点自己 commit 后，judge 的 diff 基线仍是本轮 base_tree（经 NodeContext.base_tree）。"""
    from pulseloop.runtime.nodes import base
    from pulseloop.runtime.backends.base import BackendResult

    class Judge:
        async def run(self, *args, **kwargs):
            return BackendResult('judge', json.dumps({'verdict': 'pass', 'reasons': []}), {}, 0)
    monkeypatch.setattr('pulseloop.runtime.nodes.judge.plugin', lambda *args: Judge())
    seen = {}
    original = base.run

    async def spy(ctx, on_progress=None):
        seen[ctx.node_id] = ctx
        return await original(ctx, on_progress=on_progress)
    monkeypatch.setattr(base, 'run', spy)
    loop = program_loop("from pathlib import Path; import subprocess; Path('f.txt').write_text('x'); "
                        "subprocess.run(['git', 'add', '.']); subprocess.run(['git', 'commit', '-qm', 'self']); print('{}')")
    loop['nodes']['review'] = {'kind': 'judge', 'params': {'prompt': '审阅', 'backend': 'fake'}, 'ends': 'success'}
    loop['edges'] = [{'from': 'work', 'to': 'review'}]
    loop['boundary'] = {'write_paths': ['.'], 'network': False}
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert out.status == 'success'
    events = read_events(out.run_dir)
    base_tree = next(e['payload']['base_tree'] for e in events if e['type'] == 'round_started')
    head_tree = git(out.run_dir / 'workspace', 'rev-parse', 'HEAD^{tree}')
    assert head_tree != base_tree  # work 真的自己 commit 了
    assert seen['review'].base_tree == base_tree
    assert seen['work'].base_tree is None


@pytest.mark.parametrize('verdict', ['fail', 'pass'])
def test_round_ended_by_and_run_outcome(tmp_path, repo, write_loop, verdict):
    """F3：round_finished.ended_by 记真正收尾的节点；run_finished.outcome 取它的输出，不按定义顺序猜。"""
    loop = {'schema': 'pulseloop.loop/2', 'name': 'ends', 'nodes': {
        'c': {'kind': 'check', 'timeout_seconds': 10, 'params': {'provider': 'script', 'args': {
            'argv': [sys.executable, '-c', f"print('{{\"status\": \"{verdict}\", \"findings\": []}}')"]}},
            'ends': 'failure'},
        'r': {'kind': 'program', 'timeout_seconds': 10, 'params': {'argv': [sys.executable, '-c',
              "print('{\"recovered\": true}')"]}, 'ends': 'success'}},
        'edges': [{'from': 'c', 'to': 'r', 'when': {'on_failure': True}}]}
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    events = read_events(out.run_dir)
    finished = next(e['payload'] for e in events if e['type'] == 'round_finished')
    done = next(e['payload'] for e in events if e['type'] == 'run_finished')
    if verdict == 'fail':  # c 没触发自己的 ends；r 经失败分流成功收尾
        assert (out.status, finished['outcome'], finished['ended_by']) == ('success', 'success', 'r')
        assert done['outcome'] == {'recovered': True}
    else:  # c 通过即触发 ends=failure
        assert (out.status, finished['outcome'], finished['ended_by']) == ('failure', 'failure', 'c')
        assert done['outcome'] == {'status': 'pass', 'findings': []}


def test_unrecoverable_run_finished_carries_reason(tmp_path, repo, write_loop):
    """F7：发布失败等不可恢复错误，run_finished(unrecoverable) 带 reason 写具体异常文本。"""
    # 起跑时干净（起跑前预检会拒脏树）；节点跑的时候往目标工作树里写了未提交文件，发布时不干净
    dirty = repo / 'dirty.txt'
    loop = program_loop(f"from pathlib import Path; Path('accepted').write_text('yes'); Path({str(dirty)!r}).write_text('u'); print('{{}}')")
    loop['publish'] = {'to': 'main', 'require_human': False}
    out = asyncio.run(run(write_loop(loop), opts(tmp_path, repo)))
    assert (out.status, out.stop_reason) == ('failure', 'unrecoverable')
    done = next(e['payload'] for e in read_events(out.run_dir) if e['type'] == 'run_finished')
    assert '不干净' in done['reason']
    assert out.reason == done['reason']  # 响应也带具体原因
    from pulseloop.services.inspect import inspect
    assert asyncio.run(inspect(out.run_dir)).reason == done['reason']
    assert not any(e['type'] == 'published' for e in read_events(out.run_dir))

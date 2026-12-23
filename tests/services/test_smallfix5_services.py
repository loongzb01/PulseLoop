"""T 线服务层回归，全离线。"""
import asyncio
import io
import json
import sys
from pathlib import Path
import pytest
from pulseloop.services import detach
pytestmark = pytest.mark.integration

@pytest.mark.parametrize('codes', [['EXCEPTION'], ['BAD_ANSWER'], ['RUN_DIR_LOCKED'], ['EXCEPTION', 'BAD_ANSWER'], []])
@pytest.mark.parametrize('seq', [5, 6])
def test_t2_exception_requires_new_events_and_only_exception(codes, seq, tmp_path):
    out = {'status': 'invalid', 'errors': [{'code': code, 'message': 'x'} for code in codes]}
    warning = detach.exception_warning(out, {'status': 'running', 'seq': seq}, 5, tmp_path)
    assert bool(warning) == (codes == ['EXCEPTION'] and seq > 5)


def test_t2_empty_exception_has_no_dangling_colon(tmp_path, monkeypatch, capsys):
    async def boom(request):
        raise RuntimeError()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(detach, '_execute', boom)
    monkeypatch.setattr(sys, 'stdin', io.StringIO('{}'))
    # main 正式运行持锁直到进程退出；此处显式释放真实锁以免测试进程留 fd。
    original = detach._lock
    held = []
    def lock(path):
        fd = original(path)
        held.append(fd)
        return fd
    monkeypatch.setattr(detach, '_lock', lock)
    try:
        assert detach.main() == 0
    finally:
        import os
        for fd in held:
            os.close(fd)
    captured = capsys.readouterr()
    lines = [json.loads(s[len(detach.OUTCOME):]) for s in captured.out.splitlines() if s.startswith(detach.OUTCOME)]
    assert lines[0]['errors'] == [{'code': 'EXCEPTION', 'message': 'RuntimeError', 'at': '', 'fix': ''}]
    assert 'Traceback' in captured.err


def test_t4_failure_answers_are_in_human_action_closed_set():
    """T4：留言 note 也在 HumanAction 闭集中；state.ANSWERS 只是绑定暂停的子集。"""
    from pulseloop.kernel.types import HumanAction
    from pulseloop.services.run import FAILURE_ANSWERS
    assert set(FAILURE_ANSWERS) <= {action.value for action in HumanAction}


def test_t5_gc_dry_run_does_not_create_backend_homes(tmp_path, repo, monkeypatch):
    from tests.services.test_gc_services import collect
    fresh = tmp_path/'fresh-home'
    fresh.mkdir()
    monkeypatch.setenv('HOME', str(fresh))
    for backend in ('KIMI', 'OPENCODE', 'COMMANDCODE'):
        monkeypatch.delenv('PULSELOOP_' + backend + '_HOME', raising=False)
    result = collect(repo)
    assert result.status != 'invalid', result
    assert not (fresh/'.pulseloop').exists()


def test_t6_explain_tables_match_kinds_and_unknown_is_internal():
    from pulseloop.kernel.types import Kind
    from pulseloop.services.explain import KIND_LABEL, FAIL_MEANS, what
    assert set(KIND_LABEL) == set(FAIL_MEANS) == {kind.value for kind in Kind}
    with pytest.raises(RuntimeError, match='未知节点 kind'):
        what({'kind': 'unknown'})


def test_t6_simulate_has_no_legacy_node_result():
    from pulseloop.services.simulate import _fake_output
    assert _fake_output('loop', None) == ({}, True)   # A-02 起返回 (假输出, 是否合法)

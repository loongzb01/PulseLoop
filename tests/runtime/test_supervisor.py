"""进程树超时、背压、取消和回调失败的真实子进程验证。"""
import asyncio
import json
import os
import signal
import subprocess
import sys

import pytest

from pulseloop.runtime.supervisor import run_process

pytestmark = pytest.mark.integration


def run(code, **kwargs):
    return asyncio.run(run_process([sys.executable, "-c", code], **kwargs))


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_json_stdin_and_both_streams():
    lines = []
    result = run('import json,sys; print(json.dumps(json.load(sys.stdin))); print("错误",file=sys.stderr)',
                 stdin_json={"中文": 1}, on_line=lambda stream, line: lines.append((stream, line)))
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"中文": 1}
    assert ("stderr", "错误") in lines
    assert result.seconds >= 0


@pytest.mark.parametrize("idle", [False, True])
def test_timeout_process_group(idle, monkeypatch):
    monkeypatch.setattr("pulseloop.runtime.supervisor.RECLAIM_GRACE", 0.5)
    code = '''import os,signal,time
signal.signal(signal.SIGTERM,signal.SIG_IGN)
child=os.fork()
if child == 0:
    grandchild=os.fork()
    print(os.getpid(),flush=True)
    time.sleep(60)
else:
    print(os.getpid(),flush=True)
    time.sleep(60)
'''
    result = run(code, timeout=20 if idle else .25, idle_timeout=.25 if idle else None)
    assert result.idle_timed_out if idle else result.timed_out
    pids = [int(x) for x in result.stdout.split()]
    assert len(pids) == 3
    assert all(not alive(pid) for pid in pids)


def test_byte_activity_resets_idle_without_newlines():
    result = run('import os,time; [(os.write(1,b"x"),time.sleep(.05)) for _ in range(8)]',
                 timeout=3, idle_timeout=.15)
    assert result.stdout == "x" * 8
    assert not result.idle_timed_out


def test_large_line_and_stdin_do_not_deadlock():
    result = run('import sys; print("x"*200000); sys.stdin.read()', stdin_json={"x": "y" * 200000}, timeout=4)
    assert result.exit_code == 0
    assert len(result.stdout) == 200001


@pytest.mark.parametrize("cancel", [False, True])
def test_callback_failure_and_cancellation_cleanup(cancel):
    async def scenario():
        pid = None
        async def line(stream, value):
            nonlocal pid
            pid = int(value)
            if not cancel:
                raise RuntimeError("回调失败")
        task = asyncio.create_task(run_process([sys.executable, "-c", 'import os,time; print(os.getpid(),flush=True); time.sleep(60)'], on_line=line))
        if cancel:
            while pid is None:
                await asyncio.sleep(.01)
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
            await task
        assert not alive(pid)
    asyncio.run(scenario())


def test_missing_binary_and_environment():
    with pytest.raises(FileNotFoundError):
        asyncio.run(run_process(["/does/not/exist"]))
    result = run('import os,json; print(json.dumps(dict(os.environ)))', env={"ONLY": "value"})
    seen = json.loads(result.stdout)
    # 基线之外只有显式传入的变量；HOME 属于身份基线（宿主有才传），其它宿主变量（如 SHELL）不进
    assert seen["ONLY"] == "value"
    assert seen.get("HOME") == os.environ.get("HOME")
    assert "SHELL" not in seen and "PWD" not in seen


@pytest.mark.parametrize('timeout', [.25, None])
def test_setsid_descendant_pipe_is_bounded(tmp_path, timeout):
    pid_file = tmp_path / 'escaped.pid'
    code = f'''import os,time,pathlib
if os.fork() == 0:
    os.setsid()
    pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
    time.sleep(60)
else:
    while not pathlib.Path({str(pid_file)!r}).exists(): time.sleep(.01)
    {'time.sleep(60)' if timeout else 'pass'}
'''
    try:
        result = run(code, timeout=timeout)
        assert result.seconds < 9
        assert result.timed_out if timeout else result.killed
        assert not result.idle_timed_out
        if timeout is None:
            from pulseloop.runtime.support import check_process, RuntimeFailure
            assert result.exit_code == 0
            with pytest.raises(RuntimeFailure) as failure:
                check_process(result)
            assert failure.value.error['kind'] == 'killed'
            assert failure.value.error['message'] == '后代进程持有管道，已强制回收'
    finally:
        if pid_file.exists():
            os.kill(int(pid_file.read_text()), signal.SIGKILL)


@pytest.mark.parametrize('ignore_term', [False, True])
def test_normal_exit_reaps_group_and_drains_pipes(tmp_path, ignore_term, monkeypatch):
    monkeypatch.setattr("pulseloop.runtime.supervisor.RECLAIM_GRACE", 0.5)
    ready = tmp_path / 'ready'
    code = f'''import os,signal,time,pathlib
if os.fork() == 0:
    def stop(*args):
        print("graceful-output",flush=True)
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, signal.SIG_IGN if {ignore_term!r} else stop)
    pathlib.Path({str(ready)!r}).write_text(str(os.getpid()))
    time.sleep(60)
else:
    while not pathlib.Path({str(ready)!r}).exists(): time.sleep(.01)
    print("parent done",flush=True)
'''
    result = run(code, timeout=.3)
    assert result.exit_code == 0
    assert not result.timed_out and not result.idle_timed_out and not result.killed
    assert not alive(int(ready.read_text()))
    assert 'parent done' in result.stdout
    if not ignore_term:
        assert 'graceful-output' in result.stdout


def test_no_path_still_injects_baseline(monkeypatch):
    for name in ('PATH', 'LANG', 'TMPDIR'):
        monkeypatch.delenv(name, raising=False)
    result = asyncio.run(run_process(['sh', '-c', 'printf "%s\\n" "$PATH" "$LANG" "$TMPDIR"'], env={}))
    assert result.exit_code == 0
    assert len(result.stdout.splitlines()) == 3
    assert all(result.stdout.splitlines())


@pytest.mark.parametrize('transport', ['absent', None])
def test_missing_reader_transport_fails_explicitly(transport):
    from types import SimpleNamespace
    from pulseloop.runtime.supervisor import _close_reader
    reader = SimpleNamespace()
    if transport != 'absent':
        reader._transport = transport
    with pytest.raises(RuntimeError, match=r'Python 3\.12/3\.13.*_transport'):
        _close_reader(reader)

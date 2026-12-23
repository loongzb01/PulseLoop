"""Session ownership survives leader exit and a descendant changing process group."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from pulseloop.runtime import supervisor

pytestmark=pytest.mark.integration

@pytest.mark.parametrize('legacy_record',[False,True])
@pytest.mark.parametrize('new_group',[False,True])
def test_reclaim_session_after_leader_exit(tmp_path,new_group,legacy_record):
    node_dir=tmp_path/'nodes/r1/backend.1'
    marker=tmp_path/'child.pid';ready=tmp_path/'leader.done'
    child=f"import os,time,pathlib; {'os.setpgrp(); ' if new_group else ''}pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(60)"
    leader=f"import subprocess,sys,time,pathlib; subprocess.Popen([sys.executable,'-c',{child!r}],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); p=pathlib.Path({str(marker)!r}); exec('while not p.exists(): time.sleep(.01)')"
    launcher=f"""import asyncio
from pathlib import Path
from pulseloop.runtime import supervisor
async def barrier(proc):
    Path({str(ready)!r}).touch()
    await asyncio.Event().wait()
supervisor._terminate=barrier
asyncio.run(supervisor.run_process([{sys.executable!r},'-c',{leader!r}],node_dir={str(node_dir)!r}))
"""
    parent=subprocess.Popen([sys.executable,'-c',launcher])
    child_pid=None
    unrelated=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],start_new_session=True)
    try:
        deadline=time.monotonic()+10
        while not ready.exists() and time.monotonic()<deadline:
            time.sleep(.02)
        assert ready.exists()
        child_pid=int(marker.read_text());record=json.loads((node_dir/'process.json').read_text())
        assert record['session']==record['pgid']==record['pid']==os.getsid(child_pid)
        if new_group: assert os.getpgid(child_pid)!=record['pgid']
        parent.kill();parent.wait(timeout=5)
        if legacy_record:
            del record['session']
            (node_dir/'process.json').write_text(json.dumps(record))
        assert asyncio.run(supervisor.reclaim(node_dir))=={'alive':True,'killed':True}
        with pytest.raises(ProcessLookupError):os.kill(child_pid,0)
        assert unrelated.poll() is None
        assert asyncio.run(supervisor.reclaim(node_dir))=={'alive':False,'killed':False}
    finally:
        if parent.poll() is None:parent.kill();parent.wait()
        unrelated.kill();unrelated.wait()
        if child_pid:
            try:os.kill(child_pid,signal.SIGKILL)
            except ProcessLookupError:pass

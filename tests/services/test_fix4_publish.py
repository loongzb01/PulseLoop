"""真实 SIGKILL 发布恢复，以及 published 事实与非快进验证范围。"""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from pulseloop.runtime import workspace as ws
from pulseloop.services.common import Hooks
from pulseloop.services.explain import explain
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import git, read_events

pytestmark = pytest.mark.integration
SRC = str(Path(__file__).resolve().parents[2] / "src")  # T7：不依赖 pytest 启动目录


def definition(ff_only=True, code=None):
    code = code or "from pathlib import Path; Path('verified.txt').write_text('VERIFIED'); print('{}')"
    return {"schema": "pulseloop.loop/2", "name": "publish_test",
            "nodes": {"work": {"kind": "program", "timeout_seconds": 10,
                                "params": {"argv": [sys.executable, "-c", code]}}},
            "edges": [], "boundary": {"network": False},
            "publish": {"to": "main", "require_human": False, "fast_forward_only": ff_only}}


@pytest.mark.parametrize("ff_only", [True, False])
@pytest.mark.parametrize("damage", [None, "worktree", "index", "partial_sync"])
def test_sigkill_after_cas_recovers_or_preserves_local_changes(tmp_path, repo, write_loop, ff_only, damage):
    path = write_loop(definition(ff_only))
    root = tmp_path / "runs"
    child = '''
import asyncio, sys
from pathlib import Path
from pulseloop.runtime import workspace
from pulseloop.services.run import run, RunOptions
original = workspace.git
async def barrier(path, *args, **kw):
    result = await original(path, *args, **kw)
    if args[:2] == ('update-ref', 'refs/heads/main'):
        print('CAS_DONE', flush=True)
        await asyncio.Event().wait()
    return result
workspace.git = barrier
asyncio.run(run(Path(sys.argv[1]), RunOptions(repo=Path(sys.argv[2]), run_root=Path(sys.argv[3]), run_id='r1', env={})))
'''
    async def kill_at_cas():
        proc = await asyncio.create_subprocess_exec(sys.executable, "-c", child, str(path), str(repo), str(root),
                                                    env={**os.environ, "PYTHONPATH": SRC},
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), 30)
            assert line == b"CAS_DONE\n", (line, await proc.stderr.read())
            proc.kill()
            assert await asyncio.wait_for(proc.wait(), 10) == -9
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    asyncio.run(kill_at_cas())
    d = root / "runs/publish_test/r1"
    head, old_index = git(repo, "rev-parse", "HEAD"), git(repo, "write-tree")
    assert old_index != git(repo, "rev-parse", "HEAD^{tree}")
    assert not (repo / "verified.txt").exists()
    assert not any(e["type"] == "published" for e in read_events(d))
    if damage == "worktree":
        (repo / "src/app.py").write_text("USER CHANGE")
    elif damage == "index":
        (repo / "local.txt").write_text("USER STAGED")
        git(repo, "add", "local.txt")
    elif damage == "partial_sync":
        # 模拟 index 已更新但文件尚未同步的另一崩溃点，保留现场明确失败。
        git(repo, "read-tree", "HEAD")
    before_index = git(repo, "write-tree")
    out = asyncio.run(resume(d, options=RunOptions(env={})))
    assert git(repo, "rev-parse", "HEAD") == head
    if damage is None:
        assert out.status == "success", out
        assert git(repo, "write-tree") == git(repo, "rev-parse", "HEAD^{tree}")
        assert (repo / "verified.txt").read_text() == "VERIFIED"
        assert git(repo, "status", "--porcelain") == ""
        assert len([e for e in read_events(d) if e["type"] == "published"]) == 1
    else:
        assert (out.status, out.stop_reason) == ("failure", "unrecoverable")
        assert "不能安全补同步" in out.reason
        assert not any(e["type"] == "published" for e in read_events(d))
        assert git(repo, "write-tree") == before_index and not (repo / "verified.txt").exists()
        if damage == "worktree":
            assert (repo / "src/app.py").read_text() == "USER CHANGE"
        if damage == "index":
            assert (repo / "local.txt").read_text() == "USER STAGED"
    assert asyncio.run(resume(d, options=RunOptions(env={}))).status == out.status


@pytest.mark.parametrize("window", ["after_cas", "after_return"])
def test_published_is_recorded_when_external_writer_advances_target(tmp_path, repo, write_loop, monkeypatch, window):
    original_git, original_publish = ws.git, ws.publish
    moved = []

    def advance():
        parent = git(repo, "rev-parse", "HEAD")
        tree = git(repo, "rev-parse", "HEAD^{tree}")
        new = git(repo, "commit-tree", tree, "-p", parent, "-m", "external writer")
        git(repo, "reset", "--hard", new)
        moved.append(new)

    async def git_barrier(path, *args, **kw):
        result = await original_git(path, *args, **kw)
        if args[:2] == ("update-ref", "refs/heads/main"):
            advance()
        return result

    async def return_barrier(*args, **kw):
        result = await original_publish(*args, **kw)
        advance()
        return result

    monkeypatch.setattr(ws, "git" if window == "after_cas" else "publish",
                        git_barrier if window == "after_cas" else return_barrier)
    out = asyncio.run(run(write_loop(definition(False)), RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="r1", env={})))
    assert out.status == "success", out
    pub = [e["payload"] for e in read_events(out.run_dir) if e["type"] == "published"]
    assert len(pub) == 1 and pub[0]["commit"] != moved[0]
    assert git(repo, "rev-parse", "HEAD") == moved[0]
    assert (repo / "verified.txt").read_text() == "VERIFIED"
    assert git(repo, "status", "--porcelain") == ""


def test_non_ff_result_is_explicitly_not_rechecked(tmp_path, repo, write_loop):
    (repo / "left").write_text("0")
    (repo / "right").write_text("0")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "joint constraint")
    loop = definition(False, "from pathlib import Path; Path('left').write_text('6'); print('{}')")
    check = "from pathlib import Path; import json; ok = int(Path('left').read_text()) + int(Path('right').read_text()) <= 10; print(json.dumps({'status': 'pass' if ok else 'fail', 'findings': []}))"
    loop["nodes"]["check"] = {"kind": "check", "params": {"provider": "script", "args": {"argv": [sys.executable, "-c", check]}}}
    loop["edges"] = [{"from": "work", "to": "check"}]
    path = write_loop(loop)

    def advance(event, state):
        if event["type"] == "round_finished":
            (repo / "right").write_text("6")
            git(repo, "add", ".")
            git(repo, "commit", "-m", "independent accepted change")

    out = asyncio.run(run(path, RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="r1", env={}), hooks=Hooks(on_event=advance)))
    assert out.status == "success", out
    events = read_events(out.run_dir)
    checks = [e for e in events if e["type"] == "node_finished" and e.get("node") == "check"]
    assert len(checks) == 1 and checks[0]["payload"]["result"]["output"]["status"] == "pass"
    assert int((repo / "left").read_text()) + int((repo / "right").read_text()) == 12
    pub = next(e["payload"] for e in events if e["type"] == "published")
    assert pub["commit"] != pub["source"]
    explained = asyncio.run(explain(path))
    assert "允许合并，合并结果不经本轮检查" in json.dumps(explained.data, ensure_ascii=False)


@pytest.mark.parametrize("ff_only", [True, False])
def test_already_merged_source_does_not_require_another_publish(tmp_path, repo, write_loop, ff_only):
    def merge_elsewhere(event, state):
        if event["type"] == "round_finished":
            git(repo, "merge", "--no-ff", "-m", "external merge", event["payload"]["commit"])
    out = asyncio.run(run(write_loop(definition(ff_only)),
        RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="r1", env={}),
        hooks=Hooks(on_event=merge_elsewhere)))
    assert out.status == "success", out
    pub = next(e["payload"] for e in read_events(out.run_dir) if e["type"] == "published")
    assert pub["commit"] == (pub["source"] if ff_only else git(repo, "rev-parse", "HEAD"))
    assert git(repo, "status", "--porcelain") == ""

"""fix3 直接复现：非快进发布不经工作树、judge 的 base_tree diff、process.json 身份与 PID 重用核对。"""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from tests.runtime.conftest import git
from pulseloop.runtime import supervisor, workspace
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.models.base import ModelResult
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.support import RuntimeFailure

pytestmark = pytest.mark.integration


def test_non_ff_publish_runs_no_hooks_and_tree_matches_merge_tree(repo, tmp_path):
    async def scenario():
        marker = tmp_path / "post-merge-ran"
        hook = repo / ".git/hooks/post-merge"
        hook.write_text(f"#!/bin/sh\necho ran > {marker}\necho hook > hook-file.txt\ngit add hook-file.txt\n")
        hook.chmod(0o755)
        head = git(repo, "rev-parse", "HEAD")
        work = await workspace.materialize(repo, head, tmp_path / "candidate")
        (work / "a").write_text("a")
        source = await workspace.commit(work, "candidate", "候选")
        (repo / "b").write_text("b")
        target = await workspace.commit(repo, "trunk", "目标")
        expected_tree = git(repo, "merge-tree", "--write-tree", target, source).splitlines()[0]
        result = await workspace.publish(repo, source, "trunk", False)
        assert result == {"commit": git(repo, "rev-parse", "trunk"),
                          "previous": target, "tree": expected_tree}
        assert git(repo, "rev-parse", f"{result['commit']}^{{tree}}") == expected_tree
        assert git(repo, "rev-list", "--parents", "-n", "1", result["commit"]).split()[1:] == [target, source]
        assert not marker.exists()                    # post-merge 钩子没有触发
        assert not (repo / ".git/MERGE_HEAD").exists()  # 未在任何工作树里 merge
        assert not (repo / "hook-file.txt").exists()
        assert (repo / "a").read_text() == "a"        # 检出工作树已同步到合并结果
        assert (repo / "b").read_text() == "b"
    asyncio.run(scenario())


def test_non_ff_publish_conflict_raises_and_leaves_branch(repo, tmp_path):
    async def scenario():
        head = git(repo, "rev-parse", "HEAD")
        work = await workspace.materialize(repo, head, tmp_path / "candidate")
        (work / "base.txt").write_text("candidate\n")
        source = await workspace.commit(work, "candidate", "候选")
        (repo / "base.txt").write_text("target\n")
        target = await workspace.commit(repo, "trunk", "目标")
        with pytest.raises(RuntimeFailure) as error:
            await workspace.publish(repo, source, "trunk", False)
        assert type(error.value).__name__ == "PublishError"
        assert "冲突" in error.value.error["message"]
        assert git(repo, "rev-parse", "trunk") == target
        assert not (repo / ".git/MERGE_HEAD").exists()
        assert git(repo, "status", "--porcelain") == ""
        assert (repo / "base.txt").read_text() == "target\n"
    asyncio.run(scenario())


@pytest.mark.parametrize("transport", ["provider", "backend"])
def test_judge_diff_uses_base_tree_after_agent_commit(context, monkeypatch, repo, transport):
    seen = []
    class Backend:
        async def run(self, prompt, *args, **kwargs):
            seen.append(prompt)
            return BackendResult("judge", '{"verdict":"pass","reasons":[]}', {}, 0)
    class Model:
        default_model = "offline"
        async def complete(self, prompt, **kwargs):
            seen.append(prompt)
            return ModelResult({"verdict": "pass", "reasons": []}, {})
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: Backend())
    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *args: Model())

    async def scenario():
        base = await workspace.tree_hash(repo)
        # agent 本轮改动后自己提交：HEAD 已前进，工作树干净。
        (repo / "round.txt").write_text("本轮改动\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "agent 自提交")
        ctx = replace(context("judge", {"prompt": "审阅", transport: "fake"}), base_tree=base)
        result, _ = await run(ctx)
        assert result["status"] == "ok"
        if transport == "provider":
            assert "diff --git" in seen[0] and "本轮改动" in seen[0]
        else:  # 契约：CLI 型 judge 自己看工作区，提示里只给基线树，不拼 diff（I8）
            assert "diff --git" not in seen[0] and base in seen[0]
        # 不带 base_tree 时仍比 HEAD：同一现场 diff 为空。
        result2, _ = await run(context("judge", {"prompt": "审阅", transport: "fake"}))
        assert result2["status"] == "ok"
        assert "diff --git" not in seen[1]
    asyncio.run(scenario())


def test_process_record_carries_kernel_layout_identity(context):
    ctx = context("program", {"argv": [sys.executable, "-c", "print('{}')"]})
    assert ctx.node_dir.parent.name == "r1" and ctx.node_dir.name == "test.1"
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "ok"
    record = json.loads((ctx.node_dir / "process.json").read_text())
    assert (record["node"], record["attempt"], record["round"]) == ("test", 1, 1)
    assert record["pid"] == record["pgid"]


def test_run_process_identity_kwargs_and_plain_dir(tmp_path):
    async def scenario():
        # 非 kernel 布局：身份只来自显式参数；未给则字段省略，不自拼路径。
        await supervisor.run_process([sys.executable, "-c", "pass"],
                                     node_dir=tmp_path / "elsewhere", node="build", attempt=2, round=3)
        await supervisor.run_process([sys.executable, "-c", "pass"], node_dir=tmp_path / "plain")
    asyncio.run(scenario())
    record = json.loads((tmp_path / "elsewhere/process.json").read_text())
    assert (record["node"], record["attempt"], record["round"]) == ("build", 2, 3)
    plain = json.loads((tmp_path / "plain/process.json").read_text())
    assert not {"node", "attempt", "round"} & plain.keys()


def test_reclaim_refuses_pid_reuse(tmp_path):
    # 经中间进程拉孤，避免被测进程成为 pytest 的直接僵尸子进程。
    pid_file = tmp_path / "pid"
    launcher = subprocess.Popen([sys.executable, "-c",
                                 "import subprocess,sys,pathlib\n"
                                 f"p = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(30)'], start_new_session=True)\n"
                                 f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))"])
    assert launcher.wait(timeout=5) == 0
    pid = int(pid_file.read_text())
    node_dir = tmp_path / "nodes/r1/test.1"
    node_dir.mkdir(parents=True)
    record = {"pid": pid, "pgid": pid, "node": "test", "attempt": 1, "round": 1,
              "started_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}
    path = node_dir / "process.json"

    def alive():
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            groups = subprocess.check_output(["ps", "-axo", "pgid="], text=True).split()
            return str(pid) in groups

    try:
        path.write_text(json.dumps(record))
        # 记录时间早于进程实际启动：pgid 已被重用，不是同一进程，不杀。
        assert asyncio.run(supervisor.reclaim(node_dir)) == {"alive": False, "killed": False}
        assert alive()
        # 记录时间不早于进程启动：身份吻合，正常回收。
        record["started_at"] = datetime.now(timezone.utc).isoformat()
        path.write_text(json.dumps(record))
        assert asyncio.run(supervisor.reclaim(node_dir)) == {"alive": True, "killed": True}
        deadline = time.monotonic() + 2
        while alive() and time.monotonic() < deadline:
            time.sleep(.02)
        assert not alive()
    finally:
        if alive():
            os.killpg(pid, signal.SIGKILL)

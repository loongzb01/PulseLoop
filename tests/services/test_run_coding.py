"""端到端：coding_loop 在真 git 仓库上跑到人批准，resume 后发布并结束。"""
import asyncio
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.services.services_helpers import ROOT, coding_loop, fake_deepseek, git, patch_plugins, read_events
from pulseloop.kernel import types
from pulseloop.kernel.events import event_id
from pulseloop.kernel.state import to_plain
from pulseloop.kernel.store import Store
from pulseloop.services.common import Hooks
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run

pytestmark = pytest.mark.integration
GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop"
FIXTURE_SNAPSHOT_VERSION = "pulseloop.snapshot/1"   # 夹具 snapshot.json 的版本串；store 已不写快照（O4），这里按同一结构拼


def _snapshot(state):
    """拼出与夹具 snapshot.json 同样的结构：{schema, last_seq, state=to_plain(状态)}。"""
    return {"schema": FIXTURE_SNAPSHOT_VERSION, "last_seq": state.last_seq, "state": to_plain(state)}


def _shape(events):
    return [(e["type"], e.get("node"), e.get("attempt")) for e in events if e["type"] != "node_progress"]


async def _coding(tmp_path, repo, write_loop, monkeypatch, run_id="r1"):
    loop, values = coding_loop()
    path = write_loop(loop)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key-for-tests")
    seen, pauses = [], []
    hooks = Hooks(on_event=lambda ev, st: seen.append(ev["type"]), on_pause=pauses.append)
    opts = RunOptions(repo=repo, run_root=tmp_path / "runs", run_id=run_id, vars=values)
    async with fake_deepseek(monkeypatch) as calls:
        first = await run(path, opts, hooks=hooks)
        assert first.status == "paused" and first.pause["reason"] == "merge_review"
        assert pauses and pauses[0]["node"] == "approve"
        second = await resume(first.run_dir, {"action": "approve", "by": "demo-user", "via": "cli"}, hooks=hooks)
    assert len(calls) == 1
    return first, second, seen


@pytest.fixture(scope="module")
def coding_run(tmp_path_factory, repo_template):
    """W4：两条用例共用的一次真跑（原来各跑一次，只有 run_id 不同）。两条之后都只读日志与仓库，不改运行目录与仓库。
    模块级夹具排在函数级的 registered_plugins、_no_host_executors、fake_dsh 之前，这里自己做同样的隔离。"""
    tmp = tmp_path_factory.mktemp("coding-run")
    repo = tmp / "repo"
    shutil.copytree(repo_template, repo, symlinks=True)
    loop, _ = coding_loop()
    loop_path = tmp / "loop.json"
    loop_path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        patch_plugins(mp)
        mp.setenv("PULSELOOP_EXECUTORS", str(tmp / "no-executors" / "executors.json"))
        mp.setenv("PULSELOOP_LEDGER", str(tmp / "no-executors" / "ledger.jsonl"))
        mp.setenv("PULSELOOP_DSH", str(ROOT / "tests" / "services" / "fake_dsh.py"))
        before = git(repo, "rev-parse", "main")
        first, second, seen = asyncio.run(_coding(tmp, repo, lambda _loop: loop_path, mp))
    return SimpleNamespace(repo=repo, before=before, first=first, second=second, seen=seen)


def test_coding_loop_end_to_end(coding_run):
    repo, before, first, second, seen = (coding_run.repo, coding_run.before, coding_run.first,
                                         coding_run.second, coding_run.seen)
    assert second.status == "success" and second.stop_reason == "rounds"
    events = read_events(second.run_dir)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert len({e["id"] for e in events}) == len(events)
    for ev in events:
        assert types.validate("event", ev) == [], ev["type"]
        assert ev["id"] == event_id(ev["run_id"], ev["type"], ev["round"], ev["branch"], ev.get("node"),
                                    ev.get("attempt"), ev["payload"])
    assert seen == [e["type"] for e in events]
    types_ = [e["type"] for e in events]
    assert types_.count("run_started") == 2 and types_[-1] == "run_finished"
    assert types_[-5:] == ["node_finished", "round_finished", "published", "decision", "run_finished"]
    candidate = next(e for e in events if e['type'] == 'round_candidate')
    review = next(e for e in events if e['type'] == 'node_finished' and e['node'] == 'review')
    assert review['seq'] < candidate['seq'] < first.pause['seq']
    # 回放等于快照：持锁方的状态拼成快照结构，过一遍 JSON 往返，仍等于从日志重新折叠
    with Store.open(second.run_dir) as store:
        snap = json.loads(json.dumps(_snapshot(store.state), ensure_ascii=False, sort_keys=True))
        assert snap["state"] == to_plain(store.replay()) and snap["last_seq"] == len(events)
    # 目标分支真的快进到本 run 的支线
    branch = f"pl/coding_loop/r1"
    assert git(repo, "rev-parse", "main") == git(repo, "rev-parse", branch) != before
    assert git(repo, "merge-base", "--is-ancestor", before, "main") == ""
    assert (repo / "src" / "feature.py").exists()
    finished = next(e for e in events if e["type"] == "round_finished")["payload"]
    assert finished["accepted"] and finished["commit"] == git(repo, "rev-parse", "main")
    published = next(e for e in events if e["type"] == "published")["payload"]
    assert published == {"to": "main", "source": finished["commit"], "commit": finished["commit"], "previous": before}
    # golden：夹具与这次真实运行的事件结构一致，且能回放
    if os.environ.get("PULSELOOP_RECORD_GOLDEN") == "1":
        for name in ("events.jsonl", "loop.json"):
            shutil.copy(Path(second.run_dir) / name, GOLDEN / name)
        (GOLDEN / "snapshot.json").write_text(json.dumps(snap, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                                              encoding="utf-8")
    golden = [json.loads(line) for line in (GOLDEN / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    expected = _shape(golden)
    checkpoint = expected.pop(next(i for i, e in enumerate(expected) if e[0] == 'round_candidate'))
    expected.insert(next(i for i, e in enumerate(expected) if e[0] == 'paused'), checkpoint)
    assert expected == _shape(events)  # 旧 golden 保留：仅候选树前移，其他事件结构不变


def test_a11_live_log_has_recovery_and_closing_facts(coding_run):
    """A-11：golden 旧、缺恢复与收尾事实，_shape 只比类型/节点/尝试号看不出来。这里不看 golden，
    直接断言现行引擎当场跑出的日志：碰树节点的 node_started 带 tree_before（中断恢复按它回滚），
    round_finished 记 ended_by=approve，run_finished 带停止说明，engineer 的产物清单含 stdout 与 stderr。"""
    second = coding_run.second
    events = read_events(second.run_dir)
    starts = {e["node"]: e["payload"] for e in events if e["type"] == "node_started"}
    for node in ("engineer", "tests", "review"):
        tree = starts[node].get("tree_before")
        assert isinstance(tree, str) and len(tree) == 40, (node, starts[node])
    rounds = [e["payload"] for e in events if e["type"] == "round_finished"]
    assert [r.get("ended_by") for r in rounds] == ["approve"]
    end = events[-1]
    assert end["type"] == "run_finished" and end["payload"]["stop_reason"] == "rounds"
    assert isinstance(end["payload"].get("reason"), str) and end["payload"]["reason"].strip()
    engineer = next(e["payload"]["result"] for e in events if e["type"] == "node_finished" and e["node"] == "engineer")
    assert {"stdout", "stderr"} <= set(engineer.get("artifacts", [])), engineer.get("artifacts")


def _strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for k, v in x.items():
            yield k
            yield from _strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v)


def test_golden_loop_has_no_absolute_paths():
    """golden 要能在任何机器上回放：loop.json 里不许出现本机绝对路径。"""
    loop = json.loads((GOLDEN / "loop.json").read_text(encoding="utf-8"))
    bad = [s for s in _strings(loop) if s.startswith("/") or "/Users/" in s or ".worktrees" in s or ":\\" in s]
    assert bad == []


def test_golden_replays_to_snapshot():
    store = Store(GOLDEN)
    snap = json.loads((GOLDEN / "snapshot.json").read_text(encoding="utf-8"))
    assert _snapshot(store.replay()) == snap

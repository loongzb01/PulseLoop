"""check/judge 不是写者（§17，陌生人第二次上手第 3 点）：读树节点留下的改动自动回滚、判决照用；
人对 agent 越界选 a（放行）或 r（只回滚越界文件）之后，下游 check 的 pass 照用，不触发 retry 重跑 AI。
loop 形状照陌生人的 wc：agent 写 wc.py/test_wc.py → check 跑 python3 -m unittest（产生 __pycache__）→ approve。"""
import asyncio

import pytest

from tests.services.services_helpers import git, read_events
from tests.services.test_run_variants import _opts, _trace, _valid
from pulseloop.services.resume import resume
from pulseloop.services.run import run

pytestmark = pytest.mark.integration

WC = "def count(text):\n    return len(text.splitlines()), len(text.split())\n"
TEST_WC = ("import unittest\nfrom wc import count\n\n\nclass T(unittest.TestCase):\n"
           "    def test_count(self):\n        self.assertEqual(count('a b\\nc\\n'), (2, 3))\n")


def wc_loop(task, after="tests"):
    """write（假 dsh）→ tests（真 unittest）→ approve；失败分流与发布同陌生人的 wc.json。"""
    nodes = {
        "write": {"kind": "agent", "params": {"task": task}, "retry": {"from": "write", "max": 2}},
        "tests": {"kind": "check", "params": {"provider": "tests", "args": {"command": "python3 -m unittest"}},
                  "retry": {"from": "write", "max": 2}, "join": "any"},
        "ask_write": {"kind": "gate", "params": {"mode": "human", "reason": "plan_review", "prompt": "write 耗尽"}},
        "ask_tests": {"kind": "gate", "params": {"mode": "human", "reason": "plan_review", "prompt": "tests 耗尽"}},
        "approve": {"kind": "gate", "ends": "success", "join": "any",
                    "params": {"mode": "human", "reason": "merge_review", "prompt": "发布吗"}}}
    edges = [{"from": "write", "to": "tests"},
             {"from": "write", "to": "ask_write", "when": {"on_failure": True}},
             {"from": "ask_write", "to": "tests", "when": {"field": "verdict", "equals": "pass"}},
             {"from": "tests", "to": "ask_tests", "when": {"on_failure": True}},
             {"from": "tests", "to": "approve", "when": {"field": "status", "in": ["pass", "warn"]}},
             {"from": "ask_tests", "to": "approve", "when": {"field": "verdict", "equals": "pass"}}]
    return {"schema": "pulseloop.loop/2", "name": "wc", "nodes": nodes, "edges": edges,
            "iteration": {"max_rounds": 1},
            "boundary": {"write_paths": ["wc.py", "test_wc.py"], "network": False},
            "publish": {"to": "main", "fast_forward_only": True, "require_human": True}}


@pytest.fixture
def wc_repo(repo, monkeypatch):  # noqa: F811 - fixture
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)   # 要 unittest 真的留下 .pyc
    (repo / "wc.py").write_text(WC)
    (repo / "test_wc.py").write_text(TEST_WC)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "wc")
    return repo


def candidate(events):
    return next(e for e in reversed(events) if e["type"] == "round_candidate")["payload"]


def assert_no_rerun(events):
    """write 只跑一次、没有 retry_scheduled；tests 判 pass；停在 approve 的合并审阅。
    unittest 留下的 __pycache__ 自 2026-10-19（§17 Python 缓存不算改动）起根本不进树：
    不再触发"留下 N 个文件已回滚"的 note（没有可回滚的改动），也不判越界。"""
    trace = _trace(events)
    assert [(n, a) for t, n, a in trace if t == "node_started"] == [("write", 1), ("tests", 1)], trace
    assert not [e for e in events if e["type"] == "retry_scheduled"]
    done = next(e for e in events if e["type"] == "node_finished" and e["node"] == "tests")["payload"]["result"]
    assert done["output"]["status"] == "pass" and done["workspace"]["changed_files"] == []
    assert not [e for e in events if e["type"] == "node_progress" and e["node"] == "tests"
                and "已回滚" in (e["payload"].get("note") or "")]
    assert not [e for e in events if e["type"] == "boundary_violation" and e["node"] == "tests"]
    pause = [e for e in events if e["type"] == "paused"][-1]
    assert (pause["node"], pause["payload"]["reason"]) == ("approve", "merge_review")


def test_check_leftovers_are_reverted_without_pause(tmp_path, wc_repo, fake_dsh, write_loop):
    """没有 agent 越界：tests 的 __pycache__ 自 2026-10-19 起不算改动（§17），不暂停越界，一路到合并审阅；
    发布的提交里没有 pyc。"""
    out = asyncio.run(run(write_loop(wc_loop("py:wc.py py:test_wc.py")), _opts(tmp_path)))
    assert out.status == "paused", out
    events = read_events(out.run_dir)
    _valid(events)
    assert_no_rerun(events)
    assert not [e for e in events if e["type"] == "boundary_violation"]
    assert sorted(candidate(events)["changed_files"]) == ["test_wc.py", "wc.py"]
    done = asyncio.run(resume(out.run_dir, {"action": "approve", "by": "t"}))
    assert done.status == "success", done
    assert "__pycache__" not in git(wc_repo, "ls-tree", "-r", "--name-only", "main")


@pytest.mark.parametrize("answer, kept", [("revert_files", []), ("allow", ["notes.txt"])])
def test_after_human_resolution_check_pass_is_used(tmp_path, wc_repo, fake_dsh, write_loop, answer, kept):
    """write 越界写了 notes.txt → 暂停；人选 r 或 a 之后 tests 照常 pass，不回 write 重跑；候选树没有 pyc。"""
    out = asyncio.run(run(write_loop(wc_loop("py:wc.py py:test_wc.py write:notes.txt")), _opts(tmp_path)))
    assert out.status == "paused" and out.pause["reason"] == "boundary_violation", out
    out = asyncio.run(resume(out.run_dir, {"action": answer, "by": "t"}))
    assert out.status == "paused", out
    events = read_events(out.run_dir)
    _valid(events)
    resolved = next(e for e in events if e["type"] == "boundary_resolved")["payload"]
    assert (resolved["resolver"], resolved["resolution"]) == ("human", answer)
    assert_no_rerun(events)
    files = candidate(events)["changed_files"]
    assert sorted(files) == sorted(["test_wc.py", "wc.py", *kept])
    assert not [f for f in files if "__pycache__" in f or f.endswith(".pyc")]


def test_judge_leftovers_are_reverted_and_verdict_used(tmp_path, wc_repo, fake_dsh, write_loop):
    """CLI judge 改了树：同样回滚、记 note，verdict=pass 照用，不判越界。"""
    loop = wc_loop("py:wc.py")
    loop["nodes"]["tests"] = {"kind": "judge", "join": "any", "retry": {"from": "write", "max": 2},
                              "params": {"prompt": "审阅 write:scratch.txt", "backend": "dsh"}}
    loop["edges"] = [e if e["from"] != "tests" or "on_failure" in e["when"] else
                     {"from": "tests", "to": "approve", "when": {"field": "verdict", "equals": "pass"}}
                     for e in loop["edges"]]
    out = asyncio.run(run(write_loop(loop), _opts(tmp_path)))
    assert out.status == "paused", out
    events = read_events(out.run_dir)
    _valid(events)
    done = next(e for e in events if e["type"] == "node_finished" and e["node"] == "tests")["payload"]["result"]
    assert done["output"]["verdict"] == "pass" and done["workspace"]["changed_files"] == []
    assert any(e["type"] == "node_progress" and e["payload"].get("note") == "tests 留下 1 个文件已回滚：scratch.txt"
               for e in events)
    assert not [e for e in events if e["type"] in ("boundary_violation", "retry_scheduled")]
    assert candidate(events)["changed_files"] == ["wc.py"]
    assert out.pause["node"] == "approve"


def test_agent_cache_files_are_not_violations(tmp_path, wc_repo, fake_dsh, write_loop):
    """agent 留下 write_paths 之外的 __pycache__/*.pyc 与 .pytest_cache/（仓库没有 .gitignore 排除它们）：
    不算改动、不判越界、不暂停，不进候选提交与发布（2026-10-19 §17）。"""
    task = "py:wc.py py:.pytest_cache/v/cache/lastfailed py:pkg/__pycache__/x.cpython-312.pyc"
    out = asyncio.run(run(write_loop(wc_loop(task)), _opts(tmp_path)))
    assert out.status == "paused", out
    events = read_events(out.run_dir)
    _valid(events)
    assert not [e for e in events if e["type"] == "boundary_violation"]
    assert [(p["node"], p["payload"]["reason"]) for p in events if p["type"] == "paused"] == [
        ("approve", "merge_review")]
    assert candidate(events)["changed_files"] == ["wc.py"]
    done = asyncio.run(resume(out.run_dir, {"action": "approve", "by": "t"}))
    assert done.status == "success", done
    published = git(wc_repo, "ls-tree", "-r", "--name-only", "main")
    assert "__pycache__" not in published and ".pytest_cache" not in published

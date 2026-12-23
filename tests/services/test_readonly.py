"""不执行的用例：simulate、explain、demo、inspect。"""
import asyncio
import json

import pytest

from tests.services.services_helpers import EXAMPLES, ROOT, example
from pulseloop.kernel.state import to_plain
from pulseloop.services.common import Hooks
from pulseloop.services.demo import demo
from pulseloop.services.explain import explain
from pulseloop.services.inspect import inspect
from pulseloop.services.simulate import minimal, simulate

pytestmark = pytest.mark.fast_contract
GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop"


def _ran(out):
    return [(s["node"], s["attempt"]) for s in out.data["path"] if s["step"] == "run"]


def test_simulate_coding_pauses_at_gate_then_merges():
    out = asyncio.run(simulate(EXAMPLES / "loop_coding.json"))
    assert out.status == "success"
    assert [n for n, _ in _ran(out)] == ["engineer", "tests", "review", "approve"]
    assert {"step": "publish", "to": "main"} in out.data["path"] and out.data["problems"] == []
    assert out.data["path"][-1] == {"step": "decision", "action": "stop", "reason": "已跑满 max_rounds=1"}
    assert out.data["pauses"] == [{"reason": "merge_review", "node": "approve", "prompt": "合并到 main 吗"}]
    assert out.data["never_reached"] == [] and out.data["rounds"] == [{"round": 1, "outcome": "success"}]
    stop = asyncio.run(simulate(EXAMPLES / "loop_coding.json", answer=None))
    assert stop.status == "paused" and stop.pause["reason"] == "merge_review"
    rejected = asyncio.run(simulate(EXAMPLES / "loop_coding.json", answer="reject"))
    assert rejected.status == "failure" and not any(s["step"] == "publish" for s in rejected.data["path"])


def test_simulate_ui_locate_paths():
    loop = EXAMPLES / "loop_ui_locate.json"
    default = asyncio.run(simulate(loop))  # 脚本不存在：最小实例里没有 found，走 else 到 not_found
    assert [n for n, _ in _ran(default)] == ["capture", "ground_coarse", "not_found"]
    assert default.status == "failure" and set(default.data["never_reached"]) == {"crop", "ground_fine", "convert"}
    found = asyncio.run(simulate(loop, outputs={"ground_coarse": {"found": True},
                                                "ground_fine": [{"found": False}, {"found": True}]}))
    assert _ran(found) == [("capture", 1), ("ground_coarse", 1), ("crop", 1), ("ground_fine", 1), ("crop", 2),
                           ("ground_fine", 2), ("convert", 1)]
    assert found.status == "success" and found.data["never_reached"] == ["not_found"]
    retry = next(s for s in found.data["path"] if s["step"] == "retry")
    assert (retry["node"], retry["trigger"], retry["remaining"]) == ("crop", "ground_fine", 0)


def test_simulate_iterative_rounds_and_events():
    seen = []
    out = asyncio.run(simulate(EXAMPLES / "loop_iterative.json", rounds=2,
                               outputs={"backtest": {"sharpe": 1.2}}, hooks=Hooks(on_event=lambda e, s: seen.append(e))))
    assert out.status == "success" and len(out.data["rounds"]) == 2
    assert [n for n, _ in _ran(out)] == ["tune", "backtest", "sanity", "ok"] * 2
    assert out.data["metrics"] == {"sharpe": 1.2} and len(seen) == out.data["events"]


def test_minimal_instance():
    schema = {"type": "object", "required": ["a", "b", "c"], "properties": {
        "a": {"type": "integer"}, "b": {"enum": ["x", "y"]}, "c": {"type": "object", "required": ["d"],
                                                                 "properties": {"d": {"type": "boolean"}}}}}
    assert minimal(schema) == {"a": 0, "b": "x", "c": {"d": False}}


def test_simulate_invalid():
    out = asyncio.run(simulate({"schema": "pulseloop.loop/2", "name": "x", "nodes": {}, "edges": []}))
    assert out.status == "invalid" and out.errors[0]["code"] == "EMPTY"


@pytest.mark.parametrize("name", ["loop_coding.json", "loop_iterative.json", "loop_ui_locate.json"])
def test_explain_mentions_every_node_and_condition(name):
    loop = example(name)
    out = asyncio.run(explain(loop))
    text = "\n".join(out.data["lines"])
    for node in loop["nodes"]:
        assert f"{node}：" in text
    for edge in loop["edges"]:
        if "field" in (edge.get("when") or {}):
            assert edge["when"]["field"] in text
    assert len(out.data["nodes"]) == len(loop["nodes"])


def test_explain_coding_sentences():
    out = asyncio.run(explain(EXAMPLES / "loop_coding.json", verbose=True))
    text = "\n".join(out.data["lines"])
    assert ("2. tests：检查，用 tests 检查（命令：pytest -q）；判 status=fail 时回到 engineer 重做，最多重试 2 次"
            + "（若 engineer 本轮被跳过则不重试、直接按失败处理）；它自己后端或输出出错则原地重跑 1 次（不占上面的重试次数，也不回到 engineer）") in text   # M10/M11：不写总尝试数，括号各归各句
    assert "status ∈ {pass、warn} → review" in text
    assert "暂停等人（合并审阅）：合并到 main 吗" in text
    assert "成功即本轮成功" in text and "节点不许联网" in text
    assert "发布：每轮被接纳后发布到 main（只许快进）；发布前这一轮必须有人在关卡上批准" in text
    assert "花费不超过 5 USD" in text and "编译后的边：" in text
    it = asyncio.run(explain(EXAMPLES / "loop_iterative.json")).data["iteration"]
    assert "sharpe 达到 2 → 停止（目标达成）" in it and "连续 10 轮没有进展 → 暂停（没有进展）" in it


def test_explain_ui_locate_numbering():
    nodes = asyncio.run(explain(EXAMPLES / "loop_ui_locate.json")).data["nodes"]
    assert [(n["num"], n["node"]) for n in nodes][-2:] == [("5a", "convert"), ("5b", "not_found")]
    fine = next(n["text"] for n in nodes if n["node"] == "ground_fine")
    assert "found = false 也算失败" in fine and "found = true → convert" in fine


def test_explain_retry_when_equal_to_default_failure_is_not_repeated():
    """retry.when 与该种类的默认失败定义相同时，不再追加"（… 也算失败）"；不同才追加。"""
    base = {"schema": "pulseloop.loop/2", "name": "x", "nodes": {
        "a": {"kind": "agent", "params": {"task": "t"}},
        "c": {"kind": "check", "params": {"provider": "tests"},
              "retry": {"from": "a", "max": 2, "when": {"field": "status", "equals": "fail"}}},
        "j": {"kind": "judge", "params": {"prompt": "p"},
              "retry": {"from": "a", "max": 2, "when": {"field": "verdict", "equals": "block"}}},
        "w": {"kind": "check", "params": {"provider": "tests"},
              "retry": {"from": "a", "max": 2, "when": {"field": "status", "in": ["fail"]}}},
        "n": {"kind": "check", "params": {"provider": "tests"},
              "retry": {"from": "a", "max": 2, "when": {"field": "status", "equals": "warn"}}}},
        "edges": [{"from": "a", "to": "c"}, {"from": "c", "to": "j"}, {"from": "j", "to": "w"},
                  {"from": "w", "to": "n"}]}
    nodes = {n["node"]: n["text"] for n in asyncio.run(explain(base)).data["nodes"]}
    for nid in ("c", "j", "w"):
        assert "也算失败" not in nodes[nid] and "最多重试 2 次（若 a 本轮被跳过则不重试、直接按失败处理）；" in nodes[nid]
    assert "（status = warn 也算失败）" in nodes["n"]


def test_demo_replays_recorded_events_file():
    seen = []
    lines = (GOLDEN / "events.jsonl").read_text(encoding="utf-8").splitlines()
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
    out = asyncio.run(demo(GOLDEN / "events.jsonl", speed=0.001, sleep=sleep, max_gap=2.0,
                           hooks=Hooks(on_event=lambda e, s: seen.append((e, s)))))
    assert waits and max(waits) == 2.0
    assert out.data["events"] == len(lines) == len(seen)
    assert seen[-1][1].last_seq == len(lines) and out.status == seen[-1][1].result["status"]


def test_demo_waits_by_original_gaps():
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
    out = asyncio.run(demo(GOLDEN, speed=1e6, sleep=sleep))
    assert out.status == "success" and len(waits) == out.data["events"] - 1
    assert all(w >= 0 for w in waits)


def test_inspect_golden():
    out = asyncio.run(inspect(GOLDEN))
    summary = out.data["summary"]
    assert out.status == "success" and out.stop_reason == "rounds"
    assert summary["nodes"]["main"]["engineer"]["status"] == "finished"
    assert summary["nodes"]["main"]["engineer"]["usage"]["total_tokens"] == 17
    assert summary["rounds"][0]["accepted"] and summary["budget"]["rounds"] == 1.0
    assert summary["usage"]["total_tokens"] >= 17 and summary["pause"] is None
    snapshot = json.loads((GOLDEN / "snapshot.json").read_text(encoding="utf-8"))
    assert out.data["state"] == snapshot["state"]


def test_simulate_ends_with_run_finished():
    seen = []
    out = asyncio.run(simulate(EXAMPLES / "loop_coding.json", hooks=Hooks(on_event=lambda e, s: seen.append((e, s)))))
    assert seen[-1][0]["type"] == "run_finished" and seen[-1][1].status == "finished"
    assert seen[-1][0]["payload"]["status"] == out.status == "success"
    paused = []
    asyncio.run(simulate(EXAMPLES / "loop_coding.json", answer=None, hooks=Hooks(on_event=lambda e, s: paused.append(e))))
    assert paused[-1]["type"] == "paused"                  # 停在暂停上的模拟不收尾


def test_replay_hands_over_history(tmp_path):
    from pulseloop.services.replay import replay
    seen = []
    out = asyncio.run(replay(GOLDEN, hooks=Hooks(on_event=lambda e, s: seen.append((e["seq"], s.last_seq)))))
    n = len((GOLDEN / "events.jsonl").read_text(encoding="utf-8").splitlines())
    assert out.status == "success" and out.data["events"] == n
    assert seen == [(i, i) for i in range(1, n + 1)]
    assert asyncio.run(replay(tmp_path / "nope")).errors[0]["code"] == "RUN_DIR_MISSING"


def test_select_options_never_omit_frontier_branches():
    from pulseloop.services.rounds import select_options
    frontier = [f"b{i}" for i in range(100)]
    options = select_options(frontier)
    assert [o["label"] for o in options if o["action"] == "select"] == frontier
    assert len({o["key"] for o in options}) == len(options) == 101
    assert options[-1]["action"] == "stop"
    assert options[9]["key"] == "10" and options[99]["key"] == "100"


# ---- O2：轮询的增量进度（audit5 报告 3-2）----

def _golden_prefix(run_dir, lines, n, half=b""):
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "loop.json").write_bytes((GOLDEN / "loop.json").read_bytes())
    (run_dir / "events.jsonl").write_bytes(b"".join(lines[:n]) + half)


def test_o2_follower_matches_progress_while_log_grows(tmp_path):
    """O2(a)：逐条追加、一次多条、先写半行再补全；Follower.poll 与同一时刻的 progress() 逐字相同。"""
    from pulseloop.services.progress import Follower, progress
    lines = (GOLDEN / "events.jsonl").read_bytes().splitlines(keepends=True)
    run_dir = tmp_path / "run"
    _golden_prefix(run_dir, lines, 1)
    follow = Follower(run_dir)
    steps = [(n, b"") for n in range(1, 6)] + [(9, b""), (9, lines[9][:15]), (10, b""), (len(lines), b"")]
    for n, half in steps:
        with open(run_dir / "events.jsonl", "wb") as f:      # 同一 inode 只往后写，像运行器追加一样
            f.write(b"".join(lines[:n]) + half)
        for since in (0, max(0, n - 3)):
            assert follow.poll(since) == progress(run_dir, since), (n, half, since)
    assert follow.poll(0)["status"] == "success"


def test_o2_follower_rereads_after_truncate_replace_and_bad_line(tmp_path):
    """O2(b)：截断、换 inode 替换、坏行之后与 progress() 相同；坏行修好后接着对得上。"""
    import os
    from pulseloop.services.progress import Follower, progress
    lines = (GOLDEN / "events.jsonl").read_bytes().splitlines(keepends=True)
    run_dir = tmp_path / "run"
    _golden_prefix(run_dir, lines, 12)
    follow = Follower(run_dir)
    assert follow.poll(0) == progress(run_dir, 0)
    (run_dir / "events.jsonl").write_bytes(b"".join(lines[:4]))                    # 截断
    assert follow.poll(0) == progress(run_dir, 0) and follow.poll(0)["seq"] == 4
    tmp = run_dir / "events.new"
    tmp.write_bytes(b"".join(lines))
    os.replace(tmp, run_dir / "events.jsonl")                                     # 换 inode
    assert follow.poll(2) == progress(run_dir, 2)
    with open(run_dir / "events.jsonl", "ab") as f:
        f.write(b"{not json}\n")
    bad = follow.poll(0)
    assert bad["status"] == "invalid" and bad == progress(run_dir, 0)
    (run_dir / "events.jsonl").write_bytes(b"".join(lines[:7]))
    assert follow.poll(0) == progress(run_dir, 0) and follow.poll(0)["seq"] == 7
    assert follow.poll(-1) == progress(run_dir, -1)                               # 坏游标同口径


def test_o2_until_stop_checks_loop_schema_once(tmp_path, monkeypatch):
    """O2(d)：until_stop 轮询期间 loop.json 只过一次 schema；事件每条只严格校验一次；返回与 progress() 相同。"""
    from pulseloop.kernel import store as KS, types as T
    from pulseloop.services import detach
    from pulseloop.services.progress import progress
    lines = (GOLDEN / "events.jsonl").read_bytes().splitlines(keepends=True)
    run_dir = tmp_path / "run"
    _golden_prefix(run_dir, lines, 5)                       # 运行中：不是停点，会一直轮询
    counts = {"loop": 0, "event": 0}
    orig = T.validate

    def counted(kind, obj):
        counts[kind] = counts.get(kind, 0) + 1
        return orig(kind, obj)
    monkeypatch.setattr(T, "validate", counted)
    monkeypatch.setattr(detach, "POLL", 0)

    class Runner:
        polls = 0
        run_dir = tmp_path / "run"

        def exited(self):
            Runner.polls += 1
            if Runner.polls == 10:                          # 轮询中途运行器追加了两条
                with open(run_dir / "events.jsonl", "ab") as f:
                    f.write(lines[5] + lines[6])
            return Runner.polls > 30
    got = asyncio.run(detach.until_stop(run_dir, 0, 3600, Runner()))
    assert Runner.polls > 30 and counts["loop"] == 1 and counts["event"] == 7
    monkeypatch.undo()
    assert got["exited"] and got["progress"] == progress(run_dir, 0) and got["progress"]["seq"] == 7


# ---- O3：inspect、demo、replay 不重复干活（audit5 报告 3-4）----

def test_o3_inspect_folds_once_and_progress_is_unchanged(monkeypatch):
    """O3：一次 inspect 只折叠一遍（render 接 inspect 折好的 state）；progress 段与不传 state 的 render 逐字相同。"""
    from pulseloop.kernel.state import fold
    from pulseloop.kernel.store import read_events_strict
    from pulseloop.services import inspect as I, progress as P
    calls = []

    def counted(*a, **k):
        calls.append(1)
        return fold(*a, **k)
    monkeypatch.setattr(I, "fold", counted)
    monkeypatch.setattr(P, "fold", counted)
    out = asyncio.run(inspect(GOLDEN, since_seq=3))
    assert len(calls) == 1
    monkeypatch.undo()
    loop = json.loads((GOLDEN / "loop.json").read_text(encoding="utf-8"))
    assert out.data["progress"] == P.render(loop, read_events_strict(GOLDEN / "events.jsonl"), 3)


def test_o3_demo_feed_validates_each_event_once(monkeypatch):
    """O3：demo 严格读日志时每条过一次 event schema，feed 不再重复过。"""
    from pulseloop.kernel import types as T
    n = len((GOLDEN / "events.jsonl").read_bytes().splitlines())
    seen = {"event": 0}
    orig = T.validate

    def counted(kind, obj):
        if kind == "event":
            seen["event"] += 1
        return orig(kind, obj)
    monkeypatch.setattr(T, "validate", counted)
    out = asyncio.run(demo(GOLDEN, speed=0))
    assert out.status == "success" and out.data["events"] == n and seen["event"] == n


def test_o3_replay_checks_run_dir_once(monkeypatch):
    """O3：replay 与它交给的 demo 对同一个目录只做一次 run_dir_problem；坏目录照旧由 replay 报。"""
    from pulseloop.services import common as C, demo as D, replay as R
    calls = []
    orig = C.run_dir_problem

    def counted(*a, **k):
        calls.append(a[0])
        return orig(*a, **k)
    monkeypatch.setattr(R, "run_dir_problem", counted)
    monkeypatch.setattr(D, "run_dir_problem", counted)
    out = asyncio.run(R.replay(GOLDEN))
    assert out.status == "success" and len(calls) == 1
    assert asyncio.run(demo(GOLDEN, speed=0)).status == "success" and len(calls) == 2   # 直接 demo 目录仍自己查

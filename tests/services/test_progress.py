"""progress：(loop, 事件日志) → 给人看的进度文字。真 run 停在 merge_review、resume 跑到结束；纯函数、since_seq、坏输入。"""
import asyncio
import builtins
import json
import shutil

import pytest

from tests.services.services_helpers import ROOT, coding_loop, fake_deepseek, read_events
from pulseloop.kernel import events as E, store
from pulseloop.services.progress import Follower, progress, render
from tests.kernel.kernel_helpers import coding_run, numbered
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run

GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop" / "real_run"


def _golden():
    events = [json.loads(line) for line in (GOLDEN / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    return json.loads((GOLDEN / "loop.json").read_text(encoding="utf-8")), events


@pytest.mark.fast_contract
def test_render_is_pure_and_uses_because_wording():
    loop, events = _golden()
    first, second = render(loop, events[:31]), render(loop, events[:31])
    assert json.dumps(first, ensure_ascii=False) == json.dumps(second, ensure_ascii=False)
    assert first["status"] == "paused" and first["seq"] == 31 and first["pause"]["reason"] == "blocked"
    lines = first["lines"]
    # 跑过的节点：because 原句 + 改动文件与该次用量
    assert "[25] engineer 第 1 次尝试完成：改了 2 个文件（src/calc.py、tests/test_calc.py）；用量：共 40810 token，11.0 秒" in lines
    assert "[28] tests 第 1 次尝试完成：status=pass，0 条 findings；用量：0.5 秒" in lines
    # judge 的理由按 "；" 连，与重试 note、暂停 prompt 同口径
    reasons = events[29]["payload"]["result"]["output"]["reasons"]
    assert "    review：" + "；".join(reasons) in lines
    # node_started / node_progress 不单列；还没回答的 paused 只在末尾暂停段出现一次
    assert not any(line.startswith(("[3] ", "[4] ", "[31] ")) for line in lines)
    assert lines[-6:] == [
        "用量：输入 7541 token，输出 1450 token，缓存读 32896 token，缓存写 0 token，共 41887 token，15.4 秒（预算 5 USD）",
        "状态：暂停等人，第 1 轮，支线 main",
        f"暂停（卡住了，第 31 号，节点 review）：{events[30]['payload']['prompt']}",
        "    y 批准（action=approve）", "    n 驳回（action=reject）", "    s 停止运行（action=stop）"]


@pytest.mark.fast_contract
def test_render_since_seq_and_finished_tail():
    loop, events = _golden()
    done = render(loop, events, since_seq=35)
    assert done["status"] == "success" and done["pause"] is None and done["seq"] == 45
    assert done["lines"][0] == "[36] 从第 35 号事件之后恢复运行 coding_demo"
    assert "[37] demo-user 在 cli 选择批准，留言：power 函数在任务范围内" in done["lines"]
    assert "[41] 第 1 轮候选树 ee3d728，改了 2 个文件：src/calc.py、tests/test_calc.py" in done["lines"]
    assert "[43] 第 1 轮被接纳的 efd436a 已发布到 main（原来是 76969f0）" in done["lines"]
    assert done["lines"][-4:] == [
        "[44] 决定停止：轮次用完", "[45] 运行结束：成功，原因：轮次用完",
        "用量：输入 7541 token，输出 1450 token，缓存读 32896 token，缓存写 0 token，共 41887 token，15.4 秒（预算 5 USD）",
        "状态：已结束（成功，轮次用完）"]
    seqs = [int(line[1:line.index("]")]) for line in done["lines"] if line.startswith("[")]
    assert seqs and min(seqs) > 35
    # 答过的暂停：事件行里照常列出，末尾没有暂停段
    answered = render(loop, events[:34], since_seq=30)
    assert "[31] 暂停（卡住了）：" + events[30]["payload"]["prompt"] in answered["lines"]
    assert not any(line.startswith("暂停（") for line in answered["lines"])


@pytest.mark.fast_contract
def test_progress_reads_run_dir_and_rejects_bad_input(tmp_path):
    run_dir = tmp_path / "copy"
    shutil.copytree(GOLDEN, run_dir)
    assert progress(run_dir) == progress(run_dir) == render(*_golden())
    assert progress(run_dir, 40)["lines"][0] == "[41] 第 1 轮候选树 ee3d728，改了 2 个文件：src/calc.py、tests/test_calc.py"
    assert progress(run_dir, 45)["lines"] == render(*_golden())["lines"][-2:]
    assert progress(tmp_path / "nope")["errors"][0]["code"] == "RUN_DIR_MISSING"
    for bad in (-1, True, "3"):
        out = progress(run_dir, bad)
        assert out["status"] == "invalid" and out["errors"][0]["code"] == "BAD_ARGS"


@pytest.mark.integration
def test_real_run_pauses_at_merge_review_then_resume_finishes(tmp_path, repo, fake_dsh, write_loop, monkeypatch):
    loop, values = coding_loop()
    path = write_loop(loop)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key-for-tests")

    async def go():
        opts = RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="p1", vars=values)
        async with fake_deepseek(monkeypatch):
            first = await run(path, opts)
            paused = progress(first.run_dir)
            assert paused["seq"] == read_events(first.run_dir)[-1]["seq"] == first.pause["seq"]
            second = await resume(first.run_dir, {"action": "approve", "by": "demo-user", "via": "cli",
                                                  "pause_seq": paused["pause"]["seq"]})
        return first, paused, second

    first, paused, second = asyncio.run(go())
    assert first.status == "paused" and first.pause["reason"] == "merge_review"
    assert paused["status"] == "paused" and paused["pause"] == first.pause
    lines = paused["lines"]
    assert lines[0] == "[1] 开始运行 coding_loop" and lines[1] == "[2] 第 1 轮开始，支线 main"
    assert any(line.startswith("[") and "engineer 第 1 次尝试完成：改了 1 个文件（src/feature.py）" in line for line in lines)
    assert any("tests 第 1 次尝试完成：status=pass，0 条 findings" in line for line in lines)
    assert any("review 第 1 次尝试完成：verdict=pass；用量：共 110 token" in line for line in lines)
    assert any(line.endswith("改了 1 个文件：src/feature.py") for line in lines)   # round_candidate
    assert f"暂停（合并审阅，第 {first.pause['seq']} 号，节点 approve）：合并到 main 吗" in lines
    assert lines[-3:] == ["    y 批准（action=approve）", "    n 驳回（action=reject）", "    s 停止运行（action=stop）"]
    # 同一日志两次调用逐字节相同（resume 之后日志变了，所以按暂停时的前缀重算）
    events = read_events(first.run_dir)[:paused["seq"]]
    loop_def = json.loads((first.run_dir / "loop.json").read_text(encoding="utf-8"))
    assert json.dumps(render(loop_def, events), ensure_ascii=False) == json.dumps(paused, ensure_ascii=False)

    assert second.status == "success"
    done = progress(second.run_dir, paused["seq"])
    assert done["status"] == "success" and done["pause"] is None
    assert done["lines"][0] == f"[{paused['seq'] + 1}] 从第 {paused['seq']} 号事件之后恢复运行 coding_loop"
    assert any("在 cli 选择批准" in line for line in done["lines"])
    assert any("已发布到 main" in line for line in done["lines"])
    # 轮次用完按全程接纳判；reason 已带原因名，事件行与状态行都不重复"轮次用完"
    assert done["lines"][-1] == "状态：已结束（成功，轮次用完：1 轮里接纳 1 轮、发布 1 次）"
    assert any(line.endswith("运行结束：成功，原因：轮次用完：1 轮里接纳 1 轮、发布 1 次") for line in done["lines"])


@pytest.mark.fast_contract
def test_g2_follower_equals_strict_read_after_a_middle_rewrite_and_append(tmp_path):
    """[G2-4] 同 inode 的已读中段与追加落在同一轮询间隔。"""
    loop, _ = _golden()
    seed = coding_run(loop)[:3]
    context = {k: seed[2][k] for k in ("run_id", "ts", "round", "branch", "node", "attempt")}
    events = numbered(seed + [E.node_progress(**context, note=f"original {i} " + "x" * 120) for i in range(110)])
    path = tmp_path / "events.jsonl"
    (tmp_path / "loop.json").write_text(json.dumps(loop), encoding="utf-8")
    rows = [E.canonical_json(e) + b"\n" for e in events]
    path.write_bytes(b"".join(rows[:-1]))
    reader = Follower(tmp_path)
    assert reader.poll() == progress(tmp_path)
    assert reader.view()["seq"] == len(rows) - 1
    with path.open("ab") as file:
        file.write(rows[-1])
    assert reader.poll() == progress(tmp_path)

    last = E.canonical_json({**E.node_progress(**context, note="new event"), "seq": len(rows) + 1}) + b"\n"
    middle = len(rows) // 2
    cut = sum(map(len, rows[:middle]))
    assert cut > 4096 and sum(map(len, rows[middle + 1:])) > 4096
    with path.open("r+b") as file:
        file.seek(cut)
        event = events[middle]
        changed = {**event, "because": event["because"].replace("original", "modified")}
        edited = E.canonical_json(changed) + b"\n"
        assert len(edited) == len(rows[middle]) and edited != rows[middle]
        file.write(edited)
        file.seek(0, 2)
        file.write(last)
    fresh = progress(tmp_path)
    assert fresh["seq"] == len(rows) + 1
    assert reader.poll() == fresh


@pytest.mark.fast_contract
@pytest.mark.parametrize("warm", [True, False], ids=["verified-prefix", "first-poll"])
def test_g3_follower_preserves_a_view_under_continuous_locked_appends(tmp_path, monkeypatch, warm):
    """[G3-1] 三次读写交错均正常，等写者停下后追到末尾。稳定的坏完整行仍失败。"""
    loop, _ = _golden()
    seed = coding_run(loop)[:3]
    ctx = {k: seed[2][k] for k in ("run_id", "ts", "round", "branch", "node", "attempt")}
    appended = []

    class AppendingFile:
        def __init__(self, *args, **kwargs):
            self.file = builtins.open(*args, **kwargs)

        def __enter__(self):
            self.file.__enter__()
            return self

        def __exit__(self, *exc):
            return self.file.__exit__(*exc)

        def __getattr__(self, name):
            return getattr(self.file, name)

        def read(self, size):
            data = self.file.read(size)
            if self.file.tell() == len(data) and len(appended) < 3:
                event = E.node_progress(**ctx, note=f"progress {len(appended) + 1}")
                appended.append(writer.append(event))
            return data

    with store.Store.create(tmp_path, loop, ctx["run_id"]) as writer:
        for event in seed:
            writer.append(event)
        follower = Follower(writer.dir)
        if warm:
            previous = follower.poll()
            assert previous["seq"] == 3
        with monkeypatch.context() as patch:
            patch.setattr(store, "open", AppendingFile, raising=False)
            live = follower.poll()
        assert appended == [4, 5, 6]
        assert live["status"] == "running" and "errors" not in live
        assert follower.pending
        if warm:
            assert live == previous and follower.view()["seq"] == 3
        else:
            assert live["seq"] == follower.view()["seq"] == 0
            assert follower.view()["status"] == live["status"]
        run_dir, path = writer.dir, writer.events_path

    latest = follower.poll(since_seq=3)
    assert not follower.pending
    assert latest["status"] == "running" and latest["seq"] == 6
    assert latest == progress(run_dir, since_seq=3)

    with path.open("ab") as file:
        file.write(b'{"invalid":\n')
    damaged = follower.poll()
    assert not follower.pending and follower.view() is None
    assert damaged["status"] == "invalid"
    assert damaged["errors"][0]["code"] == "RUN_DIR_CORRUPT"
    assert damaged == progress(run_dir)

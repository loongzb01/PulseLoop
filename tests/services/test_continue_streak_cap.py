"""continue 连续续接防上下文滚雪球上限测试：达到上限后保留代码改动并自动切干净新会话。"""
import asyncio
import json
from pathlib import Path

from pulseloop.runtime.nodes.agent import FALLBACK_TAIL
from pulseloop.services.run import RunOptions, run

from .test_retry_continue import Fakes, TASK, events, loop


def test_continue_streak_cap_resets_session_on_attempt_4_keeping_code(tmp_path, repo, write_loop, monkeypatch):
    """默认上限 2：第 1 次新会话，第 2、3 次续接原会话，第 4 次自动切干净新会话（保留全部代码改动），第 5 次续接第 4 次。"""
    lp = loop()
    lp["nodes"]["judge"]["retry"]["max"] = 5
    f = Fakes(monkeypatch, [["问题1"], ["问题2"], ["问题3"], ["问题4"], "pass"])
    out = asyncio.run(run(write_loop(lp), RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="cap-default")))
    assert out.status == "success"
    assert [c["session"] for c in f.calls] == [None, "sess-1", "sess-2", None, "sess-4"]
    # 第 4 次切新会话但完全保留前 3 次的代码改动，且收到完整否决记录 + FALLBACK_TAIL
    assert f.calls[3]["files"] == ["hunt_1.txt", "hunt_2.txt", "hunt_3.txt"]
    assert TASK in f.calls[3]["task"] and f.calls[3]["task"].endswith(FALLBACK_TAIL)
    notes = [e["payload"]["note"] for e in events(out, "node_progress", "hunt") if "note" in e["payload"]]
    assert any("已连续续接 2 次" in n and "防上下文膨胀" in n for n in notes), notes


def test_continue_max_streak_env_zero_always_fresh_session_keeping_code(tmp_path, repo, write_loop, monkeypatch):
    """PULSELOOP_CONTINUE_MAX_STREAK=0：每次打回都保留代码改动，但始终开干净新会话。"""
    lp = loop()
    f = Fakes(monkeypatch, [["问题1"], ["问题2"], "pass"])
    out = asyncio.run(
        run(
            write_loop(lp),
            RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="cap-zero", env={"PULSELOOP_CONTINUE_MAX_STREAK": "0"}),
        )
    )
    assert out.status == "success"
    assert [c["session"] for c in f.calls] == [None, None, None]
    assert f.calls[1]["files"] == ["hunt_1.txt"]
    assert f.calls[2]["files"] == ["hunt_1.txt", "hunt_2.txt"]

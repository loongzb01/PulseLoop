"""CLI --wait 的实时 event_lines 与节点空闲心跳。"""
import pytest

from pulseloop.interfaces.cli import _LiveProgress
from pulseloop.services.progress import event_lines

pytestmark = pytest.mark.fast_contract


def _event(kind, *, seq=3, payload=None):
    because = {
        "node_started": "implement 开始第 1 次尝试",
        "node_progress": "implement 已输出 7 行",
        "node_finished": "implement 第 1 次尝试完成",
    }[kind]
    return {"seq": seq, "type": kind, "because": because, "branch": "main", "round": 1,
            "node": "implement", "attempt": 1, "payload": payload or {}}


def test_event_lines_include_started_only_for_live_output():
    started = _event("node_started")
    assert event_lines(started) == []
    assert event_lines(started, include_started=True) == ["[3] implement 开始第 1 次尝试"]


def test_heartbeat_only_after_idle_interval_then_repeats_and_stops(capsys):
    now = [0.0]
    live = _LiveProgress(clock=lambda: now[0])
    live.on_event(_event("node_started"), None)
    assert capsys.readouterr().err == "[3] implement 开始第 1 次尝试\n"

    now[0] = 100
    live.on_event(_event("node_progress", seq=4, payload={"lines": 7}), None)
    now[0] = 399
    live.beat()
    assert capsys.readouterr().err == ""

    now[0] = 400
    live.beat()
    live.beat()
    assert capsys.readouterr().err == "implement 运行中 5 分钟，已输出 7 行\n"
    now[0] = 700
    live.beat()
    assert capsys.readouterr().err == "implement 运行中 10 分钟，已输出 7 行\n"

    live.on_event(_event("node_finished", seq=5, payload={"result": {"kind": "program", "output": {}}}), None)
    now[0] = 1300
    live.beat()
    captured = capsys.readouterr().err
    assert "[5] implement 第 1 次尝试完成\n" in captured
    assert "运行中 15 分钟" not in captured

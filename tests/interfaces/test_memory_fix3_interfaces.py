"""bughunt3 memory 线的 interfaces 回归：M4 TUI 标题与 because/progress 同一句；M5 CLI simulate 的 result 带 reason。"""
import json
from pathlib import Path

import pytest

from pulseloop.kernel import events as E
from pulseloop.kernel.state import fold
from pulseloop.interfaces.tui import render
from pulseloop.services.progress import render as progress_render
from tests.interfaces.test_cli import EXAMPLES, GOLDEN, ok

pytestmark = pytest.mark.fast_contract


@pytest.mark.parametrize("status, reason, words", [
    ("success", "轮次用完：2 轮里接纳 2 轮、发布 0 次", "成功，轮次用完：2 轮里接纳 2 轮、发布 0 次"),
    ("failure", None, "失败，轮次用完"),
])
def test_m4_tui_header_uses_the_shared_finished_sentence(status, reason, words):
    loop = json.loads((GOLDEN / "loop.json").read_text(encoding="utf-8"))
    events = [json.loads(line) for line in (GOLDEN / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    head = [e for e in events if e["type"] != "run_finished"]   # golden 有一轮被接纳，success 终态合法
    fin = E.run_finished(run_id=events[0]["run_id"], ts=events[0]["ts"], round=1, branch="main", status=status,
                         stop_reason="rounds", totals={"usage": {}, "rounds": 1}, reason=reason)
    log = head + [{**fin, "seq": len(head) + 1}]
    header = render.header(loop, fold(log, loop=loop), log)
    assert f"已结束（{words}）" in header and "rounds" not in header and status not in header
    assert progress_render(loop, log)["lines"][-1] == f"状态：已结束（{words}）"   # 与 progress/inspect/--wait 逐字相同
    assert fin["because"] == "运行结束：" + words.replace("，", "，原因：", 1)


def test_m5_cli_simulate_result_has_reason(cli):
    result = ok(cli("simulate", "--loop", EXAMPLES / "loop_coding.json"))["result"]
    assert result["reason"] == "轮次用完：1 轮里接纳 1 轮、发布 1 次"

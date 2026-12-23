"""bughunt3 memory 线 M4/M6：终态一句由 kernel.events.finished_cause/finished_words 统一给，because、progress、TUI 共用。"""
import pytest

from pulseloop.kernel import events as E

pytestmark = pytest.mark.fast_contract
SIM = "模拟只走到第 2 轮（max_rounds=4），之后没有模拟"


@pytest.mark.parametrize("stop_reason, reason, cause", [
    ("rounds", None, "轮次用完"),
    ("rounds", "轮次用完：2 轮里接纳 2 轮、发布 0 次", "轮次用完：2 轮里接纳 2 轮、发布 0 次"),
    ("rounds", "轮次用完", "轮次用完"),                                       # reason 就是原因名（p4b because_cases[4]）
    ("rounds", f"轮次用完：2 轮里接纳 2 轮；{SIM}", f"轮次用完：2 轮里接纳 2 轮；{SIM}"),
    ("rounds", f"{SIM}；轮次用完：2 轮里接纳 2 轮", f"{SIM}；轮次用完：2 轮里接纳 2 轮"),   # M6：任一段带原因名都不重复
    ("unrecoverable", "目标分支 nosuch 不存在", "不可恢复的错误；目标分支 nosuch 不存在"),
    ("budget", "轮次用完：1 轮里接纳 1 轮", "预算用完；轮次用完：1 轮里接纳 1 轮"),   # 原因名不同照实两段都写
])
def test_m6_cause_names_the_stop_reason_once(stop_reason, reason, cause):
    assert E.finished_cause(stop_reason, reason) == cause


def test_m4_finished_words_and_because_share_the_cause():
    assert E.finished_words("success", "rounds", "轮次用完：2 轮里接纳 2 轮、发布 0 次") == "成功，轮次用完：2 轮里接纳 2 轮、发布 0 次"
    assert E.finished_words("failure", "rounds", None) == "失败，轮次用完"
    ev = E.run_finished(run_id="r", ts="2026-11-01T00:00:00Z", round=2, branch="main", status="success",
                        stop_reason="rounds", totals={"usage": {}, "rounds": 2}, reason=f"{SIM}；轮次用完：2 轮里接纳 2 轮")
    assert ev["because"] == f"运行结束：成功，原因：{SIM}；轮次用完：2 轮里接纳 2 轮"
    assert ev["because"].count("轮次用完") == 1

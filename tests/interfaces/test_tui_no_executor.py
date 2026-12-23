"""调度器选不出执行者时的暂停（reason 复用 budget_exceeded）在 TUI 上不叫"预算用完"。"""
from types import SimpleNamespace

from pulseloop.interfaces.tui import render
from pulseloop.kernel import events as E
from pulseloop.services import executor_run

NO_EXECUTOR = executor_run.EXECUTOR_OPTIONS
ROUND = [{"key": "c", "label": "继续", "action": "continue"}, {"key": "s", "label": "停止运行", "action": "stop"}]


def _state(reason, options, prompt):
    return SimpleNamespace(pause={"seq": 9, "reason": reason, "prompt": prompt, "options": options, "node": None,
                                  "frontier": None, "answer": None})


def test_tui_and_kernel_agree_on_the_marker():
    assert render.NO_EXECUTOR_OPTION == E.NO_EXECUTOR_OPTION_LABEL


def test_no_executor_pause_card_shows_prompt_not_budget_hint():
    card = render.pause_card(_state("budget_exceeded", NO_EXECUTOR, "implement 没有可用的执行者：…最早 2026-10-18 12:50 UTC 恢复"))
    assert card["title"] == "没有可用的执行者" and "预算" not in card["title"] + card["hint"]
    assert "12:50 UTC" in "\n".join(render.card_lines(card, live=True))


def test_real_budget_pause_card_is_unchanged():
    card = render.pause_card(_state("budget_exceeded", ROUND, "预算用完"))
    assert card["title"] == "预算用完" and card["hint"] == "继续会超预算"


def test_simulated_path_pause_title():
    assert render.pause_title({"reason": "budget_exceeded", "no_executor": True}) == "没有可用的执行者"
    assert render.pause_title({"reason": "budget_exceeded"}) == "预算用完"


def test_pause_card_prefers_the_structured_field_over_option_labels():
    """B2（2026-10-19）：新日志的 paused payload 带 no_executor 字段，优先读字段；旧日志没有字段，退回选项写法。"""
    state = _state("budget_exceeded", ROUND, "implement 没有可用的执行者：…")
    state.pause["no_executor"] = True                      # 字段在，选项里没有固定写法也认得
    assert render.pause_card(state)["title"] == "没有可用的执行者"
    card = render.pause_card(_state("budget_exceeded", NO_EXECUTOR, "…"))   # 旧日志退回选项写法
    assert card["title"] == "没有可用的执行者"

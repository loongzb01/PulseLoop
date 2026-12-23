"""第六轮 K 线（kernel-rules6）在 services 的直接回归：执行者全部不可用时的暂停提示（B-12，裁定 5）。"""
from datetime import datetime, timedelta, timezone

import pytest

from pulseloop.kernel import executors as X
from pulseloop.services import executor_run as XR

pytestmark = pytest.mark.fast_contract

CC = {"backend": "commandcode", "model": "deepseek/x"}
NEED = {"read_only": False, "effort": None}
CONFIG = {"schema": "pulseloop.executors/1",
          "subscriptions": {"cc": {"backend": "commandcode", "models": ["deepseek/*"], "cooldown": "1h",
                                   "probe": {"every": "30m", "threshold_pct": 95}}}}
NOON = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)


def _snapshot(resets_at):
    w = {"window": "5h", "used_pct": 97, **({"resets_at": X.iso(resets_at)} if resets_at else {})}
    return {"schema": "pulseloop.ledger/1", "kind": "snapshot", "at": X.iso_exact(NOON), "subscription": "cc",
            "source": "usage_probe", "windows": [w]}


def test_b12_pause_prompt_gives_reselect_time_and_window_reset_separately():
    """B-12：提示把 12:30:01 向上显示成 12:31，另写"额度窗口 16:00 重置"。"""
    sel = X.select([CC], CONFIG, X.fold([_snapshot(NOON.replace(hour=16))]), NOON + timedelta(minutes=10), NEED)
    assert sel["earliest_recovery"] == "2026-10-19T12:30:01Z"
    prompt = XR.none_prompt("implement", sel)
    assert "最早 2026-10-19 12:31 UTC 恢复，到时继续运行即可（会重新选择）；额度窗口 2026-10-19 16:00 UTC 重置" in prompt
    assert prompt.index("12:31") < prompt.index("16:00")


def test_b12_pause_prompt_without_snapshot_reset_omits_reset_time():
    """B-12：快照没报重置时刻时，提示仅给向上取整的恢复时间。"""
    sel = X.select([CC], CONFIG, X.fold([_snapshot(None)]), NOON + timedelta(minutes=10), NEED)
    assert sel["earliest_recovery"] == "2026-10-19T12:30:01Z"
    prompt = XR.none_prompt("implement", sel)
    assert prompt.endswith("最早 2026-10-19 12:31 UTC 恢复，到时继续运行即可（会重新选择）") and "重置" not in prompt


def test_a13_restart_from_labels_match_the_current_closed_set():
    """A-13：explain 的 RESTART_FROM_LABEL 不再含已删的 human，键集合 = loop.schema restart.from 的字符串闭集。"""
    from pulseloop.kernel import types
    from pulseloop.services import explain
    one_of = types.SCHEMAS["loop"]["$defs"]["iteration"]["properties"]["restart"]["properties"]["from"]["oneOf"]
    strings = next(o["enum"] for o in one_of if o.get("type") == "string")
    assert set(explain.RESTART_FROM_LABEL) == set(strings) == {"best", "seed"}

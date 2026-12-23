"""第六轮后续小线 T（smallfix6）服务部分：T7 模拟的重入判定只用列表第 1 项时在 problems 里说出来。"""
import asyncio

import pytest

from pulseloop.services.simulate import simulate
from tests.services.test_ops_fix6_simulate import REENTRY

pytestmark = pytest.mark.fast_contract

PASS, FAIL = {"status": "pass", "findings": []}, {"status": "fail", "findings": []}
NOTE = "重入判定只用第 1 项，未验证列表后续项"


def _sim(outputs):
    return asyncio.run(simulate(REENTRY, rounds=None, outputs=outputs))


@pytest.mark.parametrize("items,status", [([PASS, FAIL], "success"), ([FAIL, PASS], "failure"), ([PASS, PASS, FAIL], "success")])
def test_t7_reentry_list_with_more_than_one_item_says_only_the_first_is_used(items, status):
    """多于一项：problems 加一句"未验证"（与没给输出的提示同一类），结论、状态与路径与只给第 1 项时相同。"""
    many, first = _sim({"check": items}), _sim({"check": items[:1]})
    notes = [p for p in many.data["problems"] if NOTE in p["message"]]
    assert len(notes) == 1 and notes[0]["node"] == "check" and notes[0]["unverified"] is True
    assert f"给了 {len(items)} 项" in notes[0]["message"]
    assert many.status == first.status == status and many.stop_reason == first.stop_reason
    assert many.data["path"] == first.data["path"]
    assert [p for p in many.data["problems"] if NOTE not in p["message"]] == first.data["problems"]


@pytest.mark.parametrize("outputs", [{"check": [PASS]}, {"check": PASS}, {"check": [FAIL]}, None], ids=["one", "plain", "one-fail", "none"])
def test_t7_single_item_plain_and_missing_outputs_unchanged(outputs):
    """只有一项的列表、非列表、没给输出：没有这句提示（修前修后输出相同，见 fix-verify 的 t7 对照）。"""
    out = _sim(outputs)
    assert not any(NOTE in p["message"] for p in out.data["problems"])
    if outputs is None:
        assert [p["unverified"] for p in out.data["problems"]] == [True]
    else:
        assert out.data["problems"] == []

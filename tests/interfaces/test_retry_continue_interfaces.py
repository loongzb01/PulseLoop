"""retry-continue（2026-11-26）interfaces 侧：A1-4 设计确认表；A1-5 CLI retry --mode redo|continue 与 commands.yaml。"""
import json

import pytest

from pulseloop.interfaces.creator import render_spec
from tests.authoring.test_compile import spec, step

pytestmark = pytest.mark.integration


def design(mode=None):
    on_fail = {"means": "审阅不通过", "back_to": "write", "max": 2, "exhausted": "failure"}
    if mode is not None:
        on_fail["mode"] = mode
    return spec(step("write"), {"id": "review", "kind": "judge", "does": "审阅", "on_fail": on_fail})


def row(lines, nid):
    return next(x for x in lines if x.startswith(f"| {nid} |"))


def test_a1_4_confirmation_table_says_continue_and_redo_unchanged():
    """A1-4：设计确认表的"失败与回退"列：continue 写明"在原会话里接着改，不撤回改动"；redo 与不写 mode 与改前逐字相同。"""
    plain, redo, cont = (render_spec(design(m), {}) for m in (None, "redo", "continue"))
    assert plain == redo
    assert "| 审阅不通过 → write |" in row(plain, "review")
    assert "| 审阅不通过 → write；在原会话里接着改，不撤回改动 |" in row(cont, "review")
    assumed = render_spec(design({"value": "continue", "assumed": True}), {})
    assert "在原会话里接着改，不撤回改动" in row(assumed, "review")


@pytest.fixture
def built(cli, tmp_path):
    path = tmp_path / "loop.json"
    assert cli("init", "demo", "--loop", path).json["ok"]
    for args in (("add", "agent", "write", "--task", "改"), ("add", "judge", "review", "--prompt", "审"),
                 ("add", "program", "fmt", "--argv", '["true"]', "--timeout-seconds", "5"), ("then", "write", "review"),
                 ("then", "fmt", "write")):
        assert cli(*args, "--loop", path).json["ok"], args
    return path


def test_a1_5_cli_retry_mode(cli, built):
    """A1-5：retry --mode continue 写 retry.mode；--mode redo 不落字段；取值错是 BAD_VALUE；回到非 agent 回滚并报 CONTINUE_NOT_AGENT。"""
    out = cli("retry", "review", "--from", "write", "--max", "2", "--mode", "continue", "--loop", built).json
    assert out["ok"] and out["result"] == {"retry": "review"}
    assert json.loads(built.read_text())["nodes"]["review"]["retry"] == {"from": "write", "max": 2, "mode": "continue"}
    assert cli("retry", "review", "--from", "write", "--max", "2", "--mode", "redo", "--loop", built).json["ok"]
    assert json.loads(built.read_text())["nodes"]["review"]["retry"] == {"from": "write", "max": 2}
    bad = cli("retry", "review", "--from", "write", "--max", "2", "--mode", "again", "--loop", built).json
    assert not bad["ok"] and bad["errors"][0]["code"] == "BAD_VALUE" and "redo 或 continue" in bad["errors"][0]["message"]
    wrong = cli("retry", "review", "--from", "fmt", "--max", "2", "--mode", "continue", "--loop", built).json
    assert not wrong["ok"] and [e["code"] for e in wrong["errors"]] == ["CONTINUE_NOT_AGENT"]
    assert json.loads(built.read_text())["nodes"]["review"]["retry"] == {"from": "write", "max": 2}   # 已回滚

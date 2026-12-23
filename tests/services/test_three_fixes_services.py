"""三个小项的 services 侧（2026-10-20，bughunt 首跑报告 #17 与 explain 补漏）：
explain 的 check 句写出实际跑的命令或程序文件名；executors status 对没声明上限、但有探测快照的额度源
不再写"没有声明窗口上限"，改写探测到的各窗口百分比。"""
import asyncio

import pytest

from pulseloop.services import executors as S
from pulseloop.services.explain import explain
from tests.services.services_helpers import EXAMPLES
from tests.services.test_usage_probe_services import env, run, seed, snap_entry  # noqa: F401

pytestmark = pytest.mark.fast_contract


def _check_line(args):
    loop = {"schema": "pulseloop.loop/2", "name": "c",
            "nodes": {"chk": {"kind": "check", "params": {"provider": args.pop("provider"), "args": args}}}, "edges": []}
    out = asyncio.run(explain(loop))
    assert out.status == "success", out.errors
    [line] = [l for l in out.data["lines"] if "chk：" in l]
    return line


@pytest.mark.parametrize("args,expected", [
    ({"provider": "tests", "command": "pytest -q tests/unit"}, "用 tests 检查（命令：pytest -q tests/unit）"),
    ({"provider": "tests", "argv": ["python3", "-m", "pytest", "-k", "a b"]}, "用 tests 检查（命令：python3 -m pytest -k \"a b\"）"),   # M12：给人读的双引号，不是 shell 转义
    ({"provider": "script", "node_file": "programs/expect_fail.node.yaml"}, "用 script 检查（程序：expect_fail.node.yaml）"),
    ({"provider": "script", "argv": ["./check.sh", "--strict"]}, "用 script 检查（命令：./check.sh --strict）"),
])
def test_check_line_shows_what_actually_runs(args, expected):
    line = _check_line(dict(args))
    assert expected in line, line


def test_check_without_command_or_program_stays_short():
    line = _check_line({"provider": "aig"})
    assert "用 aig 检查" in line and "（命令：" not in line and "（程序：" not in line


def test_coding_example_check_line_carries_its_command():
    text = "\n".join(asyncio.run(explain(EXAMPLES / "loop_coding.json")).data["lines"])
    assert "2. tests：检查，用 tests 检查（命令：pytest -q）；判 status=fail 时回到 engineer 重做" in text


def _line(out, sid):
    return next(l for l in out.data["lines"] if l.startswith(sid + "（"))


def test_status_without_declared_limits_reports_the_probe_instead(env):  # noqa: F811
    seed(env, snap_entry(10, [{"window": "5h", "used_pct": 12.0}, {"window": "7d", "used_pct": 40.5}]))
    line = _line(run(S.status(**env)), "cc")
    assert "无声明上限，按探测：5h 窗口 12%、7d 窗口 40.5%" in line
    assert "没有声明窗口上限" not in line


def test_status_without_limits_or_probe_still_says_none_declared(env):  # noqa: F811
    out = run(S.status(**env))
    assert "没有声明窗口上限" in _line(out, "cc") and "按探测" not in _line(out, "cc")
    seed(env, snap_entry(10, [], sub="oc"))   # 快照里没有窗口：没有可报的百分比
    assert "没有声明窗口上限" in _line(run(S.status(**env)), "oc")

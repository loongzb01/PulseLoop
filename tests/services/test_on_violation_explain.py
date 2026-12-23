"""explain 的边界那句按 on_violation 取值说；不写等于 ask。judge 自 2026-11-01（M7）不在契约里，explain 不再有它的句子。"""
import pytest

from pulseloop.services.explain import boundary_lines

pytestmark = pytest.mark.fast_contract

BASE = {"write_paths": ["src/"], "network": False}


@pytest.mark.parametrize("value,line", [
    (None, "越界时暂停等人裁决"),
    ("ask", "越界时暂停等人裁决"),
    ("revert", "越界的文件直接回滚、继续跑"),
])
def test_boundary_line_follows_on_violation(value, line):
    b = dict(BASE, **({"on_violation": value} if value else {}))
    lines = boundary_lines(b)
    assert line in lines
    others = {"越界时暂停等人裁决", "越界的文件直接回滚、继续跑", "越界交模型裁决"} - {line}
    assert not others & set(lines)

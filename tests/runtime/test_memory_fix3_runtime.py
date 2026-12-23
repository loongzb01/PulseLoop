"""bughunt3 memory 线 M9：agent 把 services 给的重试 note 原样接在任务后，runtime 不再自己说"上一次没通过，原因："。"""
import asyncio
from dataclasses import replace

import pytest

from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.nodes.base import run

pytestmark = pytest.mark.integration
NOTE = ("人工留言：先保留接口\nimplement 在本运行里已被否决 2 次，理由按时间：\n"
        "第 1 轮第 1 次尝试，ci 判 fail：缺少负指数测试\n第 1 轮第 2 次尝试，review 判 block：改了 add 的行为")


def test_m9_retry_note_is_appended_verbatim(context, monkeypatch):
    seen = []
    class Backend:
        async def run(self, task, *args, **kwargs):
            seen.append(task)
            return BackendResult("s", "已修正", {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Backend())
    asyncio.run(run(replace(context("agent", {"task": "实现 power"}), retry_note=NOTE)))
    assert seen == ["实现 power\n" + NOTE + "\n最近一次的改动已撤回，工作区是它开始前的样子，请避开这些问题重新做"]
    assert "上一次" not in seen[0] and "那次" not in seen[0]

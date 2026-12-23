"""retry-continue（2026-11-26）runtime 侧：agent 按 services 给的重试上下文拼任务、选会话。
A2-3 续接只发接着改消息并续 retry_session；A2-4 回退是新会话 + 全文 + "此前的改动都还在"；A2-5 接着改的第 2 次起不再续上游；
A2-6 redo 句式不变；A2-9 prompt_digest 等于实际发出的任务文本的摘要。"""
import asyncio
from dataclasses import replace

import pytest

from pulseloop.kernel.events import digest
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.nodes import agent
from pulseloop.runtime.nodes.base import run

pytestmark = pytest.mark.integration
NOTE = "hunt 在本运行里已被否决 1 次，理由按时间：\n第 1 轮第 1 次尝试，judge 判 block：\n> 缺测试"
MESSAGE = "judge 判 block，意见如下：\n> 缺测试"


@pytest.fixture
def backend(monkeypatch):
    seen = []

    class Backend:
        async def run(self, task, cwd, *args, session_id=None, **kwargs):
            seen.append((task, session_id))
            return BackendResult("sess-new", "改好了", {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.agent.plugin", lambda *args: Backend())
    return seen


def test_a2_3_resume_sends_only_continue_message(context, backend):
    """A2-3：有 retry_session 时续它，任务只有接着改消息加尾句，没有 params.task。"""
    result, _ = asyncio.run(run(replace(context("agent", {"task": "原任务"}), retry_note=MESSAGE,
                                        retry_mode="continue", retry_session="sess-1")))
    assert backend == [(MESSAGE + "\n" + agent.CONTINUE_TAIL, "sess-1")]
    assert "原任务" not in backend[0][0]
    assert agent.CONTINUE_TAIL == "你之前的改动都还在工作区里，在此基础上修改，不要从头重做"
    assert result["call"]["prompt_digest"] == digest(backend[0][0])   # A2-9


def test_a2_4_fallback_is_new_session_full_text(context, backend):
    """A2-4：接着改的回退：新会话，params.task + 完整 note + "此前的改动都还在工作区里…"。"""
    result, _ = asyncio.run(run(replace(context("agent", {"task": "原任务"}), retry_note=NOTE, retry_mode="continue")))
    assert backend == [("原任务\n" + NOTE + "\n此前的改动都还在工作区里，请在此基础上修改", None)]
    assert result["call"]["prompt_digest"] == digest(backend[0][0])


def test_a2_5_session_from_not_used_from_second_continue_attempt(context, backend):
    """A2-5：步骤配了 session_from：接着改续接时续的是被否那次的会话；回退时是新会话，都不再续上游，
    上游缺 session_id 也不报 BAD_SESSION。第 1 次（无重试上下文）照旧续上游。"""
    base = context("agent", {"task": "t", "session_from": "up"}, inputs={"up": {"session_id": "sess-up"}})
    asyncio.run(run(replace(base, retry_note=MESSAGE, retry_mode="continue", retry_session="sess-1")))
    asyncio.run(run(replace(base, retry_note=NOTE, retry_mode="continue", inputs={"up": {}})))
    asyncio.run(run(base))
    assert [s for _, s in backend] == ["sess-1", None, "sess-up"]


def test_a2_6_redo_wording_unchanged(context, backend):
    """A2-6：redo（默认）照旧：原任务 + note + "最近一次的改动已撤回…"，session_from 照旧续上游。"""
    base = context("agent", {"task": "t", "session_from": "up"}, inputs={"up": {"session_id": "sess-up"}})
    asyncio.run(run(replace(base, retry_note=NOTE)))
    assert backend == [("t\n" + NOTE + "\n最近一次的改动已撤回，工作区是它开始前的样子，请避开这些问题重新做", "sess-up")]

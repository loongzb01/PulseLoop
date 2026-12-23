"""第六轮后续小线 T（smallfix6）T6：给 L 线两处补上能起区分作用的回归（只加测试，不改 runtime 源码）。
① 握手前事件：run_start 之前出现 model_request_start 或执行类工具事件，即使之后 run_start 与 success 的 result
   都来了，结果也是 backend_error（去掉 commandcode.py 里 `elif not handshake and kind in HANDSHAKE_FIRST` 分支会变红）；
② 最后一个持有者才恢复：同模型两个重叠调用，先结束的那个退出、另一个还活着时，配置里仍是种入的强度、持有者记录里
   还有活着的那个；最后一个结束后才恢复原值（把恢复改成"不管还有没有别的持有者都恢复"会变红）。"""
import asyncio
import json

import pytest

from tests.runtime.test_runtime_fix6 import CC_MODEL, CC_REQUEST, CC_RESULT, CC_START, CC_STARTS, cc_capture, cc_home_with
from pulseloop.runtime.backends import commandcode
from pulseloop.runtime.support import RuntimeFailure

pytestmark = pytest.mark.fast_contract


@pytest.mark.parametrize("early", [
    {"type": "event", "event": {"type": "model_request_start", "model": CC_MODEL}},
    {"type": "event", "event": {"type": "tool_running", "toolCallId": "t1", "toolName": "read_file"}},
], ids=["model_request_start", "tool_running"])
def test_t6_event_before_handshake_fails_even_if_run_start_and_result_follow(monkeypatch, tmp_path, early):
    """T6①：ready 文件写了、run_start 与 success 结果也都来了，只是握手前先出现了请求模型或执行工具的事件。"""
    work = cc_capture(monkeypatch, tmp_path, [early, CC_START, CC_REQUEST, CC_RESULT])
    with pytest.raises(RuntimeFailure) as caught:
        asyncio.run(commandcode.CommandCodeBackend().run("write", work, {}, model=CC_MODEL))
    assert caught.value.error["kind"] == "backend_error"
    assert "握手确认前出现" in caught.value.error["message"]


def test_t6_same_stream_without_the_early_event_is_accepted(monkeypatch, tmp_path):
    """T6① 对照：去掉握手前那一条，同一条流照常成功。"""
    work = cc_capture(monkeypatch, tmp_path, [CC_START, CC_REQUEST, CC_RESULT])
    assert asyncio.run(commandcode.CommandCodeBackend().run("write", work, {}, model=CC_MODEL)).summary == "ok"


def _holders(home):
    return json.loads(commandcode._holders_path(home).read_text())


@pytest.mark.parametrize("start", sorted(CC_STARTS))
@pytest.mark.parametrize("first", ["A", "B"])
def test_t6_only_the_last_holder_restores(tmp_path, start, first):
    """T6②：A、B 同模型重叠；先结束的那个退出后另一个还活着——配置仍是种入的强度（B 最后种的 max），
    持有者记录里只剩活着的那个；它也结束后才恢复成起点（逐字相同），记录清空。"""
    home, config, text = cc_home_with(tmp_path, CC_STARTS[start])
    a = commandcode._seed_config(home, "model-a", "high")
    b = commandcode._seed_config(home, "model-a", "max")
    tokens = {"A": a, "B": b}
    second = "B" if first == "A" else "A"
    commandcode._restore_effort(home, "model-a", *tokens[first])
    assert json.loads(config.read_text())["reasoningEffort"]["model-a"] == "max"
    assert [h["nonce"] for h in _holders(home)["model-a"]["holders"]] == [tokens[second][0]]
    commandcode._restore_effort(home, "model-a", *tokens[second])
    assert config.read_text() == text
    assert "model-a" not in _holders(home)

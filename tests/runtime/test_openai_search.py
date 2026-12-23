"""openai provider 的联网搜索与推理强度（2026-11-20）：MockTransport 假服务端，不请求真实接口。"""
import asyncio
import json

import httpx
import pytest

from pulseloop.kernel.events import digest
from pulseloop.runtime.models.openai import OpenAIModel
from pulseloop.runtime.support import RuntimeFailure
from tests.runtime.test_nodes import checked
from tests.runtime.test_openai import KEY, SCHEMA, mock, reply


def searched(text='{"ok":true}', search_status="completed", **extra):
    """一次带搜索的返回：搜索、打开网页、页内查找各一项，回答带重复的引用。"""
    data = reply(text, **extra)
    data["output"] = [
        {"type": "reasoning", "id": "rs_1", "summary": []},
        {"type": "web_search_call", "id": "ws_1", "status": "completed",
         "action": {"type": "search", "query": "q1", "queries": ["q1", "q2"],
                    "sources": [{"type": "url", "url": "https://a.example/1"}, {"type": "url", "url": "https://b.example/2"}, "junk"]}},
        {"type": "web_search_call", "id": "ws_2", "status": search_status,
         "action": {"type": "open_page", "url": "https://a.example/1"}},
        {"type": "web_search_call", "id": "ws_3", "status": "completed",
         "action": {"type": "find_in_page", "url": "https://a.example/1", "pattern": "发布日期"}},
        {"type": "message", "role": "assistant", "status": "completed",
         "content": [{"type": "output_text", "text": text, "annotations": [
             {"type": "url_citation", "url": "https://a.example/1", "title": "A", "start_index": 0, "end_index": 3},
             {"type": "url_citation", "url": "https://a.example/1", "title": "A again"},
             {"type": "url_citation", "url": "https://c.example/3"},
             {"type": "file_citation", "file_id": "f"}]}]}]
    data["tool_usage"] = {"web_search": {"num_requests": 2}, "image_gen": {"total_tokens": 0}}
    return data


def run(**kwargs):
    return asyncio.run(OpenAIModel().complete("测试", env={"OPENAI_API_KEY": KEY}, output_schema=SCHEMA, **kwargs))


def body(request):
    return json.loads(request.content)


def test_without_options_request_body_is_unchanged(monkeypatch):
    """不写 effort/web_search：请求体与加这两样之前逐字节相同（键、顺序、值）。"""
    seen = mock(monkeypatch, lambda request: httpx.Response(200, json=reply()))
    run()
    instructions = "\n请只返回合法的 JSON 对象。\nJSON Schema：" + json.dumps(SCHEMA, ensure_ascii=False)
    before = {"model": "gpt-6.2-astra",
              "input": [{"role": "developer", "content": instructions}, {"role": "user", "content": "测试"}],
              "text": {"format": {"type": "json_object"}}, "store": False, "stream": False}
    assert seen[0].content == httpx.Request("POST", "https://x", json=before).content   # 同一 httpx 编码


def test_web_search_request_shape(monkeypatch):
    seen = mock(monkeypatch, lambda request: httpx.Response(200, json=searched()))
    run(web_search={"max_calls": 3}, effort="high")
    sent = body(seen[0])
    assert sent["tools"] == [{"type": "web_search"}]          # 只有服务商托管的搜索，没有函数或本机工具
    assert sent["include"] == ["web_search_call.action.sources"]
    assert sent["max_tool_calls"] == 3
    assert sent["reasoning"] == {"effort": "high"}
    assert sent["store"] is False and "temperature" not in sent
    # 实测 json_object 与网页搜索不能同用：改用 json_schema（非严格），节点 schema 原样给接口
    assert sent["text"] == {"format": {"type": "json_schema", "name": "output", "strict": False, "schema": SCHEMA}}
    assert "JSON" in sent["input"][0]["content"] and sent["input"][1] == {"role": "user", "content": "测试"}


def test_web_search_without_cap_and_schema_root_forced_to_object(monkeypatch):
    seen = mock(monkeypatch, lambda request: httpx.Response(200, json=searched()))
    asyncio.run(OpenAIModel().complete("测试", env={"OPENAI_API_KEY": KEY}, output_schema={"required": ["ok"]}, web_search={}))
    sent = body(seen[0])
    assert "max_tool_calls" not in sent and "reasoning" not in sent
    assert sent["text"]["format"]["schema"] == {"required": ["ok"], "type": "object"}


@pytest.mark.parametrize("level", ["low", "medium", "high", "max"])
def test_effort_sent_as_is(monkeypatch, level):
    seen = mock(monkeypatch, lambda request: httpx.Response(200, json=reply()))
    run(effort=level)
    sent = body(seen[0])
    assert sent["reasoning"] == {"effort": level} and sent["text"] == {"format": {"type": "json_object"}} and "tools" not in sent


@pytest.mark.parametrize("kwargs, words", [
    ({"effort": "xhigh"}, "effort"), ({"effort": "none"}, "effort"),
    ({"web_search": {"max_calls": 0}}, "max_calls"), ({"web_search": {"max_calls": True}}, "max_calls"),
    ({"web_search": {"max_calls": 101}}, "max_calls"), ({"web_search": {"limit": 3}}, "只认 max_calls"),
    ({"web_search": True}, "须为对象"),
])
def test_bad_options_rejected_before_http(monkeypatch, kwargs, words):
    seen = mock(monkeypatch, lambda request: httpx.Response(200, json=reply()))
    with pytest.raises(RuntimeFailure) as caught:
        run(**kwargs)
    assert caught.value.error["kind"] == "provider_error" and words in caught.value.error["message"]
    assert seen == []


def test_trace_records_queries_urls_citations_and_counts(monkeypatch):
    mock(monkeypatch, lambda request: httpx.Response(200, json=searched()))
    result = run(web_search={"max_calls": 5})
    assert json.loads(result.content) == {"ok": True}          # 回答取 message 项，web_search_call 项跳过
    assert result.call == {"web_search": {
        "max_calls": 5, "calls": 3, "requests": 2,
        "actions": [{"type": "search", "status": "completed", "queries": ["q1", "q2"],
                     "sources": ["https://a.example/1", "https://b.example/2"]},
                    {"type": "open_page", "status": "completed", "url": "https://a.example/1"},
                    {"type": "find_in_page", "status": "completed", "url": "https://a.example/1", "pattern": "发布日期"}],
        "cited": [{"url": "https://a.example/1", "title": "A"}, {"url": "https://c.example/3"}]}}
    assert result.usage["input_tokens"] == 93


def test_single_query_and_odd_items_are_tolerated(monkeypatch):
    data = reply()
    data["output"] = [{"type": "web_search_call", "status": "completed", "action": {"type": "search", "query": "only"}},
                      {"type": "web_search_call", "action": "x"}, "junk", *reply()["output"]]
    mock(monkeypatch, lambda request: httpx.Response(200, json=data))
    trace = run(web_search={}).call["web_search"]
    assert trace == {"calls": 2, "cited": [], "actions": [{"type": "search", "status": "completed", "queries": ["only"]},
                                                         {"type": "unknown"}]}


def test_no_search_means_no_trace(monkeypatch):
    mock(monkeypatch, lambda request: httpx.Response(200, json=searched()))
    assert run().call == {}


def test_failed_search_call_fails_loudly_and_keeps_trace(monkeypatch):
    """搜索工具报错不降级：整次调用失败（provider_error），搜索痕迹随失败一起交给节点。"""
    mock(monkeypatch, lambda request: httpx.Response(200, json=searched(search_status="failed")))
    with pytest.raises(RuntimeFailure) as caught:
        run(web_search={})
    assert caught.value.error["kind"] == "provider_error" and "web_search 调用失败" in caught.value.error["message"]
    assert caught.value.call["web_search"]["actions"][1]["status"] == "failed"


def test_unsupported_tool_error_names_param(monkeypatch):
    """型号不支持、账号没开通：接口的 4xx 照旧是 provider_error，消息带错误类型与 param（不带 error.message）。"""
    body_ = {"error": {"message": "Web Search cannot be used with JSON mode.", "type": "invalid_request_error",
                       "param": "response_format", "code": None}}
    mock(monkeypatch, lambda request: httpx.Response(400, json=body_))
    with pytest.raises(RuntimeFailure) as caught:
        run(web_search={})
    message = caught.value.error["message"]
    assert caught.value.error["kind"] == "provider_error"
    assert "HTTP 400" in message and "invalid_request_error" in message and "param=response_format" in message
    assert "JSON mode" not in message


def test_incomplete_with_search_keeps_trace(monkeypatch):
    mock(monkeypatch, lambda request: httpx.Response(200, json=searched(status="incomplete", incomplete_details={"reason": "max_output_tokens"})))
    with pytest.raises(RuntimeFailure) as caught:
        run(web_search={"max_calls": 1})
    assert caught.value.error["kind"] == "invalid_output" and caught.value.call["web_search"]["calls"] == 3


SEARCH_SCHEMA = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


def node_ctx(context, prompt="问题", timeout=1800, **params):
    ctx = context("model", {"provider": "openai", "model": "gpt-6.2-astra", "prompt": prompt,
                            "output_schema": SEARCH_SCHEMA, "env": ["OPENAI_API_KEY"], **params}, timeout_seconds=timeout)
    ctx.env = {"OPENAI_API_KEY": KEY}
    return ctx


def test_node_records_effort_trace_and_keeps_prompt_digest(context, monkeypatch):
    """节点：call.effort 记实际发送的强度；call.web_search 进结果并过契约；prompt_digest 只对发出去的提示词算；
    十分钟以上的期限进 httpx；搜索词里回显的密钥被脱敏。"""
    timeouts = []
    def handle(request):
        timeouts.append(request.extensions["timeout"])
        data = searched()
        data["output"][1]["action"]["queries"] = [f"q {KEY}"]
        return httpx.Response(200, json=data)
    seen = mock(monkeypatch, handle)
    result, _ = checked(node_ctx(context, effort="max", web_search={"max_calls": 4}))
    assert result["status"] == "ok" and result["output"] == {"ok": True}
    call = result["call"]
    assert call["effort"] == "max" and call["provider"] == "openai"
    assert call["prompt_digest"] == digest("问题")
    trace = call["web_search"]
    assert trace["max_calls"] == 4 and trace["calls"] == 3 and trace["requests"] == 2
    assert trace["cited"][0]["url"] == "https://a.example/1"
    assert KEY not in json.dumps(result, ensure_ascii=False)
    assert all(v == 1800 for v in timeouts[0].values())
    assert body(seen[0])["max_tool_calls"] == 4


def test_node_prompt_digest_same_with_and_without_search(context, monkeypatch):
    mock(monkeypatch, lambda request: httpx.Response(200, json=searched()))
    with_search, _ = checked(node_ctx(context, web_search={}))
    without, _ = checked(node_ctx(context))
    assert with_search["call"]["prompt_digest"] == without["call"]["prompt_digest"] == digest("问题")
    assert "web_search" not in without["call"]


def test_node_without_effort_records_default_and_sends_none(context, monkeypatch):
    seen = mock(monkeypatch, lambda request: httpx.Response(200, json=reply()))
    result, _ = checked(node_ctx(context))
    assert result["call"]["effort"] == "default" and "reasoning" not in body(seen[0])


def test_node_failed_search_is_failure_with_trace(context, monkeypatch):
    mock(monkeypatch, lambda request: httpx.Response(200, json=searched(search_status="failed")))
    result, _ = checked(node_ctx(context, web_search={}))
    assert result["status"] == "failed" and result["error"]["kind"] == "provider_error"
    assert result["call"]["web_search"]["actions"][1]["status"] == "failed"


def test_node_output_breaking_schema_is_failure_with_trace(context, monkeypatch):
    mock(monkeypatch, lambda request: httpx.Response(200, json=searched('{"ok":"yes"}')))
    result, _ = checked(node_ctx(context, web_search={}))
    assert result["status"] == "failed" and result["error"]["kind"] == "invalid_output"
    assert result["call"]["web_search"]["calls"] == 3


@pytest.mark.parametrize("option", [{"effort": "high"}, {"web_search": {}}])
def test_node_provider_without_support_fails_before_http(context, monkeypatch, option):
    """deepseek 没声明强度与搜索：写了就 provider_error，不悄悄退回成不带它们的调用。"""
    seen = mock(monkeypatch, lambda request: httpx.Response(200, json=reply()))
    ctx = context("model", {"provider": "deepseek", "prompt": "问题", "output_schema": SEARCH_SCHEMA,
                            "env": ["DEEPSEEK_API_KEY"], **option})
    ctx.env = {"DEEPSEEK_API_KEY": KEY}
    result, _ = checked(ctx)
    assert result["status"] == "failed" and result["error"]["kind"] == "provider_error"
    assert "不支持" in result["error"]["message"] and seen == [] and "effort" not in result["call"]


def _malformed(case):
    data = searched()
    search = data["output"][1]["action"]
    if case == "sources_int":
        search["sources"] = 5
    elif case == "sources_bool":
        search["sources"] = True
    elif case == "tool_usage_str":
        data["tool_usage"] = {"web_search": "x"}
    elif case == "tool_usage_list":
        data["tool_usage"] = {"web_search": [1]}
    elif case == "tool_usage_not_object":
        data["tool_usage"] = "x"
    elif case == "num_requests_bool":
        data["tool_usage"] = {"web_search": {"num_requests": True}}
    elif case == "annotations_str":
        data["output"][4]["content"][0]["annotations"] = "x"
    elif case == "item_str":
        data["output"].insert(1, "junk")
    return data


MALFORMED = ["sources_int", "sources_bool", "tool_usage_str", "tool_usage_list", "tool_usage_not_object",
             "num_requests_bool", "annotations_str", "item_str"]


@pytest.mark.parametrize("case", MALFORMED)
def test_malformed_trace_fields_never_fail_the_answer(context, monkeypatch, case):
    """审计2：痕迹是旁路记录，字段形状不对就当没有，不让成功的回答失败、也不丢其余痕迹。"""
    from pulseloop.runtime.models.openai import _trace
    data = _malformed(case)
    trace = _trace(data, 2)
    assert trace["calls"] == 3 and len(trace["actions"]) == 3
    if case.startswith("sources"):
        assert "sources" not in trace["actions"][0] and trace["actions"][0]["queries"] == ["q1", "q2"]
    if case.startswith(("tool_usage", "num_requests")):
        assert "requests" not in trace
    if case == "annotations_str":
        assert trace["cited"] == []
    mock(monkeypatch, lambda request: httpx.Response(200, json=data))
    result, _ = checked(node_ctx(context, web_search={"max_calls": 2}))
    assert result["status"] == "ok", result.get("error")
    assert result["call"]["web_search"]["calls"] == 3 and result["usage"]["input_tokens"] == 93

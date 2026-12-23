"""OpenAI Responses API（POST /v1/responses）；httpx 异步请求，节点期限可取消。

请求形状按 OpenAI 官方文档与 2026-11-20 的实际返回核对（gpt-6.2-astra 是推理型号）：
- 用 Responses 而不是 Chat Completions：官方建议推理型号走 Responses。
- 不传 temperature/top_p：官方对这一代型号的说法是省略；节点的 temperature 只接受缺省值 1（不发送），
  写了别的值在发请求前 provider_error，不悄悄丢掉。
- JSON 输出用 text.format={"type": "json_object"}，提示词里带 "JSON" 字样（该模式的要求）；
  节点的 output_schema 写进 developer 消息，回来的对象仍由节点按 schema 校验。
  不用 json_schema 严格模式：它要求 schema 满足一套子集（全部字段 required、additionalProperties=false），
  节点 schema 是任意 JSON Schema。
- store=false：不在 OpenAI 侧保存这次响应。推理强度（reasoning.effort）与 max_output_tokens 不传，用接口缺省值。
- 不估 cost（美元换算不做）：用量照常记 token。
- 推理强度（2026-11-20 起可选）：节点写了 effort 才发 reasoning.effort（原值 low/medium/high/max，
  官方取值表里都有）；不写不发，接口缺省是 medium（官方 create 参考写 default "medium"，实际返回也是 medium）。
- 联网搜索（2026-11-20 起可选）：只开服务商托管的 {"type": "web_search"}，不给任何函数或本机工具。
  实测 json_object 与网页搜索不能同时用（HTTP 400 "Web Search cannot be used with JSON mode."），
  所以带搜索时改用 text.format 的 json_schema（strict=false，节点 schema 原样给接口，根上补 type=object）；
  上限用 max_tool_calls（官方：一次响应里内置工具调用的总数，搜索是唯一的内置工具，所以就是搜索类调用的上限）；
  include web_search_call.action.sources 取来源网址。任何一次搜索调用报 failed 都算这次调用失败，不降级。
  不开搜索时请求体与之前逐字节相同。
"""
import json
import os
import re

import httpx

from .base import ModelResult
from .http import base_url, quota_details
from ..support import RuntimeFailure, usage as normalize_usage

DEFAULT_BASE = "https://api.openai.com/v1"
# 错误码、状态、原因只在是短的标识符时才进消息；OpenAI 的 error.message 可能回显部分密钥，一律不收。
_TOKEN = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_PARAM = re.compile(r"[A-Za-z0-9_.\[\]-]{1,64}")
EFFORTS = ("low", "medium", "high", "max")   # 设计稿的四档；官方取值表 none…max 里都有，原值发送


def _token(value):
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else None


def _error_code(data):
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return None
    code = _token(error.get("code")) or _token(error.get("type"))
    param = error.get("param") if isinstance(error.get("param"), str) and _PARAM.fullmatch(error["param"]) else None
    return ", ".join(x for x in (code, param and f"param={param}") if x) or None


def _max_calls(web_search):
    if web_search is None:
        return None
    if not isinstance(web_search, dict) or set(web_search) - {"max_calls"}:
        raise RuntimeFailure("provider_error", "web_search 须为对象，只认 max_calls")
    value = web_search.get("max_calls")
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100):
        raise RuntimeFailure("provider_error", "web_search.max_calls 须为 1–100 的整数")
    return value


def _strings(values):
    return [v for v in values if isinstance(v, str)] if isinstance(values, list) else []


def _trace(data, max_calls):
    """web_search_call 项 → 搜索痕迹（搜了什么、看了哪些网址），回答里的 url_citation → 引用；返回多少记多少。"""
    trace = {"calls": 0, "actions": [], "cited": []}
    if max_calls is not None:
        trace["max_calls"] = max_calls
    output = data.get("output") if isinstance(data, dict) else None
    for item in output if isinstance(output, list) else []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "web_search_call":
            raw = item.get("action") if isinstance(item.get("action"), dict) else {}
            action = {"type": raw["type"] if isinstance(raw.get("type"), str) else "unknown"}
            if isinstance(item.get("status"), str):
                action["status"] = item["status"]
            queries = _strings(raw.get("queries")) or _strings([raw.get("query")])
            if queries:
                action["queries"] = queries
            listed = raw.get("sources") if isinstance(raw.get("sources"), list) else []   # 痕迹是旁路记录：形状不对当没有
            sources = [s["url"] for s in listed if isinstance(s, dict) and isinstance(s.get("url"), str)]
            if sources:
                action["sources"] = sources
            for key in ("url", "pattern"):
                if isinstance(raw.get(key), str):
                    action[key] = raw[key]
            trace["actions"].append(action)
        elif item.get("type") == "message" and isinstance(item.get("content"), list):
            for piece in item["content"]:
                notes = piece.get("annotations") if isinstance(piece, dict) else None
                for note in notes if isinstance(notes, list) else []:
                    if (isinstance(note, dict) and note.get("type") == "url_citation" and isinstance(note.get("url"), str)
                            and all(c["url"] != note["url"] for c in trace["cited"])):
                        trace["cited"].append({"url": note["url"], **({"title": note["title"]} if isinstance(note.get("title"), str) else {})})
    trace["calls"] = len(trace["actions"])
    tool_usage = data.get("tool_usage") if isinstance(data, dict) else None
    search_usage = tool_usage.get("web_search") if isinstance(tool_usage, dict) else None
    requests = search_usage.get("num_requests") if isinstance(search_usage, dict) else None
    if isinstance(requests, int) and not isinstance(requests, bool) and requests >= 0:
        trace["requests"] = requests
    return trace


def _text(data):
    """从 output[] 的 message 项里取 output_text；拒答与空回答都是输出协议错误。"""
    if not isinstance(data, dict):
        raise RuntimeFailure("invalid_output", "模型响应结构无效：须为对象")
    status = data.get("status")
    if status == "incomplete":
        details = data.get("incomplete_details")
        reason = _token(details.get("reason")) if isinstance(details, dict) else None
        raise RuntimeFailure("invalid_output", "模型未正常完成 JSON 输出" + (f"（{reason}）" if reason else ""))
    if status != "completed":
        shown = _token(status)
        raise RuntimeFailure("provider_error", "OpenAI 响应未完成" + (f"（status={shown}）" if shown else ""))
    output = data.get("output")
    if not isinstance(output, list):
        raise RuntimeFailure("invalid_output", "模型响应结构无效：须包含 output 列表")
    parts = []
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue  # reasoning 等其它项不是回答
        status = item.get("status")
        if status is not None and status != "completed":
            raise RuntimeFailure("invalid_output", "OpenAI 回答消息未完成")
        content = item.get("content")
        if not isinstance(content, list):
            raise RuntimeFailure("invalid_output", "模型响应结构无效：message.content 须为列表")
        for piece in content:
            if isinstance(piece, dict) and piece.get("type") == "refusal":
                raise RuntimeFailure("invalid_output", "模型拒绝回答")
            if isinstance(piece, dict) and piece.get("type") == "output_text":
                if not isinstance(piece.get("text"), str):
                    raise RuntimeFailure("invalid_output", "模型响应结构无效：output_text.text 须为文本")
                parts.append(piece["text"])
    if not parts:
        raise RuntimeFailure("invalid_output", "模型响应里没有 output_text 回答")
    return "".join(parts)


def _usage(data):
    raw = data.get("usage", {}) if isinstance(data, dict) else {}
    warnings = []
    if not isinstance(raw, dict):
        raw = {}
        warnings.append("OpenAI usage 不是对象，已忽略")
    mapped = {key: raw[key] for key in ("input_tokens", "output_tokens", "total_tokens") if key in raw}
    details = raw.get("input_tokens_details")
    if isinstance(details, dict) and "cached_tokens" in details:
        mapped["cache_read_tokens"] = details["cached_tokens"]
    usage = normalize_usage(mapped)
    if usage != mapped:
        warnings.append("OpenAI usage 不合规，已规范化并丢弃无效数值")
    return usage, warnings


class OpenAIModel:
    META = {"help": "OpenAI Responses API（JSON 输出；密钥 OPENAI_API_KEY 由节点 env 放行）",
            "default_model": "gpt-6.2-astra", "models": ["gpt-6.2-astra", "gpt-6.3-astra"],
            "efforts": list(EFFORTS), "web_search": True}
    default_model = "gpt-6.2-astra"

    async def complete(self, prompt, *, env, model=None, system=None, temperature=1, output_schema=None, timeout=120,
                       effort=None, web_search=None):
        if not env.get("OPENAI_API_KEY"):
            raise RuntimeFailure("provider_error", "params.env 未放行 OPENAI_API_KEY，或环境变量未设置")
        if temperature is not None and temperature != 1:
            raise RuntimeFailure("provider_error", "openai 的推理型号不接受 temperature；删掉 temperature 用接口缺省值")
        if effort is not None and effort not in EFFORTS:
            raise RuntimeFailure("provider_error", f"openai 不接受 effort={effort!r}；可选 {'/'.join(EFFORTS)}")
        max_calls = _max_calls(web_search)
        base = base_url("PULSELOOP_OPENAI_BASE_URL", DEFAULT_BASE, os.environ)
        instructions = (system or "") + "\n请只返回合法的 JSON 对象。"
        if output_schema is not None:
            instructions += "\nJSON Schema：" + json.dumps(output_schema, ensure_ascii=False)
        body = {"model": model or self.default_model,
                "input": [{"role": "developer", "content": instructions}, {"role": "user", "content": prompt}],
                "text": {"format": {"type": "json_object"}}, "store": False, "stream": False}
        if web_search is not None:
            schema = dict(output_schema) if isinstance(output_schema, dict) else {}
            schema["type"] = "object"   # 节点输出必须是对象；接口的 json_schema 根要求对象
            body["text"] = {"format": {"type": "json_schema", "name": "output", "strict": False, "schema": schema}}
            body["tools"] = [{"type": "web_search"}]
            body["include"] = ["web_search_call.action.sources"]
            if max_calls is not None:
                body["max_tool_calls"] = max_calls
        if effort is not None:
            body["reasoning"] = {"effort": effort}
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
                response = await client.post(base.rstrip("/") + "/responses", json=body,
                                             headers={"Authorization": "Bearer " + env["OPENAI_API_KEY"]})
        except httpx.TimeoutException:
            raise RuntimeFailure("timeout", "模型 HTTP 请求超时") from None
        except httpx.HTTPError:
            raise RuntimeFailure("provider_error", "模型 HTTP 请求失败") from None
        try:
            data = response.json()
        except (ValueError, RecursionError):
            if response.is_success:
                raise RuntimeFailure("invalid_output", "模型响应不是 JSON") from None
            data = None
        if not response.is_success:   # 3xx 也算失败：不跟随重定向，也不把跳转页当回答
            code = _error_code(data)
            suffix = (f"，{code}" if code else "") + "）"
            if response.status_code in (402, 429):
                failure = RuntimeFailure("quota_exhausted", f"模型额度不足或被限流（HTTP {response.status_code}"
                                         + suffix, **quota_details(response))
            else:
                failure = RuntimeFailure("provider_error", f"模型 HTTP 请求失败（HTTP {response.status_code}" + suffix)
            if isinstance(data, dict) and "usage" in data:
                failure.usage, failure.warnings = _usage(data)
            raise failure
        usage, warnings = _usage(data)
        extra = {"web_search": _trace(data, max_calls)} if web_search is not None else {}
        try:
            failed = [a for a in extra.get("web_search", {}).get("actions", []) if a.get("status") == "failed"]
            if failed:
                raise RuntimeFailure("provider_error", f"web_search 调用失败（{len(failed)} 次 status=failed），不降级成不带搜索的回答")
            content = _text(data)
        except RuntimeFailure as failure:
            failure.call = extra     # 拿到了响应就留下搜索痕迹，节点照样记进 call
            failure.usage, failure.warnings = usage, warnings
            raise
        return ModelResult(content, usage, tuple(warnings), call=extra)

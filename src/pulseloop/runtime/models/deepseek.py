"""OpenAI 兼容 chat completions；httpx 异步请求，节点期限可取消。"""
import json
import math
import os
import re

import httpx

from .base import ModelResult
from .http import base_url, quota_details as _quota_details
from ..support import RuntimeFailure, usage as normalize_usage

# 参与计价的用量字段；一个都没有就是"费用未知"，不是零（C-07）
PRICED_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens")


def _configuration():
    """部署配置在发请求前验证，错误只点名变量，不回显配置值。"""
    base = base_url("PULSELOOP_DEEPSEEK_BASE_URL", "https://api.deepseek.com", os.environ)
    rates = os.environ.get("PULSELOOP_DEEPSEEK_PRICING")
    config = None
    if rates is not None:
        try:
            config = json.loads(rates)
            if not isinstance(config, dict):
                raise ValueError
            for key in ("input", "output", "cache_read"):
                if key == "cache_read" and key not in config:
                    continue
                value = config[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                    raise ValueError
            if not isinstance(config["currency"], str) or not re.fullmatch(r"[A-Z]{3}", config["currency"]):
                raise ValueError
        except (ValueError, KeyError, TypeError, OverflowError):
            raise RuntimeFailure("provider_error", "PULSELOOP_DEEPSEEK_PRICING 无效：须为含有限非负 input/output（可选 cache_read）单价和三位大写 currency 的 JSON 对象") from None
    return base, config


def _choice(data):
    """响应信封错误都属于输出协议错误，不依赖偶然抛出的 Python 异常类型。"""
    if isinstance(data, dict):
        choices = data.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            choice = choices[0]
            message = choice.get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                return choice
    raise RuntimeFailure("invalid_output", "模型响应结构无效：须包含非空 choices 和 message.content 文本")


def _usage(data, config):
    raw = data.get("usage", {}) if isinstance(data, dict) else {}
    warnings = []
    if not isinstance(raw, dict):
        raw = {}
        warnings.append("DeepSeek usage 不是对象，已忽略")
    keys = {"prompt_tokens": "input_tokens", "completion_tokens": "output_tokens",
            "total_tokens": "total_tokens", "prompt_cache_hit_tokens": "cache_read_tokens"}
    mapped = {new: raw[old] for old, new in keys.items() if old in raw}
    usage = normalize_usage(mapped)
    if usage != mapped:
        warnings.append("DeepSeek usage 不合规，已规范化并丢弃无效数值")
    # 单价由部署方配置，不硬编码会变化的价格；先规范化用量，再按每百万 token 计价。
    if config is not None and not any(key in usage for key in PRICED_KEYS):
        # 完全没有可计价用量（C-07）：费用未知不等于零，不写 cost/currency，告警交账本消费者区分
        warnings.append("DeepSeek 响应缺可计价用量，费用未知，已省略 cost")
    elif config is not None:
        cached = usage.get("cache_read_tokens", 0)
        if cached > usage.get("input_tokens", 0):
            warnings.append("DeepSeek 缓存命中量超过已知输入量，无法计价，已省略 cost")
            return usage, warnings
        try:
            cost = ((usage.get("input_tokens", 0) - cached) * config["input"]
                    + cached * config.get("cache_read", config["input"])
                    + usage.get("output_tokens", 0) * config["output"]) / 1_000_000
            if not math.isfinite(cost) or cost < 0:
                raise ValueError
            usage.update(cost=cost, currency=config["currency"])
        except (ValueError, OverflowError):
            warnings.append("DeepSeek usage 无法计价，已省略 cost")
    return usage, warnings


class DeepSeekModel:
    META = {"help": "DeepSeek API（OpenAI 兼容 chat completions，JSON 输出）", "default_model": "deepseek-v4-flash",
            "models": ["deepseek-v4-flash"]}
    default_model = "deepseek-v4-flash"

    async def complete(self, prompt, *, env, model=None, system=None, temperature=1, output_schema=None, timeout=120):
        if not env.get("DEEPSEEK_API_KEY"):
            raise RuntimeFailure("provider_error", "params.env 未放行 DEEPSEEK_API_KEY，或环境变量未设置")
        base, config = _configuration()
        messages = [{"role": "system", "content": (system or "") + "\n请只返回合法的 JSON 对象。"}]
        if output_schema is not None:
            messages[0]["content"] += "\nJSON Schema：" + json.dumps(output_schema, ensure_ascii=False)
        messages.append({"role": "user", "content": prompt})
        body = {"model": model or self.default_model, "messages": messages,
                "temperature": temperature, "response_format": {"type": "json_object"}, "stream": False}
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
                response = await client.post(base.rstrip("/") + "/chat/completions", json=body,
                                             headers={"Authorization": "Bearer " + env["DEEPSEEK_API_KEY"]})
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
        if not response.is_success:
            if response.status_code in (402, 429):
                failure = RuntimeFailure("quota_exhausted", f"模型额度不足或被限流（HTTP {response.status_code}）",
                                         **_quota_details(response))
            else:
                failure = RuntimeFailure("provider_error", "模型 HTTP 请求失败")
            if isinstance(data, dict) and "usage" in data:
                failure.usage, failure.warnings = _usage(data, config)
            raise failure
        usage, warnings = _usage(data, config)
        try:
            choice = _choice(data)
            if choice.get("finish_reason", "stop") != "stop":
                raise RuntimeFailure("invalid_output", "模型未正常完成 JSON 输出")
        except RuntimeFailure as failure:
            failure.usage, failure.warnings = usage, warnings
            raise
        return ModelResult(choice["message"]["content"], usage, tuple(warnings))

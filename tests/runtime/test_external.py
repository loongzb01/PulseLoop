"""显式手动启动；默认测试不发送真实请求。"""
import asyncio
import json
import os

import pytest

from pulseloop.runtime.nodes.base import run


@pytest.mark.external
def test_real_dsh_echo(context):
    if not os.environ.get("PULSELOOP_RUN_EXTERNAL"):
        pytest.skip("手动设置 PULSELOOP_RUN_EXTERNAL=1")
    ctx = context("agent", {"task": "请执行 echo hi > hello.txt，然后结束。", "env": ["DEEPSEEK_API_KEY", "DSH_HOME", "PATH", "HOME"]}, timeout_seconds=180)
    ctx.env = dict(os.environ)
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "ok"
    assert (ctx.workspace / "hello.txt").read_text().strip() == "hi"


@pytest.mark.external
def test_real_openai_model_node(context):
    """model 节点经 openai provider 真调一次 gpt-6.2-astra：JSON 对象过 schema、用量入账、密钥不落结果与产物。"""
    if not os.environ.get("PULSELOOP_RUN_EXTERNAL") or not os.environ.get("OPENAI_API_KEY"):
        pytest.skip("手动设置 PULSELOOP_RUN_EXTERNAL=1 并在环境里提供 OPENAI_API_KEY")
    key = os.environ["OPENAI_API_KEY"]
    schema = {"type": "object", "required": ["city", "country"],
              "properties": {"city": {"type": "string"}, "country": {"type": "string"}}}
    ctx = context("model", {"provider": "openai", "model": "gpt-6.2-astra", "output_schema": schema,
                            "prompt": "说出法国的首都。city 填城市名，country 填国家名，都用中文。",
                            "env": ["OPENAI_API_KEY"]}, timeout_seconds=180)
    ctx.env = {"OPENAI_API_KEY": key}
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["city"] == "巴黎"
    assert result["call"]["model"] == "gpt-6.2-astra" and result["usage"]["output_tokens"] > 0
    assert key not in str(result)
    assert not any(key in p.read_text(errors="replace") for p in ctx.node_dir.rglob("*") if p.is_file())


@pytest.mark.external
def test_real_openai_web_search_node(context):
    """model 节点开联网搜索（上限 3 次）与强度 low 真调一次：JSON 过 schema，call.web_search 有搜索痕迹，
    call.effort=low，prompt_digest 只对提示词算，密钥不落结果与产物。打印用时、用量与搜索次数给人看。"""
    if not os.environ.get("PULSELOOP_RUN_EXTERNAL") or not os.environ.get("OPENAI_API_KEY"):
        pytest.skip("手动设置 PULSELOOP_RUN_EXTERNAL=1 并在环境里提供 OPENAI_API_KEY")
    from pulseloop.kernel.events import digest
    key = os.environ["OPENAI_API_KEY"]
    prompt = "上网查：Python 3.13.0 正式版是哪一天发布的？date 填 YYYY-MM-DD，source 填你依据的网址。"
    schema = {"type": "object", "required": ["date", "source"],
              "properties": {"date": {"type": "string"}, "source": {"type": "string"}}}
    ctx = context("model", {"provider": "openai", "model": "gpt-6.2-astra", "output_schema": schema, "prompt": prompt,
                            "effort": "low", "web_search": {"max_calls": 3}, "env": ["OPENAI_API_KEY"]},
                  timeout_seconds=900)
    ctx.env = {"OPENAI_API_KEY": key}
    result, _ = asyncio.run(run(ctx))
    call = result["call"]
    print("REAL", json.dumps({"status": result["status"], "error": result.get("error"), "output": result.get("output"),
                              "usage": result.get("usage"), "effort": call.get("effort"),
                              "web_search": call.get("web_search")}, ensure_ascii=False))
    assert result["status"] == "ok", result.get("error")
    assert result["output"]["date"] == "2024-10-07"
    assert call["effort"] == "low" and call["prompt_digest"] == digest(prompt)
    assert 1 <= call["web_search"]["calls"] <= 3 and call["web_search"]["actions"]
    assert key not in json.dumps(result, ensure_ascii=False)
    assert not any(key in p.read_text(errors="replace") for p in ctx.node_dir.rglob("*") if p.is_file())

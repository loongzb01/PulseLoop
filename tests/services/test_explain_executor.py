"""explain 的 agent/judge 那句话带上执行者与模型：人读回读时能看出这一步由谁、用哪个模型做。"""
import asyncio
import json

import pytest

from pulseloop.services.explain import explain, what

pytestmark = pytest.mark.fast_contract


@pytest.mark.parametrize("params,line", [
    ({"backend": "codex", "model": "gpt-6.1-sol", "task": "改代码"}, "让 codex（gpt-6.1-sol）做：改代码"),
    ({"backend": "claude", "model": "claude-opus-5-5", "task": "改代码", "write_paths": ["src/"]},
     "让 claude（claude-opus-5-5）做：改代码，只许写 src/"),
    ({"backend": "dsh", "model": "deepseek-v4-flash", "task": "改代码"}, "让 dsh（deepseek-v4-flash）做：改代码"),
    # 命令直搭可以不写：说出运行层的实际缺省与后果，不假装知道模型
    ({"task": "改代码"}, "让 dsh（未写 model，随本机 CLI 配置）做：改代码"),
])
def test_agent_line_names_backend_and_model(params, line):
    assert what({"kind": "agent", "params": params}) == line


@pytest.mark.parametrize("params,line", [
    ({"backend": "claude", "model": "claude-sonnet-5-5", "prompt": "看 diff"}, "让 claude（claude-sonnet-5-5）评审：看 diff"),
    ({"backend": "codex", "model": "gpt-6-astra", "prompt": "看 diff"}, "让 codex（gpt-6-astra）评审：看 diff"),
    ({"provider": "deepseek", "model": "deepseek-v4-flash", "prompt": "看 diff"}, "让 deepseek（deepseek-v4-flash）评审：看 diff"),
    ({"backend": "codex", "prompt": "看 diff"}, "让 codex（未写 model，随本机 CLI 配置）评审：看 diff"),
    ({"prompt": "看 diff"}, "让 deepseek（未写 model，用 provider 默认）评审：看 diff"),
])
def test_judge_line_names_backend_or_provider_and_model(params, line):
    assert what({"kind": "judge", "params": params}) == line


def test_compiled_design_explains_default_and_chosen_executors():
    """编译补上的默认执行者与设计点名的执行者都出现在 explain 全文里（judge 选了与 agent 不同的模型）。"""
    from pulseloop.authoring.compile import compile
    design = {"schema": "pulseloop.design/1", "goal": "改代码", "verify": "评审通过",
              "steps": [{"id": "write", "kind": "agent", "does": "按需求改代码",
                         "on_fail": {"means": "报错", "back_to": "write", "max": 0, "exhausted": "failure"}},
                        {"id": "review", "kind": "judge", "does": "核对需求", "with": {"backend": "claude"},
                         "on_fail": {"means": "驳回", "back_to": "write", "max": 1, "exhausted": "failure"}}],
              "stop": {"rounds": 1}, "boundary": {"write": ["src/"], "network": False, "human_before": []},
              "approve_before_publish": False}
    installed = {"backends": [{"name": n, "help": "CLI", "models": ["配置决定"], "default_model": "配置决定",
                               "read_only_capable": True} for n in ("codex", "claude")]}
    result = compile(design, {"installed": installed})
    assert not result.errors, result.errors
    out = asyncio.run(explain(result.loop))
    assert out.status == "success"
    text = "\n".join(out.data["lines"])
    assert "让 codex（gpt-6.1-sol）做：按需求改代码" in text
    assert "让 claude（claude-sonnet-5-5）评审：核对需求" in text
    assert json.dumps(result.loop, ensure_ascii=False).count('"model"') == 2

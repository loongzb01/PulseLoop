"""model 步骤的联网搜索与推理强度（2026-11-20）在 services：模拟不调模型，搜索痕迹为空且过结果契约；
explain 念出强度与联网搜索；都没写时说明与之前一样。"""
import asyncio

import pytest

from pulseloop.kernel import types
from pulseloop.services.explain import what
from pulseloop.services.simulate import simulate

pytestmark = pytest.mark.fast_contract

SCHEMA = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


def loop(**ask):
    params = {"provider": "openai", "model": "gpt-6.2-astra", "prompt": "问", "output_schema": SCHEMA, **ask}
    return {"schema": "pulseloop.loop/2", "name": "opts",
            "nodes": {"ask": {"kind": "model", "params": params},
                      "plain": {"kind": "model", "params": {"provider": "openai", "prompt": "问", "output_schema": SCHEMA}}},
            "edges": [{"from": "ask", "to": "plain"}]}


class Hooks:
    def __init__(self):
        self.finished = {}

    def on_event(self, ev, _state):
        if ev["type"] == "node_finished":
            self.finished[ev["node"]] = ev["payload"]["result"]


@pytest.mark.parametrize("search, expected", [({"max_calls": 2}, {"max_calls": 2, "calls": 0, "actions": [], "cited": []}),
                                              ({}, {"calls": 0, "actions": [], "cited": []})])
def test_simulate_search_step_has_empty_trace(search, expected):
    source = loop(effort="high", web_search=search)
    assert types.validate("loop", source) == []
    hooks = Hooks()
    out = asyncio.run(simulate(source, hooks=hooks))
    assert out.status == "success", out
    ask, plain = hooks.finished["ask"], hooks.finished["plain"]
    assert ask["call"]["web_search"] == expected and "web_search" not in plain["call"]
    assert types.validate("result", ask) == []


def test_loop_contract_rejects_search_on_cli_backend():
    bad = loop()
    bad["nodes"]["ask"]["params"] = {"backend": "codex", "prompt": "问", "output_schema": SCHEMA, "web_search": {}}
    assert types.validate("loop", bad)


def test_explain_names_effort_and_search_only_when_written():
    nd = loop(effort="high", web_search={"max_calls": 3})["nodes"]
    assert what(nd["ask"]) == "问模型：问（强度 high；联网搜索，服务商托管，每次调用最多 3 次）"
    assert what(nd["plain"]) == "问模型：问"
    assert what({"kind": "model", "params": {"prompt": "问", "web_search": {}}}).endswith("不设次数上限）")
    # CLI backend 的强度由"谁来做"那边念，这里不重复
    assert what({"kind": "model", "params": {"backend": "codex", "effort": "low", "prompt": "问"}}) == "问模型：问"

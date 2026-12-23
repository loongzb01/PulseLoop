"""explain 念执行者池：谁先做、额度用完依次换谁、候选全用完会暂停；没有池的节点一字不变。"""
import asyncio

import pytest

from pulseloop.services.explain import default_idle, explain, limits_text, what

pytestmark = pytest.mark.fast_contract

FREE = {"backend": "opencode", "model": "opencode/deepseek-v4.1-flash-free"}
GO = {"backend": "opencode", "model": "opencode-go/deepseek-v4.1-flash"}
CC = {"backend": "commandcode", "model": "deepseek/deepseek-v4.1-flash"}


def agent(*executors, pool="cheap-agent", **more):
    params = {"task": "改代码", "executors": list(executors), **({"pool": pool} if pool else {}), **more}
    return {"kind": "agent", "params": params}


def test_agent_line_names_first_executor_then_the_fallbacks_and_the_pause():
    assert what(agent(FREE, GO, CC)) == (
        "让 opencode（opencode/deepseek-v4.1-flash-free）做：改代码；执行者池 cheap-agent："
        "额度用完依次换 opencode（opencode-go/deepseek-v4.1-flash）、commandcode（deepseek/deepseek-v4.1-flash）；"
        "候选全部不可用会暂停（有恢复时间就等最早恢复，否则等人处理）；换执行者不消耗重试次数")


def test_effort_in_a_member_is_spoken_like_the_single_executor_form():
    line = what(agent(FREE, {**CC, "effort": "high"}))
    assert "commandcode（deepseek/deepseek-v4.1-flash，强度 high）" in line


def test_single_member_pool_and_missing_pool_name():
    assert what(agent(FREE)) == ("让 opencode（opencode/deepseek-v4.1-flash-free）做：改代码；"
                                 "执行者池 cheap-agent：只有这一个候选；候选全部不可用会暂停（有恢复时间就等最早恢复，否则等人处理）；换执行者不消耗重试次数")
    assert "；候选执行者：额度用完依次换" in what(agent(FREE, GO, pool=None))


def test_write_scope_stays_before_the_pool_sentence():
    line = what(agent(FREE, GO, write_paths=["src/"]))
    assert line.index("只许写 src/") < line.index("执行者池")


def test_judge_line_with_pool():
    line = what({"kind": "judge", "params": {"prompt": "看 diff", "pool": "strong-judge",
                                             "executors": [{**CC, "effort": "high"}, GO]}})
    assert line.startswith("让 commandcode（deepseek/deepseek-v4.1-flash，强度 high）评审：看 diff；执行者池 strong-judge：")
    assert "额度用完依次换 opencode（opencode-go/deepseek-v4.1-flash）" in line


def test_nodes_without_a_pool_read_exactly_as_before():
    assert what({"kind": "agent", "params": {"backend": "codex", "model": "gpt-6.1-sol", "task": "改代码"}}) == \
        "让 codex（gpt-6.1-sol）做：改代码"
    assert "执行者池" not in what({"kind": "judge", "params": {"backend": "codex", "prompt": "看"}})


def test_hole_trailing_sentence_punctuation_is_dropped_before_the_pool_sentence():
    """2026-10-19 executor-polish：hole 文本以句号结尾时不再拼出"。；"；没有池的节点原文不动。"""
    assert "做：改代码；执行者池" in what(agent(FREE, GO, task="改代码。"))
    assert "做：改代码；执行者池" in what(agent(FREE, GO, task="改代码．"))
    assert "做：改代码；执行者池" in what(agent(FREE, GO, task="改代码."))
    assert "做：改代码；执行者池" in what(agent(FREE, GO, task="改代码！"))
    assert "做：改代码；执行者池" in what(agent(FREE, GO, task="改代码!"))
    judge = {"kind": "judge", "params": {"prompt": "看 diff。", "executors": [CC, GO], "pool": "j"}}
    assert "评审：看 diff；执行者池 j：" in what(judge)
    # 中间的标点不动；没有池的节点末尾标点原样保留
    assert "做：改代码。注意测试；执行者池" in what(agent(FREE, GO, task="改代码。注意测试。"))
    assert what({"kind": "agent", "params": {"backend": "codex", "model": "m", "task": "改代码。"}}) == \
        "让 codex（m）做：改代码。"
    assert what({"kind": "judge", "params": {"backend": "codex", "prompt": "看 diff。"}}) == \
        "让 codex（未写 model，随本机 CLI 配置）评审：看 diff。"


def test_pooled_judge_counts_as_cli_judge_for_the_default_idle():
    assert default_idle("judge", {"executors": [FREE]}, 3600) == 900
    assert default_idle("judge", {"provider": "deepseek"}, 3600) == 3600
    node = {"kind": "judge", "timeout_seconds": 3600, "params": {"executors": [FREE], "prompt": "x", "pool": "p"}}
    assert limits_text(node) == ""          # 默认值不念


def test_compiled_design_explains_pool_and_drops_the_old_quota_sentence():
    from pulseloop.authoring.compile import compile
    from tests.authoring.test_compile import spec, step
    from tests.authoring.test_compile_pool import pooled, POOLS
    source = spec(step("write", "agent", maximum=1, **{"with": {"pool": "cheap"}}),
                  step("plain", "agent", maximum=1))
    result = compile(source, pooled())
    assert not result.errors, result.errors
    lines = asyncio.run(explain(result.loop)).data["lines"]
    pooled_line = next(l for l in lines if l.startswith("1. write"))
    plain_line = next(l for l in lines if l.startswith("2. plain"))
    assert "执行者池 cheap：额度用完依次换 commandcode（deepseek/deepseek-v4.1-flash，强度 high）、codex（gpt-6.1-sol）" in pooled_line
    assert "候选全部不可用会暂停（有恢复时间就等最早恢复，否则等人处理）；换执行者不消耗重试次数" in pooled_line
    assert "额度用完或被限流时不重跑，直接按失败处理" not in pooled_line
    assert "额度用完或被限流时不重跑，直接按失败处理" in plain_line     # 没有池的节点照旧
    assert "执行者池" not in plain_line
    assert POOLS["cheap"][0]["model"] in pooled_line

"""陌生人测试（/private/tmp/stranger/report.md 表三 #1 #2、时间线 11–15）的编译层回归。

夹具 tests/fixtures/stranger/：drafts.jsonl 是客户模型按顺序交给 design_check/revise_spec 的 8 份草稿原件，
loop.json.design.json 是 MCP save 写的设计记录，loop.as-saved.json 是 save 出的 loop，loop.json 是之后 CLI set 改过执行者的版本。
"""
import copy
import json
from pathlib import Path

import pytest

from pulseloop.authoring import catalog as C
from pulseloop.authoring.compile import compile, verify
from pulseloop.interfaces.creator import DESIGN_EXAMPLE, render_spec

pytestmark = pytest.mark.fast_contract
FIXTURE = Path(__file__).parents[1] / "fixtures" / "stranger"
DRAFTS = [json.loads(line)["input"]["draft"] for line in (FIXTURE / "drafts.jsonl").read_text().splitlines()]
RECORD = json.loads((FIXTURE / "loop.json.design.json").read_text())
CATALOG = C.build({}, [])


def real_catalog():
    from evals.run_eval import FIXTURES, catalog_for
    return catalog_for(FIXTURES / "coding_loop")  # 真实注册的 backend，claude 在里面
# drafts 的顺序：0 loop 形状；1 字段名猜错；2 on_fail 写人话；3 on_fail 空对象；4 第一份通过的设计（只有 engineer）；
# 5 猜 who；6 新进程重交 4；7 revise_spec 补了 tests 的定稿（即设计记录里的 spec）
ORIGINAL, REVISED = DRAFTS[4], DRAFTS[7]


def errors_of(draft):
    result = compile(draft, CATALOG)
    assert result.loop is None
    return result.errors


def test_fixture_order_matches_the_record():
    assert DRAFTS[6] == ORIGINAL
    assert {k: v for k, v in REVISED.items()} == RECORD["spec"]


# ---- #1：verify 必须落成节点 ----

def test_verify_without_a_step_is_rejected_with_a_step_to_paste():
    errors = errors_of(ORIGINAL)
    assert [e["code"] for e in errors] == ["VERIFY_NOT_A_STEP"]
    error = errors[0]
    assert error["at"] == "/verify" and "python3 -m unittest" in error["message"]
    assert error["fix"].startswith("把验证写成一步")
    step = json.loads(error["fix"].split("：", 1)[1])
    assert step["kind"] == "check" and step["does"] == "python3 -m unittest" and step["on_fail"]["back_to"] == "engineer"
    # 照 fix 把这一步接在末尾就能编译，编出来真的有跑测试的节点
    fixed = copy.deepcopy(ORIGINAL)
    fixed["steps"].append(step)
    result = compile(fixed, CATALOG)
    assert result.errors == [] and result.loop["nodes"]["tests"]["kind"] == "check"
    assert any(e["from"] == "tests" and e["to"] == "approve" for e in result.loop["edges"])


def test_design_table_names_the_verifying_steps():
    assert render_spec(ORIGINAL, CATALOG)[1] == "验证：python3 -m unittest（没有步骤，不会执行）"
    assert render_spec(REVISED, CATALOG)[1] == "验证：python3 -m unittest（对应步骤：tests）"
    empty = dict(copy.deepcopy(ORIGINAL), verify="")
    assert render_spec(empty, CATALOG)[1] == "验证：（未写）"
    assert compile(empty, CATALOG).errors == []   # 没写验收标准不硬造检查


def test_verify_rule_also_guards_reverse_check():
    result = compile(REVISED, CATALOG)
    assert verify(REVISED, result.loop) == []
    assert [e["code"] for e in verify(ORIGINAL, result.loop)] == ["VERIFY_NOT_A_STEP"]


@pytest.mark.parametrize("fixture", ["coding_loop", "ui-locate"])
def test_eval_designs_still_compile(fixture):
    from pulseloop.interfaces import creation
    root = Path(__file__).parents[2] / "evals" / "fixtures" / fixture
    spec = json.loads((root / "design.json").read_text())
    spec = spec.get("spec", spec)
    catalog = creation.program_catalog({}, spec, root)
    assert compile(spec, catalog).errors == []


def test_readme_shaped_design_still_compiles():
    # 用户 ~/.pulseloop/loops/readme.json.design.json 的形状：write(agent)→lines(check)→purpose(judge)
    spec = json.loads((Path(__file__).parents[1] / "contracts" / "examples" / "design_readme.json").read_text())
    assert compile(spec, CATALOG).errors == []
    assert render_spec(spec, CATALOG)[1].endswith("（对应步骤：lines、purpose）")


# ---- #2：schema 错误给可照做的写法，执行者写进 with ----

def test_schema_errors_give_field_snippets_not_a_file_name():
    for draft in DRAFTS[:4] + [DRAFTS[5]]:
        for e in errors_of(draft):
            assert "按 design.schema.json" not in e["fix"] and e["fix"], e
    first = {e["message"]: e["fix"] for e in errors_of(DRAFTS[0])}
    assert first["'approve_before_publish' is a required property"] == '补上 "approve_before_publish": true'
    assert first["'stop' is a required property"] == '补上 "stop": {"rounds": 1}'
    third = errors_of(DRAFTS[3])
    assert '补上 "back_to": "engineer"（本步或祖先步骤 id）' in [e["fix"] for e in third]


@pytest.mark.parametrize("draft,field", [(1, "backend"), (5, "who")])
def test_executor_in_the_wrong_place_says_write_it_into_with(draft, field):
    error = next(e for e in errors_of(DRAFTS[draft]) if e["at"] == "/steps/0" and field in e["message"])
    assert "写进 with" in error["message"]
    assert '"with": {"backend": "claude", "model": "claude-sonnet-5-5"}' in error["fix"]


def test_with_from_the_fix_picks_claude():
    """陌生人卡在第 13 步：照 who 报错的 fix 改成 with，编出来就是 claude。"""
    draft = copy.deepcopy(REVISED)
    draft["steps"][0]["with"] = {"backend": "claude", "model": "claude-sonnet-5-5"}
    result = compile(draft, real_catalog())
    assert result.errors == []
    assert result.loop["nodes"]["engineer"]["params"]["backend"] == "claude"
    assert result.loop["nodes"]["engineer"]["params"]["model"] == "claude-sonnet-5-5"
    assert [a for a in result.assumed if a["node"] == "engineer"] == []
    assert "backend=claude；model=claude-sonnet-5-5" in render_spec(draft, real_catalog())[4]


def test_minimal_example_compiles():
    result = compile(DESIGN_EXAMPLE, real_catalog())
    assert result.errors == []
    assert {n["kind"] for n in result.loop["nodes"].values()} >= {"agent", "check", "gate"}


# ---- #4：approve 的提问不能替检查作保 ----

def test_approve_prompt_hole_warns_against_claiming_checks_passed():
    hole = next(h for h in compile(REVISED, CATALOG).holes if h["node"] == "approve")
    assert "不要断言检查已通过" in hole["hint"] and "是否合并" in hole["hint"]
    others = [h for h in compile(REVISED, CATALOG).holes if h["node"].startswith("ask_")]
    assert others and all("不要断言" not in h["hint"] for h in others)

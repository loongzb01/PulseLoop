"""evals-tests-fix6（R 线）直接回归：评测入口的夹具准入（H-01）、规则比较（H-02）、可创建节点种类（H-15）、
真实模型用例的断言与跳过提示（H-04、G-11）、检查器对空白理由的口径（H-12）。"""
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "evals"))
import run_eval  # noqa: E402
from evals import checks  # noqa: E402

pytestmark = pytest.mark.fast_contract


# ---- H-01 夹具先校验、后过滤 ----

def fixture_dir(root: Path, name: str, expected: str) -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "expected.json").write_text(expected, encoding="utf-8")
    (d / "description.md").write_text("一段描述", encoding="utf-8")
    return d


def eval_main(monkeypatch, capsys, root, *argv):
    monkeypatch.setattr(run_eval, "FIXTURES", root)
    rc = run_eval.main(["--model", "fake", *argv])
    out = capsys.readouterr()
    report = json.loads(out.out.rsplit("\n成功率", 1)[0])
    return rc, report, out.out.strip().splitlines()[-1], out.err


@pytest.mark.parametrize("milestone", [[], ["--milestone", "all"], ["--milestone", "M3"]])
def test_h01_misspelled_supported_fails_batch_and_is_named(tmp_path, monkeypatch, capsys, milestone):
    """H-01：supported 拼成 suported 的夹具不从分母消失；批量入口非 0 退出，输出点名夹具与错误。"""
    fixture_dir(tmp_path, "case", '{"suported": true, "milestone": "M1"}')
    rc, report, last, err = eval_main(monkeypatch, capsys, tmp_path, *milestone)
    assert rc == 1 and report["total"] == 1 and report["passed"] == 0, (last, err)
    assert last == "成功率 0/1"
    (result,) = report["fixtures"]
    assert result["fixture"] == "case" and result["ok"] is False and result["reason"] == "expected 无效"
    assert any("suported" in str(i["actual"]) for i in result["structure"])
    assert "case" in err and "suported" in err


@pytest.mark.parametrize("name,text,needle", [
    ("no_supported", '{"milestone": "M1"}', "expected.supported"),
    ("no_milestone", '{"supported": true}', "expected.milestone"),
    ("bad_json", '{"supported": true,', "expected"),
    ("not_object", '[1]', "expected"),
    ("bad_type", '{"supported": "yes", "milestone": "M1"}', "expected.supported"),
])
def test_h01_selection_and_format_errors_are_failures(tmp_path, monkeypatch, capsys, name, text, needle):
    """H-01：选择字段缺失、类型错、JSON 坏都是评测失败，不是跳过，也不按里程碑过滤掉。"""
    fixture_dir(tmp_path, name, text)
    rc, report, last, err = eval_main(monkeypatch, capsys, tmp_path)
    assert rc == 1 and report["total"] == 1 and not report["fixtures"][0].get("skipped"), last
    assert any(i["item"].startswith(needle) for i in report["fixtures"][0]["structure"]), report["fixtures"][0]["structure"]
    assert name in err


def test_h01_legit_no_replay_still_skipped_and_filters_still_apply(tmp_path, monkeypatch, capsys):
    """H-01：合法的"没有回放"仍是跳过；supported=false 与别的里程碑照旧不进分母。"""
    fixture_dir(tmp_path, "m1_no_replay", '{"supported": true, "milestone": "M1"}')
    fixture_dir(tmp_path, "unsupported", '{"supported": false}')
    fixture_dir(tmp_path, "later", '{"supported": true, "milestone": "M3"}')
    rc, report, last, err = eval_main(monkeypatch, capsys, tmp_path)
    assert rc == 0 and [f["fixture"] for f in report["fixtures"]] == ["m1_no_replay"] and err == ""
    assert report["fixtures"][0]["skipped"] and last == "成功率 0/0（1 个夹具无回放数据，跳过）"
    rc, report, last, _ = eval_main(monkeypatch, capsys, tmp_path, "--milestone", "all")
    assert rc == 0 and [f["fixture"] for f in report["fixtures"]] == ["later", "m1_no_replay"]


def test_h01_bad_fixture_does_not_shrink_denominator_of_good_ones(tmp_path, monkeypatch, capsys):
    """H-01：有正常夹具时，坏夹具也计入分母（不再悄悄缩小）。--fixture 点名坏夹具也是失败，不是 2。"""
    fixture_dir(tmp_path, "good", '{"supported": true, "milestone": "M1"}')
    fixture_dir(tmp_path, "typo", '{"supported": true, "milestone": "M1", "nodez": {}}')
    rc, report, _, err = eval_main(monkeypatch, capsys, tmp_path)
    assert rc == 1 and report["total"] == 1 and {f["fixture"] for f in report["fixtures"]} == {"good", "typo"}
    assert "typo" in err and "good" not in err
    rc, report, _, _ = eval_main(monkeypatch, capsys, tmp_path, "--fixture", "typo")
    assert rc == 1 and report["fixtures"][0]["reason"] == "expected 无效"


def test_h01_repo_fixtures_unchanged():
    """H-01：六个现有夹具都通过新的格式与选择字段校验；M1 选中两个，all 选中五个 supported。"""
    for d in sorted(run_eval.FIXTURES.iterdir()):
        if (d / "expected.json").exists():
            spec, errors = run_eval.read_expected(d)
            assert errors == [] and run_eval.selection_errors(spec) == [], d.name
    assert [d.name for d in run_eval.fixtures(None)] == ["coding_loop", "ui-locate"]
    assert [d.name for d in run_eval.fixtures(None, "all")] == ["coding_loop", "lean-proof", "line-tuning",
                                                                "ui-locate", "公告追踪"]


# ---- H-02 规则按词元比较 ----

def rule_ok(want, have, slot="pause"):
    items = run_eval.structure({"iteration": {slot: [have]}}, {"iteration": {slot + "_includes": [want]}})
    return items[0]["ok"]


@pytest.mark.parametrize("want,have,ok", [
    ("builtin:stall 5", "builtin:stall 50", False),
    ("builtin:stall 5", "builtin:stall 5", True),
    ("builtin:stall 5", "builtin:stall 5.0", True),
    ("builtin:stall 5.0", "builtin:stall 5", True),
    ("builtin:stall", "builtin:stall 5", True),
    ("builtin:stall 5", "builtin:stall", False),
    ("builtin:stall", "builtin:stalled 5", False),
    ("builtin:stal", "builtin:stall", False),
    ("builtin:reached --metric yield --value 98.5", "builtin:reached --metric yield --value 98.59", False),
    ("builtin:reached --metric yield --value 98.5", "builtin:reached --metric yield --value 98.50", True),
    ("builtin:reached --metric yield", "builtin:reached --metric yield_2 --value 1", False),
    ("builtin:improve --metric yield", "builtin:improve --metric yield --min-delta 0.1", True),
    ("builtin:improve --metric yield --min-delta 0.1", "builtin:improve --metric yield", False),
    ("builtin:budget", "builtin:budget", True),
])
def test_h02_rules_compare_by_token(want, have, ok):
    """H-02：名称相等；期望写出的参数与实际逐个相等，数值按数值比；期望省略的尾部参数不比。"""
    assert rule_ok(want, have) is ok
    assert rule_ok(want, have, "exit") is ok and rule_ok(want, have, "accept") is ok


def test_h02_non_string_rule_never_matches():
    """H-02：用户程序形式的规则（对象）不与字符串期望相符。"""
    items = run_eval.structure({"iteration": {"pause": [{"program": {"argv": ["x"]}}]}},
                               {"iteration": {"pause_includes": ["builtin:stall"]}})
    assert items[0]["ok"] is False


def test_h02_repo_expected_rules_match_their_own_shape():
    """H-02：lean-proof 与 line-tuning 的期望规则对与自己相同、只多尾部参数的实际仍相符；十倍参数不符。"""
    for name in ("lean-proof", "line-tuning"):
        exp = json.loads((run_eval.FIXTURES / name / "expected.json").read_text(encoding="utf-8"))
        for key, wants in exp["iteration"].items():
            if not key.endswith("_includes"):
                continue
            slot = key[:-9]
            for want in wants:
                assert rule_ok(want, want, slot), (name, want)
                assert rule_ok(want, want + " --min-delta 0.5", slot), (name, want)
    assert not rule_ok("builtin:stall 10", "builtin:stall 100")


# ---- H-15 可创建节点种类与契约同步 ----

def test_h15_expected_rejects_loop_node_kind():
    """H-15：nodes.loop.min=1 的 expected 校验报错；可创建种类就是 loop 契约的七种。"""
    from pulseloop.kernel import types
    errors = checks.expected_errors({"nodes": {"loop": {"min": 1}}})
    assert errors and errors[0]["item"] == "expected.nodes" and "loop" in errors[0]["actual"]
    assert set(checks.CREATABLE_KINDS) == set(types.SCHEMAS["loop"]["$defs"]["kind"]["enum"])
    assert "loop" not in checks.CREATABLE_KINDS and len(checks.CREATABLE_KINDS) == 7
    for kind in checks.CREATABLE_KINDS:
        assert checks.expected_errors({"nodes": {kind: {"min": 1, "max": 2, "human": False}}}) == []


def test_h15_repo_expected_files_still_valid():
    """H-15：六个现有 expected 不受影响。"""
    files = sorted(run_eval.FIXTURES.glob("*/expected.json"))
    assert len(files) == 6
    for path in files:
        assert checks.expected_errors(json.loads(path.read_text(encoding="utf-8"))) == [], path.parent.name


# ---- H-04 / G-11 真实模型用例的断言与跳过提示（不运行 external 用例） ----

def coding_loop_copy(tmp_path, judges_min=None):
    import shutil
    d = tmp_path / "coding_loop"
    d.mkdir()
    for f in (run_eval.FIXTURES / "coding_loop").iterdir():
        if f.is_file():
            shutil.copy(f, d / f.name)
    if judges_min is not None:
        exp = json.loads((d / "expected.json").read_text(encoding="utf-8"))
        exp["nodes"]["judge"]["min"] = judges_min
        (d / "expected.json").write_text(json.dumps(exp, ensure_ascii=False), encoding="utf-8")
    return d


def test_h04_fixture_assertion_turns_red_on_failing_score(tmp_path):
    """H-04：coding_loop 临时副本要求至少 99 个 judge，假模型回放创建完成但最终不合格；
    external 用例用的同一段断言变红并点出 nodes.judge。"""
    import asyncio
    from tests.interfaces.test_creator import assert_fixture_passed
    result = asyncio.run(run_eval.eval_fixture(coding_loop_copy(tmp_path, 99), model="fake"))
    assert result["creator_ok"] is True and result["ok"] is False
    with pytest.raises(AssertionError) as caught:
        assert_fixture_passed({"fixtures": [result]}, "coding_loop")
    assert "nodes.judge" in str(caught.value) and "structure 不合格" in str(caught.value)


def test_h04_fixture_assertion_passes_unmodified_replay(tmp_path):
    """H-04：未改的 coding_loop 回放经同一段断言通过；first_failure 返回 None。"""
    import asyncio
    from tests.interfaces.test_creator import assert_fixture_passed
    result = asyncio.run(run_eval.eval_fixture(coding_loop_copy(tmp_path), model="fake"))
    assert_fixture_passed({"fixtures": [result]}, "coding_loop")
    assert run_eval.first_failure(result) is None


@pytest.mark.parametrize("patch,needle", [
    ({"creator_ok": False, "reason": "超出轮数"}, "创建未完成：超出轮数"),
    ({"validate": ["BAD x"]}, "定义未通过验证：BAD x"),
    ({"must": [{"assertion": "断言甲", "ok": False, "reason": "不成立"}]}, "must 不合格：断言甲"),
    ({"binding": {"ok": False, "errors": ["绑定坏了"], "simulation": None}}, "binding 不合格：绑定坏了"),
])
def test_h04_first_failure_reports_first_bad_item(patch, needle):
    """H-04：first_failure 依次看创建、验证、结构、must、绑定，报第一个不合格的项。"""
    base = {"fixture": "x", "ok": False, "creator_ok": True, "reason": "", "validate": [],
            "structure": [{"item": "nodes.agent", "expected": {"min": 1}, "actual": 1, "ok": True}],
            "must": [], "binding": {"ok": True, "errors": []}}
    assert needle in run_eval.first_failure({**base, **patch})


def test_g11_external_skip_hint_separates_pytest_switch_from_record():
    """G-11：跳过提示分开写两件事：运行 external 用 PULSELOOP_RUN_EXTERNAL=1 加 pytest；
    主动录制用 run_eval.py --record，并写明后者调真实模型、产生费用、不受那个开关保护。"""
    import inspect
    import re
    from tests.interfaces import test_creator
    hint = test_creator.EXTERNAL_SKIP
    assert "pytest.skip(EXTERNAL_SKIP)" in inspect.getsource(test_creator.test_real_model_coding_loop)
    assert re.search(r"PULSELOOP_RUN_EXTERNAL=1\s+(?:\S+=\S+\s+)*\S*python\S*\s+-m\s+pytest\b", hint), hint
    assert not re.search(r"PULSELOOP_RUN_EXTERNAL=1\s+(?:\S+=\S+\s+)*\S*python\S*\s+evals/run_eval\.py", hint), hint
    record = hint[hint.index("evals/run_eval.py"):]
    assert "--record" in record and "真实模型" in record and "费用" in record and "不受 PULSELOOP_RUN_EXTERNAL 保护" in record
    assert "DEEPSEEK_API_KEY" in hint


# ---- H-12 三类例外登记共用"理由非空白" ----

def layer_errors(reg):
    sys.path.insert(0, str(REPO / "tools"))
    import check_layers as cl
    errors = []
    cl.check_registered_paths(REPO, reg, errors)
    cl.check_imports(REPO, reg, errors)
    return errors


@pytest.fixture(scope="module")
def registry():
    import yaml
    return yaml.safe_load((REPO / "docs/architecture/components.yaml").read_text(encoding="utf-8"))


@pytest.mark.parametrize("section", ["exceptions", "dynamic_imports", "ownership_exceptions"])
@pytest.mark.parametrize("blank", ["  ", "", "\t\n"])
def test_h12_blank_reason_rejected_the_same_way(registry, section, blank):
    """H-12：三类各拿一条实际登记把理由换成空白，各得到恰好一条点名该文件的诊断。"""
    import copy
    reg = copy.deepcopy(registry)
    entry = reg[section][0]
    entry["reason"] = blank
    errors = layer_errors(reg)
    assert len(errors) == 1 and section in errors[0] and entry["file"] in errors[0], errors


def test_h12_normal_reasons_report_nothing(registry):
    """H-12：实际登记的正常理由都不报；三类每条登记都有非空白理由。"""
    assert layer_errors(registry) == []
    for section in ("exceptions", "dynamic_imports", "ownership_exceptions"):
        assert registry[section] and all(str(x.get("reason") or "").strip() for x in registry[section]), section

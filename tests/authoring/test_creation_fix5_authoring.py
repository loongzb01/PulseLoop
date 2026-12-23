"""第五轮 creation-fix5（R 线）创建层回归：每步校验与 validate 同结论、目录示例可执行、设计段字段、过时取值、扫描剪枝。"""
import json
import os
import re
import time
from pathlib import Path

import pytest

from pulseloop.authoring import catalog as C
from pulseloop.authoring import mutations as M
from pulseloop.interfaces import commands as K

pytestmark = pytest.mark.fast_contract

ROOT = Path(__file__).resolve().parents[2]
NODE = json.dumps({"schema": "pulseloop.node/2", "node_id": "{id}", "description": "{id}",
                   "command": {"argv": ["python3", "x.py"]}, "input": "json_stdin", "output": "json_stdout",
                   "timeout_seconds": 5, "params_schema": {"type": "object", "properties": {}},
                   "output_schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}}})


def test_r5_step_summary_agrees_with_validate_on_unknown_channel():
    """R5：add notify 用了目录外的通道，每步 summary.valid 与 validate 同为 false，next 给出同一条改法。"""
    loop = M.init("x")["result"]
    added = K.run(loop, "add notify n --message hi --channel nope")
    checked = K.run(loop, "validate")
    assert added["ok"] and added["summary"]["valid"] is False
    assert checked["summary"]["valid"] is False and [e["code"] for e in checked["errors"]] == ["UNKNOWN_CHANNEL"]
    assert added["next"][0]["command"] == checked["next"][0]["command"] == 'set n.params.channel "stdout"'
    fixed = K.run(loop, 'set n.params.channel "stdout"')
    assert fixed["summary"]["valid"] is True and K.run(loop, "validate")["ok"]


@pytest.mark.parametrize("channels", [("stdout",), ("stdout", "custom"), ()])
def test_r5_same_verdict_for_any_channel_list(channels):
    """R5：给定同一份通道清单，每步都跑的全量校验与 validate 结论一致（含空清单）。"""
    loop = M.init("x")["result"]
    M.add(loop, "notify", "n", {"message": "hi", "channel": "custom"})
    errs, _ = M._validate_all(loop, channels)
    assert (not errs) == M.validate(loop, channels=channels)["summary"]["valid"] == ("custom" in channels)


def _iterate_examples(text: str) -> list[str]:
    return re.findall(r'iterate --[^；，。（）\n]*', text)


def test_r6_every_iterate_example_in_catalog_and_skill_runs():
    """R6：命令段目录与 SKILL.md 里所有以 iterate 开头的示例，用 commands.py 的解析真跑一遍全部成功。"""
    cat = C.build({}, [])
    texts = [C.render(cat, "commands"), C.export_skill(cat), (ROOT / "skills" / "create-loop" / "SKILL.md").read_text()]
    examples = sorted({e.strip() for t in texts for e in _iterate_examples(t)})
    assert 'iterate --exit "builtin:rounds 1"' in examples and "iterate --max-rounds 1" in examples
    for line in examples:
        loop = M.init("x", "coding")["result"]
        resp = K.run(loop, line)
        assert resp["ok"], (line, resp["errors"])
    loop = M.init("x", "coding")["result"]
    assert not K.run(loop, "iterate --exit builtin:rounds 1")["ok"]   # 不加引号仍会被切成两条规则


def test_r6_three_parts_stay_within_limit_with_installed():
    cat = C.build({"backends": [{"name": n, "help": "", "read_only_capable": True} for n in C.BACKEND_MODELS],
                   "models": [], "providers": [{"name": "tests", "help": "", "args": []}],
                   "channels": [{"name": "stdout", "help": "", "args": []}]}, [])
    for part in ("design", "fill", "commands"):
        assert C.token_count(C.render(cat, part)) <= C.TOKEN_LIMIT


def test_r7_design_part_writes_progress_as_single_rule():
    """R7：设计段字段行的 stop.progress 不带 []（design.schema 里是单个规则字符串）。"""
    from pulseloop.kernel import types
    progress = types.SCHEMAS["design"]["$defs"]["stop"]["properties"]["progress"]
    assert all(alt.get("type") != "array" for alt in progress.get("anyOf", [progress]))
    text = C.render(C.build({}, []), "design")
    stop_line = next(line for line in text.splitlines() if line.startswith("stop"))
    assert "progress[]" not in stop_line and "progress" in stop_line


def test_r8_stale_values_and_wording_are_gone():
    """R8：--restart-from 不再宣传 human；iteration 键集与文档串没有 merge；目录里没有子loop、子变量。"""
    full = C.render(C.build({}, []))
    assert "--restart-from best/seed" in full and "best/seed/human" not in full
    assert "merge" not in M._ITERATION_KEYS and "merge" not in (M.set_iteration.__doc__ or "")
    bad = M.set_iteration(M.init("x", "coding")["result"], merge={"argv": ["true"]})
    assert not bad["ok"] and bad["errors"][0]["code"] == "UNKNOWN_FIELD"
    assert "子loop" not in full and "子变量" not in full
    source = (ROOT / "src" / "pulseloop" / "authoring" / "catalog.py").read_text()
    assert "子loop" not in source and "子变量" not in source
    assert "/ loop：" not in (ROOT / "src" / "pulseloop" / "authoring" / "patterns.py").read_text()


def _old_scan(directory) -> tuple[list, list]:
    """修前的 scan_node_files 原样（rglob 全走一遍再按目录名过滤），作参照实现。"""
    from pulseloop.authoring import programs
    from pulseloop.kernel import types
    root, out, skipped = Path(directory), [], []
    for f in sorted(root.rglob("*.node.yaml")):
        if any(part.startswith(".") for part in f.relative_to(root).parts[:-1]):
            continue
        try:
            if not f.is_file():
                skipped.append(f"跳过 {f}：不是普通文件（目录或断链）")
                continue
            doc = programs.load_yaml(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            skipped.append(f"跳过 {f}：{type(exc).__name__}: {exc}")
            continue
        if not isinstance(doc, dict) or types.validate("node", doc):
            skipped.append(f"跳过 {f}：不符合 node schema")
            continue
        schema = doc.get("params_schema", {})
        props = schema.get("properties", {}) if isinstance(schema, dict) else {}
        required = schema.get("required", []) if isinstance(schema, dict) else []
        out_schema = doc.get("output_schema", {})
        out.append({"node_file": str(f.relative_to(directory)),
                    "description": doc.get("description") or doc.get("display_name") or doc["node_id"],
                    "params": [C._param(n, n in required, v if isinstance(v, dict) else {}) for n, v in props.items()],
                    "params_schema": schema,
                    "output_fields": list(out_schema.get("properties", {})) if isinstance(out_schema, dict) else []})
    return out, skipped


def _tree(tmp_path: Path) -> Path:
    root = tmp_path / "r"
    for rel in ("a/p.node.yaml", "a-c/q.node.yaml", "a/b/deep.node.yaml", ".hidden/h.node.yaml",
                "x/.git/g.node.yaml", "x/.venv/lib/v.node.yaml", ".top.node.yaml", "x/UPPER.NODE.YAML",
                "x/y/.inner/i.node.yaml", "bad.node.yaml"):
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(NODE.replace("{id}", re.sub(r"[^a-z]", "", f.name.split(".")[0].lower()) or "n"), encoding="utf-8")
    (root / "bad.node.yaml").write_text("node_id: [", encoding="utf-8")
    (root / "dir.node.yaml").mkdir()
    (root / "x" / "broken.node.yaml").symlink_to(root / "missing")
    (root / "linkdir").symlink_to(root / "a", target_is_directory=True)   # 不跟随指向目录的链接（与 rglob 同）
    return root


def test_r9_pruned_scan_matches_old_results_exactly(tmp_path):
    """R9：遍历时就不进隐藏目录；返回的程序（含顺序）与 skipped 与修前逐项相同。"""
    root = _tree(tmp_path)
    got = C.scan_node_files(root)
    assert (list(got), got.skipped) == _old_scan(root)
    assert [p["node_file"] for p in got] == [".top.node.yaml", "a/b/deep.node.yaml", "a/p.node.yaml", "a-c/q.node.yaml"]
    for cwd_relative in (root, ):   # 以 "." 起扫，node_file 仍是相对路径、与修前同
        old = os.getcwd()
        os.chdir(cwd_relative)
        try:
            dot = C.scan_node_files(".")
            assert (list(dot), dot.skipped) == _old_scan(".")
        finally:
            os.chdir(old)
    assert any("dir.node.yaml" in s for s in got.skipped) and any("broken.node.yaml" in s for s in got.skipped)
    assert any("bad.node.yaml" in s for s in got.skipped)
    assert not any(".hidden" in s or ".git" in s or ".venv" in s for s in got.skipped)
    assert ".top.node.yaml" in [p["node_file"] for p in got]   # 隐藏的是目录才不进；隐藏名的文件照列


def test_r9_hidden_directories_are_not_entered(tmp_path, monkeypatch):
    """R9：剪枝发生在遍历时：隐藏目录不被 scandir。"""
    root = _tree(tmp_path)
    seen = []
    real = os.scandir

    def spy(path="."):
        seen.append(str(path))
        return real(path)
    monkeypatch.setattr(os, "scandir", spy)
    C.scan_node_files(root)
    assert seen and not any("/." in s[len(str(root)):] for s in seen), seen


def test_r9_repo_root_scan_traversal_is_fast():
    """R9：在本仓库根扫描仍是 7 个程序；遍历部分（不含逐个 node.schema 校验）远低于 0.2 秒。"""
    found = []
    t = time.perf_counter()
    for here, dirnames, filenames in ROOT.walk():
        found += [here / n for n in (*dirnames, *filenames) if n.endswith(".node.yaml")]
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
    assert time.perf_counter() - t < 0.2
    assert len(C.scan_node_files(ROOT)) == 7 == len(found)


def test_r12_dead_names_removed():
    """R12：ID_LINE、export_skill 的 text/header 参数、mutations 与 catalog 重复的 TEMPLATES_DIR 都已删。"""
    import inspect
    assert not hasattr(C, "ID_LINE")
    assert list(inspect.signature(C.export_skill).parameters) == ["catalog"]
    assert C.TEMPLATES_DIR is M.TEMPLATES_DIR
    assert "TEMPLATES_DIR = " not in (ROOT / "src" / "pulseloop" / "authoring" / "catalog.py").read_text()
    compile_src = (ROOT / "src" / "pulseloop" / "authoring" / "compile.py").read_text()
    assert "by_id = " not in compile_src
    doctor_src = (ROOT / "src" / "pulseloop" / "authoring" / "doctor.py").read_text()
    assert "from typing import Mapping\n" in doctor_src and "from typing import Any" not in doctor_src

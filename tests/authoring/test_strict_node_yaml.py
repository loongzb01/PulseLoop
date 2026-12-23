"""node_file 的 YAML 口径：创建期（catalog 扫描、programs 绑定核验）与运行期（runtime load_node）同一份规则。

审计 A4：创建期用 yaml.safe_load 静默合并重复键，运行期 UniqueSafeLoader 拒绝，保存、重编都过、真跑必失败。
规则：重复键（按构造后的值比较，true/True、~/null 也算）与合并键 << 拒绝并点名行号；不可哈希的键按 YAML 无效。
两层各有一份解析器（authoring 不许依赖 runtime，kernel 不许依赖 yaml），这里逐例核对两份给出同一结论、同一句话。
"""
import asyncio
import json

import pytest

from pulseloop.authoring import catalog as C, programs
from pulseloop.runtime.nodes.program import load_node
from pulseloop.runtime.support import RuntimeFailure

pytestmark = pytest.mark.fast_contract

CLEAN = """node_id: leaf
command:
  argv: [python3, -c, "print('{}')"]
input: json_stdin
output: json_stdout
timeout_seconds: 5
output_schema: {type: object}
params_schema: {type: object}
"""
CORPUS = {
    "clean": CLEAN,
    "json_clean": json.dumps({"node_id": "leaf", "command": {"argv": ["python3", "x.py"]}, "input": "json_stdin",
                              "output": "json_stdout", "timeout_seconds": 5, "output_schema": {"type": "object"}}),
    "top_dup": CLEAN + "timeout_seconds: 5\n",
    "nested_dup": CLEAN.replace("  argv: [python3", "  cwd: .\n  cwd: .\n  argv: [python3"),
    "schema_dup": CLEAN.replace("output_schema: {type: object}", "output_schema: {type: object, type: object}"),
    "bool_dup": CLEAN.replace("params_schema: {type: object}", "params_schema: {type: object, x: {true: 1, True: 2}}"),
    "null_dup": CLEAN.replace("params_schema: {type: object}", "params_schema: {type: object, x: {~: 1, null: 2}}"),
    "merge": "x-base: &b {type: object}\n" + CLEAN.replace("output_schema: {type: object}", "output_schema: {<<: *b}"),
    "unhashable": CLEAN + "? [a, b]\n: 1\n",
    "broken": CLEAN + "env: [\n",
    "not_schema": CLEAN + "labels: x\n",
}


def authoring(text, directory):
    directory.mkdir(exist_ok=True)
    (directory / "p.node.yaml").write_text(text, encoding="utf-8")
    errors = programs.check({"node_file": "p.node.yaml"}, directory)
    listed = [e["node_file"] for e in C.scan_node_files(directory)]
    return errors, listed


def runtime(text, directory):
    directory.mkdir(exist_ok=True)
    path = directory / "r.node.yaml"
    path.write_text(text, encoding="utf-8")
    try:
        return asyncio.run(load_node(path)), None
    except ValueError as e:              # 解析层：重复键、合并键、YAML 无效
        return None, str(e)
    except RuntimeFailure as e:          # 契约层：不合 node.schema
        return None, "schema: " + str(e)


@pytest.mark.parametrize("case", sorted(CORPUS))
def test_create_and_run_agree_on_every_case(tmp_path, case):
    """同一份文本：运行期拒绝 ⇔ 创建期 NODE_FILE 且不进 catalog；运行期接受 ⇔ 创建期不报读取错误且列进 catalog。
    解析层的拒绝（重复键、合并键、YAML 无效）两层说同一句话。"""
    errors, listed = authoring(CORPUS[case], tmp_path / "a")
    doc, refused = runtime(CORPUS[case], tmp_path / "r")
    read_errors = [e for e in errors if e["code"] == "NODE_FILE"]
    if refused is None:
        assert read_errors == [] and listed == ["p.node.yaml"], (case, errors)
        assert programs.load_yaml(CORPUS[case]) == doc
    else:
        assert listed == [] and read_errors, (case, errors, refused)
        if refused.startswith("node_file "):     # 解析层；schema 不过两层各自措辞
            assert refused in read_errors[0]["message"], (case, errors, refused)


@pytest.mark.parametrize("case,where", [("top_dup", "'timeout_seconds'（第 9 行）"),
                                        ("nested_dup", "'cwd'（第 4 行）"),
                                        ("schema_dup", "'type'（第 7 行）"),
                                        ("bool_dup", "True"), ("null_dup", "None")])
def test_duplicate_key_is_named_with_its_line(tmp_path, case, where):
    errors, _ = authoring(CORPUS[case], tmp_path)
    assert errors[0]["code"] == "NODE_FILE" and errors[0]["at"] == "/params/node_file"
    assert "含重复键" in errors[0]["message"] and where in errors[0]["message"], errors
    assert errors[0]["fix"] == "catalog" and errors[0]["hint"]


def test_merge_key_is_refused_with_a_reason_not_a_generic_error(tmp_path):
    errors, listed = authoring(CORPUS["merge"], tmp_path / "a")
    assert listed == [] and "合并键" in errors[0]["message"], errors
    assert "合并键" in runtime(CORPUS["merge"], tmp_path / "r")[1]


def test_unhashable_key_is_invalid_yaml_in_both_layers(tmp_path):
    """以前运行期在这里抛 TypeError（不是 ValueError），越过 load_node 的错误分类。"""
    errors, listed = authoring(CORPUS["unhashable"], tmp_path / "a")
    assert listed == [] and errors[0]["code"] == "NODE_FILE"
    assert runtime(CORPUS["unhashable"], tmp_path / "r")[1].startswith("node_file YAML 无效")


def test_json_spelling_with_duplicate_keys_is_also_refused(tmp_path):
    """JSON 是 YAML 子集：夹具常用 json.dumps 写 .node.yaml，手改出的重复键同样拒绝。"""
    text = CORPUS["json_clean"][:-1] + ', "node_id": "y"}'
    errors, listed = authoring(text, tmp_path)
    assert listed == [] and "含重复键 'node_id'" in errors[0]["message"], errors

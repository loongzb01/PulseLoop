"""第六轮 M 线（resume-fix6）的纯解析回归：B-14 loop 文件里重复声明的键在 services 读入口报定义错误。"""
import asyncio
import json

import pytest

from pulseloop.services.common import read_loop
from pulseloop.services.explain import explain
from pulseloop.services.run import RunOptions, run
from pulseloop.services.simulate import simulate

pytestmark = pytest.mark.fast_contract

LOOP = {"schema": "pulseloop.loop/2", "name": "dup", "nodes": {"a": {"kind": "notify", "params": {"message": "x"}}},
        "edges": []}
# 节点 a 声明两次：先 program、后 notify（audit6 B 线的形状）；json 默认只留后一个
DUPLICATED = json.dumps(LOOP).replace(
    '"a": {"kind": "notify"',
    '"a": {"kind": "program", "params": {"argv": ["noop"]}, "timeout_seconds": 1}, "a": {"kind": "notify"')


def test_b14_duplicate_node_is_definition_error_with_key(tmp_path):
    """B-14：重复声明同名节点不再零错误只留后一个，报 DUPLICATE_KEY 并带键名。"""
    path = tmp_path / "dup.json"
    path.write_text(DUPLICATED, encoding="utf-8")
    loop, where, errors = read_loop(path)
    assert loop is None and where is None
    assert [e["code"] for e in errors] == ["DUPLICATE_KEY"]
    assert "'a'" in errors[0]["message"] and str(path) in errors[0]["message"]


def test_b14_duplicate_nested_key_is_rejected(tmp_path):
    """B-14：任意深度的对象重复键都拒（这里是 params 里的 message）。"""
    path = tmp_path / "dup.json"
    path.write_text(json.dumps(LOOP).replace('"message": "x"', '"message": "x", "message": "y"'), encoding="utf-8")
    _, _, errors = read_loop(path)
    assert errors[0]["code"] == "DUPLICATE_KEY" and "'message'" in errors[0]["message"]


def test_b14_run_simulate_explain_entries_refuse_duplicate(tmp_path):
    """B-14：run、simulate、explain 都经 read_loop，三个入口同样拒绝，run 不建任何目录。"""
    path = tmp_path / "dup.json"
    path.write_text(DUPLICATED, encoding="utf-8")
    out = asyncio.run(run(path, RunOptions(repo=tmp_path, run_root=tmp_path / "root", run_id="r")))
    assert out.status == "invalid" and out.errors[0]["code"] == "DUPLICATE_KEY"
    assert not (tmp_path / "root").exists()
    for entry in (simulate(path), explain(path)):
        got = asyncio.run(entry)
        assert got.status == "invalid" and got.errors[0]["code"] == "DUPLICATE_KEY"


def test_b14_unique_keys_still_read(tmp_path):
    path = tmp_path / "ok.json"
    path.write_text(json.dumps(LOOP), encoding="utf-8")
    loop, where, errors = read_loop(path)
    assert errors == [] and loop == LOOP and where == tmp_path

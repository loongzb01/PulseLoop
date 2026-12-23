"""第六轮 O 线（compile-fix6）在创建边界（interfaces/creation.py）的回归：每条测试名带审计编号。"""
import asyncio
import copy

import pytest

from pulseloop.authoring import compile as K
from pulseloop.interfaces import cli, creation, pools
from tests.authoring.test_compile import spec, step

pytestmark = pytest.mark.fast_contract


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """组目录时不去跑本机 dsh 读配置；HOME 指到临时目录。"""
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "no-dsh"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def real_catalog(programs=()):
    return pools.build_catalog(cli._installed(), list(programs))


def check_design(provider):
    source = spec(step("a", "check", **{"with": {"provider": provider}}))
    source["verify"] = "检查"
    return source


# ---- E-01 ----

def test_E01_empty_tests_args_fail_validate_and_readback_at_the_hole(tmp_path):
    """审计 E 线 semantics.py 的形状：tests 检查器、填空参数 {}，fill 收下，validate 与 readback 都不过并指到洞。"""
    cat = real_catalog()
    source = check_design("tests")
    result = K.compile(source, cat)
    records = []
    assert creation.fill(result.loop, result.holes, records, "a", "params.args", {}, cat) == []
    errors = creation.validate(result.loop, result.holes, records, tmp_path, catalog=cat)
    assert [(e["code"], e["at"]) for e in errors] == [("CHECK_ARGS", "a.params.args")]
    back = asyncio.run(creation.readback(source, result.loop, records, directory=tmp_path, holes=result.holes, catalog=cat))
    assert [e["code"] for e in back["errors"]] == ["CHECK_ARGS"]


def test_E01_legal_command_still_passes(tmp_path):
    cat = real_catalog()
    source = check_design("tests")
    result = K.compile(source, cat)
    records = []
    assert creation.fill(result.loop, result.holes, records, "a", "params.args", {"command": "pytest -q"}, cat) == []
    assert creation.validate(result.loop, result.holes, records, tmp_path, catalog=cat) == []
    back = asyncio.run(creation.readback(source, result.loop, records, directory=tmp_path, holes=result.holes, catalog=cat))
    assert back["errors"] == []


def test_E01_script_hole_does_not_teach_command():
    hole = next(h for h in K.compile(check_design("script"), real_catalog()).holes if h["path"] == "params.args")
    assert "command" not in hole["hint"] and "command" not in hole["prefill"]
    assert "argv" in hole["hint"] and "node_file" in hole["hint"]


# ---- E-04 ----

def test_E04_payload_named_node_file_survives_compile_fill_validate_save(tmp_path, monkeypatch):
    """params_schema 声明字符串参数 node_file、值 illustration.svg：MCP 全流程通过，保存到别的目录后逐字不变；
    外层程序引用照旧重定位。"""
    import json
    from tests.interfaces.test_creation_audit import create, dump, program
    assets, out = tmp_path / "assets", tmp_path / "out"
    assets.mkdir(), out.mkdir()
    dump(assets / "report.node.yaml", program("report", {"node_file": {"type": "string"}}))
    monkeypatch.chdir(assets)
    source = spec(step("draw", "program", program={"node_file": "report.node.yaml"}))
    asyncio.run(create(source, out / "loop.json", {"params.args.node_file": "illustration.svg"}))
    params = json.loads((out / "loop.json").read_text())["nodes"]["draw"]["params"]
    assert params["args"] == {"node_file": "illustration.svg"}
    assert params["node_file"] == "../assets/report.node.yaml"
    record = json.loads((out / "loop.json.design.json").read_text())
    assert [r["value"] for r in record["holes"]] == ["illustration.svg"]


def test_E04_restart_when_program_is_relocated_on_save(tmp_path):
    """O2：a 目录的 loop 存到 b 目录，iteration.restart.when 里 {program} 规则的 node_file 改成相对 b 的 ../a/…，
    与 restart.from、exit 同一规则；规则里的 builtin 字符串原样保留。"""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    loop = {"nodes": {}, "iteration": {"restart": {
        "from": {"program": {"node_file": "seed.node.yaml"}},
        "when": ["builtin:stall 2", {"program": {"node_file": "drift.node.yaml", "args": {"node_file": "x.svg"}}}]}}}
    saved, _, _ = creation.relocate(loop, {"steps": []}, [], a, b)
    restart = saved["iteration"]["restart"]
    assert restart["when"][0] == "builtin:stall 2"
    assert restart["when"][1]["program"] == {"node_file": "../a/drift.node.yaml", "args": {"node_file": "x.svg"}}
    assert restart["from"]["program"]["node_file"] == "../a/seed.node.yaml"
    assert loop["iteration"]["restart"]["when"][1]["program"]["node_file"] == "drift.node.yaml"   # 原 loop 不被改


# ---- E-11 ----

def test_E11_program_step_idle_over_program_timeout_fails_validate(tmp_path):
    """绑定了自带时限（5 分钟）的程序：只写 idle=10m 编译通过（编译时不读程序文件），创建期 validate 按程序时限拒绝。"""
    from pulseloop.authoring import catalog as C
    from tests.interfaces.test_creation_audit import dump, program
    doc = program("p", {"x": {"type": "string"}})
    doc["timeout_seconds"] = 300
    dump(tmp_path / "p.node.yaml", doc)
    cat = real_catalog(C.scan_node_files(tmp_path))
    for idle, codes in (("10m", ["IDLE_OVER_TIMEOUT"]), ("4m", [])):
        result = K.compile(spec(step("a", "program", program={"node_file": "p.node.yaml"}, idle=idle)), cat)
        assert result.errors == []
        records = []
        assert creation.fill(result.loop, result.holes, records, "a", "params.args.x", "v", cat) == []
        assert [e["code"] for e in creation.validate(result.loop, result.holes, records, tmp_path, catalog=cat)] == codes

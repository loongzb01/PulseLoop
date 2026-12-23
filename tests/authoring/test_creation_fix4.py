"""I3/I5/I6/I8/I9/I11/I12/I13/I15 direct creation regressions (offline)."""
import ast
from copy import deepcopy
import json
from pathlib import Path
import re
import pytest
from pulseloop.authoring import catalog as C, compile as compiler, doctor, mutations as M, programs
from pulseloop.interfaces import commands, cli
from pulseloop.kernel import graph
from tests.authoring.test_compile import spec, step
from tests.authoring.test_doctor import CASES

pytestmark = pytest.mark.fast_contract

ROOT = Path(__file__).resolve().parents[2]
LEAF = {"node_id":"leaf", "command":{"argv":["python3","-c","print('{}')"]}, "input":"json_stdin", "output":"json_stdout", "timeout_seconds":5, "params_schema":{"type":"object"}, "output_schema":{"type":"object"}}

@pytest.mark.parametrize("schema,value", [
 ({"type":"object","properties":{"a":{"type":"string"},"b":{"type":"string"}},"additionalProperties":False,"maxProperties":1}, {"a":"yes"}),
 ({"type":"object","properties":{"a":False},"additionalProperties":False}, {}),
 ({"type":"object","properties":{"a":{"type":"string"},"b":{"type":"string"}},"additionalProperties":False,"const":{"a":"yes"}}, {"a":"yes"}),
 ({"type":"object","properties":{"a":{"type":"string"}},"additionalProperties":False,"minProperties":1}, {"a":"yes"}),
])
def test_i3_object_constraints_and_optional_properties_remain_one_hole(tmp_path, schema, value):
    (tmp_path/"p.node.yaml").write_text(json.dumps({**LEAF,"params_schema":schema}))
    cat = C.build({}, C.scan_node_files(tmp_path))
    co = compiler.compile(spec(step("p","program",program={"node_file":"p.node.yaml"})),cat)
    assert not co.errors
    assert [h["path"] for h in co.holes] == ["params.args"]
    assert not compiler.fill(co.loop,co.holes,"p","params.args",value,cat)
    assert not programs.check_loop(co.loop,tmp_path)
    if "const" in schema:
        assert compiler.fill(co.loop,co.holes,"p","params.args",{},cat)


def test_i3_required_bounds_still_validate_each_required_property(tmp_path):
    schema={"type":"object","properties":{"a":{"type":"integer","minimum":1}},"required":["a"],"additionalProperties":False}
    (tmp_path/"p.node.yaml").write_text(json.dumps({**LEAF,"params_schema":schema}))
    cat=C.build({},C.scan_node_files(tmp_path)); co=compiler.compile(spec(step("p","program",program={"node_file":"p.node.yaml"})),cat)
    assert [h["path"] for h in co.holes]==["params.args.a"]
    assert compiler.fill(co.loop,co.holes,"p","params.args.a",0,cat)
    assert not compiler.fill(co.loop,co.holes,"p","params.args.a",1,cat)


def test_i5_write_paths_fix_executes_with_real_parser_and_preserves_existing_paths():
    lp={"schema":"pulseloop.loop/2","name":"fix",**deepcopy(CASES["WRITE_PATHS_OUTSIDE"])}
    err=next(e for e in graph.check(lp) if e["code"]=="WRITE_PATHS_OUTSIDE")
    fix=doctor.translate(lp,err)["fix"]
    assert fix=="boundary --write-paths src/ etc/"
    assert commands.run(lp,fix)["ok"]
    assert M.validate(lp)["ok"]
    assert lp["boundary"]["write_paths"]==["src/","etc/"]

@pytest.mark.parametrize("shape",["broken_link","directory","read_failure"])
def test_i6_scan_skips_bad_paths_and_check_reports_node_file(tmp_path,monkeypatch,shape):
    p=tmp_path/"bad.node.yaml"
    if shape=="broken_link": p.symlink_to(tmp_path/"absent")
    elif shape=="directory": p.mkdir()
    else:
        p.write_text(json.dumps(LEAF)); original=Path.read_text
        def fail(path,*args,**kw):
            if path==p: raise OSError("synthetic read failure")
            return original(path,*args,**kw)
        monkeypatch.setattr(Path,"read_text",fail)
    scanned=C.scan_node_files(tmp_path)
    assert scanned==[] and len(scanned.skipped)==1 and str(p) in scanned.skipped[0]
    assert C.build({},scanned)["skipped"]==scanned.skipped
    assert programs.check({"node_file":p.name},tmp_path)[0]["code"]=="NODE_FILE"


def test_i8_catalog_matches_boundary_memory_and_stdout_contract():
    cat=C.build({"channels":[{"name":"stdout","help":"打印到标准输出"}]},[])
    assert "ask/judge/revert" not in C.render(cat,"commands")
    assert "ask/revert" in C.render(cat,"commands")
    assert "stderr" in C.render(cat,"design") and "CLI/MCP" in C.render(cat,"fill")
    assert "所有以它为重试目标的否决理由" in C.export_skill(cat)
    assert "feishu" not in C.export_skill(cat)


def test_i9_missing_kind_has_one_actionable_error_then_repair_succeeds():
    source=spec(step("a")); del source["steps"][0]["kind"]
    errors=compiler.compile(source,{}).errors
    assert len(errors)==1 and errors[0]["at"]=="/steps/0"
    assert "kind" in errors[0]["message"] and "agent/model/program/check/judge/gate/notify" in errors[0]["fix"]
    source["steps"][0]["kind"]="agent"
    assert not compiler.compile(source,{}).errors


def test_i11_notify_channel_uses_catalog_inventory():
    lp={"schema":"pulseloop.loop/2","name":"channels","nodes":{"n":{"kind":"notify","params":{"channel":"feishu","message":"done"}}},"edges":[]}
    errors=M.validate(lp)["errors"]
    assert any(e["code"]=="UNKNOWN_CHANNEL" and "stdout" in e["hint"] for e in errors)
    lp["nodes"]["n"]["params"]["channel"]="custom"
    assert M.validate(lp,channels=["custom"])["ok"]
    assert not M.validate(lp)["ok"]


def test_i13_programs_truncate_sorted_prefix_and_report_exact_omitted_count():
    programs_=[{"node_file":f"p{i:03}.node.yaml","description":"task","params":[],"params_schema":{},"output_fields":[]} for i in reversed(range(200))]
    cat=C.build({},programs_)
    for part in ("design","fill","commands"):
        text=C.render(cat,part)
        assert C.token_count(text)<=2000
        if part=="commands": continue # no programs are displayed in the command segment.
        names=re.findall(r"^program (p[0-9]+.node.yaml)",text,re.M)
        assert names==[f"p{i:03}.node.yaml" for i in range(len(names))]
        omitted=int(re.search(r"另有\s*(\d+)\s*个程序未列出",text).group(1))
        assert omitted==200-len(names)>0


def test_i15_direct_cli_judge_requires_read_only_same_as_pool():
    from pulseloop.interfaces.cli import _installed
    inst = deepcopy(_installed())
    inst["backends"].append({"name": "writeonly", "help": "", "models": ["m1"], "default_model": "m1", "read_only_capable": False})
    cat = C.build(inst, [])
    rejected = compiler.compile(spec(step("j", "judge", **{"with": {"backend": "writeonly"}})), cat)
    assert any(e["code"] == "READ_ONLY_REQUIRED" and "R63" in e["message"] and "codex" in e["fix"] for e in rejected.errors)
    assert not compiler.compile(spec(step("a", **{"with": {"backend": "writeonly"}})), cat).errors
    assert not compiler.compile(spec(step("j2", "judge", **{"with": {"backend": "dsh"}})), cat).errors

# I12 explicit instructional fixes: these require a user-selected kind, edge, or field.
def test_i12_enumerates_all_graph_codes_and_checks_actual_response_fixes(tmp_path, monkeypatch):
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "no-dsh")); monkeypatch.setenv("HOME", str(tmp_path / "home"))
    tree=ast.parse((ROOT/"src/pulseloop/kernel/graph.py").read_text())
    codes={n.args[0].value for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=="_err" and n.args and isinstance(n.args[0],ast.Constant)}
    fixtures=[{"schema":"pulseloop.loop/2","name":"coverage",**deepcopy(case)} for case in CASES.values()]
    prog={"kind":"program","timeout_seconds":5,"params":{"argv":["true"]}}
    fixtures += [
      {"schema":"pulseloop.loop/2","name":"coverage","nodes":{"a":{**deepcopy(prog),"params":{"argv":["true"],"output_schema":{"type":"array"}}}},"edges":[]},
      {"schema":"pulseloop.loop/2","name":"coverage","nodes":{"a":deepcopy(prog),"b":deepcopy(prog),"c":deepcopy(prog)},"edges":[{"from":"a","to":"b"},{"from":"a","to":"c","when":{"field":"x","equals":True}}]},
      {"schema":"pulseloop.loop/2","name":"coverage","nodes":{"src":deepcopy(prog),"fallback":deepcopy(prog),"use":{"kind":"notify","params":{"message":"{{inputs.src.value}}"}}},"edges":[{"from":"src","to":"use"},{"from":"src","to":"fallback","when":{"on_failure":True}},{"from":"fallback","to":"use"}]},
      {"schema":"pulseloop.loop/2","name":"coverage","nodes":{"start":deepcopy(prog),"src":deepcopy(prog),"use":{"kind":"notify","params":{"message":"{{inputs.src.value}}"}}},"edges":[{"from":"start","to":"src","when":{"field":"x","equals":True}},{"from":"start","to":"use","when":{"else":True}},{"from":"src","to":"use"}]},
    ]
    found={}
    for lp in fixtures:
        for e in graph.check(lp): found.setdefault(e["code"],(lp,e))
    # Newly added H-line BAD_RULE uses kernel's own fix and is captured from a real malformed rule.
    if "BAD_RULE" in codes:
        lp={"schema":"pulseloop.loop/2","name":"coverage","nodes":{"a":deepcopy(prog)},"edges":[],"iteration":{"exit":["builtin:bogus"]}}
        for e in graph.check(lp): found.setdefault(e["code"],(lp,e))
    assert codes<=found.keys(), f"Missing actual graph-code fixtures: {codes-found.keys()}"
    for code in sorted(codes):
        lp,e=found[code]; translated=doctor.translate(lp,e)
        assert translated["fix"].strip(),code
        outgoing=cli.purify({"errors":[translated],"next":[]},set(commands.specs()))["errors"][0]
        assert outgoing["fix"].strip(),(code,outgoing)
        current=deepcopy(lp)
        for command in outgoing["fix"].split("，再 "):
            name,kw=commands.parse(command)
            if name in {"catalog","explain"}:   # 只读查询由 cli/mcp 执行，不经 dispatch：E-10 起经真实 CLI 入口真跑
                from tests.authoring.test_doctor import _cli
                import shlex
                path=tmp_path/f"{code}.json"; path.write_text(json.dumps(current,ensure_ascii=False))
                answer=_cli(shlex.split(command)+["--loop",str(path)])
                assert answer["ok"] and json.loads(path.read_text())==current,(code,command,answer)
                continue
            response=commands.dispatch(current,name,kw)
            assert response["ok"],(code,outgoing,response)

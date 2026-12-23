"""I2/I4/I6/I7/I13/I14: exercise public MCP creation boundaries."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import pytest
from pulseloop.interfaces.mcp import PulseLoopMCP
from pulseloop.interfaces import creation, registry
from pulseloop.authoring import catalog as C
from tests.authoring.test_compile import spec, step
from tests.authoring.test_creation_fix4 import LEAF

async def call(server,name,**args):
    return json.loads((await server.call_tool(name,args))[0].text)

async def program_server(tmp_path,monkeypatch,timeout=None):
    monkeypatch.chdir(tmp_path)
    (tmp_path/"p.node.yaml").write_text(json.dumps(LEAF))
    server=PulseLoopMCP()
    source=spec(step("p","program",program={"node_file":"p.node.yaml"},**({"timeout":timeout} if timeout else {})))
    checked=await call(server,"design_check",draft=source)
    assert checked["ok"],checked
    confirmed=await call(server,"confirm_spec",digest=checked["result"]["digest"])
    for h in confirmed["result"]["holes"]:
        assert (await call(server,"fill",node=h["node"],path=h["path"],value=h["prefill"]))["ok"]
    assert (await call(server,"validate"))["ok"]
    return server

@pytest.mark.parametrize("changed,code",[("deleted","NODE_FILE"),("bad_yaml","NODE_FILE"),("network","NETWORK_CONFLICT")])
@pytest.mark.parametrize("at",["readback","save"])
def test_i2_readback_and_save_revalidate_external_program(tmp_path,monkeypatch,changed,code,at):
    async def run():
        server=await program_server(tmp_path,monkeypatch)
        if at=="save": assert (await call(server,"readback"))["ok"]
        path=tmp_path/"p.node.yaml"
        if changed=="deleted":path.unlink()
        elif changed=="bad_yaml":path.write_text("oops: [")
        else:path.write_text(json.dumps({**LEAF,"network":True}))
        target=tmp_path/"saved.json"
        response=await call(server,at,**({"path":str(target)} if at=="save" else {}))
        assert not response["ok"] and code in {e["code"] for e in response["errors"]}
        assert server.phase=="fill" and server.validated is None and server.readback_digest is None
        assert not target.exists() and not Path(str(target)+".design.json").exists()
    asyncio.run(run())


def test_i4_symlink_alias_preserves_local_name_priority_and_duplicate_roots(tmp_path,monkeypatch):
    monkeypatch.setenv("HOME",str(tmp_path/"home"))
    cwd=tmp_path/"cwd"; (cwd/"loops").mkdir(parents=True)
    env=tmp_path/"env";env.mkdir()
    lp={"schema":"pulseloop.loop/2","name":"same","nodes":{"n":{"kind":"notify","params":{"message":"done"}}},"edges":[]}
    (cwd/"loops/same.json").write_text(json.dumps(lp));(cwd/"loops/alias.json").symlink_to(cwd/"loops/same.json")
    (env/"same.json").write_text(json.dumps(lp))
    paths=registry.files(cwd,str(env)+":"+str(cwd/"loops"))
    assert paths.count(cwd/"loops/same.json")==1
    assert registry.resolve("same",cwd,str(env))==cwd/"loops/same.json"
    assert registry.resolve("alias",cwd,str(env))==cwd/"loops/alias.json"


@pytest.mark.parametrize("default",["fallback","",False,0])
def test_i7_required_variable_with_default_is_optional_in_prompt(tmp_path,monkeypatch,default):
    async def run():
        monkeypatch.chdir(tmp_path);(tmp_path/"loops").mkdir()
        lp={"schema":"pulseloop.loop/2","name":"defaults","vars":{"x":{"required":True,"default":default}},"nodes":{"n":{"kind":"notify","params":{"message":"{{vars.x}}"}}},"edges":[]}
        (tmp_path/"loops/defaults.json").write_text(json.dumps(lp))
        server=PulseLoopMCP()
        prompt=next(x for x in await server.list_prompts() if x.name=="run-defaults")
        assert not prompt.arguments[0].required
        assert (await server.get_prompt("run-defaults")).messages
    asyncio.run(run())

@pytest.mark.parametrize("shape",["broken_link","directory","large"])
def test_i6_i13_mcp_startup_survives_bad_paths_and_200_programs(tmp_path,monkeypatch,shape):
    monkeypatch.chdir(tmp_path)
    if shape=="broken_link":(tmp_path/"p.node.yaml").symlink_to(tmp_path/"absent")
    elif shape=="directory":(tmp_path/"p.node.yaml").mkdir()
    else:
        for i in range(200):(tmp_path/f"p{i}.node.yaml").write_text(json.dumps({**LEAF,"node_id":f"p{i}"}))
    server=PulseLoopMCP()
    for part in ("design","fill","commands"):
        assert C.token_count(C.render(server.catalog,part))<=2000
    assert server.instructions

@pytest.mark.parametrize("program,step_timeout,expected_source",[(1,"5s",True),(5,"5s",False),(5,None,True)])
def test_i14_readback_reports_effective_program_timeout(tmp_path,monkeypatch,program,step_timeout,expected_source):
    async def run():
        server=await program_server(tmp_path,monkeypatch,step_timeout)
        (tmp_path/"p.node.yaml").write_text(json.dumps({**LEAF,"timeout_seconds":program}))
        back=await call(server,"readback")
        assert back["ok"],back
        text="\n".join(back["result"]["explain"])
        assert ("来自程序定义" in text) is expected_source
        if expected_source: assert f"{program} 秒" in text
        if step_timeout: assert server.loop["nodes"]["p"]["timeout_seconds"]==int(step_timeout[:-1])
    asyncio.run(run())


def test_i11_mcp_validation_uses_current_catalog_channel_inventory(tmp_path,monkeypatch):
    async def run():
        monkeypatch.chdir(tmp_path)
        server=PulseLoopMCP()
        checked=await call(server,"design_check",draft=spec(step("n","notify")))
        confirmed=await call(server,"confirm_spec",digest=checked["result"]["digest"])
        for h in confirmed["result"]["holes"]:
            assert (await call(server,"fill",node=h["node"],path=h["path"],value=h["prefill"]))["ok"]
        server.catalog["installed"]["channels"]=[{"name":"custom","help":"fixture channel"}]
        server.loop["nodes"]["n"]["params"]["channel"]="custom"
        validated=await call(server,"validate")
        assert validated["ok"] and validated["summary"]["valid"]
        assert (await call(server,"readback"))["ok"]
        server.loop["nodes"]["n"]["params"]["channel"]="missing"
        rejected=await call(server,"validate")
        assert not rejected["ok"] and any(e["code"]=="UNKNOWN_CHANNEL" and "custom" in e["message"] for e in rejected["errors"])
    asyncio.run(run())


def test_public_doctor_fix_preserves_punctuation_in_write_paths(tmp_path, capsys):
    from pulseloop.interfaces import cli, commands

    path = "etc，超出archive/"
    loop = {
        "schema": "pulseloop.loop/2",
        "name": "fix",
        "nodes": {"a": {"kind": "agent", "params": {"task": "work", "write_paths": [path]}}},
        "edges": [],
        "boundary": {"write_paths": ["src/"]},
    }
    path_file = tmp_path / "loop.json"
    path_file.write_text(json.dumps(loop))
    assert cli.main(["validate", "--loop", str(path_file)]) == 1
    response = json.loads(capsys.readouterr().out)
    error = next(e for e in response["errors"] if e["code"] == "WRITE_PATHS_OUTSIDE")
    assert commands.run(loop, error["fix"])["ok"]
    assert loop["boundary"]["write_paths"] == ["src/", path]
    assert commands.run(loop, "validate")["ok"]


def test_public_add_kind_help_matches_runnable_contract():
    from pulseloop.interfaces import cli
    from pulseloop.kernel.types import Kind

    add = next(command for command in cli.all_commands() if command["name"] == "add")
    kind = next(arg for arg in add["args"] if arg["name"] == "kind")
    assert kind["help"] == "节点种类 " + "/".join(member.value for member in Kind)
    assert len(Kind) == 7


def test_public_doctor_queries_keep_choice_in_hint(tmp_path, capsys):
    from pulseloop.interfaces import cli, commands

    loop = {
        "schema": "pulseloop.loop/2",
        "name": "fix",
        "nodes": {"a": {"kind": "gate", "params": {"mode": "human"}}},
        "edges": [],
        "boundary": {"human_required_before": ["a", "ghost"]},
        "iteration": {"accept": {"judge": "a"}},
    }
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(loop))
    assert cli.main(["validate", "--loop", str(path)]) == 1
    errors = {error["code"]: error for error in json.loads(capsys.readouterr().out)["errors"]}
    for code, guidance in (("UNKNOWN_NODE", "已有节点"), ("NOT_JUDGE", "judge 节点")):
        error = errors[code]
        assert error["hint"] and guidance in error["hint"]
        command, args = commands.parse(error["fix"])
        assert (command, args) == ("catalog", {})
        assert cli.main([command, "--dir", str(tmp_path)]) == 0
        assert json.loads(capsys.readouterr().out)["ok"]
    assert json.loads(path.read_text()) == loop


def test_public_publish_gate_fix_uses_unoccupied_id(tmp_path, capsys):
    from pulseloop.interfaces import cli, commands

    original_ids = ("approve", "approve_publish", "finish")
    original_nodes = {
        node_id: {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["true"]}}
        for node_id in original_ids
    }
    loop = {
        "schema": "pulseloop.loop/2",
        "name": "fix",
        "nodes": {node_id: dict(node) for node_id, node in original_nodes.items()},
        "edges": [{"from": "approve", "to": "approve_publish"}, {"from": "approve_publish", "to": "finish"}],
        "publish": {"to": "main"},
    }
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(loop))
    assert cli.main(["validate", "--loop", str(path)]) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    assert [error["code"] for error in errors] == ["MISSING_GATE"]
    for step in errors[0]["fix"].split("，再 "):
        result = commands.run(loop, step)
        assert result["ok"], (step, result["errors"])
    assert {node_id: loop["nodes"][node_id] for node_id in original_ids} == original_nodes
    new_ids = loop["nodes"].keys() - original_nodes.keys()
    assert len(new_ids) == 1
    gate = loop["nodes"][new_ids.pop()]
    assert gate == {"kind": "gate", "params": {"mode": "human"}, "ends": "success"}
    path.write_text(json.dumps(loop))
    assert cli.main(["validate", "--loop", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]

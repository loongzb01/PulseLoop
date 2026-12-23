"""通过官方 SDK 内存传输验证 MCP 协议、创建闸与后台运行；不调用外部模型。"""
import asyncio
import copy
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.authoring import compile as compiler
from pulseloop.interfaces import cli as CLI, commands as K
from pulseloop.interfaces.mcp import ALIAS, CLI_ONLY, CLI_STRUCTURE, MCP_ONLY, MCP_TYPES, create_server
from pulseloop.kernel import types
from pulseloop.services.common import digest
from tests.services.services_helpers import repo  # noqa: F401

pytestmark = pytest.mark.fast_contract
DRAFT = {
    "schema":"pulseloop.design/1", "approve_before_publish":False,
    "goal":"确认 README", "verify":"",
    "steps":[{"id":"review","kind":"gate","does":"检查 README"}],
    "stop":{"rounds":1},"boundary":{"write":["README.md"],"network":False,"human_before":[]}}
FILL = {"node":"review","path":"params.prompt","value":"README 合格吗"}
ADD = {"kind": "gate", "id": "review", "params": {"mode": "human", "prompt": "README 合格吗"}}


async def call(session, tool_name, **args):
    result = await session.call_tool(tool_name, args)
    assert not result.isError, result
    assert len(result.content) == 1 and result.content[0].type == "text"
    response = json.loads(result.content[0].text)
    assert types.validate("response", response) == [], response
    return response


async def build(session):
    assert (await call(session, "init", name="readme"))["ok"]
    checked = await call(session, "design_check", draft=DRAFT)
    assert checked["result"]["errors"] == []
    assert (await call(session, "confirm_spec", digest=checked["result"]["digest"]))["ok"]
    assert (await call(session, "fill", **FILL))["ok"]


def test_tools_and_prompt_follow_ssot():
    async def check():
        server = create_server()
        assert isinstance(server, FastMCP)
        async with create_connected_server_and_client_session(server) as session:
            listed = {t.name: t for t in (await session.list_tools()).tools}
            for spec in CLI.all_commands():
                if spec["group"] != "authoring" and spec["name"] not in {"run", "resume", "inspect"}:
                    continue
                if spec["name"] in CLI_STRUCTURE:   # R2：结构命令只给 CLI，MCP 不注册
                    assert spec["name"] not in listed
                    continue
                tool = listed[spec["name"]]
                schema = tool.inputSchema
                args = [a for a in spec["args"] if a["name"] not in CLI_ONLY.get(spec["name"], ())]
                raw = [a["name"].lstrip("-").replace("-", "_") for a in args]
                keys = [ALIAS.get(k, k) for k in raw]
                # 只给 MCP 的参数（catalog 的 phase）追加在 SSOT 参数之后
                assert list(schema["properties"]) == keys + list(MCP_ONLY.get(spec["name"], {}))
                assert all(re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", k) for k in keys), keys  # 客户端会丢掉非 ASCII 参数名的工具
                assert schema["required"] == [k for k, a in zip(keys, args) if a["required"]]
                assert tool.description == spec["help"]
                assert schema["additionalProperties"] is False
                for key, rawkey, arg in zip(keys, raw, args):
                    prop = schema["properties"][key]
                    assert prop["description"] == arg["help"]
                    # F-14：MCP_TYPES 登记的选项（catalog 的 dir）按登记的类型，其余照 SSOT 规则
                    assert prop["type"] == MCP_TYPES.get(spec["name"], {}).get(key, {}).get("type", (
                        "object" if rawkey == "参数" else
                        ["string", "number", "boolean", "object", "array", "null"]
                        if arg["name"].startswith("--") or rawkey == "值" else "string"))
            assert {"design_check", "confirm_spec", "readback", "save", "simulate"} <= listed.keys()
            prompt = await session.get_prompt("create", {"description": "给仓库写 README"})
            assert prompt.messages[0].content.text == server.instructions + "\n用户想搭的 loop：\n给仓库写 README"
            assert "design_check" in prompt.messages[0].content.text
            assert "每轮只输出 JSON" not in prompt.messages[0].content.text
            assert "只能用目录里的命令创建" not in prompt.messages[0].content.text
            assert "fill(node,path,value)" in prompt.messages[0].content.text
            assert (await call(session, "validate", unexpected=True))["errors"][0]["code"] == "BAD_ARGS"
    asyncio.run(check())


def test_phase_rejections_and_design_digest(tmp_path):
    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            for name, args in [("confirm_spec", {"digest": "x"}),
                               ("readback", {}), ("save", {"path": str(tmp_path / "no.json")})]:
                out = await call(session, name, **args)
                assert not out["ok"] and out["errors"][0]["code"] == "PHASE"
                assert "先" in out["errors"][0]["message"]
            missing = await call(session, "design_check", draft={})
            assert missing["errors"] and server.spec is None
            draft = copy.deepcopy(DRAFT)
            draft["goal"] = {"value": "README", "assumed": True}
            checked = (await call(session, "design_check", draft=draft))["result"]
            # 2026-10-29 起摘要绑定设计稿、notes 与这次编出来的有效选择（结构、执行者、默认值、holes、确认表）
            compiled = compiler.compile(draft, server.catalog)
            canon = lambda obj: hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                                          separators=(",", ":")).encode()).hexdigest()[:12]
            expected = canon({"spec": draft, "notes": [], "loop": compiled.loop, "holes": compiled.holes,
                              "assumed": compiled.assumed, "lines": checked["lines"]})
            assert checked["digest"] == expected and "默认" in "".join(checked["lines"])
            bad = await call(session, "confirm_spec", digest="000000000000")
            assert not bad["ok"] and bad["errors"][0]["code"] == "DIGEST"
            legacy = await call(session, "confirm_spec", digest=canon({"spec": draft, "notes": []}))   # 旧口径只绑设计稿：拒绝
            assert not legacy["ok"] and legacy["errors"][0]["code"] == "DIGEST" and "旧口径" in legacy["errors"][0]["message"]
            assert (await call(session, "confirm_spec", digest=expected))["ok"]
            assert (await call(session, "readback"))["errors"][0]["code"] == "PHASE"
            assert not (await call(session, "validate"))["ok"]  # 空 loop 未过 validate
            assert (await call(session, "readback"))["errors"][0]["code"] == "PHASE"
            assert (await call(session, "fill", **FILL))["ok"]
            assert (await call(session, "validate"))["ok"]
            assert (await call(session, "save", path=str(tmp_path / "no.json")))["errors"][0]["code"] == "PHASE"
            assert not list(tmp_path.iterdir())
    asyncio.run(check())


def test_complete_flow_and_mutation_invalidates_readback(tmp_path):
    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            await build(session)
            assert (await call(session, "validate"))["ok"]
            explained = await call(session, "explain")
            readback = await call(session, "readback")
            assert readback["result"]["explain"] == explained["result"]["lines"]
            assert "review | params.prompt" in readback["result"]["lines"][0]
            assert readback["result"]["spec"] == DRAFT and "终点" in readback["result"]["requirements"]
            path = tmp_path / "loop with spaces.json"
            saved = await call(session, "save", path=str(path))
            assert saved["ok"] and server.phase == "saved"
            loop = json.loads(path.read_text())
            assert types.validate("loop", loop) == []
            assert json.loads(path.with_name(path.name + ".design.json").read_text()) == {
                "spec": DRAFT, "notes": [], "holes": [FILL], "loop_digest": digest(loop), "readback": True}
            changed = await call(session, "fill", node="review", path="params.prompt", value="修订的确认")
            assert changed["ok"] and server.phase == "fill"
            assert not (await call(session, "readback"))["ok"]
            assert not (await call(session, "save", path=str(path)))["ok"]
            assert (await call(session, "validate"))["ok"]
            assert (await call(session, "readback"))["ok"]
            assert (await call(session, "save", path=str(path), force=True))["ok"]   # 覆盖自己上次存的也要显式 force
            assert (await call(session, "simulate"))["ok"]
            before=copy.deepcopy(server.loop)
            for name,args in [('add',ADD),('remove',{'id':'review'}),('set',{'target':'review','path':'params.prompt','value':'bad'})]:
                denied=await call(session,name,**args)   # R2：结构命令不是 MCP 工具
                assert denied['errors'][0]['code']=='UNKNOWN_COMMAND'
            assert server.loop==before
            denied=await call(session,'fill',node='review',path='ends',value='failure')
            assert denied['errors'][0]['code']=='HOLE_ONLY' and server.loop==before
            revised=copy.deepcopy(DRAFT);revised['stop']['rounds']=2
            checked=await call(session,'revise_spec',draft=revised)
            assert checked['ok'] and server.phase=='design' and server.validated is None
            assert not (await call(session,'fill',**FILL))['ok']
            assert (await call(session,'confirm_spec',digest=checked['result']['digest']))['ok']
            assert server.loop['iteration']['max_rounds']==2 and server.loop['nodes']['review']['params']['prompt']=='修订的确认'
    asyncio.run(check())


def test_changed_design_requires_new_confirmation():
    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            await build(session)
            await call(session, "validate")
            await call(session, "readback")
            await call(session, "revise_spec", draft={})
            assert server.spec is None and server.validated is None and server.readback_digest is None
            assert not (await call(session, "fill", **FILL))["ok"]
    asyncio.run(check())


@pytest.mark.integration
def test_run_returns_early_and_inspect_resume_observe_it(tmp_path, repo):
    """wait=0：初始化完（第一条事件）就返回，独立运行器照跑；inspect/wait/resume 都只读日志。
    起跑即失败（不是 git 仓库）当场报 BAD_REPO，不留为放 runner.log 建的目录。"""
    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            await build(session)
            await call(session, "validate")
            await call(session, "readback")
            path = tmp_path / "loop.json"
            await call(session, "save", path=str(path))
            started = await asyncio.wait_for(call(session, "run", loop=str(path), repo=str(repo), wait=0), 10)
            assert started["ok"] and "warning" not in started["result"]
            assert started["result"]["status"] in ("running", "paused") and started["result"]["seq"] >= 1
            run_dir = started["result"]["run_dir"]
            waited = await call(session, "wait", run_dir=run_dir, wait=30)
            assert waited["result"]["status"] == "paused"
            inspected = await call(session, "inspect", run_dir=run_dir)
            assert inspected["result"]["status"] == "paused"
            assert inspected["result"]["summary"]["events"] > 0
            resumed = await call(session, "resume", run_dir=run_dir, action="approve",
                                 pause_seq=inspected["result"]["pause"]["seq"])
            assert resumed["ok"] and resumed["result"]["status"] == "success", resumed
            assert (await call(session, "inspect", run_dir=run_dir))["result"]["status"] == "success"
            plain = tmp_path / "plain"
            plain.mkdir()
            bad = await call(session, "run", loop=str(path), repo=str(plain), run_id="badgit", wait=0)
            assert not bad["ok"] and bad["errors"][0]["code"] == "BAD_REPO"
            assert list(plain.iterdir()) == []
    asyncio.run(check())


def test_cli_config_prompt_are_raw_and_bad_args_are_json():
    def command(*args):
        return subprocess.run([sys.executable, "-m", "pulseloop.interfaces.cli", "mcp", *args],
                              capture_output=True, text=True, timeout=15)
    for harness in ("codex", "claude", "cursor"):
        out = command("--print-config", harness)
        assert out.returncode == 0, out.stderr
        config = tomllib.loads(out.stdout) if harness == "codex" else json.loads(out.stdout)
        entry = config["mcp_servers" if harness == "codex" else "mcpServers"]["pulseloop"]
        assert Path(entry["command"]).is_file()
        assert entry["args"] == ["-m", "pulseloop.interfaces.cli", "mcp"]
        assert Path(entry["env"]["PYTHONPATH"]).is_dir()
    prompt = command("--print-prompt", "codex")
    assert prompt.returncode == 0 and prompt.stdout.startswith("---\n")
    assert "$ARGUMENTS" in prompt.stdout and "confirm_spec" in prompt.stdout
    bad = command("--print-config", "wrong")
    assert bad.returncode == 1 and json.loads(bad.stdout)["errors"][0]["code"] == "BAD_ARGS"


@pytest.mark.integration
def test_cli_run_prints_design_warning(tmp_path, repo, cli):
    loop = {}
    K.run(loop, "init legacy")
    K.run(loop, "add gate review --mode human --prompt 确认")
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps(loop))
    done = cli("run", "--loop", path, "--repo", repo)
    assert done.code == 0, done.json
    assert done.json["result"]["warning"] == "这个 loop 没走过设计和回读"
    assert "这个 loop 没走过设计和回读" in done.stderr


def test_save_without_path_lands_in_home_loops(tmp_path, monkeypatch):
    """harness 用户不一定给路径：默认存到 ~/.pulseloop/loops/<loop 名>.json（注册表按名字找得到），旁文件用完整文件名；
    不再落到服务当前目录 loops/。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            await build(session)
            assert (await call(session, "validate"))["ok"]
            assert (await call(session, "readback"))["ok"]
            saved = await call(session, "save")
            assert saved["ok"]
            home = tmp_path / "home" / ".pulseloop" / "loops"
            assert saved["result"]["loop_path"] == str((home / "readme.json").resolve())
            assert (home / "readme.json.design.json").exists() and not (tmp_path / "loops").exists()
            assert CLI.loop_path("readme") == home / "readme.json"   # 存完就能按名字解析
    asyncio.run(check())


def test_save_refuses_overwrite_without_force(tmp_path):
    """M1：save 默认不覆盖已存在文件（loop 与旁文件各验一次），force=true 才覆盖。"""
    async def check():
        server = create_server()
        schema = server.definitions["save"].inputSchema
        assert schema["properties"]["force"]["type"] == "boolean" and schema["required"] == []
        async with create_connected_server_and_client_session(server) as session:
            await build(session)
            await call(session, "validate")
            await call(session, "readback")
            target = tmp_path / "mine.json"
            target.write_text('{"do_not": "lose"}', encoding="utf-8")
            denied = await call(session, "save", path=str(target))
            assert not denied["ok"] and denied["errors"][0]["code"] == "FILE_EXISTS"
            assert "force=true" in denied["errors"][0]["message"]
            assert target.read_text(encoding="utf-8") == '{"do_not": "lose"}'
            assert not (tmp_path / "mine.json.design.json").exists()
            other = tmp_path / "other.json"
            (tmp_path / "other.json.design.json").write_text("{}", encoding="utf-8")
            denied = await call(session, "save", path=str(other))
            assert denied["errors"][0]["code"] == "FILE_EXISTS" and not other.exists()
            saved = await call(session, "save", path=str(target), force=True)
            assert saved["ok"] and json.loads(target.read_text(encoding="utf-8"))["name"] == "readme"
    asyncio.run(check())


def test_catalog_keeps_design_unless_dir_changes(tmp_path):
    """M2：设计段 catalog 是只读查询，dir 不变不清设计稿；dir 变了才清，并在 next 里说明。"""
    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            await call(session, "init", name="readme")
            checked = await call(session, "design_check", draft=DRAFT)
            same = await call(session, "catalog")
            assert same["ok"] and server.spec == DRAFT
            assert (await call(session, "confirm_spec", digest=checked["result"]["digest"]))["ok"]
    asyncio.run(check())

    async def changed():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            await call(session, "init", name="readme")
            checked = await call(session, "design_check", draft=DRAFT)
            out = await call(session, "catalog", dir=str(tmp_path))
            assert out["ok"] and server.spec is None and server.program_dir == tmp_path
            assert out["next"] and out["next"][0]["command"] == "design_check" and "已清空" in out["next"][0]["why"]
            phased = await call(session, "confirm_spec", digest=checked["result"]["digest"])
            assert phased["errors"][0]["code"] == "PHASE"
    asyncio.run(changed())


def test_saved_phase_starts_new_session(tmp_path):
    """M3：save 后 init 或 design_check 开新一段（清空 loop/spec/holes/fills）；FLOW 写明。"""
    async def check():
        server = create_server()
        assert "再建一个：init 或 design_check" in server.instructions
        async with create_connected_server_and_client_session(server) as session:
            await build(session)
            await call(session, "validate")
            await call(session, "readback")
            assert (await call(session, "save", path=str(tmp_path / "one.json")))["ok"]
            started = await call(session, "init", name="second")
            assert started["ok"] and server.phase == "design"
            assert server.spec is None and server.holes == [] and server.fills == []
            assert server.loop["name"] == "second" and server.loop["nodes"] == {}
            checked = await call(session, "design_check", draft=DRAFT)
            assert checked["ok"]
            assert (await call(session, "confirm_spec", digest=checked["result"]["digest"]))["ok"]
            assert (await call(session, "fill", **FILL))["ok"]
            assert (await call(session, "validate"))["ok"]
            assert (await call(session, "readback"))["ok"]
            assert (await call(session, "save", path=str(tmp_path / "two.json")))["ok"]
            # design_check 也能从 saved 开新段
            again = await call(session, "design_check", draft=DRAFT)
            assert again["ok"] and server.phase == "design"
            assert server.loop["nodes"] == {} and server.holes == [] and server.fills == []
    asyncio.run(check())


def test_design_phase_simulate_explain_need_compiled_loop():
    """M4：设计段（含 revise 回去后）没有编译产物，simulate/explain 报 PHASE，与全新进程同口径。"""
    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            for tool in ("simulate", "explain"):
                out = await call(session, tool)
                assert not out["ok"] and out["errors"][0]["code"] == "PHASE", tool
            await build(session)
            assert (await call(session, "validate"))["ok"]
            assert (await call(session, "simulate"))["ok"]
            assert (await call(session, "explain"))["ok"]
            assert (await call(session, "revise_spec", draft=DRAFT))["ok"]
            for tool in ("simulate", "explain"):
                out = await call(session, tool)
                assert out["errors"][0]["code"] == "PHASE", tool
    asyncio.run(check())


def test_init_template_rejected_in_design_phase():
    """M5：设计段 init 只命名；--template 拒收（设计稿决定结构，模板只供 CLI 直接搭）。"""
    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            denied = await call(session, "init", name="x", template="coding")
            assert not denied["ok"] and denied["errors"][0]["code"] == "BAD_ARGS"
            assert "模板" in denied["errors"][0]["message"]
            assert server.loop["name"] == "loop" and server.loop["nodes"] == {}
            assert (await call(session, "init", name="x"))["ok"] and server.loop["name"] == "x"
    asyncio.run(check())


def test_resume_prechecks_run_dir(tmp_path):
    """M6：resume 对坏 run_dir 当场报错，不先回 starting 把错误延迟到 inspect。"""
    async def check():
        server = create_server()
        async with create_connected_server_and_client_session(server) as session:
            missing = await call(session, "resume", run_dir=str(tmp_path / "nope"))
            assert not missing["ok"] and missing["errors"][0]["code"] == "RUN_DIR_MISSING"
            plain = tmp_path / "plain"
            plain.mkdir()
            empty = await call(session, "resume", run_dir=str(plain))
            assert empty["errors"][0]["code"] == "NOT_RUN_DIR"   # 三个必需文件一个都没有：不是 v2 运行目录（C6）
            (plain / "events.jsonl").write_text("{}\n")
            corrupt = await call(session, "resume", run_dir=str(plain))
            assert corrupt["errors"][0]["code"] == "RUN_DIR_CORRUPT"   # 只缺一部分：损坏
            assert server.runners == {}
    asyncio.run(check())


def test_catalog_follows_phase_and_phase_can_be_asked():
    """catalog 拆两段：设计段（init/design_check 阶段）返回设计段目录，确认编译后返回填空段目录；phase 可显式要另一段。
    服务指令带设计段目录，不再塞整份 JSON 目录。"""
    async def check():
        server = create_server()
        assert "本机设计段目录" in server.instructions and "设计段目录：写设计稿用" in server.instructions
        assert "填空段目录：" not in server.instructions and '"installed"' not in server.instructions
        async with create_connected_server_and_client_session(server) as session:
            await call(session, "init", name="readme")
            design = (await call(session, "catalog"))["result"]
            assert design["phase"] == "design" and design["text"].startswith("设计段目录")
            assert "设计稿字段" in design["text"] and "参task*" not in design["text"]
            await build(session)
            fill = (await call(session, "catalog"))["result"]
            assert fill["phase"] == "fill" and fill["text"].startswith("填空段目录")
            assert "参task*" in fill["text"] and "设计稿字段" not in fill["text"]
            asked = (await call(session, "catalog", phase="design"))["result"]
            assert asked == design and server.phase == "fill"  # 显式要设计段只是查询，不改阶段
            from pulseloop.authoring import catalog as C
            assert C.token_count(design["text"]) <= 2000 and C.token_count(fill["text"]) <= 2000
    asyncio.run(check())

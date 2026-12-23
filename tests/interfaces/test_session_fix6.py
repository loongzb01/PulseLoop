"""第六轮 P 线（session-fix6）回归：MCP 创建会话与确认表——重编后的回读、程序目录沿用、确认表内容与规范化、
MCP 摘要、catalog 参数类型、启动扫描次数、服务说明。全部走官方 SDK 内存传输或纯函数，不调用任何模型。"""
import asyncio
import copy
import json
import shutil
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.interfaces.creator import DESIGN_EXAMPLE
from pulseloop.interfaces.mcp import create_server
from pulseloop.kernel import types

pytestmark = pytest.mark.fast_contract
ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "tests/interfaces/fixtures/save_drift/programs/guard.node.yaml"
FREE = {"backend": "opencode", "model": "opencode/deepseek-v4.1-flash-free"}
CC = {"backend": "commandcode", "model": "deepseek/deepseek-v4.1-flash"}
EXECUTORS = {
    "schema": "pulseloop.executors/1",
    "subscriptions": {"zen-free": {"backend": "opencode", "models": ["opencode/*-free"], "cooldown": "30m"},
                      "cc": {"backend": "commandcode", "models": ["deepseek/*"], "cooldown": "1h"}},
    "pools": {"cheap": [FREE, CC]}}


def notify(*ids):
    """只有 notify 步骤的最小设计稿：不需要执行者、不碰文件。"""
    return {"schema": "pulseloop.design/1", "goal": "报告", "verify": "", "approve_before_publish": False,
            "steps": [{"id": i, "kind": "notify", "does": f"报告 {i}",
                       "on_fail": {"means": "没发出", "back_to": i, "max": 0, "exhausted": "failure"}} for i in ids],
            "stop": {"rounds": 1}, "boundary": {"write": ["README.md"], "network": False, "human_before": []}}


async def call(session, tool, **args):
    result = await session.call_tool(tool, args)
    assert not result.isError, result
    response = json.loads(result.content[0].text)
    assert types.validate("response", response) == [], response
    return response


def run(scenario, server=None):
    async def go():
        srv = server or create_server()
        async with create_connected_server_and_client_session(srv) as session:
            return await scenario(session, srv)
    return asyncio.run(go())


def checked(session, draft, notes=None):
    async def go():
        r = await call(session, "design_check", draft=draft, notes=notes or [])
        assert r["ok"], r
        return r["result"]
    return go()


@pytest.fixture
def pools_host(tmp_path, monkeypatch):
    config = tmp_path / "executors.json"
    config.write_text(json.dumps(EXECUTORS), encoding="utf-8")
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(config))
    monkeypatch.chdir(tmp_path)
    return config


# ---- E-07：对象键序不影响确认表与令牌，列表顺序照算 ----

def test_e07_object_key_order_keeps_lines_and_token(pools_host):
    """E-07：boundary、with、on_fail 的键序反转后 lines 与 digest 都不变。"""
    async def scenario(session, _):
        base = copy.deepcopy(DESIGN_EXAMPLE)
        a = await checked(session, base)
        flipped = copy.deepcopy(base)
        flipped["boundary"] = dict(reversed(flipped["boundary"].items()))
        for step in flipped["steps"]:
            step["on_fail"] = dict(reversed(step["on_fail"].items()))
            if "with" in step:
                step["with"] = dict(reversed(step["with"].items()))
        b = await checked(session, flipped)
        assert list(flipped["boundary"]) != list(base["boundary"])
        assert (a["lines"], a["digest"]) == (b["lines"], b["digest"])
    run(scenario)


def test_e07_list_order_still_counts(pools_host):
    """E-07：交换两条 notes、交换两个步骤、交换池成员，确认表与令牌照样变。"""
    async def scenario(session, _):
        notes = [{"at": "/goal", "text": "甲"}, {"at": "/verify", "text": "乙"}]
        a = await checked(session, notify("a", "b"), notes)
        b = await checked(session, notify("a", "b"), notes[::-1])
        c = await checked(session, notify("b", "a"), notes)
        assert a["lines"] != b["lines"] and a["digest"] != b["digest"]
        assert a["lines"] != c["lines"] and a["digest"] != c["digest"]
        pooled = copy.deepcopy(DESIGN_EXAMPLE)
        pooled["steps"][0]["with"] = {"pool": "cheap"}
        d = await checked(session, pooled)
        pools_host.write_text(json.dumps({**EXECUTORS, "pools": {"cheap": [CC, FREE]}}), encoding="utf-8")
        e = await checked(session, pooled)
        assert d["lines"] != e["lines"] and d["digest"] != e["digest"]
    run(scenario)


# ---- E-06：确认表的步骤行显示有效的可写范围、总时限、空闲时限 ----

def test_e06_write_timeout_idle_each_change_lines(pools_host):
    """E-06：分别改 step.write、timeout、idle，确认表都变；不改时 lines 与令牌稳定。"""
    async def scenario(session, _):
        base = copy.deepcopy(DESIGN_EXAMPLE)
        a = await checked(session, base)
        again = await checked(session, copy.deepcopy(base))
        assert (a["lines"], a["digest"]) == (again["lines"], again["digest"])
        row = next(l for l in a["lines"] if l.startswith("| engineer"))
        assert row.endswith("| 可写 边界内（calc.py、test_calc.py）；最长 4 小时，15 分钟无输出算卡死 |")
        seen = {tuple(a["lines"])}
        for key, value in (("write", ["calc.py"]), ("timeout", "2h"), ("idle", "3m")):
            edited = copy.deepcopy(base)
            edited["steps"][0][key] = value
            b = await checked(session, edited)
            assert b["lines"] != a["lines"] and b["digest"] != a["digest"], key
            seen.add(tuple(b["lines"]))
        assert len(seen) == 4
    run(scenario)


def test_e06_limits_match_runtime_node_context():
    """E-06：表里的有效时限与运行层 NodeContext 同一套规则（种类默认、显式值、judge 走 CLI 才有空闲默认）。"""
    from pulseloop.interfaces.creator import effective_limits
    from pulseloop.runtime.nodes.base import NodeContext
    nodes = [{"kind": "agent", "params": {"backend": "codex"}},
             {"kind": "agent", "params": {"backend": "codex"}, "timeout_seconds": 600},
             {"kind": "agent", "params": {"backend": "codex"}, "idle_timeout_seconds": 60},
             {"kind": "judge", "params": {"backend": "claude"}},
             {"kind": "judge", "params": {"provider": "deepseek"}},
             {"kind": "check", "params": {"provider": "tests"}},
             {"kind": "program", "params": {"argv": ["true"]}, "timeout_seconds": 90},
             {"kind": "model", "params": {"provider": "deepseek"}},
             {"kind": "notify", "params": {"channel": "stdout"}}]
    for nd in nodes:
        ctx = NodeContext({"nodes": {"n": nd}}, "n", nd, 1, nd["params"], {}, {}, "", ".", ".", ".")
        assert effective_limits(nd, None)[:2] == (ctx.timeout, ctx.idle_timeout), nd
    program = {"kind": "program", "params": {"node_file": "guard.node.yaml"}}
    assert effective_limits(program, {"timeout_seconds": 300, "idle_timeout_seconds": 300}) == (300, 300, True)
    assert effective_limits({**program, "timeout_seconds": 60}, {"timeout_seconds": 300}) == (60, 60, False)
    assert effective_limits(program, None) == (None, None, False)


def test_e06_program_defined_limit_in_table_and_edit_is_not_compiler_bug(tmp_path, monkeypatch):
    """E-06：程序自带的 5 分钟时限进确认表；design_check 之后改程序文件的时限，confirm_spec 退回设计段（SPEC_STALE），
    不是 COMPILER_BUG。"""
    folder = tmp_path / "programs"
    folder.mkdir()
    shutil.copyfile(GUARD, folder / "guard.node.yaml")
    monkeypatch.chdir(tmp_path)
    draft = notify("a")
    draft["steps"][0].update(kind="program", program={"node_file": "guard.node.yaml"})

    async def scenario(session, server):
        assert (await call(session, "catalog", dir=str(folder)))["ok"]
        a = await checked(session, draft)
        row = next(l for l in a["lines"] if l.startswith("| a "))
        assert "最长 5 分钟（来自程序定义），5 分钟无输出算卡死" in row
        text = (folder / "guard.node.yaml").read_text(encoding="utf-8")
        (folder / "guard.node.yaml").write_text(text.replace("timeout_seconds: 300", "timeout_seconds: 120"), encoding="utf-8")
        r = await call(session, "confirm_spec", digest=a["digest"])
        assert not r["ok"] and r["errors"][0]["code"] == "SPEC_STALE", r
        assert server.phase == "design"
        b = await checked(session, draft)
        assert "最长 2 分钟（来自程序定义）" in next(l for l in b["lines"] if l.startswith("| a "))
        assert (await call(session, "confirm_spec", digest=b["digest"]))["ok"]
    run(scenario)


# ---- E-02：同会话重编本会话保存的文件后，回读反映磁盘上的新产物 ----

def pooled_draft(*, program=False):
    draft = notify("w")
    draft["steps"][0].update(kind="agent", does="改 README", **{"with": {"pool": "cheap"}})
    if program:
        draft["steps"].insert(0, {"id": "g", "kind": "program", "does": "守卫", "program": {"node_file": "guard.node.yaml"},
                                  "on_fail": {"means": "守卫不过", "back_to": "g", "max": 0, "exhausted": "failure"}})
    return draft


async def build_and_save(session, draft, path):
    a = await checked(session, draft)
    b = await call(session, "confirm_spec", digest=a["digest"])
    assert b["ok"], b
    for h in b["result"]["holes"]:
        value = {"repro": "test_sample.py"} if h["node"] == "g" else h["prefill"]
        assert (await call(session, "fill", node=h["node"], path=h["path"], value=value))["ok"]
    assert (await call(session, "validate"))["ok"]
    assert (await call(session, "readback"))["ok"]
    saved = await call(session, "save", path=str(path))
    assert saved["ok"], saved


def first_member(lines):
    return next(l for l in lines if "执行者池 cheap" in l).split("做：")[0]


def test_e02_recompile_own_saved_file_refreshes_readback(pools_host, tmp_path):
    """E-02：save 后改池成员顺序再 recompile 同一文件：readback 念的首选执行者与磁盘文件的 explain 一致。"""
    from pulseloop.services.explain import explain
    target = tmp_path / "saved" / "demo.json"
    target.parent.mkdir()

    async def scenario(session, server):
        await build_and_save(session, pooled_draft(), target)
        before = first_member((await call(session, "readback"))["result"]["explain"])
        pools_host.write_text(json.dumps({**EXECUTORS, "pools": {"cheap": [CC, FREE]}}), encoding="utf-8")
        z = await call(session, "recompile", loop=str(target))
        assert z["ok"] and z["result"]["changed"], z
        assert z["next"][0]["command"] == "readback"
        back = await call(session, "readback")
        assert back["ok"] and back["result"]["phase"] == "saved", back
        disk = (await explain(json.loads(target.read_text()), program_dir=target.parent)).data["lines"]
        assert first_member(back["result"]["explain"]) == first_member(disk) != before
        assert "commandcode" in first_member(back["result"]["explain"])
        assert server.loop == json.loads(target.read_text())
    run(scenario)


def test_e02_relocated_programs_survive_refresh(pools_host, tmp_path):
    """E-02：程序目录与保存目录不同（保存时程序引用重定位）：刷新后会话仍按程序目录拼写，validate/readback 照常过。"""
    folder = tmp_path / "programs"
    folder.mkdir()
    shutil.copyfile(GUARD, folder / "guard.node.yaml")
    target = tmp_path / "elsewhere" / "demo.json"
    target.parent.mkdir()

    async def scenario(session, server):
        assert (await call(session, "catalog", dir=str(folder)))["ok"]
        await build_and_save(session, pooled_draft(program=True), target)
        on_disk = json.loads(target.read_text())["nodes"]["g"]["params"]["node_file"]
        assert on_disk == "../programs/guard.node.yaml"
        pools_host.write_text(json.dumps({**EXECUTORS, "pools": {"cheap": [CC, FREE]}}), encoding="utf-8")
        z = await call(session, "recompile", loop=str(target))
        assert z["ok"] and z["result"]["changed"] and z["next"][0]["command"] == "readback", z
        assert server.loop["nodes"]["g"]["params"]["node_file"] == "guard.node.yaml"
        assert server.loop["nodes"]["w"]["params"]["executors"][0] == CC
        assert (await call(session, "validate"))["ok"]
        back = await call(session, "readback")
        assert back["ok"] and "commandcode" in first_member(back["result"]["explain"]), back
    run(scenario)


def test_e02_other_files_and_foreign_edits_leave_session_alone(pools_host, tmp_path):
    """E-02：重编别的文件、或本段保存的文件已被别人改写过，都不动会话。"""
    mine, other = tmp_path / "mine.json", tmp_path / "other.json"

    async def scenario(session, server):
        # 先在另一个服务里存好 other.json
        await build_and_save(session, pooled_draft(), other)
        assert (await call(session, "design_check", draft=pooled_draft()))["ok"]   # 开新一段
        assert server.saved is None
        await build_and_save(session, pooled_draft(), mine)
        kept = copy.deepcopy(server.loop)
        pools_host.write_text(json.dumps({**EXECUTORS, "pools": {"cheap": [CC, FREE]}}), encoding="utf-8")
        z = await call(session, "recompile", loop=str(other))
        assert z["ok"] and z["result"]["changed"] and z["next"][0]["command"] != "readback"
        assert server.loop == kept
        # 本段保存的文件被别人改写（换了名字）：重编它也不把别人的产物套进会话
        foreign = json.loads(mine.read_text())
        foreign["title"] = "别人改过"
        mine.write_text(json.dumps(foreign, ensure_ascii=False), encoding="utf-8")
        z = await call(session, "recompile", loop=str(mine))
        assert z["ok"] and z["result"]["changed"] and z["next"][0]["command"] != "readback", z
        assert server.loop == kept and server.phase == "saved"
    run(scenario)


def test_e02_refresh_that_cannot_be_applied_opens_new_segment(pools_host, tmp_path, monkeypatch):
    """E-02：重编后的产物套不回会话（核对不过）时不留旧 loop 冒充：开新一段，next 要求重新 design_check。"""
    from pulseloop.interfaces import creation
    target = tmp_path / "demo.json"

    async def scenario(session, server):
        await build_and_save(session, pooled_draft(), target)
        pools_host.write_text(json.dumps({**EXECUTORS, "pools": {"cheap": [CC, FREE]}}), encoding="utf-8")
        relocate = creation.relocate

        def broken(*args):   # 换回会话拼写时产物被改坏：核对必须拦住，而不是照单全收
            loop, spec, fills = relocate(*args)
            loop["nodes"]["w"]["kind"] = "judge"
            return loop, spec, fills
        monkeypatch.setattr(creation, "relocate", broken)
        z = await call(session, "recompile", loop=str(target))
        assert z["ok"] and z["next"][0]["command"] == "design_check" and "套不回" in z["next"][0]["why"], z
        assert server.phase == "design" and server.spec is None and server.saved is None
        assert (await call(session, "readback"))["errors"][0]["code"] == "PHASE"
    run(scenario)


# ---- E-05：各入口沿用会话选定的程序目录；无参查询不清空已检查的设计 ----

@pytest.fixture
def program_dir(tmp_path, monkeypatch):
    folder = tmp_path / "programs"
    folder.mkdir()
    shutil.copyfile(GUARD, folder / "guard.node.yaml")
    monkeypatch.chdir(tmp_path)   # 服务当前目录里没有 guard
    return folder


def guard_draft():
    draft = notify("a")
    draft["steps"][0].update(kind="program", does="守卫", program={"node_file": "guard.node.yaml"})
    return draft


def test_e05_no_arg_catalog_keeps_selected_dir_and_digest(program_dir):
    """E-05：设计段无参 catalog 不清空已检查的稿、不切回 cwd，digest 仍能 confirm；填空段无参 catalog 仍列出该目录的程序。"""
    async def scenario(session, server):
        assert (await call(session, "catalog", dir=str(program_dir)))["ok"]
        a = await checked(session, guard_draft())
        listing = await call(session, "catalog")
        assert listing["ok"] and "guard.node.yaml" in listing["result"]["text"]
        assert not any(n["command"] == "design_check" for n in listing["next"])
        assert server.spec is not None and server.program_dir == program_dir.resolve()
        assert (await call(session, "confirm_spec", digest=a["digest"]))["ok"]
        fill = await call(session, "catalog")
        assert fill["result"]["phase"] == "fill" and "guard.node.yaml" in fill["result"]["text"]
        assert server.program_dir == program_dir.resolve()
    run(scenario)


def test_e05_explicit_other_dir_still_switches_in_design(program_dir, tmp_path):
    """E-05：设计段显式给另一个目录才切换，已检查的稿清空并要求重新确认。"""
    other = tmp_path / "other"
    other.mkdir()

    async def scenario(session, server):
        assert (await call(session, "catalog", dir=str(program_dir)))["ok"]
        await checked(session, guard_draft())
        r = await call(session, "catalog", dir=str(other))
        assert r["ok"] and r["next"][-1]["command"] == "design_check"
        assert server.spec is None and server.program_dir == other.resolve()
    run(scenario)


def test_e05_confirm_explain_readback_agree_on_program_limit(program_dir):
    """E-05：confirm_spec、explain、readback 对同一程序给出相同的 5 分钟时限。"""
    async def scenario(session, _):
        assert (await call(session, "catalog", dir=str(program_dir)))["ok"]
        a = await checked(session, guard_draft())
        confirmed = await call(session, "confirm_spec", digest=a["digest"])
        hole = confirmed["result"]["holes"][0]
        assert (await call(session, "fill", node="a", path=hole["path"], value={"repro": "test_sample.py"}))["ok"]
        assert (await call(session, "validate"))["ok"]
        back = await call(session, "readback")
        shown = await call(session, "explain")
        lines = [next(l for l in ls if "guard.node.yaml" in l)
                 for ls in (confirmed["result"]["explain"], shown["result"]["lines"], back["result"]["explain"])]
        assert len(set(lines)) == 1 and "最长跑 5 分钟（来自程序定义）" in lines[0], lines
    run(scenario)


def test_e05_embedded_creator_skeleton_explain_uses_program_dir(program_dir):
    """E-05：内嵌 creator 的骨架解释（交给填空段的 explain）同样按程序目录读程序时限。"""
    from pulseloop.authoring import catalog as C
    from pulseloop.interfaces import creation, creator
    from tests.interfaces.test_creator import INSTALLED, Scripted, build, design
    cat = C.build(INSTALLED, C.scan_node_files(program_dir))
    holes = creation.design_check(guard_draft(), cat, program_dir).holes
    fills = [{"node": h["node"], "path": h["path"], "value": {"repro": "test_sample.py"}} for h in holes]
    model = Scripted([design(guard_draft()), build(fills, done=True)])
    out = asyncio.run(creator.create("守卫", model_client=model, catalog=cat, env={}, program_dir=program_dir))
    assert out.ok, out.reason
    skeleton = json.loads(model.calls[1]["prompt"].split("\n", 1)[0])["explain"]
    assert any("guard.node.yaml" in l and "最长跑 5 分钟（来自程序定义）" in l for l in skeleton), skeleton


# ---- F-14：catalog 的 dir 在对外 schema 里是字符串，非字符串报 BAD_ARGS ----

def test_f14_catalog_dir_must_be_string(program_dir):
    """F-14：dir=-1、dir={} 都是 BAD_ARGS（不进路径处理、不回退 cwd）；不传 dir 用默认；合法路径照旧。"""
    async def scenario(session, server):
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert tools["catalog"].inputSchema["properties"]["dir"]["type"] == "string"
        for bad in (-1, {}, [], True):
            r = await call(session, "catalog", dir=bad)
            assert not r["ok"] and r["errors"][0]["code"] == "BAD_ARGS", (bad, r)
        assert server.program_dir == program_dir.parent.resolve()
        assert (await call(session, "catalog"))["ok"]
        r = await call(session, "catalog", dir=str(program_dir))
        assert r["ok"] and "guard.node.yaml" in r["result"]["text"] and server.program_dir == program_dir.resolve()
        # 执行层自己也拦：绕过对外 schema 直接进 execute 的非字符串同样 BAD_ARGS
        direct = await server.execute("catalog", {"dir": -1})
        assert direct["errors"][0]["code"] == "BAD_ARGS"
    run(scenario)


# ---- E-08a：MCP 的摘要纳入本阶段的校验结果 ----

def test_e08a_validate_summary_follows_pending_holes(tmp_path, monkeypatch):
    """E-08a：必填洞没填时 validate 同一响应 ok=false、HOLE_REQUIRED、summary.valid=false；填完之后都为 true。
    中间的 fill/explain 响应的摘要也一样跟着洞走。"""
    monkeypatch.chdir(tmp_path)

    async def scenario(session, _):
        a = await checked(session, notify("a"))
        confirmed = await call(session, "confirm_spec", digest=a["digest"])
        assert confirmed["ok"] and confirmed["summary"]["valid"] is False
        pending = await call(session, "validate")
        assert not pending["ok"] and [e["code"] for e in pending["errors"]] == ["HOLE_REQUIRED"]
        assert pending["summary"]["valid"] is False
        assert (await call(session, "explain"))["summary"]["valid"] is False
        filled = await call(session, "fill", node="a", path="params.message", value="report")
        assert filled["ok"] and filled["summary"]["valid"] is True
        done = await call(session, "validate")
        assert done["ok"] and done["summary"]["valid"] is True
    run(scenario)


# ---- E-16：服务启动只扫一遍程序目录 ----

def test_e16_startup_scans_program_dir_once(program_dir, monkeypatch):
    """E-16：启动时服务说明用会话刚建好的目录生成，scan_node_files 只调一次；说明文本与现扫一遍生成的逐字相同。"""
    from pulseloop.authoring import catalog as C
    from pulseloop.interfaces import mcp
    shutil.copyfile(GUARD, program_dir.parent / "guard.node.yaml")   # cwd 里有一个程序，说明里要列出它
    calls = []
    scan = C.scan_node_files

    def counted(directory):
        calls.append(Path(directory).resolve())
        return scan(directory)
    monkeypatch.setattr(C, "scan_node_files", counted)
    server = create_server()
    assert calls == [program_dir.parent.resolve()]
    assert "guard.node.yaml" in server.instructions
    assert server.instructions == mcp.instructions()   # 不给 catalog 时现扫当前目录，文本相同
    assert len(calls) == 2


# ---- F-越界：服务说明如实写 design_check 返回什么 ----

def test_f_overreach_flow_describes_design_check_result(tmp_path, monkeypatch):
    """F-越界：说明写 design_check 返回 errors、lines、digest、phase，完整 schema 在 design_schema；与实际返回的键一致。"""
    monkeypatch.chdir(tmp_path)

    async def scenario(session, server):
        assert "返回 schema 和 compile errors" not in server.instructions
        assert "design_check 通过时返回 errors=[]、lines（给人看的确认表）、digest、phase" in server.instructions
        assert "完整 schema 在 design_schema" in server.instructions
        ok = await call(session, "design_check", draft=notify("a"))
        assert set(ok["result"]) == {"errors", "lines", "digest", "phase"}
        bad = await call(session, "design_check", draft={"schema": "pulseloop.design/1"})
        assert not bad["ok"] and bad["errors"] and bad["result"] is None
        assert "schema" in (await call(session, "design_schema"))["result"]
    run(scenario)

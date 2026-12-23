"""mcp-cli-fix：bughunt2-refix 报告 N1–N12（MCP）与 C1–C4、C7–C9、C11（CLI）的复现改写成的回归，另加 recompile。"""
import asyncio
import fcntl
import json
import os
import re
import shlex
import shutil
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.authoring import compile as compiler
from pulseloop.interfaces import cli as C
from pulseloop.interfaces.mcp import create_server
from pulseloop.kernel.store import Store
from pulseloop.services.common import digest
from tests.interfaces.test_cli import ok
from tests.interfaces.test_mcp import DRAFT, FILL, build, call
from tests.services.services_helpers import repo  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
PROG = {"node_id": "demo", "command": {"argv": ["python3", "demo.py"]}, "input": "json_stdin", "output": "json_stdout",
        "timeout_seconds": 5, "output_schema": {"type": "object"},
        "params_schema": {"type": "object", "additionalProperties": False, "properties": {}}}
PDRAFT = {**DRAFT, "steps": [{"id": "p", "kind": "program", "does": "跑程序",
                              "on_fail": {"means": "失败", "back_to": "p", "max": 0, "exhausted": "failure"},
                              "program": {"node_file": "demo.node.yaml"}}]}


def code(resp):
    return resp["errors"][0]["code"] if resp["errors"] else "OK"


def session(check):
    async def main():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            await check(server, s)
    asyncio.run(main())


async def finish(s, draft=DRAFT, save=None):
    checked = await call(s, "design_check", draft=draft)
    assert checked["ok"], checked
    confirmed = await call(s, "confirm_spec", digest=checked["result"]["digest"])
    assert confirmed["ok"], confirmed
    for hole in confirmed["result"]["holes"]:
        value = FILL["value"] if (hole["node"], hole["path"]) == (FILL["node"], FILL["path"]) else hole.get("prefill")
        assert (await call(s, "fill", node=hole["node"], path=hole["path"], value=value))["ok"]
    assert (await call(s, "validate"))["ok"]
    assert (await call(s, "readback"))["ok"]
    return await call(s, "save", **(save or {}))


async def paused(server, s, tmp_path, repo):
    saved = await finish(s, save={"path": str(tmp_path / "loop.json")})
    assert saved["ok"], saved
    started = await call(s, "run", loop=str(tmp_path / "loop.json"), repo=str(repo), run_id="r1")
    key = started["result"]["run_dir"]   # run 等到停点才返回（独立运行器照跑）
    seen = await call(s, "inspect", run_dir=key)
    assert seen["result"]["status"] == "paused", seen
    return key, seen["result"]["pause"]["seq"]


# ---------------- MCP ----------------

@pytest.mark.fast_contract
def test_confirm_spec_with_vanished_program_returns_to_design(tmp_path, monkeypatch):
    """N1：design_check 后程序被删、同目录 catalog 刷新，confirm_spec 得 PROGRAM_UNAVAILABLE 回设计段，不判 COMPILER_BUG。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "demo.node.yaml").write_text(json.dumps(PROG))

    async def check(server, s):
        checked = await call(s, "design_check", draft=PDRAFT)
        (tmp_path / "demo.node.yaml").unlink()
        await call(s, "catalog")
        out = await call(s, "confirm_spec", digest=checked["result"]["digest"])
        assert code(out) == "PROGRAM_UNAVAILABLE" and "demo.node.yaml" in out["errors"][0]["message"]
        assert out["errors"][0]["fix"] == "design_check"
        assert server.phase == "design" and server.spec is None
        assert (await call(s, "design_check", draft=DRAFT))["ok"]   # 会话没被停死
    session(check)


@pytest.mark.integration
def test_stale_answer_rejected_then_inspect_reads_run_dir(tmp_path, repo, monkeypatch):
    """N2：过期 seq 的 resume 当场 STALE_ANSWER、不起运行器；inspect 只读运行目录（运行器在独立进程，不缓存结果）。"""
    async def check(server, s):
        key, seq = await paused(server, s, tmp_path, repo)
        assert key not in server.runners
        from pulseloop.services import detach
        monkeypatch.setattr(detach, "spawn", lambda *a, **kw: pytest.fail("过期回答不得起运行器"))
        stale = await call(s, "resume", run_dir=key, action="approve", pause_seq=seq + 1)
        assert code(stale) == "STALE_ANSWER" and key not in server.runners
        for _ in range(2):
            seen = await call(s, "inspect", run_dir=key)
            assert seen["ok"] and seen["result"]["status"] == "paused" and seen["result"]["pause"]["seq"] == seq
    session(check)


@pytest.mark.integration
def test_resume_bad_inputs_rejected_on_the_spot(tmp_path, repo):
    """N9：日志损坏、被别的进程锁住、非法 action 当场拒绝，不回 starting；N7：初始化残留与 CLI 同为 RUN_DIR_UNINITIALIZED。"""
    async def check(server, s):
        key, seq = await paused(server, s, tmp_path, repo)
        bad = tmp_path / "bad_events"
        shutil.copytree(key, bad, symlinks=True)
        lines = (bad / "events.jsonl").read_text().splitlines(True)
        (bad / "events.jsonl").write_text("".join([lines[0], "{not json\n", *lines[1:]]))
        assert code(await call(s, "resume", run_dir=str(bad), action="approve")) == "RUN_DIR_CORRUPT"
        fd = os.open(Path(key) / ".lock", os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = await call(s, "resume", run_dir=key, action="approve", pause_seq=seq)
            assert code(locked) == "RUN_DIR_LOCKED"
        finally:
            os.close(fd)
        assert code(await call(s, "resume", run_dir=key, action="bogus")) == "BAD_ANSWER"
        assert str(bad.resolve()) not in server.runners   # 坏输入都在起运行器之前拒绝
        assert (await call(s, "inspect", run_dir=key))["result"]["status"] == "paused"
    session(check)


@pytest.mark.fast_contract
def test_resume_uninitialized_run_dir_matches_cli(tmp_path, cli):
    """N7：run 初始化中途崩溃的残留（日志为空），MCP resume 与 CLI 同码 RUN_DIR_UNINITIALIZED。"""
    loop = {"schema": "pulseloop.loop/2", "name": "readme", "nodes": {}, "edges": []}
    store = Store.create(tmp_path / "root", loop, "u1")
    (store.dir / "origin.json").write_text(json.dumps({"loop_path": str(tmp_path / "loop.json"), "repo": str(tmp_path)}))
    run_dir = store.dir
    store.close()

    async def check(server, s):
        out = await call(s, "resume", run_dir=str(run_dir))
        assert code(out) == "RUN_DIR_UNINITIALIZED" and server.runners == {}
    session(check)
    assert ok(cli("resume", run_dir), 1)["errors"][0]["code"] == "RUN_DIR_UNINITIALIZED"


@pytest.mark.fast_contract
def test_readback_after_save_keeps_saved(tmp_path):
    """N3：save 后再 readback 只是回显，不撤销 saved；init 与 design_check 仍能开新段。"""
    async def check(server, s):
        assert (await finish(s, save={"path": str(tmp_path / "one.json")}))["ok"]
        assert (await call(s, "readback"))["ok"] and server.phase == "saved"
        assert (await call(s, "init", name="second"))["ok"] and server.loop["name"] == "second"
        assert (await call(s, "design_check", draft=DRAFT))["ok"]
    session(check)


@pytest.mark.fast_contract
def test_save_directory_or_trailing_slash_is_bad_path(tmp_path, monkeypatch):
    """N4/N6：path 是目录或带尾斜杠先判 BAD_PATH（不提示 force）；默认目录 ~/.pulseloop/loops 被占成文件时
    默认 save 报 BAD_PATH 而非权限。HOME 指向临时目录，不碰真实 ~/.pulseloop。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    default = tmp_path / "home" / ".pulseloop" / "loops"

    async def check(server, s):
        assert (await finish(s))["ok"] and (default / "loop.json").is_file()   # 默认存到 ~/.pulseloop/loops/
        (tmp_path / "loops").mkdir()
        for args in ({"path": "loops"}, {"path": "loops", "force": True}, {"path": "."}, {"path": "loops/"}):
            out = await call(s, "save", **args)
            assert code(out) == "BAD_PATH" and "force" not in out["errors"][0]["message"], (args, out)
        assert (tmp_path / "loops").is_dir() and not (tmp_path / "loops.design.json").exists()
        (tmp_path / "x.json.design.json").mkdir()
        assert code(await call(s, "save", path="x.json")) == "BAD_PATH" and not (tmp_path / "x.json").exists()
        shutil.rmtree(default)
        default.write_text("占位")
        out = await call(s, "save", force=True)
        assert code(out) == "BAD_PATH" and "不是目录" in out["errors"][0]["message"]
    session(check)


@pytest.mark.fast_contract
def test_new_segment_resets_program_dir_to_cwd(tmp_path, monkeypatch):
    """N5：开新段时 program_dir 与 catalog 一并回到 cwd，第二个 loop 不静默绑到上一段的程序目录。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "assets").mkdir()
    (tmp_path / "demo.node.yaml").write_text(json.dumps({**PROG, "command": {"argv": ["python3", "w.py"]}}))
    (tmp_path / "assets" / "demo.node.yaml").write_text(json.dumps({**PROG, "command": {"argv": ["python3", "a.py"]}}))

    async def check(server, s):
        await call(s, "init", name="one")
        await call(s, "catalog", dir=str(tmp_path / "assets"))
        assert (await finish(s, PDRAFT, {"path": str(tmp_path / "out" / "one.json")}))["ok"]
        await call(s, "init", name="two")
        assert server.program_dir == tmp_path.resolve()
        assert (await finish(s, PDRAFT, {"path": str(tmp_path / "out" / "two.json")}))["ok"]
        one, two = (json.loads((tmp_path / "out" / f"{n}.json").read_text())["nodes"]["p"]["params"]["node_file"]
                    for n in ("one", "two"))
        assert (tmp_path / "out" / one).resolve() == (tmp_path / "assets" / "demo.node.yaml").resolve()
        assert (tmp_path / "out" / two).resolve() == (tmp_path / "demo.node.yaml").resolve()
    session(check)


@pytest.mark.fast_contract
def test_saved_phase_catalog_dir_takes_effect(tmp_path, monkeypatch):
    """N10：saved 后 catalog(dir) 开新段并采用该目录；init 后 design_check 认得刚列出的程序。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "progs").mkdir()
    (tmp_path / "progs" / "demo.node.yaml").write_text(json.dumps(PROG))

    async def check(server, s):
        assert (await finish(s, save={"path": str(tmp_path / "one.json")}))["ok"]
        listed = await call(s, "catalog", dir=str(tmp_path / "progs"))
        # 新一段从设计段开始：返回设计段目录，程序按路径列出
        assert listed["result"]["phase"] == "design" and "program demo.node.yaml" in listed["result"]["text"]
        assert server.phase == "design" and listed["next"] and "新一段" in listed["next"][0]["why"]
        await call(s, "init", name="second")
        assert (await call(s, "design_check", draft=PDRAFT))["ok"]
        assert server.program_dir == (tmp_path / "progs").resolve()
    session(check)


@pytest.mark.fast_contract
def test_catalog_same_dir_other_spelling_keeps_design(tmp_path, monkeypatch):
    """N11：同一物理目录换个写法（大小写不敏感卷上的大写 / 符号链接）不算变化，设计稿保留、程序引用不绕根目录。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "demo.node.yaml").write_text(json.dumps(PROG))
    upper = Path(str(tmp_path).upper())
    other = upper if upper.exists() and upper != tmp_path else tmp_path.parent / "alias"
    if other.name == "alias":
        other.symlink_to(tmp_path)

    async def check(server, s):
        await call(s, "init", name="prog")
        await call(s, "design_check", draft=PDRAFT)
        out = await call(s, "catalog", dir=str(other))
        assert server.spec is not None and out["next"] == []
        assert (await finish(s, PDRAFT, {"path": str(tmp_path / "loops" / "prog.json")}))["ok"]
        saved = json.loads((tmp_path / "loops" / "prog.json").read_text())
        assert saved["nodes"]["p"]["params"]["node_file"] == "../demo.node.yaml"
    session(check)


@pytest.mark.fast_contract
def test_catalog_without_design_does_not_claim_cleared(tmp_path):
    """N12：还没有设计稿时换程序目录，不说"设计稿已清空"。"""
    async def check(server, s):
        out = await call(s, "catalog", dir=str(tmp_path))
        assert out["ok"] and not any("已清空" in n.get("why", "") for n in out["next"])
        assert server.program_dir == tmp_path.resolve()
    session(check)


@pytest.mark.fast_contract
def test_init_empty_or_null_template_counts_as_absent():
    """N8：template 为空串/null 当没给，正常命名；不给出指向被禁参数的 fix。"""
    async def check(server, s):
        for value in ("", None):
            out = await call(s, "init", name="readme", template=value)
            assert out["ok"] and server.loop["name"] == "readme" and server.loop["nodes"] == {}
        assert code(await call(s, "init", name="x", template="coding")) == "BAD_ARGS"
    session(check)


# ---------------- recompile ----------------

def saved_pair(tmp_path, monkeypatch):
    """走一遍 MCP 存出 loop 与旁文件，再把 loop 改成"旧编译器"的样子（少一条边）。"""
    monkeypatch.chdir(tmp_path)

    async def check(server, s):
        assert (await finish(s, save={"path": str(tmp_path / "loops" / "readme.json")}))["ok"]
    session(check)
    path = tmp_path / "loops" / "readme.json"
    fresh = json.loads(path.read_text())
    stale = {**fresh, "description": "旧编译器的产物"}
    path.write_text(json.dumps(stale, ensure_ascii=False))
    return path, fresh, stale


@pytest.mark.fast_contract
def test_recompile_rewrites_loop_and_digest(tmp_path, monkeypatch, cli):
    """recompile：按旁文件的 spec 与填写重编，套填写 validate verify 全过才重写 loop 与旁文件（loop_digest 更新）；再跑一次不变。"""
    path, fresh, stale = saved_pair(tmp_path, monkeypatch)
    record = json.loads((tmp_path / "loops" / "readme.json.design.json").read_text())
    done = ok(cli("recompile", "--loop", path))
    assert done["result"]["changed"] is True
    loop = json.loads(path.read_text())
    assert loop == fresh and compiler.verify(record["spec"], loop) == []
    side = json.loads((tmp_path / "loops" / "readme.json.design.json").read_text())
    assert side == {**record, "loop_digest": digest(loop)} and done["result"]["loop_digest"] == digest(loop)
    assert ok(cli("recompile", "--loop", path))["result"]["changed"] is False


@pytest.mark.fast_contract
def test_recompile_failure_touches_nothing(tmp_path, monkeypatch, cli):
    """recompile 不过（填写对不上新 holes、缺旁文件）报错，两份文件都不动。"""
    path, _, stale = saved_pair(tmp_path, monkeypatch)
    side = tmp_path / "loops" / "readme.json.design.json"
    record = json.loads(side.read_text())
    record["holes"].append({"node": "nope", "path": "params.prompt", "value": "x"})
    side.write_text(json.dumps(record, ensure_ascii=False))
    before = (path.read_bytes(), side.read_bytes())
    assert ok(cli("recompile", "--loop", path), 1)["errors"]
    assert (path.read_bytes(), side.read_bytes()) == before
    side.unlink()
    assert ok(cli("recompile", "--loop", path), 1)["errors"][0]["code"] == "BAD_RECORD"
    assert path.read_bytes() == before[0]
    assert ok(cli("recompile", "--loop"), 1)["errors"][0]["code"] == "MISSING_ARG"


@pytest.mark.fast_contract
def test_recompile_is_an_mcp_tool(tmp_path, monkeypatch):
    """recompile 进 commands.yaml（group=run，不进 catalog）并暴露为 MCP 工具。"""
    from pulseloop.authoring import catalog as CAT
    path, fresh, _ = saved_pair(tmp_path, monkeypatch)
    assert "recompile" not in {c["name"] for c in CAT.load_commands()}

    async def check(server, s):
        assert "recompile" in {t.name for t in (await s.list_tools()).tools}
        out = await call(s, "recompile", loop=str(path))
        assert out["ok"] and out["result"]["changed"] is True
    session(check)
    assert json.loads(path.read_text()) == fresh


# ---------------- CLI ----------------

@pytest.fixture
def fake_create(monkeypatch, tmp_path):
    """进程内跑 cli.main，creator.create 换成返回 coding_loop 设计稿编译结果的假实现（不调模型）。"""
    from pulseloop.interfaces import creator as CR
    from pulseloop.runtime.models import deepseek
    seen = {}
    spec = json.loads((ROOT / "evals" / "fixtures" / "coding_loop" / "design.json").read_text())

    class Out:
        pass

    async def create(description, **kw):
        seen["description"] = description
        out = Out()
        out.ok, out.reason = True, ""
        out.loop, out.spec, out.notes, out.fills = compiler.compile(spec, kw["catalog"]).loop, spec, [], []
        out.turns, out.usage, out.transcript, out.explain = 1, {}, [], []
        return out

    monkeypatch.setenv("DEEPSEEK_API_KEY", "x")
    monkeypatch.setattr(CR, "create", create)
    monkeypatch.setattr(deepseek, "DeepSeekModel", lambda *a, **k: object())
    monkeypatch.chdir(tmp_path)
    return seen


def main(capsys, *argv):
    rc = C.main(list(argv))
    return rc, json.loads(capsys.readouterr().out.splitlines()[-1])


@pytest.mark.fast_contract
def test_missing_option_values_are_missing_arg(cli, tmp_path, fake_create, capsys):
    """C1/C7/C8：create --loop、--action、--run-root、--transcript 缺值（末尾、--x=、下一个是选项）一律 MISSING_ARG，不落盘。"""
    (tmp_path / "loop.json").write_text('{"keep": true}')
    for argv in (["create", "d", "--loop", "--force"], ["create", "d", "--loop"], ["create", "d", "--loop="],
                 ["create", "d", "--auto", "--transcript"], ["create", "d", "--loop", " "]):
        rc, out = main(capsys, *argv)
        assert rc == 1 and code(out) == "MISSING_ARG", (argv, out)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["loop.json"]
    assert (tmp_path / "loop.json").read_text() == '{"keep": true}'
    assert ok(cli("resume", tmp_path, "--action"), 1)["errors"][0]["code"] == "MISSING_ARG"
    assert ok(cli("run", "--loop", "loop.json", "--repo", ".", "--run-root"), 1)["errors"][0]["code"] == "MISSING_ARG"
    assert not (tmp_path / ".pulseloop").exists()


@pytest.mark.fast_contract
def test_loop_value_with_dashes_same_in_every_group(cli, tmp_path):
    """C8：--loop=--x.json 与 --loop --x.json 在 authoring/run 组同口径；空白值 MISSING_ARG；BAD_PATH 的 fix 可原样执行。"""
    ok(cli("init", "zz"))
    shutil.copy(tmp_path / "loop.json", tmp_path / "--x.json")
    codes = {" ".join(a): code(cli(*a).json) for a in (["validate", "--loop", "--x.json"], ["validate", "--loop=--x.json"],
                                                         ["simulate", "--loop", "--x.json"], ["simulate", "--loop=--x.json"])}
    assert len(set(codes.values())) == 1 and "MISSING_ARG" not in codes.values(), codes
    assert ok(cli("init", "zz", "--loop", " "), 1)["errors"][0]["code"] == "MISSING_ARG"
    assert not (tmp_path / " ").exists()
    # 不带 / 也不以 .json 结尾的值是注册表名字：解析不到 UNKNOWN_LOOP，fix 是可执行的 loops
    named = ok(cli("simulate", "--loop=--force"), 1)["errors"][0]
    assert named["code"] == "UNKNOWN_LOOP" and named["fix"] == "loops"
    fix = ok(cli("simulate", "--loop=--force.json"), 1)["errors"][0]["fix"]
    assert fix == "init loop --loop=--force.json"
    ok(cli(*shlex.split(fix)))
    assert (tmp_path / "--force.json").is_file()


@pytest.mark.fast_contract
def test_run_group_options_take_one_word(cli, tmp_path, fake_create, capsys):
    """C2：选项只吃一个词，描述不再拼进路径；重复取最后一个；多余位置参数 EXTRA_ARGS；run_dir 不被 --pause-seq 吃掉。"""
    rc, out = main(capsys, "create", "--loop", "out.json", "给仓库加 README")
    assert rc == 0 and fake_create["description"] == "给仓库加 README" and out["result"]["loop_path"] == "out.json"
    assert (tmp_path / "out.json").is_file() and (tmp_path / "out.json.design.json").is_file()
    rc, out = main(capsys, "create", "d", "--loop", "a.json", "--loop", "b.json")
    assert rc == 0 and not (tmp_path / "a.json").exists() and (tmp_path / "b.json").is_file()
    ok(cli("init", "zz"))
    extra = ok(cli("simulate", "--loop", "loop.json", "extra"), 1)
    assert extra["errors"][0]["code"] == "EXTRA_ARGS" and "extra" in extra["errors"][0]["message"]
    gone = ok(cli("resume", "--action", "approve", "--pause-seq", "7", tmp_path / "nope"), 1)
    assert gone["errors"][0]["code"] == "RUN_DIR_MISSING"


@pytest.mark.fast_contract
def test_switch_values_go_through_bool(cli, tmp_path, fake_create, capsys):
    """C3/C9：开关带值走 _bool；位置参数被开关吃掉时点明并给可执行 fix。"""
    ok(cli("init", "zz", "--template", "coding"))
    plain = ok(cli("explain"))
    assert ok(cli("explain", "--verbose", "false"))["result"] == plain["result"]
    bad = ok(cli("explain", "--verbose", "engineer"), 1)["errors"][0]
    assert bad["code"] == "BAD_VALUE" and "engineer" in bad["message"] and bad["fix"] == "explain engineer --verbose"
    assert ok(cli(*shlex.split(bad["fix"])))["result"] == ok(cli("explain", "engineer", "--verbose"))["result"]
    assert ok(cli("explain", "--verbose=maybe"), 1)["errors"][0]["code"] == "BAD_VALUE"
    rc, out = main(capsys, "create", "--auto", "给仓库加 README 的小 loop", "--loop", "c.json")
    err = out["errors"][0]
    assert rc == 1 and err["code"] == "BAD_VALUE" and "描述" in err["message"]
    assert shlex.split(err["fix"]) == ["create", "给仓库加 README 的小 loop", "--auto", "--loop", "c.json"]
    rc, out = main(capsys, *shlex.split(err["fix"]))
    assert rc == 0 and fake_create["description"] == "给仓库加 README 的小 loop"


@pytest.mark.fast_contract
def test_symlinked_loop_is_written_through(cli, tmp_path):
    """C4：loop.json 是符号链接时写回链接目标，链接保留；_write_create_pair 同样。"""
    (tmp_path / "store").mkdir()
    real = tmp_path / "store" / "real.json"
    ok(cli("init", "zz", "--loop", real))
    (tmp_path / "loop.json").symlink_to(real)
    ok(cli("add", "gate", "g", "--mode", "human", "--prompt", "确认"))
    assert (tmp_path / "loop.json").is_symlink() and "g" in json.loads(real.read_text())["nodes"]
    link, target = tmp_path / "l.json", tmp_path / "store" / "t.json"
    target.write_text("{}")
    link.symlink_to(target)
    C._write_create_pair((link, tmp_path / "l.json.design.json"), ({"a": 1}, {"b": 2}), True)
    assert link.is_symlink() and json.loads(target.read_text()) == {"a": 1}


@pytest.mark.fast_contract
def test_readme_tool_count_not_stale():
    """C11：README 不写死 MCP 工具数（写了就必须等于实际 tools/list）。"""
    async def count():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            return len((await s.list_tools()).tools)
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    claimed = re.findall(r"应回 (\d+) 个", text)
    assert not claimed or {int(n) for n in claimed} == {asyncio.run(count())}
    assert "recompile" in text

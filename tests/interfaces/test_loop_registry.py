"""loop 注册表与按名字起跑：扫描顺序与同名遮挡、--loop 名字解析与 UNKNOWN_LOOP、`pulseloop loops`、
MCP 的 run-<名字> prompt（真 stdio 子进程，参数来自 loop.vars，注册表变了 list_prompts 重扫）、运行定局后的清理。"""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError

from pulseloop.interfaces import registry
from pulseloop.kernel import types
from tests.interfaces.test_run_wait import BOOT
from tests.services.services_helpers import ROOT, emit_params, git, repo  # noqa: F401 - fixture


def hello(name="hello", **vars_):
    return {"schema": "pulseloop.loop/2", "name": name,
            "vars": vars_ or {"task": {"description": "要做的事", "required": True}, "n": {"default": 2}},
            "nodes": {"step": {"kind": "program", "params": emit_params([{"done": True}]), "timeout_seconds": 30}},
            "edges": []}


def put(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture
def places(tmp_path, monkeypatch):
    """cwd/loops、PULSELOOP_LOOPS、~/.pulseloop/loops 三处，各放同名与不同名的 loop。
    a：三处都有（cwd 赢）；b：追加目录与 home（追加目录赢）；c 只在 home；x.json 的 name 字段是 y（名字取文件名 x）。"""
    home, cwd, extra = tmp_path / "home", tmp_path / "work", tmp_path / "extra"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PULSELOOP_LOOPS", str(extra))
    monkeypatch.chdir(put(cwd / ".keep", "").parent)
    lib = home / ".pulseloop" / "loops"
    p = {"home": home, "cwd": cwd, "extra": extra, "lib": lib,
         "a": put(cwd / "loops" / "a.json", hello("a_cwd")), "x": put(cwd / "loops" / "x.json", hello("y")),
         "b": put(extra / "b.json", hello("b_extra")), "a_extra": put(extra / "a.json", hello("a_extra")),
         "a_home": put(lib / "a.json", hello("a_home")), "b_home": put(lib / "b.json", hello("b_home")),
         "c": put(lib / "c.json", hello("c", topic={"description": "主题"}))}
    put(lib / "c.json.design.json", {"spec": {"goal": {"value": "写一段话", "assumed": True}}, "readback": True})
    return p


# ---- 注册表 ----

@pytest.mark.fast_contract
def test_scan_order_shadowing_and_names_from_file(places):
    loops, skipped = registry.scan()
    rows = [(x["name"], x["path"], x["shadowed_by"]) for x in loops]
    assert rows == [("a", str(places["a"]), None), ("x", str(places["x"]), None),
                    ("a", str(places["a_extra"]), str(places["a"])), ("b", str(places["b"]), None),
                    ("a", str(places["a_home"]), str(places["a"])), ("b", str(places["b_home"]), str(places["b"])),
                    ("c", str(places["c"]), None)]
    assert skipped == []
    c = loops[-1]
    assert c["design"] is True and c["goal"] == "写一段话" and loops[0]["design"] is False
    assert c["vars"] == [{"name": "topic", "required": False, "default": None, "help": "主题"}]
    assert registry.roots() == [places["cwd"] / "loops", places["extra"], places["lib"]]


@pytest.mark.fast_contract
def test_cwd_loop_json_comes_right_after_cwd_loops(places):
    put(places["cwd"] / "loop.json", hello("whatever"))
    put(places["lib"] / "loop.json", hello("other"))
    names = [(x["name"], x["shadowed_by"]) for x in registry.scan()[0]]
    assert names[:3] == [("a", None), ("x", None), ("loop", None)]
    assert ("loop", str(places["cwd"] / "loop.json")) in names
    assert registry.resolve("loop") == places["cwd"] / "loop.json"


@pytest.mark.fast_contract
def test_resolve_names_paths_and_unknown(places):
    assert registry.resolve("a") == places["a"]
    assert registry.resolve("b") == places["b"]
    assert registry.resolve("c") == places["c"]
    assert registry.resolve("x") == places["x"]
    for path in ("a.json", "./a", "loops/a", str(places["a_home"]), "nope.json", ".", ".."):
        assert registry.resolve(path) == Path(path)          # 带 / 或以 .json 结尾：路径原样
    with pytest.raises(registry.UnknownLoop) as hit:
        registry.resolve("y")                                 # name 字段不算名字
    error = hit.value.error
    assert error["code"] == "UNKNOWN_LOOP" and error["fix"] == "loops"
    assert "可用：a、b、c、x" in error["message"]


@pytest.mark.fast_contract
def test_broken_file_still_owns_its_name(places):
    """高优先级的同名文件坏了：名字仍解析到它（让 read_loop 报真实错），不悄悄换成低优先级那个。"""
    put(places["cwd"] / "loops" / "b.json", "{半行")
    loops, skipped = registry.scan()
    assert registry.resolve("b") == places["cwd"] / "loops" / "b.json"
    assert [x["shadowed_by"] for x in loops if x["name"] == "b"] == [str(places["cwd"] / "loops" / "b.json")] * 2
    assert len(skipped) == 1 and "b.json：UNREADABLE" in skipped[0]


# ---- CLI ----

@pytest.mark.fast_contract
def test_loops_command_lists_registry(places, cli):
    env = {"HOME": str(places["home"]), "PULSELOOP_LOOPS": str(places["extra"])}
    done = cli("loops", cwd=places["cwd"], env=env)
    assert done.code == 0 and types.validate("response", done.json) == []
    result = done.json["result"]
    assert [(x["name"], x["path"], x["design"], x["shadowed_by"]) for x in result["loops"]][-1] == (
        "c", str(places["c"]), True, None)
    assert {k for x in result["loops"] for k in x} == {"name", "goal", "path", "design", "shadowed_by", "vars"}
    assert result["roots"] == [str(places["cwd"] / "loops"), str(places["extra"]), str(places["lib"])]
    assert f"c  写一段话  {places['c']}  设计记录有" in done.stderr
    assert f"a  -  {places['a_home']}  设计记录无  （同名被 {places['a']} 遮住）" in done.stderr
    assert done.json["next"] == [{"command": "run --loop a --repo .", "why": "按名字在当前仓库跑"}]
    assert "pulseloop.services.run" not in done.modules


@pytest.mark.fast_contract
@pytest.mark.parametrize("argv", [["simulate"], ["explain"], ["validate"], ["recompile"],
                                  ["run", "--repo", "."], ["tui", "run", "--repo", "."]])
def test_unknown_name_is_unknown_loop_with_names(places, cli, argv):
    env = {"HOME": str(places["home"]), "PULSELOOP_LOOPS": str(places["extra"])}
    head = argv[:2] if argv[0] == "tui" else argv[:1]   # tui 的模式在最前（与直接入口同一次解析，F-09）
    done = cli(*head, "--loop", "nope", *argv[len(head):], cwd=places["cwd"], env=env)
    assert done.code == 1
    err = done.json["errors"][0]
    assert err["code"] == "UNKNOWN_LOOP" and "可用：a、b、c、x" in err["message"] and err["fix"] == "loops"
    assert not (places["cwd"] / "nope").exists()


@pytest.mark.fast_contract
def test_simulate_explain_validate_recompile_accept_names(places, cli):
    env = {"HOME": str(places["home"]), "PULSELOOP_LOOPS": str(places["extra"])}
    sim = cli("simulate", "--loop", "c", cwd=places["cwd"], env=env)
    assert sim.code == 0 and sim.json["result"]["status"] == "success"
    assert sim.json["next"][0]["command"].startswith(f"run --loop {places['c']}")
    assert cli("validate", "--loop", "c", cwd=places["cwd"], env=env).json["result"] == {"valid": True}
    explained = cli("explain", "--loop", "b", cwd=places["cwd"], env=env)
    assert explained.code == 0 and explained.json["next"] == [{"command": f"validate --loop {places['b']}"}]
    # recompile 解析到 a 的 cwd 版本；它没有旁文件，报的是那个文件的 BAD_RECORD
    rec = cli("recompile", "--loop", "a", cwd=places["cwd"], env=env)
    assert rec.json["errors"][0]["code"] == "BAD_RECORD" and str(places["a"]) in rec.json["errors"][0]["message"]
    # 改定义的命令仍只认路径：add --loop a 不按名字找
    assert cli("add", "--loop", "a", "gate", "g", "--mode", "human", cwd=places["cwd"], env=env).json["errors"][0]["code"] == "BAD_PATH"


@pytest.mark.integration
def test_run_by_name_cleans_up_after_finish(places, cli, repo):  # noqa: F811 - fixture
    """按名字起跑；运行成功定局后删工作树，没有新提交的 pl/ 分支跟着删；日志与运行目录其余文件保留，inspect 照读。"""
    env = {"HOME": str(places["home"]), "PULSELOOP_LOOPS": str(places["extra"])}
    done = cli("run", "--loop", "a", "--repo", repo, "--var", "task=打招呼", "--run-id", "r1",
               cwd=places["cwd"], env=env, plugins=True)
    assert done.code == 0 and done.json["result"]["status"] == "success", done.json
    run_dir = Path(done.json["result"]["run_dir"])
    assert run_dir == repo / ".pulseloop" / "runs" / "a_cwd" / "r1"                 # 跑的是 cwd 那个 a
    assert not (run_dir / "workspace").exists() and (run_dir / "events.jsonl").is_file()
    assert "pl/a_cwd/r1" not in git(repo, "branch", "--list", "pl/*")
    assert len(git(repo, "worktree", "list").splitlines()) == 1
    seen = cli("inspect", run_dir, env=env)
    assert seen.code == 0 and seen.json["result"]["status"] == "success" and seen.json["result"]["lines"]


@pytest.mark.integration
def test_paused_run_keeps_workspace_until_published(places, cli, repo):  # noqa: F811 - fixture
    """暂停（可恢复）不清；人批准、发布后定局才清，分支已进 main 所以删掉。"""
    loop = {"schema": "pulseloop.loop/2", "name": "pub", "publish": {"to": "main"},
            "nodes": {"w": {"kind": "program", "timeout_seconds": 30, "params": {"argv": [
                "python3", "-c", "import json,sys; json.load(sys.stdin); open('out.txt','w').write('x'); "
                                 "print(json.dumps({'done': True}))"]}},
                      "approve": {"kind": "gate", "ends": "success",
                                  "params": {"mode": "human", "reason": "merge_review", "prompt": "发布吗"}}},
            "edges": [{"from": "w", "to": "approve"}]}
    put(places["lib"] / "pub.json", loop)
    env = {"HOME": str(places["home"]), "PULSELOOP_LOOPS": str(places["extra"])}
    paused = cli("run", "--loop", "pub", "--repo", repo, "--run-id", "p1", cwd=places["cwd"], env=env, plugins=True)
    assert paused.json["result"]["status"] == "paused", paused.json
    run_dir = Path(paused.json["result"]["run_dir"])
    assert (run_dir / "workspace" / "out.txt").is_file() and "pl/pub/p1" in git(repo, "branch", "--list", "pl/*")
    done = cli("resume", run_dir, "--action", "approve", "--pause-seq", paused.json["result"]["pause"]["seq"],
               env=env, plugins=True)
    assert done.json["result"]["status"] == "success", done.json
    assert "保留分支" not in done.json["result"].get("warning", "")   # 分支已发布进 main；"没走过设计和回读"的设计提醒允许出现
    assert git(repo, "show", "main:out.txt") == "x"
    assert not (run_dir / "workspace").exists() and git(repo, "branch", "--list", "pl/*") == ""
    assert len(git(repo, "worktree", "list").splitlines()) == 1


@pytest.mark.integration
def test_unpublished_commit_keeps_branch_with_warning(places, cli, repo):  # noqa: F811 - fixture
    """没有 publish 的 loop：接纳的提交只在 pl/ 分支上，删了就丢；工作树照删，分支留着并在 warning 里说明。"""
    loop = {"schema": "pulseloop.loop/2", "name": "keep",
            "nodes": {"w": {"kind": "program", "timeout_seconds": 30, "params": {"argv": [
                "python3", "-c", "import json,sys; json.load(sys.stdin); open('out.txt','w').write('x'); "
                                 "print(json.dumps({'done': True}))"]}}},
            "edges": []}
    put(places["lib"] / "keep.json", loop)
    env = {"HOME": str(places["home"]), "PULSELOOP_LOOPS": str(places["extra"])}
    done = cli("run", "--loop", "keep", "--repo", repo, "--run-id", "k1", cwd=places["cwd"], env=env, plugins=True)
    assert done.json["result"]["status"] == "success", done.json
    assert "保留分支 pl/keep/k1" in done.json["result"]["warning"]
    assert git(repo, "show", "pl/keep/k1:out.txt") == "x"
    assert not (Path(done.json["result"]["run_dir"]) / "workspace").exists()


# ---- MCP：真 stdio ----

@pytest.mark.integration
def test_mcp_prompts_per_loop_args_from_vars_and_rescan(places, tmp_path):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PL_PYPROJECT": str(ROOT / "pyproject.toml"),
           "HOME": str(places["home"]), "PULSELOOP_LOOPS": str(places["extra"])}
    params = StdioServerParameters(command=sys.executable, args=["-c", BOOT], env=env, cwd=str(places["cwd"]))

    async def check():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                assert init.capabilities.prompts is not None
                listed = {p.name: p for p in (await session.list_prompts()).prompts}
                assert set(listed) == {"create", "run-a", "run-x", "run-b", "run-c"}   # 被遮住的不出 prompt
                c = listed["run-c"]
                assert c.description == "写一段话"
                assert [(a.name, a.required, a.description) for a in c.arguments] == [("topic", False, "主题")]
                a = listed["run-a"]
                assert a.description == f"跑 loop a（{places['a']}）"
                assert [(x.name, x.required, x.description) for x in a.arguments] == [
                    ("task", True, "要做的事"), ("n", False, "默认 2")]

                got = await session.get_prompt("run-a", {"task": "修好登录"})
                text = got.messages[0].content.text
                assert got.messages[0].role == "user" and got.description == a.description
                assert json.dumps(str(places["a"])) in text and '["task=修好登录"]' in text
                assert "run 工具" in text and "原样转述给人" in text and "不得替人回答" in text
                assert "没给的 n 用 loop 里的默认值" in text
                with pytest.raises(McpError, match="缺必填参数 task"):
                    await session.get_prompt("run-a", {})
                with pytest.raises(McpError, match="没有参数 bogus"):
                    await session.get_prompt("run-a", {"task": "t", "bogus": "1"})

                # 注册表变了：不重启，list_prompts 就重扫
                put(places["lib"] / "fresh.json", hello("fresh", who={"required": True}))
                (places["cwd"] / "loops" / "x.json").unlink()
                listed = {p.name for p in (await session.list_prompts()).prompts}
                assert "run-fresh" in listed and "run-x" not in listed
                fresh = await session.get_prompt("run-fresh", {"who": "我"})
                assert str(places["lib"] / "fresh.json") in fresh.messages[0].content.text

                # run 工具同样认名字；解析不到 UNKNOWN_LOOP 带可用名字
                result = await session.call_tool("run", {"loop": "nope", "repo": str(tmp_path)})
                response = json.loads(result.content[0].text)
                assert types.validate("response", response) == []
                assert response["errors"][0]["code"] == "UNKNOWN_LOOP" and "可用：a、b、c、fresh" in response["errors"][0]["message"]
    asyncio.run(check())


def test_registry_module_is_shared_by_tui():
    from pulseloop.interfaces.tui import entry
    assert entry.registry is registry
    assert not (ROOT / "src" / "pulseloop" / "interfaces" / "tui" / "registry.py").exists()
    out = subprocess.run([sys.executable, "-c", "import pulseloop.interfaces.registry as r; print(r.__name__)"],
                         env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, capture_output=True, text=True)
    assert out.stdout.strip() == "pulseloop.interfaces.registry"


@pytest.mark.integration
def test_mcp_run_from_prompt_without_vars_accepts_empty_var(places, repo):  # noqa: F811 - fixture
    """没有变量的 loop：run-<名字> prompt 写 var：[]，客户端照抄调 run 一次就起跑（陌生人第二次上手第一次被拒）；null 同样当没给。"""
    loop = {"schema": "pulseloop.loop/2", "name": "plain",
            "nodes": {"step": {"kind": "program", "params": emit_params([{"done": True}]), "timeout_seconds": 30}},
            "edges": []}
    put(places["lib"] / "plain.json", loop)
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PL_PYPROJECT": str(ROOT / "pyproject.toml"),
           "HOME": str(places["home"]), "PULSELOOP_LOOPS": str(places["extra"])}
    params = StdioServerParameters(command=sys.executable, args=["-c", BOOT], env=env, cwd=str(places["cwd"]))

    async def check():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                text = (await session.get_prompt("run-plain", {})).messages[0].content.text
                fields = dict(line[2:].split("：", 1) for line in text.splitlines() if line.startswith("- "))
                assert fields["var"] == "[]"
                responses = []
                for i, var in enumerate([json.loads(fields["var"]), None]):
                    result = await session.call_tool("run", {"loop": json.loads(fields["loop"]), "repo": str(repo),
                                                             "var": var, "run_id": f"p{i}"})
                    responses.append(json.loads(result.content[0].text))
                for response in responses:
                    assert types.validate("response", response) == []
                    assert response["ok"], response
                    assert response["result"]["status"] == "success", response
    asyncio.run(check())

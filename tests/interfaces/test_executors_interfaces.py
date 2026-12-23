"""执行者池在创建层与命令行的接入（D2）：MCP / CLI 读本机配置、传池定义给 compile，recompile 重新展开；
executors 命令的 CLI 与 MCP 入口。配置与账本都指向 tmp_path；不调用任何模型，check 的后端二进制指向不存在的路径。"""
import asyncio
import copy
import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pulseloop.interfaces import creation, pools
from pulseloop.interfaces.mcp import create_server
from pulseloop.services.common import digest

pytestmark = pytest.mark.fast_contract

FREE = {"backend": "opencode", "model": "opencode/deepseek-v4.1-flash-free"}
CC = {"backend": "commandcode", "model": "deepseek/deepseek-v4.1-flash"}
SOL = {"backend": "codex", "model": "gpt-6.1-sol"}
CONFIG = {
    "schema": "pulseloop.executors/1",
    "subscriptions": {
        "zen-free": {"backend": "opencode", "models": ["opencode/*-free"], "cooldown": "30m"},
        "cc": {"backend": "commandcode", "models": ["deepseek/*"], "cooldown": "1h",
               "limits": [{"window": "5h", "unit": "calls", "max": 100}]},
        "codex-sub": {"backend": "codex", "models": ["*"], "cooldown": "1h"},
    },
    "pools": {"cheap": [FREE, CC, SOL], "judges": [{**SOL, "effort": "high"}, {**CC, "effort": "low"}]},
}
DRAFT = {
    "schema": "pulseloop.design/1", "goal": "改 README", "verify": "", "approve_before_publish": False,
    "steps": [{"id": "write", "kind": "agent", "does": "按需求改 README", "with": {"pool": "cheap"},
               "on_fail": {"means": "失败", "back_to": "write", "max": 0, "exhausted": "failure"}}],
    "stop": {"rounds": 1}, "boundary": {"write": ["README.md"], "network": False, "human_before": []}}


@pytest.fixture
def host(tmp_path, monkeypatch):
    """本机配置与账本都在 tmp_path；返回改写配置的函数。"""
    config, ledger = tmp_path / "executors.json", tmp_path / "ledger.jsonl"
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(config))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(ledger))
    monkeypatch.setenv("PULSELOOP_OPENCODE", str(tmp_path / "no-opencode"))
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", str(tmp_path / "no-command-code"))
    monkeypatch.chdir(tmp_path)

    def write(obj=CONFIG, raw=None):
        config.write_text(raw if raw is not None else json.dumps(obj), encoding="utf-8")
        return config
    write.config, write.ledger = config, ledger
    return write


async def call(session, tool, **args):
    result = await session.call_tool(tool, args)
    assert not result.isError, result
    return json.loads(result.content[0].text)


def session(check):
    async def go():
        server = create_server()
        async with create_connected_server_and_client_session(server) as s:
            await check(server, s)
    asyncio.run(go())


# ---------------------------------------------------------------- 读配置

def test_pools_context_covers_missing_valid_and_broken_config(host):
    assert pools.context() == {"path": str(host.config)}
    host()
    assert pools.context() == {"path": str(host.config), "pools": CONFIG["pools"]}
    host(raw="{")
    ctx = pools.context()
    assert ctx["path"] == str(host.config) and "不是合法 JSON" in ctx["error"] and "pools" not in ctx
    bad = copy.deepcopy(CONFIG)
    bad["pools"]["cheap"].append(bad["pools"]["cheap"][0])        # 池内重复：check_config 的跨字段检查
    host(bad)
    assert "error" in pools.context()


def test_catalog_built_by_interfaces_carries_the_pools_and_names_them(host):
    host()
    cat = pools.build_catalog({"backends": [], "models": [], "providers": [], "channels": []}, [])
    assert cat["executors"]["pools"]["cheap"] == CONFIG["pools"]["cheap"]
    from pulseloop.authoring import catalog as C
    assert "with.pool" in C.render(cat, "design") and "cheap" in C.render(cat, "design")


def test_mcp_instructions_list_pool_names_only_when_configured(host):
    assert "with.pool" not in create_server().instructions.split("设计段目录", 1)[1].split("创建流程")[0]
    host()
    head = create_server().instructions.split("创建流程")[0]
    assert "with.pool" in head and "cheap" in head and "judges" in head


# ---------------------------------------------------------------- MCP 创建流程

def test_mcp_flow_with_a_pool_freezes_it_and_reads_it_back(host, tmp_path):
    host()

    async def check(server, s):
        assert (await call(s, "init", name="readme"))["ok"]
        checked = await call(s, "design_check", draft=DRAFT)
        assert checked["ok"], checked
        table = "\n".join(checked["result"]["lines"])
        assert "池 cheap（opencode:opencode/deepseek-v4.1-flash-free → commandcode:deepseek/deepseek-v4.1-flash → codex:gpt-6.1-sol）" in table
        confirmed = await call(s, "confirm_spec", digest=checked["result"]["digest"])
        assert confirmed["ok"], confirmed
        assert all(not h["path"].startswith("params.executors") for h in confirmed["result"]["holes"])
        assert server.loop["nodes"]["write"]["params"]["executors"] == CONFIG["pools"]["cheap"]
        assert server.loop["nodes"]["write"]["params"]["pool"] == "cheap"
        explained = "\n".join(confirmed["result"]["explain"])
        assert "执行者池 cheap：额度用完依次换 commandcode" in explained and "候选全部不可用会暂停（有恢复时间就等最早恢复，否则等人处理）；换执行者不消耗重试次数" in explained
        assert (await call(s, "fill", node="write", path="params.task", value="改 README"))["ok"]
        assert (await call(s, "validate"))["ok"]
        back = await call(s, "readback")
        assert back["ok"], back                                   # verify 带着池定义核对过冻结的候选
        saved = await call(s, "save", path=str(tmp_path / "loops" / "readme.json"))
        assert saved["ok"], saved
    session(check)
    loop = json.loads((tmp_path / "loops" / "readme.json").read_text())
    assert loop["nodes"]["write"]["params"]["executors"] == CONFIG["pools"]["cheap"]
    record = json.loads((tmp_path / "loops" / "readme.json.design.json").read_text())
    assert record["spec"]["steps"][0]["with"] == {"pool": "cheap"} and record["loop_digest"] == digest(loop)


@pytest.mark.parametrize("setup,code", [
    (lambda host: None, "UNKNOWN_POOL"),                                    # 没有配置文件
    (lambda host: host({**CONFIG, "pools": {"other": CONFIG["pools"]["cheap"]}}), "UNKNOWN_POOL"),
    (lambda host: host(raw="{"), "EXECUTORS_CONFIG"),
])
def test_mcp_design_check_fails_closed_when_the_pool_cannot_be_expanded(host, setup, code):
    setup(host)

    async def check(server, s):
        out = await call(s, "design_check", draft=DRAFT)
        assert out["ok"] is False and [e["code"] for e in out["errors"]] == [code]
        assert str(host.config) in out["errors"][0]["message"] and server.spec is None
    session(check)


def test_mcp_design_check_picks_up_a_config_edited_mid_session(host):
    async def check(server, s):
        assert (await call(s, "design_check", draft=DRAFT))["errors"][0]["code"] == "UNKNOWN_POOL"
        host()                                                   # 人在会话中途建好了池
        assert (await call(s, "design_check", draft=DRAFT))["ok"]
        host(raw="{")                                            # 又改坏了：没用池的设计稿不受影响
        plain = copy.deepcopy(DRAFT)
        plain["steps"][0]["with"] = {"backend": "codex", "model": "gpt-6.1-sol"}
        assert (await call(s, "design_check", draft=plain))["ok"]
        assert (await call(s, "design_check", draft=DRAFT))["errors"][0]["code"] == "EXECUTORS_CONFIG"
    session(check)


def test_mcp_member_that_catalog_does_not_know_is_a_design_error(host):
    go = {"backend": "opencode", "models": ["opencode-go/*"], "cooldown": "1h"}      # 配置本身合法（成员落在额度源里），只是 catalog 没登记这个模型
    host({**CONFIG, "subscriptions": {**CONFIG["subscriptions"], "go": go},
          "pools": {"cheap": [{"backend": "opencode", "model": "opencode-go/glm-5.3"}]}})

    async def check(server, s):
        out = await call(s, "design_check", draft=DRAFT)
        assert [e["code"] for e in out["errors"]] == ["UNKNOWN_MODEL"]
        assert "池 cheap 第 1 个成员" in out["errors"][0]["message"] and str(host.config) in out["errors"][0]["hint"]
    session(check)


# ---------------------------------------------------------------- recompile

def save_with_pool(host, tmp_path):
    host()

    async def check(server, s):
        await call(s, "init", name="readme")
        checked = await call(s, "design_check", draft=DRAFT)
        await call(s, "confirm_spec", digest=checked["result"]["digest"])
        await call(s, "fill", node="write", path="params.task", value="改 README")
        await call(s, "validate")
        await call(s, "readback")
        assert (await call(s, "save", path=str(tmp_path / "loops" / "readme.json")))["ok"]
    session(check)
    return tmp_path / "loops" / "readme.json"


def test_recompile_re_expands_the_pool_from_the_current_config(host, tmp_path, cli):
    path = save_with_pool(host, tmp_path)
    new = copy.deepcopy(CONFIG)
    new["pools"]["cheap"] = [SOL, FREE]
    host(new)
    done = cli("recompile", "--loop", path)
    assert done.code == 0, done.json
    assert done.json["result"]["changed"] is True
    loop = json.loads(path.read_text())
    assert loop["nodes"]["write"]["params"]["executors"] == [SOL, FREE] and loop["nodes"]["write"]["params"]["pool"] == "cheap"
    assert json.loads(path.with_name(path.name + ".design.json").read_text())["loop_digest"] == digest(loop)
    assert cli("recompile", "--loop", path).json["result"]["changed"] is False       # 配置没变，再编不变


def test_recompile_that_cannot_expand_the_pool_touches_nothing(host, tmp_path, cli):
    path = save_with_pool(host, tmp_path)
    side = path.with_name(path.name + ".design.json")
    before = (path.read_bytes(), side.read_bytes())
    for change, code in ((lambda: host.config.unlink(), "UNKNOWN_POOL"),
                         (lambda: host(raw="{"), "EXECUTORS_CONFIG"),
                         (lambda: host({**CONFIG, "pools": {"x": CONFIG["pools"]["cheap"]}}), "UNKNOWN_POOL")):
        change()
        done = cli("recompile", "--loop", path)
        assert done.code == 1 and [e["code"] for e in done.json["errors"]] == [code], done.json
        assert (path.read_bytes(), side.read_bytes()) == before


# ---------------------------------------------------------------- executors 命令：CLI

def test_cli_status_pick_reset_roundtrip(host, cli):
    host()
    status = cli("executors", "status")
    assert status.code == 0 and status.json["result"]["configured"] is True and not host.ledger.exists()
    assert len(status.json["result"]["subscriptions"]) == 3 and any("zen-free" in line for line in status.stderr)
    pick = cli("executors", "pick", "--pool", "cheap")
    assert pick.json["result"]["chosen"] == FREE and not host.ledger.exists()
    reset = cli("executors", "reset", "cc")
    assert reset.code == 0 and reset.json["result"]["by"] == "human"
    [entry] = [json.loads(l) for l in host.ledger.read_text().splitlines()]
    assert entry["kind"] == "reset" and entry["subscription"] == "cc" and entry["by"] == "human"


def test_cli_pick_read_only_and_errors(host, cli):
    host()
    assert cli("executors", "pick", "--pool", "judges", "--read-only").json["result"]["read_only"] is True
    assert cli("executors", "pick", "--pool", "judges", "--read-only", "false").json["result"]["read_only"] is False
    assert cli("executors", "pick").json["errors"][0]["code"] == "MISSING_ARG"
    assert cli("executors", "pick", "--pool").json["errors"][0]["code"] == "MISSING_ARG"
    assert cli("executors", "pick", "--pool", "nope").json["errors"][0]["code"] == "UNKNOWN_POOL"
    assert cli("executors", "reset").json["errors"][0]["code"] == "MISSING_ARG"
    assert cli("executors", "reset", "nope").json["errors"][0]["code"] == "UNKNOWN_SUBSCRIPTION"
    assert cli("executors", "bogus").json["errors"][0]["code"] == "BAD_ARGS"
    assert cli("executors").json["errors"][0]["code"] == "MISSING_ARG"
    assert not host.ledger.exists()


def test_cli_without_a_config_status_explains_and_the_rest_say_where_to_put_it(host, cli):
    done = cli("executors", "status")
    assert done.code == 0 and done.json["result"]["configured"] is False and str(host.config) in done.json["result"]["config"]
    for argv in (("pick", "--pool", "cheap"), ("check",), ("reset", "cc")):
        err = cli("executors", *argv).json["errors"][0]
        assert err["code"] == "NO_EXECUTORS_CONFIG" and str(host.config) in err["message"]


def test_cli_check_records_login_entries_without_running_any_model(host, cli):
    host()
    done = cli("executors", "check")
    assert done.code == 0, done.json
    results = {r["subscription"]: r for r in done.json["result"]["results"]}
    # 后端二进制指向不存在的路径：opencode / commandcode 报找不到并记为未登录；codex 没有登录检查，跳过
    assert results["zen-free"]["ok"] is False and "PULSELOOP_OPENCODE" in results["zen-free"]["message"]
    assert results["cc"]["ok"] is False and "PULSELOOP_COMMANDCODE" in results["cc"]["message"]
    assert results["codex-sub"]["ok"] is None and results["codex-sub"]["recorded"] is False
    entries = [json.loads(l) for l in host.ledger.read_text().splitlines()]
    assert sorted(e["subscription"] for e in entries) == ["cc", "zen-free"] and all(e["kind"] == "login" and e["ok"] is False for e in entries)
    after = cli("executors", "pick", "--pool", "cheap").json["result"]
    assert after["chosen"] == SOL and [s["reason"] for s in after["skipped"]] == ["not_logged_in", "not_logged_in"]


def test_executors_help_tells_where_check_must_run():
    import yaml
    from pulseloop.authoring.catalog import COMMANDS_FILE
    spec = next(c for c in yaml.safe_load(COMMANDS_FILE.read_text(encoding="utf-8"))["commands"] if c["name"] == "executors")
    for needle in ("和运行器相同的环境", "PULSELOOP_OPENCODE_HOME", "PULSELOOP_COMMANDCODE_HOME", "不准确的登录状态", "不存在时创建", "MCP 的 check 同样落账本"):
        assert needle in spec["help"], needle


@pytest.mark.parametrize("argv", [("executors", "-h"), ("executors", "status", "--help"), ("executors", "reset", "-h", "--pool", "x")])
def test_cli_help_has_no_side_effects(host, cli, argv):
    done = cli(*argv)
    assert done.code == 0 and "executors status" in done.json["result"]["usage"] and not host.ledger.exists()
    assert not any(m.startswith("pulseloop.services.executors") for m in done.modules)


def test_cli_status_loads_the_service_only_on_demand(host, cli):
    done = cli("executors", "status")
    assert "pulseloop.services.executors" in done.modules and "pulseloop.services.run" not in done.modules


def test_cli_switch_swallowing_a_positional_is_pointed_out(host, cli):
    host()
    done = cli("executors", "pick", "--read-only", "cheap")
    err = done.json["errors"][0]
    assert err["code"] == "BAD_VALUE" and "额度源 id" in err["message"]


# ---------------------------------------------------------------- executors 命令：MCP

def test_mcp_exposes_executors_with_status_pick_check_but_not_reset(host):
    host()

    async def check(server, s):
        listed = {t.name: t for t in (await s.list_tools()).tools}
        schema = listed["executors"].inputSchema
        assert list(schema["properties"]) == ["action", "source", "pool", "read_only"] and schema["required"] == ["action"]
        assert schema["properties"]["read_only"]["type"] == "boolean" and schema["additionalProperties"] is False
        assert schema["properties"]["pool"]["type"] == "string"          # 池名是字符串，不是任意 JSON 值
        status = await call(s, "executors", action="status")
        assert status["ok"] and status["result"]["configured"] is True
        pick = await call(s, "executors", action="pick", pool="judges", read_only=True)
        assert pick["ok"] and pick["result"]["read_only"] is True and pick["result"]["chosen"]
        checked = await call(s, "executors", action="check")
        assert checked["ok"] and {r["subscription"] for r in checked["result"]["results"]} == {"zen-free", "cc", "codex-sub"}
        n = len(host.ledger.read_text().splitlines())
        refused = await call(s, "executors", action="reset", source="cc")
        assert refused["ok"] is False and refused["errors"][0]["code"] == "HUMAN_ONLY"
        assert len(host.ledger.read_text().splitlines()) == n          # 拒绝时账本一字不动
        assert (await call(s, "executors", action="pick"))["errors"][0]["code"] == "MISSING_ARG"
    session(check)


def test_mcp_executors_works_in_every_creation_phase(host):
    host()

    async def check(server, s):
        checked = await call(s, "design_check", draft=DRAFT)
        assert server.phase == "design" and checked["ok"]
        assert (await call(s, "executors", action="status"))["ok"] and server.phase == "design"
        await call(s, "confirm_spec", digest=checked["result"]["digest"])
        assert (await call(s, "executors", action="pick", pool="cheap"))["ok"] and server.phase == "fill"
    session(check)

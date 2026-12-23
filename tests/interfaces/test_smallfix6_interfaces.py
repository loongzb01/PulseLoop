"""第六轮后续小线 T（smallfix6）接口部分：T8 strict_json 拒重复键；T9 选项取值解析错的 fix 不带占位符；
T10 位置槽已满时"挪到开关前面"的 fix 留空；T11 回答已落盘、运行器未接手时 CLI inspect 不说暂停、不给再回答。"""
import json
import os
import shlex
import shutil
from pathlib import Path

import pytest

from pulseloop.authoring import catalog as CAT
from pulseloop.interfaces import cli as C
from pulseloop.interfaces import commands as K
from pulseloop.interfaces import creator
from pulseloop.kernel import types
from pulseloop.services import detach
from pulseloop.services.progress import HANDOFF

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop" / "loop.json"


def main(capsys, *argv):
    rc = C.main([str(a) for a in argv])
    cap = capsys.readouterr()
    out = json.loads(cap.out.splitlines()[-1])
    assert types.validate("response", out) == [], out
    return rc, out, cap.err


# ---- T8 ----

def _dup_text():
    loop = json.loads(GOLDEN.read_text(encoding="utf-8"))
    first = next(iter(loop["nodes"]))
    text = json.dumps(loop, ensure_ascii=False, indent=2)
    needle = f'"{first}": {{'
    return first, text.replace(needle, needle + '\n      "kind": "notify",', 1)


@pytest.mark.parametrize("command", [
    "validate", "set {first}.timeout_seconds 9", "add notify zz --message x", "then {first} review",
    "remove review", "iterate --max-rounds 2", "boundary --network false", "var v", "publish --off",
    "retry tests --from engineer --max 1", "explain", "recompile", "simulate", "run --repo {repo}",
])
def test_t8_duplicate_key_in_loop_file_is_rejected_and_file_unchanged(capsys, tmp_path, command):
    """--loop 文件任意深度的对象里有重复键：读改写命令、validate、recompile、run、simulate 都报 DUPLICATE_KEY
    （与 services.common.read_loop 同码，message 带文件与键名），文件逐字节不变。"""
    first, text = _dup_text()
    path = tmp_path / "loop.json"
    path.write_text(text, encoding="utf-8")
    argv = shlex.split(command.format(first=first, repo=tmp_path)) + ["--loop", str(path)]
    rc, out, _ = main(capsys, *argv)
    assert rc == 1 and [e["code"] for e in out["errors"]] == ["DUPLICATE_KEY"], out
    assert str(path) in out["errors"][0]["message"] and "'kind'" in out["errors"][0]["message"]
    assert out["errors"][0]["fix"] == ""
    assert path.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("value", ['{"cost": 1, "cost": 2}', '{"a": {"b": 1, "b": 2}}', '[{"x": 1, "x": 1}]'])
def test_t8_duplicate_key_in_command_value_is_bad_args(capsys, tmp_path, value):
    """命令里的 JSON 值有重复键（任意深度）：BAD_ARGS，不当成普通字符串放过，文件不变。"""
    path = tmp_path / "loop.json"
    shutil.copy(GOLDEN, path)
    before = path.read_bytes()
    rc, out, _ = main(capsys, "set", "boundary.budget", value, "--loop", path)
    assert rc == 1 and [e["code"] for e in out["errors"]] == ["BAD_ARGS"], out
    assert "重复声明了键" in out["errors"][0]["message"] and path.read_bytes() == before
    r = K.run(json.loads(before), f"set boundary.budget {shlex.quote(value)}")
    assert not r["ok"] and r["errors"][0]["code"] == "BAD_ARGS"


def test_t8_strict_json_rejects_duplicates_at_any_depth_and_keeps_order_otherwise():
    with pytest.raises(K.DuplicateKey) as caught:
        K.strict_json('{"a": [{"b": {"c": 1, "c": 2}}]}')
    assert caught.value.key == "c"
    assert list(K.strict_json('{"z": 1, "a": {"y": 2, "b": 3}}')) == ["z", "a"]


def test_t8_sidecar_with_duplicate_key_reports_bad_record(capsys, tmp_path):
    """边车文件（设计记录）的"JSON 坏了"出口：BAD_RECORD，说出重复的键；loop 文件不变。"""
    from pulseloop.services.common import design_path
    path = tmp_path / "loop.json"
    shutil.copy(GOLDEN, path)
    design_path(path).write_text('{"spec": {}, "spec": {"x": 1}}', encoding="utf-8")
    before = path.read_bytes()
    rc, out, _ = main(capsys, "recompile", "--loop", path)
    assert rc == 1 and out["errors"][0]["code"] == "BAD_RECORD" and "'spec'" in out["errors"][0]["message"]
    assert path.read_bytes() == before


def test_t8_model_reply_with_duplicate_key_is_not_json():
    """模型回复的"JSON 坏了"出口：parse_reply 返回 (None, 原因)，不静默只留后一个（creator.py 不在本线文件边界：
    DuplicateKey 是 ValueError，走它现有的出口，原因文字沿用"不是合法 JSON"）。"""
    obj, why = creator.parse_reply('{"say": "a", "say": "b"}', "design")
    assert obj is None and why.startswith("不是合法 JSON")


def test_t8_duplicate_key_hook_matches_services_read_loop():
    """commands 的重复键钩子与 services.common 的同语义：同样的文本，两边都拒、报同一个键；没有重复键时两边结果相同。"""
    from pulseloop.services import common
    for text, key in [('{"a": 1, "a": 2}', "a"), ('{"x": [{"b": 1, "b": {}}]}', "b"), ('{"o": {"k": 1}, "o": 2}', "o")]:
        with pytest.raises(K.DuplicateKey) as mine:
            K.strict_json(text)
        with pytest.raises(common.DuplicateKey) as theirs:
            json.loads(text, object_pairs_hook=common._unique_pairs)
        assert mine.value.key == theirs.value.key == key
    ok = '{"a": {"b": [1, {"c": 2}]}, "d": 3}'
    assert K.strict_json(ok) == json.loads(ok, object_pairs_hook=common._unique_pairs)


# ---- T9 ----

@pytest.mark.parametrize("line", ["boundary --budget-cost wrong", "iterate --max-rounds nope", "publish --no-human wrong"])
def test_t9_bad_option_value_fix_has_no_placeholders(capsys, tmp_path, line):
    path = tmp_path / "loop.json"
    shutil.copy(GOLDEN, path)
    before = path.read_bytes()
    rc, out, _ = main(capsys, *shlex.split(line), "--loop", path)
    err = out["errors"][0]
    assert rc == 1 and err["code"] == "BAD_VALUE" and err["fix"] == "", err
    assert err.get("hint") and path.read_bytes() == before   # publish 的开关在 CLI 层 _check_switches 先拦，hint 是开关拼法


def _typed_cases():
    """每个修改命令每个带类型的选项各一个坏值（add 按每种节点的带类型参数与通用字段）。"""
    cases = [f"boundary --{o} wrong" for o in ("network", "budget-cost", "budget-minutes", "budget-rounds", "budget-tokens")]
    cases += [f"iterate --{o} wrong" for o in ("max-rounds", "review-every", "prune-stall", "metric")]
    cases += ["var v --required wrong", "retry tests --from engineer --max wrong", "retry tests --from engineer --max 1 --when wrong"]
    cases += [f"publish --to main --{o} wrong" for o in ("no-ff-only", "no-human")] + ["publish --off wrong"]
    for kind, spec in CAT.NODES.items():
        for p in spec.get("params", []):
            if p["type"] in ("int", "number", "bool", "object", "json_schema"):
                cases.append(f"add {kind} x --{p['name'].replace('_', '-')} wrong")
        for field, typ in K._NODE_FIELDS.items():
            if typ in ("int", "object"):
                cases.append(f"add {kind} x --{field.replace('_', '-')} wrong")
    return cases


@pytest.mark.parametrize("line", _typed_cases())
def test_t9_every_typed_option_bad_value_fix_is_empty_or_runs(line):
    loop = json.loads(GOLDEN.read_text(encoding="utf-8"))
    r = K.run(loop, line)
    assert not r["ok"] and r["errors"][0]["code"] == "BAD_VALUE", (line, r["errors"])
    fix = r["errors"][0]["fix"]
    assert fix == "" or K.run(loop, fix)["ok"], (line, fix)


# ---- T10 ----

def test_t10_init_name_given_and_word_after_force_has_empty_fix(capsys, tmp_path):
    target = tmp_path / "new.json"
    rc, out, _ = main(capsys, "init", "x", "--force", "demo", "--loop", target)
    err = out["errors"][0]
    assert rc == 1 and err["code"] == "BAD_VALUE" and err["fix"] == "" and "'x'" in err["hint"]
    assert not target.exists()


def test_t10_init_slot_empty_fix_still_moves_the_word(capsys, tmp_path):
    target = tmp_path / "new.json"
    rc, out, _ = main(capsys, "init", "--force", "demo", "--loop", target)
    err = out["errors"][0]
    assert rc == 1 and err["code"] == "BAD_VALUE" and not target.exists()
    assert err["fix"] == f"init demo --force --loop {target}"
    rc, out, _ = main(capsys, *shlex.split(err["fix"]))
    assert rc == 0 and out["ok"] and json.loads(target.read_text())["name"] == "demo"


@pytest.mark.parametrize("line", ["explain engineer --verbose tests --loop {loop}", "var v --required w --loop {loop}",
                                  "create 描述 --auto hello", "executors list zen --read-only foo"])
def test_t10_positional_slot_full_switch_word_fix_is_empty(capsys, tmp_path, line):
    """POSITIONAL 里每个带开关的命令各一例"槽已满"：fix 留空，说明进 hint，什么都没改。"""
    path = tmp_path / "loop.json"
    shutil.copy(GOLDEN, path)
    before = path.read_bytes()
    rc, out, _ = main(capsys, *shlex.split(line.format(loop=path)))
    err = out["errors"][0]
    assert rc == 1 and err["code"] == "BAD_VALUE" and err["fix"] == "", err
    assert "已经给了" in err["message"] and err["hint"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("line,moved", [("explain --verbose tests --loop {loop}", "explain tests --verbose --loop {loop}")])
def test_t10_positional_slot_empty_still_gets_moved_command(capsys, tmp_path, line, moved):
    """槽空着时照旧给挪好的命令（var 缺必填名字时先报 MISSING_ARG，不走到这里）。"""
    path = tmp_path / "loop.json"
    shutil.copy(GOLDEN, path)
    rc, out, _ = main(capsys, *shlex.split(line.format(loop=path)))
    assert out["errors"][0]["fix"] == moved.format(loop=path)


# ---- T11 ----

REAL = ROOT / "evals" / "fixtures" / "coding_loop" / "real_run"
LINES = (REAL / "events.jsonl").read_bytes().splitlines(True)
PAUSED, ANSWERED = 35, 37


def _prefix(tmp_path, n):
    d = tmp_path / f"r{n}"
    d.mkdir()
    shutil.copy(REAL / "loop.json", d / "loop.json")
    (d / "events.jsonl").write_bytes(b"".join(LINES[:n]))
    return d


def _hold(path):
    import fcntl
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_t11_answered_without_runner_says_handoff_and_suggests_plain_resume(capsys, tmp_path):
    d = _prefix(tmp_path, ANSWERED)
    rc, out, err = main(capsys, "inspect", d)
    assert rc == 0 and out["result"]["status"] == "running"
    assert HANDOFF in err and "暂停（" not in err
    assert [n["command"] for n in out["next"]] == [f"resume {shlex.quote(str(d.resolve()))}"]
    assert out["result"]["summary"]["pause"]["answer"] is not None    # 暂停事实照旧保留
    assert out["result"]["pause"] == out["result"]["summary"]["pause"]


def test_t11_answered_with_runner_holding_dir_suggests_inspect(capsys, tmp_path):
    d = _prefix(tmp_path, ANSWERED)
    fd = _hold(d / detach.RUNNER_LOCK)
    try:
        rc, out, err = main(capsys, "inspect", d)
    finally:
        os.close(fd)
    assert HANDOFF in err and "暂停（" not in err
    assert [n["command"] for n in out["next"]] == [f"inspect {shlex.quote(str(d.resolve()))}"]
    assert not any("--action" in n["command"] for n in out["next"])


def test_t11_real_pause_unchanged(capsys, tmp_path):
    """真暂停（回答还没落盘）：摘要仍说暂停，next 仍是各个回答选项。"""
    d = _prefix(tmp_path, PAUSED)
    rc, out, err = main(capsys, "inspect", d)
    pause = out["result"]["summary"]["pause"]
    assert out["result"]["status"] == "paused" and f"暂停（{pause['reason']}）" in err and HANDOFF not in err
    assert [n["command"] for n in out["next"]] == [
        f"resume {shlex.quote(str(d.resolve()))} --action {o['action']} --pause-seq {pause['seq']}"
        + (f" --select {shlex.quote(o['label'])}" if o["action"] == "select" else "") for o in pause["options"]]


def test_t11_cli_and_mcp_agree_in_the_handoff_state(tmp_path):
    """MCP inspect 在该状态下不给再回答（next_after 的 running 分支）；CLI 同向：都不含 --action。"""
    import asyncio
    from mcp.shared.memory import create_connected_server_and_client_session as connect
    from pulseloop.interfaces.mcp import create_server
    d = _prefix(tmp_path, ANSWERED)

    async def go():
        async with connect(create_server()) as s:
            r = await s.call_tool("inspect", {"run_dir": str(d)})
            return json.loads(r.content[0].text)
    m = asyncio.run(go())
    c = C.dispatch(["inspect", str(d)])
    assert [n["command"] for n in m["next"]] == [n["command"] for n in c["next"]]
    assert not any("--action" in n["command"] for n in m["next"] + c["next"])

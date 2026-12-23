"""cli-fix6（Q 线，第六轮审计 audit6）：CLI、命令解析与 loop 查找的直接回归。测试名带审计编号。"""
import json
import shlex
import shutil
from pathlib import Path

import pytest

from pulseloop.interfaces import cli as C
from pulseloop.kernel import types
from tests.interfaces.test_cli import ok
from tests.interfaces.test_mcp_cli_fix import fake_create  # noqa: F401 - fixture

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "evals" / "fixtures" / "coding_loop" / "loop.json"


def main(capsys, *argv):
    rc = C.main([str(a) for a in argv])
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert types.validate("response", out) == [], out
    return rc, out


# ---- F-01：BAD_LOOP 的 fix 不再是会清空定义的 init；init 不覆盖已存在的文件 ----

def _states(d: Path) -> dict[str, Path]:
    """--loop 文件的各种已存在状态（合法、只差一个逗号、空、顶层数组、NaN、非 UTF-8、读不通的链接）。"""
    raw = GOLDEN.read_bytes().rstrip()
    files = {"valid": raw, "trailing_comma": raw + b",", "empty": b"", "array": b"[]", "nan": b'{"x": NaN}',
             "latin1": b"\xff\xfe{}"}
    out = {}
    for label, data in files.items():
        (d / f"{label}.json").write_bytes(data)
        out[label] = d / f"{label}.json"
    (d / "dangling.json").symlink_to(d / "nowhere.json")
    (d / "cycle.json").symlink_to("cycle.json")
    out.update(dangling=d / "dangling.json", cycle=d / "cycle.json")
    return out


def _snapshot(p: Path):
    return ("link", str(p.readlink())) if p.is_symlink() else p.read_bytes() if p.exists() else None


@pytest.mark.integration
def test_f01_bad_loop_fix_keeps_file_byte_identical(cli, tmp_path):
    """F-01（F 线 matrix.py 形状）：四节点 JSON 末尾多一个逗号；validate 的 fix 为空、hint 指出出错行列；
    就算照返回的 fix 与 next 原样执行，文件逐字节不变。"""
    bad = tmp_path / "recoverable.json"
    raw = GOLDEN.read_bytes().rstrip() + b","
    bad.write_bytes(raw)
    out = ok(cli("validate", "--loop", bad), 1)
    err = out["errors"][0]
    assert err["code"] == "BAD_LOOP" and err["fix"] == "", err
    lines = raw.decode().splitlines()
    assert f"第 {len(lines)} 行" in err["message"] and f"第 {len(lines)} 行" in err["hint"], err
    for command in [err["fix"]] + [n["command"] for n in out["next"]]:
        if command:
            cli(*shlex.split(command))
    assert bad.read_bytes() == raw


@pytest.mark.integration
@pytest.mark.parametrize("state", ["valid", "trailing_comma", "empty"])
def test_f01_init_refuses_existing_file(cli, tmp_path, state):
    """F-01：对已存在的合法、非法、空文件执行 init 都不改文件，FILE_EXISTS、fix 为只读的 validate，hint 说明 --force。"""
    target = _states(tmp_path)[state]
    before = target.read_bytes()
    out = ok(cli("init", "x", "--loop", target), 1)
    err = out["errors"][0]
    assert err["code"] == "FILE_EXISTS" and shlex.split(err["fix"])[0] == "validate" and "--force" in err["hint"], err
    assert target.read_bytes() == before
    ok(cli(*shlex.split(err["fix"])), 0 if state == "valid" else 1)   # fix 只读，照做也不改文件
    assert target.read_bytes() == before


@pytest.mark.integration
def test_f01_init_new_path_and_explicit_force(cli, tmp_path):
    """F-01：新路径上的 init 照旧；显式 --force（或 --force=true）才覆盖已存在的文件，--force=false 不覆盖。"""
    new = tmp_path / "sub" / "new.json"
    assert ok(cli("init", "fresh", "--loop", new))["result"]["name"] == "fresh"
    assert json.loads(new.read_text())["name"] == "fresh"
    assert ok(cli("init", "keep", "--loop", new, "--force=false"), 1)["errors"][0]["code"] == "FILE_EXISTS"
    assert json.loads(new.read_text())["name"] == "fresh"
    ok(cli("init", "again", "--force", "--loop", new))
    assert json.loads(new.read_text())["name"] == "again"
    ok(cli("init", "third", "--loop", new, "--force=true", "--template", "coding"))
    assert json.loads(new.read_text())["template"] == "coding"
    assert ok(cli("init", "x", "--loop", new, "--force=maybe"), 1)["errors"][0]["code"] == "BAD_VALUE"


FALSY = ["false", "no", "0", "off", "FALSE", "Off"]


@pytest.mark.integration
@pytest.mark.parametrize("value", FALSY)
@pytest.mark.parametrize("with_name", [False, True], ids=["no_name", "with_name"])
def test_f01_q2_init_force_falsy_value_keeps_file(cli, tmp_path, value, with_name):
    """F-01 Q2：分开写的 --force <假值> 按开关拼法算假：已存在的合法文件逐字节不变、不报 ok，
    假值不被当成 loop 名字（result 里没有叫它的定义）。"""
    target = tmp_path / "c.json"
    shutil.copy(GOLDEN, target)
    before = target.read_bytes()
    argv = ["init", *(["x"] if with_name else []), "--force", value, "--loop", target]
    out = ok(cli(*argv), 1)
    assert out["ok"] is False and target.read_bytes() == before, out
    code = out["errors"][0]["code"]
    assert code == ("FILE_EXISTS" if with_name else "MISSING_ARG"), out   # 没名字时缺的是名字，不是把 false 当名字
    assert value not in json.dumps(out.get("result") or {}), out


@pytest.mark.integration
@pytest.mark.parametrize("value", ["true", "yes", "1", "on", "TRUE"])
def test_f01_q2_init_force_truthy_value_overwrites(cli, tmp_path, value):
    """F-01 Q2：分开写的 --force <真值> 照样覆盖（单写 --force 与 --force=true 的断言见上一条，不变）。"""
    target = tmp_path / "c.json"
    shutil.copy(GOLDEN, target)
    assert ok(cli("init", "x", "--force", value, "--loop", target))["result"]["name"] == "x"
    assert json.loads(target.read_text())["name"] == "x"


@pytest.mark.integration
@pytest.mark.parametrize("word", ["demo", "flase"])
def test_f01_q2_init_force_non_switch_word_is_bad_value(cli, tmp_path, word):
    """F-01 Q2：--force 后面跟的词不是开关拼法时报 BAD_VALUE，不当名字、不覆盖。目标已存在时 fix 为空
    （挪好的命令会覆盖它，只写进 hint）；目标是新路径时 fix 是把词挪到 --force 前面的命令，照做就建成。"""
    target = tmp_path / "c.json"
    shutil.copy(GOLDEN, target)
    before = target.read_bytes()
    err = ok(cli("init", "--force", word, "--loop", target), 1)["errors"][0]
    assert err["code"] == "BAD_VALUE" and err["fix"] == "" and f"init {word} --force" in err["hint"], err
    assert target.read_bytes() == before
    new = tmp_path / "new.json"
    err = ok(cli("init", "--force", word, "--loop", new), 1)["errors"][0]
    assert err["code"] == "BAD_VALUE" and not new.exists(), err
    assert shlex.split(err["fix"]) == ["init", word, "--force", "--loop", str(new)], err
    assert ok(cli(*shlex.split(err["fix"])))["result"]["name"] == word


def _sample_argv(spec: dict) -> list[str]:
    """每条命令一组最小参数：位置参数填占位，必填选项给一个值。"""
    words = [spec["name"]]
    for arg in spec["args"]:
        if not arg["required"]:
            continue
        name = arg["name"]
        if name.startswith("--"):
            words += [name, "x"]
        else:
            words.append({"kind": "notify", "种类": "notify", "值": "1", "路径": "title"}.get(name, "a"))
    return words


@pytest.mark.fast_contract
def test_f01_no_fix_ever_inits_an_existing_path(tmp_path, monkeypatch, capsys):
    """F-01 遍历：每条 authoring 命令与读 --loop 的 run 组命令 × 每种已存在/读不通的文件状态，
    返回的 fix 与 next 里没有一条是 init 到已存在的路径；照这些 init 执行，文件也逐字节不变。"""
    monkeypatch.chdir(tmp_path)
    states = {**_states(tmp_path), "absent": tmp_path / "absent.json"}
    specs = [s for s in C.all_commands() if s["group"] == "authoring" and s["name"] != "catalog"]
    argvs = [_sample_argv(s) for s in specs] + [["simulate"], ["recompile"], ["run", "--repo", str(tmp_path)]]
    seen = 0
    for label, target in states.items():
        original = _snapshot(target)
        for argv in argvs:
            if label == "valid" and argv[0] in ("run", "simulate", "recompile"):
                continue   # 合法文件上不真跑
            _, out = main(capsys, *argv, "--loop", target)
            commands = [e["fix"] for e in out["errors"]] + [n["command"] for n in out["next"]]
            for command in filter(None, commands):
                words = shlex.split(command)
                if words[0] != "init":
                    continue
                seen += 1
                loop_arg = next((w.partition("=")[2] or words[i + 1] for i, w in enumerate(words)
                                 if w == "--loop" or w.startswith("--loop=")), "loop.json")
                assert not (Path(loop_arg).exists() or Path(loop_arg).is_symlink()), (label, argv, command)
            if label == "valid" and argv[0] == "init":   # 合法文件上被拒的 init：照它的 fix/next 原样执行也不动文件
                for command in filter(None, commands):
                    main(capsys, *shlex.split(command))
                assert _snapshot(target) == original, (label, argv)
            elif label not in ("valid", "absent"):          # 坏文件、读不通的链接：任何命令都不改它
                assert _snapshot(target) == original, (label, argv)
            if label == "valid":
                target.write_bytes(original)                 # 合法文件上成功的改动不算，复原后测下一条
            elif label == "absent":
                target.unlink(missing_ok=True)               # 只有 init 会建它
    assert seen > 0   # 不存在的路径仍给 init（新路径上建一个，不覆盖任何东西）


# ---- E-08b：失败的 init，摘要按磁盘上仍在的那份文件算 ----

@pytest.mark.integration
@pytest.mark.parametrize("extra", [[], ["--force"]], ids=["refused", "force-unknown-template"])
def test_e08b_failed_init_summary_matches_validate(cli, tmp_path, extra):
    """E-08b：对已有合法文件执行失败的 init（被拒，或 --force 但模板不存在），文件不变，summary.valid 与随后 validate 相同。"""
    ok(cli("init", "demo", "--template", "coding"))
    before = (tmp_path / "loop.json").read_bytes()
    out = ok(cli("init", "demo", "--template", "missing", *extra), 1)
    assert out["errors"][0]["code"] == ("UNKNOWN_TEMPLATE" if extra else "FILE_EXISTS")
    assert (tmp_path / "loop.json").read_bytes() == before
    checked = cli("validate").json
    assert out["summary"] == checked["summary"] and out["summary"]["valid"] is True is checked["ok"]


# ---- F-02：两个 CLI 同时改同一个 loop，两份改动都要生效 ----

def _slow_add(path, name, at_write, go_on):
    """子进程：add 走到写回之前发信号并停住，由测试放行（固定"先读的那个最后写"的交错）。"""
    original = C.write_loop

    def held(*args):
        at_write.set()
        go_on.wait(10)
        return original(*args)

    C.write_loop = held
    raise SystemExit(C.main(["add", "notify", name, "--message", "done", "--loop", str(path)]))


def _plain_add(path, name):
    raise SystemExit(C.main(["add", "notify", name, "--message", "done", "--loop", str(path)]))


@pytest.mark.integration
@pytest.mark.parametrize("via_alias", [False, True], ids=["same-path", "symlink-alias"])
def test_f02_concurrent_edits_both_land(tmp_path, via_alias, capsys):
    """F-02（F 线 race.py 形状）：A 已读完、停在写回之前时 B 开始 add；修前 B 读到旧文件、两个都报成功只留一个节点。
    现在读改写在跨进程锁里：B 等 A 写完再读，两个节点都在。经符号链接别名改同一个文件也互斥。"""
    import multiprocessing as mp
    path = tmp_path / "loop.json"
    assert C.main(["init", "demo", "--loop", str(path)]) == 0
    other = path
    if via_alias:
        other = tmp_path / "alias" / "a.json"
        other.parent.mkdir()
        other.symlink_to(path)
    ctx = mp.get_context("spawn")
    at_write, go_on = ctx.Event(), ctx.Event()
    a = ctx.Process(target=_slow_add, args=(path, "one", at_write, go_on))
    a.start()
    assert at_write.wait(30)
    b = ctx.Process(target=_plain_add, args=(other, "two"))
    b.start()
    b.join(1.5)
    assert b.is_alive()          # B 在等 A 的锁，没有读到 A 写之前的旧文件
    go_on.set()
    a.join(30)
    b.join(30)
    assert [a.exitcode, b.exitcode] == [0, 0]
    assert sorted(json.loads(path.read_text())["nodes"]) == ["one", "two"]


def _hold_lock_then_die(path, ready):
    import os
    import signal
    with C._edit_lock(path):
        ready.set()
        os.kill(os.getpid(), signal.SIGKILL)


@pytest.mark.integration
def test_f02_lock_released_when_holder_dies(tmp_path, capsys):
    """F-02：持锁进程被 SIGKILL，锁随进程放开；随后的 add 立刻成功，不等满 SAVE_LOCK_WAIT。"""
    import multiprocessing as mp
    import time
    path = tmp_path / "loop.json"
    assert C.main(["init", "demo", "--loop", str(path)]) == 0
    ctx = mp.get_context("spawn")
    ready = ctx.Event()
    p = ctx.Process(target=_hold_lock_then_die, args=(path, ready))
    p.start()
    assert ready.wait(30)
    p.join(30)
    assert p.exitcode == -9
    start = time.monotonic()
    assert C.main(["add", "notify", "n", "--message", "x", "--loop", str(path)]) == 0
    assert time.monotonic() - start < 5
    assert list(json.loads(path.read_text())["nodes"]) == ["n"]
    assert not any(x.name.startswith(".") for x in tmp_path.iterdir())   # 不留锁文件、临时文件


@pytest.mark.fast_contract
def test_f02_read_only_commands_take_no_lock(tmp_path, monkeypatch, capsys):
    """F-02：validate、explain 只读，不拿锁；改定义的命令才拿。单进程行为不变。"""
    taken = []
    real = C._save_lock

    def spy(paths):
        taken.append([str(p) for p in paths])
        return real(paths)

    monkeypatch.setattr(C, "_save_lock", spy)
    monkeypatch.chdir(tmp_path)
    main(capsys, "init", "demo")
    assert len(taken) == 1
    main(capsys, "validate")
    main(capsys, "explain")
    assert len(taken) == 1
    rc, out = main(capsys, "add", "notify", "n", "--message", "x")
    assert rc == 0 and len(taken) == 2 and out["result"] == {"node": "n"}


# ---- F-04 / E-14：注册表 ----

def _lib(tmp_path, monkeypatch) -> Path:
    home, cwd = tmp_path / "home", tmp_path / "work"
    (cwd / "loops").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PULSELOOP_LOOPS", "")
    monkeypatch.chdir(cwd)
    shutil.copy(GOLDEN, cwd / "loops" / "safe.json")
    return cwd / "loops"


@pytest.mark.fast_contract
def test_f04_symlink_loop_is_one_skipped_entry(tmp_path, monkeypatch, capsys):
    """F-04（F 线 edges.py 形状）：loops 目录里一个自指符号链接，只记成它自己的读取错误：
    loops 退出 0、列出健康条目与带原因的坏条目；MCP 服务照常构造。"""
    from pulseloop.interfaces import mcp, registry
    lib = _lib(tmp_path, monkeypatch)
    (lib / "cycle.json").symlink_to("cycle.json")
    loops, skipped = registry.scan()
    assert [x["name"] for x in loops] == ["safe"]
    assert len(skipped) == 1 and "cycle.json" in skipped[0] and "Symlink loop" in skipped[0], skipped
    rc, out = main(capsys, "loops")
    assert rc == 0 and [x["name"] for x in out["result"]["loops"]] == ["safe"] and out["result"]["skipped"] == skipped
    mcp.create_server()


@pytest.mark.fast_contract
def test_f04_os_error_while_reading_one_entry_does_not_spread(tmp_path, monkeypatch):
    """F-04：解析路径或读取时的任何 OS 级错误都只算那一条；坏文件照旧占名（同名低优先级的被它遮住）。"""
    from pulseloop.interfaces import registry
    import pulseloop.services.common as common
    lib = _lib(tmp_path, monkeypatch)
    shutil.copy(GOLDEN, lib / "denied.json")
    real = common.read_loop

    def flaky(source):
        if Path(source).name == "denied.json":
            raise PermissionError(13, "Permission denied", str(source))
        return real(source)

    monkeypatch.setattr(registry, "read_loop", flaky)
    loops, skipped = registry.scan()
    assert [x["name"] for x in loops] == ["safe"] and "PermissionError" in skipped[0]


@pytest.mark.fast_contract
def test_e14_alias_without_sidecar_uses_target_design(tmp_path, monkeypatch):
    """E-14（E 线 phases.py 形状）：别名没有自己的旁文件时按指向的文件找设计记录，别名与真名都报 design=true；
    别名有自己的旁文件时用自己的。"""
    from pulseloop.interfaces import registry
    from pulseloop.services.common import design_path
    lib = _lib(tmp_path, monkeypatch)
    real = lib / "real.json"
    shutil.copy(GOLDEN, real)
    design_path(real).write_text(json.dumps({"spec": {"goal": "真名的目标"}, "notes": []}, ensure_ascii=False))
    (lib / "alias.json").symlink_to(real)
    (lib / "own.json").symlink_to(real)
    design_path(lib / "own.json").write_text(json.dumps({"spec": {"goal": "别名自己的"}}, ensure_ascii=False))
    rows = {x["name"]: (x["design"], x["goal"]) for x in registry.scan()[0]}
    assert rows == {"alias": (True, "真名的目标"), "own": (True, "别名自己的"), "real": (True, "真名的目标"),
                    "safe": (False, "")}


# ---- A-20：add 的通用节点字段写到节点层 ----

@pytest.mark.fast_contract
def test_a20_cli_add_infra_retries_lands_on_node(tmp_path, monkeypatch, capsys):
    """A-20：公开 CLI 的 add notify n --message ok --infra-retries 0 成功，loop.json 里 infra_retries 在节点层。"""
    monkeypatch.chdir(tmp_path)
    main(capsys, "init", "demo")
    rc, out = main(capsys, "add", "notify", "n", "--message", "ok", "--infra-retries", "0")
    assert rc == 0 and out["summary"]["valid"], out
    assert json.loads((tmp_path / "loop.json").read_text())["nodes"]["n"] == {
        "kind": "notify", "infra_retries": 0, "params": {"message": "ok"}}


# ---- F-07：写成选项的位置参数 ----

@pytest.mark.integration
def test_f07_positional_written_as_option_is_missing_arg(cli, tmp_path):
    """F-07（F 线 surface.py 形状）：add --kind=gate --id=x 退出 1、MISSING_ARG、stderr 没有 traceback；
    fix 是把值挪回位置参数的可执行命令，照做成功。"""
    ok(cli("init", "demo"))
    done = cli("add", "--kind=gate", "--id=x")
    out = ok(done, 1)
    err = out["errors"][0]
    assert err["code"] == "MISSING_ARG" and err["fix"] == "add gate x", err
    assert not any("Traceback" in line or "TypeError" in line for line in done.stderr), done.stderr
    ok(cli(*shlex.split(err["fix"]), "--mode", "human", "--prompt", "确认"))
    assert json.loads((tmp_path / "loop.json").read_text())["nodes"]["x"]["kind"] == "gate"


@pytest.mark.fast_contract
@pytest.mark.parametrize("line, code, fix", [
    ("add gate --id=x --mode human", "MISSING_ARG", "add gate x --mode human"),
    ("add gate x --id=y", "BAD_ARGS", "add gate x"),
    ("add --kind gate", "MISSING_ARG", "add 种类 id [--参数 值]..."),
    ("add", "MISSING_ARG", "add 种类 id [--参数 值]..."),
])
def test_f07_option_never_fills_a_positional(line, code, fix):
    """F-07：位置参数与节点选项分开记录：选项不冒充位置参数，两处都给就 BAD_ARGS；缺的位置参数不够拼出命令时 fix 照旧是用法。"""
    from pulseloop.interfaces import commands as K
    with pytest.raises(K.CommandError) as e:
        K.parse(line)
    assert (e.value.error["code"], e.value.error["fix"]) == (code, fix)
    assert K.parse("add gate x --mode human") == ("add", {"kind": "gate", "id": "x", "mode": ["human"]})
    run = {c["name"]: c for c in C.all_commands() if c["group"] == "run"}
    _, kw = K.parse("resume RD --run-dir=RD --action=approve", commands=run, one_word=True)   # 登记为选项的同名项照常
    assert kw["run_dir"] == "RD" and kw["action"] == ["approve"]


# ---- F-09：tui 的参数两个入口同一次解析 ----

R11_INPUTS = [
    (["tui", "design", "--loop", "foo.json", "--repo", "."], "不认识选项 --repo"),
    (["tui", "run", "extra", "--loop", "foo.json", "--repo", "."], "多了参数 'extra'"),
    (["tui", "demo", "evals/fixtures/coding_loop", "--loop", "x"], "不认识选项 --loop"),
    (["tui", "run", "--loop", "foo.json", "--repo", ".", "--speed", "3"], "不认识选项 --speed"),
]


@pytest.mark.fast_contract
@pytest.mark.parametrize("argv, message", [
    (["tui", "run", "--loop", "safe.json", "--repo", ".", "--var", "a=1", "b=2"], "多了参数 'b=2'"),
    *R11_INPUTS,
], ids=["f09-var-extra-word", "r11-design-repo", "r11-run-extra", "r11-demo-loop", "r11-run-speed"])
def test_f09_tui_direct_and_cli_agree(argv, message, monkeypatch, capsys):
    """F-09（F 线 edges.py 形状）：tui run … --var a=1 b=2 直接入口与 CLI 都是 BAD_ARGS（修前 CLI 把 b=2 重建成第二个
    --var 放行）；上一轮 R11 的四个输入照旧 BAD_ARGS。都不进界面。"""
    import pulseloop.interfaces.tui.__main__ as T
    with pytest.raises(T.Usage) as e:
        T.parse(argv[1:])
    assert e.value.error["code"] == "BAD_ARGS" and message in e.value.error["message"]
    monkeypatch.setattr(T, "main", lambda a: pytest.fail("参数错不应进界面"))
    rc, out = main(capsys, *argv)
    assert rc == 1 and out["errors"][0]["code"] == "BAD_ARGS" and message in out["errors"][0]["message"], out


@pytest.mark.fast_contract
def test_f09_cli_hands_raw_argv_with_only_loop_resolved(tmp_path, monkeypatch, capsys):
    """F-09：argv 回执只换 --loop 的值；执行用同一份解析结果，保留分开写与 = 写法。"""
    import pulseloop.interfaces.tui.__main__ as T
    lib = _lib(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(T, "run_parsed", lambda a: calls.append(a) or 0)
    raw = ["run", "--var=a=1", "--loop", "safe", "--repo", ".", "--var", "b=2", "--run-root", "pl"]
    rc, out = main(capsys, "tui", *raw)
    assert rc == 0 and out["result"]["argv"] == [
        "run", "--var=a=1", "--loop", str(lib / "safe.json"), "--repo", ".", "--var", "b=2", "--run-root", "pl"]
    assert (calls[-1].mode, calls[-1].loop, calls[-1].repo, calls[-1].var, calls[-1].run_root) == (
        "run", str(lib / "safe.json"), ".", ["a=1", "b=2"], "pl")
    rc, out = main(capsys, "tui", "design", "--loop=safe")
    assert rc == 0 and out["result"]["argv"] == ["design", f"--loop={lib / 'safe.json'}"]
    assert (calls[-1].mode, calls[-1].loop) == ("design", str(lib / "safe.json"))
    rc, out = main(capsys, "tui", "demo", str(GOLDEN.parent), "--speed=0")
    assert rc == 0 and out["result"]["argv"] == ["demo", str(GOLDEN.parent), "--speed=0"]
    assert (calls[-1].mode, calls[-1].source, calls[-1].speed) == ("demo", str(GOLDEN.parent), 0)


# ---- F-12：开关拼法 ----

@pytest.mark.fast_contract
def test_f12_switch_spellings_listed_match_parser():
    """F-12（裁定 13）：帮助（commands.py 的写法约定）、错误提示、层细则列同一组拼法，且正是解析器实际接受的集合。"""
    import re
    from pulseloop.interfaces import commands as K
    words = {"true", "false", "yes", "no", "1", "0", "on", "off", "y", "n", "t", "f", "enable", "disable", "2", "-1", ""}
    words |= {w.upper() for w in words} | {w.title() for w in words}
    accepted = set()
    for w in words:
        try:
            K._bool([w], "x", "")
            accepted.add(w.lower())
        except K.CommandError:
            pass
    assert accepted == set(K.SWITCH_TRUE) | set(K.SWITCH_FALSE)
    listed = {w for pair in re.findall(r"([a-z0-9]+)/([a-z0-9]+)", K.SWITCH_WORDS) for w in pair}
    assert listed == accepted and "不分大小写" in K.SWITCH_WORDS
    doc = (ROOT / "docs" / "architecture" / "layers" / "interfaces.md").read_text(encoding="utf-8")
    assert K.SWITCH_WORDS in K.__doc__ and K.SWITCH_WORDS in doc
    with pytest.raises(K.CommandError) as e:
        K._bool(["maybe"], "network", "")
    assert K.SWITCH_WORDS in e.value.error["message"]


@pytest.mark.fast_contract
@pytest.mark.parametrize("argv", [["boundary", "--network=maybe"], ["boundary", "--network", "maybe"],
                                  ["explain", "--verbose", "engineer"]])
def test_f12_cli_switch_errors_list_all_spellings(tmp_path, monkeypatch, capsys, argv):
    """F-12：CLI 的开关错误（等号写法、分开写、被开关吃掉的位置参数）都列全兼容拼法；yes 照旧被接受并持久化 true。"""
    from pulseloop.interfaces import commands as K
    monkeypatch.chdir(tmp_path)
    main(capsys, "init", "demo", "--template", "coding")
    rc, out = main(capsys, *argv)
    err = out["errors"][0]
    assert rc == 1 and err["code"] == "BAD_VALUE" and K.SWITCH_WORDS in err["message"] + err.get("hint", ""), err
    assert main(capsys, "boundary", "--network", "yes")[0] == 0
    assert json.loads((tmp_path / "loop.json").read_text())["boundary"]["network"] is True


# ---- F-10 + A-07：commands.yaml 的 returns 与实际 result 对齐 ----

def declared_keys(returns: str, action: str | None = None) -> tuple[set[str], set[str]]:
    """returns 第一对 {} 里的顶层键（action 给了就取以它开头的那一段）→ (全部键, 必有的键)；键后 ? 为可选。"""
    text = returns
    if action is not None:
        text = next(seg for seg in returns.split("；") if seg.removeprefix("按 action 不同：").startswith(action + " "))
    start = text.index("{")
    depth, buf, parts = 0, "", []
    for ch in text[start:]:
        depth += ch in "{[(" and 1 or 0
        depth -= ch in "}])" and 1 or 0
        if depth == 0:
            break
        if depth == 1 and ch == ",":
            parts.append(buf)
            buf = ""
        elif not (depth == 1 and ch == "{"):
            buf += ch
    parts.append(buf)
    keys = [p.split(":")[0].strip().removesuffix("[]") for p in parts]
    return {k.removesuffix("?") for k in keys}, {k for k in keys if not k.endswith("?")}


EXEC_CONFIG = {"schema": "pulseloop.executors/1",
               "subscriptions": {"zen-free": {"backend": "opencode", "models": ["opencode/*-free"], "cooldown": "30m"},
                                 "cc": {"backend": "commandcode", "models": ["deepseek/*"], "cooldown": "1h"}},
               "pools": {"cheap": [{"backend": "opencode", "model": "opencode/deepseek-v4.1-flash-free"},
                                   {"backend": "commandcode", "model": "deepseek/deepseek-v4.1-flash"}]}}


@pytest.mark.integration
def test_f10_a07_every_result_matches_declared_returns(tmp_path, monkeypatch, capsys, fake_create):
    """F-10 + A-07（F 线 surface.py 的做法）：每条命令跑一次成功路径，实际 result 的键是 commands.yaml returns 声明的子集，
    声明里不带 ? 的键都在。explain 的 result 是对象、人话在 lines。全部假后端/假程序，零模型调用。"""
    import subprocess
    import pulseloop.interfaces.tui.__main__ as T
    from tests.interfaces.test_commands import CODING
    from tests.services.services_helpers import emit_params
    specs = {s["name"]: s for s in C.all_commands()}
    seen: dict[str, list[tuple[str | None, dict]]] = {}

    def run(*argv, action=None):
        rc, out = main(capsys, *argv)
        assert rc == 0 and out["ok"], (argv, out)
        seen.setdefault(str(argv[0]), []).append((action, out["result"]))
        return out["result"]

    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(tmp_path / "executors.json"))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setenv("PULSELOOP_OPENCODE", str(tmp_path / "no-opencode"))
    monkeypatch.setenv("PULSELOOP_COMMANDCODE", str(tmp_path / "no-command-code"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for line in CODING:
        run(*shlex.split(line))
    for line in ["init t --loop tpl.json --template coding", "validate", "explain", "explain engineer", "explain --verbose",
                 "catalog", "add notify a --message x", "add notify b --message x", "add notify c --message x",
                 "add notify j --message x", "fanout a --to b c --join j", "remove j", "var x --default 1",
                 "boundary --network false", "iterate --max-rounds 2", "publish --to main", "publish --off"]:
        run(*shlex.split(line))
    explained = seen["explain"][0][1]
    assert isinstance(explained, dict) and all(isinstance(x, str) for x in explained["lines"])
    run("create", "给仓库加 README", "--loop", "made.json")
    from tests.interfaces.test_mcp_cli_fix import saved_pair
    saved, _, _ = saved_pair(tmp_path, monkeypatch)
    run("recompile", "--loop", saved)
    lib = tmp_path / "loops"
    shutil.copy(GOLDEN, lib / "safe.json")
    run("loops")
    repo = tmp_path / "repo"
    repo.mkdir()
    for g in (["init", "-q", "-b", "main"], ["config", "user.name", "t"], ["config", "user.email", "t@example.invalid"],
              ["commit", "-qm", "b", "--allow-empty"]):
        subprocess.check_call(["git", "-C", str(repo), *g])
    loop = {"schema": "pulseloop.loop/2", "name": "p", "edges": [{"from": "s", "to": "g"}],
            "nodes": {"s": {"kind": "program", "params": emit_params([{"done": True}]), "timeout_seconds": 30},
                      "g": {"kind": "gate", "params": {"mode": "human", "reason": "merge_review", "prompt": "ok?"},
                            "ends": "success"}}}
    (tmp_path / "p.json").write_text(json.dumps(loop))
    first = run("run", "--loop", "p.json", "--repo", repo, "--run-root", tmp_path / "pl", "--run-id", "r1")
    second = run("run", "--loop", "p.json", "--repo", repo, "--run-root", tmp_path / "pl", "--run-id", "r2", "--wait")
    run("inspect", first["run_dir"])
    run("resume", first["run_dir"], "--action", "approve")
    run("resume", second["run_dir"], "--action", "approve", "--wait")
    run("simulate", "--loop", "p.json")
    run("demo", GOLDEN.parent / "real_run", "--speed", "0")
    monkeypatch.setattr(T, "run_parsed", lambda argv: 0)
    run("tui", "design", "--loop", "p.json")
    run("gc", "--repo", repo, "--run-root", tmp_path / "pl")
    run("executors", "status", action="status")
    (tmp_path / "executors.json").write_text(json.dumps(EXEC_CONFIG))
    run("executors", "status", action="status")
    run("executors", "check", action="check")
    run("executors", "pick", "--pool", "cheap", action="pick")
    run("executors", "reset", "cc", action="reset")
    untested = {n for n, s in specs.items() if "returns" in s} - set(seen) - {"mcp"}
    assert untested == set(), untested
    for name, results in seen.items():
        for action, result in results:
            allowed, required = declared_keys(specs[name]["returns"], action)
            assert isinstance(result, dict), (name, result)
            assert set(result) <= allowed, (name, action, set(result) - allowed)
            assert required <= set(result), (name, action, required - set(result))   # 不带 ? 的键都在


@pytest.mark.fast_contract
def test_f10_returns_spec_separates_shell_from_result():
    """F-10：returns 只写 result；没有一条把响应外壳的 ok/errors/next/summary 当成 result 的键。"""
    for spec in C.all_commands():
        if spec["name"] == "mcp":
            continue
        actions = ("status", "check", "pick", "reset") if spec["name"] == "executors" else (None,)
        for action in actions:
            keys, _ = declared_keys(spec["returns"], action)
            assert not keys & {"ok", "errors", "next", "summary"} or spec["name"] == "inspect" and keys & {"summary"} == {"summary"}, \
                (spec["name"], keys)

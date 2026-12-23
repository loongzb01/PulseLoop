"""cli：`pulseloop <命令> ...`。薄壳，只把 argv 翻成 authoring / services 的调用。

- 解析只有一套：interfaces/commands.py 的 parse/dispatch（commands.yaml 驱动），cli 和创建层共用。
- stdout 只输出一行 JSON，形状是 catalog.schema 的 $defs/response {ok, result, errors, next, summary}；人话走 stderr。
  errors[].fix 与 next[].command 只放命令，解释进 errors[].hint / next[].why。输入输出都拒绝 NaN/Infinity。
- 退出码：errors 为空 0；errors 非空 1；未预期异常 2（stdout 仍是一个 response，errors[0].code=EXCEPTION）。
- group=authoring 的命令作用在 --loop <path>（默认 ./loop.json）：写前查可写，成功且有改动才原子写回（保留原权限）。
- run/simulate/recompile/tui 与 explain/validate 的 --loop 也认名字（不含 / 且不以 .json 结尾），按 registry 解析，
  解析不到 UNKNOWN_LOOP 并列出可用名字；`loops` 列注册表。
- 懒加载：authoring 组只用 authoring。例外两个：explain（人话在 services/explain.py；程序时限只读 runtime 定义）、
  catalog（读 runtime 插件类的静态 META，不碰 services）。group=run 的命令在命令里才 import services。
"""
from __future__ import annotations

import asyncio
import fcntl
import functools
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import commands as K

MCP_WAIT_DEFAULT = 600.0
NO_SUMMARY = {"nodes": 0, "edges": 0, "valid": False}
BAD_ANSWER_HINT = "看当前暂停的选项再回答"
LOCKED_HINT = "等那个运行器停下再 resume"
LOOPLESS = ("gc", "executors", "loops")   # 与 loop 无关的命令：响应不带 summary（成功与报错都不带）
_SPLIT = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.|(?P<step>，再 )|(?P<split>，或|；|（|，(?!再 ))""")


class CliError(Exception):
    """参数或输入错：errors 非空，退出码 1。"""

    def __init__(self, code: str, message: str, fix: str = "", hint: str | None = None, at: str = ""):
        super().__init__(message)
        self.error = {"code": code, "message": message, "at": at, "fix": fix}
        if hint:
            self.error["hint"] = hint


def say(text: str) -> None:
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def all_commands() -> list[dict]:
    from pulseloop.authoring.catalog import load_commands
    return load_commands(group=None)


# ---- fix / next 只放命令 ----

def split_command(text: str, names: set[str]) -> tuple[str, str]:
    """"命令，解释" → (命令, 解释)。开头不是命令名的整段算解释；"，再 " 连接的多步命令不拆。"""
    text = (text or "").strip()
    m = next((m for m in _SPLIT.finditer(text) if m.group("split")), None)
    cmd, rest = (text[:m.start()], text[m.start():]) if m else (text, "")
    cmd, rest = cmd.strip(), rest.lstrip("，；（").rstrip("）").strip()
    if not cmd or cmd.split()[0] not in names:
        return "", text
    return cmd, rest


def purify(resp: dict, names: set[str]) -> dict:
    errors = []
    for e in resp["errors"]:
        cmd, why = split_command(e.get("fix", ""), names)
        hint = "；".join(x for x in (e.get("hint"), why) if x)
        errors.append({**e, "fix": cmd, **({"hint": hint} if hint else {})})
    nxt = []
    for n in resp["next"]:
        cmd, why = split_command(n["command"], names)
        if cmd:
            nxt.append({"command": cmd, **({"why": "；".join(x for x in (n.get("why"), why) if x)}
                                          if n.get("why") or why else {})})
    return {**resp, "errors": errors, "next": nxt}


def response(ok: bool, result: Any = None, errors: list | None = None, next_: list | None = None,
             summary: dict | None = None) -> dict:
    errors = list(errors or [])
    if not ok and not errors:
        errors = [{"code": "FAILED", "message": "命令没有成功", "at": "", "fix": ""}]
    return {"ok": not errors, "result": None if errors else result, "errors": errors,
            "next": list(next_ or []), "summary": summary or dict(NO_SUMMARY)}


# ---- --loop 文件 ----

def _take_option_with_barriers(argv: list[str], name: str, example: str = "loop.json") -> tuple[str | None, list[str], set[int]]:
    value, rest, barriers, i = None, [], set(), 0
    while i < len(argv):
        token = argv[i]
        if token == name or token.startswith(name + "="):
            inline = token.startswith(name + "=")
            v = token[len(name) + 1:] if inline else (argv[i + 1] if i + 1 < len(argv) else "")
            if not v.strip() or (not inline and K._OPT_LIKE.match(v)):
                raise CliError("MISSING_ARG", f"{name} 缺值", "",
                               f"{name} 后面要跟一个路径，如 {name} {example}；文件名以 -- 开头就写 {name}=--名")
            barriers.add(len(rest))
            value, i = v, i + (1 if inline else 2)
        else:
            rest.append(token)
            i += 1
    return value, rest, barriers


def take_option(argv: list[str], name: str, example: str = "loop.json") -> tuple[str | None, list[str]]:
    """从 argv 里取出 --name 值（也认 --name=值），返回 (值, 剩下的 argv)；重复时取最后一个。
    缺值（在末尾、值为空白、或下一个词是 --选项）报 MISSING_ARG，绝不把选项吞成路径。
    与 commands.parse 同一条规则：--name=值 的值原样接受（值以 -- 开头时这么写）；分开写时只有形如 --选项 的词算缺值。"""
    value, rest, _ = _take_option_with_barriers(argv, name, example)
    return value, rest


def _take_force_with_barriers(argv: list[str], loop: str | None = None,
                              barriers: set[int] | None = None) -> tuple[bool, list[str], set[int]]:
    usage = "init 名字 [--template 模板] [--force]"
    in_barriers = barriers or set()
    force, rest, out_barriers, i = False, [], set(), 0
    while i < len(argv):
        if i in in_barriers:
            out_barriers.add(len(rest))
        token = argv[i]
        if token == "--force":
            blocked = (i + 1) in in_barriers
            word = None if blocked else (argv[i + 1] if i + 1 < len(argv) else None)
            if word is None or word.startswith("-"):
                force, i = True, i + 1
            elif word.lower() in K.SWITCH_TRUE + K.SWITCH_FALSE:
                force, i = bool(K._bool([word], "force", usage)), i + 2
            else:
                raise _force_word(argv, i, loop)
            out_barriers.add(len(rest))
        elif token.startswith("--force="):
            force, i = bool(K._bool([token.partition("=")[2]], "force", usage)), i + 1
            out_barriers.add(len(rest))
        else:
            rest.append(token)
            i += 1
    if len(argv) in in_barriers:
        out_barriers.add(len(rest))
    return force, rest, out_barriers


def take_force(argv: list[str], loop: str | None = None) -> tuple[bool, list[str]]:
    """init 的 --force（只 CLI：与 --loop 一样是文件层的选项，MCP 的 init 只建内存里的定义，没有它）。
    拼法同其它开关（commands.SWITCH_WORDS）：单写（后面没词或跟着选项）为真；--force=值 与分开写的 --force 值，
    值是 SWITCH_TRUE/SWITCH_FALSE 之一（不分大小写）就按值算，假值不覆盖。分开写时后面跟的词不是开关拼法
    （init --force 名字、init --force flase）报 BAD_VALUE，不把它当名字、不覆盖任何文件；fix 是把它挪到 --force
    前面的命令，但目标文件已存在时 fix 留空（挪好的命令会覆盖它，只写进 hint 由人决定）。loop 是 --loop 的原值。"""
    force, rest, _ = _take_force_with_barriers(argv, loop)
    return force, rest


def _force_word(argv: list[str], i: int, loop: str | None) -> CliError:
    """--force 后面跟了不是开关拼法的词：多半是名字写到了开关后面。"""
    word, target = argv[i + 1], Path(loop or "loop.json")
    moved = shlex.join(["init", word, *argv[:i], "--force", *argv[i + 2:]]) + (f" {loop_option(loop)}" if loop else "")
    exists = target.exists() or target.is_symlink()
    message = (f"--force 是开关（{K.SWITCH_WORDS}），后面的 {word!r} 不是开关值，没有当成名字，什么都没改；"
               "它若是 loop 名字，要放到 --force 前面")
    try:   # T10：名字已经给了（位置槽已满），挪过去只会多一个参数（EXTRA_ARGS），fix 留空
        named = K.parse(shlex.join(["init", *argv[:i], *argv[i + 2:]]))[1].get("name")
    except K.CommandError:
        named = None
    if named is not None:
        return CliError("BAD_VALUE", message, "", f"名字已经给了 {named!r}，{word!r} 是多出来的；要覆盖写 --force 或 "
                        f"--force=true，{word!r} 是多写的就删掉")
    if exists:
        return CliError("BAD_VALUE", message, "", f"{target} 已存在，挪好的命令会覆盖它；确认丢掉现有定义再自己执行：{moved}")
    return CliError("BAD_VALUE", message, moved, "按 fix 把名字挪到 --force 前面再执行")


def loop_option(path: Any) -> str:
    """fix/next 里的 --loop：值以 - 开头写成 --loop=值，原样执行不会被当成选项。"""
    q = shlex.quote(str(path))
    return f"--loop={q}" if str(path).startswith("-") else f"--loop {q}"


def _file_loop_option(path: Path) -> str:
    """下一步引用已读写的文件；Path 去掉 ./ 后仍须让接收命令按路径解析。"""
    from .registry import is_name
    spelling = str(path)
    return loop_option(f"./{spelling}" if is_name(spelling) else spelling)


def loop_path(value: str) -> Path:
    """--loop 的值：不含 / 且不以 .json 结尾按注册表的名字解析（interfaces/registry.py），否则是路径。"""
    from . import registry
    try:
        return registry.resolve(value)
    except registry.UnknownLoop as e:
        raise CliError(e.error["code"], e.error["message"], e.error["fix"], e.error["hint"]) from None


# 文件已在但读不成 loop 时的提示：fix 一律留空（F-01）。照做 init 会清空定义，validate 只会再报同一个错。
KEEP_FILE = "原文件没动；不要 init（会清空定义），手改好再 validate"


def read_loop(path: Path) -> dict:
    """读 --loop 文件。文件不存在才建议 init（新路径上的 init 不覆盖任何东西）；文件在但坏了，fix 为空，
    hint 指出 JSON 出错的行列，绝不给会覆盖用户文件的命令。"""
    if not path.exists():
        fix = "" if path.is_symlink() else f"init loop {loop_option(path)}"   # 读不通的链接：init 会把链接本身换掉
        raise CliError("BAD_PATH", f"{path} 不存在", fix, "先 init 建一个" if fix else "这是一个读不通的符号链接，先修好或删掉它")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise CliError("BAD_LOOP", f"{path} 不是 UTF-8 文本：第 {e.start} 字节起解不开", "", KEEP_FILE) from None
    try:
        loop = K.strict_json(text)
    except json.JSONDecodeError as e:
        near = text.splitlines()[e.lineno - 1].strip() if 0 < e.lineno <= len(text.splitlines()) else ""
        where = f"第 {e.lineno} 行第 {e.colno} 列"
        raise CliError("BAD_LOOP", f"{path} 不是合法 JSON：{where}：{e.msg}", "",
                       f"在{where}附近改（多一个逗号、少一个引号或括号最常见）" + (f"，该行是 {near[:80]!r}" if near else "")
                       + f"；{KEEP_FILE}", at=f"{path}:{e.lineno}:{e.colno}") from None
    except K.DuplicateKey as e:   # T8：与 services.common.read_loop 同码同口径
        raise CliError("DUPLICATE_KEY", f"loop 文件 {path} 里同一个对象重复声明了键 {e.key!r}，JSON 只会留下后一个", "",
                       f"删掉或改名重复的 {e.key!r}，每个键只声明一次；{KEEP_FILE}") from None
    except ValueError as e:   # NaN/Infinity、数值溢出
        raise CliError("BAD_LOOP", f"{path} 里有不接受的数值（不接受 NaN/Infinity）：{e}", "",
                       f"把这个值改成有限数；{KEEP_FILE}") from None
    if not isinstance(loop, dict):
        raise CliError("BAD_LOOP", f"{path} 顶层不是对象", "", f"loop 定义是一个 JSON 对象 {{schema, name, nodes, edges}}；{KEEP_FILE}")
    return loop


def check_writable(path: Path) -> None:
    """写前查：文件存在要可写，所在目录要可写（rename 需要）；路径上已有的一节是文件时报 BAD_PATH，不说成权限问题。"""
    parent = path.parent if path.parent.exists() else next(p for p in path.parents if p.exists())
    if not parent.is_dir():
        raise CliError("BAD_PATH", f"{parent} 是文件，不是目录，写不了 {path}", "", "换一个路径，或先挪走这个文件")
    if (path.exists() and not os.access(path, os.W_OK)) or not os.access(parent, os.W_OK | os.X_OK):
        raise CliError("READONLY", f"{path} 不可写（文件或所在目录没有写权限），什么都没改", "",
                       "改权限或换一个 --loop 路径")


def _new_file_mode() -> int:
    """新建文件的权限：0o666 & ~umask。mkstemp 固定 0600，要补回 umask 语义。"""
    mask = os.umask(0)
    os.umask(mask)
    return 0o666 & ~mask


def write_loop(path: Path, loop: dict) -> None:
    """原子写：同目录临时文件写完 fsync 再 rename；已有文件保留原权限，新文件按 umask；任何异常都清掉临时文件。
    path 是符号链接时写回链接目标（链接本身不动），不把链接换成一份分叉的普通文件。"""
    path = Path(os.path.realpath(path)) if path.is_symlink() else path
    text = json.dumps(loop, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else _new_file_mode()
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def summary_of(loop: dict | None, *, catalog=None) -> dict:
    if not loop:
        return dict(NO_SUMMARY)
    from pulseloop.authoring import mutations as M
    from pulseloop.authoring.catalog import channel_names
    try:
        return M.validate(loop, channels=channel_names(catalog))["summary"]
    except Exception:  # noqa: BLE001 - 坏到连校验都跑不了的定义，摘要给零值
        return dict(NO_SUMMARY)


# ---- authoring 组 ----

def _explain(loop: dict, kw: dict, path: Path) -> dict:
    from pulseloop.services.explain import explain  # 仅 node_file 时限读取会加载 runtime
    out = asyncio.run(explain(loop, program_dir=path.parent, verbose=bool(K._bool(kw.get("verbose"), "verbose", "explain")), node=kw.get("id")))
    if out.status == "invalid":
        return response(False, errors=out.errors, summary=summary_of(loop))
    for line in out.data["lines"]:
        say(line)
    return response(True, out.data, summary=summary_of(loop), next_=[{"command": f"validate {_file_loop_option(path)}"}])


def _sane_meta(name: str, meta) -> dict:
    """畸形 META 只影响它自己：不是 dict 当没有；每个字段不合形状就丢掉（渲染成"未知"）。"""
    if not isinstance(meta, dict):
        say(f"插件 {name} 的 META 不是对象，按未知处理")
        return {}
    ok: dict = {}
    if isinstance(meta.get("help"), str):
        ok["help"] = meta["help"]
    if isinstance(meta.get("default_model"), str):
        ok["default_model"] = meta["default_model"]
    if isinstance(meta.get("models"), list) and all(isinstance(m, str) for m in meta["models"]) and meta["models"]:
        ok["models"] = meta["models"]
    for field in ("read_only_capable", "no_tools_capable", "web_search"):
        if isinstance(meta.get(field), bool):
            ok[field] = meta[field]
    if isinstance(meta.get("efforts"), list) and meta["efforts"] and all(isinstance(e, str) for e in meta["efforts"]):
        ok["efforts"] = meta["efforts"]
    args = meta.get("args")
    if isinstance(args, list) and all(
        isinstance(a, dict) and isinstance(a.get("name"), str) and isinstance(a.get("required"), bool)
        and isinstance(a.get("type"), str) and isinstance(a.get("help"), str) for a in args
    ):
        ok["args"] = args
    dropped = sorted(set(meta) - set(ok))
    if dropped:
        say(f"插件 {name} 的 META 字段形状不对，按未知处理：{', '.join(dropped)}")
    return ok


@functools.lru_cache(maxsize=None)
def _dsh_configured_model() -> str | None:
    """dsh 没有模型开关，跑的是它自己 profile 里配置的模型：组目录时读出来当 dsh 的模型清单与默认值，
    编译填进 loop 的就是真会跑的模型。没装 dsh、命令失败或读不出都返回 None（catalog 退回静态清单）。
    每个进程只读一次（MCP 一次会话里多次组目录）。"""
    from pulseloop.runtime.backends import dsh
    from pulseloop.runtime.supervisor import baseline_env
    try:
        binary = dsh.find_dsh_binary()
        proc = subprocess.run([binary, *dsh.DUMP_CONFIG], capture_output=True, text=True, timeout=30,
                              env=baseline_env(), stdin=subprocess.DEVNULL)
    except Exception:  # 找不到二进制/超时/起不来：目录照常组，只是用静态清单
        return None
    return dsh.parse_configured_model(proc.stdout) if proc.returncode == 0 else None


def _installed(*groups: str) -> dict:
    """读 runtime 插件类的静态 META（加载插件模块，不实例化、不跑）。只收 pulseloop.runtime.* 入口。
    读不到的字段写"未知"；读不到 read_only_capable 的 backend 没法如实填布尔值，不列入并在 stderr 说明。"""
    from pulseloop.runtime import support
    out: dict = {group: [] for group in (groups or ("backends", "models", "providers", "channels"))}
    unknown_arg = [{"name": "未知", "required": False, "type": "未知", "help": "插件没有声明参数"}]
    for group, items in out.items():
        for ep in support.entry_points(group=f"pulseloop.{group}"):
            if not ep.value.startswith("pulseloop.runtime."):
                continue
            try:
                meta = getattr(ep.load(), "META", None) or {}
            except Exception as e:  # 单个插件加载失败仍列未知信息，并明确给出原因
                say(f"插件 {ep.name} 未知（加载失败），META 读取失败：{type(e).__name__}: {e}")
                meta = {"help": "未知（加载失败）"}
            meta = _sane_meta(ep.name, meta)
            item: dict = {"name": ep.name, "help": meta.get("help", "未知")}
            if group == "backends":
                if not isinstance(meta.get("read_only_capable"), bool):
                    say(f"backend {ep.name} 没有声明 read_only_capable，未列入目录")
                    continue
                item.update(default_model=meta.get("default_model", "未知"), models=meta.get("models", ["未知"]),
                            read_only_capable=meta["read_only_capable"])
                if "no_tools_capable" in meta:
                    item["no_tools_capable"] = meta["no_tools_capable"]
                if ep.name == "dsh" and (configured := _dsh_configured_model()):
                    item["configured_model"] = configured
            elif group == "models":
                item.update(models=meta.get("models", ["未知"]), default_model=meta.get("default_model", "未知"))
                item.update({k: meta[k] for k in ("efforts", "web_search") if k in meta})
            elif group == "providers":
                item["args"] = meta["args"] if "args" in meta else unknown_arg
            elif "args" in meta:
                item["args"] = meta["args"]
            items.append(item)
    return out


def _catalog(kw: dict) -> dict:
    from pulseloop.authoring import catalog as C
    from . import pools
    cat = pools.build_catalog(_installed(), C.scan_node_files(K._text(kw.get("dir")) or "."))
    try:
        say(C.render(cat))
    except C.CatalogBudgetError as e:  # 渲染超 token 上限只影响人看的那份
        say(f"（目录渲染超长：{e}；完整目录见 stdout JSON，以下保留插件详情）")
        for group, items in cat["installed"].items():
            for item in items:
                label = "backend" if group == "backends" else group
                ro = (" 可只读" if item["read_only_capable"] else " 不可只读") if "read_only_capable" in item else ""
                if item.get("no_tools_capable") is True:
                    ro += " 无工具"
                say(f"{label} {item.get('name', item.get('node_file', '未知'))}{ro} "
                    + json.dumps(item, ensure_ascii=False, allow_nan=False))
    return response(True, cat, next_=[{"command": "init loop --template coding", "why": "从模板起步"}])


def _has_notify(loop: dict) -> bool:
    nodes = loop.get("nodes")
    return isinstance(nodes, dict) and any(isinstance(n, dict) and n.get("kind") == "notify" for n in nodes.values())


def _checked(loop: dict) -> dict:
    """与 validate 命令同一套校验：有 notify 才读本机通道清单（只读插件 META），每步的 summary/next 与 validate 结论一致。"""
    from pulseloop.authoring import mutations
    return mutations.validate(loop, channels=[c["name"] for c in _installed("channels")["channels"]]) if _has_notify(loop) \
        else mutations.validate(loop)


def _disk_summary(path: Path) -> dict:
    """命令失败、文件没动时的摘要：按磁盘上仍在的那份文件算（E-08b），与随后 validate 同结论；读不成 loop 给零值。"""
    try:
        return _checked(read_loop(path))["summary"]
    except Exception:  # noqa: BLE001 - 坏文件、校验都跑不了：摘要给零值（validate 也报错）
        return dict(NO_SUMMARY)


def _init_target(path: Path, force: bool) -> dict | None:
    """init 只往新路径写（F-01）：已存在的文件（不论内容合法、坏掉还是空的）不覆盖，除非显式 --force。
    拒绝时什么都不改，fix 给只读的 validate，摘要按磁盘上的文件算。"""
    if path.exists() and not path.is_file():
        raise CliError("BAD_PATH", f"{path} 不是文件，init 写不了", "", "换一个 --loop 路径")
    if (path.exists() or path.is_symlink()) and not force:
        return response(False, errors=[{
            "code": "FILE_EXISTS", "message": f"{path} 已存在，init 不覆盖（什么都没改）", "at": "",
            "fix": f"validate {loop_option(path)}",
            "hint": "要保留它就换一个 --loop 路径；确认丢掉现有定义、从头建，就在 init 命令里显式加 --force"}],
            summary=_disk_summary(path))
    return None


def run_authoring(name: str, kw: dict, path: Path, *, force: bool = False) -> dict:
    if name == "catalog":
        return _catalog(kw)
    if name in ("validate", "explain"):   # 只读：不拿锁（写是同目录临时文件 + rename，读不到半份）
        return _edit(name, kw, path, force)
    with _edit_lock(path):   # F-02：对同一个 loop 文件的读、改、写是一个事务，跨进程互斥
        return _edit(name, kw, path, force)


@contextmanager
def _edit_lock(path: Path):
    """改定义的命令与保存共用 _save_lock：flock 文件真实所在的目录（符号链接按链接目标，别名与真名互斥），
    不留锁文件，进程异常退出锁自动放；等不到报 FILE_BUSY。目录还不存在（init 到新目录）时锁最近的已有上级。"""
    target = Path(os.path.realpath(path))
    where = target.parent
    while not where.is_dir() and where != where.parent:
        where = where.parent
    with _save_lock((where / target.name,)):
        yield


def _edit(name: str, kw: dict, path: Path, force: bool) -> dict:
    if name == "init" and (refused := _init_target(path, force)) is not None:
        return refused
    loop: dict = {} if name == "init" else read_loop(path)
    if name == "explain":
        return _explain(loop, kw, path)
    if name not in ("validate",):
        check_writable(path)
    before = json.dumps(loop, sort_keys=True)
    resp = K.dispatch(loop, name, kw)
    if _has_notify(loop):
        checked = _checked(loop)
        resp = checked if name == "validate" else {
            **resp, "summary": checked["summary"], **({"next": checked["next"]} if resp["ok"] else {})}
    if name == "init" and not resp["ok"] and path.exists():   # 失败的 --force init：文件没动，摘要按磁盘上的算
        resp = {**resp, "summary": _disk_summary(path)}
    if resp["ok"] and json.dumps(loop, sort_keys=True) != before:
        write_loop(path, loop)
    return resp


# ---- run 组：懒加载 services ----

def _create_targets(paths: tuple[Path, Path], force: bool) -> None:
    for path in paths:
        if path.exists() and not path.is_file():
            raise CliError("BAD_PATH", f"{path} 不是文件")
        if (path.exists() or path.is_symlink()) and not force:
            raise CliError("FILE_EXISTS", f"{path} 已存在，不覆盖", "",
                           "确认要覆盖加 --force，或换一个 --loop 路径")
        check_writable(path)


# 保存 loop + 设计记录时等同目录另一个保存放锁的上限；保存只是几次小文件写，等不到多半是别的进程卡住了
SAVE_LOCK_WAIT = 30.0


@contextmanager
def _save_lock(paths: tuple[Path, ...]):
    """跨进程互斥：flock 目标所在目录本身（不留锁文件，进程退出锁自动放）。两份在不同目录（符号链接）时按路径排序加锁。
    等不到报 FILE_BUSY，不无限挂住 MCP 服务。"""
    dirs = sorted({os.path.realpath(p.parent) for p in paths})
    fds: list[int] = []
    try:
        for d in dirs:
            fds.append(os.open(d, os.O_RDONLY))
            deadline = time.monotonic() + SAVE_LOCK_WAIT
            while True:
                try:
                    fcntl.flock(fds[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise CliError("FILE_BUSY", f"{d} 里另一个保存正在写，等了 {SAVE_LOCK_WAIT:g} 秒没等到", "",
                                       "稍后重试；什么都没改") from None
                    time.sleep(0.05)
        yield
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _write_create_pair(paths: tuple[Path, Path], values: tuple[dict, dict], force: bool) -> None:
    """两份均序列化、预检、暂存后替换；替换失败恢复已替换项，不留半套。符号链接写回链接目标。
    存在性检查、暂存、替换与回滚都在 _save_lock 里，锁内重查：同时保存同一路径的另一个进程不会越过"已存在"，
    也不会把两次保存的 loop 与设计记录交错成一套。"""
    paths = tuple(Path(os.path.realpath(p)) if p.is_symlink() else p for p in paths)
    texts = [json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n" for value in values]
    for text in texts:
        K.strict_json(text)
    _create_targets(paths, force)
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
    with _save_lock(paths):
        _replace_pair(paths, texts, force)


def _replace_pair(paths: tuple[Path, ...], texts: list[str], force: bool) -> None:
    _create_targets(paths, force)   # 锁内重查：锁外检查之后别人可能已经存好了
    staged, backups, replaced = {}, {}, []

    def stage(path: Path, data: bytes, mode: int | None) -> Path:
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        target = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            target.chmod(mode if mode is not None else _new_file_mode())
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return target

    try:
        for path, text in zip(paths, texts):
            path.parent.mkdir(parents=True, exist_ok=True)
            mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
            backups[path] = stage(path, path.read_bytes(), mode) if path.exists() else None
            staged[path] = stage(path, text.encode("utf-8"), mode)
        _create_targets(paths, force)
        for path in paths:
            os.replace(staged[path], path)
            replaced.append(path)
    except BaseException:
        for path in reversed(replaced):
            if backups[path] is None:
                path.unlink()
            else:
                os.replace(backups[path], path)
        raise
    finally:
        for tmp in [*staged.values(), *backups.values()]:
            if tmp is not None:
                tmp.unlink(missing_ok=True)


def _create(kw: dict) -> dict:
    """自然语言 → loop：目录 + DeepSeek + creator 三段（设计 → 编译 → 填空 → 回读）。
    交互模式确认设计稿与回读、回答 ask；--auto 或非 tty 全自动（模型自填并标 assumed）。"""
    from pulseloop.authoring import catalog as C
    from pulseloop.interfaces import creator
    from pulseloop.runtime.models import deepseek
    usage = "create [描述] [--loop 输出路径] [--dir 程序目录] [--model 模型] [--auto] [--force] [--transcript 路径]"
    force = bool(K._bool(kw.get("force"), "force", usage))   # 开关带显式值按值算：--force false 不覆盖
    auto = bool(K._bool(kw.get("auto"), "auto", usage))
    env = dict(os.environ)
    if not env.get("DEEPSEEK_API_KEY"):
        raise CliError("NO_API_KEY", "没有 DEEPSEEK_API_KEY，创建需要一个模型", "",
                       "source ~/.zshrc（或 export DEEPSEEK_API_KEY=...）后重试")
    path = Path(K._text(kw.get("loop")) or "loop.json")
    from pulseloop.services.common import design_path as _design_path
    design_path = _design_path(path)
    targets = (path, design_path)
    _create_targets(targets, force)
    transcript = K._text(kw.get("transcript"))
    if transcript and Path(transcript).resolve() in {p.resolve() for p in targets}:
        raise CliError("BAD_PATH", "transcript 不能覆盖 loop 或设计稿")
    description = K._text(kw.get("description"))
    if not description:
        if sys.stdin.isatty():
            say("用一段话说说你想让这个 loop 做什么（回车结束）：")
            description = sys.stdin.readline().strip()
        else:
            description = sys.stdin.read().strip()
        if not description:
            raise CliError("MISSING_ARG", "create 需要一段描述（参数或 stdin）", 'create "给仓库加 README 的小 loop" --auto')
    interactive = not auto and sys.stdin.isatty()

    async def read_answer() -> str | None:
        line = await asyncio.get_running_loop().run_in_executor(None, sys.stdin.readline)
        return None if line == "" else line.strip()

    async def answer(question: str) -> str | None:
        say(question)
        return await read_answer()

    async def confirm(payload: dict) -> str | None:
        say("设计稿如上。回车确认编译并填空，或写修正：" if payload.get("stage") == "spec"
            else "回读如上。回车落盘，或写修正（回到设计重新确认）：")
        return await read_answer()

    def on_fill(item: dict, errors: list[dict]) -> None:
        say(f"{item['node']}.{item['path']} → " + (errors[0]["message"] if errors else "ok"))

    directory = K._text(kw.get("dir")) or "."
    from . import pools
    cat = pools.build_catalog(_installed(), C.scan_node_files(directory))
    from contextlib import ExitStack
    with ExitStack() as stack:
        stream = stack.enter_context(Path(transcript).open("w", encoding="utf-8")) if transcript else None

        def on_turn(entry: dict) -> None:
            if stream is not None:
                stream.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n")
                stream.flush()

        out = asyncio.run(creator.create(description, model_client=deepseek.DeepSeekModel(), catalog=cat,
                                         model=K._text(kw.get("model")), program_dir=directory, env=env,
                                         hooks={"say": say, "fill": on_fill, "turn": on_turn},
                                         answer=answer if interactive else None,
                                         confirm=confirm if interactive else None))
    if not out.ok:
        return {"ok": False, "result": {"loop": out.loop, "spec": out.spec, "turns": out.turns,
                                        "usage": out.usage, "transcript": out.transcript[-3:]},
                "errors": [{"code": "CANCELLED" if out.reason == "CANCELLED" else "COMPILER_BUG" if out.reason.startswith("COMPILER_BUG") else "CREATE_FAILED", "message": out.reason, "at": "", "fix": ""}],
                "next": [], "summary": summary_of(out.loop)}
    from pulseloop.authoring import programs
    from . import creation
    out.loop, out.spec, out.fills = creation.relocate(out.loop, out.spec, out.fills, directory, path.parent)
    mismatch = creation.compiler.verify(out.spec, out.loop, cat.get("executors"))
    if mismatch:
        return response(False, errors=[creation.error("COMPILER_BUG", json.dumps(mismatch, ensure_ascii=False))], summary=summary_of(out.loop))
    path.parent.mkdir(parents=True, exist_ok=True)
    errors = programs.check_loop(out.loop, path.parent)
    if errors:
        return response(False, errors=errors, summary=summary_of(out.loop))
    # 重定位后的人话也对应最终落盘引用。
    from pulseloop.services.explain import explain
    final = asyncio.run(explain(out.loop, program_dir=path.parent))
    if final.errors:
        return response(False, errors=final.errors, summary=summary_of(out.loop))
    out.explain = final.data["lines"]
    from .creation import record
    _write_create_pair(targets, (out.loop, record(out.spec, out.notes, out.fills, out.loop)), force)
    option = _file_loop_option(path)
    return response(True, {"loop_path": str(path), "design_path": str(design_path), "loop": out.loop,
                           "spec": out.spec, "explain": out.explain, "turns": out.turns, "usage": out.usage},
                    next_=[{"command": f"tui design {option}", "why": "在界面上看结构"},
                           {"command": f"run {option} --repo .", "why": "在当前仓库真跑"}],
                    summary=summary_of(out.loop))


def _recompile(kw: dict) -> dict:
    """已保存的 loop 用当前编译器重编：读旁文件的 spec 与填写 → compile → 套填写 → validate → verify；
    全过才重写 loop 与旁文件（loop_digest 跟着更新），任何一步不过报错、两份文件都不动。"""
    from . import creation
    from pulseloop.services.common import design_path
    text = K._text(kw.get("loop"))
    if not (text or "").strip():
        raise CliError("MISSING_ARG", "--loop 缺值", "", "recompile --loop 已保存的 loop 文件")
    path = loop_path(text).expanduser()
    path = Path(os.path.realpath(path)) if path.is_symlink() else path
    old = read_loop(path)
    side = design_path(path)
    side = Path(os.path.realpath(side)) if side.is_symlink() else side
    try:
        record = K.strict_json(side.read_text(encoding="utf-8"))
    except K.DuplicateKey as e:   # T8：旁文件的"JSON 坏了"出口，说清是哪个键
        raise CliError("BAD_RECORD", f"设计记录 {side} 里同一个对象重复声明了键 {e.key!r}，JSON 只会留下后一个", "",
                       "旁文件由 create 或 MCP save 写出；没有它就只能重新走创建流程") from None
    except (OSError, ValueError) as e:
        raise CliError("BAD_RECORD", f"读不了设计记录 {side}：{e}", "",
                       "旁文件由 create 或 MCP save 写出；没有它就只能重新走创建流程") from None
    problem = creation.check_record(record)
    if problem:
        raise CliError("BAD_RECORD", f"{side} {problem}", "", "旁文件由 create 或 MCP save 写出；没有它就只能重新走创建流程")
    cat = creation.program_catalog(_installed(), record["spec"], path.parent)
    loop, new_record, errors = creation.recompile(record, old.get("name") if isinstance(old.get("name"), str) else "loop",
                                                  cat, path.parent)
    if errors:
        return response(False, errors=errors, summary=summary_of(old))
    option = _file_loop_option(path)
    changed = loop != old or new_record != record
    if changed:
        _write_create_pair((path, side), (loop, new_record), True)
    return response(True, {"loop_path": str(path), "design_path": str(side), "changed": changed,
                           "loop_digest": new_record["loop_digest"]},
                    next_=[{"command": f"simulate {option}", "why": "不跑程序先走一遍结构"},
                           {"command": f"tui design {option}", "why": "在界面上看结构"}], summary=summary_of(loop))


def _loops() -> dict:
    """列注册表：名字、目标、路径、有没有设计记录；同名被遮住的照样列出并标明。"""
    from . import registry
    loops, skipped = registry.scan()
    for x in loops:
        say(f"{x['name']}  {x['goal'] or '-'}  {x['path']}  设计记录{'有' if x['design'] else '无'}"
            + (f"  （同名被 {x['shadowed_by']} 遮住）" if x["shadowed_by"] else ""))
    for line in skipped:
        say(line)
    problems = [x["design_problem"] for x in loops if x["design_problem"]]
    for line in problems:
        say(f"设计记录有问题（loop 照常可用）：{line}")
    if not loops:
        say("没有找到 loop：放进 ./loops、./loop.json、~/.pulseloop/loops，或用 PULSELOOP_LOOPS 追加目录")
    first = next((x for x in loops if not x["shadowed_by"]), None)
    ref = (first["name"] if registry.is_name(first["name"]) else first["path"]) if first else ""
    nxt = [{"command": f"run {loop_option(ref)} --repo .", "why": "按名字在当前仓库跑"}] if first else []
    return response(True, {"loops": [{k: x[k] for k in ("name", "goal", "path", "design", "shadowed_by", "vars")} for x in loops],
                           "skipped": skipped, "design_problems": problems, "roots": [str(p) for p in registry.roots()]},
                    next_=nxt)


def _print_event(ev: dict, state: Any) -> None:
    say(f"[{ev['seq']}] {ev['because']}")


def _print_pause(pause: dict) -> None:
    say(f"暂停：{pause['prompt']}")
    for o in pause["options"]:
        say(f"  {o['key']} {o['label']}（--action {o['action']}）")


HEARTBEAT_SECONDS = 300
HEARTBEAT_MINUTES = 5


class _LiveProgress:
    def __init__(self, *, heartbeat_seconds: float = HEARTBEAT_SECONDS, clock=time.monotonic):
        self.interval, self.clock = heartbeat_seconds, clock
        self.nodes: dict[tuple, dict] = {}
        self.wake: asyncio.Event | None = None

    def on_event(self, ev: dict, state: Any) -> None:
        from pulseloop.services.progress import event_lines
        for line in event_lines(ev, include_started=True):
            say(line)
        node = ev.get("node")
        if not node:
            return
        key = (ev.get("branch") or "main", node, ev.get("attempt", 0))
        now, kind = self.clock(), ev["type"]
        if kind == "node_started":
            self.nodes[key] = {"node": node, "next": now + self.interval, "minutes": HEARTBEAT_MINUTES, "lines": 0}
        elif key in self.nodes:
            if kind in ("node_finished", "node_failed"):
                self.nodes.pop(key, None)
            else:
                rec = self.nodes[key]
                rec.update(next=now + self.interval, minutes=HEARTBEAT_MINUTES)
                if kind == "node_progress":
                    rec["lines"] = ev["payload"].get("lines", rec["lines"])
        if self.wake is not None:
            self.wake.set()

    def beat(self) -> None:
        now = self.clock()
        for _, rec in sorted(self.nodes.items()):
            if rec["next"] <= now:
                say(f"{rec['node']} 运行中 {rec['minutes']} 分钟，已输出 {rec['lines']} 行")
                rec.update(next=now + self.interval, minutes=rec["minutes"] + HEARTBEAT_MINUTES)

    async def heartbeat(self) -> None:
        self.wake = asyncio.Event()
        try:
            while True:
                self.wake.clear()
                if not self.nodes:
                    await self.wake.wait()
                    continue
                delay = max(0, min(rec["next"] for rec in self.nodes.values()) - self.clock())
                try:
                    await asyncio.wait_for(self.wake.wait(), delay)
                except asyncio.TimeoutError:
                    self.beat()
        finally:
            self.wake = None


async def _with_heartbeat(call, live: _LiveProgress):
    heartbeat = asyncio.create_task(live.heartbeat())
    try:
        return await call
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)


def _run_service(call, live: _LiveProgress | None):
    return asyncio.run(_with_heartbeat(call, live) if live is not None else call)


def _after_run(run_dir: Any, pause: dict | None) -> list[dict]:
    if not pause:
        return [{"command": f"inspect {shlex.quote(str(run_dir))}", "why": "看结果"}]
    return [{"command": f"resume {shlex.quote(str(run_dir))} --action {o['action']} --pause-seq {pause['seq']}" + (f" --select {shlex.quote(o['label'])}" if o["action"] == "select" else ""),
             "why": o["label"]} for o in pause["options"]]


def _handoff_next(run_dir: Any) -> list[dict]:
    """回答已记录、运行器还没接手时的下一步（T11）：与 MCP next_after 在 running 状态下同口径——有活进程持着运行目录
    （runner.lock 或前台的 Store 锁）就接着看（CLI 用 inspect，MCP 用 wait）；没人持锁就建议不带回答的 resume。"""
    from pulseloop.services import detach
    key = shlex.quote(str(run_dir))
    if detach.dir_locked(run_dir):
        return [{"command": f"inspect {key}", "why": "回答已记录，运行器持着运行目录、正在接手：过一会儿再看"}]
    return [{"command": f"resume {key}", "why": "回答已记录，但没有运行器在跑它（进程被杀或机器重启）：用 resume 接着跑，不用再回答"}]


# run --detach 等运行器初始化（建工作树、写第一条事件）的上限；大仓库 materialize 要几秒
DETACH_START_WAIT = 30.0


def _detach_run(path: Path, loop: dict, kw: dict, values: dict, parallel: int | None) -> dict:
    """run --detach：起独立运行器（services.detach），等到第一条事件或它退出就返回 run_dir，不等跑完。"""
    from pulseloop.services import detach
    from pulseloop.services.common import check_loop, design_warning, resolve_vars
    from pulseloop.services.progress import progress
    from pulseloop.services.run import new_run_id
    errors = check_loop(loop) or resolve_vars(loop, values)[1]
    if errors:
        return response(False, errors=errors, summary=summary_of(loop))
    repo = Path(K._text(kw["repo"])).resolve()
    root = Path(K._text(kw.get("run_root")) or repo / ".pulseloop").resolve()
    run_id = K._text(kw.get("run_id")) or new_run_id()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        raise CliError("BAD_ARGS", "run_id 只许字母数字、点、下划线、连字符且以字母数字开头")
    run_dir = root / "runs" / loop["name"] / run_id
    if detach.alive(run_dir):
        raise CliError("RUN_DIR_LOCKED", f"{run_dir} 已有运行器在跑", f"inspect {shlex.quote(str(run_dir))}")
    after = progress(run_dir)["seq"] if detach.has_events(run_dir) else None   # 同一 run_id 再 run：旧日志不算
    try:
        sp = detach.spawn(run_dir, {"op": "run", "loop": str(Path(path).resolve()), "repo": str(repo), "run_root": str(root),
                                    "run_id": run_id, "vars": values, "max_parallel": parallel or 4, "cleanup": True})
    except OSError as e:   # detach.SpawnError：原因如实转述（建目录 / 写 runner.log / 起子进程），本次新建的已删回
        raise CliError("RUNNER_NOT_STARTED", f"运行器没起来：{e}", "",
                       f"{getattr(e, 'hint', '修好 runner.log 所在目录（权限、同名目录）')}后重新执行这条命令") from None
    got = asyncio.run(detach.until_stop(run_dir, 0, 0, sp, after=after, first_event=DETACH_START_WAIT))
    out = _claimed_outcome(got, sp, run_dir, str(run_dir))
    exited = got["exited"] or sp.exited()
    p = progress(run_dir) if detach.has_events(run_dir) else None
    if p is not None and not (after is None or p["seq"] > after):
        p = None
    internal = detach.exception_warning(out, p, after, run_dir)
    if p is None and (exited or out is not None):
        detach.discard_if_unused(sp)
        if out is not None and out["status"] == "invalid":
            return response(False, errors=out["errors"], summary=summary_of(loop))
        raise CliError("EXCEPTION", _runner_died(sp, run_dir))
    elif out is not None and out["status"] == "invalid" and internal is None:
        return response(False, errors=out["errors"], summary=summary_of(loop))
    warning = "；".join(w for w in (design_warning(path, loop), internal) if w) or None
    if warning:
        say(warning)
    say(f"已交给独立运行器（pid {sp.pid}）：{run_dir}；进度看 inspect，输出在 {run_dir / detach.RUNNER_LOG}")
    # status、seq、lines 取同一次读（等第一条事件时读到的状态之后运行器还在写）；这次还没写出事件就是 starting，
    # 不拿同一 run_id 旧日志的状态充数
    p = p if p and p["status"] != "invalid" else None
    result = {"status": p["status"] if p else "starting", "run_dir": str(run_dir), "pid": sp.pid,
              "log": str(run_dir / detach.RUNNER_LOG), "seq": p["seq"] if p else 0,
              **({"lines": p["lines"]} if p else {}), **({"warning": warning} if warning else {}),
              **({"pause": p.get("pause")} if internal else {})}
    return response(True, result, summary=summary_of(loop),
                    next_=_detach_next(p, str(run_dir)) if internal else
                    [{"command": f"inspect {shlex.quote(str(run_dir))}", "why": "看进度；暂停时按 next 用 resume 回答"}])


def _detach_resume(run_dir: Path, answer: dict | None) -> dict:
    """resume --detach：回答先在本进程校验并写进日志（同 MCP resume），再起独立运行器接着跑，
    等到这次的第一条新事件或它退出就返回 run_dir，不等跑完。"""
    from pulseloop.services import detach
    from pulseloop.services.progress import progress
    from pulseloop.services.resume import AnswerError, record_answer
    from pulseloop.services.run import RunOptions
    run_dir = Path(run_dir).expanduser().resolve()
    key, loop = str(run_dir), _dir_loop(run_dir)
    if detach.alive(run_dir):
        raise CliError("RUN_DIR_LOCKED", f"{key} 正有运行器在跑", f"inspect {shlex.quote(key)}", LOCKED_HINT)
    try:
        out, passed = asyncio.run(record_answer(run_dir, answer, options=RunOptions(cleanup=True)))
    except AnswerError as e:
        raise CliError("BAD_ANSWER", str(e), f"inspect {shlex.quote(key)}", BAD_ANSWER_HINT) from None
    if out is not None:   # 坏输入，或已定局 / 停在没人回答的暂停 / 留言：没什么可接着跑的
        return _outcome(out, loop, _base(out), _after_run(out.run_dir, out.pause))
    after = progress(run_dir)["seq"]
    try:
        sp = detach.spawn(run_dir, {"op": "resume", "run_dir": key, "answer": passed, "cleanup": True})
    except OSError as e:
        # 回答已在上面写进日志（有待答暂停时），运行器却起不来（写 runner.log、起子进程失败等）：说清两件事，fix 给接着跑的命令
        if answer is None:
            recorded, fix = "没有回答要记", f"resume {shlex.quote(key)} --detach"
        elif passed is None:
            recorded, fix = f"回答已记录在日志里（第 {after} 号事件）", f"resume {shlex.quote(key)} --detach"
        else:
            recorded, fix = "回答还没记（没有待答暂停时由运行器记）", _resume_command(key, passed)
        return response(False, errors=[{"code": "RUNNER_NOT_STARTED", "message": f"{recorded}，但运行器没起来：{e}", "at": "",
                                        "fix": fix, "hint": f"{getattr(e, 'hint', f'修好 {run_dir / detach.RUNNER_LOG} 所在目录（权限、同名目录）')}后按 fix 接着跑"}],
                        summary=summary_of(loop))
    # 回答了暂停（或交给运行器 stop/留言）时，run_started 只说明运行器接手了，再等它之后的那条（resumed / run_finished /
    # 节点开始）或到上限：刚答完 stop 不能返回 paused（审计 C13）
    need = after + (1 if answer is not None else 0) + (1 if passed is not None else 0)
    got = asyncio.run(detach.until_stop(run_dir, after, 0, sp, after=need, first_event=DETACH_START_WAIT))
    res = _claimed_outcome(got, sp, run_dir, key)
    exited = got["exited"] or sp.exited()
    p = progress(run_dir)
    internal = detach.exception_warning(res, p, after, run_dir)
    if res is not None and res["status"] == "invalid" and internal is None:
        return response(False, errors=res["errors"], summary=summary_of(loop))
    if exited and res is None and not (got["progress"] and got["progress"]["seq"] > after):
        raise CliError("EXCEPTION", _runner_died(sp, run_dir))
    say(f"已交给独立运行器（pid {sp.pid}）：{key}；进度看 inspect，输出在 {run_dir / detach.RUNNER_LOG}")
    status = p["status"]
    if status == "paused" and (p.get("pause") or {}).get("answer") is not None:
        status = "running"   # 暂停已回答、运行器已接手还没写出下一条：对人来说它在跑，不是还停着
    result = {"status": status, "run_dir": key, "pid": sp.pid, "log": str(run_dir / detach.RUNNER_LOG),
              "seq": p["seq"], **({"lines": p["lines"]} if p["status"] != "invalid" else {}),
              **({"warning": internal, "pause": p.get("pause")} if internal else {})}
    return response(True, result, summary=summary_of(loop),
                    next_=_detach_next(p, key) if internal else
                    [{"command": f"inspect {shlex.quote(key)}", "why": "看进度；暂停时按 next 用 resume 回答"}])


def _detach_next(p: dict, key: str) -> list[dict]:
    """内部异常后的 next 仍只取日志状态；有新运行器接手时先 inspect。"""
    from pulseloop.services import detach
    if p["status"] == "running" or (p.get("pause") or {}).get("answer") is not None:
        if not detach.alive(key):
            return [{"command": f"resume {shlex.quote(key)}", "why": "日志停在运行中但没有运行器在跑它：用 resume 接着跑"}]
        return [{"command": f"inspect {shlex.quote(key)}", "why": "看进度"}]
    return _after_run(key, p.get("pause"))


def _claimed_outcome(got: dict, sp, run_dir: Path, key: str) -> dict | None:
    """until_stop 之后、返回之前：日志里的新事件未必是这次起的运行器写的（两个运行器几乎同时起，输的那个要 3 秒后才写
    RUN_DIR_LOCKED）。没退出又没结果行就等它拿到 runner.lock 或退出；它输了就报 RUN_DIR_LOCKED，与串行第二次一致。"""
    from pulseloop.services import detach
    res = got["outcome"]
    if res is None and not got["exited"]:
        claim = asyncio.run(detach.claimed(sp))   # D-14：已认领 / 被别的运行器占着（locked）/ 退出 / 超时仍未认领
        if claim.state == "unclaimed":   # 不当成功也不当失败：如实说运行器还在启动
            say(f"运行器（pid {sp.pid}）还在启动，还没认领 {key}；稍后用 inspect {shlex.quote(key)} 查看")
        res = claim.outcome
    if res is not None and res["status"] == "invalid" and res["errors"] and res["errors"][0]["code"] == "RUN_DIR_LOCKED":
        raise CliError("RUN_DIR_LOCKED", f"{key} 正有运行器在跑（这次起的运行器没拿到运行目录，已退出）",
                       f"inspect {shlex.quote(key)}", LOCKED_HINT)
    return res


def _runner_died(sp, run_dir: Path) -> str:
    """运行器一条事件没写就退出了：只给 runner.log 位置和它的最后一行，不把整段 traceback 塞进 message。"""
    from pulseloop.services import detach
    last = detach.last_line(sp)
    return f"运行器起跑即退出；输出在 {run_dir / detach.RUNNER_LOG}" + (f"，最后一行：{last}" if last else "")


def _resume_command(key: str, answer: dict) -> str:
    """把一份回答拼回可执行的 resume --detach 命令（运行器没起来、回答又没记进日志时给人重发）。"""
    words = ["resume", shlex.quote(key)]
    for opt, k in (("--action", "action"), ("--note", "note"), ("--by", "by"), ("--restart-from", "restart_from"),
                   ("--pause-seq", "pause_seq")):
        if answer.get(k) is not None:
            words += [opt, shlex.quote(str(answer[k]))]
    if answer.get("selection"):
        words += ["--select", shlex.quote(",".join(answer["selection"]))]
    return " ".join(words + ["--detach"])


def _with_lines(resp: dict, run_dir: Any, since: int, until: int | None) -> dict:
    """--wait：事件已实时打印；停点只补状态与暂停尾部，result.lines 仍取完整日志渲染。
    until = Outcome.seq：服务这份结果出自日志的哪一条（这次没发新事件也有）。前台运行返回、放锁之后
    别的进程可能接着写，lines/seq/尾部只算到 until，与 result 的 status/pause/next 同一个前缀。"""
    from pulseloop.services.progress import progress
    if not resp["ok"] or not run_dir:
        return resp
    p = progress(run_dir, since, until_seq=until)
    if p["status"] != "invalid":
        for line in p["tail"]:
            say(line)
        resp["result"].update(lines=p["lines"], seq=p["seq"])
    return resp


def _base(out) -> dict:
    return {"status": out.status, "run_dir": str(out.run_dir) if out.run_dir else None,
            "stop_reason": out.stop_reason, "reason": out.reason, "pause": out.pause,
            **({"warning": out.warning} if out.warning else {})}


def _dir_loop(run_dir: Path) -> dict | None:
    try:
        return K.strict_json((run_dir / "loop.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _positive(kw: dict, key: str) -> int | None:
    if key not in kw:
        return None
    text = K._text(kw[key]) or ""
    if (not re.fullmatch(r"[1-9][0-9]*", text.strip()) or len(text.strip()) > len(str(sys.maxsize))
            or int(text) > sys.maxsize):
        opt = f"--{key.replace('_', '-')}"
        raise CliError("BAD_ARGS", f"{opt} 要正整数且不超过 sys.maxsize，收到 {text!r}", "", f"例如 {opt} 4")
    return int(text)


def _vars(kw: dict) -> dict:
    if "var" in kw and not kw["var"]:
        raise CliError("BAD_ARGS", "--var 缺值，要写成 k=v，不能光写 --var", "", "例如 --var task=修好登录")
    out = {}
    for text in kw.get("var", []):
        k, sep, v = text.partition("=")
        if not sep or not k:
            raise CliError("BAD_ARGS", f"--var 要写成 k=v：{text!r}", "", "例如 --var task=修好登录")
        try:
            out[k] = K._json(v)
        except K.CommandError as e:
            raise CliError("BAD_ARGS", e.error["message"], "", e.error.get("hint")) from None
    return out


def executors_args(kw: dict) -> dict:
    """executors 的参数：CLI 与 MCP 共用，值的写法同其他命令（选项吃一个词、开关单写为真）。"""
    usage = "executors status；executors check；executors pick --pool 池 [--read-only]；executors reset 额度源"
    return {"action": K._text(kw.get("action")), "source": K._text(kw.get("source")), "pool": K._text(kw.get("pool")),
            "read_only": bool(K._bool(kw.get("read_only"), "read_only", usage))}


def executors_response(out) -> dict:
    """services.executors 的 Outcome → response。人话进 stderr，结构化结果进 result。"""
    if out.status == "invalid":
        return response(False, errors=out.errors)
    for line in out.data["lines"]:
        say(line)
    return response(True, out.data)


def _executors(kw: dict) -> dict:
    from pulseloop.services import executors
    return executors_response(asyncio.run(executors.command(**executors_args(kw))))


def _gc_summary(items: list, apply: bool) -> str:
    """gc 的人话只有这一行计数；清单与判定仍只在 JSON 里。"""
    n = {k: sum(1 for i in items if i["action"] == k) for k in ("delete", "deleted", "keep", "manual", "error")}
    if apply:
        text = f"gc 已执行：共 {len(items)} 项，已删 {n['deleted']} 项、保留 {n['keep']} 项、{n['manual']} 项需手动处理"
        return text + (f"、{n['error']} 项清理失败（见 errors）" if n["error"] else "")
    return (f"gc 清单：共 {len(items)} 项，可删 {n['delete']} 项、保留 {n['keep']} 项、{n['manual']} 项需手动处理；"
            "只列清单没有删，加 --apply 才执行")


def print_config(harness: str) -> str:
    command = sys.executable
    args = ["-m", "pulseloop.interfaces.cli", "mcp"]
    env = {"PYTHONPATH": str(Path(__file__).resolve().parents[2])}
    if harness == "codex":
        # codex 默认 60 秒工具超时；run/resume/wait 默认等 600 秒到停点
        return (f'[mcp_servers.pulseloop]\ncommand = {json.dumps(command)}\nargs = {json.dumps(args)}\n'
                f'tool_timeout_sec = {int(MCP_WAIT_DEFAULT) + 60}\n'
                f'[mcp_servers.pulseloop.env]\nPYTHONPATH = {json.dumps(env["PYTHONPATH"])}\n')
    if harness in {"claude", "cursor"}:
        return json.dumps({"mcpServers": {"pulseloop": {"type": "stdio", "command": command, "args": args, "env": env}}},
                          ensure_ascii=False, indent=2) + "\n"
    raise K.CommandError("BAD_ARGS", "--print-config 只接受 codex / claude / cursor", "mcp")


def run_group(name: str, kw: dict) -> dict:
    if name == "mcp":
        if "print_config" in kw:
            if "print_prompt" in kw:
                raise K.CommandError("BAD_ARGS", "--print-config 与 --print-prompt 不能同时使用", "mcp")
            sys.stdout.write(print_config(K._text(kw["print_config"])))
            raise SystemExit(0)
        from .mcp import main as mcp_main
        mcp_main(kw)
    if name == "create":
        return _create(kw)
    if name == "recompile":
        return _recompile(kw)
    if name == "loops":
        return _loops()
    if name == "executors":
        return _executors(kw)
    if name == "gc":
        from pulseloop.services.gc import gc
        counts = {}
        for key, default in (("days", 30), ("keep", 5)):
            value = K._text(kw.get(key)) if key in kw else str(default)
            if not re.fullmatch(r"[0-9]{1,9}", value or ""):
                raise CliError("BAD_ARGS", f"--{key} 要非负整数（最多 9 位）")
            counts[key] = int(value)
        apply = bool(K._bool(kw.get("apply"), "apply", ""))
        out = asyncio.run(gc(K._text(kw["repo"]), run_root=K._text(kw.get("run_root")), apply=apply, **counts))
        if out.data is not None:
            say(_gc_summary(out.data["items"], apply))
        return response(not out.errors, out.data, errors=out.errors)
    from pulseloop.services.common import Hooks
    waiting = bool(K._bool(kw.get("wait"), "wait", ""))
    live = _LiveProgress() if waiting else None
    hooks = Hooks(on_event=live.on_event) if live is not None else Hooks(on_event=_print_event, on_pause=_print_pause)
    if name == "run":
        values, parallel = _vars(kw), _positive(kw, "max_parallel")   # 副作用之前先校验
        if not (K._text(kw["loop"]) or "").strip():
            raise CliError("MISSING_ARG", "--loop 缺值", "run --loop 路径 --repo 仓库")
        if not (K._text(kw["repo"]) or "").strip():
            raise CliError("BAD_ARGS", "--repo 不可为空")
        if not Path(K._text(kw["repo"])).is_dir():
            raise CliError("BAD_PATH", "--repo 目录不存在")
        path = loop_path(K._text(kw["loop"]))
        loop = read_loop(path)
        if K._bool(kw.get("detach"), "detach", ""):
            if waiting:
                raise CliError("BAD_ARGS", "--wait 与 --detach 不能同时用", "", "前台跑到停点用 --wait；交给独立进程跑用 --detach")
            return _detach_run(path, loop, kw, values, parallel)
        from pulseloop.services.run import RunOptions, run
        # --run-root 原样作为 Store root 交给 services；runs/ 只由 Store 添加。定局后清理工作树与 pl/ 分支。
        opts = RunOptions(repo=K._text(kw["repo"]), run_root=K._text(kw.get("run_root")), run_id=K._text(kw.get("run_id")),
                          vars=values, cleanup=True, **({"max_parallel": parallel} if parallel else {}))
        out = _run_service(run(path, opts, hooks=hooks), live)
        if out.warning:
            say(out.warning)
        resp = _outcome(out, loop, _base(out), _after_run(out.run_dir, out.pause))
        return _with_lines(resp, out.run_dir, 0, out.seq) if waiting else resp
    if name == "resume":
        from pulseloop.services.resume import AnswerError, resume
        from pulseloop.services.run import RunOptions
        run_dir = kw["run_dir"]
        pause_seq = _positive(kw, "pause_seq")
        action = K._text(kw.get("action")) or ("note" if "note" in kw else None)
        answer = None
        if not action and any(k in kw for k in ("restart_from", "select", "by")):
            raise CliError("BAD_ANSWER", "回答参数需要 --action", f"inspect {shlex.quote(str(run_dir))}", BAD_ANSWER_HINT)
        if action:
            answer = {"action": action, "by": K._text(kw.get("by")) or os.environ.get("USER") or "cli", "via": "cli",
                      "note": K._text(kw.get("note")), "restart_from": K._text(kw.get("restart_from")),
                      "selection": [b for b in (K._text(kw.get("select")) or "").split(",") if b] or None}
        if pause_seq is not None:
            answer = {**(answer or {}), "pause_seq": pause_seq}
        if K._bool(kw.get("detach"), "detach", ""):
            if waiting:
                raise CliError("BAD_ARGS", "--wait 与 --detach 不能同时用", "", "前台跑到停点用 --wait；交给独立进程跑用 --detach")
            return _detach_resume(Path(run_dir), answer)
        if waiting:
            from pulseloop.services.progress import progress
            since = progress(run_dir)["seq"]   # 只列这次 resume 之后的事件；坏目录由 services.resume 自己报
        try:
            out = _run_service(resume(run_dir, answer, options=RunOptions(cleanup=True), hooks=hooks), live)
        except AnswerError as e:
            raise CliError("BAD_ANSWER", str(e), f"inspect {shlex.quote(str(run_dir))}", BAD_ANSWER_HINT) from None
        resp = _outcome(out, _dir_loop(Path(run_dir)), _base(out), _after_run(out.run_dir, out.pause))
        return _with_lines(resp, out.run_dir, since, out.seq) if waiting else resp
    if name == "inspect":
        from pulseloop.services.inspect import inspect
        out = asyncio.run(inspect(kw["run_dir"]))   # 状态、摘要、lines、seq 同一次读日志
        if out.status == "invalid":
            return _outcome(out, None, None, [])
        s, p = out.data["summary"], out.data["progress"]
        # T11：回答已落盘、运行器还没接手（services.progress.awaiting_runner：状态 running 而暂停记录还在）——
        # 人话不再说"暂停"、不再给"再回答"；next 与 MCP 的 next_after 在 running 时同口径（有人持锁接着看，没人就 resume）。
        # summary.pause 记录的暂停事实原样保留。
        handoff = out.status == "running" and s["pause"] is not None
        from pulseloop.services.progress import HANDOFF
        say(f"{s['status']}：{s['events']} 个事件，{len(s['rounds'])} 轮" + (
            f"，{HANDOFF}" if handoff else f"，暂停（{s['pause']['reason']}）" if s["pause"] else ""))
        nxt = _handoff_next(out.run_dir) if handoff else _after_run(out.run_dir, out.pause) if out.pause else []
        return _outcome(out, _dir_loop(Path(kw["run_dir"])), {**_base(out), "summary": s, "lines": p["lines"], "seq": p["seq"]}, nxt)
    if name == "simulate":
        from pulseloop.services.simulate import simulate
        ref = K._text(kw["loop"])
        if not (ref or "").strip():
            raise CliError("MISSING_ARG", "--loop 缺值", "simulate --loop 路径")
        path = loop_path(ref)
        loop = read_loop(path)
        out = asyncio.run(simulate(path, rounds=None))
        if out.status == "invalid":
            return _outcome(out, loop, None, [])
        for step in out.data["path"]:
            say(" ".join(f"{k}={v}" for k, v in step.items()))
        option = _file_loop_option(path)
        if out.status == "failure" or any(p.get("unverified") for p in out.data["problems"]):
            why = "看哪条路走不通" if out.status == "failure" else "先核对模拟中未验证的步骤及程序定义"
            nxt = [{"command": f"explain {option}", "why": why}]
        else:
            nxt = [{"command": f"run {option} --repo .", "why": "结构走得通，在当前 git 仓库里真跑"}]
        return _outcome(out, loop, {"status": out.status, "reason": out.reason, **out.data}, nxt)
    from pulseloop.services.demo import demo
    src = Path(kw["source"])
    speed = K._num(kw.get("speed"), "speed", "demo 来源 [--speed x]")
    out = asyncio.run(demo(src, speed=20.0 if speed is None else speed, hooks=Hooks(on_event=_print_event)))
    if out.status == "invalid":
        return _outcome(out, _dir_loop(src if src.is_dir() else src.parent), None, [])
    run_dir = src.resolve() if src.is_dir() else src.resolve().parent
    loop = _dir_loop(run_dir)
    nxt = [{"command": f"inspect {shlex.quote(str(run_dir))}", "why": "看回放到最后的状态"}] if loop else []
    return response(True, {"status": out.status, "events": out.data["events"], "run_dir": str(out.run_dir)},
                    next_=nxt, summary=summary_of(loop))


def _tui(argv: list[str]) -> dict:
    """tui 的参数（F-09）：原始 argv 只按模式解析一次，用的就是 tui/__main__.parse，与直接
    `python -m pulseloop.interfaces.tui` 同一份校验；不经 commands.parse、不重建 argv，只把 --loop 的名字换成
    注册表解析出的路径，交给已解析入口；界面退出后用原参数形式输出一个 response。"""
    from pulseloop.interfaces.tui.__main__ import OPTIONS, Help, Usage, main as tui_main, parse as tui_parse, run_parsed
    if not argv or argv[0].startswith("-"):   # 缺省子命令：入口画面，不收参数
        if argv:
            raise CliError("BAD_ARGS", f"tui 入口画面不收参数：{' '.join(t.partition('=')[0] for t in argv)}", "tui",
                           "入口画面里用 / 选 loop；要直接指定就用 tui run --loop 路径 --repo 仓库")
        return response(True, {"mode": "entry", "argv": [], "exit_code": tui_main([])})
    mode = argv[0]
    if mode not in OPTIONS:
        raise CliError("BAD_ARGS", f"tui 的模式只有 design / run / demo，没有 {mode!r}", "tui demo evals/fixtures/coding_loop")
    try:
        args = tui_parse(argv)
    except Usage as e:
        raise CliError("BAD_ARGS", e.error["message"], "", "用法见 help 里 tui 那一行") from None
    except Help:   # dispatch 已先接住 -h/--help；这里只为完整
        return _command_help(next(c for c in all_commands() if c["name"] == "tui"))
    argv = list(argv)
    if mode == "run":
        _vars({"var": args.var} if args.var else {})   # 副作用前先校验
    if args.loop is not None:
        resolved = str(loop_path(args.loop))
        if resolved != args.loop:
            argv = _swap_option(argv, OPTIONS[mode], "--loop", resolved)
        args.loop = resolved
    code = run_parsed(args)
    return response(True, {"mode": mode, "argv": argv, "exit_code": code})


def _swap_option(argv: list[str], options: tuple[str, ...], name: str, value: str) -> list[str]:
    """按 tui/__main__.parse 的走法（带值选项总把下一个词当值，也认 --选项=值；同一选项取最后一个）找到
    生效的那个 name，只换它的值；其余词原样保留。"""
    out, i, last = list(argv), 1, None
    while i < len(out):
        opt, eq, _ = out[i].partition("=")
        if opt in options:
            if opt == name:
                last = (i, bool(eq))
            i += 1 if eq else 2
        else:
            i += 1
    if last is not None:
        i, inline = last
        if inline:
            out[i] = f"{name}={value}"
        else:
            out[i + 1] = value
    return out


def _outcome(out, loop: dict | None, result: dict | None, nxt: list) -> dict:
    if out.status == "invalid":
        return response(False, errors=out.errors, summary=summary_of(loop))
    return response(True, result, next_=nxt, summary=summary_of(loop))


# ---- 入口 ----

def _loop_for_summary(argv: list[str]) -> dict | None:
    """参数写错时尽量读到 loop，给真实的校验摘要。"""
    if not argv:
        return None
    path, _ = take_option(argv[1:], "--loop")
    try:
        candidates = [loop_path(path)] if path else []
    except CliError:
        return None
    if not path and argv[0] in ("resume", "inspect") and len(argv) > 1:
        candidates.append(Path(argv[1]) / "loop.json")
    elif not path and argv[0] == "demo" and len(argv) > 1:
        source = Path(argv[1])
        candidates.append((source if source.is_dir() else source.parent) / "loop.json")
    elif not path:
        candidates.append(Path("loop.json"))
    for p in candidates:
        try:
            return read_loop(p)
        except (CliError, OSError, ValueError):
            continue
    return None


def _command_help(spec: dict) -> dict:
    say(f"pulseloop {spec['usage']}  —— {spec['help']}")
    return response(True, {"usage": spec["usage"], "help": spec["help"]})


def _scope_next(text: str, scoped: set[str], option: str) -> str:
    # doctor 可给多步命令；只在引号外拆开，再逐步带上文件选项。
    ranges = [(m.start(), m.end()) for m in _SPLIT.finditer(text) if m.group("step")]
    chunks, start = [], 0
    for end, following in [*ranges, (len(text), len(text))]:
        command = text[start:end]
        if command.strip() and command.split()[0] in scoped:
            words = shlex.split(command)
            if not any(word == "--loop" or word.startswith("--loop=") for word in words[1:]):
                command = f"{command} {option}"
        chunks.extend((command, text[end:following]))
        start = following
    return "".join(chunks)


def dispatch(argv: list[str]) -> dict:
    cmds = all_commands()
    if not argv or argv[0] in ("-h", "--help", "help"):
        for c in cmds:
            say(f"pulseloop {c['usage']}  —— {c['help']}")
        return response(True, [{"name": c["name"], "group": c["group"], "usage": c["usage"]} for c in cmds])
    name = argv[0]
    spec = next((c for c in cmds if c["name"] == name), None)
    if spec is None:
        raise CliError("UNKNOWN_COMMAND", f"没有命令 {name}（有：{' '.join(c['name'] for c in cmds)}）", "help")
    if any(token in ("-h", "--help") for token in argv[1:]):
        return _command_help(spec)
    group = spec["group"]
    if group == "authoring":
        path, rest, barriers = _take_option_with_barriers(argv[1:], "--loop")
        force, rest, barriers = _take_force_with_barriers(rest, path, barriers) if name == "init" else (False, rest, barriers)
        _, kw = K.parse(shlex.join([name, *rest]), barriers=barriers)
        _check_switches(argv, kw)
        target = loop_path(path) if path and name in BY_NAME else Path(path or "loop.json")
        out = run_authoring(name, kw, target, force=force)
        if path and target != Path("loop.json"):
            scoped = ({c["name"] for c in cmds if c["group"] == "authoring"} - {"init", "catalog"}) | {"simulate"}
            option = _file_loop_option(target)
            for item in out["next"]:
                item["command"] = _scope_next(item["command"], scoped, option)
        return out
    if name == "tui":   # F-09：tui 的参数只按模式解析一次（tui/__main__.parse），不经 commands.parse
        return _tui(argv[1:])
    run_dir = take_option(argv[1:], "--run-dir", "运行目录")[0] if name == "resume" else None   # 缺值当场 MISSING_ARG
    try:
        _, kw = K.parse(shlex.join(argv), commands={c["name"]: c for c in cmds if c["group"] == "run"}, one_word=True)
    except K.CommandError as e:
        if e.error["code"] == "UNKNOWN_OPTION":   # fix 给去掉未知项后的完整命令（run 组全部，不只 resume）
            about = "仓库已记在运行目录里，resume 只要运行目录；" if name == "resume" else "按 fix 去掉不认识的选项；"
            fix, dashed = _unknown_option_fix(argv, spec)
            raise CliError("UNKNOWN_OPTION", e.error["message"], fix,
                           "；".join(x for x in (dashed, e.error.get("hint"), f"{about}用法：{spec['usage']}") if x)) from None
        raise
    if name in ("resume", "inspect") and isinstance(kw.get("run_dir"), str):   # ~ 只在这里展开一次：比较与执行用同一个值
        kw["run_dir"] = os.path.expanduser(kw["run_dir"])
    if run_dir is not None:   # resume 的 --run-dir 与位置参数二选一；位置参数解析出来是字符串，选项是列表
        run_dir = os.path.expanduser(run_dir)
        given = kw["run_dir"] if isinstance(kw["run_dir"], str) else None
        if given is not None and Path(given).resolve() != Path(run_dir).resolve():
            raise CliError("BAD_ARGS", f"运行目录给了两个：位置参数 {given!r} 与 --run-dir {run_dir!r}",
                           f"resume {shlex.quote(run_dir)}", "只写一个；两处都写就必须是同一个目录")
        kw["run_dir"] = run_dir
    _check_switches(argv, kw)
    for key, value in kw.items():   # 带值选项缺值（末尾、--x=、空白、下一个是选项）一律 MISSING_ARG，不按"没给"静默处理
        if isinstance(value, list) and key != "var" and key not in SWITCHES.get(name, ()) and not (K._text(value) or "").strip():
            opt = "--" + key.replace("_", "-")
            raise CliError("MISSING_ARG", f"{opt} 缺值", "",
                           f"{opt} 后面要跟一个值；值本身以 -- 开头就写 {opt}=值。用法见 help 里 {name} 那一行")
    return run_group(name, kw)


PLACEHOLDER = {"run_dir": "运行目录", "source": "events.jsonl或运行目录", "description": "描述", "action": "status"}


def _unknown_option_fix(argv: list[str], spec: dict) -> tuple[str, str | None]:
    """run 组命令写了不认识的选项（多半是照别的命令的习惯写了 --repo、--verbose）：去掉它和它的值，其余认识的选项与
    位置参数原样保留，拼成可直接执行的完整命令；resume 的 --run-dir 换回位置参数。未知选项后面跟着一个存在的目录时，
    那多半是位置参数（如 `resume --verbose 运行目录 --wait`），保留它；必填位置参数实在找不到才用占位词。
    认识的、要值的选项后面紧跟的就是那个"未知选项"（`resume RD --note --Foo`）：那是以 -- 开头的值，写成 --note=--Foo，
    不能只留一个没值的 --note（粘贴即 MISSING_ARG）。返回 (fix, 补充提示或 None)。"""
    name = argv[0]
    known = {a["name"] for a in spec["args"] if a["name"].startswith("--")} - ({"--run-dir"} if name == "resume" else set())
    switches = {"--" + k.replace("_", "-") for k in SWITCHES.get(name, ())}
    pos_names = [a["name"] for a in spec["args"] if not a["name"].startswith("--")]
    positionals, loose, kept, joined, i = [], [], [], [], 1
    while i < len(argv):
        token = argv[i]
        if not K._OPT_LIKE.match(token):
            positionals.append(token)
            i += 1
            continue
        opt, eq, value = token.partition("=")
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        takes = not eq and opt not in switches and nxt is not None and not K._OPT_LIKE.match(nxt)
        dashed = (not eq and opt not in switches and nxt is not None and K._OPT_LIKE.match(nxt)
                  and nxt.partition("=")[0] not in known | {"--run-dir"})
        if opt in known and dashed:
            kept.append(f"{opt}={nxt}")
            joined.append(opt)
            i += 2
            continue
        if name == "resume" and opt == "--run-dir":
            if eq or takes:
                positionals.insert(0, value if eq else nxt)
        elif opt in known:
            kept += [token] + ([nxt] if takes else [])
        elif takes and Path(nxt).expanduser().is_dir():
            loose.append(nxt)
        i += 2 if takes else 1
    if not positionals and loose:
        positionals = loose[:1]
    words = [name]
    for pname in pos_names:
        if positionals:
            words.append(shlex.quote(positionals.pop(0)))
        elif any(a["name"] == pname and a["required"] for a in spec["args"]):
            words.append(PLACEHOLDER.get(pname, pname))
    hint = f"以 -- 开头的值写成 {joined[0]}=值" if joined else None
    return " ".join(words + [shlex.quote(x) for x in kept]), hint


# authoring 组里只读的两条命令 --loop 也认名字；改定义的命令仍只认路径（名字不该悄悄落成 cwd 下的新文件）
BY_NAME = ("explain", "validate")

SWITCHES = {"explain": ("verbose",), "var": ("required",), "publish": ("off", "no_ff_only", "no_human"),
            "boundary": ("network",), "create": ("auto", "force"), "run": ("wait", "detach"), "resume": ("wait", "detach"), "gc": ("apply",), "executors": ("read_only",)}


POSITIONAL = {"create": "描述", "explain": "节点 id", "var": "变量名", "executors": "额度源 id"}


def _check_switches(argv: list[str], kw: dict) -> None:
    """开关带值统一走 _bool（拼法见 commands.SWITCH_WORDS）。值不是开关拼法多半是后面的位置参数被开关吃了：点明，
    并给把它挪到开关前面的命令。"""
    for key in SWITCHES.get(argv[0], ()):
        if key not in kw:
            continue
        try:
            K._bool(kw[key], key, "")
            continue
        except K.CommandError:
            pass
        opt, words = "--" + key.replace("_", "-"), kw[key]
        i = next((i for i, t in enumerate(argv) if t == opt and argv[i + 1:i + 1 + len(words)] == words), None)
        if i is None:   # --x=值 写法：就是值写错了
            raise CliError("BAD_VALUE", f"{opt} 的值不对：开关{K.SWITCH_WORDS}，收到 {K._text(words)!r}",
                           "", f"开关{K.SWITCH_WORDS}：写 {opt} 或 {opt}=false")
        if argv[0] not in POSITIONAL:
            raise CliError("BAD_VALUE", f"{opt} 的值不对，收到 {K._text(words)!r}",
                           "", f"开关{K.SWITCH_WORDS}：写 {opt} 或 {opt}=false")
        what = POSITIONAL.get(argv[0], "位置参数")
        spec = next(c for c in all_commands() if c["name"] == argv[0])
        slots = [K._key(a["name"]) for a in spec["args"] if not a["name"].startswith("-")]
        if slots and all(s in kw for s in slots):
            # T10：位置参数已经给满，挪到开关前面只会多一个参数（EXTRA_ARGS），fix 留空，说明进 hint
            raise CliError("BAD_VALUE", f"{opt} 是开关（{K.SWITCH_WORDS}），后面的 {K._text(words)!r} 被当成了它的值；"
                           f"{what}已经给了，它也不是开关值，什么都没改", "",
                           f"开关{K.SWITCH_WORDS}：写 {opt} 或 {opt}=false；{K._text(words)!r} 是多写的就删掉")
        moved = argv[:1] + words + argv[1:i + 1] + argv[i + 1 + len(words):]
        raise CliError("BAD_VALUE", f"{opt} 是开关（{K.SWITCH_WORDS}），后面的 {K._text(words)!r} 被当成了它的值；"
                       f"它若是{what}，要放到开关前面", shlex.join(moved), f"按 fix 把{what}挪到 {opt} 前面再执行")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    names = {c["name"] for c in all_commands()} | {"help"}
    try:
        resp = dispatch(argv)
    except (CliError, K.CommandError) as e:
        try:
            summary = summary_of(_loop_for_summary(argv))
        except Exception:  # 摘要是补救信息，必须保留原始参数错误
            summary = dict(NO_SUMMARY)
        resp = response(False, errors=[e.error], summary=summary)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError) as e:
        resp = response(False, errors=[{"code": "BAD_PATH", "message": str(e), "at": "", "fix": ""}])
    except Exception as e:  # noqa: BLE001 - 任何异常都要落成一个 JSON
        say(f"异常：{type(e).__name__}: {e}")
        resp = response(False, errors=[{"code": "EXCEPTION", "message": f"{type(e).__name__}: {e}", "at": "", "fix": "",
                                        "hint": "看 stderr；多半是 bug"}])
    resp = purify(resp, names)
    if argv and argv[0] in LOOPLESS:
        resp.pop("summary", None)
    try:
        text = json.dumps(resp, ensure_ascii=False, allow_nan=False, default=str)
    except ValueError as e:  # 结果里混进了 NaN/Infinity：不输出非法 JSON
        resp = response(False, errors=[{"code": "EXCEPTION", "message": f"结果含非有限数：{e}", "at": "", "fix": ""}])
        text = json.dumps(resp, ensure_ascii=False, allow_nan=False)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
    if any(e["code"] == "EXCEPTION" for e in resp["errors"]):
        return 2
    return 1 if resp["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())

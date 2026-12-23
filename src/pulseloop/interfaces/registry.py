"""本机 loop 注册表：按名字找 loop。cli、mcp、tui 共用。

扫描顺序就是同名时的优先级（先到先得）：
  <cwd>/loops/*.json → <cwd>/loop.json → PULSELOOP_LOOPS（冒号分隔，按写的顺序）→ ~/.pulseloop/loops/*.json
名字是文件名去掉 .json，不读 loop 里的 name 字段。同名的后来者照样列出，shadowed_by 写遮住它的那个路径。
设计记录旁文件（*.design.json）不列；services.read_loop 读不通的文件（含解析路径时的 OS 级错误，如循环链接）
记成这一条的跳过项，不影响别的条目。符号链接别名没有自己的旁文件时，按链接目标找设计记录。
goal 取旁文件 spec.goal，变量说明取 loop.vars 的 description 与旁文件 notes 里指向该变量的那几条。
旁文件只是说明：哪个字段形状不对（goal 不是文字、vars/notes 不是列表……）就只丢那个字段，
在该条的 design_problem 里写明，loop 照列、名字照占，不让一个旁文件挡住整个注册表或 MCP 服务。

--loop 的值不含 / 且不以 .json 结尾（也不是 . 或 ..）就是名字（resolve）；按名字解析不到报 UNKNOWN_LOOP 并列出可用名字。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

class UnknownLoop(LookupError):
    def __init__(self, error: dict):
        super().__init__(error["message"])
        self.error = error


def roots(cwd: str | Path | None = None, env: str | None = None) -> list[Path]:
    """要扫的目录，按优先级；同一目录（resolve 后）只留第一次。"""
    env = os.environ.get("PULSELOOP_LOOPS", "") if env is None else env
    found = [Path(cwd or Path.cwd()) / "loops"]
    found += [Path(p).expanduser() for p in env.split(":") if p]
    found.append(Path.home() / ".pulseloop" / "loops")
    out: list[Path] = []
    for p in found:
        if _key(p) not in {_key(q) for q in out}:
            out.append(p)
    return out


def files(cwd: str | Path | None = None, env: str | None = None) -> list[Path]:
    """候选文件，按优先级：各目录下的 *.json（不含 *.design.json），<cwd>/loop.json 紧跟 <cwd>/loops；同一物理文件同名只列一次，不同名的符号链接别名保留。"""
    here = Path(cwd or Path.cwd())
    out: list[Path] = []
    for root in roots(cwd, env):
        if root.is_dir():
            out += [p for p in sorted(root.glob("*.json")) if not p.name.endswith(".design.json")]
        if root == here / "loops" and (here / "loop.json").is_file():
            out.append(here / "loop.json")
    seen: set[tuple[Path, str]] = set()
    unique = []
    for p in out:
        if (_key(p), p.name) not in seen:
            seen.add((_key(p), p.name))
            unique.append(p)
    return unique


def read_loop(source):
    """扫描条目时才加载服务层的定义读取器。"""
    from pulseloop.services.common import read_loop as read_definition
    return read_definition(source)


def scan(cwd: str | Path | None = None, env: str | None = None) -> tuple[list[dict], list[str]]:
    """返回 (loops, skipped)。loops 按优先级，每项 {name, path, goal, vars, design, shadowed_by}；
    skipped 每项一句"跳过 X：原因"。读不通的文件也占住它的名字（同名的低优先级文件标为被它遮住）。"""
    loops, skipped, owner = [], [], {}
    for path in files(cwd, env):
        name = path.name.removesuffix(".json")
        first = owner.setdefault(name, path)
        try:
            loop, _, errors = read_loop(path)
        except (OSError, RuntimeError) as e:   # F-04：解析路径时的 OS 级错误（循环链接、权限……）只算这一条的读取错误
            loop, errors = None, [{"code": "UNREADABLE", "message": f"读不了 loop 文件：{type(e).__name__}: {e}"}]
        if loop is None:
            why = "；".join(f"{e.get('code', '')} {e.get('message', '')}".strip() for e in errors[:2])
            skipped.append(f"跳过 {path}：{why or '读不通'}")
            continue
        spec, notes, design, problem = _design(path)
        loops.append({"name": name, "path": str(path), "goal": spec.get("goal", ""),
                      "vars": _vars(loop, spec, notes), "design": design, "design_problem": problem,
                      "shadowed_by": None if first == path else str(first)})
    return loops, skipped


def is_name(value: str) -> bool:
    """--loop 的值不含 / 且不以 .json 结尾就按名字解析（. 和 .. 是目录，不算名字）。"""
    return "/" not in value and os.sep not in value and not value.endswith(".json") and value not in (".", "..")


def resolve(value: str, cwd: str | Path | None = None, env: str | None = None) -> Path:
    """名字 → 注册表里优先级最高的那个文件；路径原样返回。解析不到抛 UnknownLoop（带可用名字）。"""
    if not is_name(value):
        return Path(value)
    hit = next((p for p in files(cwd, env) if p.name.removesuffix(".json") == value), None)
    if hit is not None:
        return hit
    names = sorted({x["name"] for x in scan(cwd, env)[0]})
    where = "、".join(str(p) for p in roots(cwd, env))
    raise UnknownLoop({
        "code": "UNKNOWN_LOOP", "at": "",
        "message": f"没有叫 {value!r} 的 loop（可用：{'、'.join(names) if names else '无'}）",
        "fix": "loops",
        "hint": f"名字是文件名去掉 .json，在 {where} 与 ./loop.json 里找；要用路径就写带 / 的路径或以 .json 结尾"})


def _key(p: Path) -> Path:
    try:
        return p.resolve()
    except (OSError, RuntimeError):   # 循环链接之类：留给 read_loop 报跳过
        return p.absolute()


def _plain(value):
    """去掉设计稿的 {value, assumed} 标注。"""
    if isinstance(value, dict) and set(value) == {"value", "assumed"}:
        return _plain(value["value"])
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _design(path: Path) -> tuple[dict, list, bool, str | None]:
    """(spec, notes, 有没有设计记录, 问题)。旁文件读不通或不是对象算没有。
    只留这里用到的字段且形状对的：spec.goal 文字、spec.vars 里 name 是文字的对象、notes 里 at/text 都是文字的条目；
    其余丢掉，问题写成一句话（指向旁文件），不抛。"""
    from pulseloop.services.common import design_path
    side = design_path(path)
    if not (side.exists() or side.is_symlink()) and path.is_symlink():
        side = design_path(_key(path))   # E-14：别名没有自己的旁文件时，按它指向的那个文件找设计记录
    try:
        record = json.loads(side.read_text(encoding="utf-8"))
        spec = _plain(record.get("spec")) if isinstance(record, dict) else None
    except (OSError, ValueError, RecursionError):
        return {}, [], False, None
    if not isinstance(record, dict):
        return {}, [], False, None
    problems = []
    if not isinstance(spec, dict):
        problems.append("spec 不是对象")
        spec = {}
    kept: dict = {}
    if isinstance(spec.get("goal"), str):
        kept["goal"] = spec["goal"]
    elif "goal" in spec:
        problems.append("spec.goal 不是文字")
    if isinstance(spec.get("vars"), list) and all(isinstance(v, dict) and isinstance(v.get("name"), str)
                                                  for v in spec["vars"]):
        kept["vars"] = spec["vars"]
    elif "vars" in spec:
        problems.append("spec.vars 不是 [{name: 文字, …}]")
    notes = record.get("notes", [])
    if not isinstance(notes, list):
        problems.append("notes 不是列表")
        notes = []
    good = [n for n in notes if isinstance(n, dict) and isinstance(n.get("at"), str) and isinstance(n.get("text"), str)]
    if len(good) != len(notes):
        problems.append(f"notes 里有 {len(notes) - len(good)} 条不是 {{at: 文字, text: 文字}}")
    problem = f"设计记录 {side} 的 " + "、".join(problems) + "，已忽略这几项" if problems else None
    return kept, good, True, problem


def _vars(loop: dict, spec: dict, notes: list) -> list[dict]:
    index = {v["name"]: i for i, v in enumerate(spec.get("vars") or [])}
    out = []
    for name, decl in (loop.get("vars") or {}).items():
        says = [decl["description"]] if decl.get("description") else []
        if name in index:
            at = f"/vars/{index[name]}"
            says += [n["text"] for n in notes if n["at"] == at or n["at"].startswith(at + "/")]
        out.append({"name": name, "required": bool(decl.get("required")), "default": decl.get("default"),
                    "help": "；".join(says)})
    return out

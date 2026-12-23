"""命令行 → authoring 调用。.agent/commands.yaml 驱动：命令名、位置参数、选项、必填都从那里读。

parse("add agent engineer --task \\"{{vars.task}}\\"") → ("add", {"kind": "agent", "id": "engineer", "task": ["{{vars.task}}"]})
dispatch(loop, name, kwargs) → catalog.schema $defs/response 形状的 dict（原地改 loop）。
run(loop, line) = parse + dispatch，解析错误也包成 Response，调用方只看一种形状。

写法约定（commands.yaml 只定参数名与必填，值的写法在这里定，也写进创建层提示词）：
- 一个选项吃到下一个 --选项 为止；--选项=值 也行（值本身以 -- 开头时用）。
- 列表：空格分隔，或一个 JSON 数组。对象：一个 JSON 对象，或若干 键=值。
- 开关（--x）：单写为真，或跟 true/false、yes/no、1/0、on/off（不分大小写）。其余值先按 JSON 解析，不是 JSON 就当字符串。
- set 的 目标.路径 可写成一个词；值里有空格不加引号也会拼回去。
"""
from __future__ import annotations

import copy
import json
import math
import re
import shlex
from collections.abc import Collection
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from ..authoring import catalog as C
from ..authoring import mutations as M
from ..authoring import patterns as P

Response = dict[str, Any]
_OPT = re.compile(r"^--([a-z][a-z0-9-]*)(=(.*))?$", re.S)
# 形如 --xxx 的词一律按选项看待（含下划线、大写、数字开头；只由字母、数字、下划线、连字符组成）：拼错的选项名报
# UNKNOWN_OPTION 并提示正确拼写，不再当成位置参数去报 EXTRA_ARGS。带点等其它字符的（如文件名 --x.json）不算选项，
# 照旧可以作为值分开写；以 -- 开头又像选项名的字面值要写成 --选项=值
_OPT_LIKE = re.compile(r"^--[A-Za-z0-9_][A-Za-z0-9_-]*(=(.*))?$", re.S)
# add 的节点层字段（A-20）：目录 COMMON_FIELDS 列的通用节点字段加 title；其余选项进 params
_NODE_FIELDS = {"title": "string", "timeout_seconds": "int", "idle_timeout_seconds": "int", "infra_retries": "int",
                "retry": "object", "join": "string", "ends": "string"}


class CommandError(Exception):
    """命令写错了（解析或取值）。code/message/fix 同 Response.errors 的条目。"""

    def __init__(self, code: str, message: str, fix: str, at: str = "", hint: str | None = None):
        super().__init__(message)
        self.error = {"code": code, "message": message, "at": at, "fix": fix}
        if hint:
            self.error["hint"] = hint


@lru_cache(maxsize=4)
def _specs(path: str | None = None) -> dict[str, dict]:
    """commands.yaml 里 group=authoring 的命令，按名字索引。"""
    return {c["name"]: c for c in C.load_commands(Path(path) if path else None)}


def specs(path: str | None = None) -> dict[str, dict]:
    """对外返回独立的命令与参数表；解析器复用自己的只读索引。"""
    return copy.deepcopy(_specs(path))


def _key(arg_name: str) -> str:
    return arg_name.lstrip("-").replace("-", "_")


def parse(line: str, commands: dict[str, dict] | None = None, *, one_word: bool = False,
          barriers: Collection[int] = ()) -> tuple[str, dict[str, Any]]:
    """一行命令 → (name, kwargs)。位置参数是字符串，选项是 list[str]（开关为空列表）。
    one_word（cli 的 run 组）：除 --var 外每个选项最多吃一个词，后面的词归位置参数（多了报 EXTRA_ARGS），
    同一选项重复时取最后一个；路径、描述不会再被拼进前一个选项的值。
    barriers：在对应 rest 下标之前存在被外层剥离的选项（如 --loop / init --force），到此截断前一个选项。"""
    commands = commands if commands is not None else _specs()
    try:
        tokens = shlex.split(line)
    except ValueError as e:
        raise CommandError("PARSE_ERROR", f"命令解析失败：{e}",
                           "validate（这条没执行；整条重写，值里有空格或引号就整体用另一种引号包住）")
    if not tokens:
        raise CommandError("EMPTY_COMMAND", "空命令", "validate")
    name, rest = tokens[0], tokens[1:]
    spec = commands.get(name)
    if spec is None:
        raise CommandError("UNKNOWN_COMMAND", f"没有命令 {name}（有：{' '.join(commands)}）",
                           "catalog（命令名只能从目录的命令段里选）")
    pos_names = [a["name"] for a in spec["args"] if not a["name"].startswith("--")]
    opts = {_key(a["name"]) for a in spec["args"] if a["name"].startswith("--")}
    wildcard = "参数" in opts  # add 的 --参数：任意选项都收，交给节点参数
    positionals: list[str] = []
    kwargs: dict[str, Any] = {}
    owner: list[str | None] = []   # 每个词归哪个选项（None = 位置参数）；F-07 用它把写成选项的位置参数挪回去
    barrier_set = set(barriers)
    cur: str | None = None
    for idx, t in enumerate(rest):
        if idx in barrier_set:
            cur = None
        hit = _OPT.match(t)
        if not hit and _OPT_LIKE.match(t):
            raw = t.partition("=")[0]
            guess = raw.lower().replace("_", "-")
            near = guess if _OPT.match(guess) and (_key(guess) in opts or wildcard) else None
            raise CommandError("UNKNOWN_OPTION", f"{name} 没有选项 {raw}（选项名只用小写字母、数字和连字符）", spec["usage"],
                               hint=f"是不是 {near}？" if near else None)
        if hit:
            cur = hit.group(1).replace("-", "_")
            if cur not in opts and not wildcard:
                raise CommandError("UNKNOWN_OPTION", f"{name} 没有选项 --{hit.group(1)}", spec["usage"])
            if one_word and cur != "var":
                kwargs[cur] = []
            kwargs.setdefault(cur, [])
            owner.append(cur)
            if hit.group(3) is not None:
                kwargs[cur].append(hit.group(3))
                if one_word and cur != "var":
                    cur = None
        elif cur is not None:
            kwargs[cur].append(t)
            owner.append(cur)
            if one_word and cur != "var":
                cur = None
        else:
            positionals.append(t)
            owner.append(None)
    if name == "set" and positionals and "." in positionals[0]:
        target, _, path = positionals[0].partition(".")
        positionals = [target, path] + ([" ".join(positionals[1:])] if len(positionals) > 1 else [])
    elif name == "set" and len(positionals) > 3:
        positionals = positionals[:2] + [" ".join(positionals[2:])]
    if len(positionals) > len(pos_names):
        raise CommandError("EXTRA_ARGS", f"{name} 多了参数 {' '.join(positionals[len(pos_names):])}",
                           f"{spec['usage']}；值里有空格要用引号包住")
    # F-07：位置参数与选项分开记：--kind=gate 这类写成选项的位置参数（只有收任意选项的 add 会走到这里）不算数
    pos_keys = {_key(n) for n in pos_names} - opts   # 同名且登记为选项的（resume 的 --run-dir）照常是选项
    misplaced = {k: kwargs.pop(k) for k in list(kwargs) if k in pos_keys}
    kwargs.update(zip(pos_names, positionals))
    others = [t for t, o in zip(rest, owner) if o is None or o not in pos_keys]
    twice = [k for k in misplaced if k in kwargs]
    if twice:
        raise CommandError("BAD_ARGS", f"{name} 的 {twice[0]} 是位置参数，已经给了 {kwargs[twice[0]]!r}，不能再写成 --{twice[0]}",
                           shlex.join([name, *others]))
    missing = [a["name"] for a in spec["args"] if a["required"] and _key(a["name"]) not in kwargs]
    if missing:
        fix = spec["usage"]
        if misplaced and all(len(misplaced.get(_key(n), [])) == 1 or _key(n) in kwargs for n in pos_names
                             if any(a["name"] == n and a["required"] for a in spec["args"])):
            fill = iter(positionals)
            words = [next(fill) if _key(n) in kwargs else misplaced[_key(n)][0] for n in pos_names
                     if _key(n) in kwargs or _key(n) in misplaced]
            fix = shlex.join([name, *words, *(t for t, o in zip(rest, owner) if o is not None and o not in pos_keys)])
        raise CommandError("MISSING_ARG", f"{name} 缺必填参数 {'、'.join(missing)}"
                           + (f"（{'、'.join('--' + k for k in misplaced)} 是位置参数，不写成选项）" if misplaced else ""), fix)
    return name, kwargs


# ---- 取值 ----

def _bad(opt: str, why: str, usage: str) -> CommandError:
    """选项取值解析错（_int、_num、_bool、_obj 等）。usage 带 <数> 之类的占位符，照做执行不了：fix 留空，
    写法进 hint（T9，A-06 跨线余项）。"""
    return CommandError("BAD_VALUE", f"--{opt.replace('_', '-')} 的值不对：{why}", "", hint=f"写法：{usage}")


class _NonFinite(ValueError):
    pass


# T8（B-14 余项）：拒重复键。语义与 services/common.py 的 DuplicateKey/_unique_pairs 逐条相同（同一个键第二次出现就抛、
# 带键名）。不直接 import 那一个：创建路径（init、add、set… 与 catalog）按层约定不许加载 pulseloop.services
# （tests/interfaces/test_cli.py 的 test_commands_build_coding_loop_without_runtime 查 sys.modules），services.common
# 又在本线文件边界之外、挪不到更低的层。两份由 tests/interfaces/test_smallfix6_interfaces.py 的 T8 用例对照守住。
class DuplicateKey(ValueError):
    """JSON 文本里同一个对象重复声明了键：json 默认只留后一个，前一个在校验前就丢了。"""

    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


def _unique_pairs(pairs: list) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise DuplicateKey(key)
        out[key] = value
    return out


def _reject(const: str):
    raise _NonFinite(const)


def strict_json(s: str) -> Any:
    """解析后递归检查所有数值；拒绝常量、浮点溢出和无法转为有限数的整数。
    任意深度的对象里重复声明同一个键抛 DuplicateKey（ValueError 的子类，带 key），不静默只留后一个（T8）。"""
    def check(value):
        if isinstance(value, dict):
            for child in value.values():
                check(child)
        elif isinstance(value, list):
            for child in value:
                check(child)
        elif isinstance(value, (int, float)):
            try:
                finite = math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite:
                raise _NonFinite("数值溢出")
    def integer(text):
        try:
            return int(text)
        except ValueError:
            raise _NonFinite("整数超出解析范围") from None
    value = json.loads(s, parse_constant=_reject, parse_int=integer, object_pairs_hook=_unique_pairs)
    check(value)
    return value


def _json(s: str) -> Any:
    """先按 JSON 解析，不是 JSON 就当字符串；NaN/Infinity、重复键不当字符串放过，直接报 BAD_ARGS。"""
    try:
        return strict_json(s)
    except _NonFinite as e:
        raise CommandError("BAD_ARGS", f"{s} 里有 {e}：只接受有限数（JSON 不允许 NaN/Infinity）",
                           "validate", hint="把值改成有限的数再执行这条命令") from None
    except DuplicateKey as e:
        raise CommandError("BAD_ARGS", f"{s} 里同一个对象重复声明了键 {e.key!r}：JSON 只会留下后一个",
                           "validate", hint=f"每个键只写一次（删掉或改名重复的 {e.key!r}）再执行这条命令") from None
    except ValueError:
        return s


def _text(v: Any) -> str | None:
    return " ".join(v) if isinstance(v, list) else v


def _int(v: list[str] | None, opt: str, usage: str) -> int | None:
    if v is None:
        return None
    try:
        n = int(_text(v))
    except (TypeError, ValueError):
        raise _bad(opt, "要一个整数", usage) from None
    try:
        finite = math.isfinite(n)
    except OverflowError:
        finite = False
    if not finite:
        raise _bad(opt, "整数超出可表示的有限数范围", usage)
    return n


def _num(v: list[str] | None, opt: str, usage: str) -> float | int | None:
    if v is None:
        return None
    x = _json(_text(v) or "")
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise _bad(opt, "要一个数", usage)
    return x


# 开关的拼法（裁定 13 / F-12）：兼容拼法保留，帮助（本模块文档串）、错误提示、层细则都列这同一组
SWITCH_TRUE = ("true", "yes", "1", "on")
SWITCH_FALSE = ("false", "no", "0", "off")
SWITCH_WORDS = "单写为真，或跟 true/false、yes/no、1/0、on/off（不分大小写）"


def _bool(v: list[str] | None, opt: str, usage: str) -> bool | None:
    if v is None:
        return None
    if not v:
        return True
    s = _text(v).lower()
    if s in SWITCH_TRUE:
        return True
    if s in SWITCH_FALSE:
        return False
    raise _bad(opt, f"开关{SWITCH_WORDS}", usage)


def _list(v: list[str] | None) -> list | None:
    if v is None:
        return None
    if len(v) == 1 and v[0].lstrip().startswith("["):
        x = _json(v[0])
        if isinstance(x, list):
            return x
    return list(v)


def _obj(v: list[str], opt: str, usage: str) -> dict:
    if len(v) == 1 and v[0].lstrip().startswith("{"):
        x = _json(v[0])
        if not isinstance(x, dict):
            raise _bad(opt, "JSON 对象写坏了", usage)
        return x
    out = {}
    for t in v:
        k, eq, val = t.partition("=")
        if not eq or not k:
            raise _bad(opt, f"{t} 不是 键=值，也不是 JSON 对象", usage)
        out[k] = _json(val)
    return out


def _typed(v: list[str], typ: str, opt: str, usage: str) -> Any:
    if typ == "string":
        return _text(v)
    if typ == "int":
        return _int(v, opt, usage)
    if typ == "number":
        return _num(v, opt, usage)
    if typ == "bool":
        return _bool(v, opt, usage)
    if typ == "list":
        return _list(v)
    if typ in ("object", "json_schema"):
        return _obj(v, opt, usage)
    return _json(v[0]) if len(v) == 1 else list(v)  # 目录里没有的参数：不猜类型，交给 schema 校验


# ---- 分发 ----

def _add(loop: dict, kw: dict, usage: str) -> Response:
    kind, nid = kw.pop("kind"), kw.pop("id")
    types = {p["name"]: p["type"] for p in C.NODES.get(kind, {}).get("params", [])}
    params: dict = {}
    fields: dict = {}
    for k, v in kw.items():
        if k in _NODE_FIELDS:
            fields[k] = _typed(v, _NODE_FIELDS[k], k, usage)
        else:
            params[k] = _typed(v, types.get(k, "any"), k, usage)
    return M.add(loop, kind, nid, params=params or None, **fields)


def _boundary(loop: dict, kw: dict, usage: str) -> Response:
    old = loop.get("boundary", {})
    fields: dict = {}
    for k in ("write_paths", "forbid_paths", "human_required_before"):
        if k in kw:
            fields[k] = _list(kw[k])
    cmds = {k: _list(kw[k]) for k in ("allow", "forbid") if k in kw}
    if cmds:
        fields["commands"] = {**old.get("commands", {}), **cmds}
    budget = {"cost": _num(kw.get("budget_cost"), "budget_cost", usage), "currency": _text(kw.get("currency")),
              "minutes": _num(kw.get("budget_minutes"), "budget_minutes", usage),
              "rounds": _int(kw.get("budget_rounds"), "budget_rounds", usage),
              "tokens": _int(kw.get("budget_tokens"), "budget_tokens", usage)}
    budget = {k: v for k, v in budget.items() if v is not None}
    if budget:
        fields["budget"] = {**old.get("budget", {}), **budget}
    if "network" in kw:
        fields["network"] = _bool(kw["network"], "network", usage)
    if "on_violation" in kw:
        fields["on_violation"] = _text(kw["on_violation"])
    return M.set_boundary(loop, **fields)


def _iterate(loop: dict, kw: dict, usage: str) -> Response:
    old = loop.get("iteration", {})
    fields: dict = {}
    for k in ("max_rounds", "review_every"):
        if k in kw:
            fields[k] = _int(kw[k], k, usage)
    if "metric" in kw:
        metrics = []
        for t in kw["metric"]:
            name, eq, src = t.partition("=")
            if not eq:
                raise _bad("metric", f"{t} 要写成 名=节点.字段", usage)
            metrics.append({"name": name, "from": src})
        fields["metrics"] = metrics
    for k in ("accept", "exit", "pause"):
        if k in kw:
            fields[k] = list(kw[k])
    if "select" in kw:
        fields["select"] = _text(kw["select"])
    if "prune_stall" in kw:
        fields["prune"] = {"stall": _int(kw["prune_stall"], "prune_stall", usage)}
    if "restart_from" in kw:
        fields["restart"] = {**old.get("restart", {}), "from": _text(kw["restart_from"])}
    if "reentry_precondition" in kw:
        fields["reentry"] = {**old.get("reentry", {}), "precondition": _text(kw["reentry_precondition"])}
    return M.set_iteration(loop, **fields)


def _branch(loop: dict, kw: dict, usage: str) -> Response:
    if "on" in kw:
        eq = kw.get("equals") or []
        if not eq:
            raise CommandError("MISSING_ARG", "branch --on 要配 --equals 值 目标", usage)
        to = eq[1] if len(eq) > 1 else _text(kw.get("pass"))
        if to is None:
            raise CommandError("MISSING_ARG", "branch --on 字段 --equals 值 后面要跟目标节点", usage)
        return P.branch_field(loop, kw["a"], _text(kw["on"]), _json(eq[0]), to, _text(kw.get("else")))
    return P.branch(loop, kw["a"], _text(kw.get("pass")), _text(kw.get("fail")))


def _retry(loop: dict, kw: dict, usage: str) -> Response:
    when = None
    if "when" in kw:
        field, eq, val = (_text(kw["when"]) or "").partition("=")
        if not eq:
            raise _bad("when", "要写成 字段=值，如 found=false", usage)
        when = {"field": field, "equals": _json(val)}
    mode = _text(kw.get("mode")) if "mode" in kw else None
    if mode not in (None, "redo", "continue"):
        raise _bad("mode", "只能是 redo 或 continue", usage)
    return P.retry(loop, kw["a"], _text(kw["from"]), _int(kw["max"], "max", usage), when, mode)


def _publish(loop: dict, kw: dict, usage: str) -> Response:
    if _bool(kw.get("off"), "off", usage):
        rest = {k: True for k in kw if k != "off"}
        return M.set_publish(loop, off=True, **rest)
    fields: dict = {}
    if "to" in kw:
        fields["to"] = _text(kw["to"])
    if _bool(kw.get("no_ff_only"), "no_ff_only", usage):
        fields["fast_forward_only"] = False
    if _bool(kw.get("no_human"), "no_human", usage):
        fields["require_human"] = False
    return M.set_publish(loop, **fields)


def _init(loop: dict, kw: dict, usage: str) -> Response:
    resp = M.init(kw["name"], _text(kw.get("template")))
    if resp["ok"]:
        loop.clear()
        loop.update(resp["result"])
    return resp


_HANDLERS: dict[str, Callable[[dict, dict, str], Response]] = {
    "init": _init,
    "add": _add,
    "remove": lambda loop, kw, u: M.remove(loop, kw["id"], kw.get("to")),
    "set": lambda loop, kw, u: M.set(loop, kw["目标"], kw["路径"], _json(kw["值"])),
    "var": lambda loop, kw, u: M.declare_var(loop, kw["name"], description=_text(kw.get("description")),
                                             required=bool(_bool(kw.get("required"), "required", u)),
                                             default=_json(_text(kw["default"])) if "default" in kw else None),
    "boundary": _boundary,
    "iterate": _iterate,
    "then": lambda loop, kw, u: P.then(loop, kw["a"], kw["b"]),
    "branch": _branch,
    "retry": _retry,
    "fanout": lambda loop, kw, u: P.fanout(loop, kw["a"], _list(kw["to"]) or [], _text(kw["join"])),
    "publish": _publish,
    "validate": lambda loop, kw, u: M.validate(loop),
}


def error_response(loop: dict, error: dict) -> Response:
    """解析/取值错误包成 Response：loop 没动，summary 照常给。"""
    v = M.validate(loop)
    return {"ok": False, "result": None, "errors": [error],
            "next": [{"command": error["fix"], "why": error["message"]}], "summary": v["summary"]}


def dispatch(loop: dict, name: str, kwargs: dict, *, commands: dict[str, dict] | None = None) -> Response:
    """把解析结果交给 authoring。catalog 与 explain 不在这里：cli、mcp 各自组目录、调 services.explain。"""
    usage = (commands if commands is not None else _specs()).get(name, {}).get("usage", name)
    try:
        handler = _HANDLERS.get(name)
        if handler is None:
            raise CommandError("UNKNOWN_COMMAND", f"命令 {name} 在创建层不可用", "validate")
        return handler(loop, dict(kwargs), usage)
    except CommandError as e:
        return error_response(loop, e.error)


def run(loop: dict, line: str) -> Response:
    """一行命令执行到底。任何写错都回 ok=false 的 Response，不抛异常。"""
    try:
        name, kwargs = parse(line)
    except CommandError as e:
        return error_response(loop, e.error)
    return dispatch(loop, name, kwargs)

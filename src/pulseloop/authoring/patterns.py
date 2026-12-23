"""连接模式：then / branch / branch_field / retry / fanout，编译成边和 retry。

模型只说模式，不写条件表达式；条件由起点节点的种类推导（见方向文档 §6）：
- check：pass = status in [pass, warn]，fail = status = fail
- judge：pass = verdict = pass，fail = verdict = block（needs_human 固定转为暂停，不出边）
- gate：pass = verdict = pass，fail = verdict = fail
- program / agent / model / notify：pass = 无条件边，fail = on_failure（重试耗尽后才走）

全部走 mutations 的同一套全量校验与回滚。
"""
from __future__ import annotations

from typing import Any

from . import mutations
from .mutations import Error, Response, _err


def _edge(a: str, b: str, when: dict | None = None) -> dict:
    e: dict = {"from": a, "to": b}
    if when is not None:
        e["when"] = when
    return e


def _add_edges(loop: dict, edges: list[dict], result: Any) -> Response:
    def apply() -> Error | None:
        for e in edges:
            for end in ("from", "to"):
                if e[end] not in loop.get("nodes", {}):
                    return _err("UNKNOWN_NODE", f"节点 {e[end]} 不存在，先 add（现有：{mutations._known(loop)}）",
                                "", ("catalog", f"先 add <种类> {e[end]} 再连"))
        loop.setdefault("edges", []).extend(edges)
        return None
    return mutations._mutate(loop, apply, result)


def then(loop: dict, a: str, b: str) -> Response:
    """顺序：a 跑完跑 b。"""
    return _add_edges(loop, [_edge(a, b)], {"edge": f"{a} → {b}"})


def branch(loop: dict, a: str, pass_to: str | None = None, fail_to: str | None = None) -> Response:
    """分流，条件按 a 的种类推导。pass_to / fail_to 至少给一个。"""
    def apply() -> Error | None:
        nodes = loop.get("nodes", {})
        for n in (a, pass_to, fail_to):
            if n is not None and n not in nodes:
                return _err("UNKNOWN_NODE", f"节点 {n} 不存在，先 add（现有：{mutations._known(loop)}）",
                            "", ("catalog", f"先 add <种类> {n} 再连"))
        if pass_to is None and fail_to is None:
            return _err("MISSING_PARAM", "branch 至少给 --pass 或 --fail 一个目标", "",
                        ("catalog", f"branch {a} 至少给 --pass <节点> 或 --fail <节点>"))
        kind = nodes[a]["kind"]
        if kind == "check":
            ok_when: dict | None = {"field": "status", "in": ["pass", "warn"]}
            bad_when: dict | None = {"field": "status", "equals": "fail"}
        elif kind == "judge":
            ok_when = {"field": "verdict", "equals": "pass"}
            bad_when = {"field": "verdict", "equals": "block"}
        elif kind == "gate":
            ok_when = {"field": "verdict", "equals": "pass"}
            bad_when = {"field": "verdict", "equals": "fail"}
        else:  # program / agent / model / notify / loop
            ok_when = None
            bad_when = {"on_failure": True}
        edges = []
        if pass_to is not None:
            edges.append(_edge(a, pass_to, ok_when))
        if fail_to is not None:
            edges.append(_edge(a, fail_to, bad_when))
        loop.setdefault("edges", []).extend(edges)
        return None
    return mutations._mutate(loop, apply, {"branch": a})


def branch_field(loop: dict, a: str, field: str, equals: Any, to: str,
                 else_to: str | None = None) -> Response:
    """按 a 输出的字段分流：等于 equals 走 to，其余走 else_to（给了的话）。"""
    edges = [_edge(a, to, {"field": field, "equals": equals})]
    if else_to is not None:
        edges.append(_edge(a, else_to, {"else": True}))
    return _add_edges(loop, edges, {"branch": a, "field": field})


def retry(loop: dict, a: str, from_: str, max_: int, when: dict | None = None, mode: str | None = None) -> Response:
    """a 失败回到 from_ 重跑，最多 max_ 次。from_ 必须是 a 自己或 a 的祖先（graph 查）。
    mode=continue：不撤回改动、在 from_ 原会话里接着改（from_ 须是 agent，graph 查）；redo 是默认，不落字段。"""
    def apply() -> Error | None:
        nodes = loop.get("nodes", {})
        for n in (a, from_):
            if n not in nodes:
                return _err("UNKNOWN_NODE", f"节点 {n} 不存在，先 add（现有：{mutations._known(loop)}）",
                            "", ("catalog", f"先 add <种类> {n} 再连"))
        r: dict = {"from": from_, "max": max_}
        if when is not None:
            r["when"] = when
        if mode == "continue":
            r["mode"] = mode
        nodes[a]["retry"] = r
        return None
    return mutations._mutate(loop, apply, {"retry": a})


def fanout(loop: dict, a: str, targets: list[str], join: str) -> Response:
    """并行：a 同时进 targets，全部完成后汇到 join。接 judge 就是 best-of-N。"""
    def apply() -> Error | None:
        if not targets:
            return _err("MISSING_PARAM", "fanout 至少给一个 --to 目标", "",
                        ("catalog", f"fanout {a} 至少给一个 --to 目标，如 --to <b> <c> --join {join}"))
        return None
    resp = mutations._mutate(loop, apply, None)
    if not resp["ok"]:
        return resp
    edges = [_edge(a, t) for t in targets] + [_edge(t, join) for t in targets]
    return _add_edges(loop, edges, {"fanout": a, "join": join})

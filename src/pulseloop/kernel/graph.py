"""loop 定义的结构校验与拓扑。纯函数，authoring 也用它。

输入已过 loop.schema.json 的定义；check() 输出 schema 表达不了的错误，形状与
catalog.schema.json#/$defs/response 的 errors[] 一致：{code, message, at, fix}。
at 是 JSON pointer，fix 尽量是一条命令。不读任何文件（node_file 的内容不查）。

普通边不许成环；回边只由 retry.from 产生，不在 edges 里，所以拓扑、祖先都只看 edges。
"""
from __future__ import annotations

import re
from collections import deque
from typing import Any, Iterable, Iterator, Mapping

from .types import CheckStatus, GateVerdict, JudgeVerdict

Error = dict[str, str]

TEMPLATE = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")
OPEN = True  # 布尔 schema：形状不受约束（node_file、builtin、没给 output_schema 的 argv）


def _closed(**props: Any) -> dict:
    return {"type": "object", "properties": props, "additionalProperties": False}


# 固定种类的 output 形状（与 result.schema.json 的 out_* 对应），给 metrics 和模板查字段用
FIXED_OUTPUT: dict[str, dict] = {
    "agent": _closed(summary={}, changed_files={}, session_id={},
                     remote_ref=_closed(origin={}, branch={}, base_sha={}, commit_sha={})),
    "check": _closed(schema={}, status={}, summary={}, findings={}, data=OPEN, checker=OPEN),  # = checker.schema 顶层
    "judge": _closed(verdict={}, reasons={}, decision=_closed(accept={}, exit={}, reason={})),
    "gate": _closed(verdict={}, by={}, decided_by={}, note={}),
    "notify": _closed(delivered={}, channel={}, message_id={}),
}
# 出现这些关键字就不做静态推断
_DYNAMIC = ("allOf", "anyOf", "oneOf", "not", "if", "patternProperties", "dependentSchemas", "unevaluatedProperties")
_ANNOTATIONS = {"$ref", "description", "title", "$comment", "examples", "default"}
# 条件边与 retry.when 能用的字段和取值
VERDICT_FIELD: dict[str, tuple[str, set[str]]] = {
    "check": ("status", {e.value for e in CheckStatus}),
    "judge": ("verdict", {e.value for e in JudgeVerdict}),
    "gate": ("verdict", {e.value for e in GateVerdict}),
}


def _err(code: str, message: str, at: str, fix: str) -> Error:
    return {"code": code, "message": message, "at": at, "fix": fix}


def ptr(*parts: Any) -> str:
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


class _Graph:
    """只用合法的边（两端存在、不是自环）建邻接表；可达集合按需缓存。"""

    def __init__(self, loop: Mapping):
        self.loop = loop
        self.nodes: Mapping[str, Mapping] = loop.get("nodes", {})
        self.edges: list[Mapping] = list(loop.get("edges", []))
        self.succ: dict[str, list[tuple[str, Mapping | None]]] = {n: [] for n in self.nodes}
        self.pred: dict[str, list[str]] = {n: [] for n in self.nodes}
        self.in_edges: dict[str, list[Mapping]] = {n: [] for n in self.nodes}
        self.out_edges: dict[str, list[Mapping]] = {n: [] for n in self.nodes}
        self.field_conditions: dict[str, list[Mapping]] = {}
        for e in self.edges:
            a, b = e["from"], e["to"]
            cond = e.get("when")
            if cond is not None and "field" in cond:
                self.field_conditions.setdefault(a, []).append(cond)
            if a in self.nodes and b in self.nodes and a != b:
                self.succ[a].append((b, e.get("when")))
                self.pred[b].append(a)
                self.in_edges[b].append(e)
                self.out_edges[a].append(e)
        self._reach: dict[str, set[str]] = {}
        self._ancestors: dict[str, set[str]] = {}

    def reach(self, n: str) -> set[str]:
        """n 的全部后代（不含 n，除非成环）。"""
        if n not in self._reach:
            self._reach[n] = self._walk((b for b, _ in self.succ[n]))
        return self._reach[n]

    def ancestors(self, n: str) -> set[str]:
        if n not in self._ancestors:
            self._ancestors[n] = self._walk(self.pred.get(n, ()), reverse=True) - {n}
        return self._ancestors[n]

    def _walk(self, starts: Iterable[str], *, reverse: bool = False) -> set[str]:
        seen: set[str] = set()
        todo = list(starts)
        while todo:
            n = todo.pop()
            if n not in seen:
                seen.add(n)
                todo.extend(self.pred[n] if reverse else (b for b, _ in self.succ[n]))
        return seen

    def unreachable(self) -> list[str]:
        seen = self._walk(self.entries())
        return [n for n in self.nodes if n not in seen]

    def waves(self) -> list[list[str]]:
        indegree = {n: len(self.pred[n]) for n in self.nodes}
        todo = deque(n for n in self.nodes if not indegree[n])
        level = {n: 0 for n in todo}
        done = 0
        while todo:
            n = todo.popleft()
            done += 1
            for b, _ in self.succ[n]:
                indegree[b] -= 1
                level[b] = max(level.get(b, 0), level[n] + 1)
                if not indegree[b]:
                    todo.append(b)
        if done != len(self.nodes):
            raise ValueError("普通边成环，无法分波次：" + "、".join(n for n in self.nodes if indegree[n] > 0))
        waves: list[list[str]] = [[] for _ in range(max(level.values(), default=-1) + 1)]
        for n in self.nodes:  # 层号已定，单次遍历保留每一波的节点声明顺序
            waves[level[n]].append(n)
        return waves

    def entries(self) -> list[str]:
        """入口：所有没有入边的节点，孤立节点也算（多节点时另报 ISOLATED）。"""
        return [n for n in self.nodes if not self.pred[n]]

    def kind(self, n: str) -> str:
        return self.nodes[n]["kind"]

    def output_shape(self, n: str) -> Any:
        kind, params = self.kind(n), self.nodes[n].get("params", {})
        if kind in ("program", "model"):
            return params.get("output_schema", OPEN)
        return FIXED_OUTPUT.get(kind, OPEN)

    def is_human_gate(self, n: str) -> bool:
        return self.kind(n) == "gate" and self.nodes[n].get("params", {}).get("mode") == "human"


def _deref(root: Any, shape: Any) -> Any:
    """解析本地 $ref（#/...）。非本地、带约束性兄弟关键字、解析失败、跳太多次、路径上遇到根以外带 $id 的
    子 schema（它会改变 $ref 的解析基准，这里不实现 $id 作用域）都返回 None，即"无法确认"。"""
    for _ in range(16):
        if not (isinstance(shape, Mapping) and "$ref" in shape):
            return shape
        ref = shape["$ref"]
        if (ref != "#" and not ref.startswith("#/")) or set(shape) - _ANNOTATIONS:
            return None
        node = root
        for part in (() if ref == "#" else ref[2:].split("/")):
            part = part.replace("~1", "/").replace("~0", "~")
            if node is not root and _scoped(node):
                return None
            if isinstance(node, Mapping) and part in node:
                node = node[part]
            elif isinstance(node, list) and part.isascii() and part.isdigit() and int(part) < len(node):
                node = node[int(part)]
            else:
                return None
        if node is not root and _scoped(node):
            return None
        shape = node
    return None


def _scoped(node: Any) -> bool:
    return isinstance(node, Mapping) and "$id" in node


def _field_ok(root: Any, path: str) -> bool:
    """三态查字段，只有确定不存在才返回 False；存在或无法静态确认都返回 True。

    无法确认：布尔 true、非本地或带兄弟的 $ref、allOf/anyOf/oneOf 等组合、additionalProperties 不是 false。
    确定不存在：布尔 false、type 不含 object/array 还要往下走、封闭对象（additionalProperties: false）里没有这个字段。
    """
    shape = root
    for seg in path.split("."):
        shape = _deref(root, shape)
        if shape is None or shape is True or not isinstance(shape, (Mapping, bool)):
            return True
        if shape is False:
            return False
        if any(k in shape for k in _DYNAMIC) or (shape is not root and _scoped(shape)):
            return True
        typ = shape.get("type")
        kinds = typ if isinstance(typ, list) else [typ]
        if "array" in kinds:
            if "object" in kinds:  # 可能按对象键或数组下标解释，不武断拒绝
                return True
            if not seg.isascii() or not seg.isdigit():
                return False
            index = int(seg)
            if "maxItems" in shape and index >= shape["maxItems"]:
                return False
            prefix = shape.get("prefixItems", [])
            shape = prefix[index] if index < len(prefix) else shape.get("items", True)
            continue
        if typ is not None and "object" not in kinds:
            return False
        props = shape.get("properties", {})
        if seg in props:
            shape = props[seg]
        elif seg in shape.get("required", []):
            return True
        else:
            return shape.get("additionalProperties", True) is not False
    return _deref(root, shape) is not False


def _values(cond: Mapping) -> list:
    return [cond["equals"]] if "equals" in cond else list(cond.get("in", []))


# ---- 公开的拓扑函数 ----

def ancestors(loop: Mapping, node_id: str) -> set[str]:
    return _Graph(loop).ancestors(node_id)


def entries(loop: Mapping) -> list[str]:
    return _Graph(loop).entries()


def topological_waves(loop: Mapping) -> list[list[str]]:
    """按波次分层：同一波的节点互不依赖，可并行。波内按定义顺序。有环抛 ValueError。"""
    return _Graph(loop).waves()


def unreachable(loop: Mapping) -> list[str]:
    return _Graph(loop).unreachable()


# ---- 校验 ----

def check(loop: Mapping) -> list[Error]:
    g = _Graph(loop)
    errs: list[Error] = []
    if not g.nodes:
        errs.append(_err("EMPTY", "loop 还没有节点", "/nodes", "add <kind> <id> ..."))
    for step in (_check_edges, _check_conditions, _check_mixed, _check_cycles, _check_reachable, _check_retry, _check_nodes,
                 _check_templates, _check_iteration, _check_gates):
        errs.extend(step(g))
    return errs


def _known(g: _Graph) -> str:
    return " / ".join(list(g.nodes)[:4])


def _check_edges(g: _Graph) -> Iterator[Error]:
    seen: set[tuple[str, str, str]] = set()
    for i, e in enumerate(g.edges):
        a, b = e["from"], e["to"]
        for end in ("from", "to"):
            if e[end] not in g.nodes:
                yield _err("UNKNOWN_NODE", f"边引用的节点 {e[end]} 不存在", ptr("edges", i, end),
                           f"先 add <kind> {e[end]}，或改用已有节点 {_known(g)}")
        if a == b:
            yield _err("SELF_LOOP", f"{a} 连到了自己", ptr("edges", i),
                       f"删掉这条边；要让 {a} 失败后重跑用 retry {a} --from {a} --max 2")
        key = (a, b, repr(sorted((k, repr(v)) for k, v in e.get("when", {}).items())))
        if a != b and key in seen:
            yield _err("DUPLICATE_EDGE", f"{a} → {b} 重复出现，条件也相同", ptr("edges", i), "删掉这条边")
        seen.add(key)


def _check_conditions(g: _Graph) -> Iterator[Error]:
    by_from: dict[str, list[tuple[int, Mapping]]] = {}
    for i, e in enumerate(g.edges):
        if "when" in e and e["from"] in g.nodes:
            by_from.setdefault(e["from"], []).append((i, e["when"]))
    for a, conds in by_from.items():
        fields = [(i, c) for i, c in conds if "field" in c]
        for i, c in fields:
            yield from _cond_errors(g, a, c, ptr("edges", i, "when"))
        if any("else" in c for _, c in conds) and not fields:
            i = next(i for i, c in conds if "else" in c)
            yield _err("ORPHAN_ELSE", f"{a} 的 else 边没有同源的字段条件边", ptr("edges", i, "when"),
                       f"branch {a} --on <字段> --equals <值> <节点> --else <节点>")
        failures = [i for i, c in conds if "on_failure" in c]
        for i in failures[1:]:
            yield _err("MULTIPLE_ON_FAILURE", f"{a} 有不止一条失败边", ptr("edges", i, "when"),
                       f"只留一条 on_failure 边；失败后要做多件事先接一个节点再 fanout")


def _check_mixed(g: _Graph) -> Iterator[Error]:
    """同一 from 的出边里，无条件边不能和字段条件边/else 边并存：字段走了"另一边"时无条件边照样走，
    两边都跑。无条件扇出到多个目标合法；on_failure 边可以和任何边并存。"""
    plain: dict[str, list[int]] = {}
    branched: dict[str, list[int]] = {}
    for i, e in enumerate(g.edges):
        if e["from"] not in g.nodes:
            continue
        when = e.get("when")
        if when is None:
            plain.setdefault(e["from"], []).append(i)
        elif "field" in when or "else" in when:
            branched.setdefault(e["from"], []).append(i)
    for a, idx in plain.items():
        if a not in branched:
            continue
        others = "、".join(f"/edges/{j}（→ {g.edges[j]['to']}）" for j in branched[a])
        for i in idx:
            b = g.edges[i]["to"]
            yield _err("MIXED_EDGES", f"{a} → {b} 是无条件边，又和 {a} 的条件分支 {others} 并存："
                                      f"条件走另一边时 {b} 也会跑", ptr("edges", i),
                       f"remove {a} {b}，删掉这条无条件边；或把它改成字段条件：branch {a} --on <字段> --equals <值> {b}")


def _cond_errors(g: _Graph, n: str, cond: Mapping, at: str) -> Iterator[Error]:
    kind, field = g.kind(n), cond["field"]
    if kind in VERDICT_FIELD:
        want, allowed = VERDICT_FIELD[kind]
        if field != want:
            yield _err("BAD_FIELD", f"{n} 是 {kind}，条件只能用 {want}，不能用 {field}", at + "/field",
                       f"branch {n} --pass <节点> --fail <节点>")
            return
        bad = [v for v in _values(cond) if v not in allowed]
        if bad:
            yield _err("BAD_VALUE", f"{n}.{want} 只能是 {'/'.join(sorted(allowed))}，不能是 {bad[0]!r}", at,
                       f"把取值改成 {'、'.join(sorted(allowed))} 之一")
    elif not _field_ok(g.output_shape(n), field):
        yield _err("BAD_FIELD", f"{n} 的输出里没有声明字段 {field}", at + "/field",
                   f"在 {n} 的 output_schema.properties 里声明 {field}，或改用已声明的字段")


def _check_cycles(g: _Graph) -> Iterator[Error]:
    # Kosaraju：先按正向邻接表迭代 DFS 取结束顺序，再沿反向邻接表分组。
    seen: set[str] = set()
    finished: list[str] = []
    for start in g.nodes:
        if start in seen:
            continue
        seen.add(start)
        stack = [(start, iter(g.succ[start]))]
        while stack:
            n, successors = stack[-1]
            edge = next(successors, None)
            if edge is None:
                stack.pop()
                finished.append(n)
            elif (child := edge[0]) not in seen:
                seen.add(child)
                stack.append((child, iter(g.succ[child])))

    component: dict[str, str] = {}
    for start in reversed(finished):
        if start in component:
            continue
        todo = [start]
        component[start] = start
        while todo:
            for parent in g.pred[todo.pop()]:
                if parent not in component:
                    component[parent] = start
                    todo.append(parent)

    members: dict[str, list[str]] = {}
    for n in g.nodes:
        members.setdefault(component[n], []).append(n)
    first_edge: dict[str, int] = {}
    for i, e in enumerate(g.edges):
        group = component.get(e["from"])
        if group is not None and group == component.get(e["to"]):
            first_edge.setdefault(group, i)
    for group, comp in members.items():
        if len(comp) > 1:  # 自环由 _check_edges 单独诊断
            yield _err("CYCLE", f"{'、'.join(comp)} 互相可达，普通边成环", ptr("edges", first_edge[group]),
                       f"删掉环上的一条边；要回到上游重跑用 retry {comp[-1]} --from {comp[0]} --max 2")


def _check_reachable(g: _Graph) -> Iterator[Error]:
    for n in g.unreachable():
        yield _err("UNREACHABLE", f"从入口出发到不了 {n}", ptr("nodes", n), f"then <上游节点> {n}，或 remove {n}")
    if len(g.nodes) > 1:
        for n in g.nodes:
            if not g.pred[n] and not g.succ[n]:
                yield _err("ISOLATED", f"{n} 没有任何边连着，会作为单独的入口空跑", ptr("nodes", n),
                           f"then <上游节点> {n} 或 then {n} <下游节点>，或 remove {n}")


def _check_retry(g: _Graph) -> Iterator[Error]:
    for n, node in g.nodes.items():
        r = node.get("retry")
        if not r:
            continue
        at, src = ptr("nodes", n, "retry"), r["from"]
        if src not in g.nodes:
            yield _err("UNKNOWN_NODE", f"{n} 的 retry.from {src} 不存在", at + "/from",
                       f"retry {n} --from <{n} 或它的上游> --max {r['max']}")
        elif src != n and src not in g.ancestors(n):
            ups = "、".join(sorted(g.ancestors(n))) or "无"
            yield _err("RETRY_NOT_ANCESTOR", f"{n} 的 retry.from {src} 不是它的上游（上游：{ups}）", at + "/from",
                       f"retry {n} --from <{ups} 之一> --max {r['max']}")
        if r.get("mode") == "continue" and src in g.nodes and g.kind(src) != "agent":
            # 接着改是续 agent 的会话（2026-11-26 retry-continue）；去掉 mode 即回到默认的 redo，其余重试设置不动
            yield _err("CONTINUE_NOT_AGENT", f"{n} 的 retry.mode=continue，但 retry.from {src} 是 {g.kind(src)}，不是 agent："
                       "接着改只能在 agent 原来的会话里续", at + "/mode", f"set {n}.retry.mode null")
        when = r.get("when")
        if when is not None:
            if "field" not in when:
                yield _err("BAD_CONDITION", "retry.when 只能是字段条件（field + equals/in）", at + "/when",
                           f"retry {n} --from {src} --max {r['max']} --when <字段>=<值>")
            else:
                yield from _cond_errors(g, n, when, at + "/when")


def _norm(path: str) -> list[str]:
    return [p for p in path.split("/") if p not in ("", ".")]


def _under(path: str, roots: list[str]) -> bool:
    parts = _norm(path)
    return any(parts[:len(r)] == r for r in map(_norm, roots))


def output_schema_errors(schema: Any, at: str) -> list[Error]:
    """运行时的 program/model 输出必须是对象；只静态拒绝明确排斥 object 的 type。"""
    typ = schema.get("type") if isinstance(schema, Mapping) else None
    if typ is not None and "object" not in (typ if isinstance(typ, list) else [typ]):
        return [_err("OUTPUT_NOT_OBJECT", "output_schema 的 type 必须允许 object，节点输出只能是 JSON 对象",
                     at + "/type", "catalog")]
    return []


def _check_nodes(g: _Graph) -> Iterator[Error]:
    boundary = g.loop.get("boundary", {})
    for n, node in g.nodes.items():
        params, at = node.get("params", {}), ptr("nodes", n, "params")
        if node["kind"] in ("program", "model"):
            yield from output_schema_errors(params.get("output_schema"), at + "/output_schema")
        if node["kind"] == "agent":
            src = params.get("session_from")
            if src is not None and src not in g.nodes:
                yield _err("UNKNOWN_NODE", f"{n} 要续接的 {src} 不存在", at + "/session_from",
                           f"set {n}.session_from <已有的 agent 节点>")
            elif src is not None and (g.kind(src) != "agent" or src not in g.ancestors(n)):
                yield _err("BAD_SESSION", f"{n} 只能续接上游的 agent 节点，{src} 不是", at + "/session_from",
                           f"then {src} {n}，或去掉 session_from")
            if "write_paths" in boundary:
                for i, p in enumerate(params.get("write_paths", [])):
                    if not _under(p, boundary["write_paths"]):
                        yield _err("WRITE_PATHS_OUTSIDE", f"{n} 想写 {p}，超出 boundary.write_paths",
                                   at + ptr("write_paths", i),
                                   f"把 {p} 加进 boundary.write_paths，或从 {n}.write_paths 去掉")
        if (node["kind"] == "program" and "argv" in params and params.get("network")
                and boundary.get("network", True) is False):
            yield _err("NETWORK_CONFLICT", f"{n} 声明要联网，但 boundary.network 是 false", at + "/network",
                       f"set boundary.network true，或去掉 {n} 的 network")


def _strings(obj: Any, at: str) -> Iterator[tuple[str, str]]:
    if isinstance(obj, str):
        yield at, obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if k != "output_schema":  # 内嵌 JSON Schema 不是模板
                yield from _strings(v, at + ptr(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _strings(v, at + ptr(i))


def _same_value(a: Any, b: Any) -> bool:
    """图推断与实际调度共用：布尔只等于布尔，数字按值比较。"""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    return a == b


def _implies(cond: Mapping | None, other: Mapping | None) -> bool:
    """同源的边 cond 走了，other 是否一定也走（无条件/on_failure/else 各自同类；字段条件取值集合被包含）。"""
    if cond is None or other is None:
        return cond is None and other is None
    for key in ("on_failure", "else"):
        if key in cond:
            return key in other
    return (cond.get("field") is not None and cond.get("field") == other.get("field")
            and all(any(_same_value(a, b) for b in _values(other)) for a in _values(cond)))


class _Flow:
    """模板引用祖先时，引用者就绪那一刻祖先是否一定有输出。与 scheduler 的就绪语义对齐，保守、多项式。

    下面的"一定"都以本轮未定局为前提：定局（终结失败且没有出边被走、ends 节点成功）后不再派发任何节点。
    - ns[v]：v 就绪时本轮一定不会被跳过的节点。走了的边让目标不被跳过；同源且条件被蕴含的边一起走；
      不被跳过且出边全无条件的节点终将成功或定局，于是它的无条件后继也不被跳过。
    - fin[v]：v 就绪时一定已终结（成功、终结失败或跳过）的节点。all 等全部前驱终结，any 只等走了的那条；
      fin_of[v]：v 终结（跑完或被跳过，跳过时全部前驱已终结）时一定已终结的节点。
    祖先 src 在 owner 就绪时有输出，当且仅当 owner 的每条入边 e 被走时都能推出：要么 e 本身只在 src 有输出时
    才走（来自 src 的非失败边、gate 的任何出边、上游已可读、ends 节点的无条件出边走了即定局），要么 src
    已终结、不会被跳过、且终结失败无输出时整轮定局（没有 on_failure 出边）。普通边成环时不判（另报 CYCLE）。"""

    def __init__(self, g: _Graph):
        self.g = g
        indeg = {n: len(g.pred[n]) for n in g.nodes}
        todo = deque(n for n in g.nodes if not indeg[n])
        self.order: list[str] = []
        while todo:
            n = todo.popleft()
            self.order.append(n)
            for b, _ in g.succ[n]:
                indeg[b] -= 1
                if not indeg[b]:
                    todo.append(b)
        self.pos = {n: i for i, n in enumerate(self.order)}
        self.ins: dict[str, list[tuple[str, Mapping | None]]] = {n: [] for n in g.nodes}
        for u in g.nodes:
            for b, cond in g.succ[u]:
                self.ins[b].append((u, cond))
        self.pure = {n: all(c is None for _, c in g.succ[n]) for n in g.nodes}
        always = self._close(set(g.entries()))
        self.ns: dict[str, set[str]] = {}
        self.fin: dict[str, set[str]] = {}
        self.fin_of: dict[str, set[str]] = {}
        self.implied: dict[str, list[set[str]]] = {}
        for v in self.order:
            ins = self.ins[v]
            if not ins:
                self.ns[v], self.fin[v], self.fin_of[v], self.implied[v] = always, set(), {v}, []
                continue
            imp = [self._close(self.ns[u] | {b for b, c in g.succ[u] if _implies(cond, c)}) for u, cond in ins]
            self.implied[v] = imp
            self.ns[v] = self._close(set.intersection(*imp) | {v})
            fin = set.intersection(*({u} | self.fin[u] for u, _ in ins))
            preds = {u for u, _ in ins}
            skipped = set().union(*(self.fin_of[u] for u in preds))
            if g.nodes[v].get("join", "all") == "all":
                fin |= skipped
            self.fin[v] = fin
            self.fin_of[v] = {v} | (fin & skipped)

    def _close(self, seen: set[str]) -> set[str]:
        todo = list(seen)
        while todo:
            x = todo.pop()
            if self.pure[x]:
                for b, _ in self.g.succ[x]:
                    if b not in seen:
                        seen.add(b)
                        todo.append(b)
        return seen

    def escapes(self, src: str) -> bool:
        """src 终结失败且没有输出（崩溃）时本轮仍继续：有 on_failure 出边。gate 的失败由内核算出、总有输出。"""
        return self.g.kind(src) != "gate" and any(c is not None and "on_failure" in c for _, c in self.g.succ[src])

    def readable(self, src: str, owner: str, *, no_crash: bool = False, done: bool = False,
                 kept: bool = False) -> bool:
        """按真实语义判；三个开关各假设一件事成立，用来区分原因：no_crash src 不会无输出地失败，
        done src 在 owner 就绪前一定已终结，kept src 一定不被跳过。"""
        if owner not in self.pos or src not in self.pos:
            return True
        g, out = self.g, {}
        no_crash = no_crash or not self.escapes(src)
        for v in self.order[self.pos[src] + 1:self.pos[owner] + 1]:
            ok = bool(self.ins[v])
            for (u, cond), imp in zip(self.ins[v], self.implied[v]):
                if cond is None and g.nodes[u].get("ends"):
                    continue  # u 成功即定局，这条边走了也不会再派发
                if u == src:
                    if cond is None or "on_failure" not in cond or g.kind(src) == "gate" or no_crash:
                        continue
                elif out.get(u):
                    continue
                if not (no_crash and (done or src == u or src in self.fin[v] or src in self.fin[u])
                        and (kept or src in imp)):
                    ok = False
                    break
            out[v] = ok
        return out.get(owner, False)

    def causes(self, src: str, owner: str) -> list[str]:
        """owner 就绪时 src 可能没有输出的原因："skip" 可能被跳过、"order" 不等它跑完、"failure" 失败分流。"""
        if self.readable(src, owner):
            return []
        found = []
        if not self.readable(src, owner, no_crash=True):
            skip = not self.readable(src, owner, no_crash=True, done=True)
            found.append("skip" if skip or self.readable(src, owner, no_crash=True, kept=True) else "order")
        if self.escapes(src) and not self.readable(src, owner, done=True, kept=True):
            found.append("failure")
        return found or ["failure" if self.escapes(src) else "skip"]

    def any_joins(self, src: str, owner: str) -> list[str]:
        """src 到 owner 路上的 join=any 节点（含 owner）：它们一侧先到就放行，不等 src。"""
        g = self.g
        return [x for x in self.order if g.nodes[x].get("join") == "any"
                and x in g.reach(src) and (x == owner or owner in g.reach(x))]

    def readable_ancestors(self, owner: str, limit: int = 3) -> list[str]:
        """owner 一定读得到输出的上游，离 owner 近的在前。"""
        ups = [c for c in reversed(self.order[:self.pos.get(owner, 0)]) if c in self.g.ancestors(owner)]
        return [c for c in ups if not self.causes(c, owner)][:limit]


def _flow(g: _Graph) -> _Flow:
    if not hasattr(g, "_flow"):
        g._flow = _Flow(g)  # type: ignore[attr-defined]
    return g._flow  # type: ignore[attr-defined]


def _ancestor_errors(g: _Graph, src: str, owner: str, causes: list[str], at: str) -> Iterator[Error]:
    """两类原因同时成立时都报；fix 只给不改结构的 explain，结构怎么改留给人选（删失败分流会改坏语义）。"""
    f = _flow(g)
    if "order" in causes:
        mid = "、".join(f.any_joins(src, owner)) or owner
        yield _err("SKIPPED_ANCESTOR_REF", f"{owner} 就绪时不一定等到祖先 {src} 跑完：{mid} 是 join=any，另一侧先到就放行", at,
                   f"explain {owner}，把引用放到必经 {src} 且等它跑完的路径上，或不引用 {src} 的输出")
    elif "skip" in causes:
        yield _err("SKIPPED_ANCESTOR_REF", f"{owner} 引用了可能被条件跳过的祖先 {src}；存在绕过它的路径", at,
                   f"explain {owner}，把引用放到必经 {src} 的路径上，或不引用 {src} 的输出")
    if "failure" in causes:
        t = next(b for b, c in g.succ[src] if c is not None and "on_failure" in c)
        ok = "、".join(c for c in f.readable_ancestors(owner) if c != src)
        to = f"把引用改到 {owner} 一定读得到的上游（{ok}），或" if ok else ""
        yield _err("FAILED_ANCESTOR_REF",
                   f"{owner} 引用的祖先 {src} 可能失败：{src} 有 on_failure 分流到 {t}，"
                   f"失败后本轮不终结而 {owner} 仍可能就绪，此时 {src} 没有输出", at,
                   f"explain {owner}，{to}给 {owner} 加条件让它只在 {src} 成功后就绪，或不引用 {src} 的输出")


def _ref_errors(g: _Graph, ref: str, owner: str | None, at: str) -> Iterator[Error]:
    if ref in ("workspace", "run_dir"):
        return
    parts = ref.split(".")
    declared = g.loop.get("vars", {})
    if parts[0] == "vars" and len(parts) == 2:
        if parts[1] not in declared:
            have = "、".join(declared) or "无"
            yield _err("UNDECLARED_VAR", f"模板引用了未声明的变量 {parts[1]}（已声明：{have}）", at,
                       f"在 vars 里声明 {parts[1]}：set vars.{parts[1]}.required true")
    elif parts[0] == "inputs" and len(parts) >= 2:
        src = parts[1]
        if src not in g.nodes:
            yield _err("BAD_INPUT", f"模板引用的节点 {src} 不存在", at, f"改用已有节点 {_known(g)}")
        elif owner is not None and src not in g.ancestors(owner):
            yield _err("BAD_INPUT", f"{owner} 读不到 {src} 的输出：{src} 不是它的上游", at, f"then {src} {owner}")
        elif owner is not None and (causes := _flow(g).causes(src, owner)):
            yield from _ancestor_errors(g, src, owner, causes, at)
        elif len(parts) > 2 and not _field_ok(g.output_shape(src), ".".join(parts[2:])):
            yield _err("BAD_FIELD", f"{src} 的输出里没有声明字段 {'.'.join(parts[2:])}", at,
                       f"在 {src} 的 output_schema.properties 里声明它")
    else:
        yield _err("BAD_TEMPLATE", f"不认识的模板 {{{{{ref}}}}}", at,
                   "只能用 {{vars.X}} {{inputs.NODE.field}} {{workspace}} {{run_dir}}")


def _check_templates(g: _Graph) -> Iterator[Error]:
    for n, node in g.nodes.items():
        for at, s in _strings(node.get("params", {}), ptr("nodes", n, "params")):
            for ref in TEMPLATE.findall(s):
                yield from _ref_errors(g, ref, n, at)
    for at, s in _strings(g.loop.get("iteration", {}), "/iteration"):
        for ref in TEMPLATE.findall(s):
            yield from _ref_errors(g, ref, None, at)


def _rules(it: Mapping) -> Iterator[tuple[str, Any]]:
    acc = it.get("accept")
    if isinstance(acc, list):
        yield from ((ptr("iteration", "accept", i), r) for i, r in enumerate(acc))
    elif acc is not None:
        yield ptr("iteration", "accept"), acc
    for key in ("exit", "pause"):
        yield from ((ptr("iteration", key, i), r) for i, r in enumerate(it.get(key, [])))
    for i, r in enumerate(it.get("restart", {}).get("when", [])):
        yield ptr("iteration", "restart", "when", i), r


def _fresh_metric(name: str, i: int, names) -> str:
    """给重名指标一个不在 names 里的名字（合 $defs/id：小写开头，至多 64 字符）。
    _check_iteration 传的 names 是已有的指标名加上本次 check 前面几条 fix 已经提议的名字（T3）：
    全部 fix 原样执行一遍即无重名。"""
    n = i
    while True:
        suffix = f"_{n}"
        candidate = name[:64 - len(suffix)] + suffix
        if candidate not in names:
            return candidate
        n += 1


def _check_iteration(g: _Graph) -> Iterator[Error]:
    # driver 经 scheduler 使用图；这里只在校验时加载，避免模块初始化环。
    from .driver import parse_rule

    it = g.loop.get("iteration") or {}
    names = [m["name"] for m in it.get("metrics", [])]
    taken = set(names)   # 已有的名字 + 本次 check 前面的 fix 提议过的名字（T3）
    first: dict[str, int] = {}
    for i, m in enumerate(it.get("metrics", [])):
        # 指标名是接纳、进展与轮记录共用的键：同名会让方向与取值各取一条（B-08），第二个及之后的同名都报
        if m["name"] in first:
            fresh = _fresh_metric(m["name"], i, taken)
            taken.add(fresh)
            yield _err("DUPLICATE_METRIC", f"指标 {m['name']} 与 iteration.metrics[{first[m['name']]}] 重名，"
                       "接纳与进展会各用一条", ptr("iteration", "metrics", i, "name"),
                       f"set iteration.metrics.{i}.name {fresh}")
        else:
            first[m["name"]] = i
        src, _, path = m["from"].partition(".")
        at = ptr("iteration", "metrics", i, "from")
        if src not in g.nodes:
            yield _err("UNKNOWN_NODE", f"指标 {m['name']} 读的节点 {src} 不存在", at, f"改用已有节点 {_known(g)}")
        elif not _field_ok(g.output_shape(src), path):
            yield _err("BAD_FIELD", f"指标 {m['name']} 读的 {src}.{path} 没有声明", at,
                       f"在 {src} 的 output_schema.properties 里声明 {path}")
    for at, rule in _rules(it):
        if isinstance(rule, Mapping) and "judge" in rule:
            j = rule["judge"]
            if j not in g.nodes:
                yield _err("UNKNOWN_NODE", f"判定规则引用的 judge 节点 {j} 不存在", at + "/judge", f"先 add judge {j}")
            elif g.kind(j) != "judge":
                yield _err("NOT_JUDGE", f"{j} 是 {g.kind(j)}，判定规则只能引用 judge 节点", at + "/judge",
                           "改成一个 judge 节点")
        elif isinstance(rule, str):
            try:
                parsed = parse_rule(rule)
            except (ValueError, OverflowError) as e:
                # 给一条可直接解析并执行的替换命令；具体目标仍由设计者选择。
                yield _err("BAD_RULE", str(e), at, f"set {at.lstrip('/').replace('/', '.')} builtin:no_regress")
                continue
            if parsed.metric is not None and parsed.metric not in names:
                yield _err("UNKNOWN_METRIC", f"规则用了未定义的指标 {parsed.metric}", at,
                           f"先在 iteration.metrics 里定义 {parsed.metric}")
    pre = it.get("reentry", {}).get("precondition")
    if pre is not None and (pre not in g.nodes or g.kind(pre) != "check"):
        yield _err("BAD_PRECONDITION", f"reentry.precondition 必须是 check 节点，{pre} 不是",
                   ptr("iteration", "reentry", "precondition"), "改成一个 check 节点")


def _approves(cond: Mapping | None) -> bool:
    """从 human gate 出去的这条边是否只在批准时走：无条件，或 verdict 只取 pass。"""
    return cond is None or (cond.get("field") == "verdict" and set(_values(cond)) == {"pass"})


def _ungated(g: _Graph, t: str) -> bool:
    """从入口出发，经过 human gate 的批准边就不再往下走；还能走到 t 就说明有一条路没经过人。"""
    starts = [n for n in g.nodes if not g.pred[n]]
    seen, todo = set(starts), deque(starts)
    while todo and t not in seen:
        x = todo.popleft()
        for b, cond in g.succ[x]:
            if b not in seen and not (g.is_human_gate(x) and _approves(cond)):
                seen.add(b)
                todo.append(b)
    return t in seen


def _success_ends(g: _Graph) -> list[str]:
    """显式 ends=success 与隐式成功叶节点都要查门禁；ends=failure 的叶节点除外。"""
    return [n for n, node in g.nodes.items() if node.get("ends") == "success"
            or (not g.succ[n] and node.get("ends") != "failure")]


def _check_gates(g: _Graph) -> Iterator[Error]:
    targets = g.loop.get("boundary", {}).get("human_required_before", [])
    fix = "add gate approve_{t} --mode human，把 {t} 的入边都改到 approve_{t} 之后：then approve_{t} {t}"
    for i, t in enumerate(targets):
        at = ptr("boundary", "human_required_before", i)
        if t not in g.nodes:
            yield _err("UNKNOWN_NODE", f"human_required_before 里的 {t} 不存在", at, f"改用已有节点 {_known(g)}")
        elif not g.is_human_gate(t) and _ungated(g, t):
            yield _err("MISSING_GATE", f"有一条到 {t} 的路径没经过 mode=human 的 gate", at, fix.format(t=t))
    # 发布撤不回：loop.publish 要人批准（require_human 默认 true）时，每条成功路径都必须经过 human gate。
    # 终点本身就是 human gate 也算经过（人驳回则 gate fail，本轮不会 success）。
    publish = g.loop.get("publish")
    if publish and publish.get("require_human", True) is not False:
        bare = [t for t in _success_ends(g) if not g.is_human_gate(t) and _ungated(g, t)]
        if bare:
            yield _err("MISSING_GATE", f"发布到 {publish['to']} 要人批准，但到 {'、'.join(bare)} 的成功路径没经过 mode=human 的 gate",
                       "/publish", "发布前必须有人批准：add gate approve --mode human 并接在成功路径上")

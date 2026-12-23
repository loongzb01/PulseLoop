"""对 loop dict 的原子操作。每条命令返回 catalog.schema.json#/$defs/response 形状的 dict。

约定：
- loop 是可变 dict，命令原地改；命令自己的参数错了（节点不存在、id 冲突、kind 不在闭集）
  则不改动，ok=false。
- 每步后全量校验：先 types.validate("loop")，再过 kernel/graph.check（错误经 doctor 翻译），再核对通知通道；
  validate 用的是同一套，所以 summary.valid 与 validate 对同一个 loop 同结论。
- ok 与 summary.valid 独立（response 语义）：命令成功不代表 loop 已合法。但本次改动直接
  造成的硬错误（成环、重复边、条件字段错、retry.from 不是祖先等）让命令失败并整体回滚。
- 没接边（ISOLATED/UNREACHABLE）、缺 gate（MISSING_GATE）、未声明变量（UNDECLARED_VAR）这类
  "还没搭完"的状态不挡命令，只反映在 summary.valid 和 next 里。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from ..kernel import graph, types
from . import doctor

Response = dict[str, Any]
Error = dict[str, str]

KINDS = [k.value for k in types.Kind]
TEMPLATES_DIR = Path(__file__).parent / "templates"
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

# 节点层字段：catalog.COMMON_FIELDS 列的通用节点字段加 title（A-20：add 的 --infra-retries/--retry 写到节点层，不进 params）
_NODE_FIELDS = {"title", "timeout_seconds", "idle_timeout_seconds", "infra_retries", "retry", "join", "ends"}
# 节点 id 保留名：vars / boundary / iteration 是 set 命令的顶层目标
_RESERVED = {"vars", "boundary", "iteration"}
_BOUNDARY_KEYS = {"write_paths", "forbid_paths", "commands", "network", "budget",
                  "human_required_before", "on_violation"}
_ITERATION_KEYS = {"max_rounds", "metrics", "accept", "exit", "pause", "decide", "select",
                   "review_every", "prune", "restart", "reentry"}
_PUBLISH_KEYS = {"to", "fast_forward_only", "require_human"}
# 命令造成的新错误里，这些 code = 命令本身搭错了，回滚；其余只是"还没搭完"
_FAIL_CODES = {
    "SELF_LOOP", "DUPLICATE_EDGE", "ORPHAN_ELSE", "MULTIPLE_ON_FAILURE",
    "BAD_FIELD", "BAD_VALUE", "BAD_CONDITION", "CYCLE",
    "RETRY_NOT_ANCESTOR", "BAD_SESSION", "CONTINUE_NOT_AGENT",
    "DUPLICATE_METRIC",   # T4：造成指标重名的命令回滚（loop 里原本就有的重名不拦，只拦新出现的）
}


def _err(code: str, message: str, at: str, fix: str | tuple[str, str]) -> Error:
    """fix 只放可执行命令；要作者选择或补充的说明给成 (命令, hint)。字符串里"，；（"之后的说明也拆进 hint（A-06）。"""
    command, hint = fix if isinstance(fix, tuple) else (fix, "")
    return doctor.finish({"code": code, "message": message, "at": at, "fix": command, **({"hint": hint} if hint else {})})


# 不给通道清单时的默认：内置的 stdout（调用方有 catalog 时传 catalog.channel_names(catalog)）
CHANNELS = ("stdout",)


def _validate_all(loop: dict, channels=CHANNELS) -> tuple[list[Error], bool]:
    """全量校验。返回 (翻译后的错误, graph 是否跑了)。schema 不过就不敢跑 graph，也不核对通道。"""
    schema_errs = doctor.schema_errors(types.validate("loop", loop))
    if schema_errs:
        return schema_errs, False
    errs = [doctor.translate(loop, e) for e in graph.check(loop)]
    for nid, node in loop.get("nodes", {}).items():
        if node.get("kind") == "notify" and node.get("params", {}).get("channel", "stdout") not in channels:
            errs.append({"code": "UNKNOWN_CHANNEL", "message": "未知通知通道；可选：" + ", ".join(sorted(channels)),
                         "at": graph.ptr("nodes", nid, "params", "channel"),
                         "fix": f"set {nid}.params.channel {json.dumps(sorted(channels)[0])}" if channels else "catalog",
                         "hint": "按目录的可用通道修改 channel：" + ", ".join(sorted(channels))})
    return errs, True


def _summary(loop: dict, errors: list[Error], graph_ran: bool) -> dict:
    return {
        "nodes": len(loop.get("nodes", {})),
        "edges": len(loop.get("edges", [])),
        "valid": not errors,
        "unreachable": graph.unreachable(loop) if graph_ran else [],
    }


def _next(loop: dict, errors: list[Error]) -> list[dict]:
    nodes = loop.get("nodes", {})
    if not nodes:
        return [{"command": "catalog", "why": "空 loop，先从目录选种类和参数，再用 add 加第一个节点"}]
    if errors:
        first = errors[0]
        why = first["message"]
        if first.get("hint"):
            why = f"{why}。{first['hint']}"
        return [{"command": first["fix"], "why": why}]
    if not loop.get("edges"):
        if len(nodes) == 1:
            return [{"command": "catalog", "why": "只有一个节点，可从目录选种类和参数，再用 add 加节点"}]
        return [
            {"command": "explain", "why": "有节点还没边：可用 then 连成串，或用 branch 按结果分流"},
        ]
    return [{"command": "validate", "why": "全部通过，确认一遍"}]


def _respond(loop: dict, result: Any, errors: list[Error] | None = None) -> Response:
    all_errs, graph_ran = _validate_all(loop)
    ok = errors is None
    errors = None if ok else [doctor.finish(e) for e in errors]
    return {
        "ok": ok,
        "result": result if ok else None,
        "errors": [] if ok else errors,
        "next": _next(loop, all_errs if ok else errors),
        "summary": _summary(loop, all_errs, graph_ran),
    }


# 回滚后，这些结构性错误指向的东西已不存在，fix 不能再去改它（更不能建议删原有的合法边）
_ROLLBACK_STRUCTURAL = {"SELF_LOOP", "ORPHAN_ELSE", "MULTIPLE_ON_FAILURE", "CYCLE"}


def _rollback_fix(err: Error, fix_hint: str | None) -> tuple[str, str]:
    """失败命令已回滚，fix 必须对回滚后的状态有意义。返回 (命令, 说明)：说明进 hint，不夹在 fix 里（A-06）。"""
    if err["code"] == "DUPLICATE_EDGE":
        return "validate", "这条边已经存在，不用再加"
    if err["code"] == "DUPLICATE_METRIC":
        # graph 给的改名 set 指向命令执行后的下标；回滚后那个下标可能不存在或是别的指标，不能照搬（T4）
        fresh = err["fix"].rsplit(" ", 1)[-1]
        return "validate", f"指标名重名，命令已整体回滚，loop 保持原样：{err['message']}；重发命令时换一个没用过的名字，例如 {fresh}"
    if err["code"] == "CONTINUE_NOT_AGENT":
        # graph 给的 set …retry.mode null 针对已写进去的 retry；回滚后节点可能根本没有 retry，照做会建出空 retry
        return "validate", (f"命令已整体回滚，loop 保持原样：{err['message']}；重发 retry 时 --from 指向 agent 节点，"
                            "或去掉 --mode（缺省 redo）")
    if err["code"] in _ROLLBACK_STRUCTURAL:
        return "validate", f"刚才的改动会破坏结构，已整体回滚，loop 保持原样：{err['message']}"
    if err["code"].startswith("SCHEMA") and fix_hint:
        return "catalog", ""
    return err["fix"], ""


def _container_snapshots(loop: dict) -> list:
    """记录现有 JSON 容器及其直接成员，回滚时也恢复外部已持有的引用。"""
    saved = {}
    pending = [loop]
    while pending:
        obj = pending.pop()
        if isinstance(obj, (dict, list)) and id(obj) not in saved:
            saved[id(obj)] = (obj, obj.copy())
            pending.extend(obj.values() if isinstance(obj, dict) else obj)
    return list(saved.values())


def _restore_containers(saved: list) -> None:
    for obj, contents in saved:
        if isinstance(obj, dict):
            obj.clear()
            obj.update(contents)
        else:
            obj[:] = contents


def _mutate(loop: dict, apply: Callable[[], Error | None], result: Any,
            fix_hint: str | None = None) -> Response:
    """apply() 原地改 loop，返回 None 表示参数没错；错误响应或异常都恢复原定义。
    fix_hint：命令因 schema 错误失败（已回滚）时给出的重试建议。"""
    prev = {(e["code"], e["at"]) for e in _validate_all(loop)[0]}
    backup = _container_snapshots(loop)
    try:
        arg_err = apply()
        if arg_err is not None:
            _restore_containers(backup)
            return _respond(loop, None, [arg_err])
        new = [e for e in _validate_all(loop)[0]
               if (e["code"], e["at"]) not in prev
               and (e["code"] in _FAIL_CODES or e["code"].startswith("SCHEMA"))]
        if new:
            _restore_containers(backup)
            errors = []
            for e in new:
                command, why = _rollback_fix(e, fix_hint)
                error = {**e, "fix": command}
                if e["code"].startswith("SCHEMA") and fix_hint:
                    error["hint"] = f"{fix_hint}；原命令已回滚。{e['hint']}"
                elif why:
                    error["hint"] = "；".join(x for x in (why, e.get("hint")) if x)
                errors.append(error)
            return _respond(loop, None, errors)
        return _respond(loop, result)
    except BaseException:
        _restore_containers(backup)
        raise


def _known(loop: dict) -> str:
    return " / ".join(list(loop.get("nodes", {}))[:4]) or "无"


def init(name: str = "loop", template: str | None = None) -> Response:
    """建一个 loop。template=None 从空起步；否则从 templates/<template>.json 起步。
    result 是新的 loop dict，之后的命令都改它。"""
    if not _NAME.match(name):
        return _respond({"schema": "pulseloop.loop/2", "name": "loop", "nodes": {}, "edges": []},
                        None, [_err("BAD_NAME", f"名字 {name!r} 不合法：小写字母开头，字母数字下划线", "/name",
                                    ("catalog", "名字要小写字母开头、只含小写字母数字下划线，改好后重发 init"))])
    if template is None:
        loop: dict = {"schema": "pulseloop.loop/2", "name": name, "nodes": {}, "edges": []}
        return _respond(loop, loop)
    available = {p.stem: p for p in TEMPLATES_DIR.glob("*.json") if p.is_file()}
    path = available.get(template) if isinstance(template, str) else None
    if path is None or not path.is_file():
        names = sorted(available)
        have = "、".join(names)
        fix = f"init {name} --template {names[0]}" if names else "catalog"
        return _respond({"schema": "pulseloop.loop/2", "name": name, "nodes": {}, "edges": []},
                        None, [_err("UNKNOWN_TEMPLATE", f"没有模板 {template}（现有：{have}）", "", fix)])
    loop = json.loads(path.read_text(encoding="utf-8"))
    loop["name"] = name
    loop["template"] = template
    return _respond(loop, loop)


def add(loop: dict, kind: str, id: str, params: dict | None = None, **fields: Any) -> Response:
    """加一个节点。fields 里可用 title / timeout_seconds / join / ends。"""
    def apply() -> Error | None:
        if kind not in KINDS:
            return _err("UNKNOWN_KIND", f"节点种类只有 {' / '.join(KINDS)}，没有 {kind}", "",
                        ("catalog", f"种类换成 {' / '.join(KINDS)} 之一后重发 add <种类> {id}"))
        if id in loop.get("nodes", {}):
            return _err("DUPLICATE_NODE", f"节点 {id} 已存在", f"/nodes/{id}",
                        ("catalog", f"{id} 已被占用：换个没用过的 id 重发 add {kind}，或先 remove {id} 再重新 add"))
        if id in _RESERVED:
            return _err("RESERVED_ID", f"{id} 是保留名（vars / boundary / iteration），不能当节点 id",
                        f"/nodes/{id}", ("catalog", f"换个 id 重发 add {kind}，如 {id}_node"))
        bad = fields.keys() - _NODE_FIELDS
        if bad:
            return _err("UNKNOWN_FIELD", f"节点层面没有字段 {sorted(bad)[0]}（可用：{'、'.join(sorted(_NODE_FIELDS))}）",
                        f"/nodes/{id}", ("catalog", f"add {kind} {id} 的节点参数放 params，层面字段只有 {'、'.join(sorted(_NODE_FIELDS))}"))
        if not _NAME.match(id):
            return _err("BAD_NAME", f"节点 id {id!r} 不合法：小写字母开头，字母数字下划线", f"/nodes/{id}",
                        ("catalog", "add 的 id 要小写字母开头、只含小写字母数字下划线"))
        node: dict = {"kind": kind, **fields}
        if params is not None:
            node["params"] = params
        loop.setdefault("nodes", {})[id] = node
        loop.setdefault("edges", [])
        return None
    hint = f"add {kind} {id} 带齐必填参数重新加（必填参数见 catalog 的 nodes.{kind}）"
    return _mutate(loop, apply, {"node": id}, fix_hint=hint)


def remove(loop: dict, id: str, to: str | None = None) -> Response:
    """删节点（连带它的边和 human_required_before 里的引用）；给了 to 就只删 id→to 的边。"""
    def apply() -> Error | None:
        if id not in loop.get("nodes", {}):
            return _err("UNKNOWN_NODE", f"节点 {id} 不存在（现有：{_known(loop)}）", f"/nodes/{id}",
                        ("catalog", f"remove 的对象必须是已有节点（现有：{_known(loop)}）"))
        edges = loop.get("edges", [])
        if not isinstance(edges, list):
            return _err("BAD_EDGE", "edges 必须是列表", "/edges", "catalog")
        for i, edge in enumerate(edges):
            if not isinstance(edge, dict) or not {"from", "to"} <= edge.keys():
                return _err("BAD_EDGE", "边必须含 from 和 to", f"/edges/{i}",
                            ("catalog", "补齐这条边的两个端点或在定义中删除它，再执行 remove"))
        if to is not None:
            if to not in loop["nodes"]:
                return _err("UNKNOWN_NODE", f"节点 {to} 不存在（现有：{_known(loop)}）", "",
                            ("catalog", "remove <a> <b> 的两端都得是已有节点"))
            matches = [i for i, e in enumerate(edges) if e["from"] == id and e["to"] == to]
            if not matches:
                return _err("UNKNOWN_EDGE", f"{id} → {to} 没有边", "", ("catalog", f"remove {id} {to} 只删已有的边"))
            loop["edges"].pop(matches[-1])  # 只删最后一条：重复边去重时不会误删原有的合法边
            return None
        loop["nodes"].pop(id)
        loop["edges"] = [e for e in edges if id not in (e["from"], e["to"])]
        hrb = loop.get("boundary", {}).get("human_required_before")
        if hrb and id in hrb:
            hrb.remove(id)
        return None
    return _mutate(loop, apply, {"removed": id if to is None else f"{id} → {to}"})


def set(loop: dict, id: str, path: str, value: Any) -> Response:  # noqa: A001 - 命令名就是 set
    """改一个字段。目标写法：节点用 <id>.<path>，顶层用 vars.<name>、boundary.<path>、
    iteration.<path>（即 id 为 vars/boundary/iteration）。path 点分，可带列表下标。
    value 为 None 时删除这个键。"""
    def apply() -> Error | None:
        if id in _RESERVED:
            root = loop.setdefault(id, {})
        elif id in loop.get("nodes", {}):
            root = loop["nodes"][id]
        else:
            return _err("UNKNOWN_NODE", f"set 的目标 {id} 不是已有节点，也不是 vars / boundary / iteration", "",
                        ("catalog", f"set 的目标写 <节点id|vars|boundary|iteration>.<路径>（现有节点：{_known(loop)}）"))
        parts = path.split(".")
        cur = root
        for p in parts[:-1]:
            if isinstance(cur, dict):
                cur = cur.setdefault(p, {})
            elif isinstance(cur, list) and p.isdigit() and int(p) < len(cur):
                cur = cur[int(p)]
            else:
                return _err("BAD_PATH", f"路径 {path} 走不通：{p} 处是标量、不是容器，或下标越界", "",
                            ("catalog", f"set {id}.{path} 的路径要一层层都是对象/列表（对象会自动建，列表不会）"))
        last = parts[-1]
        if isinstance(cur, dict):
            if value is None:
                cur.pop(last, None)  # null = 删除这个键
            else:
                cur[last] = value
        elif isinstance(cur, list) and last.isdigit() and int(last) < len(cur):
            if value is None:
                cur.pop(int(last))
            else:
                cur[int(last)] = value
        else:
            return _err("BAD_PATH", f"路径 {path} 的末尾 {last} 落在标量上或下标越界", "",
                        ("catalog", f"set {id}.{path} 的父级要是对象或已有下标的列表"))
        return None
    return _mutate(loop, apply, {"path": f"{id}.{path}", "value": value})


def set_boundary(loop: dict, **fields: Any) -> Response:
    """设边界。可用字段：write_paths forbid_paths commands network budget human_required_before on_violation。"""
    def apply() -> Error | None:
        bad = fields.keys() - _BOUNDARY_KEYS
        if bad:
            return _err("UNKNOWN_FIELD", f"boundary 没有字段 {sorted(bad)[0]}", "/boundary",
                        ("catalog", f"boundary 可用字段：{'、'.join(sorted(_BOUNDARY_KEYS))}"))
        for nid in fields.get("human_required_before", []):
            if nid not in loop.get("nodes", {}):
                return _err("UNKNOWN_NODE", f"human_required_before 里的 {nid} 不是节点（现有：{_known(loop)}）",
                            "/boundary/human_required_before",
                            ("catalog", f"boundary --human-required-before 只列已有节点（现有：{_known(loop)}）"))
        loop.setdefault("boundary", {}).update(fields)
        return None
    return _mutate(loop, apply, {"boundary": sorted(fields)})


def set_iteration(loop: dict, **fields: Any) -> Response:
    """设迭代。可用字段：max_rounds metrics accept exit pause decide select review_every prune restart reentry。"""
    def apply() -> Error | None:
        bad = fields.keys() - _ITERATION_KEYS
        if bad:
            return _err("UNKNOWN_FIELD", f"iteration 没有字段 {sorted(bad)[0]}", "/iteration",
                        ("catalog", f"iterate 可用字段：{'、'.join(sorted(_ITERATION_KEYS))}"))
        for m in fields.get("metrics", []):
            src = m.get("from", "").partition(".")[0]
            if src not in loop.get("nodes", {}):
                return _err("UNKNOWN_NODE", f"指标 {m.get('name', '?')} 读的节点 {src} 不存在（现有：{_known(loop)}）",
                            "/iteration/metrics", ("catalog", "指标写成 iterate --metric <名>=<已有节点>.<字段>"))
        loop.setdefault("iteration", {}).update(fields)
        return None
    return _mutate(loop, apply, {"iteration": sorted(fields)})


def declare_var(loop: dict, name: str, description: str | None = None,
                required: bool = False, default: Any = None) -> Response:
    """声明运行时变量，参数里用 {{vars.name}} 引用。"""
    def apply() -> Error | None:
        if not _NAME.match(name):
            return _err("BAD_NAME", f"变量名 {name!r} 不合法：小写字母开头，字母数字下划线", f"/vars/{name}",
                        ("catalog", "变量名要小写字母开头、只含小写字母数字下划线，改好后重发 var"))
        decl: dict = {}
        if description is not None:
            decl["description"] = description
        if required:
            decl["required"] = True
        if default is not None:
            decl["default"] = default
        loop.setdefault("vars", {})[name] = decl
        return None
    return _mutate(loop, apply, {"var": name})


def set_publish(loop: dict, off: bool = False, **fields: Any) -> Response:
    """设/更新顶层 publish（发布不是节点）。字段：to fast_forward_only require_human。
    off=True 删除整个 publish。"""
    def apply() -> Error | None:
        if off:
            if fields:
                return _err("BAD_ARGS", "--off 不和别的字段一起用", "/publish", ("catalog", "publish --off 单独用，不和别的字段一起写"))
            loop.pop("publish", None)
            return None
        bad = fields.keys() - _PUBLISH_KEYS
        if bad:
            return _err("UNKNOWN_FIELD", f"publish 没有字段 {sorted(bad)[0]}（可用：{'、'.join(sorted(_PUBLISH_KEYS))}）",
                        "/publish", ("catalog", "写法 publish --to <分支> [--no-ff-only] [--no-human]"))
        pub = loop.setdefault("publish", {})
        if "to" not in fields and "to" not in pub:
            return _err("MISSING_ARG", "publish 需要目标分支", "/publish/to", ("catalog", "用 publish --to <分支> 写明目标分支"))
        pub.update(fields)
        return None
    return _mutate(loop, apply, {"publish": "off" if off else sorted(fields)})


def validate(loop: dict, *, channels=CHANNELS) -> Response:
    """只验不改。ok = loop 此刻合法，errors 是每步都跑的那套全量校验的全部问题。"""
    errs, graph_ran = _validate_all(loop, channels)
    return {
        "ok": not errs,
        "result": {"valid": True} if not errs else None,
        "errors": errs,
        "next": _next(loop, errs),
        "summary": _summary(loop, errs, graph_ran),
    }

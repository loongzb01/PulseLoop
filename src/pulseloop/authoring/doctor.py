"""校验错误 → 人话 message + 以命令开头的 fix。

graph.check 的 code 是闭集（见 kernel/AGENTS.md），message 已是中文人话，这里原样保留，
只把 fix 重写成以 .agent/commands.yaml 里的命令名开头的具体命令。schema 错误
（jsonschema ValidationError）的 fix 只放命令，说明放 hint，at 用 JSON pointer。
"""
from __future__ import annotations

import json
import re
import shlex
from typing import Mapping

from jsonschema import ValidationError

from pulseloop.kernel.graph import FIXED_OUTPUT, _Graph

Error = dict[str, str]

# fix 的写法约定（与 interfaces/cli.split_command 同一套文法）：可执行命令在前，说明跟在"，；（"之后，
# 多步命令用"，再 "连接。创建层自己就按它拆好：fix 只留命令，说明并进 hint（A-06），
# 所以直接消费 Response 的调用方拿到的 fix 也能原样交给命令解析器；CLI/MCP 再拆一遍是幂等的。
_SPLIT = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.|(?P<split>，或|；|（|，(?!再 ))""")
_NAMES: set[str] = set()


def _command_names() -> set[str]:
    if not _NAMES:
        from .catalog import load_commands   # catalog → mutations → doctor：用到时才取，避免循环导入
        _NAMES.update(c["name"] for c in load_commands())
    return _NAMES


def split_fix(text: str) -> tuple[str, str]:
    """"命令，解释" → (命令, 解释)。开头不是 authoring 命令的整段算解释，fix 换成可执行查询 catalog。"""
    text = (text or "").strip()
    m = next((m for m in _SPLIT.finditer(text) if m.group("split")), None)
    cmd, rest = (text[:m.start()], text[m.start():]) if m else (text, "")
    cmd, rest = cmd.strip(), rest.lstrip("，；（").rstrip("）").strip()
    if not cmd or cmd.split()[0] not in _command_names():
        return "catalog", text
    return cmd, rest


def finish(error: Mapping) -> Error:
    """一条错误定稿：fix 只留命令，说明接到 hint 后面（与 CLI/MCP 的 purify 同样的拼法，对已拆好的输入幂等）。"""
    command, why = split_fix(error.get("fix", ""))
    hint = "；".join(x for x in (error.get("hint"), why) if x)
    out = {k: v for k, v in error.items() if k != "hint"}
    out["fix"] = command
    if hint:
        out["hint"] = hint
    return out

_ID = r"([a-z][a-z0-9_]*)"
_FIELD = r"([a-zA-Z_][a-zA-Z0-9_.]*)"


def _m(err: Mapping, pattern: str, group: int = 1) -> str | None:
    hit = re.search(pattern, err["message"])
    return hit.group(group) if hit else None


def _edge_at(loop: Mapping, at: str) -> Mapping | None:
    parts = at.strip("/").split("/")
    if len(parts) >= 2 and parts[0] == "edges" and parts[1].isdigit():
        edges = loop.get("edges", [])
        i = int(parts[1])
        if i < len(edges):
            return edges[i]
    return None


def _node_at(loop: Mapping, at: str) -> tuple[str, Mapping]:
    parts = at.strip("/").split("/")
    if len(parts) >= 2 and parts[0] == "nodes":
        return parts[1], loop.get("nodes", {}).get(parts[1], {})
    return "", {}


def _unknown_node(loop: Mapping, err: Mapping) -> tuple[str, str]:
    return "catalog", "请按错误位置选择已有节点，或先按目录添加所需节点。"


def _self_loop(loop: Mapping, err: Mapping) -> str:
    a = _m(err, rf"{_ID} 连到了自己")
    return f"remove {a} {a}，删掉自环边；要失败后重跑用 retry {a} --from {a} --max 2"


def _duplicate_edge(loop: Mapping, err: Mapping) -> str | tuple[str, str]:
    edge = _edge_at(loop, err["at"])
    if edge is None:
        return "catalog", "请检查重复的边，并保留一条。"
    return f"remove {edge['from']} {edge['to']}", "删除重复边，保留第一条。"


def _orphan_else(loop: Mapping, err: Mapping) -> tuple[str, str]:
    return "catalog", "请为 else 边选择同源的字段条件，或删除这条 else 边。"


def _multiple_on_failure(loop: Mapping, err: Mapping) -> str | tuple[str, str]:
    e = _edge_at(loop, err["at"])
    if e is not None:
        return f"remove {e['from']} {e['to']}，只留一条 on_failure 边；失败后要做多件事先接一个节点再 fanout"
    a = _m(err, rf"{_ID} 有不止一条失败边")
    return "catalog", f"请检查 {a} 的失败边，只保留一条。"


def _retry_command(loop: Mapping, node_id: str, retry: Mapping) -> str:
    target = retry.get("from", node_id)
    cmd = f"retry {node_id} --from {target} --max {retry.get('max', 1)}"
    if retry.get("mode") == "continue" and loop["nodes"].get(target, {}).get("kind") == "agent":
        cmd += " --mode continue"
    return cmd


def _retry_when_fix(loop: Mapping, at: str) -> str:
    """retry.when 的字段/取值不合法：给完整 retry 命令，保留原 from/max 与合法的 continue。"""
    n, node = _node_at(loop, at)
    cmd = _retry_command(loop, n, node.get("retry", {}))
    when = {"check": "status=warn", "judge": "verdict=block", "gate": "verdict=fail"}.get(node.get("kind", ""))
    if when is not None:
        field = when.split("=")[0]
        return f"{cmd} --when {when}，{n} 是 {node.get('kind')}，额外失败条件用 {field}"
    return f"{cmd}，--when 改用 {n} 输出里已声明的字段（不带 --when 即删掉额外条件）"


def _bad_field(loop: Mapping, err: Mapping) -> str | tuple[str, str]:
    msg, at = err["message"], err["at"]
    if "/retry/when" in at:
        return _retry_when_fix(loop, at)
    hit = re.search(rf"{_ID} 是 (check|judge|gate)，条件只能用 (\w+)", msg)
    if hit:
        return "catalog", f"{hit.group(2)} 的条件字段固定是 {hit.group(3)}，请选定取值和目标节点。"
    hit = re.search(rf"指标 {_ID} 读的 {_ID}\.{_FIELD} 没有声明", msg)
    if hit:
        src, field = hit.group(2), hit.group(3)
        fixed = FIXED_OUTPUT.get(loop.get("nodes", {}).get(src, {}).get("kind", ""))
        if fixed:
            props = fixed["properties"]
            fields = "、".join(props)
            i = at.strip("/").split("/")[-2] if at.strip("/").split("/")[-1] == "from" else "0"
            return (f"set iteration.metrics.{i}.from {src}.{next(iter(props))}，{src} 输出固定（{fields}），"
                    f"没有 output_schema 可声明，换个已声明字段")
        return "catalog", f"请在 {src} 的 output_schema 声明字段 {field}，或选择已声明的指标字段。"
    hit = re.search(rf"{_ID} 的输出里没有声明字段 {_FIELD}", msg)
    if hit:
        src, field = hit.group(1), hit.group(2)
        kind = loop.get("nodes", {}).get(src, {}).get("kind", "")
        fixed = FIXED_OUTPUT.get(kind)
        if fixed:
            props = fixed["properties"]
            fields = "、".join(props)
            if at.startswith("/edges/"):
                return "catalog", f"{src} 输出固定（{fields}），没有 output_schema 可声明。请选择字段、取值和目标节点。"
            return "catalog", f"{src} 的输出固定（{fields}），没有 output_schema 可声明。请改用已声明的模板字段。"
        return "catalog", f"请在 {src} 的 output_schema 声明字段 {field}，或选择已声明的字段。"
    return "catalog", err["fix"]


def _bad_value(loop: Mapping, err: Mapping) -> str | tuple[str, str]:
    if "/retry/when" in err["at"]:
        return _retry_when_fix(loop, err["at"])
    hit = re.search(rf"{_ID}\.(\w+) 只能是 ([/a-z]+)，不能是", err["message"])
    if hit:
        return "catalog", f"{hit.group(2)} 只取 {hit.group(3)}，请选择适用取值。"
    return "catalog", err["fix"]


def _bad_condition(loop: Mapping, err: Mapping) -> str:
    """retry.when 不是字段条件：按错误位置给一条完整可执行的 retry 命令（保留原 from/max），不建议 branch。
    check/judge/gate 用它们的判决字段；program/model 取 output_schema 里第一个布尔字段 =false；
    都没有就去掉 --when（retry 命令不带 --when 即删除额外失败条件）。"""
    n, node = _node_at(loop, err["at"])
    r = node.get("retry", {})
    when = {"check": "status=warn", "judge": "verdict=block", "gate": "verdict=fail"}.get(node.get("kind", ""))
    if when is None:
        props = (((node.get("params") or {}).get("output_schema") or {}).get("properties") or {})
        field = next((k for k, v in props.items() if isinstance(v, Mapping) and v.get("type") == "boolean"), None)
        when = f"{field}=false" if field else None
    cmd = _retry_command(loop, n, r)
    return f"{cmd} --when {when}" if when else f"{cmd}，去掉不合法的 when；要额外失败条件写 --when 字段=值"


def _cycle(loop: Mapping, err: Mapping) -> str | tuple[str, str]:
    e = _edge_at(loop, err["at"])
    if e is not None:
        return f"remove {e['from']} {e['to']}，删掉环上这条边；要回上游重跑用 retry <节点> --from <祖先> --max 2"
    return "catalog", "请选择要删除的环内边。需要回上游重跑时配置 retry。"


def _unreachable(loop: Mapping, err: Mapping) -> tuple[str, str]:
    return "catalog", "请为不可达节点选择可达的上游，或确认后删除该节点。"


def _isolated(loop: Mapping, err: Mapping) -> tuple[str, str]:
    return "catalog", "请为孤立节点选择上游或下游，或确认后删除该节点。"


def _retry_not_ancestor(loop: Mapping, err: Mapping) -> tuple[str, str]:
    return "catalog", "请将 retry.from 改为该节点本身或它的上游节点。"


def _bad_session(loop: Mapping, err: Mapping) -> str:
    hit = re.search(rf"{_ID} 只能续接上游的 agent 节点，{_ID} 不是", err["message"])
    if hit:
        return (f"set {hit.group(1)}.params.session_from null，删掉续接设置；"
                f"要 {hit.group(2)} 成为 {hit.group(1)} 的上游，先拆掉它们之间的现有边再重连")
    return err["fix"]


def _write_paths(loop: Mapping, err: Mapping) -> str:
    _, node = _node_at(loop, err["at"])
    index = err["at"].rsplit("/", 1)[-1]
    requested = node.get("params", {}).get("write_paths", [])
    if not index.isdecimal() or int(index) >= len(requested):
        return "catalog"
    paths = [*loop.get("boundary", {}).get("write_paths", []), requested[int(index)]]
    # Option-looking tokens and a sole JSON-looking token need the parser's list form.
    if any(path.startswith("-") for path in paths) or (len(paths) == 1 and paths[0].lstrip().startswith("[")):
        return "boundary --write-paths " + shlex.quote(json.dumps(paths, ensure_ascii=False))
    return "boundary --write-paths " + shlex.join(paths)


def _network(loop: Mapping, err: Mapping) -> str:
    n = _m(err, rf"{_ID} 声明要联网")
    return f"boundary --network true，或 set {n}.params.network false，去掉联网声明"


def _undeclared_var(loop: Mapping, err: Mapping) -> str:
    name = _m(err, rf"未声明的变量 {_ID}")
    return f"var {name}，声明这个变量（run 时必须给值就加 --required）"


def _bad_input(loop: Mapping, err: Mapping) -> str | tuple[str, str]:
    msg = err["message"]
    if "不存在" in msg:
        src = _m(err, rf"节点 {_ID} 不存在")
        return "catalog", f"请先选择 {src} 的节点种类并添加，或改用已有节点。"
    hit = re.search(rf"{_ID} 读不到 {_ID}", msg)
    if hit:
        dst, src = hit.groups()
        if dst == src or src in _Graph(loop).reach(dst):
            return "explain", f"{dst} 对 {src} 的数据流引用与现有边方向冲突，请删掉反向路径上的边或改引用"
        return f"then {src} {dst}，让 {dst} 读得到 {src} 的输出"
    return err["fix"]


def _bad_template(loop: Mapping, err: Mapping) -> tuple[str, str]:
    return "catalog", "模板可使用 {{vars.X}}、{{inputs.节点.字段}}、{{workspace}} 或 {{run_dir}}。"



def _not_judge(loop: Mapping, err: Mapping) -> tuple[str, str]:
    return "catalog", "请为判定规则选择一个 judge 节点。"


def _unknown_metric(loop: Mapping, err: Mapping) -> tuple[str, str]:
    return "catalog", "请先选择节点的数值输出字段并定义缺失的指标。"


def _bad_precondition(loop: Mapping, err: Mapping) -> tuple[str, str]:
    return "catalog", "请选择一个 check 节点作为 reentry.precondition。"


def _missing_gate(loop: Mapping, err: Mapping) -> str | tuple[str, str]:
    if err["at"] == "/publish":
        # publish.require_human：每条成功路径要过 human gate。fix 必须处理 message 点名的
        # 每个 bare 终点（孤立/不可达的隐式成功叶也在内），否则照做一遍错误不消失。
        nodes = loop.get("nodes", {})
        hit = re.search(r"但到 (.+?) 的成功路径", err["message"])
        bare = [b for b in (hit.group(1).split("、") if hit else []) if b in nodes]
        if not bare:  # message 没点名（如手工构造的错误）时退回旧的末端推断
            outs = {e["from"] for e in loop.get("edges", [])}
            pool = [n for n in nodes if n not in outs] or list(nodes)
            last = next((n for n in reversed(pool) if nodes[n].get("ends") == "success"),
                        pool[-1] if pool else None)
            bare = [last] if last else []
        if not bare:
            return "catalog", "请先选择并添加发布前需要的节点。"
        gate = "approve" if "approve" not in nodes else "approve_publish"
        suffix = 2
        while gate in nodes:
            gate = f"approve_publish_{suffix}"
            suffix += 1
        # human gate 必须在成功终点之前：把 ends=success 从末端节点挪到 gate 上，否则末端一成功本轮就结束，gate 轮不到。
        steps = [f"add gate {gate} --mode human"]
        for t in bare:
            steps.append(f"then {t} {gate}")
            if nodes[t].get("ends") == "success":
                steps.append(f"set {t}.ends null")
        steps.append(f"set {gate}.ends success")
        return "，再 ".join(steps) + "（publish 要求成功路径经过 human gate，所以由它收尾）"
    target = _m(err, rf"有一条到 {_ID} 的路径")
    incoming = [e for e in loop.get("edges", []) if e["to"] == target]
    if target not in loop.get("nodes", {}) or len(incoming) > 1 or any("when" in e for e in incoming):
        return "catalog", "请在目标前插入人工门禁，并保留原入边条件和汇合方式。"
    gate = f"approve_{target}"
    if gate in loop["nodes"] or len(gate) > 64:
        return "catalog", "请为目标前的人工门禁选择一个未使用的节点 ID。"
    steps = [f"add gate {gate} --mode human"]
    if incoming:
        source = incoming[0]["from"]
        # Build the replacement path before removing the edge so retries keep their ancestor.
        steps.extend([f"then {source} {gate}", f"then {gate} {target}", f"remove {source} {target}"])
    else:
        steps.append(f"then {gate} {target}")
    return "，再 ".join(steps)


_FIX = {
    "EMPTY": lambda loop, err: "catalog",
    # Keep kernel guidance while offering a query that works on invalid definitions.
    "FAILED_ANCESTOR_REF": lambda loop, err: ("catalog", err["fix"].partition("，")[2]),
    "SKIPPED_ANCESTOR_REF": lambda loop, err: ("catalog", err["fix"].partition("，")[2]),
    "MIXED_EDGES": lambda loop, err: err["fix"],
    "OUTPUT_NOT_OBJECT": lambda loop, err: err["fix"],
    "BAD_RULE": lambda loop, err: err["fix"],  # H-line parser already supplies an executable set command.
    "DUPLICATE_METRIC": lambda loop, err: err["fix"],  # K 线 B-08：graph 已给出可执行的改名 set。
    "UNKNOWN_NODE": _unknown_node,
    "SELF_LOOP": _self_loop,
    "DUPLICATE_EDGE": _duplicate_edge,
    "ORPHAN_ELSE": _orphan_else,
    "MULTIPLE_ON_FAILURE": _multiple_on_failure,
    "BAD_FIELD": _bad_field,
    "BAD_VALUE": _bad_value,
    "BAD_CONDITION": _bad_condition,
    "CYCLE": _cycle,
    "UNREACHABLE": _unreachable,
    "ISOLATED": _isolated,
    "RETRY_NOT_ANCESTOR": _retry_not_ancestor,
    "BAD_SESSION": _bad_session,
    "CONTINUE_NOT_AGENT": lambda loop, err: err["fix"],   # graph 已给出可执行的 set（去掉 mode 回到 redo）
    "WRITE_PATHS_OUTSIDE": _write_paths,
    "NETWORK_CONFLICT": _network,
    "UNDECLARED_VAR": _undeclared_var,
    "BAD_INPUT": _bad_input,
    "BAD_TEMPLATE": _bad_template,
    "NOT_JUDGE": _not_judge,
    "UNKNOWN_METRIC": _unknown_metric,
    "BAD_PRECONDITION": _bad_precondition,
    "MISSING_GATE": _missing_gate,
}


def translate(loop: Mapping, err: Mapping) -> Error:
    """graph 的一条错误 → 人话。message 沿用 graph 的中文，fix 重写成命令。"""
    handler = _FIX.get(err["code"])
    fix = handler(loop, err) if handler else err["fix"]
    command, hint = fix if isinstance(fix, tuple) else (fix, "")
    return finish({
        "code": err["code"],
        "message": err["message"],
        "at": err["at"],
        "fix": command,
        **({"hint": hint} if hint else {}),
    })


def _schema_fix(e: ValidationError) -> str:
    """能从契约确定的值给 set；语义缺失时先查目录，不编造任务、路径或检查器。"""
    parts = list(e.absolute_path)
    if parts[:1] == ["nodes"]:
        parts = parts[1:]
    elif not parts or parts[0] not in ("boundary", "iteration", "vars"):
        # 顶层字段（schema、name、publish 等）没有能改它的 set；explain 要先过 schema，照做只得到另一个错。
        # 给任何状态下都能执行的查询，具体改法写进 hint（schema_error）。
        return "catalog"
    if e.validator == "const":
        value = e.validator_value
    elif "default" in e.schema:
        value = e.schema["default"]
    elif e.validator in ("minimum", "maximum"):
        value = e.validator_value
    elif e.validator == "additionalProperties" and isinstance(e.instance, dict):
        extras = sorted(e.instance.keys() - e.schema.get("properties", {}).keys())
        if not extras or e.schema.get("patternProperties"):
            return "catalog"
        parts.append(extras[0])
        value = None
    else:
        return "catalog"
    # set 的点分语法不能表达含点的对象键，不能把它误当成另一条路径。
    if len(parts) < 2 or any("." in str(p) for p in parts):
        return "catalog"
    path = ".".join(map(str, parts))
    return f"set {shlex.quote(path)} {shlex.quote(json.dumps(value, ensure_ascii=False))}"


def schema_error(e: ValidationError) -> Error:
    """一条 jsonschema 错误 → 同样形状，at 用 JSON pointer。"""
    at = "/" + "/".join(str(p) for p in e.absolute_path)
    v = str(e.validator)
    if v == "required":
        hit = re.search(r"'([^']+)' is a required property", e.message)
        msg = f"缺少必填字段 {hit.group(1) if hit else ''}"
    elif v == "additionalProperties":
        hit = re.search(r"\(([^()]+) (?:was|were) unexpected\)", e.message)
        msg = f"多了不认识的字段：{hit.group(1) if hit else e.message}"
    elif v == "pattern":
        msg = f"{e.instance!r} 不符合格式要求"
    elif v == "enum":
        msg = f"只能是 {'、'.join(map(str, e.validator_value))} 之一，不能是 {e.instance!r}"
    elif v == "const":
        msg = f"必须正好是 {e.validator_value!r}"
    elif v == "type":
        msg = f"类型不对，应该是 {e.validator_value}"
    elif v == "oneOf":
        msg = "必须恰好满足一种形态，现在不满足或满足了多种"
    elif v == "minProperties":
        msg = f"至少要有 {e.validator_value} 个条目"
    elif v in ("minItems", "minimum", "minLength"):
        msg = f"不能小于 {e.validator_value}"
    elif v in ("maxItems", "maximum", "maxLength"):
        msg = f"不能大于 {e.validator_value}"
    else:
        msg = e.message
    fix = _schema_fix(e)
    parts = list(e.absolute_path)
    if not parts or parts[0] not in ("nodes", "boundary", "iteration", "vars"):
        value = f"，改成 {json.dumps(e.validator_value, ensure_ascii=False)}" if v == "const" else ""
        hint = f"顶层字段没有对应的修改命令：直接编辑 loop 文件修正 {at or '/'}{value}；{e.message}"
    elif fix == "catalog":
        hint = f"查看目录后按约束修正 {at} 并重发原命令：{e.message}"
    else:
        hint = f"按契约修正 {at}；{e.message}"
    return {"code": "SCHEMA_" + v.upper(), "message": msg, "at": at, "fix": fix, "hint": hint}


def schema_errors(errors: list[ValidationError]) -> list[Error]:
    return [schema_error(e) for e in errors]

"""设计源码 → 确定的 loop 骨架；无 IO、模型调用或命令执行。

holes.path 相对节点，使用点分路径；只允许填这些位置，结构由编译器决定。
agent/judge 的执行者（backend 或 provider、model）不是洞：with 没写就按 catalog 清单取默认并记进 assumed。
with.effort（推理强度）可选：写了就编译进 params.effort，配 backend，或 model 步骤里 catalog 标了 efforts 的 provider；不支持报 EFFORT_UNSUPPORTED；没写不传、不补默认。
with.web_search（联网搜索，只给 model 步骤、只配 catalog 标了 web_search 的 provider）：编译进 params.web_search，否则 WEB_SEARCH_UNSUPPORTED。
with.pool（本机执行者池，只给 agent/judge，与 backend/provider/model/effort 互斥）：池定义由调用方放在
catalog["executors"]={path, pools?, error?} 传进来（authoring 不读文件），编译时逐个成员对着 catalog 核对后展开，
冻结成 params.executors（另记 params.pool）；池不存在 UNKNOWN_POOL，配置坏 EXECUTORS_CONFIG。同样输入结果相同。
verify 共用同一编译规则，核对控制流、执行者与 with 固定选择，忽略自由填写参数。
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from itertools import combinations
import json
import re
from typing import Mapping

from ..kernel import graph, types
from . import mutations as M, programs
from .catalog import (BACKEND_EFFORTS, BACKEND_MODELS, CONFIGURED_BACKENDS, DEFAULT_BACKEND,
                      EFFORT_LEVELS, MODEL_EFFORTS, NETWORK_BACKENDS, channel_names, efforts_for)


@dataclass
class CompileResult:
    loop: dict | None = None
    holes: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    # 编译器替设计补的执行者默认值 {node, path, value, at}；at 指向设计稿 with 的位置，供确认表说明。
    assumed: list[dict] = field(default_factory=list)


def _error(code, message, at, fix):
    return {"code": code, "message": message, "at": at, "fix": fix}


def _unwrap(value):
    if isinstance(value, dict):
        if set(value) == {"value", "assumed"} and value["assumed"] is True:
            return _unwrap(value["value"])
        return {k: _unwrap(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_unwrap(v) for v in value]
    return value


def _source(spec):
    raw = _unwrap(spec)
    # 单独返回用户可行动的 gate 错误，schema 仍独立拒绝它。
    if isinstance(raw, dict) and isinstance(raw.get("steps"), list):
        gates = [_error("KIND_NO_FAIL", "gate 不允许 on_fail", graph.ptr("steps", i, "on_fail"),
                        "删除 gate 的 on_fail；驳回默认使整轮失败")
                 for i, s in enumerate(raw["steps"]) if isinstance(s, dict)
                 and s.get("kind") == "gate" and "on_fail" in s]
        if gates:
            return raw, gates
    stop = raw.get("stop") if isinstance(raw, dict) else None
    if isinstance(stop, dict) and "progress" in stop and types.validate(
            "design#/$defs/stop", {"rounds": 1, "progress": stop["progress"]}):
        return raw, [_error("PROGRESS_NOT_RULE", "stop.progress 必须是合法 builtin 规则，不能写自然语言",
                            "/stop/progress", "填写 design.schema.json 允许的 builtin 规则或删除 progress")]
    errors = types.validate("design", spec)
    if errors:
        # 去掉 anyOf 标注层后提供具体字段位置；非法标注本身仍由原 schema 拒绝。
        details = types.validate("design#/$defs/design", raw) or errors
        def concrete(error):
            # raw 已移除 assumed 包装；只展开标注 anyOf 的值分支，保留具体缺项位置。
            choices = error.schema.get("anyOf", []) if isinstance(error.schema, dict) else []
            if (error.validator == "anyOf" and len(choices) == 2
                    and choices[1].get("required") == ["value", "assumed"]):
                return [leaf for child in error.context if child.schema_path[0] == 0 for leaf in concrete(child)]
            return [error]
        missing_kind = {i for i, step in enumerate(raw.get("steps", []) if isinstance(raw, dict) and isinstance(raw.get("steps"), list) else [])
                        if isinstance(step, dict) and "kind" not in step}
        translated = []
        for error in details:
            for e in concrete(error):
                path = list(e.absolute_path)
                if len(path) >= 2 and path[0] == "steps" and path[1] in missing_kind:
                    # A kind-dependent required/not branch is not actionable until kind is known.
                    if not (len(path) == 2 and e.validator == "required"
                            and e.message == "'kind' is a required property"):
                        continue
                translated.append(_schema_error(e, raw))
        return raw, translated
    return raw, []


# 缺字段/类型不对时给可照抄的写法；{id} 换成所在步骤的 id。
_FIELD = {
    "schema": '"schema": "pulseloop.design/1"',
    "goal": '"goal": "一句话目标"',
    "verify": '"verify": "python3 -m unittest"（还要有一个 kind=check 的步骤去跑它）',
    "steps": '"steps": [{"id": "write", "kind": "agent", "does": "具体任务", '
             '"on_fail": {"means": "失败含义", "back_to": "write", "max": 2, "exhausted": "failure"}}]',
    "stop": '"stop": {"rounds": 1}',
    "boundary": '"boundary": {"write": ["README.md"], "network": false, "human_before": []}',
    "approve_before_publish": '"approve_before_publish": true',
    "publish": '"publish": {"to": "main"}',
    "id": '"id": "write"',
    "kind": '"kind": "agent"（agent/model/program/check/judge/gate/notify）',
    "does": '"does": "这一步具体做什么"',
    "on_fail": '"on_fail": {"means": "失败含义", "back_to": "{id}", "max": 2, "exhausted": "failure"}',
    "means": '"means": "失败含义"',
    "back_to": '"back_to": "{id}"（本步或祖先步骤 id）',
    "max": '"max": 2',
    "exhausted": '"exhausted": "failure"（重试用完问人写 "ask"）',
    "program": '"program": {"node_file": "<catalog.installed.programs 里的路径>"}',
    "node_file": '"node_file": "<catalog.installed.programs 里的路径>"',
    "rounds": '"rounds": 1',
    "write": '"write": ["README.md"]（空数组表示禁写；写在步骤上时只给 agent，且须在 boundary.write 之内）',
    "network": '"network": false',
    "on_violation": '"on_violation": "ask"（ask 暂停等人；revert 只回滚越界文件继续）',
    "human_before": '"human_before": []（步骤 id 或 publish）',
    "after": '"after": [{"step": "上一步 id"}]',
    "with": '"with": {"backend": "claude", "model": "' + BACKEND_MODELS["claude"]["default_model"] + '"}',
    "timeout": '"timeout": "2h"（数字加 h/m/s，如 2h、15m、90s、1h30m）',
    "idle": '"idle": "15m"（多久没有输出算卡死，不超过 timeout）',
}
_EXECUTOR_KEYS = {"backend", "provider", "model", "who", "executor", "by", "llm", "effort", "reasoning_effort"}
_TASK_KEYS = {"task", "prompt", "args", "command", "message", "argv"}
_RENAME = {"max_rounds": "rounds", "write_paths": "write", "retry_max": "max", "on_exhausted": "exhausted",
           "timeout_seconds": "timeout", "idle_timeout_seconds": "idle"}
_SCHEMA_HINT = "完整写法用 design_schema 工具看（design.schema.json 全文与最小示例）"


def _with_snippet(extra):
    """把放错位置的执行者字段改写成 with；值能认出来就沿用。"""
    picked = {}
    for value in extra.values():
        for v in (value.values() if isinstance(value, dict) else [value]):
            if isinstance(v, str) and v in BACKEND_MODELS:
                picked.setdefault("backend", v)
            elif isinstance(v, str) and any(v in b["models"] for b in BACKEND_MODELS.values()):
                picked.setdefault("model", v)
            elif isinstance(v, str) and v in EFFORT_LEVELS:
                picked.setdefault("effort", v)
    backend = picked.get("backend") or next(
        (b for b, e in BACKEND_MODELS.items() if picked.get("model") in e["models"]), "claude")
    model = picked.get("model") or BACKEND_MODELS[backend]["default_model"]
    effort = {"effort": picked["effort"]} if "effort" in picked else {}
    return json.dumps({"with": {"backend": backend, "model": model, **effort}}, ensure_ascii=False)[1:-1]


def _schema_error(e, raw):
    """jsonschema 错误 → 设计稿坐标上的说法与可照抄的字段写法。"""
    at = graph.ptr(*e.absolute_path)
    path = list(e.absolute_path)
    step_id = "<本步 id>"
    step = None
    if len(path) >= 2 and path[0] == "steps" and isinstance(raw.get("steps"), list) and isinstance(path[1], int):
        step = raw["steps"][path[1]] if path[1] < len(raw["steps"]) else None
        if isinstance(step, dict) and isinstance(step.get("id"), str):
            step_id = step["id"]
    def snippet(key):
        return _FIELD[key].replace("{id}", step_id) if key in _FIELD else None
    message, fix = e.message, ""
    if (e.validator == "not" and path[-1:] == ["with"] and isinstance(step, dict)
            and step.get("kind") == "model" and isinstance(e.instance, dict)
            and {"backend", "provider"} <= e.instance.keys()):
        return _error("EXECUTOR_CONFLICT", "model 的 backend 与 provider 互斥", at, "")
    if e.validator == "required":
        key = re.match(r"'(.+)' is a required property", e.message)
        key = key.group(1) if key else ""
        if snippet(key):
            fix = "补上 " + snippet(key)
    elif e.validator == "additionalProperties" and isinstance(e.instance, dict):
        allowed = list((e.schema.get("properties") or {}))
        extra = {k: v for k, v in e.instance.items() if k not in allowed}
        executor = {k: v for k, v in extra.items() if k in _EXECUTOR_KEYS}
        task = [k for k in extra if k in _TASK_KEYS]
        where = f"步骤 {step_id}" if len(path) == 2 and path[0] == "steps" else (path[-1] if path else "设计稿")
        if executor and "with" in allowed:
            message = f"{where} 不收 {'、'.join(executor)}：谁来做（backend/provider/model/effort）写进 with"
            fix = f"删掉 {'、'.join(executor)}，改写 " + _with_snippet(executor)
        parts = []
        if task and "does" in allowed:
            parts.append(f"{'、'.join(task)} 的内容写进 does（{snippet('does')}），具体参数编译后按 holes 填")
        renamed = [f"{k} 改名 {_RENAME[k]}" for k in extra if k in _RENAME and _RENAME[k] in allowed]
        parts += renamed
        rest = [k for k in extra if k not in executor and k not in task and k not in _RENAME]
        if rest:
            parts.append(f"删掉 {'、'.join(rest)}；{where} 只收 {'/'.join(allowed)}")
        if parts:
            fix = "；".join(([fix] if fix else []) + parts)
        if not executor:
            message = f"{where} 不收 {'、'.join(extra)}" if extra else message
    elif e.validator == "not" and isinstance(e.instance, dict) and "pool" in e.instance:
        if isinstance(step, dict) and step.get("kind") == "model":
            return _model_pool_error(at + "/pool")
        clash = sorted(set(e.instance) & {"backend", "provider", "model", "effort"})
        message = f"步骤 {step_id} 的 with.pool 与 {'、'.join(clash)} 互斥"
        fix = f"池成员里已经定了 backend、model 和强度：删掉 {'、'.join(clash)}，或删掉 pool 改写 backend 与 model"
    elif e.validator == "type" and path and isinstance(path[-1], str) and snippet(path[-1]):
        fix = "改成 " + snippet(path[-1])
    elif e.validator == "enum" and path == ["boundary", "on_violation"]:
        # judge（交模型裁决）运行层还没实现，loop.schema 也只认 ask/revert（2026-11-01）；这里点名说清为什么不行
        if e.instance == "judge":
            message = "boundary.on_violation 不能写 judge：交模型裁决运行层还没实现，设计稿只开放 ask/revert"
        fix = "改成 " + snippet("on_violation")
    elif e.validator in ("enum", "const"):
        allowed = e.validator_value if e.validator == "enum" else [e.validator_value]
        fix = "只能取 " + " / ".join(json.dumps(v, ensure_ascii=False) for v in allowed)
    elif e.validator in ("minimum", "exclusiveMinimum", "minItems", "minLength"):
        fix = f"改成满足 {e.validator}={e.validator_value} 的值"
    return _error("DESIGN_SCHEMA", message, at, fix or _SCHEMA_HINT)


_DURATION = re.compile(r"(?=[0-9])(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+)s)?")
# 步骤级时限只给会跑的种类；idle 只对有子进程输出可看的种类有意义（model/notify 是 API 或通道调用）。
TIMEOUT_KINDS = ("agent", "model", "program", "check", "judge", "notify")
IDLE_KINDS = ("agent", "program", "check", "judge")


def seconds(text) -> int | None:
    """人话时长 → 秒："2h" 7200、"15m" 900、"90s" 90、"1h30m" 5400；不合写法返回 None（schema 先拦）。"""
    m = _DURATION.fullmatch(text) if isinstance(text, str) else None
    if m is None:
        return None
    h, mi, se = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + se


def _limits(step, node, errors, at):
    """step.timeout/idle → timeout_seconds/idle_timeout_seconds；种类不收、为 0、idle 超过 timeout 都报错。"""
    kind, values = step["kind"], {}
    for key, field_, kinds in (("timeout", "timeout_seconds", TIMEOUT_KINDS), ("idle", "idle_timeout_seconds", IDLE_KINDS)):
        if key not in step:
            continue
        if kind not in kinds:
            errors.append(_error("STEP_LIMIT_KIND", f"{kind} 步骤不收 {key}" + (
                "：人工关卡等人回答，没有时限" if kind == "gate" else "：它不是看输出的子进程，用 timeout 管时长"),
                at + "/" + key, f"删掉 {step['id']} 的 {key}" + ("" if kind == "gate" or key == "timeout" else "，需要时改写 timeout")))
            continue
        value = seconds(step[key])
        if not value:
            errors.append(_error("STEP_LIMIT_ZERO", f"{step['id']} 的 {key}={step[key]!r} 不是大于 0 的时长；没有“无限”",
                                 at + "/" + key, "改成大于 0 的时长，如 " + _FIELD[key]))
            continue
        values[key] = value
        node[field_] = value
    if "timeout" in values and "idle" in values and values["idle"] > values["timeout"]:
        errors.append(_error("IDLE_OVER_TIMEOUT", f"{step['id']} 的 idle={step['idle']} 比 timeout={step['timeout']} 还长，永远等不到",
                             at + "/idle", "把 idle 改得不超过 timeout，或删掉 idle 用默认"))
    elif "idle" in values and "timeout" not in values and kind != "program" and node["params"].get("provider") != "script":
        # 只写 idle：与该种类实际生效的默认总时限比（programs.effective_timeout）。node_file 程序（program、script 检查器）
        # 的总时限还取决于程序定义，编译时不知道，由创建期 validate（programs.limit_errors）读程序文件再比。
        total = programs.effective_timeout(node)
        if total is not None and values["idle"] > total:
            errors.append(_error("IDLE_OVER_TIMEOUT",
                                 f"{step['id']} 的 idle={step['idle']} 比生效的总时限 {programs.human_seconds(total)}"
                                 f"（{kind} 的默认值）还长，永远等不到",
                                 at + "/idle", f"把 idle 改得不超过 {programs.human_seconds(total)}，或写上更长的 timeout"))


def _step_write(step, params, errors, at, boundary_write):
    """step.write 只给 agent，编译成 params.write_paths；每项须在 boundary.write 之内。"""
    if "write" not in step:
        return
    if step["kind"] != "agent":
        errors.append(_error("STEP_WRITE_KIND", f"{step['kind']} 步骤不收 write：只有 agent 按步骤限写路径",
                             at + "/write", f"删掉 {step['id']} 的 write；全局限写写在 boundary.write"))
        return
    outside = [(j, p) for j, p in enumerate(step["write"]) if not graph._under(p, boundary_write)]
    for j, p in outside:
        errors.append(_error("STEP_WRITE_OUTSIDE",
                             f"步骤 {step['id']} 的 write 有 {p}，不在 boundary.write {_json(boundary_write)} 之内",
                             at + f"/write/{j}", f"把 {p} 加进 boundary.write，或从 {step['id']} 的 write 里删掉它"))
    if not outside:
        params["write_paths"] = list(step["write"])


VERIFYING = ("check", "judge", "program")


def verify_steps(source) -> list[str]:
    """设计稿里真正执行验证的步骤：check/judge 判结果，program 按退出码与输出判；agent/model/gate/notify 不算。"""
    steps = source.get("steps") if isinstance(source, dict) else None
    return [s["id"] for s in steps or [] if isinstance(s, dict) and s.get("kind") in VERIFYING]


def _success(kind):
    if kind == "check":
        return {"field": "status", "in": ["pass", "warn"]}
    if kind in ("judge", "gate"):
        return {"field": "verdict", "equals": "pass"}
    return None


def _fail_when(step):
    """on_fail.when：只有 max>0 才落成 retry.when，耗尽后节点终结失败但仍有输出。"""
    failure = step.get("on_fail", {})
    return failure.get("when") if failure.get("max", 0) else None


def _success_values(kind, fail_when):
    """固定种类的成功取值，扣掉 on_fail.when 在同一字段上判为失败的取值；非固定种类返回 None。"""
    success = _success(kind)
    if success is None:
        return None
    values = success.get("in", [success.get("equals")])
    if fail_when is not None and fail_when.get("field") == success["field"]:
        values = [v for v in values if _value_key(v) not in _values(fail_when)]
    return values


def _cond(field_, values):
    return {"field": field_, "equals": values[0]} if len(values) == 1 else {"field": field_, "in": list(values)}


def _edge(source, target, when=None):
    return {"from": source, "to": target, **({"when": deepcopy(when)} if when is not None else {})}


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _value_key(value):
    # loop 条件值是标量；与内核一致：bool 与数字不同，1 == 1.0。
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float)):
        return ("number", value)
    return ("string", value)


def _values(condition):
    return {_value_key(v) for v in condition.get("in", [condition.get("equals")])}


def _constraints(edge, nodes):
    """边的必要激活条件。按源节点身份合并，不能把不同节点的同名字段当互斥。"""
    src, when = edge["from"], edge.get("when")
    if when is None:
        return {(src, "outcome"): {"success"}}
    if when.get("on_failure"):
        return {(src, "outcome"): {"failure"}}
    if "else" in when:
        return {}  # else 在成功与业务失败上都可能走，不作为互斥证据
    constraints = {(src, "field", when["field"]): _values(when)}
    node = nodes[src]
    failed = {"check": {"field": "status", "equals": "fail"},
              "judge": {"field": "verdict", "equals": "block"},
              "gate": {"field": "verdict", "equals": "fail"}}.get(node["kind"])
    failure_conditions = [c for c in (failed, node.get("retry", {}).get("when")) if c]
    known_success = not failure_conditions
    for failure in failure_conditions:
        if failure["field"] == when["field"]:
            if _values(when) <= _values(failure):
                constraints[(src, "outcome")] = {"failure"}
                return constraints
            if not _values(when) & _values(failure):
                known_success = True
            else:
                known_success = False
                break
        else:
            known_success = False
    if known_success:
        constraints[(src, "outcome")] = {"success"}
    return constraints


def _merge(a, b):
    out = dict(a)
    for key, values in b.items():
        out[key] = out.get(key, values) & values
        if not out[key]:
            return None
    return out


# 条件路径枚举上限：链式互斥分支每多一节路径数翻倍，超过即拒绝而不是挂死。
_PATH_LIMIT = 256


def _compact(paths):
    """析取范式化简，不改变任何互斥判定：总是去重；超过上限时再把只差一个键的路径合并取值并集、
    少一个键（该键不受限）的路径吸收多这个键的路径，汇合回来的互斥分支因此不重复计数。"""
    frozen = {}
    for p in paths:
        frozen.setdefault(frozenset((k, frozenset(v)) for k, v in p.items()), p)
    if len(frozen) <= _PATH_LIMIT:
        return list(frozen.values())
    while True:
        size = len(frozen)
        keys, counts = {}, {}
        for fp in frozen:
            for k, v in fp:
                keys.setdefault(k, set()).add(v)
                counts[k] = counts.get(k, 0) + 1
        # 只有取值不止一种（可合并）或有路径不限该键（可吸收）的键才需要处理
        for key in sorted((k for k, vs in keys.items() if len(vs) > 1 or counts[k] < len(frozen)), key=repr):
            groups, out = {}, {}
            for fp, p in frozen.items():
                if key in p:
                    groups.setdefault(fp - {(key, frozenset(p[key]))}, []).append(p)
                else:
                    out[fp] = p
            for sig, group in groups.items():
                if sig in out:
                    continue  # 不限该键的同一路径已覆盖
                merged = {**group[0], key: set().union(*(p[key] for p in group))}
                out.setdefault(sig | {(key, frozenset(merged[key]))}, merged)
            frozen = out
        if len(frozen) == size:
            return list(frozen.values())


def _paths(loop):
    """入口到各节点的条件路径（每条是 {约束键: 取值集合} 的合取，多条为析取）。

    返回 (paths, alternatives, overflow)：alternatives[n] 是 n 每条入边各自的路径；overflow=(节点, 条数)
    表示超过上限，只算到超限前。环或自环返回 (None, None, None)。只有可能走失败出口的节点才保留
    outcome 约束；无条件扇出/汇合因此化简为一条，不计入上限。"""
    nodes, edges = loop["nodes"], loop["edges"]
    if any(e["from"] == e["to"] for e in edges):
        return None, None, None  # graph.check 报 SELF_LOOP，不把自环当入口求条件路径。
    try:
        order = [n for wave in graph.topological_waves(loop) for n in wave]
    except ValueError:
        return None, None, None  # graph.check 随后给出环错误。
    found = [_constraints(e, nodes) for e in edges]
    failing = {k[0] for c in found for k, v in c.items() if k[1] == "outcome" and "failure" in v}
    found = [{k: v for k, v in c.items() if k[1] != "outcome" or k[0] in failing} for c in found]
    paths, alternatives = {}, {}
    for n in order:
        alternatives[n] = [_compact([m for p in paths[e["from"]] if (m := _merge(p, c)) is not None])
                           for e, c in zip(edges, found) if e["to"] == n]
        merged = _compact([p for group in alternatives[n] for p in group]) if alternatives[n] else [{}]
        if len(merged) > _PATH_LIMIT:
            return paths, alternatives, (n, len(merged))
        paths[n] = merged
    return paths, alternatives, None


def _reach(loop, n, up=False):
    """n 沿普通边能到的节点（up=True 为祖先）；不含 n 自己，除非成环。"""
    a, b = ("to", "from") if up else ("from", "to")
    seen, todo = set(), [n]
    while todo:
        x = todo.pop()
        for e in loop["edges"]:
            if e[a] == x and e[b] not in seen:
                seen.add(e[b])
                todo.append(e[b])
    return seen


def _exclusive(a, b):
    return bool(a) and bool(b) and all(_merge(x, y) is None for x in a for y in b)


def _joins(loop):
    """两条入边所有路径都冲突，才能证实互斥。普通 DAG 的 all 也是至少一条入边激活（区别仅为等待全部判定），
    因此传播路径用 OR。三条以上入边须两两互斥，混合并行/分支不能提早触发 any。
    返回超限信息 (节点, 条数) 或 None；超限时放弃 join 推导。"""
    paths, alternatives, overflow = _paths(loop)
    if paths is None or overflow:
        return overflow
    for n, groups in alternatives.items():
        if len(groups) > 1:
            exclusive = all(_exclusive(a, b) for a, b in combinations(groups, 2))
            loop["nodes"][n]["join"] = "any" if exclusive else "all"
    return None


def _prefill(schema):
    if not isinstance(schema, dict):
        return "<待填写>"
    if "default" in schema:
        return deepcopy(schema["default"])
    if "const" in schema:
        return deepcopy(schema["const"])
    if schema.get("type") == "object":
        return {k: _prefill(v) for k, v in schema.get("properties", {}).items()
                if k in schema.get("required", []) or isinstance(v, dict) and "default" in v}
    return "<待填写>"


# agent/judge 的执行者由 loop 决定：backend 缺省取 catalog 的 DEFAULT_BACKEND，模型取该 backend 清单的默认，
# 不随本机 CLI 配置漂移。model/check 与运行层现行缺省一致；API 模型名只从所选 provider 的 catalog META 取。
EXECUTOR_DEFAULTS = {"agent": {"backend": DEFAULT_BACKEND}, "judge": {"backend": DEFAULT_BACKEND},
                     "model": {"provider": "deepseek"}, "check": {"provider": "tests"}}
# 这两种节点的执行者没写就按默认填好并记 assumed（进设计确认表），不留洞给填空模型。
DECIDED_KINDS = ("agent", "judge")
UNDECIDED = "<待填写>"


def executor_defaults(kind, catalog, selected=None):
    """设计没写的执行者取什么。agent/judge 恒有 backend（judge 点名 provider 时换成 provider）与 model。"""
    selected = selected or {}
    params = dict(EXECUTOR_DEFAULTS.get(kind, {}))
    if kind == "judge" and "provider" in selected:
        params.pop("backend")
    if kind == "model" and "backend" in selected:
        params.pop("provider")
    if kind in (*DECIDED_KINDS, "model"):
        _, params["model"] = _executor_choices(kind, "model", params | selected, catalog.get("installed"))
    return params


def _configured(entry):
    """build 按本机配置定好的条目：清单只有默认模型一个（插件 META 原样的"配置决定"/"未知"不算）。"""
    default = entry.get("default_model")
    return isinstance(default, str) and entry.get("models") == [default] and default not in ("配置决定", "未知")


def _executor_choices(kind, key, params, installed):
    """installed=None 是 verify（不读 catalog）：本机配置决定模型的 backend 只要求写明。"""
    if key == "model":
        if "backend" in params:
            name = params["backend"]
            listed = next((p for p in (installed or {}).get("backends", []) if p["name"] == name), {})
            if name in CONFIGURED_BACKENDS and installed is None:
                entry = {}
            elif name in CONFIGURED_BACKENDS and _configured(listed):
                entry = listed  # 没有模型开关：清单就是本机配置的那一个
            else:
                # catalog 清单优先；清单外的插件 backend 才看它自己的 META。
                entry = BACKEND_MODELS.get(name) or listed
        else:
            installed = installed or {}
            entry = next((p for p in installed.get("models", []) if p["name"] == params.get("provider")), {})
        choices = list(dict.fromkeys([*entry.get("models", []), *([entry["default_model"]] if "default_model" in entry else [])]))
        if kind == "model" and params.get("backend") == "opencode":
            return [model for model in choices if model.startswith("opencode-go/")], UNDECIDED
        return choices, entry.get("default_model", UNDECIDED)
    group = "backends" if key == "backend" else "providers" if kind == "check" else "models"
    return [p["name"] for p in (installed or {}).get(group, [])], EXECUTOR_DEFAULTS.get(kind, {}).get(key, UNDECIDED)


def _unknown_executor(key, value, choices, at, owner=None, default=None):
    code = {"backend": "UNKNOWN_BACKEND", "provider": "UNKNOWN_PROVIDER", "model": "UNKNOWN_MODEL"}[key]
    if key == "model" and owner:
        keep = f"，或删掉 with.model 用默认 {default}" if default and default != UNDECIDED else ""
        return _error(code, f"{value!r} 不在 {owner} 的模型清单；可选：{_json(choices)}", at,
                      f"从 {owner} 的模型清单 {_json(choices)} 选择{keep}")
    return _error(code, f"{value!r} 不在 catalog 中；可选：{_json(choices)}", at,
                  f"从可选列表 {_json(choices)} 选择；缺少所需执行者时先更新 catalog")


def effort_owners(level=None, backend=None, model=None) -> str:
    """支持强度的 backend 与各自档位，给错误提示用：codex(low/medium/high/max)、……
    给了 backend 与 model 时，该 backend 按这个模型的档位列（没有变体的模型整个略去，不拿 backend 级档位冒充）。"""
    parts = []
    for b in BACKEND_EFFORTS:
        levels = efforts_for(b, model) if b == backend else BACKEND_EFFORTS[b]
        if levels and (level is None or level in levels):
            parts.append(f"{b}({'/'.join(levels)})")
    return "、".join(parts)


def _provider_efforts(installed) -> str:
    """声明了强度的 API provider 与档位，给错误提示用：openai(low/medium/high/max)。"""
    return "、".join(f"{m['name']}({'/'.join(m['efforts'])})" for m in (installed or {}).get("models", [])
                    if m.get("efforts"))


def _effort(kind, selected, params, errors, at, installed=None):
    """with.effort 配 CLI backend，或 model 步骤里声明了强度（catalog 的 efforts）的 API provider：
    支持这一档就编译进 params.effort，否则 EFFORT_UNSUPPORTED。不读 catalog（installed=None）时 provider 的档位由运行时核对。"""
    level = selected["effort"]
    backend = params.get("backend")
    if kind == "model" and backend is None:
        name = params.get("provider")
        entry = next((m for m in (installed or {}).get("models", []) if m.get("name") == name), None)
        levels = (entry or {}).get("efforts") or []
        if installed is None or level in levels:
            params["effort"] = level
            return
        owners = _provider_efforts(installed)
        message = (f"provider {name} 不支持 effort={level}（只支持：{'/'.join(levels)}）" if levels
                   else f"provider {name} 不支持 effort")
        errors.append(_error("EFFORT_UNSUPPORTED", message, at + "/with/effort",
                             f"删掉 with.effort 用接口默认强度，或改用支持强度的 provider：{owners or '无'}，"
                             f"或 backend：{effort_owners(level)}"))
        return
    if kind not in (*DECIDED_KINDS, "model") or backend is None:
        who = f"{kind} 的 provider（API 型）" if kind in ("judge", "model") else kind
        errors.append(_error("EFFORT_UNSUPPORTED", f"{who}不支持 effort；强度只交给 CLI backend",
                             at + "/with/effort", f"删掉 with.effort，或改用支持强度的 backend：{effort_owners(level)}"))
        return
    model = params.get("model")
    if level not in efforts_for(backend, model):
        owners = effort_owners(level, backend, model)
        if model in MODEL_EFFORTS.get(backend, {}):  # 这个模型有单独登记：点名该模型支持的档
            supported = "/".join(efforts_for(backend, model)) or "无强度变体"
            errors.append(_error("EFFORT_UNSUPPORTED", f"{backend} 不支持 effort={level}（{model} 只支持：{supported}）"
                                 + (f"；支持这一档的后端：{owners}" if owners else ""),
                                 at + "/with/effort", f"删掉 with.effort 用默认强度，或改成该模型支持的档：{supported}"
                                 + (f"，或换成支持这一档的后端：{owners}" if owners else "")))
            return
        errors.append(_error("EFFORT_UNSUPPORTED", f"{backend} 不支持 effort={level}；支持这一档的后端：{owners or '无'}",
                             at + "/with/effort", f"删掉 with.effort 用 {backend} 的默认强度，或把 with.backend 换成 {owners}"))
        return
    params["effort"] = level


POOL_KINDS = ("agent", "judge")
POOL_HOME = "~/.pulseloop/executors.json（环境变量 PULSELOOP_EXECUTORS 可换位置）"


def _executors_shape(executors):
    """入口先按 catalog.schema 的 executors 定义校验调用方传来的池定义（形状、空池、成员缺字段），再查池内重复成员；
    有问题统一报 EXECUTORS_CONFIG 并点名位置，后面的展开代码因此可以放心取键。None 表示调用方没传，不在这里报。"""
    if executors is None:
        return []
    problems = [f"{'/'.join(map(str, e.absolute_path)) or '（顶层）'}：{e.message}"
                for e in types.validate("catalog#/properties/executors", executors)]
    if not problems:
        for name, members in (executors.get("pools") or {}).items():
            seen = set()
            for i, m in enumerate(members):
                key = (m["backend"], m["model"], m.get("effort"))
                if key in seen:
                    problems.append(f"pools/{name}/{i}：与前面的成员重复（backend、model、effort 全同）")
                seen.add(key)
    if not problems:
        return []
    shown = "；".join(problems[:5]) + (f"；……另有 {len(problems) - 5} 处" if len(problems) > 5 else "")
    return [_error("EXECUTORS_CONFIG", f"调用方传入的池定义（catalog.executors）不合规：{shown}", "catalog.executors",
                   "池定义应是 {path, pools?: {池名: [{backend, model, effort?}, ……]}, error?}，池至少一个成员且成员不重复；"
                   "正常由 CLI/MCP 读 executors.json 得到，改配置文件而不是手写")]


def _pool_members(step, name, executors, installed, errors, at, *, network=True):
    """with.pool 展开成冻结的候选列表 [{backend, model, effort?}]，顺序就是配置里的顺序；有错返回 None。
    池定义由调用方（interfaces）读好放在 catalog["executors"] 传进来，这里不读文件。
    installed=None 是 verify：只展开，不对着 catalog 核对（那是 compile 的事）。"""
    kind, where = step["kind"], at + "/with/pool"
    path = (executors or {}).get("path") or POOL_HOME
    if executors is None:
        errors.append(_error("UNKNOWN_POOL", f"池 {name!r} 无法展开：调用方没有传入池定义（执行者配置默认在 {POOL_HOME}）",
                             where, "本机有执行者配置时由 CLI/MCP 读好传入；没有就删掉 with.pool，改用 with.backend 与 with.model"))
        return None
    if executors.get("error"):
        errors.append(_error("EXECUTORS_CONFIG", f"执行者配置 {path} 不能用，池 {name!r} 无法展开：{executors['error']}",
                             where, f"先修好 {path}（用 executors status 看问题），再重新 design_check"))
        return None
    pools = executors.get("pools")
    if pools is None:
        errors.append(_error("UNKNOWN_POOL", f"池 {name!r} 不存在：本机没有执行者配置 {path}", where,
                             f"在 {path} 里建这个池，或删掉 with.pool 改用 with.backend 与 with.model"))
        return None
    if name not in pools:
        errors.append(_error("UNKNOWN_POOL", f"池 {name!r} 不在 {path} 里；现有池：{_json(sorted(pools))}", where,
                             f"从现有池里选，或在 {path} 里加这个池"))
        return None
    members, bad = [], False
    for i, raw in enumerate(pools[name]):
        who = f"池 {name} 第 {i + 1} 个成员 {raw['backend']}:{raw['model']}" + (f"@{raw['effort']}" if raw.get("effort") else "")
        fix_in = f"改 {path} 里池 {name} 的这个成员，或换一个池"

        def reject(code, why, fix=fix_in):
            nonlocal bad
            bad = True
            errors.append(_error(code, f"{who}：{why}", where, fix))
        members.append({k: raw[k] for k in ("backend", "model", "effort") if raw.get(k) is not None})
        backend, model, effort = raw["backend"], raw["model"], raw.get("effort")
        if installed is None:
            if network is False and backend in NETWORK_BACKENDS:
                reject("NETWORK_CONFLICT", f"{backend} 是云端后端，需要联网，但 boundary.network 是 false",
                       f"把 boundary.network 改成 true，或{fix_in}")
            continue
        listed = {b["name"]: b for b in installed.get("backends", [])}
        if backend not in listed:
            reject("UNKNOWN_BACKEND", f"backend {backend!r} 不在 catalog；可选：{_json(sorted(listed))}")
            continue
        choices, _ = _executor_choices(kind, "model", {"backend": backend}, installed)
        if model not in choices:
            reject("UNKNOWN_MODEL", f"{model!r} 不在 {backend} 的模型清单；可选：{_json(choices)}")
        if kind == "judge" and listed[backend].get("read_only_capable") is False:
            reject("NOT_READ_ONLY", f"judge 必须只读，{backend} 后端不支持只读模式")
        if effort is not None and effort not in efforts_for(backend, model):
            supported = "/".join(efforts_for(backend, model)) or "无强度变体"
            reject("EFFORT_UNSUPPORTED", f"{backend} 的 {model} 不支持 effort={effort}（支持：{supported}）")
        if network is False and backend in NETWORK_BACKENDS:
            reject("NETWORK_CONFLICT", f"{backend} 是云端后端，需要联网，但 boundary.network 是 false",
                   f"把 boundary.network 改成 true，或{fix_in}")
    return None if bad else members


def _model_pool_error(at):
    return _error("EXECUTOR_FIELD", "本版本的 model 步骤不支持 with.pool。池只给 agent 和 judge", at, "catalog")


def _pool(step, selected, params, errors, installed, executors, at, *, network=True):
    kind, name = step["kind"], selected["pool"]
    if kind == "model":
        errors.append(_model_pool_error(at + "/with/pool"))
        return
    if kind not in POOL_KINDS:
        errors.append(_error("EXECUTOR_FIELD", f"{kind} 不支持 with.pool；池只给 agent 和 judge", at + "/with/pool",
                             "删掉 with.pool；此种类的执行者字段见目录"))
        return
    clash = sorted(set(selected) & {"backend", "provider", "model", "effort"})
    if clash:
        errors.append(_error("EXECUTOR_CONFLICT", f"with.pool 与 {'、'.join(clash)} 互斥：模型和强度在池成员里定", at + "/with",
                             f"删掉 {'、'.join(clash)}，或删掉 pool"))
        return
    members = _pool_members(step, name, executors, installed, errors, at, network=network)
    if members is not None:
        params["executors"] = members
        params["pool"] = name


def _executors(step, params, holes, assumed, errors, installed, at, executors=None, *, network=True):
    kind, selected = step["kind"], dict(step.get("with", {}))
    if "pool" in selected:
        return _pool(step, selected, params, errors, installed, executors, at, network=network)
    effort = "effort" in selected and selected.pop("effort")
    web_search = selected.pop("web_search", None)
    allowed = {"agent": {"backend", "model"}, "judge": {"backend", "provider", "model"},
               "model": {"backend", "provider", "model"}, "check": {"provider"}}.get(kind, set())
    if effort and kind not in ("agent", "judge", "model"):
        errors.append(_error("EXECUTOR_FIELD", f"{kind} 不支持 with.effort", at + "/with/effort",
                             f"此种类可用字段：{sorted(allowed)}"))
        effort = False
    if web_search is not None and kind != "model":
        errors.append(_error("EXECUTOR_FIELD", f"{kind} 不支持 with.web_search：联网搜索只给 model 步骤",
                             at + "/with/web_search", f"此种类可用字段：{sorted(allowed)}"))
        web_search = None
    for key in sorted(selected.keys() - allowed):
        errors.append(_error("EXECUTOR_FIELD", f"{kind} 不支持 with.{key}", at + "/with/" + key,
                             f"此种类可用字段：{sorted(allowed)}"))
    if kind == "judge" and "backend" in selected and "provider" in selected:
        errors.append(_error("EXECUTOR_CONFLICT", "judge 的 backend 与 provider 互斥", at + "/with",
                             "保留 backend 或 provider 之一"))
    defaults = executor_defaults(kind, {"installed": installed}, selected)
    merged = defaults | selected
    # 先定 backend/provider，再按它的清单定 model。
    order = sorted(merged, key=lambda k: k == "model")
    params.update({k: merged[k] for k in order})
    rejected = False
    for key in order:
        if key not in allowed:
            continue
        if key == "model" and rejected:
            continue  # backend/provider 已不认识，再报模型清单只是噪声
        choices, prefill = _executor_choices(kind, key, params, installed)
        owner = params.get("backend") or params.get("provider")
        if kind == "model" and params.get("backend") == "opencode" and key == "model" and key not in selected:
            errors.append(_error("EXECUTOR_FIELD", "OpenCode 的 model 步骤须在 with.model 指定 OpenCode Go 订阅模型",
                                 at + "/with/model", ""))
            continue
        if key in selected:
            if installed is not None and selected[key] not in choices:
                errors.append(_unknown_executor(key, selected[key], choices, at + "/with/" + key, owner, prefill))
                rejected = True
            elif kind == "model" and key == "backend" and installed is not None:
                entry = next(b for b in installed["backends"] if b["name"] == selected[key])
                if entry.get("no_tools_capable") is not True:
                    errors.append(_error("EXECUTOR_FIELD", f"{selected[key]} 不能当 model 步骤用：未声明支持无工具模式",
                                         at + "/with/backend", ""))
                    rejected = True
        elif kind in DECIDED_KINDS:
            if key != "model" and (installed or {}).get("backends") and prefill not in choices:
                # 裁定 12：给了安装清单时，缺省填入的默认执行者与显式写的走同一个可用性检查，同一个错误码。
                # 空 backends 视同没给清单（C.build({}, …) 的空 installed 是"由运行时注入"，SKILL.md 与 creator 的口径）。
                error = _unknown_executor(key, prefill, choices, at + "/with/" + key, owner, prefill)
                error["message"] = f"with 没写 {key}，默认的 " + error["message"]
                error["fix"] = f"在 with.{key} 写明可选列表 {_json(choices)} 中的一个；缺少所需执行者时先更新 catalog"
                errors.append(error)
                rejected = True
                continue
            if prefill == UNDECIDED:
                if installed is not None:  # 清单外 backend 没登记模型：只能由设计写明
                    errors.append(_error("UNKNOWN_MODEL", f"{owner} 没有登记模型清单与默认值", at + "/with/model",
                                         f"在 with.model 写明模型，或换用有模型清单的 backend：{_json(sorted(BACKEND_MODELS))}"))
                continue  # verify 不读 catalog：provider 的默认模型由核对时放宽
            params[key] = prefill
            assumed.append({"node": step["id"], "path": "params." + key, "value": prefill,
                            "at": at + "/with/" + key})
        else:
            params[key] = prefill
            holes.append({"node": step["id"], "path": "params." + key, "kind": key,
                          "hint": "从 choices 选择执行者；prefill 也须明确确认", "choices": choices,
                          "prefill": prefill})
    if kind == "judge" and "backend" in params and installed is not None and not rejected:
        backends = installed.get("backends", [])
        entry = next((b for b in backends if b["name"] == params["backend"]), None)
        if entry is not None and entry.get("read_only_capable") is not True:
            available = sorted(b["name"] for b in backends if b.get("read_only_capable") is True)
            errors.append(_error("READ_ONLY_REQUIRED", "R63：CLI judge 必须使用可只读 backend", at + "/with/backend",
                                 "改用 API provider 或可只读 backend：" + _json(available)))
    if network is False and params.get("backend") in NETWORK_BACKENDS and not rejected:
        errors.append(_error("NETWORK_CONFLICT",
                             f"云端后端 {params['backend']} 需要联网，但 boundary.network 是 false",
                             at + "/with/backend",
                             "把 boundary.network 改成 true，或改用本地 backend"))
    if effort and not (kind == "model" and rejected):
        _effort(kind, {"effort": effort}, params, errors, at, installed)
    if web_search is not None and not rejected:
        _web_search(web_search, params, errors, installed, at)


def _web_search(value, params, errors, installed, at):
    """with.web_search 只配 model 步骤的 API provider，且 catalog 明确标了 web_search=true；
    CLI model 是无工具模式，不开搜索。不读 catalog（installed=None）时由运行时核对。"""
    where = at + "/with/web_search"
    if "backend" in params:
        errors.append(_error("WEB_SEARCH_UNSUPPORTED", f"CLI backend {params['backend']} 的 model 步骤是无工具模式，不能开联网搜索",
                             where, "删掉 with.web_search，或改用标了联网搜索的 provider：" + _json(_search_providers(installed))))
        return
    name = params.get("provider")
    entry = next((m for m in (installed or {}).get("models", []) if m.get("name") == name), None)
    if installed is not None and (entry or {}).get("web_search") is not True:
        errors.append(_error("WEB_SEARCH_UNSUPPORTED", f"provider {name} 不支持联网搜索", where,
                             "删掉 with.web_search，或改用标了联网搜索的 provider：" + _json(_search_providers(installed))))
        return
    params["web_search"] = dict(value)


def _search_providers(installed):
    return [m["name"] for m in (installed or {}).get("models", []) if m.get("web_search") is True]


# check 的参数要求以 catalog 里登记的该检查器参数说明为准（authoring 不依赖 runtime）：required=true 的必填；
# help 写着"与 X 二选一"的两项恰好给一个。说明里没有这两种标记的检查器不加限制。
_ONE_OF = re.compile(r"与\s*([A-Za-z_][A-Za-z0-9_]*)\s*二选一")


def _provider_entry(installed, name):
    return next((p for p in (installed or {}).get("providers", []) if p.get("name") == name), None)


def provider_requirements(entry) -> tuple[list[str], list[list[str]]]:
    """(必填参数, 二选一组)：都按登记顺序。"""
    args = [a for a in entry.get("args", []) if isinstance(a, dict) and isinstance(a.get("name"), str)]
    names = [a["name"] for a in args]
    groups: list[set] = []
    for a in args:
        m = _ONE_OF.search(a.get("help") or "")
        if not m or m.group(1) not in names or m.group(1) == a["name"]:
            continue
        group = {a["name"], m.group(1)}
        for g in [g for g in groups if g & group]:
            groups.remove(g)
            group |= g
        groups.append(group)
    groups.sort(key=lambda g: min(map(names.index, g)))
    return [a["name"] for a in args if a.get("required") is True], [sorted(g, key=names.index) for g in groups]


def _placeholder(arg):
    return {"list": [UNDECIDED], "object": {}}.get(arg.get("type"), UNDECIDED)


def check_args_hole(entry) -> tuple[str, dict]:
    """check 的 params.args 洞：提示与预填按所选检查器登记的参数说明生成。"""
    if entry is None:
        return "按 catalog 里所选检查器的参数说明填写", {}
    required, groups = provider_requirements(entry)
    args = {a["name"]: a for a in entry.get("args", []) if isinstance(a, dict) and "name" in a}
    prefill = {n: _placeholder(args[n]) for n in required}
    for group in groups:
        if not any(n in prefill for n in group):
            prefill[group[0]] = _placeholder(args[group[0]])
    parts = [f"{a['name']}{'*' if a['name'] in required else ''}（{a.get('help', '')}）" for a in args.values()]
    rules = "；".join(f"{'、'.join(g)} 只填一个" for g in groups)
    hint = (f"检查器 {entry['name']}：{entry.get('help', '')}；参数（*必填）" + ("、".join(parts) or "无")
            + (f"；{rules}" if rules else ""))
    return hint, prefill


def check_args_errors(loop: Mapping, catalog: Mapping | None) -> list[dict]:
    """创建期按 catalog 登记的参数说明核对每个 check 的 params.args：必填与二选一。位置是洞的坐标。"""
    installed = (catalog or {}).get("installed") if isinstance(catalog, Mapping) else None
    errors = []
    for nid, nd in (loop.get("nodes") or {}).items():
        params = nd.get("params") or {}
        entry = _provider_entry(installed, params.get("provider")) if nd.get("kind") == "check" else None
        if entry is None:
            continue
        args = params.get("args", {})
        if not isinstance(args, Mapping):
            continue  # 形状错由 loop schema 报
        required, groups = provider_requirements(entry)
        why = [f"缺必填参数 {n}" for n in required if n not in args]
        for group in groups:
            given = [n for n in group if n in args]
            if len(given) != 1:
                why.append(f"{' 或 '.join(group)} 要恰好给一个" + (f"，现在给了 {'、'.join(given)}" if given else "，现在一个都没有"))
        if why:
            errors.append({"code": "CHECK_ARGS", "message": f"检查器 {entry['name']} 的参数不全：" + "；".join(why),
                           "at": f"{nid}.params.args", "fix": "catalog",
                           "hint": "按 catalog 里该检查器的参数说明重填这个洞：" + check_args_hole(entry)[0]})
    return errors


def _success_edge(edge, nodes):
    """这条出边在源节点成功时是否可能走。on_failure / else 不算成功出口；
    固定成功条件的种类要求条件落在成功取值上；其他种类的字段条件除非被证明只在失败时走，都算。"""
    when = edge.get("when")
    if when is None:
        return True
    if when.get("on_failure") or when.get("else"):
        return False
    node = nodes[edge["from"]]
    success = _success_values(node["kind"], node.get("retry", {}).get("when"))
    if success is not None:
        return (when.get("field") == _success(node["kind"])["field"]
                and bool(_values(when) & {_value_key(v) for v in success}))
    return _constraints(edge, nodes).get((edge["from"], "outcome")) != {"failure"}


# graph.check 的 fix 是内核命令写法，设计段模型无法照做；从编译器透出时换成设计稿改法。
_GRAPH_FIX = {
    "CYCLE": "设计稿中步骤的 after 形成了环：after 只指向更早定义的步骤；要回到上游重跑用 on_fail.back_to",
    "SELF_LOOP": "步骤的 after 不能指向自己；要失败后重跑自己，把 on_fail.back_to 指向自己",
    "RETRY_NOT_ANCESTOR": "on_fail.back_to 必须是该步骤自己或它的上游步骤",
    "CONTINUE_NOT_AGENT": "on_fail.mode=continue 时 back_to 必须是 agent 步骤：改 back_to，或删掉 mode（等同 redo）",
    "MIXED_EDGES": "同一步骤的出边不能一部分带 when 条件、一部分不带：给该步骤的每个后继 after 都写 when，或都不写",
    "BAD_FIELD": "after/on_fail 的 when 字段与该步骤的输出不符：check 用 status、judge/gate 用 verdict，"
                 "其他种类用 output_schema 里声明的字段",
    "BAD_VALUE": "when 的取值超出该字段的合法范围：check.status 取 pass/warn/fail，"
                 "judge.verdict 取 pass/block/needs_human，gate.verdict 取 pass/fail/needs_human",
    "BAD_CONDITION": "on_fail.when 只能是 {field, equals} 或 {field, in} 字段条件",
    "UNKNOWN_METRIC": "stop.progress 引用了未声明的指标：设计稿没有 metrics 字段，改用不引用指标的 builtin 规则",
    "NOT_JUDGE": "stop.progress 只能用 design.schema.json 允许的 builtin 规则",
    "MISSING_GATE": "该步骤前需要人工关卡：在设计稿里加一个 kind=gate 的步骤接在它前面，或调整 boundary.human_before",
    "UNREACHABLE": "从第一步出发到不了该步骤：检查它的 after 是否指向存在且能到达的步骤",
    "EMPTY": "设计稿至少要有一个步骤",
    "UNKNOWN_NODE": "after、on_fail.back_to、boundary.human_before 只能引用设计稿里已有的步骤 id",
    "WRITE_PATHS_OUTSIDE": "把该路径加进 boundary.write，或换一个不写它的执行者/程序",
    "NETWORK_CONFLICT": "该程序声明要联网：把 boundary.network 改成 true，或换 catalog 中不联网的程序",
    "OUTPUT_NOT_OBJECT": "该程序的输出不是 JSON 对象：换 catalog 中输出为对象的程序",
    "BAD_TEMPLATE": "does 里只能用 {{vars.名字}}、{{inputs.步骤.字段}}、{{workspace}}、{{run_dir}}",
}

# 编译器生成的节点：设计稿里没有，报错时换成设计段看得懂的说法与位置。
_SINK = "round_done"


class _Where:
    """把 loop 坐标翻译回设计稿坐标：步骤序号、生成节点的出处、每条边来自哪个 after 或哪项设置。"""

    def __init__(self, steps, origins=None):
        self.index = {s["id"]: i for i, s in enumerate(steps)}
        self.kinds = {s["id"]: s["kind"] for s in steps}
        self.origins = origins or {}

    def generated(self, nid):
        if nid in self.index:
            return None
        if nid == "approve":
            return "/approve_before_publish", "发布审批关卡"
        if nid == _SINK:
            return "/steps", "编译器生成的本轮收尾关卡"
        if nid.startswith("ask_") and nid[4:] in self.index:
            return graph.ptr("steps", self.index[nid[4:]], "on_fail", "exhausted"), f"{nid[4:]} 的耗尽求助关卡"
        if nid.startswith("before_") and nid[7:] in self.index:
            return "/boundary/human_before", f"{nid[7:]} 前的人工确认关卡"
        return None

    def node(self, nid, rest=()):
        if nid not in self.index:
            return (self.generated(nid) or ("/steps", ""))[0]
        at, rest = graph.ptr("steps", self.index[nid]), list(rest)
        if rest[:1] == ["retry"]:
            return at + "/on_fail" + {"from": "/back_to", "when": "/when", "mode": "/mode"}.get(rest[1] if len(rest) > 1 else "", "")
        if rest[:1] == ["params"] and len(rest) > 1:
            if rest[1] in ("task", "prompt", "message"):
                return at + "/does"
            if rest[1] in ("backend", "provider", "model"):
                return at + "/with/" + rest[1]
            if rest[1] in ("args", "node_file"):
                return at + "/program"
        return at

    def edge(self, loop, k, rest=()):
        origin = self.origins.get(_json(loop["edges"][k])) if k < len(loop["edges"]) else None
        if origin is None:
            return "/steps"
        return origin + ("/" + "/".join(rest) if rest and "/after/" in origin else "")

    def at(self, loop, at):
        parts = at.split("/")[1:]
        if parts[:1] == ["edges"] and len(parts) > 1 and parts[1].isdigit():
            return self.edge(loop, int(parts[1]), parts[2:])
        if parts[:1] == ["nodes"] and len(parts) > 1:
            return self.node(parts[1], parts[2:])
        if parts[:2] == ["boundary", "human_required_before"]:
            return "/boundary/human_before"
        if parts[:2] == ["boundary", "write_paths"]:
            return "/boundary/write"
        if parts[:1] == ["publish"]:
            return "/approve_before_publish"
        if parts[:1] == ["iteration"]:
            return "/stop/progress" if parts[1:2] == ["exit"] else "/stop"
        return at

    def message(self, loop, error):
        """常见图错误按设计稿重述；其余把 /edges/N 与生成节点换成设计说法。"""
        code, message, parts = error["code"], error["message"], error["at"].split("/")[1:]
        owner = parts[1] if parts[:1] == ["nodes"] and len(parts) > 1 else None
        edge = (loop["edges"][int(parts[1])] if parts[:1] == ["edges"] and len(parts) > 1 and parts[1].isdigit()
                and int(parts[1]) < len(loop["edges"]) else None)
        if code == "ISOLATED":
            return f"步骤 {owner} 不接在任何步骤之后，也没有步骤接在它之后，会作为单独的入口空跑"
        if code == "DUPLICATE_EDGE" and edge:
            return f"步骤 {edge['to']} 的 after 里 {edge['from']} 写了两遍，条件也相同"
        if code == "MIXED_EDGES" and edge:
            others = [(i, e) for i, e in enumerate(loop["edges"]) if e["from"] == edge["from"]
                      and e is not edge and e.get("when") and ("field" in e["when"] or "else" in e["when"])]
            listed = "、".join(f"{self.text(loop, e['to'])}（{self.edge(loop, i)}）" for i, e in others)
            return (f"步骤 {edge['to']} 的 after {edge['from']} 没写 when，而 {edge['from']} 的其他后继 {listed} 带 when："
                    f"条件走另一边时 {edge['to']} 也会跑")
        if code == "UNDECLARED_VAR" and owner:
            return f"步骤 {owner} 的 does " + message.removeprefix("模板")
        if code in ("SKIPPED_ANCESTOR_REF", "FAILED_ANCESTOR_REF") and owner:
            return f"步骤 {owner} 的 does：" + self.text(loop, message.replace("引用了", "引用").replace("的祖先", "的上游步骤"))
        if code in ("BAD_INPUT", "BAD_TEMPLATE") and owner:
            return f"步骤 {owner} 的 does：" + message.replace("模板引用的节点", "引用的步骤")
        if code == "RETRY_NOT_ANCESTOR":
            message = message.replace("的 retry.from", "的 on_fail.back_to").replace("不是它的上游", "不是它自己或上游步骤")
        if code == "CONTINUE_NOT_AGENT":
            message = message.replace("retry.mode", "on_fail.mode").replace("retry.from", "on_fail.back_to")
        return self.text(loop, message)

    def text(self, loop, message):
        """消息里的 /edges/N 换成设计坐标，生成节点换成说法；上游列表只留设计步骤。"""
        message = re.sub(r"（上游：([^）]*)）", lambda m: "（上游：" + (
            "、".join(x for x in m.group(1).split("、") if x in self.index) or "无") + "）", message)
        message = re.sub(r"/edges/(\d+)", lambda m: self.edge(loop, int(m.group(1))), message)
        return re.sub(r"(?<![a-z0-9_])[a-z][a-z0-9_]*(?![a-z0-9_])",
                      lambda m: (self.generated(m.group(0)) or (None, m.group(0)))[1]
                      if m.group(0) in loop.get("nodes", {}) else m.group(0), message)

    def fix(self, loop, error):
        code, message = error["code"], error["message"]
        parts = error["at"].split("/")[1:]
        owner = parts[1] if parts[:1] == ["nodes"] and len(parts) > 1 else None
        if parts[:1] == ["edges"] and len(parts) > 1 and parts[1].isdigit() and int(parts[1]) < len(loop["edges"]):
            edge = loop["edges"][int(parts[1])]
            if code == "DUPLICATE_EDGE":
                return f"删掉 {edge['to']} 的 after 里重复的 {edge['from']}（同一前序步骤只写一次）"
        if code == "ISOLATED":
            return (f"步骤 {owner} 既不接在别的步骤之后、也没有步骤接在它之后：给它写 after（接到某一步之后），"
                    f"或让后续步骤的 after 写上它；要和其他步骤并行，就让它们汇合到同一个后续步骤")
        if code == "UNDECLARED_VAR":
            name = (re.search(r"变量 (\S+?)（", message) or re.search(r"变量 (\S+)", message)).group(1)
            return (f"在设计稿 vars 里声明 {name}（加一项 {{\"name\": \"{name}\"}}），"
                    f"或从步骤 {owner} 的 does 里删掉 {{{{vars.{name}}}}}")
        if code == "BAD_INPUT":
            missing = re.search(r"节点 (\S+) 不存在", message)
            if missing:
                have = "、".join(self.index)
                return f"步骤 {owner} 的 does 里 {{{{inputs.{missing.group(1)}…}}}} 改成已有步骤（{have}），或删掉该引用"
            src = re.search(r"读不到 (\S+) 的输出", message).group(1)
            return f"把 {src} 写进步骤 {owner}（或它上游某一步）的 after，或从 {owner} 的 does 里删掉对 {src} 的引用"
        if code == "SKIPPED_ANCESTOR_REF":
            src = re.search(r"祖先 (\S+?)；", message).group(1)
            return (f"步骤 {owner} 的 does 引用的 {src} 只在部分条件分支上运行：改为引用每条路径都会经过的步骤，"
                    f"或让 {owner} 的 after 只写 {src}")
        if code == "FAILED_ANCESTOR_REF":
            src = re.search(r"祖先 (\S+?) 可能失败", message).group(1)
            return (f"{src} 失败后本轮仍会继续到 {owner}，那时没有 {src} 的输出：从 {owner} 的 does 里去掉对 {src} 的引用，"
                    f"或把 {src} 的 on_fail.exhausted 改成 failure")
        return _GRAPH_FIX.get(code, "修改设计稿中对应的步骤定义后重新编译")


def _design_facing(error, where, loop):
    """图校验错误透出给设计段：位置换成设计稿坐标，fix 只讲设计稿改哪一项，不给内核命令。"""
    return {"code": error["code"], "message": where.message(loop, error),
            "at": where.at(loop, error["at"]), "fix": where.fix(loop, error)}


def _node(step, programs, holes, assumed, errors, at, installed, boundary_write=(), executors=None, *, network=True):
    nid, kind, does = step["id"], step["kind"], step["does"]
    params = {}
    _executors(step, params, holes, assumed, errors, installed, at, executors, network=network)

    def hole(path, kind_, hint, prefill):
        holes.append({"node": nid, "path": "params." + path, "kind": kind_,
                      "hint": hint, "prefill": deepcopy(prefill)})
        params[path] = deepcopy(prefill)

    if kind == "agent":
        hole("task", "text", "交给 agent 的任务", does)
    elif kind in ("model", "judge"):
        hole("prompt", "text", "模型任务或评审标准", does)
        if kind == "model":
            params["output_schema"] = {"type": "object"}
    elif kind == "check":
        hint, prefill = check_args_hole(_provider_entry(installed, params.get("provider")))
        hole("args", "object", hint, prefill)
    elif kind == "gate":
        params.update(mode="human", reason="action_permission")
        hole("prompt", "text", "给人看的确认问题，可沿用 does", does)
    elif kind == "notify":
        hole("message", "text", "通知内容", does)
    elif kind == "program":
        node_file = step["program"]["node_file"]
        params["node_file"] = node_file
        entry = programs.get(node_file)
        if entry is None:
            errors.append(_error("PROGRAM_UNAVAILABLE", f"{node_file} 不在 catalog.installed.programs",
                                 at + "/program/node_file", "选择 catalog 已安装的 node_file"))
        elif "params_schema" not in entry:
            errors.append(_error("PROGRAM_SCHEMA_MISSING", f"{node_file} 缺完整 params_schema",
                                 at + "/program/node_file", "重新扫描程序目录生成含 params_schema 的 catalog"))
        else:
            schema = entry["params_schema"]
            # 简单封闭对象逐参数填；组合/$ref/动态键契约保留为整对象，不能丢约束。
            simple = (isinstance(schema, dict) and schema.get("type") == "object"
                      and schema.get("additionalProperties") is False
                      and set(schema) <= {"type", "properties", "required", "additionalProperties", "$schema", "title", "description", "$comment", "default", "examples"}
                      and set(schema.get("properties", {})) == set(schema.get("required", []))
                      and all("." not in k for k in schema.get("properties", {})))
            if simple:
                params["args"] = {}
                for name, shape in schema.get("properties", {}).items():
                    value = _prefill(shape)
                    params["args"][name] = deepcopy(value)
                    typ = shape.get("type", "value") if isinstance(shape, dict) else "value"
                    holes.append({"node": nid, "path": "params.args." + name,
                                  "kind": typ if isinstance(typ, str) else "value",
                                  "hint": f"步骤任务 {does}；程序参数 {name}；完整 params_schema：" + _json(schema),
                                  "prefill": deepcopy(value)})
            else:
                value = _prefill(schema)
                hole("args", "object", f"步骤任务 {does}；按 node_file 的 params_schema 填参数：" + _json(schema),
                     value if isinstance(value, dict) else {})
    _step_write(step, params, errors, at, boundary_write)
    node = {"kind": kind, "params": params}
    if kind in ("agent", "judge", "check", "program"):
        node["infra_retries"] = 1
    _limits(step, node, errors, at)
    if "ends" in step:
        node["ends"] = step["ends"]
    failure = step.get("on_fail", {})
    if failure.get("max", 0):
        if kind == "agent" and "when" not in failure:
            # 旧设计里 agent 无 when 的 on_fail 只能描述后端/输出/超时；迁移为独立的原地配额。
            node["infra_retries"] = failure["max"]
        else:
            node["retry"] = {"from": failure["back_to"], "max": failure["max"]}
            if "when" in failure:
                node["retry"]["when"] = deepcopy(failure["when"])
            if failure.get("mode") == "continue":   # redo 是默认，不落字段：不写 mode 与写 redo 编出同一份产物
                node["retry"]["mode"] = "continue"
    elif "when" in failure:
        errors.append(_error("WHEN_WITHOUT_RETRY", "max=0 时内核没有可承载 when 的 retry",
                             at + "/on_fail/when", "删除 when 并用 after 条件表达正常分支，或将 max 设为正整数"))
    if failure.get("mode") == "continue" and "retry" not in node:
        # max=0，或旧式 agent 无 when 的 on_fail 迁成原地配额：没有业务重试可承载接着改，不静默丢掉
        why = ("max=0 不做业务重试" if not failure.get("max", 0)
               else "agent 不写 when 的 on_fail 只管后端/输出/超时，编成原地重跑（infra_retries），没有业务重试")
        errors.append(_error("CONTINUE_WITHOUT_RETRY", f"{nid} 的 on_fail.mode=continue 编不出来：{why}",
                             at + "/on_fail/mode", "删除 mode；要接着改，把它写在回到 agent 的 check/judge 步骤的 on_fail 上"
                             "（agent 自己的业务失败写 when 并把 max 设为正整数）"))
    return node


def _build(spec, programs, installed=None, executors=None):
    return _compile(spec, programs, installed, executors)[0]


def _compile(spec, programs, installed=None, executors=None):
    """返回 (CompileResult, _Where)；_Where 供 verify 把图校验错误翻译成设计稿坐标。"""
    result = CompileResult()
    nodes, edges, origins = {}, [], []
    steps = spec["steps"]
    ids = {s["id"] for s in steps}
    where = _Where(steps)

    def add(edge, origin):
        edges.append(edge)
        origins.append(origin)

    def report(err):
        if err not in result.errors:
            result.errors.append(err)

    defaults = {}  # 未写 when 的 after 编出的条件：固定种类的成功取值扣掉 on_fail.when 判失败的取值
    for i, step in enumerate(steps):
        values = _success_values(step["kind"], _fail_when(step))
        defaults[step["id"]] = _cond(_success(step["kind"])["field"], values) if values else None
        if values == []:
            report(_error("FAIL_WHEN_ALL", f"{step['id']} 的 on_fail.when 把全部成功取值都算作失败，这一步不可能成功",
                          graph.ptr("steps", i, "on_fail", "when"), "缩小 on_fail.when 的取值，至少留一个成功取值"))
    for i, step in enumerate(steps):
        nid, at = step["id"], graph.ptr("steps", i)
        if nid in nodes:
            result.errors.append(_error("DUPLICATE_STEP", f"步骤 {nid} 重复", at + "/id", "使用唯一的步骤 id"))
        nodes[nid] = _node(step, programs, result.holes, result.assumed, result.errors, at, installed,
                           spec["boundary"]["write"], executors, network=spec["boundary"]["network"])
        failure = step.get("on_fail")
        if failure and failure["back_to"] not in ids:
            result.errors.append(_error("UNKNOWN_STEP", f"{failure['back_to']} 不存在", at + "/on_fail/back_to", "填写自己或已有祖先步骤的 id"))
        after = step.get("after", [{"step": steps[i - 1]["id"]}] if i else [])
        for j, before in enumerate(after):
            source = before["step"]
            if source not in ids:
                result.errors.append(_error("UNKNOWN_STEP", f"{source} 不存在", at + graph.ptr("after", j, "step"), "填写已有步骤 id"))
            else:
                add(_edge(source, nid, before.get("when", defaults[source])),
                    at + graph.ptr("after", j) if "after" in step else at)
    # 旧式 agent（无 when）的 on_fail 迁成原地配额、不编 retry，graph.check 看不到它的 back_to：
    # 收集完全部 after 之后按图的可达性判断 back_to 是不是自己或祖先（E-03；不看数组位置）。
    upstream = {}
    for edge in edges:
        upstream.setdefault(edge["to"], set()).add(edge["from"])
    for i, step in enumerate(steps):
        failure = step.get("on_fail") or {}
        if (step["kind"] != "agent" or not failure.get("max", 0) or "when" in failure
                or failure.get("back_to") not in ids or failure["back_to"] == step["id"]):
            continue
        seen, todo = set(), [step["id"]]
        while todo:
            for parent in upstream.get(todo.pop(), ()):
                if parent not in seen:
                    seen.add(parent)
                    todo.append(parent)
        if failure["back_to"] not in seen:
            result.errors.append(_error("RETRY_NOT_ANCESTOR", f"{step['id']} 的 on_fail.back_to 不是它自己或上游步骤",
                                        graph.ptr("steps", i, "on_fail", "back_to"),
                                        "改成该步骤自己或经 after 能走到它的上游步骤的 id"))
    if spec["verify"].strip() and not verify_steps(spec):
        # verify 只是说明文字：没有步骤去跑，确认表写着"验证"、编出来却什么都不验证
        last = next((s["id"] for s in reversed(steps) if s["kind"] in ("agent", "model", "program")), steps[-1]["id"])
        step = {"id": "tests", "kind": "check", "does": spec["verify"],
                "on_fail": {"means": spec["verify"] + " 不通过", "back_to": last, "max": 2, "exhausted": "failure"}}
        result.errors.append(_error(
            "VERIFY_NOT_A_STEP", f"verify 写了“{spec['verify']}”，但 steps 里没有 check/judge/program 步骤去执行它，编出来不会验证",
            "/verify", "把验证写成一步，接在 steps 末尾：" + json.dumps(step, ensure_ascii=False)))
    if result.errors:
        return result, where
    loop = {"schema": "pulseloop.loop/2", "name": "loop", "description": spec["goal"],
            "nodes": nodes, "edges": edges, "iteration": {"max_rounds": spec["stop"]["rounds"]}}
    original = deepcopy(edges)
    approval = spec["approve_before_publish"] or "publish" in spec["boundary"]["human_before"]
    # 显式分支叶须声明收尾；要求审批时由 approve 承接未声明 ends 的成功出口。
    branch_sources = {e["from"] for e in edges if e.get("when") != defaults[e["from"]]}
    for source in sorted(branch_sources):
        below = _reach(loop, source)
        for terminal in [source] + [n for n in nodes if n in below]:
            if not any(e["from"] == terminal for e in edges) and "ends" not in nodes[terminal] and not approval:
                i = next(i for i, s in enumerate(steps) if s["id"] == terminal)
                report(_error("BRANCH_END_UNDECIDED", f"分支终点 {terminal} 没有 ends", graph.ptr("steps", i, "ends"), "明确该终点 ends 为 success 或 failure"))

    def gate(nid, reason, prompt, at, mode="human", hint="人工确认问题，可沿用预填文字"):
        if nid in nodes:
            result.errors.append(_error("GENERATED_ID_COLLISION", f"生成的 gate {nid} 与步骤重名", at,
                                        "重命名该步骤，保留编译器 gate id"))
            return False
        if mode != "human":
            nodes[nid] = {"kind": "gate", "params": {"mode": mode}}
            return True
        nodes[nid] = {"kind": "gate", "params": {"mode": "human", "reason": reason, "prompt": prompt}}
        result.holes.append({"node": nid, "path": "params.prompt", "kind": "text",
                             "hint": hint, "prefill": prompt})
        return True

    recovered, ask_ends = set(), []
    for i, step in enumerate(steps):
        nid, failure = step["id"], step.get("on_fail", {})
        if failure.get("exhausted") != "ask":
            continue
        exhausted = graph.ptr("steps", i, "on_fail", "exhausted")
        if step.get("ends") == "failure":
            result.errors.append(_error(
                "ASK_FAILURE_END",
                f"步骤 {nid} 声明了 ends=failure：这一步成功即本轮失败，重试耗尽时再问人没有意义",
                exhausted, "二选一：去掉该步骤的 ends=failure，或把 on_fail.exhausted 改成 failure"))
            continue
        outgoing = [e for e in original if e["from"] == nid]
        successors = [e for e in outgoing if _success_edge(e, nodes)]
        # 关卡只能批准或驳回，选不了分支：源按输出走互斥分支时，批准后无法只放行其中一支。
        if len({_json(e.get("when")) for e in successors}) > 1:
            targets = "、".join(f"{e['to']}（{_json(e.get('when'))}）" for e in successors)
            report(_error("ASK_ON_BRANCH",
                          f"步骤 {nid} 按输出分支到 {targets}；重试耗尽后人批准“接纳并继续”时，"
                          "失败的输出不能决定走哪一支，关卡也只能批准或驳回、选不了分支",
                          exhausted, f"二选一：把 {nid} 的 on_fail.exhausted 改成 failure；或让 {nid} 成功后只接一个后续步骤，"
                                     "分支放到那个后续步骤（例如加一个按输出给出分支字段的 model 步骤）上"))
            continue
        ask = "ask_" + nid
        if not gate(ask, "plan_review", f"{nid} 重试耗尽：{failure['means']}。是否接纳并继续？", graph.ptr("steps", i, "id"),
                    hint="耗尽求助关卡的问题；必须写明放行后继续到哪个节点、驳回则本轮失败"):
            continue
        add(_edge(nid, ask, {"on_failure": True}), exhausted)
        # ask 的 pass 边直接接到成功后继，不改后继的 join：源成功时 ask 被跳过，
        # 跳过的入边由内核传播为满足，其余父节点的汇合语义保持。
        for e in successors:
            add(_edge(ask, e["to"], _success("gate")), exhausted)
            recovered.add(e["to"])
        if not successors:
            nodes[ask]["ends"] = nodes[nid].get("ends", "success")
            ask_ends.append(ask)
    # 耗尽后的人工放行须有 success 收尾，否则内核仍会记为失败分流。只有叶节点完成时
    # 其他节点都已定局（祖先或互斥），才把 ends=success 补在叶上；否则由 approve 或生成的收尾关卡收尾。
    below = recovered.union(*(_reach(loop, nid) for nid in recovered))
    # 叶：没有成功出边（只剩通往自己耗尽求助的 on_failure 边也算叶）。
    leaves = [t for t in nodes if "ends" not in nodes[t] and t in below
              and not any(e["from"] == t and not (e.get("when") or {}).get("on_failure") for e in edges)]
    sink = "approve" if approval else None
    if not approval and (leaves or ask_ends):
        paths = _paths(loop)[0]
        if all(_alone(loop, paths, t) for t in leaves + ask_ends):
            for t in leaves:
                nodes[t]["ends"] = "success"
        else:
            for t in ask_ends:
                nodes[t].pop("ends")
            sink = _SINK if gate(_SINK, None, None, where.node(_SINK), mode="all_pass") else None

    boundary = spec["boundary"]
    humans = list(dict.fromkeys(boundary["human_before"]))
    loop["boundary"] = {"write_paths": deepcopy(boundary["write"]), "network": boundary["network"]}
    for key in ("forbid_paths", "on_violation"):
        if key in boundary:
            loop["boundary"][key] = deepcopy(boundary[key])
    if "forbid_commands" in boundary:
        loop["boundary"]["commands"] = {"forbid": deepcopy(boundary["forbid_commands"])}
    targets = [n for n in humans if n != "publish"]
    if targets:
        loop["boundary"]["human_required_before"] = targets
    for nid in targets:
        if nid not in ids:
            result.errors.append(_error("UNKNOWN_STEP", f"human_before 的 {nid} 不存在", "/boundary/human_before", "填写已有步骤 id 或 publish"))
            continue
        if nodes[nid]["kind"] == "gate":
            continue  # 目标本身就是人工关卡，不再插 before_ 关卡
        before = "before_" + nid
        if gate(before, "action_permission", f"是否允许执行 {nid}？", "/boundary/human_before"):
            for e in edges:
                if e["to"] == nid:
                    e["to"] = before
            add(_edge(before, nid, _success("gate")), "/boundary/human_before")
    if approval or "publish" in spec:
        loop["publish"] = {"to": "main", **deepcopy(spec.get("publish", {})), "require_human": approval}
    # 重试耗尽经人放行的路径也会到 approve：问题里不能替检查作保
    if approval and not gate("approve", "merge_review", "是否批准发布？", "/approve_before_publish",
                             hint="发布前给人看的问题；不要断言检查已通过（可能是人工放行到这里的），写“是否合并”即可"):
        sink = None
    if sink == "approve":
        # 显式 ends 立即收尾，不能悄悄搬动。要求源码将成功收尾交给末尾 approve。
        explicit = {s["id"] for s in steps if s.get("ends") == "success"}
        if explicit:
            result.errors.append(_error("EARLY_SUCCESS_END", "显式 ends=success 会提前结束并跳过发布审批", "/steps", "去掉成功路径的显式 ends，让末尾 approve 收尾"))
        for n in nodes:
            if n not in explicit and nodes[n].get("ends") == "success":
                nodes[n].pop("ends")
    if sink is not None:
        origin = "/approve_before_publish" if sink == "approve" else "/steps"
        if not _close(loop, sink, lambda edge: add(edge, origin)) and sink == "approve":
            result.errors.append(_error("NO_PUBLISH_PATH", "没有可接到发布审批的成功终点", "/approve_before_publish", "增加成功路径或关闭发布审批"))
    for err in _fail_when_leaks(loop, origins, where, sink):
        report(err)
    stop = spec["stop"]
    if "progress" in stop:
        loop["iteration"]["exit"] = [stop["progress"]]
    if "stall" in stop:
        loop["iteration"]["pause"] = [f"builtin:stall {stop['stall']}"]
    if "budget" in stop:
        loop["boundary"]["budget"] = deepcopy(stop["budget"])
        if "cost" in stop["budget"]:
            loop["boundary"]["budget"]["currency"] = "USD"
        exits = loop["iteration"].setdefault("exit", [])
        if "builtin:budget" not in exits:
            exits.append("builtin:budget")
    if "vars" in spec:
        loop["vars"] = {}
        for i, var in enumerate(spec["vars"]):
            if var["name"] in loop["vars"]:
                result.errors.append(_error("DUPLICATE_VAR", f"变量 {var['name']} 重复", graph.ptr("vars", i), "使用唯一变量名"))
            loop["vars"][var["name"]] = {k: deepcopy(v) for k, v in var.items() if k != "name"}
    where.origins = {_json(e): o for e, o in zip(edges, origins)}
    overflow = _joins(loop)
    if overflow:
        result.errors.append(_too_branchy(loop, where, *overflow))
    result.errors.extend(_error("LOOP_SCHEMA", e.message, graph.ptr(*e.path), "修正设计中对应的字段")
                         for e in types.validate("loop", loop))
    if not result.errors:
        result.errors.extend(_design_facing(e, where, loop) for e in graph.check(loop))
    if not result.errors:
        if spec.get("vars"):
            variables = "、".join("{{vars." + v["name"] + "}}" for v in spec["vars"])
            for hole in result.holes:
                hole["hint"] = f"可用运行时变量 {variables}（由调用方传入，无需问具体值）；" + hole["hint"]
        result.loop = loop
    return result, where


def _alone(loop, paths, target):
    """target 成功完成时，祖先以外的节点都不可能还会运行（与它互斥），它收尾才不会截断并行分支。"""
    if paths is None or target not in paths:
        return False
    done = [m for p in paths[target] if (m := _merge(p, {(target, "outcome"): {"success"}})) is not None]
    ups = _reach(loop, target, up=True)
    return all(_exclusive(paths.get(n), done) for n in loop["nodes"] if n != target and n not in ups)


def _close(loop, sink, add):
    """把成功终点接到收尾关卡 sink，返回接上的终点。

    成功终点按"全部成功取值都有出路"判定：固定种类（check/judge/gate）逐取值核对覆盖，没覆盖的取值
    （扣掉 on_fail.when 判失败的）用同字段条件边接 sink；其他种类有字段分支时用 else 把未覆盖的输出接过去。
    可能与 sink 同时运行的 ends=failure 节点（生成的收尾关卡还有显式 ends=success 节点）也接到 sink，
    让 sink 等它们定局，不抢先收成 success。"""
    nodes, edges = loop["nodes"], loop["edges"]
    terminals = []
    for n in list(nodes):
        if n == sink or nodes[n].get("ends") == "failure" or (sink != "approve" and nodes[n].get("ends")):
            continue
        outgoing = [e for e in edges if e["from"] == n]
        if any(e.get("when") is None for e in outgoing):
            continue
        kind = nodes[n]["kind"]
        values = _success_values(kind, nodes[n].get("retry", {}).get("when"))
        if values is not None:
            field_ = _success(kind)["field"]
            covered = set()
            for e in outgoing:
                if (e.get("when") or {}).get("field") == field_:
                    covered |= _values(e["when"])
            missing = [v for v in values if _value_key(v) not in covered]
            if not missing:
                continue
            add(_edge(n, sink, _cond(field_, missing)))
        elif any((e.get("when") or {}).get("else") for e in outgoing):
            continue
        elif any("field" in (e.get("when") or {}) for e in outgoing):
            add(_edge(n, sink, {"else": True}))
        else:
            add(_edge(n, sink))
        terminals.append(n)
    paths = _paths(loop)[0]
    for f in list(nodes):
        # 生成的收尾关卡还要等设计里显式 ends=success 的节点（approve 时它们已报 EARLY_SUCCESS_END），不抢先收尾。
        ends = nodes[f].get("ends")
        if f == sink or not (ends == "failure" or ends == "success" and sink != "approve") \
                or f in _reach(loop, sink, up=True):
            continue
        if paths is not None and f in paths and sink in paths and _exclusive(paths[f], paths[sink]):
            continue
        # 等待边只在 f 成功时走（此时 ends=failure 已先收尾），失败时不能替 f 打开出路。
        values = _success_values(nodes[f]["kind"], nodes[f].get("retry", {}).get("when"))
        if not any("field" in (e.get("when") or {}) or "else" in (e.get("when") or {})
                   for e in edges if e["from"] == f):
            add(_edge(f, sink))
        elif values:
            add(_edge(f, sink, _cond(_success(nodes[f]["kind"])["field"], values)))
        elif values is None:
            add(_edge(f, sink, {"else": True}))
    nodes[sink]["ends"] = "success"
    return terminals


def _fail_when_leaks(loop, origins, where, sink):
    """on_fail.when 判失败的取值耗尽后节点终结失败，但字段/else 出边仍按输出走：这些出边不得在失败取值上成立。"""
    nodes, edges = loop["nodes"], loop["edges"]
    for n, node in nodes.items():
        fail_when = node.get("retry", {}).get("when")
        if not fail_when or n not in where.index:
            continue
        at = graph.ptr("steps", where.index[n], "on_fail", "when")
        field_, failed = fail_when["field"], _values(fail_when)
        crossed = False  # 已报按别的字段分支时，else 的泄漏是同一个问题，不重复报
        for k, e in enumerate(edges):
            when = e.get("when") or {}
            if e["from"] != n:
                continue
            design = "/after/" in origins[k]
            if "field" in when and when["field"] != field_:
                crossed = True
                yield _error("FAIL_WHEN_LEAK",
                             f"{n} 的 on_fail.when 按 {field_} 判失败，但它到 {where.text(loop, e['to'])} 的出边按 "
                             f"{when['field']} 走：重试耗尽后，失败的输出仍会按 {when['field']} 继续",
                             origins[k] + "/when/field" if design else at,
                             f"让 on_fail.when 与 after.when 用同一个字段（把失败也编进 {when['field']} 的取值，"
                             f"例如约定一个取值表示失败），或去掉 on_fail.when、只让 {n} 自身出错算失败")
            elif "field" in when and _values(when) & failed and not _values(when) <= failed:
                bad = [v for v in when.get("in", [when.get("equals")]) if _value_key(v) in failed]
                yield _error("FAIL_WHEN_OVERLAP",
                             f"{e['to']} 的 after {n} 的 when 含 on_fail.when 判为失败的取值 {_json(bad)}："
                             f"重试耗尽后这些取值仍会走到 {e['to']}",
                             origins[k] + "/when" if design else at,
                             f"把 {_json(bad)} 从这条 after.when 里去掉；失败后要做的事另写一个只含失败取值的 after")
            elif when.get("else") and not crossed:
                covered = set()
                for other in edges:
                    if other["from"] == n and (other.get("when") or {}).get("field") == field_:
                        covered |= _values(other["when"])
                left = [v for v in fail_when.get("in", [fail_when.get("equals")]) if _value_key(v) not in covered]
                if left:
                    label = "发布审批" if sink == "approve" else "本轮收尾关卡"
                    yield _error("FAIL_WHEN_LEAK",
                                 f"{n} 没被分支覆盖的输出都接到{label}；on_fail.when 判为失败的 {field_}={_json(left)} "
                                 f"不在任何分支里，重试耗尽后也会被当成成功送到{label}",
                                 at, f"给 {field_}={_json(left)} 写失败分支（某步 after {n}、when {field_} 取这些值、"
                                     f"ends=failure），或从 on_fail.when 去掉这些取值")


def _too_branchy(loop, where, n, count):
    ups = _reach(loop, n, up=True) | {n}
    sources = []
    for e in loop["edges"]:
        src = e["from"]
        src = src[4:] if src.startswith("ask_") and src not in where.index else src
        if e.get("when") and e["from"] in ups and src in where.index and src not in sources:
            sources.append(src)
    sources.sort(key=where.index.get)
    label = n if n in where.index else (where.generated(n) or (None, n))[1]
    listed = "、".join(sources) or "无"
    return _error("DESIGN_TOO_BRANCHY",
                  f"到 {label} 的条件路径组合已有 {count} 条，超过上限 {_PATH_LIMIT}，无法推导汇合方式；"
                  f"沿途按条件分支的步骤：{listed}",
                  where.node(n),
                  f"减少串联的条件分支：合并 {listed} 中互斥分支的条件，或把部分分支改成顺序步骤后重新提交设计稿")


def compile(spec: Mapping, catalog: Mapping) -> CompileResult:
    """同一份设计、catalog 产生完全相同的骨架与 holes；失败不返回可运行的半成品。"""
    shape = _executors_shape(catalog.get("executors"))
    if shape:
        return CompileResult(errors=shape)
    source, errors = _source(spec)
    if errors:
        return CompileResult(errors=errors)
    programs = {p["node_file"]: p for p in catalog.get("installed", {}).get("programs", [])}
    return _build(source, programs, catalog.get("installed", {}), catalog.get("executors"))


def verify(spec: Mapping, loop: Mapping, executors: Mapping | None = None) -> list[dict]:
    """反向核对结构、agent/judge 的执行者（含 model）与 with 固定的选择，不读 catalog/程序文件。
    backend 的默认模型来自 catalog 清单可精确核对；provider 的默认模型只在 catalog 里，只要求写明。
    model/check 未指定的选择仍是洞。

    with.pool 的步骤按 executors（catalog["executors"] 同形状：{path, pools?, error?}）展开后与 loop 里冻结的
    params.executors 逐项比对；不传 executors 而设计用了池，报 UNKNOWN_POOL（没有池定义就无法核对，不放行）。
    对着 catalog 的核对（模型清单、只读、强度）是 compile 的事，verify 不重复。

    程序可用性及参数类型需另经 compile/catalog 或 programs.check_loop 核验。
    节点顺序不影响核对；边用多重集合比较，重复边仍拒绝。
    """
    shape = _executors_shape(executors)
    if shape:
        return shape
    source, errors = _source(spec)
    if errors:
        return errors
    programs = {s["program"]["node_file"]: {"params_schema": {"type": "object"}}
                for s in source["steps"] if s["kind"] == "program"}
    expected, where = _compile(source, programs, None, executors)
    if expected.errors:
        return expected.errors
    invalid = types.validate("loop", loop)
    if invalid:
        return [_error("LOOP_SCHEMA", e.message, graph.ptr(*e.path), "按 loop.schema.json 修正该字段") for e in invalid]
    errors = [_design_facing(e, where, loop) for e in graph.check(loop)]

    def compare(want, actual, at):
        if _json(want) == _json(actual):
            return
        if isinstance(want, dict) and isinstance(actual, dict):
            for key in sorted(want.keys() | actual.keys()):
                if key not in want or key not in actual:
                    errors.append(_error("DESIGN_MISMATCH", "字段缺失或多出，与设计不符", at + graph.ptr(key), "按设计稿重新编译骨架，只填写 holes"))
                else:
                    compare(want[key], actual[key], at + graph.ptr(key))
        else:
            errors.append(_error("DESIGN_MISMATCH", f"应为 {_json(want)}，实际 {_json(actual)}", at, "按设计稿重新编译骨架，只填写 holes"))

    def structure(value):
        projected = {k: deepcopy(value.get(k)) for k in ("nodes", "edges", "iteration", "boundary", "publish", "vars")}
        projected["edges"] = sorted(_json(e) for e in projected["edges"])
        selections = {s["id"]: s.get("with", {}) for s in source["steps"]}
        for nid, n in projected["nodes"].items():
            n.pop("title", None)
            n.setdefault("join", "all")
            n.setdefault("infra_retries", 1)
            params = n.pop("params", {})
            # 时限（timeout_seconds/idle_timeout_seconds）留在节点上照比：只能来自设计稿的 step.timeout/idle
            fixed = {"gate": ("mode", "reason", "on_warn"), "program": ("node_file", "idempotent"),
                     "model": ("output_schema", "backend", "effort", "web_search"),
                     "agent": ("backend", "model", "write_paths", "effort", "executors", "pool"),
                     "judge": ("backend", "provider", "model", "effort", "executors", "pool")}
            n["params"] = {k: params[k] for k in (*fixed.get(n["kind"], ()), *selections.get(nid, {})) if k in params}
            if n["kind"] == "gate":
                n["params"].setdefault("on_warn", "pass")
            if n["kind"] == "program":
                n["params"].setdefault("idempotent", True)
        if projected["boundary"]:
            projected["boundary"].setdefault("on_violation", "ask")
        if projected["publish"]:
            projected["publish"].setdefault("fast_forward_only", True)
            projected["publish"].setdefault("require_human", True)
        return projected
    want, actual = structure(expected.loop), structure(loop)
    for nid, n in want["nodes"].items():
        if n["params"].get("model") != UNDECIDED:
            continue
        got = actual["nodes"].get(nid, {}).get("params", {}).get("model")
        named = isinstance(got, str) and got and UNDECIDED not in got
        n["params"]["model"] = got if named else "<明确的模型名>"
    compare(want, actual, "")
    return errors


def fill(loop: dict, holes: list[dict], node: str, path: str, value, catalog: Mapping) -> list[dict]:
    """精确洞白名单 + 参数契约；仅校验通过才原子修改内存定义，不读文件。"""
    hole = next((h for h in holes if h["node"] == node and h["path"] == path), None)
    if hole is None:
        return [_error("HOLE_ONLY", "只能填写 holes 中的 (node, path)；改结构请 revise_spec", f"{node}.{path}", "按 holes 列表填写对应字段")]
    if "choices" in hole and value not in hole["choices"]:
        return [_unknown_executor(path.split(".")[-1], value, hole["choices"], f"{node}.{path}")]
    candidate = deepcopy(loop)
    updated_holes = deepcopy(holes)
    cur = candidate["nodes"][node]
    parts = path.split(".")
    for part in parts[:-1]:
        cur = cur[part]
    cur[parts[-1]] = deepcopy(value)
    nd = candidate["nodes"][node]
    if path in {"params.backend", "params.provider", "params.model"}:
        key = parts[-1]
        choices, _ = _executor_choices(nd["kind"], key, nd["params"], catalog.get("installed", {}))
        if value not in choices:
            return [_unknown_executor(key, value, choices, f"{node}.{path}")]
        if key != "model" and "model" in nd["params"]:
            choices, prefill = _executor_choices(nd["kind"], "model", nd["params"], catalog.get("installed", {}))
            model_hole = next((h for h in updated_holes if h["node"] == node and h["path"] == "params.model"), None)
            if model_hole is not None:
                model_hole.update(choices=choices, prefill=prefill)
                if nd["params"]["model"] not in choices:
                    nd["params"]["model"] = prefill
            elif nd["params"]["model"] not in choices:
                return [_unknown_executor("model", nd["params"]["model"], choices, f"{node}.params.model")]
        args_hole = next((h for h in updated_holes if h["node"] == node and h["path"] == "params.args"), None)
        if nd["kind"] == "check" and key == "provider" and args_hole is not None:
            # 换了检查器：参数洞的提示与预填跟着换；还停在旧预填上的值换成新预填（validate 照样按实际检查器核对）
            hint, prefill = check_args_hole(_provider_entry(catalog.get("installed", {}), value))
            if nd["params"].get("args") == args_hole["prefill"]:
                nd["params"]["args"] = deepcopy(prefill)
            args_hole.update(hint=hint, prefill=prefill)
    # 骨架通过 loop schema；这次值必须仍满足该节点参数 schema。
    errors = M.validate(candidate, channels=channel_names(catalog))["errors"]
    if nd["kind"] == "program":
        installed = catalog.get("installed") if isinstance(catalog, Mapping) else None
        entries = (installed or {}).get("programs")
        if not isinstance(entries, list):
            return [_error("CATALOG_MISMATCH", "fill 收到的 catalog 与编译时不是同一份（缺 installed.programs）",
                           f"{node}.{path}", "用编译时同一份 catalog 重新获取 holes 后再填写")]
        entry = next((p for p in entries if p.get("node_file") == nd["params"]["node_file"]), None)
        if entry is None:
            return [_error("PROGRAM_UNAVAILABLE",
                           f"{nd['params']['node_file']} 不在当前 catalog.installed.programs",
                           f"{node}.{path}", "catalog 已变化：按当前 catalog 重新编译并获取新的 holes")]
        if "params_schema" not in entry:
            return [_error("PROGRAM_SCHEMA_MISSING", f"{nd['params']['node_file']} 缺完整 params_schema",
                           f"{node}.{path}", "重新扫描程序目录生成含 params_schema 的 catalog")]
        schema = entry["params_schema"]
        validator = programs.ParamsValidator(schema, registry=types.validator("node")._registry)
        try:
            # 简单对象洞逐字段校验，不让其他尚未填写的占位值挡住本次输入。
            errs = (validator.descend(value, schema["properties"][parts[2]]) if len(parts) == 3
                    else validator.iter_errors(value))
            errors += [_error("PROGRAM_ARGS", e.message, f"{node}.{path}", "按程序 params_schema 填写") for e in errs]
        except Exception as exc:
            errors.append(_error("PROGRAM_ARGS", f"params_schema 无法校验：{exc}", f"{node}.{path}", "修正程序参数 schema"))
    if errors:
        return errors
    loop.clear()
    loop.update(candidate)
    holes[:] = updated_holes
    return []

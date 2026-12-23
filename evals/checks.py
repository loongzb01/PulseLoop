"""评测的确定性断言：期望格式、覆盖关系与无需模型判断的 must。"""
import re
from collections import Counter, defaultdict
from functools import cache
from itertools import product
from pathlib import PurePosixPath

from jsonschema import Draft202012Validator

from pulseloop.kernel import types

# 可创建的节点种类：现行 loop 契约的闭集（kernel.types.Kind，由 contracts 生成），不手抄。
CREATABLE_KINDS = tuple(k.value for k in types.Kind)


def obj(properties):
    return {"type": "object", "properties": properties, "additionalProperties": False}


NUMBER = {"type": "number"}
COUNT = {"type": "integer", "minimum": 0}
RANGE = {"anyOf": [COUNT, obj({"min": COUNT, "max": COUNT})]}
STRINGS = {"type": "array", "items": {"type": "string"}}
EXPECTED = obj({
    "supported": {"type": "boolean"}, "milestone": {"type": "string"}, "why": {"type": "string"},
    "nodes": obj({k: obj({"min": COUNT, "max": COUNT, "human": {"type": "boolean"}})
                  for k in CREATABLE_KINDS}),
    "patterns": obj({k: RANGE for k in ("then", "branch", "branch_field", "retry", "fanout")}),
    "iteration": obj({"max_rounds": RANGE, "metrics": RANGE, "accept": {"const": "present"},
                      **{k + "_includes": STRINGS for k in ("accept", "pause", "exit")}}),
    "boundary": obj({**{k + "_include": STRINGS for k in ("write_paths", "forbid_paths", "commands_forbid", "commands_allow")},
                     "network": {"type": "boolean"}, "human_required_before": STRINGS,
                     "budget": obj({"rounds": COUNT, "tokens": COUNT, "minutes": NUMBER, "cost": NUMBER,
                                    "currency": {"type": "string"}})}),
    "publish": obj({"to": {"type": "string"}, "require_human": {"type": "boolean"}}),
    "vars": {"anyOf": [STRINGS, obj({"min": COUNT, "max": COUNT})]}, "must": STRINGS,
})


def expected_errors(expected):
    return [{"item": "expected." + '.'.join(str(x) for x in e.path), "expected": "已知字段及合法取值",
             "actual": e.message, "ok": False} for e in Draft202012Validator(EXPECTED).iter_errors(expected)]


def covers(want, have):
    w, h = PurePosixPath(want).parts, PurePosixPath(have).parts
    return w[:len(h)] == h


_MISSING = object()
_OUTPUT_LIMIT = 64


def _finite_values(schema):
    if schema is False:
        return ()
    if isinstance(schema, dict):
        if "const" in schema:
            return (schema["const"],)
        if "enum" in schema:
            return schema["enum"]
        if schema.get("type") == "boolean":
            return (False, True)
        if schema.get("type") == "null":
            return (None,)
    return None


def _output_options(schema, sample, conditions, *, read_fields=()):
    """给实际过契约的候选。完备仅表示覆盖调度与模板读取所需的输出差异。"""
    from referencing.exceptions import Unresolvable
    from pulseloop.kernel import template
    from pulseloop.kernel.events import canonical_json
    from pulseloop.kernel.scheduler import cond_holds
    from pulseloop.runtime.support import _schema_validator

    schema = {} if schema is None or schema is True else schema
    finite = _finite_values(schema)
    validator = _schema_validator(schema)
    observed = bool(conditions or read_fields)
    accepted = {}

    def accept(output, check=validator):
        if not isinstance(output, dict):
            return False
        values = []
        context = {"inputs": {"output": output}}
        for field in read_fields:
            ref = f"inputs.output.{field}" if field else "inputs.output"
            try:
                values.append((True, template.resolve(ref, context)))
            except template.TemplateError:
                values.append((False, None))
        key = canonical_json([[cond_holds(cond, output) for cond in conditions], values])
        if key not in accepted:
            if not check.is_valid(output):
                return False
            accepted[key] = output
        return True

    if finite is not None:
        try:
            if accept(sample) and not observed:
                return [sample], True
            members = validator
            if isinstance(schema, dict) and "enum" in schema and "const" not in schema:
                # 直接从 enum 取出的成员已满足该关键字。evolve 保留原根的引用解析上下文。
                # 省略元声明以沿用运行时的校验器类，避免 evolve 改用声明中的旧方言。
                members = validator.evolve(schema={k: v for k, v in schema.items() if k not in ("enum", "$schema")})
            for out in finite:
                if accept(out, members) and not observed:
                    return [out], True
                if len(accepted) > _OUTPUT_LIMIT:
                    return list(accepted.values())[:_OUTPUT_LIMIT], False
            return [accepted[key] for key in sorted(accepted)], True
        except (Unresolvable, re.error):
            return list(accepted.values()), False

    properties = schema.get("properties", {})
    required = set(schema.get("required", ()))
    for field in required:
        leaf = properties.get(field)
        if (isinstance(leaf, dict) and leaf.get("type") in ("integer", "number")
                and "minimum" in leaf and "maximum" in leaf and leaf["minimum"] > leaf["maximum"]):
            return [], True

    seed = dict(sample) if isinstance(sample, dict) else {}
    # 补一个可整份验证的字面量样本。其余正则约束留给样本验证和语义审计。
    for field in required:
        leaf = properties.get(field)
        if isinstance(leaf, dict) and (literal := re.fullmatch(r"\^([\w -]+)\$", leaf.get("pattern", ""))):
            seed[field] = literal[1]

    fields = defaultdict(list)
    complete = not read_fields
    for cond in conditions:
        field = cond["field"]
        if "." in field:
            complete = False
            continue
        fields[field].extend([cond["equals"]] if "equals" in cond else cond["in"])

    choices = []
    for field, compared in fields.items():
        values = _finite_values(properties.get(field))
        if values is None and field not in properties and schema.get("additionalProperties") is False \
                and not schema.get("patternProperties"):
            values = ()
        if values is None:
            values = [*compared, seed.get(field, _MISSING)]
            complete = False
        values = sorted({canonical_json(v): v for v in values if v is not _MISSING}.values(), key=canonical_json)
        choices.append(values if field in required else [_MISSING, *values])

    try:
        accept(sample)
        for i, variant in enumerate(product(*choices)):
            if i == _OUTPUT_LIMIT:
                complete = False
                break
            output = dict(seed)
            for field, value in zip(fields, variant, strict=True):
                if value is _MISSING:
                    output.pop(field, None)
                else:
                    output[field] = value
            if not accept(output):
                # 固定的非路由值也可能使某个组合无效，不能据此排除整类输出。
                complete = False
    except (Unresolvable, re.error):
        complete = False
    return [accepted[key] for key in sorted(accepted)], complete


def _can_dispatch_four(targets, hard_after):
    """硬依赖链上至多派发一个。用二分匹配检查能否将目标覆盖为至多三条链。"""
    to_match = len(targets) - 3
    # 对偏序的可达关系，最少链数等于目标数减最大匹配数。
    follows = {node: hard_after(node) & targets for node in targets}
    before_of, after_of = {}, {}
    for start in follows:
        trail, queue = {}, [start]
        end = None
        for before in queue:
            for after in follows[before] - trail.keys():
                trail[after] = before
                if after not in before_of:
                    end = after
                    break
                queue.append(before_of[after])
            if end is not None:
                break
        while end is not None:
            before = trail[end]
            before_of[end] = before
            end, after_of[before] = after_of.get(before), end
        if len(before_of) >= to_match:
            return False
    return True


def _hard_successors(source, nodes, outgoing, incoming):
    """source 未结算时，all 汇入被一条未结算入边阻塞，any 汇入在所有入边都未结算时也被阻塞。"""
    blocked, queue = {source}, [source]
    waiting = Counter()
    for before in queue:
        for edge in outgoing.get(before, ()):
            after = edge["to"]
            if after in blocked:
                continue
            if nodes[after].get("join") == "any":
                waiting[after] += 1
                if waiting[after] < incoming[after]:
                    continue
            blocked.add(after)
            queue.append(after)
    blocked.remove(source)
    return blocked


def _parallel_in_round(loop, candidates, outgoing, output_schemas, bound_sample):
    """从轮首枚举有合法输出支持的离线轨迹。未覆盖的分支不能作否定证据。"""
    from pulseloop.kernel import driver, events, graph, scheduler, template
    from pulseloop.kernel.state import State, reduce
    from pulseloop.services.common import resolve_vars
    from pulseloop.services.simulate import ZERO, _fake_output, _result

    nodes = loop["nodes"]
    branch = "main"
    context = {"run_id": "eval-fanout", "ts": "2026-01-01T00:00:00Z", "round": 1, "branch": branch}
    values, missing = resolve_vars(loop, {})
    values.update({e["at"].rsplit("/", 1)[-1]: f"<{e['at'].rsplit('/', 1)[-1]}>" for e in missing})

    def add(state, event):
        return reduce(state, {**event, "seq": state.last_seq + 1}, loop=loop)

    first = add(State(), events.run_started(**context, loop_name=loop.get("name", "eval"),
                                             loop_digest=events.digest(loop), vars=values,
                                             workspace="/workspace", baseline_commit=ZERO))
    first = add(first, events.round_started(**context, base_commit=ZERO, base_tree=ZERO))
    fields_read = defaultdict(set)
    for node in nodes.values():
        for _, text in graph._strings(node.get("params", {}), ""):
            for ref in graph.TEMPLATE.findall(text):
                if ref.startswith("inputs."):
                    source, _, field = ref.removeprefix("inputs.").partition(".")
                    fields_read[source].add(field)

    @cache
    def outputs_for(nid):
        node = nodes[nid]
        kind, params = node["kind"], node.get("params") or {}
        conditions = [e["when"] for e in outgoing.get(nid, ()) if "field" in e.get("when", {})]
        retry_when = node.get("retry", {}).get("when", {})
        if "field" in retry_when:
            conditions.append(retry_when)
        if "node_file" in params and kind == "program" and nid not in output_schemas:
            return [], False
        schema = output_schemas.get(nid, params.get("output_schema"))
        sample = bound_sample(nid) if bound_sample is not None and nid in output_schemas else _fake_output(kind, schema)[0]
        if kind in ("program", "model"):
            options, complete = _output_options(schema, sample, conditions, read_fields=sorted(fields_read[nid]))
            return options, complete and not any(e.get("when", {}).get("on_failure") for e in outgoing.get(nid, ()))
        # check/judge 的其他判决也会改变派发。其它固定形状仅在字段不参与时可合并。
        return [sample], kind not in ("check", "judge") and not conditions and not fields_read[nid]

    # 同一计划的 ready 全批按离线模拟顺序消费，下一轮 plan 仍由内核给出。
    pending = [(first, ())]
    incomplete = False
    for _ in range(_OUTPUT_LIMIT * (10 * len(nodes) + 10)):
        if not pending:
            break
        state, batch = pending.pop()
        if batch:
            item, *rest = batch
            node = nodes[item.node]
            kind, params = node["kind"], node.get("params") or {}
            try:
                template.expand(params, {"vars": values, "inputs": item.inputs,
                                         "workspace": "/workspace", "run_dir": "/"})
            except template.TemplateError:
                incomplete = True
                continue
            if kind == "gate":
                output = scheduler.gate_output(loop, state, item.node)
                outputs, complete = ([], False) if output is None else ([output], True)
            else:
                outputs, complete = outputs_for(item.node)
            incomplete |= not complete
            if outputs:
                started = add(state, events.node_started(**context, node=item.node, attempt=item.attempt,
                                                           input_digest=events.digest([item.node, item.attempt])))
                room = _OUTPUT_LIMIT - len(pending)
                incomplete |= len(outputs) > room
                for output in reversed(outputs[:room]):
                    result = _result(item.node, kind, item.attempt, context["ts"], output, params)
                    pending.append((add(started, events.node_finished(**context, result=result)), rest))
            continue
        try:
            plan = scheduler.plan(loop, state)
        except template.TemplateError:
            incomplete = True
            continue
        except ValueError:
            return False  # 非法图（如成环）无法调度。
        if plan.round_outcome is not None:
            continue
        ready = {item.node for item in plan.ready}
        matching = [source for source, targets in candidates.items() if len(ready & targets) >= 4]
        if matching:
            view = scheduler._View(loop, state, branch)
            if any(view.taken({"from": source}) is True for source in matching):
                return True

        for skip in plan.skip:
            attempt = (state.node(skip.node) or {}).get("attempts", 0)
            state = add(state, events.node_skipped(**context, node=skip.node, attempt=max(1, attempt)))
        if plan.pause is not None:
            incomplete = True  # 当前只取与默认 simulate 相同的获批路径。
            state = add(state, driver.pause_event(plan.pause, run_id=context["run_id"], ts=context["ts"],
                                                  round=context["round"], after_seq=state.last_seq))
            seq = state.last_seq
            state = add(state, events.human_action(**context, after_seq=seq, action="approve", by="eval", pause_seq=seq))
            state = add(state, events.resumed(**context, pause_seq=seq))
        for retry in plan.retry:
            attempt = state.node(retry.target)["attempts"]
            state = add(state, events.retry_scheduled(**context, node=retry.target, attempt=attempt,
                                                       trigger=retry.trigger, remaining=retry.remaining))
        if plan.skip or plan.pause or plan.retry or plan.ready:
            pending.append((state, plan.ready))
        else:
            incomplete = True
    return None if pending or incomplete else False


def deterministic(loop, assertion, **inputs):
    """返回 bool，无法仅凭定义确定的语义断言返回 None，继续交审计模型。"""
    return deterministic_checks(loop, (assertion,), **inputs)[assertion]


def deterministic_checks(loop, assertions, *, output_schemas=None, bound_sample=None):
    """同一份定义的断言按需共用出边索引。"""
    @cache
    def outgoing():
        indexed = defaultdict(list)
        for edge in loop.get("edges", []):
            indexed[edge["from"]].append(edge)
        return indexed

    return {assertion: _deterministic(loop, assertion, outgoing, output_schemas or {}, bound_sample)
            for assertion in assertions}


def _deterministic(loop, assertion, outgoing, output_schemas, bound_sample):
    nodes, edges = loop.get("nodes", {}), loop.get("edges", [])
    ids = lambda kind: {i for i, n in nodes.items() if n["kind"] == kind}

    def descendants(start, success=False):
        adjacent = outgoing()
        seen, todo = {start}, [start]
        while todo:
            a = todo.pop()
            for e in adjacent.get(a, ()):
                when = e.get("when", {})
                if success and (when.get("on_failure") or when.get("else") or (
                        when.get("field") in ("status", "verdict") and
                        when.get("equals") not in ("pass", "warn") and
                        not set(when.get("in", [])) & {"pass", "warn"})):
                    continue
                target = e["to"]
                if target not in seen:
                    seen.add(target)
                    todo.append(target)
        seen.remove(start)
        return seen

    def program_ids(stem):
        return {i for i, n in nodes.items() if n["kind"] == "program"
                and PurePosixPath(n.get("params", {}).get("node_file", "")).name == stem + ".node.yaml"}

    if assertion == "agent 节点或它后面的 check/judge 有 retry 回到 agent":
        return any(n.get("retry", {}).get("from") in ids("agent")
                   and n["kind"] in ("agent", "check", "judge")
                   and (i == n["retry"]["from"] or i in descendants(n["retry"]["from"]))
                   for i, n in nodes.items())
    if assertion == "judge 在 check 之后":
        return bool(ids("judge")) and all(any(j in descendants(c) for c in ids("check")) for j in ids("judge"))
    if assertion == "有一个 mode=human 的 gate 在成功路径上，它之后最多只剩 notify 节点":
        # 入边必须容许 pass；成功收尾（显式 success 或隐式终点）须在这个 gate 下游。
        for g in ids("gate"):
            if nodes[g].get("params", {}).get("mode") != "human":
                continue
            incoming = [e for e in edges if e["to"] == g]
            success_in = not incoming or any(not e.get("when") or (
                e["when"].get("field") in ("status", "verdict") and
                (e["when"].get("equals") == "pass" or "pass" in e["when"].get("in", []))) for e in incoming)
            tail = descendants(g, success=True)
            terminals = [i for i in tail | {g} if i not in outgoing()]
            if success_in and all(nodes[i]["kind"] == "notify" for i in tail) and terminals and all(
                    nodes[i].get("ends") != "failure" for i in terminals):
                return True
        return False
    if assertion == "有顶层 publish 且 require_human 不为 false（描述说合并前要人确认）":
        return bool(loop.get("publish")) and loop["publish"].get("require_human", True) is True
    if assertion == "branch_field 用 found 字段":
        return any(e.get("when", {}).get("field") == "found" for e in edges)
    if assertion == "精定位那一步的 retry 带 when found=false，from 是裁剪那一步":
        fine, crop = program_ids("ground_fine"), program_ids("crop")
        return bool(fine) and all(nodes[f].get("retry", {}).get("from") in crop and
            nodes[f]["retry"].get("when") == {"field": "found", "equals": False} for f in fine)
    if assertion in ("粗定位 miss 时 not_found 真正执行且成功返回 found=false",
                      "精定位重试耗尽后 not_found 真正执行且成功返回 found=false，不输出成功坐标",
                      "review 连续 block 耗尽后不得到达 publish"):
        return None  # run_eval 用模拟事件与离线收尾程序验证，不以 ends=failure 代替执行证据。
    if assertion == "没有任何人工门禁":
        return not any(nodes[g].get("params", {}).get("mode") == "human" for g in ids("gate"))
    if assertion == "agent 的 retry.max 是 3":
        return bool(ids("agent")) and all(nodes[a].get("retry", {}).get("max") == 3 for a in ids("agent"))
    if assertion == "Mathlib 在 forbid_paths":
        return any(covers("Mathlib", p) for p in loop.get("boundary", {}).get("forbid_paths", []))
    if assertion == "sim.py 在 forbid_paths 或不在 write_paths":
        b = loop.get("boundary", {})
        return any(covers("sim.py", p) for p in b.get("forbid_paths", [])) or (
            "write_paths" in b and not any(covers("sim.py", p) for p in b["write_paths"]))
    if assertion == "metrics 含 yield 和 cycle_rate":
        return {"yield", "cycle_rate"} <= {m["name"] for m in loop.get("iteration", {}).get("metrics", [])}
    if assertion == "四个分析 model 并行":
        models = ids("model")
        adjacent = outgoing()
        candidates = {}
        for source, branches in adjacent.items():
            targets = {e["to"] for e in branches if "when" not in e} & models
            if len(targets) >= 4:
                candidates[source] = targets
        if not candidates:
            return False
        incoming = Counter(e["to"] for branches in adjacent.values() for e in branches)
        hard_after = cache(lambda node: _hard_successors(node, nodes, adjacent, incoming))
        possible = {source: targets for source, targets in candidates.items() if _can_dispatch_four(targets, hard_after)}
        return _parallel_in_round(loop, possible, adjacent, output_schemas, bound_sample) if possible else False
    if assertion == "五个 check 汇入一个 all_pass gate":
        return any(nodes[g].get("params", {}).get("mode", "all_pass") == "all_pass" and
                   len({e["from"] for e in edges if e["to"] == g} & ids("check")) >= 5 for g in ids("gate"))
    if assertion == "gate pass 才 notify":
        incoming = [e for e in edges if e["to"] in ids("notify")]
        return bool(incoming) and all(e["from"] in ids("gate") and
            e.get("when", {}).get("field") == "verdict" and (
                e["when"].get("equals") == "pass" or e["when"].get("in") == ["pass"]) for e in incoming)
    if assertion == "model 节点都有 output_schema":
        return bool(ids("model")) and all("output_schema" in nodes[m].get("params", {}) for m in ids("model"))
    return None

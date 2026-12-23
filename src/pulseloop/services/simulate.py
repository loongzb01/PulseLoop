"""simulate：不调模型、不跑程序，按 scheduler.plan 走一遍结构。假成功结果按种类形状给（check/judge pass、gate 内核算、
human gate 视为批准、program/model 给 output_schema 最小实例），事件只在内存折叠；记录路径、暂停点、到不了的节点、每轮 outcome。
轮末与真跑同一套裁定（rounds.py）：evaluate_accept 定接纳，再 driver.decide；exit/budget/pause/review_every/restart/
select=ask 产生的暂停、新支线与终态都进 pauses 和 status。iteration 用户程序不执行：只把这一条规则当作中性返回
（accept 不接纳，其余 continue）记 rule_evaluated 与 problems，其余规则照判。"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Mapping

from jsonschema import Draft202012Validator

from pulseloop.kernel import driver, graph, scheduler, template
from pulseloop.kernel import types as T
from pulseloop.kernel import executors as X
from pulseloop.kernel import events as E
from pulseloop.kernel.events import PAUSE_REASON_LABEL, digest
from pulseloop.kernel.state import ReduceError, State, reduce, run_totals, thaw
from pulseloop.runtime.nodes.program import load_node
from pulseloop.runtime.support import RuntimeFailure, object_output

from . import executor_run
from .common import Outcome, call_hook, make_clock, read_loop, resolve_vars
from .rounds import ROUND_OPTIONS, best_round, select_options

SIM_ROUNDS = 10  # rounds=None（CLI/MCP/TUI 入口）时最多模拟到这么多轮
# 同一个 answer 在不同暂停上的含义：节点暂停的选项是 approve/reject/stop，轮间暂停是 continue/restart/stop
NODE_ANSWER = {"approve": "approve", "reject": "reject", "stop": "stop", "continue": "approve", "restart": "approve"}
ROUND_ANSWER = {"approve": "continue", "reject": "continue", "stop": "stop", "continue": "continue", "restart": "restart"}
# 模拟里不执行的 iteration 用户程序按槽位给的中性返回（形状过 user_program_returns）
SKIPPED = {"accept": ({"accept": False}, "按不接纳处理"), "restart_from": ({"restart_from": "best"}, "按 best 处理")}
FAIL = "fail"   # outputs 里写 "fail" 表示这次尝试 node_failed
QUOTA = "quota_exhausted"   # 写 "quota_exhausted" 表示这次尝试因额度用完失败（带 executors 的节点会换下一个候选）
ZERO = "0" * 40
FAKE = {"agent": {"summary": "（模拟）", "changed_files": [], "session_id": "simulate"},
        "check": {"status": "pass", "findings": []}, "judge": {"verdict": "pass", "reasons": []},
        "notify": {"delivered": True, "channel": "simulate"}}

def minimal(schema: Any) -> Any:
    """JSON Schema 的最小实例：只填 required，标量取零值。看不懂的叶子给 None。
    A-02：遵守能确定的约束——const、enum、type、required、minimum/maximum（含 exclusive）、multipleOf、
    minLength/maxLength、minItems；anyOf/oneOf 取第一个自身成立的分支。是否真合法由调用方用整个 schema 再核一遍（sample）。"""
    if not isinstance(schema, Mapping):
        return None
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][0]
    if "default" in schema and _valid(schema["default"], schema):
        return schema["default"]
    for key in ("anyOf", "oneOf"):
        for alt in schema.get(key) or []:
            merged = {**{k: v for k, v in schema.items() if k not in ("anyOf", "oneOf")}, **alt} if isinstance(alt, Mapping) else alt
            got = minimal(merged)
            if _valid(got, merged):
                return got
    t = schema.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), t[0] if t else None)
    if t == "object" or (t is None and ("properties" in schema or "required" in schema)):
        props = schema.get("properties") or {}
        return {k: minimal(props.get(k, {})) for k in schema.get("required", [])}
    if t in ("integer", "number"):
        return _number(schema, t == "integer")
    if t == "string":
        return "x" * schema.get("minLength", 0)
    if t == "array":
        return [minimal(schema.get("items") or {}) for _ in range(schema.get("minItems", 0))]
    return {"boolean": False, "null": None}.get(t)


def _number(schema: Mapping, integer: bool):
    """离 0 最近、过这个叶子 schema 的数：候选是 0、各边界及其内侧一步、按 multipleOf 对齐后的值；都不过给第一个候选，
    交给整体核对判不合法。"""
    import math
    step = schema.get("multipleOf")
    cands: list = [0]
    for key, inward in (("minimum", 0), ("maximum", 0), ("exclusiveMinimum", 1), ("exclusiveMaximum", -1)):
        bound = schema.get(key)
        if isinstance(bound, (int, float)) and not isinstance(bound, bool):
            cands += [bound] if not inward else [bound + inward * d for d in (step or 1, 0.5, 1e-6)]
    if step:
        cands += [f(c / step) * step for c in list(cands) for f in (math.ceil, math.floor)]
    if integer:
        cands = [int(f(c)) for c in cands for f in (math.ceil, math.floor)]
    cands.sort(key=abs)
    return next((c for c in cands if _valid(c, schema)), cands[0])


def _valid(value: Any, schema: Any) -> bool:
    try:
        return Draft202012Validator(schema).is_valid(value)
    except Exception:   # schema 本身坏了：当作构造不出样本
        return False


def sample(schema: Any) -> tuple[Any, bool]:
    """(样本, 是否合法)：minimal 构造后用整个 schema 再核一遍；构造不出合法样本时第二项为 False（A-02）。"""
    got = minimal(schema)
    return got, isinstance(got, dict) and _valid(got, schema)

async def _output_schema(nd: Mapping, program_dir: Path | None):
    params = nd.get("params") or {}
    if nd["kind"] == "program" and "node_file" in params:
        ref = Path(params["node_file"])
        if not ref.is_absolute():
            if program_dir is None:
                raise ValueError(f"未验证程序 {str(ref)!r}：相对 node_file 没有程序目录")
            ref = program_dir / ref
        try:
            return (await load_node(ref))["output_schema"]
        except (OSError, ValueError, RuntimeFailure, TypeError, KeyError) as e:
            raise ValueError(f"读不到程序定义 {str(ref)!r}：{e}") from e
    return params.get("output_schema")


def _fake_output(kind: str, schema: Any) -> tuple[dict, bool]:
    """(假输出, 是否合法)。program/model 按 output_schema 造样本；造不出合法的返回占位 {} 或尽力而为的对象与 False。"""
    if kind in FAKE:
        return dict(FAKE[kind]), True
    if schema is None:
        return {}, True
    out, ok = sample(schema)
    return (out if isinstance(out, dict) else {}), ok


def _contract_errors(r: Mapping) -> str | None:
    """A-09：按节点种类的结果契约核对一份 ok 结果（check 是 CheckerResult，judge/gate/agent/notify 是各自的 out_ 形状），
    与真跑进 node_finished 前的口径相同；不合返回一句话。program/model 的 output_schema 由 object_output 另核。"""
    if r.get("status") != "ok":
        return None
    errors = T.validate("checker", r["output"]) if r["kind"] == "check" else T.validate("result", r)
    if not errors:
        return None
    contract = "checker" if r["kind"] == "check" else f"{r['kind']} 结果"
    return f"{r['node']} 的输出不符合 {contract} 契约：" + "；".join(
        f"/{'/'.join(map(str, e.absolute_path))} {e.message}" for e in errors[:3])

def _result(node: str, kind: str, attempt: int, ts: str, output: Any, params: Mapping | None = None) -> dict:
    r: dict = {"schema": "pulseloop.result/2", "node": node, "kind": kind, "attempt": attempt, "started_at": ts,
               "finished_at": ts, "input_digest": digest([node, attempt])}
    if output == FAIL:
        r.update(status="failed", error={"kind": "exit_code", "message": "（模拟失败）"})
    elif output == QUOTA:
        r.update(status="failed", error={"kind": "quota_exhausted", "message": "（模拟额度用完）"})
    else:
        r.update(status="ok", output=output, output_digest=digest(output))
        if kind in ("agent", "program", "check"):
            r["workspace"] = {"tree_before": ZERO, "tree_after": ZERO}
    if kind in ("agent", "model", "judge"):
        r["call"] = {"provider": "simulate", "model": "", "temperature": None, "prompt_digest": digest(node)}
        search = (params or {}).get("web_search")
        if kind == "model" and isinstance(search, Mapping):   # 开了联网搜索的步骤：模拟不调模型，痕迹为空
            r["call"]["web_search"] = {**({"max_calls": search["max_calls"]} if "max_calls" in search else {}),
                                       "calls": 0, "actions": [], "cited": []}
    return r

async def simulate(source: str | Path | Mapping, *, outputs: Mapping | None = None, answer: str | None = "approve",
                   rounds: int | None = 1, clock: Callable | None = None, hooks: Any = None,
                   program_dir: Path | None = None,
                   executors: str | Path | Mapping | None = None, ledger: str | Path | list | None = None,
                   quota_probe: Callable | None = None) -> Outcome:
    """outputs：{node: 输出 或 [每次尝试的输出]} 覆盖假结果，可写 "fail"。
    program_dir：外置程序的目录，缺省使用 loop 文件所在目录。相对引用缺少目录或定义读不到时，
    在 problems 与对应路径标记未验证；按调用方输出或占位值继续探索。
    rounds：最多走几轮（轮间 decide 可提前停）；None 表示走到 iteration.max_rounds，最多 SIM_ROUNDS 轮。
    没走到 max_rounds 就截断时 data.truncated 记两者，run_finished.reason 写明只模拟到第几轮。
    answer：所有人工暂停的同一个回答，None 遇暂停就停。节点暂停（人工 gate、拿不准）按 NODE_ANSWER 映射，
    轮间暂停按 ROUND_ANSWER，选支线时 stop 停、其余选前沿第一条；不认识的回答返回 invalid（BAD_ANSWER）。
    executors / ledger：loop 带执行者池时的假配置（路径或配置）与假账本（条目列表，或只读进内存的账本路径；
    缺省空账本，从不碰真账本、也不写任何文件）。选择、记账、额度用完后的换人与真跑同一套（executor_run），
    outputs 里写 "quota_exhausted" 模拟额度用完；候选全不可用时记 pause(budget_exceeded) 并以 paused 收尾——
    模拟里时间不会流逝，没有人能等到恢复。quota_probe：注入的假 quota_status 加载器（(backend 名) → 实例），
    缺省 None 表示模拟不做任何 /usage 探测（绝不真实探测）。"""
    loop, loop_dir, errors = read_loop(source)
    if errors:
        return Outcome("invalid", errors=errors)
    if answer is not None and answer not in NODE_ANSWER:
        return _bad_answer(f"answer 只能是 {'/'.join(NODE_ANSWER)} 或 None，收到 {answer!r}")
    if outputs is not None:
        if not isinstance(outputs, Mapping):
            return Outcome("invalid", errors=[{"code": "BAD_ARGS", "message": "outputs 必须是对象", "at": "outputs", "fix": ""}])
        for node_name, given in outputs.items():
            if isinstance(given, list) and not given:
                return Outcome("invalid", errors=[{
                    "code": "BAD_ARGS",
                    "message": f"outputs.{node_name} 的尝试输出列表不能为空",
                    "at": f"outputs/{node_name}",
                    "fix": "",
                }])
    config, errors = executor_run.preflight(loop, executors)
    if errors:
        return Outcome("invalid", errors=errors)
    clock, outputs = make_clock(clock), outputs or {}
    picker = None
    if config is not None:
        mem = list(ledger) if isinstance(ledger, list) else []
        if isinstance(ledger, (str, Path)):
            from pulseloop.runtime import ledger_io
            mem = list((await ledger_io.read_entries(ledger)).entries)
        picker = executor_run.Picker(config, ledger=mem, clock=clock, probe_backend=quota_probe)
    max_rounds = (loop.get("iteration") or {}).get("max_rounds", 1)
    limit = min(max_rounds, SIM_ROUNDS) if rounds is None else rounds
    values, missing = resolve_vars(loop, {})
    values.update({e["at"].rsplit("/", 1)[-1]: f"<{e['at'].rsplit('/', 1)[-1]}>" for e in missing})
    box = {"s": State(), "events": []}
    path, pauses, outcomes, problems = [], [], [], []

    async def add(ev: dict) -> int:
        ev = {**ev, "seq": box["s"].last_seq + 1}
        box["s"] = reduce(box["s"], ev, loop=loop)
        box["events"].append(ev)
        await call_hook(hooks, "on_event", ev, box["s"])
        return ev["seq"]

    c = lambda rnd, branch="main": {"run_id": "simulate", "ts": clock(), "round": rnd, "branch": branch}

    async def programs(fn: Callable, rnd: int, branch: str):
        """同 rounds._programs：判定程序不执行，按 SKIPPED 的中性返回记 rule_evaluated，只跳过这一条规则。"""
        rec = box["s"].round_record(rnd, branch)
        results = {r["key"]: thaw(r["output"]) for r in rec["rules"] if not r["invalidated"]}
        while True:
            value = fn(results)
            if not isinstance(value, list):
                return value
            if not value or value[0].key in results:
                raise RuntimeError("模拟中的用户程序请求没有收敛")
            key = value[0].key
            parts = key.strip("/").split("/")
            slot = ("restart_from" if parts[2:3] == ["from"] else "restart") if parts[1] == "restart" else parts[1]
            output, meaning = SKIPPED.get(slot, ({"decision": "continue"}, "按 continue 处理"))
            output = {**output, "reason": f"模拟不执行用户程序，{meaning}"}
            await add(E.rule_evaluated(**c(rnd, branch), after_seq=box["s"].last_seq, slot=slot, key=key, output=output))
            results[key] = output
            if not any(p.get("program") == key for p in problems):
                what = "接纳程序" if slot == "accept" else "轮间判定程序"
                problems.append({"node": None, "attempt": None, "program": key,
                                 "message": f"{what} {key} 不在模拟中执行，{meaning}"})

    async def restart(origin: str, rnd: int, last: str) -> str:
        """同 rounds._restart：先用还没跑过的前沿支线，否则新建；其余支线剪掉。"""
        s = box["s"]
        fresh = [b for b in s.frontier if not any(r["branch"] == b for r in s.rounds)]
        new = fresh[0] if fresh else f"b{len(s.frontier) + len(s.pruned) + 1}"
        if not fresh:
            best = (best_round(loop, s.rounds) or {}).get("commit") or ZERO   # 与真跑同一个"最优"（rounds.best_round）
            commit = best if origin == "best" else origin if re.fullmatch(r"[0-9a-f]{40}", origin) else ZERO
            await add(E.branch_created(**c(rnd, new), from_branch=last, commit=commit, from_round=rnd))
        for b in list(box["s"].frontier):
            if b != new:
                await add(E.branch_pruned(**c(rnd, b)))
        return new

    precondition = ((loop.get("iteration") or {}).get("reentry") or {}).get("precondition")

    async def reentry(rnd: int, branch: str, base: str) -> str | None:
        """D-10，同 rounds._reentry：第 2 轮起开轮前对重入条件做假判定，记在上一轮的 rule_evaluated；没通过返回终态原因。
        outputs 给了这个 check 就按它（列表取第 1 项，真跑的重入检查总是第 1 次尝试；列表多于一项时 problems 里
        说明"重入判定只用第 1 项"，T7），同样过 CheckerResult 契约；没给按通过处理，problems 里标"未验证"。"""
        last, ts = box["s"].rounds[-1], clock()
        given = outputs.get(precondition)
        if given is None:
            r = _result(precondition, "check", 1, ts, dict(FAKE["check"]))
            _note_unverified(problems, precondition, f"重入条件 {precondition} 在模拟中没有给输出，按通过处理（未验证）；"
                                                     "要模拟没通过，用 outputs 给它 \"fail\" 或 status=fail 的检查结果")
        else:
            if isinstance(given, list) and len(given) > 1:
                # T7（N 线裁定 2 选 A）：真跑的重入检查总是第 1 次尝试，后续项在这里用不上；如实说出来，不改结论
                _note_unverified(problems, precondition, f"重入条件 {precondition} 的 outputs 给了 {len(given)} 项："
                                                         "重入判定只用第 1 项，未验证列表后续项")
            r = _result(precondition, "check", 1, ts, (given if isinstance(given, list) else [given])[0])
            if bad := _contract_errors(r):
                problems.append({"node": precondition, "attempt": None, "message": bad})
                r = {**_result(precondition, "check", 1, ts, FAIL), "error": {"kind": "invalid_output", "message": bad}}
        passed = r["status"] == "ok" and r["output"]["status"] != "fail"
        identity = {"node": precondition, "branch": branch, "round": rnd, "base": base}
        await add(E.rule_evaluated(**c(last["round"], last["branch"]), after_seq=box["s"].last_seq, slot="decide",
                                   key="/iteration/reentry/precondition", output={**identity, "passed": passed, "result": r}))
        path.append({"step": "reentry", "node": precondition, "passed": passed, **({"unverified": True} if given is None else {})})
        if passed:
            return None
        why = (r.get("error") or {}).get("message") or (r.get("output") or {}).get("status", "fail")
        return f"reentry.precondition {precondition} 未通过：{why}；第 {rnd} 轮未开始"

    await add(E.run_started(run_id="simulate", ts=clock(), loop_name=loop["name"], loop_digest=digest(loop),
                            vars=values, workspace="(simulate)/workspace", baseline_commit=ZERO))
    status, stop, truncated, forced = None, None, False, None
    branch, parent, rnd = "main", None, 0
    try:
        while True:
            rnd += 1
            base = _branch_base(box["s"], branch)   # D-11：同 rounds._branch_base，restart 新支线从所选支线的提交开始
            if rnd > 1 and precondition is not None and (why := await reentry(rnd, branch, base)) is not None:
                stop, forced = "unrecoverable", ("failure", why)   # 同真跑：不开这一轮，整个运行失败收尾
                rnd -= 1
                break
            await add(E.round_started(**c(rnd, branch), base_commit=base, base_tree=ZERO, parent_round=parent))
            outcome = await _round(loop, program_dir or loop_dir, box, add, c(rnd, branch), outputs, answer, path, pauses, problems, picker)
            if outcome is None:
                status = "paused"
                break
            if outcome == "stop":
                stop = "human"
                break
            outcomes.append({"round": rnd, "outcome": outcome})
            # 轮末与真跑同一裁定：evaluate_accept → round_finished → 发布 → prune → decide
            metrics = driver.collect_metrics(loop, box["s"], branch)
            accepted, by, _ = await programs(lambda r: driver.evaluate_accept(
                loop, box["s"], metrics, r, outcome=outcome, branch=branch, now=clock()), rnd, branch)
            plan = scheduler.plan(loop, box["s"], branch=branch)
            commit = f"{rnd:040x}" if accepted else None
            await add(E.round_finished(**c(rnd, branch), outcome=outcome, tree=ZERO, accepted=accepted,
                                       accepted_by=by if accepted else "none", commit=commit, metrics=metrics or None,
                                       ended_by=plan.ended_by if plan.round_outcome == outcome else None))
            if accepted and loop.get("publish"):
                ev = E.published(**c(rnd, branch), to=loop["publish"]["to"], source=commit, commit=commit, previous=ZERO)
                try:
                    await add(ev)
                    path.append({"step": "publish", "to": loop["publish"]["to"]})
                except ReduceError as e:
                    problems.append({"node": None, "attempt": None, "message": f"发布会被拒绝：{e}"})
            for b in driver.prune(loop, box["s"]):
                await add(E.branch_pruned(**c(rnd, b)))
            dec = await programs(lambda r: driver.decide(
                loop, box["s"], box["s"].round_record(rnd, branch), r, now=clock()), rnd, branch)
            await add(dec.event(run_id="simulate", ts=clock(), round=rnd, branch=branch))
            path.append({"step": "decision", "action": dec.action, "reason": dec.reason})
            action, origin = dec.action, dec.restart_from
            if action == "pause":
                prompt = dec.reason or f"{PAUSE_REASON_LABEL[dec.pause_reason]}，等人决定下一步"
                pauses.append({"reason": dec.pause_reason, "node": None, "prompt": prompt})
                path.append({"step": "pause", "node": None, "reason": dec.pause_reason})
                seq = await add(E.paused(**c(rnd, branch), after_seq=box["s"].last_seq, reason=dec.pause_reason,
                                         prompt=prompt, options=ROUND_OPTIONS))
                if answer is None:
                    status = "paused"
                    break
                action, origin = ROUND_ANSWER[answer], "best"
                await add(E.human_action(**c(rnd, branch), after_seq=seq, action=action, by="simulate", pause_seq=seq,
                                         restart_from=origin if action == "restart" else None))
                if action == "stop":
                    stop = "human"
                    break
                await add(E.resumed(**c(rnd, branch), pause_seq=seq))
            if action == "stop":
                stop = dec.stop_reason
                break
            if action == "restart":
                branch, parent = await restart(origin or "best", rnd, branch), None
            else:  # continue：前沿选择（select=ask 以 select_frontier 暂停等人）
                sel = driver.select_frontier(loop, box["s"])
                if sel == "ask":
                    frontier = list(box["s"].frontier)
                    pauses.append({"reason": "select_frontier", "node": None, "prompt": "下一轮从哪条支线继续"})
                    path.append({"step": "pause", "node": None, "reason": "select_frontier"})
                    seq = await add(E.paused(**c(rnd, branch), after_seq=box["s"].last_seq, reason="select_frontier",
                                             prompt="下一轮从哪条支线继续", options=select_options(frontier),
                                             frontier=frontier))
                    if answer is None:
                        status = "paused"
                        break
                    if ROUND_ANSWER[answer] == "stop":
                        await add(E.human_action(**c(rnd, branch), after_seq=seq, action="stop", by="simulate",
                                                 pause_seq=seq))
                        stop = "human"
                        break
                    sel = frontier[:1]
                    await add(E.human_action(**c(rnd, branch), after_seq=seq, action="select", by="simulate",
                                             pause_seq=seq, selection=sel))
                    await add(E.resumed(**c(rnd, branch), pause_seq=seq))
                if not sel:
                    stop = "no_progress"
                    break
                branch = sel[0]
                parent = next((r["round"] for r in reversed(box["s"].rounds) if r["branch"] == branch), None)
            if rnd >= limit:
                truncated = True
                break
    except _BadAnswer as e:
        return _bad_answer(str(e))
    stop_reason = reason = None
    if status != "paused":  # 模拟终态同 rounds._finish_run；设计态不显示"运行中"
        s = box["s"]
        last = s.rounds[-1] if s.rounds else None
        stop_reason = stop or "rounds"
        status, why = driver.conclusion(loop, s, stop_reason) if forced is None else forced
        if stop_reason != "human" and any("program" not in p and not p.get("unverified") for p in problems):
            status, why = "failure", why if forced is not None else None
        result = None
        if last is not None and last.get("ended_by") is not None:
            outs = scheduler.current_outputs(loop, s, last["branch"])
            result = thaw(outs[last["ended_by"]]) if last["ended_by"] in outs else None
        # conclusion 的话在前、截断说明在后：because 按"原因名："开头的那段去重，返回给调用方的 reason 与日志同一串
        reason = "；".join(x for x in (why, f"模拟只走到第 {rnd} 轮（max_rounds={max_rounds}），之后没有模拟" if truncated
                                      else None) if x) or None
        await add(E.run_finished(**c(last["round"] if last else 1, last["branch"] if last else branch), status=status,
                                 stop_reason=stop_reason, totals=run_totals(s), outcome=result, reason=reason))
    s = box["s"]
    ran = {step["node"] for step in path if step["step"] == "run"}
    never = sorted((set(loop["nodes"]) - ran) | set(graph.unreachable(loop)))
    last_branch = next((r["branch"] for r in reversed(s.rounds) if r["round"] == outcomes[-1]["round"]), "main") \
        if outcomes else "main"
    return Outcome(status, stop_reason=stop_reason, reason=reason, pause=thaw(s.pause), data={
        "path": path, "pauses": pauses, "never_reached": never, "rounds": outcomes, "events": s.last_seq,
        "problems": problems, "stop_reason": stop_reason,
        "truncated": {"rounds": rnd, "max_rounds": max_rounds} if truncated else None,
        "metrics": driver.collect_metrics(loop, s, last_branch) if outcomes else {}})


def _branch_base(s: State, branch: str) -> str:
    """同 rounds.Rounds._branch_base（纯函数版）：支线最近被接纳的提交；没有就是它创建时的提交；main 是 run 的基线。"""
    return next((r["commit"] for r in reversed(s.rounds) if r["branch"] == branch and r["accepted"]),
                (s.branches.get(branch) or {}).get("created_commit") or s.run["baseline_commit"])


def _note_unverified(problems: list, node: str, message: str) -> None:
    """记一条"未验证"（同一节点只记一次）：模拟按通过/占位继续，不把它当失败（不影响终态）。"""
    if not any(p.get("node") == node and p.get("unverified") for p in problems):
        problems.append({"node": node, "attempt": None, "unverified": True, "message": message})


def _bad_answer(message: str) -> Outcome:
    return Outcome("invalid", errors=[{"code": "BAD_ANSWER", "message": message, "at": "answer", "fix": ""}])


class _BadAnswer(Exception):
    pass


async def _round(loop, program_dir, box, add, c, outputs, answer, path, pauses, problems, picker=None) -> str | None:
    """走完一轮，返回 outcome；遇到暂停而 answer=None 时返回 None，节点暂停答 stop 时返回 "stop"。
    引用了没走到的上游输出的节点按失败处理并记 problems。"""
    values, branch = thaw(box["s"].run["vars"]), c["branch"]
    nodes = loop["nodes"]
    business = sum((nd.get("retry") or {}).get("max", 0) for nd in nodes.values())
    local = sum(nd.get("infra_retries", 1) + len((nd.get("params") or {}).get("executors") or ())
                for nd in nodes.values())
    # 每次业务回退最多重开整张图，本地重试与换执行者只重开该节点。
    # 每次尝试留出派发、跳过/暂停及安排重试的迭代余量，另留轮末检查。
    for _ in range(4 * ((business + 1) * len(nodes) + local) + 10):
        s = box["s"]
        p = scheduler.plan(loop, s, branch=branch)
        for sk in p.skip:
            ns = s.node(sk.node, branch) or {}
            await add(E.node_skipped(**c, node=sk.node, attempt=max(1, ns.get("attempts", 0))))
            path.append({"step": "skip", "node": sk.node})
        if p.retry:
            for r in p.retry:
                if r.switch:
                    if not await _switch(loop, box, add, c, r, path, pauses, picker):
                        return None
                    continue
                note = (E.infra_retry_note(r.trigger, loop["nodes"][r.trigger].get("infra_retries", 1) - r.remaining)
                        if r.infrastructure else None)
                # 同 run：接着改（trigger 的 retry.mode=continue）只对业务重试，原地重跑照旧；模拟不碰工作区，只写进人话与路径
                mode = None if r.infrastructure else (loop["nodes"][r.trigger].get("retry") or {}).get("mode")
                await add(E.retry_scheduled(**c, node=r.target, attempt=box["s"].node(r.target, branch)["attempts"],
                                            trigger=r.trigger, remaining=r.remaining, note=note, mode=mode))
                path.append({"step": "retry", "node": r.target, "trigger": r.trigger, "remaining": r.remaining,
                             **({"mode": "continue", "how": E.CONTINUE_WORDS} if mode == "continue" else {})})
            continue
        if p.pause is not None:
            pauses.append({"reason": p.pause.reason, "node": p.pause.node, "prompt": p.pause.prompt})
            path.append({"step": "pause", "node": p.pause.node, "reason": p.pause.reason})
            seq = await add(driver.pause_event(p.pause, run_id="simulate", ts=c["ts"], round=c["round"],
                                               after_seq=box["s"].last_seq))
            if answer is None:
                return None
            action = NODE_ANSWER[answer]
            if action not in {o["action"] for o in p.pause.options}:
                raise _BadAnswer(f"{p.pause.node} 的暂停（{p.pause.reason}）没有 {action} 这个选项（answer={answer!r}）")
            await add(E.human_action(**c, after_seq=seq, action=action, by="simulate", pause_seq=seq))
            if action == "stop":
                return "stop"
            await add(E.resumed(**c, pause_seq=seq))
            continue
        if p.round_outcome is not None:
            return p.round_outcome
        for rd in p.ready:
            kind = loop["nodes"][rd.node]["kind"]
            picked = None
            if kind in executor_run.POOL_KINDS and (loop["nodes"][rd.node].get("params") or {}).get("executors"):
                picked = await _pick(loop, add, box, c, rd, kind, path, pauses, picker)
                if picked is None:
                    return None
            await add(E.node_started(**c, node=rd.node, attempt=rd.attempt, input_digest=digest([rd.node, rd.attempt])))
            try:
                template.expand(loop["nodes"][rd.node].get("params") or {}, {
                    "vars": values, "inputs": thaw(rd.inputs), "workspace": "(simulate)/workspace", "run_dir": "(simulate)"})
                broken = None
            except template.TemplateError as e:
                broken = str(e)
                problems.append({"node": rd.node, "attempt": rd.attempt, "message": broken})
            schema, definition_unverified = None, False
            if not broken:
                try:
                    schema = await _output_schema(loop["nodes"][rd.node], program_dir)
                except ValueError as e:
                    definition_unverified = True
                    _note_unverified(problems, rd.node, f"{e}；该程序输出未验证")
            unverified = False
            if broken:
                out = FAIL
            elif kind == "gate":
                out = scheduler.gate_output(loop, box["s"], rd.node, branch)
            elif rd.node in outputs:
                given = outputs[rd.node]
                given = given if isinstance(given, list) else [given]
                out = given[min(rd.attempt, len(given)) - 1]
            else:
                out, ok = _fake_output(kind, schema)
                if not ok:   # A-02：构造不出合法样本如实说明，按成功的占位输出继续（未验证），不当节点失败去耗重试
                    unverified = True
                    _note_unverified(problems, rd.node, f"无法为节点 {rd.node} 构造样本，请用 outputs 指定"
                                                        "（模拟按成功的占位输出继续，未验证）")
            if out != FAIL and kind in ("program", "model") and not unverified:
                try:
                    out = object_output(out, schema)
                except (RuntimeFailure, ValueError) as e:
                    broken = str(e)
                    problems.append({"node": rd.node, "attempt": rd.attempt, "message": broken})
                    out = FAIL
            params = loop["nodes"][rd.node].get("params")
            r = _result(rd.node, kind, rd.attempt, c["ts"], out, params)
            if not broken and (bad := _contract_errors(r)):   # A-09：与真跑同一条 invalid_output 失败路径
                broken = bad
                problems.append({"node": rd.node, "attempt": rd.attempt, "message": broken})
                r = _result(rd.node, kind, rd.attempt, c["ts"], FAIL, params)
            if broken:
                r["error"] = {"kind": "invalid_output", "message": broken}
            if picked is not None:   # 同真跑：先记账再落事件；模拟没有用量，只记一次调用
                await picker.record(executor_run.charge_entry(picked[0], picked[1], r, at=c["ts"], run_id="simulate", node=rd.node))
                if out == QUOTA:
                    await picker.record(executor_run.exhausted_entry(picked[0], picked[1], r, at=c["ts"]))
            await add((E.node_finished if r["status"] == "ok" else E.node_failed)(**c, result=r))
            step = {"step": "run", "node": rd.node, "attempt": rd.attempt,
                    **({"unverified": True} if unverified or definition_unverified else {})}
            if picked is not None:
                step.update(executor=X.label(picked[0]), subscription=picked[1])
            path.append(step)
        if not p.ready and not p.skip:
            raise RuntimeError("模拟卡住：plan 既没有可做的事也没有结论")
    raise RuntimeError("模拟没有收敛")


async def _none_paused(add, box, c, node, selection, path, pauses, *, failed=None) -> None:
    prompt = executor_run.none_prompt(node, selection, failed=failed)
    pauses.append({"reason": "budget_exceeded", "node": None, "prompt": prompt, "no_executor": True})
    path.append({"step": "pause", "node": None, "reason": "budget_exceeded", "no_executor": True})
    await add(E.paused(**c, after_seq=box["s"].last_seq, reason="budget_exceeded", prompt=prompt,
                       options=executor_run.EXECUTOR_OPTIONS, no_executor=True,
                       earliest_recovery=selection["earliest_recovery"]))


async def _pick(loop, add, box, c, rd, kind, path, pauses, picker):
    """同 run.Runner._pick：选执行者并发 executor_selected；选不出记 pause 返回 None。"""
    params = loop["nodes"][rd.node]["params"]
    sel = await picker.choose(params["executors"], read_only=kind == "judge", effort=params.get("effort"))
    if sel["chosen"] is None:
        await _none_paused(add, box, c, rd.node, sel, path, pauses)
        return None
    await add(E.executor_selected(**c, node=rd.node, attempt=rd.attempt, executor=sel["chosen"],
                                  subscription=sel["subscription"], skipped=sel["skipped"], pool=params.get("pool")))
    return sel["chosen"], sel["subscription"]


async def _switch(loop, box, add, c, r, path, pauses, picker) -> bool:
    """同 run.Runner._switch：额度用完后重新 select，选得出发 retry_scheduled(switch)，选不出记 pause 返回 False。"""
    node = loop["nodes"][r.target]
    params = node["params"]
    attempt = box["s"].node(r.target, c["branch"])["attempts"]
    prev = next(((ev["payload"]["executor"], ev["payload"]["subscription"]) for ev in reversed(box["events"])
                 if ev["type"] == "executor_selected" and ev["node"] == r.target and ev["attempt"] == attempt), None)
    sel = await picker.choose(params["executors"], read_only=node["kind"] == "judge", effort=params.get("effort"))
    if sel["chosen"] is None:
        await _none_paused(add, box, c, r.target, sel, path, pauses, failed=prev)
        return False
    note = executor_run.switch_note(r.target, prev, (sel["chosen"], sel["subscription"]))
    await add(E.retry_scheduled(**c, node=r.target, attempt=attempt, trigger=r.target, remaining=r.remaining,
                                note=note, switch=True))
    path.append({"step": "retry", "node": r.target, "trigger": r.target, "remaining": r.remaining, "switch": True,
                 "executor": X.label(sel["chosen"])})
    return True

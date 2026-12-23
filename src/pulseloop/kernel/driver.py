"""迭代驱动：接纳、每轮结束后的四动作决定、前沿选择、剪枝。纯函数。

- 只读本轮有效结果：指标和 judge 规则都经 scheduler.current_outputs（未作废、已结束的节点）。
- 用户程序（rule.program、decide、restart.from.program）内核跑不了：函数返回 ProgramRequest 列表（只含按判定顺序
  第一个还没结果的那个），调用方跑完把结果按 key 放进 program_results 再调一次。结果按
  loop.schema.json#/$defs/user_program_returns 校验，形状不对或不合槽位抛 RuleError。
- improve/no_regress 失败即关：所需指标本轮缺失就不成立；本支线没接纳过的轮时，指标齐全才成立；
  上次接纳的那轮缺这个指标也不成立。
- 进展：本支线该轮被接纳，且 metrics[0] 严格优于紧邻上一次接纳的值；任一侧缺指标不算进展。
  首次接纳有指标即进展；loop 没有 metrics 时被接纳即进展。
  stall n = 本支线最近 n 轮都没进展。
- 轮次按跑完的最大轮号算（restart 不归零，并行支线共用轮号）；交给程序的 round 是被评估支线的当前轮号。
- 预算比总用量（支线账本只用于显示）：cost 只比 budget.currency（默认 USD）；tokens 逐次尝试取 total_tokens，
  没有再取 input+output，然后求和；minutes 是挂钟时间 now - run_started.ts（配了 minutes 就必须给 now）；
  rounds 用跑完的轮数。达到即算超。
- 数值比较按十进制（K 线 B-07）：金额、指标差与用户书写的阈值（--min-delta、--value、budget.*）都从数字的
  最短十进制表示转成 Decimal 再比较，不经二进制浮点相减；0.2→0.3 恰好达到 --min-delta 0.1，0.1+0.7 恰好用完 0.8。
  阈值写不成有限 float（如 10^320）时 parse_rule 抛 RuleError，graph.check 据此报 BAD_RULE（B-19）。
- 隐含规则：跑满 max_rounds 停（rounds）；预算超了停（budget），除非 exit/pause 里显式写了 builtin:budget；
  前沿被剪空则暂停（no_progress）。
"""
from __future__ import annotations

import decimal
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from . import events as E
from . import types
from .scheduler import PauseRequest, active_round, current_outputs, get_path
from .state import EMPTY, State, thaw


class RuleError(ValueError):
    pass


NUM = r"(-?[0-9]+(?:\.[0-9]+)?)"
METRIC = r"([a-z][a-z0-9_]*)"
RULES = {
    "improve": re.compile(rf"improve --metric {METRIC}(?: --min-delta {NUM})?"),
    "no_regress": re.compile(r"no_regress"),
    "reached": re.compile(rf"reached --metric {METRIC} --value {NUM}"),
    "rounds": re.compile(r"rounds ([1-9][0-9]*)"),
    "budget": re.compile(r"budget"),
    "stall": re.compile(r"stall ([1-9][0-9]*)"),
}
STOP_REASON = {"reached": "goal_reached", "rounds": "rounds", "budget": "budget", "stall": "no_progress",
               "improve": "goal_reached", "no_regress": "goal_reached"}
PAUSE_REASON = {"stall": "no_progress", "budget": "budget_exceeded"}
# 各槽位要求的返回字段（形状由 $defs/user_program_returns 把关）
SLOT_FIELD = {"accept": "accept", "exit": "decision", "pause": "decision", "restart": "decision",
              "decide": "decision", "restart_from": "restart_from"}
STAGE_ACTION = {"exit": "stop", "pause": "pause", "restart": "restart"}


@dataclass(frozen=True)
class Rule:
    kind: str
    text: str
    metric: str | None = None
    min_delta: float = 0.0
    value: float | None = None
    n: int | None = None
    # 规则原文里的十进制数（比较用；float 字段只给显示）
    exact_min_delta: decimal.Decimal = field(default=decimal.Decimal(0), compare=False, repr=False)
    exact_value: decimal.Decimal | None = field(default=None, compare=False, repr=False)


# 本地十进制上下文：比较与相减不受调用方上下文影响；精度足够让有限 JSON 数之间的差是精确的
_CTX = decimal.Context(prec=6000, Emax=decimal.MAX_EMAX, Emin=decimal.MIN_EMIN)


def _dec(x: Any) -> decimal.Decimal:
    """JSON 数 → Decimal：整数原样，float 取最短十进制表示（repr），规则原文的数字串原样。"""
    if isinstance(x, decimal.Decimal):
        return x
    return decimal.Decimal(x if isinstance(x, (int, str)) else repr(x))


def _finite(text: str, s: str, what: str) -> tuple[float, decimal.Decimal]:
    """规则里的数：float（显示与旧接口用）与十进制原文（比较用）。写不成有限 float 的（如 10^320）抛 RuleError，
    graph.check 据此在定义入口报 BAD_RULE（B-19）；1e308 以内照旧。"""
    value = float(text)
    if not math.isfinite(value):
        raise RuleError(f"{s}：{what} {text} 超出可表示的范围（不能表示成有限数）")
    return value, decimal.Decimal(text)


@dataclass(frozen=True)
class ProgramRequest:
    key: str            # loop 定义里的 JSON pointer，如 /iteration/accept/1、/iteration/decide
    program: Mapping    # user_program：node_file 或 argv
    stdin: Mapping      # 交给程序的上下文


@dataclass(frozen=True)
class Decision:
    action: str                    # continue | pause | stop | restart
    by: str                        # builtin | program | judge（= event 的 DecisionBy 闭集）
    rule: str | None = None
    stop_reason: str | None = None
    restart_from: str | None = None
    pause_reason: str | None = None   # action=pause 时给 paused 事件用
    reason: str = ""

    def event(self, *, run_id: str, ts: str, round: int, branch: str) -> dict:
        return E.decision(run_id=run_id, ts=ts, round=round, branch=branch, action=self.action, by=self.by,
                          rule=self.rule, stop_reason=self.stop_reason, restart_from=self.restart_from,
                          pause_reason=self.pause_reason)


def _as_int(value: Any, what: str) -> int:
    """将已通过 schema 校验的整数（含整值浮点如 2.0）归一为 int。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuleError(f"{what} 必须是整数：{value!r}")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise RuleError(f"{what} 必须是有限整数：{value!r}")
        return int(value)
    return value


def pause_event(req: PauseRequest, *, run_id: str, ts: str, round: int, after_seq: int) -> dict:
    """scheduler 的 PauseRequest → paused 事件（挂在节点上的带 node/attempt）。"""
    prompt = req.prompt if isinstance(req.prompt, str) else E.canonical_json(thaw(req.prompt)).decode("utf-8")
    return E.paused(run_id=run_id, ts=ts, round=round, branch=req.branch, after_seq=after_seq, reason=req.reason,
                    prompt=prompt, options=list(req.options), node=req.node, attempt=req.attempt)


def parse_rule(s: str) -> Rule:
    if not isinstance(s, str) or not s.startswith("builtin:"):
        raise RuleError(f"不是内置规则：{s!r}")
    body = s[len("builtin:"):]
    for kind, pattern in RULES.items():
        m = pattern.fullmatch(body)
        if not m:
            continue
        if kind == "improve":
            delta, exact = _finite(m.group(2), s, "--min-delta") if m.group(2) else (0.0, decimal.Decimal(0))
            if exact < 0:
                raise RuleError(f"{s}：--min-delta 不能为负")
            return Rule(kind, s, metric=m.group(1), min_delta=delta, exact_min_delta=exact)
        if kind == "reached":
            value, exact = _finite(m.group(2), s, "--value")
            return Rule(kind, s, metric=m.group(1), value=value, exact_value=exact)
        if kind in ("rounds", "stall"):
            return Rule(kind, s, n=int(m.group(1)))
        return Rule(kind, s)
    raise RuleError(f"看不懂的内置规则：{s}（可用 improve no_regress reached rounds budget stall）")


# ---- 读状态 ----

def _iteration(loop: Mapping) -> Mapping:
    return loop.get("iteration") or {}


def goals(loop: Mapping) -> dict[str, str]:
    return {m["name"]: m.get("goal", "max") for m in _iteration(loop).get("metrics", [])}


def collect_metrics(loop: Mapping, state: State, branch: str | None = None) -> dict[str, float]:
    """按 iteration.metrics 从本轮有效结果里读数值。读不到、已作废或不是数就不写（不编数字）。"""
    outputs = current_outputs(loop, state, branch)
    out: dict[str, float] = {}
    for m in _iteration(loop).get("metrics", []):
        node, _, path = m["from"].partition(".")
        found, value = get_path(outputs.get(node), path)
        if found and isinstance(value, (int, float)) and not isinstance(value, bool):
            out[m["name"]] = value
    return out


def finished_rounds(state: State) -> int:
    return max((r["round"] for r in state.rounds if r["finished"]), default=0)


def conclusion(loop: Mapping, state: State, stop_reason: str) -> tuple[str, str | None]:
    """run 的终态与附加原因（run_finished 的 status/reason）。轮次或预算用完看全程：有被接纳的轮即 success，
    reason 写"轮次用完：N 轮里接纳 M 轮、发布 K 次"（发布只数真改了目标的；loop 没配 publish 不写发布），
    一轮没接纳是 failure；其余看末轮：human → stopped，末轮不成功 → failure，goal_reached → success，别的 stopped。"""
    done = [r for r in state.rounds if r["finished"]]
    if stop_reason in ("rounds", "budget"):
        accepted = sum(1 for r in done if r["accepted"])
        if not accepted:
            return "failure", None
        reason = f"{E.STOP_REASON_LABEL[stop_reason]}：{len(done)} 轮里接纳 {accepted} 轮"
        if loop.get("publish"):
            reason += f"、发布 {sum(1 for p in state.published if p['commit'] != p['previous'])} 次"
        return "success", reason
    last = state.rounds[-1] if state.rounds else None
    if stop_reason == "human":
        return "stopped", None
    if last is None or last["outcome"] != "success":
        return "failure", None
    return ("success" if stop_reason == "goal_reached" else "stopped"), None


def branch_round(state: State, branch: str) -> int:
    """支线的当前轮号：进行中的那轮，否则最近跑完的那轮。"""
    rec = active_round(state, branch)
    if rec is not None:
        return rec["round"]
    return max((r["round"] for r in state.rounds if r["branch"] == branch), default=0)


def _branch_rounds(state: State, branch: str) -> list[Mapping]:
    return [r for r in state.rounds if r["branch"] == branch and r["finished"]]


def _baseline(state: State, branch: str, before: int | None) -> Mapping | None:
    for r in reversed(_branch_rounds(state, branch)):
        if r["accepted"] and (before is None or r["round"] < before):
            return r["metrics"] or EMPTY
    return None


def _better(goal: str, cur: float, prev: float) -> decimal.Decimal:
    """改进量（十进制精确相减，B-07）：goal=max 为 cur - prev，min 为 prev - cur。"""
    with decimal.localcontext(_CTX):
        return _dec(cur) - _dec(prev) if goal == "max" else _dec(prev) - _dec(cur)


def _progress(loop: Mapping, state: State, branch: str) -> list[bool]:
    """与紧邻上一次接纳轮比，任一侧缺指标即无进展，计入 stall（R42）。"""
    ms = _iteration(loop).get("metrics", [])
    out, prev, seen_accepted = [], None, False
    for r in _branch_rounds(state, branch):
        if not r["accepted"]:
            out.append(False)
            continue
        if not ms:
            out.append(True)
            continue
        name, goal = ms[0]["name"], ms[0].get("goal", "max")
        cur = (r["metrics"] or EMPTY).get(name)
        out.append(cur is not None and (not seen_accepted or
                                       (prev is not None and _better(goal, cur, prev) > 0)))
        prev, seen_accepted = cur, True
    return out


def stalled(loop: Mapping, state: State, branch: str, n: int) -> bool:
    n = _as_int(n, "stall")
    p = _progress(loop, state, branch)
    return len(p) >= n and not any(p[-n:])


def _parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts.upper().replace("Z", "+00:00"))


def _tokens(state: State) -> int:
    """逐次尝试：先取 total_tokens，没有再取 input+output，然后求和。"""
    total = 0
    for book in state.ledger.values():
        for u in book.values():
            if "total_tokens" in u:
                total += _as_int(u["total_tokens"], "total_tokens")
            else:
                total += _as_int(u.get("input_tokens", 0), "input_tokens") + _as_int(u.get("output_tokens", 0), "output_tokens")
    return total


def budget_exceeded(loop: Mapping, state: State, now: str | None = None) -> str | None:
    """超了哪一项预算（cost/tokens/minutes/rounds），没超返回 None。比较的是总用量。"""
    budget = (loop.get("boundary") or {}).get("budget") or {}
    if "cost" in budget and state.spent(budget.get("currency", "USD")) >= _dec(budget["cost"]):
        return "cost"
    if "tokens" in budget and _dec(_tokens(state)) >= _dec(budget["tokens"]):
        return "tokens"
    if "minutes" in budget:
        if now is None:
            raise ValueError("boundary.budget.minutes 是挂钟时间，必须传 now")
        if state.run:
            elapsed = _parse_ts(now) - _parse_ts(state.run["started_at"])
            micros = (elapsed.days * 86400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds
            with decimal.localcontext(_CTX):
                if decimal.Decimal(micros) >= _dec(budget["minutes"]) * 60_000_000:
                    return "minutes"
    if "rounds" in budget and finished_rounds(state) >= budget["rounds"]:
        return "rounds"
    return None


def _builtin(rule: Rule, loop: Mapping, state: State, branch: str, metrics: Mapping, before: int | None,
             now: str | None) -> bool:
    g = goals(loop)
    if rule.kind == "improve":
        m = rule.metric
        if m not in metrics:
            return False
        base = _baseline(state, branch, before)
        if base is None:
            return True
        if m not in base:
            return False
        d = _better(g.get(m, "max"), metrics[m], base[m])
        return d > 0 and d >= rule.exact_min_delta
    if rule.kind == "no_regress":
        if any(k not in metrics for k in g):
            return False
        base = _baseline(state, branch, before)
        if base is None:
            return True
        return all(k in base and _better(g[k], metrics[k], base[k]) >= 0 for k in g)
    if rule.kind == "reached":
        if rule.metric not in metrics:
            return False
        cur, value = _dec(metrics[rule.metric]), rule.exact_value
        return cur >= value if g.get(rule.metric, "max") == "max" else cur <= value
    if rule.kind == "rounds":
        return finished_rounds(state) >= rule.n
    if rule.kind == "budget":
        return budget_exceeded(loop, state, now) is not None
    return stalled(loop, state, branch, rule.n)


def _check_result(key: str, slot: str, res: Any) -> Mapping:
    errors = types.validate("loop#/$defs/user_program_returns", res)
    if errors or not isinstance(res, Mapping) or SLOT_FIELD[slot] not in res:
        detail = "；".join(e.message for e in errors) or f"缺 {SLOT_FIELD[slot]}"
        raise RuleError(f"{key} 的程序返回形状不对：{detail}")
    return res


class _Eval:
    """按顺序判规则；遇到没结果的程序记下请求。"""

    def __init__(self, loop, state, branch, metrics, before, program_results, now):
        self.loop, self.state, self.branch, self.metrics, self.before = loop, state, branch, metrics, before
        self.results, self.now = program_results or {}, now
        base = _baseline(state, branch, before)
        self.stdin = {"branch": branch, "round": before or branch_round(state, branch), "metrics": dict(metrics),
                      "baseline": dict(base) if base is not None else None,
                      "usage": {k: (dict(v) if isinstance(v, Mapping) else v) for k, v in state.usage.items()}}
        self.requests: list[ProgramRequest] = []

    def program(self, key: str, prog: Mapping, slot: str) -> Mapping | None:
        if key in self.results:
            return _check_result(key, slot, self.results[key])
        if not self.requests:  # 只要第一个
            self.requests.append(ProgramRequest(key, prog, self.stdin))
        return None

    def holds(self, key: str, rule: Any, stage: str) -> tuple[bool | None, str, str]:
        """返回 (成立？None 表示等程序, by, 规则原文)。"""
        if isinstance(rule, str):
            r = parse_rule(rule)
            return _builtin(r, self.loop, self.state, self.branch, self.metrics, self.before, self.now), "builtin", rule
        if "judge" in rule:
            out = current_outputs(self.loop, self.state, self.branch).get(rule["judge"]) or EMPTY
            decision = out.get("decision") or EMPTY
            return decision.get("accept" if stage == "accept" else "exit") is True, "judge", f"judge:{rule['judge']}"
        res = self.program(key, rule["program"], stage)
        if res is None:
            return None, "program", key
        ok = res["accept"] is True if stage == "accept" else res["decision"] == STAGE_ACTION[stage]
        return ok, "program", key


def evaluate_accept(loop: Mapping, state: State, round_metrics: Mapping, program_results: Mapping | None = None,
                    *, outcome: str = "success", branch: str | None = None, now: str | None = None):
    """本轮收不收。返回 (accepted, accepted_by, reason)，或要先跑的 [ProgramRequest]（只含一个）。
    失败的轮永不接纳。judge 参与接纳时 accepted_by=judge（账本里标为模型接纳）。"""
    b = branch or state.branch or "main"
    if outcome != "success":
        return False, "none", "本轮失败，不接纳"
    acc = _iteration(loop).get("accept")
    if acc is None:
        return True, "builtin", "所有节点成功"
    rules = acc if isinstance(acc, list) else [acc]
    keys = [f"/iteration/accept/{i}" if isinstance(acc, list) else "/iteration/accept" for i in range(len(rules))]
    ev = _Eval(loop, state, b, round_metrics, None, program_results, now)
    # 先判不需要程序的；有一条不成立就不必再跑程序
    order = sorted(range(len(rules)), key=lambda i: isinstance(rules[i], Mapping) and "program" in rules[i])
    bys = set()
    for i in order:
        ok, by, text = ev.holds(keys[i], rules[i], "accept")
        if ok is False:
            return False, "none", f"未满足：{text}"
        bys.add(by)
    if ev.requests:
        return ev.requests
    by = "judge" if "judge" in bys else "program" if "program" in bys else "builtin"
    return True, by, "满足：" + "、".join(r if isinstance(r, str) else next(iter(r)) for r in rules)


def decide(loop: Mapping, state: State, round_record: Mapping, program_results: Mapping | None = None,
           *, now: str | None = None):
    """一轮结束（round_finished 已进 state）后的决定。顺序固定：exit → 隐含停 → 前沿空 → pause → restart.when
    → decide → continue，先命中者生效（accept 已在 round_finished 里定了）。返回 Decision 或 [ProgramRequest]。"""
    it = _iteration(loop)
    b, rnd = round_record["branch"], round_record["round"]
    metrics = round_record.get("metrics") or EMPTY
    ev = _Eval(loop, state, b, metrics, rnd, program_results, now)

    for i, rule in enumerate(it.get("exit", [])):
        key = f"/iteration/exit/{i}"
        ok, by, text = ev.holds(key, rule, "exit")
        if ok is None:
            return ev.requests
        if ok:
            reason = ev.results[key]["stop_reason"] if by == "program" else (
                STOP_REASON[parse_rule(rule).kind] if by == "builtin" else "goal_reached")
            return Decision("stop", by, text, stop_reason=reason, reason=f"命中退出规则 {text}")
    max_rounds = it.get("max_rounds", 1)
    if finished_rounds(state) >= max_rounds:
        return Decision("stop", "builtin", f"builtin:rounds {max_rounds}", stop_reason="rounds",
                        reason=f"已跑满 max_rounds={max_rounds}")
    over = budget_exceeded(loop, state, now)
    # 隐含的预算硬停；用户在 exit/pause 里写了 builtin:budget 就按他写的（pause → budget_exceeded 暂停）
    if over and "builtin:budget" not in list(it.get("exit", [])) + list(it.get("pause", [])):
        return Decision("stop", "builtin", "builtin:budget", stop_reason="budget", reason=f"预算 {over} 用完")
    if not state.frontier:
        return Decision("pause", "builtin", "prune", pause_reason="no_progress", reason="前沿被剪空，等人决定")

    for i, rule in enumerate(it.get("pause", [])):
        ok, by, text = ev.holds(f"/iteration/pause/{i}", rule, "pause")
        if ok is None:
            return ev.requests
        if ok:
            kind = parse_rule(rule).kind if by == "builtin" else None
            reason = _program_pause_reason(ev.results[text]) if by == "program" else PAUSE_REASON.get(kind, "plan_review")
            return Decision("pause", by, text, pause_reason=reason,
                            reason=f"命中暂停规则 {text}")
    every = it.get("review_every")
    if every and rnd % every == 0:
        return Decision("pause", "builtin", f"review_every {every}", pause_reason="plan_review",
                        reason=f"每 {every} 轮停下来看一次")

    restart = it.get("restart") or {}
    for i, rule in enumerate(restart.get("when", [])):
        ok, by, text = ev.holds(f"/iteration/restart/when/{i}", rule, "restart")
        if ok is None:
            return ev.requests
        if ok:
            origin = _restart_from(ev, restart)
            if origin is None:
                return ev.requests
            return Decision("restart", by, text, restart_from=origin, reason=f"命中重启规则 {text}")

    if "decide" in it:
        res = ev.program("/iteration/decide", it["decide"], "decide")
        if res is None:
            return ev.requests
        return _program_decision(res)
    return Decision("continue", "builtin", reason="没有规则命中，继续")


def _restart_from(ev: _Eval, restart: Mapping) -> str | None:
    origin = restart.get("from", "best")
    if isinstance(origin, str):
        return origin
    res = ev.program("/iteration/restart/from", origin["program"], "restart_from")
    return None if res is None else res["restart_from"]


def _program_pause_reason(res: Mapping) -> str:
    """用户程序要暂停：用它给的 pause_reason（user_program_returns 的正式字段，已过 schema），没给就 plan_review。"""
    return res.get("pause_reason") or "plan_review"


def _program_decision(res: Mapping) -> Decision:
    """decide 程序的返回已过 schema：stop 必带 stop_reason、restart 必带 restart_from。"""
    action, why = res["decision"], str(res.get("reason", ""))
    if action == "pause":
        return Decision("pause", "program", "/iteration/decide", pause_reason=_program_pause_reason(res), reason=why)
    return Decision(action, "program", "/iteration/decide", stop_reason=res.get("stop_reason"),
                    restart_from=res.get("restart_from"), reason=why)


# ---- 前沿 ----

def rank(loop: Mapping, state: State) -> list[str]:
    """前沿按第一个指标排序（看各支线最近一次被接纳的值），没有值的排后面，同值保持创建顺序。"""
    ms = _iteration(loop).get("metrics", [])
    if not ms:
        return list(state.frontier)
    name, goal = ms[0]["name"], ms[0].get("goal", "max")
    sign = -1 if goal == "max" else 1

    def key(item):
        i, b = item
        base = _baseline(state, b, None) or EMPTY
        return (0, sign * base[name], i) if name in base else (1, 0, i)

    return [b for _, b in sorted(enumerate(state.frontier), key=key)]


def select_frontier(loop: Mapping, state: State) -> list[str] | str:
    sel = _iteration(loop).get("select", "best")
    if sel == "ask":
        return "ask"
    if sel == "all":
        return list(state.frontier)
    if sel == "best":
        return rank(loop, state)[:1]
    if "top" in sel:
        return rank(loop, state)[:_as_int(sel["top"], "iteration.select.top")]
    return [b for b in sel["ids"] if b in state.frontier]


def prune(loop: Mapping, state: State) -> list[str]:
    """连续 prune.stall 轮没进展的支线。可以剪空前沿；剪空后 decide 给 pause(no_progress)。"""
    n = (_iteration(loop).get("prune") or {}).get("stall")
    if not n:
        return []
    n = _as_int(n, "iteration.prune.stall")
    return [b for b in state.frontier if stalled(loop, state, b, n)]

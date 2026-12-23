"""调度：给定 loop 定义（已过 schema 和 graph.check）与 State，算出某条支线本轮的下一步。纯函数，不执行。

节点在本轮的有效状态（_View）：
- pending：没跑过；或 retry_scheduled；或"作废"——某个祖先（含间接）在它开始/跳过之后被安排了重跑
  （祖先.retry_seq > 它.since）。作废的节点下一次尝试号 = attempts + 1。
- running / skipped
- ok / fail / human：已结束。fail = node_failed，或业务判决失败（check fail、judge block、gate fail），
  或 retry.when 命中；human = judge/gate 输出 needs_human 且人还没对这次尝试回答。
  人对挂在节点上的暂停的回答（override）改写有效输出：approve → pass，reject → judge block / gate fail。
- 正在物理运行的节点永远是 running，即使已被作废：作废不能先于运行生命周期。
- fail 且还有对应配额时不算"终结"，出边不判。基础设施错误（INFRA_ERROR_KINDS）只消耗 infra_retries、原地重跑自身；quota_exhausted 两份配额都不消耗，直接终结——
  唯一的例外是带 params.executors 的节点：switches 没到候选数时不算终结，plan 给 Retry(switch=True)（services 先 select，
  选得出才发 retry_scheduled(switch)，选不出轮级暂停），用完 switches 才终结；
  业务失败只消耗 retry.max（retries）、回到 retry.from。两份计数独立；interrupted 不耗任何配额。

出边（from 终结后才判）：无条件边要 from 成功；字段条件要 from 有输出且取值相等（类型严格，True ≠ 1）；
else 要 from 有输出且同源字段条件都不成立；on_failure 要 from 终结于失败。from 被跳过则都不走。
入边：join=all 全部已判且至少一条走了 → 就绪；全部已判一条没走 → 跳过。join=any 任一条走了就就绪。
本次 plan 内跳过会向下游传播。inputs 含所有实际跑过且未作废的祖先输出，不含跳过的祖先。

Plan 的优先级：暂停中 → 空；有重试 → 重跑目标的后代有在跑的就只给 waiting（不派新活），都停了才给 retry；
retry.from 尚未开始时不排 retry（没有可重跑的尝试），先正常派发它，若被条件跳过则按重试不可执行处理；
有节点等人 → 只给 pause；本轮已定局 → 不再派新活，等在跑的都结束才给 round_outcome；否则给 ready/skip，
human gate、all_pass 的 on_warn=needs_human 没人回答时给 pause 而不是 ready。定局与声明顺序无关：
终结失败的节点没有出边被走 → failure；任一 ends=failure 节点完成 → failure；否则最先完成的
ends=success 节点收尾（Plan.ended_by 记它，round_finished 带上）。全部走完时：本轮走过失败分流
（从终结失败的节点走出去的边）→ failure，除非到达了 ends=success 的节点；否则 success。

current_outputs() 是"本轮有效结果视图"：只含本轮已结束、未作废的节点的有效输出。driver 读指标、读 judge 都用它。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePath
from typing import Any, Mapping, NamedTuple

from .events import canonical_json, event_id
from .graph import _Graph, _same_value as _same
from .state import EMPTY, INFRA_ERROR_KINDS, QUOTA_ERROR_KINDS, State, switch_limit
from .template import expand

FAIL_VERDICT = {"check": ("status", "fail"), "judge": ("verdict", "block"), "gate": ("verdict", "fail")}
HUMAN_OPTIONS = ({"key": "y", "label": "批准", "action": "approve"},
                 {"key": "n", "label": "驳回", "action": "reject"},
                 {"key": "s", "label": "停止运行", "action": "stop"})


class Ready(NamedTuple):
    node: str
    attempt: int
    inputs: Mapping[str, Any]


class Skip(NamedTuple):
    node: str
    because: str


class Retry(NamedTuple):
    target: str        # 要重跑的节点（业务 retry.from 或基础设施失败的节点自身），事件外层 node
    trigger: str       # 失败而触发重试的节点
    next_attempt: int  # target 的下一次尝试号
    remaining: int     # 这次之后 trigger 对应配额还剩几次（switch 时是还可切换几次）
    infrastructure: bool = False
    switch: bool = False   # 额度用完后换执行者原地重跑自身（target == trigger）：services 须先选出下一个候选


@dataclass(frozen=True)
class PauseRequest:
    reason: str
    prompt: str
    options: tuple
    node: str | None
    attempt: int | None
    branch: str


@dataclass(frozen=True)
class Plan:
    ready: tuple[Ready, ...] = ()
    skip: tuple[Skip, ...] = ()
    retry: tuple[Retry, ...] = ()
    pause: PauseRequest | None = None
    round_outcome: str | None = None
    waiting: tuple[str, ...] = ()   # 有重试要排，但这些后代还在跑：等它们结束，不派新活
    reasons: tuple[str, ...] = ()   # 不可执行的重试及按耗尽处理的原因
    ended_by: str | None = None     # 真正让本轮结束的 ends 节点（round_finished 带它；失败分流定局时没有）


def get_path(obj: Any, path: str) -> tuple[bool, Any]:
    """按点分路径取值；返回 (找到没有, 值)。"""
    for seg in path.split("."):
        if isinstance(obj, Mapping) and seg in obj:
            obj = obj[seg]
        elif isinstance(obj, (list, tuple)) and seg.isdigit() and int(seg) < len(obj):
            obj = obj[int(seg)]
        else:
            return False, None
    return True, obj


def cond_holds(cond: Mapping, output: Any) -> bool:
    """字段条件（equals/in）在 output 上是否成立。"""
    found, value = get_path(output, cond["field"])
    if not found:
        return False
    options = [cond["equals"]] if "equals" in cond else cond["in"]
    return any(_same(value, o) for o in options)


class _View:
    def __init__(self, loop: Mapping, state: State, branch: str):
        self.loop, self.state, self.branch = loop, state, branch
        self.g = _Graph(loop)
        self.order = [n for wave in self.g.waves() for n in wave]
        self.positions = {n: i for i, n in enumerate(self.order)}
        self.ns = state.nodes.get(branch, EMPTY)
        self.status: dict[str, str] = {}
        self.next_attempt: dict[str, int] = {}
        self.invalidated_at: dict[str, int] = {}
        inherited: dict[str, int] = {}
        self.output_nodes: set[str] = set()
        self.retry_blocked: dict[str, str] = {}
        for n in self.order:
            ancestor_retry = max((inherited[a] for a in self.g.pred[n]), default=-1)
            inherited[n] = max(ancestor_retry, (self.raw(n) or EMPTY).get("retry_seq") or -1)
            self.invalidated_at[n] = inherited[n]
            self._classify(n, ancestor_retry)
            if self.status[n] == "pending" and self._skip_already_seen(n):
                ins = self.in_edges(n)
                verdicts = [self.taken(e) for e in ins]
                if ins and None not in verdicts and not any(verdicts):
                    self.status[n] = "skipped"
            if self.status[n] in ("ok", "fail", "human") and self.output(n) is not None:
                self.output_nodes.add(n)
            r = self.g.nodes[n].get("retry")
            if (r and self.status[n] == "fail" and not self.is_infra(n) and not self.is_quota(n)
                    and r["max"] > (self.raw(n) or EMPTY).get("retries", 0)):
                if self.status.get(r["from"]) == "skipped":
                    self.retry_blocked[n] = f"{n} 的 retry.from={r['from']} 本轮被跳过，重试不可执行，按重试耗尽处理"
                elif self._cross_module_blocked(n):
                    out = self.output(n) or EMPTY
                    attr = (out.get("data") or EMPTY).get("attribution") or EMPTY
                    raw_files = attr.get("out_of_scope_files")
                    valid_files = (raw_files[:3] if isinstance(raw_files, (list, tuple))
                                   and all(isinstance(f, str) for f in raw_files) else ())
                    files = "、".join(f for f in valid_files if f) or "范围外模块"
                    self.retry_blocked[n] = f"{n} 失败归因在改动范围外模块（{files}），已停止重复返工，按重试耗尽处理"

    def _skip_already_seen(self, n: str) -> bool:
        """本轮同一 attempt 的 node_skipped 已写入日志时，避免再次派发 Skip 导致事件去重空转。"""
        s = self.raw(n)
        if s is None:
            return False
        if s["status"] == "skipped":
            return True
        if self.state.run is not None:
            rec = active_round(self.state, self.branch)
            if rec is not None:
                eid = event_id(self.state.run["run_id"], "node_skipped", rec["round"], self.branch,
                               n, max(1, s["attempts"]), {})
                if eid in self.state.seen:
                    return True
        return False

    def _cross_module_blocked(self, n: str) -> bool:
        if self.g.kind(n) != "check":
            return False
        out = self.output(n)
        data = out.get("data") if isinstance(out, Mapping) else None
        attr = data.get("attribution") if isinstance(data, Mapping) else None
        return isinstance(attr, Mapping) and attr.get("scope") == "out_of_scope" and attr.get("stop_retry") is True

    def raw(self, n: str) -> Mapping | None:
        return self.ns.get(n)

    def _classify(self, n: str, ancestor_retry: int) -> None:
        s = self.raw(n)
        if s is None:
            self.status[n], self.next_attempt[n] = "pending", 1
            return
        since = s.get("since") if s.get("since") is not None else -1
        stale = ancestor_retry > since
        if s["status"] == "running":
            self.status[n] = "running"
        elif s["status"] == "retry_scheduled":
            self.status[n], self.next_attempt[n] = "pending", s["next_attempt"]
        elif stale or s["status"] in ("pending", "interrupted"):  # interrupted：尝试没跑完，下一尝试号重派
            self.status[n], self.next_attempt[n] = "pending", s["attempts"] + 1
        elif s["status"] == "skipped":
            self.status[n] = "skipped"
        else:
            self.status[n] = self._verdict(n, s)

    def override(self, n: str, attempt: int) -> Mapping | None:
        o = (self.raw(n) or EMPTY).get("override")
        if o is None or o["attempt"] != attempt:
            return None
        seq = o.get("seq")
        if seq is None or seq <= self.invalidated_at.get(n, -1):
            return None
        return o

    def output(self, n: str) -> Mapping | None:
        """有效输出：judge/gate 的 needs_human 被人的回答改写。没有输出（失败、没跑）返回 None。"""
        s = self.raw(n)
        if s is None or s["status"] != "finished" or not s["last_result"]:
            return None
        out = s["last_result"].get("output")
        kind = self.g.kind(n)
        if kind in ("judge", "gate") and out is not None and out.get("verdict") == "needs_human":
            o = self.override(n, s["attempts"])
            if o is not None:
                fail = FAIL_VERDICT[kind][1]
                out = {**out, "verdict": "pass" if o["action"] == "approve" else fail}
        return out

    def _verdict(self, n: str, s: Mapping) -> str:
        if s["status"] == "failed":
            return "fail"
        out, kind = self.output(n), self.g.kind(n)
        if kind in FAIL_VERDICT:
            field, bad = FAIL_VERDICT[kind]
            value = (out or EMPTY).get(field)
            if value == "needs_human":
                return "human"
            if value == bad:
                return "fail"
        when = self.g.nodes[n].get("retry", {}).get("when")
        if when is not None and "field" in when and cond_holds(when, out):
            return "fail"
        return "ok"

    def is_infra(self, n: str) -> bool:
        s = self.raw(n) or EMPTY
        result = s.get("last_result") or EMPTY
        return (self.status[n] == "fail" and s.get("status") == "failed"
                and (result.get("error") or EMPTY).get("kind") in INFRA_ERROR_KINDS)

    def is_quota(self, n: str) -> bool:
        """额度用完/限流：终结失败，既不原地重跑也不走 retry.from。"""
        s = self.raw(n) or EMPTY
        result = s.get("last_result") or EMPTY
        return (self.status[n] == "fail" and s.get("status") == "failed"
                and (result.get("error") or EMPTY).get("kind") in QUOTA_ERROR_KINDS)

    def switches_left(self, n: str) -> int:
        """额度用完后还能换几次执行者；节点不带 params.executors 恒为 0。"""
        return switch_limit(self.loop, n) - (self.raw(n) or EMPTY).get("switches", 0)

    def remaining(self, n: str) -> int:
        r = self.g.nodes[n].get("retry")
        return 0 if not r or n in self.retry_blocked else r["max"] - (self.raw(n) or EMPTY).get("retries", 0)

    def infra_remaining(self, n: str) -> int:
        configured = self.g.nodes[n].get("infra_retries", 1)
        return configured - (self.raw(n) or EMPTY).get("infra_retries", 0)

    def final(self, n: str) -> bool:
        st = self.status[n]
        if st in ("ok", "skipped"):
            return True
        if st != "fail":
            return False
        if self.is_quota(n):
            return self.switches_left(n) <= 0
        return self.infra_remaining(n) <= 0 if self.is_infra(n) else self.remaining(n) <= 0

    def taken(self, edge: Mapping) -> bool | None:
        """这条边走不走；from 还没终结返回 None。"""
        u, cond = edge["from"], edge.get("when")
        if not self.final(u):
            return None
        st, out = self.status[u], self.output(u)
        if st == "skipped":
            return False
        if cond is None:
            return st == "ok"
        if "on_failure" in cond:
            return st == "fail"
        if out is None:
            return False
        if "field" in cond:
            return cond_holds(cond, out)
        siblings = self.g.field_conditions.get(u, ())
        return not any(cond_holds(c, out) for c in siblings)

    def inputs(self, n: str) -> dict[str, Any]:
        if not self.output_nodes or not self.g.pred[n]:
            return {}
        sources = self.g.ancestors(n) & self.output_nodes
        return {u: self.output(u) for u in sorted(sources, key=self.positions.__getitem__)}

    def in_edges(self, n: str) -> list[Mapping]:
        return self.g.in_edges[n]

    def out_edges(self, n: str) -> list[Mapping]:
        return self.g.out_edges[n]


# ---- gate ----

def _gate_output(v: _View, n: str, inputs_from: list[str], attempt: int) -> dict | None:
    """gate 这次尝试的输出；需要人而人还没回答返回 None。"""
    params = v.g.nodes[n].get("params", {})
    o = v.override(n, attempt)
    if o is not None:
        out = {"verdict": "pass" if o["action"] == "approve" else "fail", "by": "human", "decided_by": o["by"]}
        return {**out, "note": o["note"]} if o.get("note") else out
    if params.get("mode", "all_pass") == "human":
        return None
    if any(v.status[u] == "fail" for u in inputs_from):
        return {"verdict": "fail", "by": "auto"}
    values = []
    for u in inputs_from:
        kind = v.g.kind(u)
        if kind in FAIL_VERDICT:
            values.append((v.output(u) or EMPTY).get(FAIL_VERDICT[kind][0]))
    if any(x in ("fail", "block") for x in values):
        verdict = "fail"
    elif "warn" in values:
        verdict = {"pass": "pass", "fail": "fail"}.get(params.get("on_warn", "pass"))
        if verdict is None:
            return None
    else:
        verdict = "pass"
    return {"verdict": verdict, "by": "auto"}


def gate_output(loop: Mapping, state: State, node: str, branch: str | None = None) -> dict | None:
    """给 services 用：gate 就绪时算出它的输出（human gate 用人的回答，all_pass 看上游判决）。"""
    v = _View(loop, state, branch or state.branch or "main")
    ups = [e["from"] for e in v.in_edges(node) if v.taken(e)]
    attempt = v.next_attempt[node] if v.status[node] == "pending" else v.raw(node)["attempts"]
    return _gate_output(v, node, ups, attempt)


def _gate_pause(v: _View, n: str, attempt: int, inputs: Mapping) -> PauseRequest:
    params = v.g.nodes[n].get("params", {})
    prompt = expand(params.get("prompt") or f"{n} 等人批准",
                    {"vars": v.state.run["vars"], "inputs": inputs, "workspace": v.state.run["workspace"],
                     "run_dir": str(PurePath(v.state.run["workspace"]).parent)},
                    f"/nodes/{n}/params/prompt")
    if not isinstance(prompt, str):
        prompt = canonical_json(prompt).decode("utf-8")
    return PauseRequest(params.get("reason", "action_permission"), prompt, HUMAN_OPTIONS, n, attempt, v.branch)


# ---- plan ----

def active_round(state: State, branch: str) -> Mapping | None:
    """该支线正在进行的轮（round_started 了、还没 round_finished）。"""
    return state.active_round(branch)


def current_outputs(loop: Mapping, state: State, branch: str | None = None) -> dict[str, Mapping]:
    """本轮有效结果视图：已结束、未作废节点的有效输出（judge/gate 被人改写过的按改写后）。"""
    v = _View(loop, state, branch or state.branch or "main")
    out = {}
    for n in v.order:
        if v.status[n] in ("ok", "fail", "human") and v.output(n) is not None:
            out[n] = v.output(n)
    return out


WRITERS = ("agent", "program")   # 会写工作区的节点：并行写入分不清 diff 是谁的
MAX_WRITERS = 1   # 写者串行（2026-10-29，§17）：共享一个工作树时并行写者的 changed_files 分不清是谁改的
READERS = ("check", "judge")   # 跑时核对树的节点：和写者并行会把写者的 diff 算到自己头上，所以与写者互斥


class Orphan(NamedTuple):
    node: str
    attempt: int
    tree_before: str | None   # node_started 登记的尝试起始工作树；services 恢复时按它回滚（没登记为 None）


def orphans(state: State, branch: str | None = None) -> list[Orphan]:
    """日志里 node_started 之后没有结束事件的尝试。resume 时 services 据此逐个 reclaim 旧进程、
    回滚到 tree_before，再发 node_failed(error.kind=interrupted)。branch 不给时用 state.branch；
    多支线时按 state.frontier 逐条调。run 已结束（finished）时返回空：终态不再恢复任何尝试（B-03），
    节点投影里的 running 原样保留，由读者按运行状态解释。"""
    if state.status == "finished":
        return []
    nodes = state.nodes.get(branch or state.branch or "main", EMPTY)
    return [Orphan(n, ns["attempts"], ns.get("tree_before")) for n, ns in nodes.items() if ns["status"] == "running"]


def plan(loop: Mapping, state: State, max_parallel: int | None = None, *, branch: str | None = None,
         max_parallel_writers: int = 1) -> Plan:
    """branch 不给时用 state.branch（最近一个事件的支线）；都按该支线自己的活动轮算。
    并发：agent/program 一次只跑一个（max_parallel_writers 保留在接口里，运行时按不超过 MAX_WRITERS=1 处理）；
    check/judge 与写者互斥、彼此也串行；其余种类只受 max_parallel 限制。
    max_parallel 显式给非正值时抛 ValueError。run 已结束（finished）时给空 Plan：终态不再派活（B-03）。"""
    if max_parallel is not None and max_parallel <= 0:
        raise ValueError(f"max_parallel 必须大于 0，收到 {max_parallel!r}")
    if state.pause is not None or state.status == "finished":
        return Plan()
    b = branch or state.branch or "main"
    if active_round(state, b) is None:
        return Plan()
    v = _View(loop, state, b)
    reasons = tuple(v.retry_blocked.values())

    retries, targets = [], set()
    for t in v.order:
        if v.status[t] != "fail":
            continue
        if v.is_infra(t):
            if v.infra_remaining(t) > 0 and t not in targets:
                targets.add(t)
                retries.append(Retry(t, t, v.raw(t)["attempts"] + 1, v.infra_remaining(t) - 1, True))
            continue
        if v.is_quota(t):
            # 额度用完：终结失败，不走 infra_retries 也不走 retry.from；只有带 params.executors 且 switches 没用完的节点
            # 可以换执行者原地重跑自身
            if v.switches_left(t) > 0 and t not in targets:
                targets.add(t)
                retries.append(Retry(t, t, v.raw(t)["attempts"] + 1, v.switches_left(t) - 1, False, True))
            continue
        if v.remaining(t) > 0:
            src = v.g.nodes[t]["retry"]["from"]
            if v.status[src] == "pending":
                # retry.from 在当前代次尚未完成（从未开始、已排重试或已被上游重试作废等待重跑）：
                # 不排 retry_scheduled、不提前扣配额，让它走正常派发；若之后被条件跳过，
                # 下一次 plan 由 retry_blocked 按重试不可执行处理（第四批语义）。
                continue
            if src not in targets:
                targets.add(src)
                retries.append(Retry(src, t, v.raw(src)["attempts"] + 1, v.remaining(t) - 1))
    if retries:
        covered = set().union(*(v.g.reach(r.target) for r in retries))
        retries = [r for r in retries if r.target not in covered]
        busy = [n for n in v.order if v.status[n] == "running"
                and any(n == r.target or n in v.g.reach(r.target) for r in retries)]
        return Plan(waiting=tuple(busy), reasons=reasons) if busy else Plan(retry=tuple(retries), reasons=reasons)

    for n in v.order:
        if v.status[n] == "human":
            explanation = "；".join((v.output(n) or EMPTY).get("reasons", ())) or "需要人判断"
            return Plan(pause=PauseRequest("blocked", f"{n} 拿不准：{explanation}", HUMAN_OPTIONS, n,
                                           v.raw(n)["attempts"], b), reasons=reasons)

    running = sum(1 for n in v.order if v.status[n] == "running")
    settled = _settled_outcome(v)
    if settled is not None:
        outcome, ended_by = settled
        if running:
            return Plan(reasons=reasons)
        return Plan(round_outcome=outcome, ended_by=ended_by, reasons=reasons)

    ready, skips = [], []
    for n in v.order:
        if v.status[n] != "pending":
            continue
        ins = v.in_edges(n)
        verdicts = [v.taken(e) for e in ins]
        join = v.g.nodes[n].get("join", "all")
        go = not ins or (any(verdicts) if join == "any" else (None not in verdicts and any(verdicts)))
        if not go:
            if ins and None not in verdicts:
                skips.append(Skip(n, "入边条件都不满足"))
                v.status[n] = "skipped"  # 本次 plan 内向下游传播
            continue
        attempt = v.next_attempt[n]
        ups = [e["from"] for e, t in zip(ins, verdicts) if t]
        inputs = v.inputs(n)
        if v.g.kind(n) == "gate" and _gate_output(v, n, ups, attempt) is None:
            return Plan(skip=tuple(skips), pause=_gate_pause(v, n, attempt, inputs), reasons=reasons)
        ready.append(Ready(n, attempt, inputs))

    ready = _admit(v, ready, max_parallel, max_parallel_writers)
    if not ready and not running and all(v.status[n] in ("ok", "fail", "skipped") for n in v.order):
        routed = any(v.status[n] == "fail" for n in v.order)  # 走过失败分流：验证没通过
        return Plan(skip=tuple(skips), round_outcome="failure" if routed else "success", reasons=reasons)
    return Plan(ready=tuple(ready), skip=tuple(skips), reasons=reasons)


def _admit(v: _View, ready: list[Ready], max_parallel: int | None, max_writers: int) -> list[Ready]:
    """按拓扑顺序放行。三类节点：
    - 写树（agent/program，即 WRITERS）：一次一个（2026-10-29，§17"写者也串行"）。写者的 changed_files 是
      diff(tree_before, tree_after)，共享一个工作树时并行写者分不清谁改了什么，按路径撤回与中断回滚都没有可信依据；
      在每个写者有自己的工作树之前，max_writers 只能把上限再调低，不能调高到 MAX_WRITERS 以上；
    - 读树（check/judge，跑时核对 tree_before/after）：与写树互斥——有写者在跑或刚放行就不派，反之亦然；
      读树之间也串行（2026-10-29，§17）：共享同一个工作树时，一个读者留下的临时文件会进另一个读者的
      tree_before，回滚与中断恢复就没有可信起点；一次只跑一个，每个读者的 tree_before 都是稳定的树；
    - 不碰树（model/notify/gate）：随时可派，受 max_parallel。
    max_parallel 管读树与不碰树两类的合计，各类扣掉已在跑的。"""
    def running(kinds) -> int:
        return sum(1 for n in v.order if v.status[n] == "running" and v.g.kind(n) in kinds)
    writers, readers = running(WRITERS), running(READERS)
    room_w = min(max_writers, MAX_WRITERS) - writers
    room_p = None if max_parallel is None else max_parallel - sum(
        1 for n in v.order if v.status[n] == "running" and v.g.kind(n) not in WRITERS)
    out = []
    for r in ready:
        kind = v.g.kind(r.node)
        if kind in WRITERS:
            if room_w <= 0 or readers:
                continue
            room_w, writers = room_w - 1, writers + 1
        else:
            if kind in READERS and (writers or readers):
                continue
            if room_p is not None:
                if room_p <= 0:
                    continue
                room_p -= 1
            if kind in READERS:
                readers += 1
        out.append(r)
    return out


def _settled_outcome(v: _View) -> tuple[str, str | None] | None:
    """本轮是否已定局。返回 (outcome, ended_by)；ended_by 是真正收尾的 ends 节点（失败分流定局时没有）。
    定局规则（与声明顺序无关）：终结失败的节点没有任何出边被走 → failure；同一轮只要有 ends=failure 的
    节点完成就是 failure；多个 ends=success 完成取最先完成的（按结束事件的 seq）。"""
    for n in v.order:
        if v.status[n] == "fail" and v.final(n) and not any(v.taken(e) for e in v.out_edges(n)):
            return "failure", None
    done = [n for n in v.order if v.g.nodes[n].get("ends") and v.status[n] == "ok"]
    if not done:
        return None
    seq = lambda n: (v.raw(n) or EMPTY).get("finished_seq") or 0  # noqa: E731
    fails = [n for n in done if v.g.nodes[n]["ends"] == "failure"]
    if fails:
        return "failure", min(fails, key=seq)
    return "success", min(done, key=seq)

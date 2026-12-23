"""画面的纯函数：(loop, state, events[:seq]) → 各 widget 的文本数据。不依赖 Textual，不做 IO。

- 所有数字从 State 或事件读；token 按 ledger 逐次尝试选字段再求和；"已用时间"= 当前 seq 那条事件的 ts − run 开始时间。
- loop 可以是 None（回放没有 loop.json）：节点按在日志里第一次出现的顺序排。
- order 是 services.explain 给的节点序 [{num, node, text}]（拓扑波次）；交接态与 services.progress 共用同一个只读判断。
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from graphlib import TopologicalSorter
from typing import Any, Mapping, Sequence

from pulseloop.kernel.events import finished_words   # 纯函数：终态一句与 because/progress 同出一处（interfaces/AGENTS.md 例外）
from pulseloop.services.progress import HANDOFF, awaiting_runner

SYMBOL = {"pending": "○", "running": "●", "finished": "✓", "failed": "✗", "retry_scheduled": "↻",
          "interrupted": "↻", "skipped": "⊘"}
WAITING = "⏸"
KIND = {"agent": "智能体", "program": "程序", "check": "检查", "judge": "评审", "gate": "关卡",
        "model": "模型", "notify": "通知"}
# 每种暂停原因自己的标题和提示（§11：每种在 TUI 上有不同提示）
PAUSE = {
    "plan_review": ("计划审阅", "看一眼计划再放行"),
    "action_permission": ("动作许可", "节点要做一件需要许可的事"),
    "blocked": ("卡住了", "评审拿不准，需要人判断"),
    "merge_review": ("合并审阅", "本轮产出要进目标分支，批准后发布"),
    "select_frontier": ("选支线", "按数字键选一条支线继续"),
    "boundary_violation": ("越界", "节点碰了边界外的东西，选怎么处理"),
    "budget_exceeded": ("预算用完", "继续会超预算"),
    "no_progress": ("没有进展", "连续几轮没变好，换个起点或停下"),
}
NO_EXECUTOR_OPTION = "恢复后继续"   # 与 kernel.events.NO_EXECUTOR_OPTION_LABEL 同一写法（render 不 import 内核，测试核对两边一致）


def no_executor(reason: str, options: Sequence[Mapping] | None, flag=None) -> bool:
    """budget_exceeded 暂停若来自执行者调度（选不出候选），不是预算问题：
    新日志看 payload 的 no_executor 字段（flag），旧日志没有它，退回选项里固定的继续写法。"""
    if flag is not None:
        return bool(flag) and reason == "budget_exceeded"
    return reason == "budget_exceeded" and any(o.get("label") == NO_EXECUTOR_OPTION for o in options or ())


def pause_title(step: Mapping) -> str:
    """模拟路径里暂停步骤的标题；调度器选不出执行者的另写，不用"预算用完"。"""
    if step.get("no_executor"):
        return "没有可用的执行者"
    return PAUSE.get(step.get("reason"), (step.get("reason"),))[0]


DECISION = {"continue": "继续", "pause": "暂停", "stop": "停", "restart": "重开"}
STATUS = {"empty": "等待事件", "running": "运行中", "paused": "暂停等人", "finished": "已结束"}


class BLANK:
    """还没有任何事件时的状态替身（只有 render 读的那几个字段）。"""
    status, run, round, branch, pause, result = "empty", None, 0, None, None, None
    nodes: Mapping = {}
    usage: Mapping = {}
    ledger: Mapping = {}
    frontier: tuple = ()


@dataclass(frozen=True)
class Frame:
    header: str
    nodes: list[str]
    events: list[str]
    timeline: str
    pause: dict | None = None
    detail: list[str] = field(default_factory=list)


def _get(m: Any, *path: str, default: Any = None) -> Any:
    for k in path:
        if not isinstance(m, Mapping) or k not in m:
            return default
        m = m[k]
    return m


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.upper().replace("Z", "+00:00"))


def tokens(usage: Mapping | None) -> int | None:
    """同 inspect 的口径：有 total_tokens 取它，否则 input+output；都没有返回 None（不显示 0）。"""
    if not usage:
        return None
    if "total_tokens" in usage:
        return usage["total_tokens"]
    if "input_tokens" in usage or "output_tokens" in usage:
        return usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    return None


def usage_text(usage: Mapping | None) -> str:
    """State 的汇总用量（costs 按币种）→ "127 tok 0.03 USD"。日志里没有的不显示。"""
    parts = []
    t = tokens(usage)
    if t is not None:
        parts.append(f"{t} tok")
    for cur, amount in (_get(usage, "costs") or {}).items():
        parts.append(f"{amount:g} {cur}")
    if usage and "seconds" in usage:          # backend 不报 token 时按时间（§17 用量）
        parts.append(f"{usage['seconds']:.1f}s")
    return " ".join(parts) or "-"


def cost_text(usage: Mapping | None, loop: Mapping | None) -> str:
    """花费 / 预算。花费只取日志里有的币种；预算来自 loop 定义。"""
    costs = _get(usage, "costs") or {}
    spent = " + ".join(f"{v:g} {k}" for k, v in costs.items()) or "-"
    cap = _get(loop, "boundary", "budget", "cost")
    return f"花费 {spent}" + (f" / {cap:g} {_get(loop, 'boundary', 'budget', 'currency', default='USD')}" if cap else "")


def first_sentence(text: str) -> str:
    for i, ch in enumerate(text):
        if ch in "。！？\n" or (ch in ".!?" and (i + 1 == len(text) or text[i + 1] == " ")):
            return text[:i + 1].strip()
    return text.strip()


def result_line(result: Mapping | None) -> str:
    """一句话结果：check 的 summary（没有就 status）、judge/gate 的 verdict、agent 的 summary 首句；失败给错误。"""
    if not result:
        return ""
    if result.get("status") == "failed":
        err = result.get("error") or {}
        return f"失败 {err.get('kind', '')}：{err.get('message', '')}".strip("：")
    out = result.get("output") or {}
    kind = result.get("kind")
    if kind == "check":
        return out.get("summary") or f"status={out.get('status')}，{len(out.get('findings') or [])} 条 findings"
    if kind in ("judge", "gate"):
        return f"verdict={out.get('verdict')}" + (f"（{out['decided_by']}）" if out.get("decided_by") else "")
    if kind == "agent":
        return first_sentence(str(out.get("summary") or f"改了 {len(out.get('changed_files') or [])} 个文件"))
    if kind == "notify":
        return "已送达" if out.get("delivered") else "未送达"
    return first_sentence(str(out.get("summary") or f"输出 {len(out)} 个字段"))


def node_order(loop: Mapping | None, order: Sequence[Mapping] | None, events: Sequence[Mapping]) -> list[tuple[str, str]]:
    """[(编号, 节点)]。有 explain 的波次序就用它，否则按日志里第一次出现的顺序。"""
    if order:
        return [(o["num"], o["node"]) for o in order]
    seen: list[str] = list((loop or {}).get("nodes") or {})
    for ev in events:
        if ev.get("node") and ev["node"] not in seen:
            seen.append(ev["node"])
    return [(str(i), n) for i, n in enumerate(seen, 1)]


def max_rounds(loop: Mapping | None) -> int | None:
    if loop is None:
        return None
    m = _get(loop, "iteration", "max_rounds", default=1)
    b = _get(loop, "boundary", "budget", "rounds")
    return min(m, b) if b else m


def header(loop: Mapping | None, state: Any, events: Sequence[Mapping]) -> str:
    run = state.run or {}
    name = run.get("loop_name") or (loop or {}).get("name") or "?"
    title = (loop or {}).get("title")
    m = max_rounds(loop)
    status = HANDOFF if awaiting_runner(state) else STATUS.get(state.status, state.status)
    if state.result:
        status += f"（{finished_words(state.result['status'], state.result['stop_reason'], run.get('reason'))}）"
    branch = state.branch or "-"
    if len(state.frontier) > 1:
        branch += f"（前沿 {len(state.frontier)} 条）"
    budget = _get(loop, "boundary", "budget", "minutes")
    elapsed = "-"
    if run.get("started_at") and events:
        sec = max(0.0, (_ts(events[-1]["ts"]) - _ts(run["started_at"])).total_seconds())
        elapsed = f"{int(sec // 60)}m{sec % 60:04.1f}s"
    attempts = [t for book in state.ledger.values() for u in book.values() if (t := tokens(u)) is not None]
    t = sum(attempts) if attempts else None
    parts = [f"{name}" + (f"·{title}" if title else ""), f"run {run.get('run_id', '-')}",
             f"轮 {state.round}/{m if m is not None else '?'}", f"支线 {branch}",
             f"用量 {t if t is not None else '-'} tok", cost_text(state.usage, loop),
             f"已用 {elapsed}" + (f" / {budget}m" if budget else ""), status]
    return " │ ".join(parts)


def _ancestor_retries(loop: Mapping | None, nodes: Mapping) -> dict[str, int]:
    """按拓扑序传播祖先的最大 retry_seq，当前节点自己的重试只影响其后代。"""
    parents = defaultdict(list)
    for edge in (loop or {}).get("edges", ()):
        parents[edge["to"]].append(edge["from"])
    latest: dict[str, int] = {}
    for node in TopologicalSorter(parents).static_order():
        latest[node] = max((max(latest[parent], nodes.get(parent, {}).get("retry_seq") or -1)
                            for parent in parents[node]), default=-1)
    return latest


def _obsolete(ns: Mapping, retry_seq: int) -> bool:
    if ns.get("status") == "skipped":
        return ns.get("last_result") is not None
    if ns.get("status") not in ("finished", "failed"):
        return False
    since = ns.get("since") if ns.get("since") is not None else -1
    return retry_seq > since


def effective_result(ns: Mapping) -> Mapping | None:
    """人的 override 只作用于同一 attempt 的 judge/gate needs_human；原日志不改写。"""
    r, override = ns.get("last_result"), ns.get("override")
    if r and r.get("attempt") != ns.get("attempts"):
        return None
    if r and r.get("kind") in ("judge", "gate") and _get(r, "output", "verdict") == "needs_human":
        if override and override["attempt"] == ns["attempts"]:
            verdict = "pass" if override["action"] == "approve" else "block" if r["kind"] == "judge" else "fail"
            return {**r, "output": {**r["output"], "verdict": verdict, "decided_by": override["by"]}}
    return r


def node_rows(loop: Mapping | None, order: Sequence[tuple[str, str]], state: Any, *, selected: str | None = None,
              expert: bool = False) -> list[str]:
    branch = state.branch or "main"
    nodes = state.nodes.get(branch, {}) if state.nodes else {}
    pause = state.pause
    retries = _ancestor_retries(loop, nodes)
    rows = []
    for num, n in order:
        ns = nodes.get(n) or {}
        status = ns.get("status", "pending")
        sym = SYMBOL.get(status, "?")
        r = effective_result(ns)
        summary = result_line(r)
        if _obsolete(ns, retries.get(n, -1)):
            sym, summary = "⊘", "作废"
        elif status == "finished" and r and r.get("kind") in ("check", "judge", "gate"):
            verdict = _get(r, "output", "status" if r.get("kind") == "check" else "verdict")
            if verdict in ("fail", "block"):
                sym = "✗"
            elif verdict == "needs_human":
                sym = WAITING
        if pause and pause.get("node") == n and pause.get("branch") == branch and pause.get("answer") is None:
            sym = WAITING
        kind = KIND.get(_get(loop, "nodes", n, "kind", default=""), _get(ns, "last_result", "kind", default="") or "")
        attempt = f"#{ns['attempts']}" if ns.get("attempts") else "  "
        mark = "›" if n == selected else " "
        rows.append(f"{mark}{num:>3} {sym} {n:<12} {kind:<4} {attempt:<3} {usage_text(ns.get('usage')):<14} "
                    f"{summary}".rstrip())
        r = ns.get("last_result")
        if expert and r:
            ws = r.get("workspace") or {}
            rows.append(f"        input {r.get('input_digest', '')[:19]}  tree {str(ws.get('tree_before', ''))[:7]}"
                        f"→{str(ws.get('tree_after', ''))[:7]}  out {str(r.get('output_digest', ''))[:19]}")
    return rows


def payload_digest(payload: Mapping, width: int = 100) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text if len(text) <= width else text[:width - 1] + "…"


EventCache = dict[tuple[int, bool], tuple[str, ...]]


def event_rows(events: Sequence[Mapping], *, expert: bool = False, cache: EventCache | None = None) -> list[str]:
    rows = []
    for ev in events:
        key = ev["seq"], expert
        cached = cache.get(key) if cache is not None else None
        if cached is None:
            t = ev["ts"][11:23]
            line = f"{ev['seq']:>4} {t} {ev['type']:<17} {ev.get('node') or '-':<10} {ev['because']}"
            cached = (line, f"      {payload_digest(ev['payload'])}") if expert else (line,)
            if cache is not None:
                cache[key] = cached
        rows.extend(cached)
    return rows


def timeline(seq: int, total: int, *, width: int = 40, follow: bool = True) -> str:
    filled = round(width * seq / total) if total else 0
    tail = "跟随最新" if follow else "已回看，End 回到最新"
    return f"seq {seq}/{total} [{'█' * filled}{'░' * (width - filled)}] {tail}"


def pause_card(state: Any) -> dict | None:
    """暂停卡片：标题与提示按 reason，按键就是 paused.options（key label action）。"""
    p = state.pause
    if p is None:
        return None
    title, hint = PAUSE.get(p["reason"], (p["reason"], ""))
    if no_executor(p["reason"], p["options"], p.get("no_executor")):   # 调度器选不出执行者：不是预算问题，直接显示 prompt 里的原因和恢复时间
        title, hint = "没有可用的执行者", "恢复或处理好之后按继续键；也可以停止运行"
    card = {"seq": p["seq"], "reason": p["reason"], "title": title, "hint": hint, "prompt": p["prompt"],
            "node": p.get("node"), "options": [dict(o) for o in p["options"]],
            "frontier": list(p.get("frontier") or []), "answer": p.get("answer")}
    return card


def card_lines(card: Mapping, *, live: bool) -> list[str]:
    lines = [f"⏸ {card['title']}（第 {card['seq']} 号暂停" + (f"，节点 {card['node']}" if card["node"] else "") + "）",
             card["prompt"], card["hint"]]
    lines.append("   ".join(f"[{o['key']}] {o['label']}" for o in card["options"]))
    if card["frontier"]:
        lines.append("   ".join(f"[{i}] {b}" for i, b in enumerate(card["frontier"], 1)))
        if len(card["frontier"]) >= 10:
            lines.append("输入编号后按 Enter 确认；Backspace 修改，Esc 清空")
    if card["answer"]:
        lines.append(f"已回答：{card['answer']}")
    elif not live:
        lines.append("回放只读：按键不会回答")
    return lines


def decision_text(step: Mapping) -> str:
    """模拟路径里的轮间决定：决定：停（已跑满 max_rounds=1）。"""
    action = DECISION.get(step.get("action"), step.get("action") or "?")
    return f"决定：{action}" + (f"（{step['reason']}）" if step.get("reason") else "")


def detail(loop: Mapping | None, order: Sequence[Mapping] | None, node: str | None, state: Any, *,
           explained: Mapping | None = None, sim: Mapping | None = None, expert: bool = False) -> list[str]:
    """右上详情：选中节点的 explain 句子与参数；设计态附 simulate 的预计路径与暂停点；专家模式附编译后的边。"""
    lines: list[str] = []
    text = next((o["text"] for o in order or () if o["node"] == node), None)
    if text:
        lines.append(text)
    nd = _get(loop, "nodes", node)
    if nd and (sim is not None or expert):
        lines.append("参数 " + payload_digest(nd.get("params") or {}, 200))
    if sim is not None:
        steps = []
        for s in sim.get("path", []):
            steps.append({"run": f"{s.get('node')}#{s.get('attempt')}", "skip": f"跳过 {s.get('node')}",
                          "retry": f"重试 {s.get('node')}", "pause": f"⏸{s.get('node') or ''}（{pause_title(s)}）",
                          "publish": f"发布→{s.get('to')}", "decision": decision_text(s)}.get(s["step"], s["step"]))
        lines.append("预计路径：" + " → ".join(steps))
        lines.append("会暂停：" + ("；".join(f"{p.get('node') or '轮末'} {pause_title(p)}：{p['prompt']}"
                                         for p in sim.get("pauses", [])) or "不会"))
        if sim.get("never_reached"):
            lines.append("走不到：" + "、".join(sim["never_reached"]))
        lines += [f"问题：{p.get('node') or ''} {p['message']}" for p in sim.get("problems", [])]
    if expert and explained:
        lines.append("编译后的边：")
        lines += [f"  {e}" for e in explained.get("edges", [])]
        lines += [f"  retry {n}：{json.dumps(r, ensure_ascii=False, sort_keys=True)}" for n, r in explained.get("retry", {}).items()]
    return lines


def frame(loop: Mapping | None, state: Any, events: Sequence[Mapping], *, order: Sequence[Mapping] | None = None,
          total: int | None = None, follow: bool = True, selected: str | None = None, expert: bool = False,
          explained: Mapping | None = None, sim: Mapping | None = None, event_cache: EventCache | None = None) -> Frame:
    """一帧画面。state = fold(events)，events = 全日志[:seq]；total 是全日志长度（时间轴分母）。"""
    nodes = node_order(loop, order, events)
    sel = selected or (nodes[0][1] if nodes else None)
    return Frame(header=header(loop, state, events),
                 nodes=node_rows(loop, nodes, state, selected=sel, expert=expert),
                 events=event_rows(events, expert=expert, cache=event_cache),
                 timeline=timeline(len(events), total if total is not None else len(events), follow=follow),
                 pause=pause_card(state),
                 detail=detail(loop, order, sel, state, explained=explained, sim=sim, expert=expert))

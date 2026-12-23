"""事件构造。每种事件一个函数，返回填好 schema、id、because 的 dict。

- ts 由调用方传入（内核不读时钟）；seq 填 0，由 store 追加时分配。
- id = sha256(canonical_json({run_id, type, round, branch, node, attempt, payload}))，不含 ts、seq、because。
  node/attempt 缺省时以 null 参与计算。
- because 由 BECAUSE 句式表确定性生成，只看事件自身字段。TUI 和 explain 复用这些表。
"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from .executors import label as executor_label

SCHEMA = "pulseloop.event/2"


def canonical_json(obj: Any) -> bytes:
    """规范 JSON：键排序、无空白、保留非 ASCII、UTF-8。所有 digest 都用它。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def digest(obj: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(obj)).hexdigest()


def event_id(run_id: str, type: str, round: int, branch: str, node: str | None, attempt: int | None, payload: dict) -> str:
    return digest({"run_id": run_id, "type": type, "round": round, "branch": branch,
                   "node": node, "attempt": attempt, "payload": payload})


# ---- 句式表 ----
STOP_REASON_LABEL = {"goal_reached": "目标达成", "budget": "预算用完", "rounds": "轮次用完",
                     "no_progress": "没有进展", "human": "人工终止", "unrecoverable": "不可恢复的错误"}
PAUSE_REASON_LABEL = {"plan_review": "计划审阅", "action_permission": "动作许可", "blocked": "卡住了",
                      "merge_review": "合并审阅", "select_frontier": "选支线", "boundary_violation": "越界",
                      "budget_exceeded": "预算超了", "no_progress": "没有进展"}
HUMAN_ACTION_LABEL = {"approve": "批准", "reject": "驳回", "stop": "停止",
                      "select": "选支线", "allow": "放行并记录", "revert_files": "只回滚越界文件",
                      "reject_round": "整轮不收", "note": "留言", "continue": "继续", "restart": "重启"}
SKIP_REASON_LABEL = {"not_logged_in": "未登录", "cooling_down": "冷却中", "window_exhausted": "窗口额度用完",
                     "capability_mismatch": "能力不符", "not_in_any_subscription": "不属于任何额度源"}
ACCEPTED_BY_LABEL = {"builtin": "内置规则验证", "program": "程序验证", "judge": "模型", "none": "无"}
RESOLVER_LABEL = {"human": "人", "judge": "模型", "policy": "策略"}
RUN_STATUS_LABEL = {"success": "成功", "failure": "失败", "stopped": "已停止"}
OUTCOME_LABEL = {"success": "成功", "failure": "失败"}
USAGE_LABEL = {"input_tokens": "输入 {} token", "output_tokens": "输出 {} token", "cache_read_tokens": "缓存读 {} token",
               "cache_write_tokens": "缓存写 {} token", "total_tokens": "共 {} token", "seconds": "{} 秒"}

NO_EXECUTOR_OPTION_LABEL = "恢复后继续"   # 执行者调度选不出候选而暂停时，"继续"选项的固定写法：reason 复用 budget_exceeded，靠它区分来源


def is_no_executor_pause(reason: str, options, no_executor=None) -> bool:
    """budget_exceeded 暂停是预算超了（轮间 decide）还是"没有可用的执行者"（调度器）：
    新日志看 paused payload 的 no_executor 字段；旧日志没有它，退回选项里固定的继续写法。"""
    if no_executor is not None:
        return bool(no_executor) and reason == "budget_exceeded"
    return reason == "budget_exceeded" and any(o.get("label") == NO_EXECUTOR_OPTION_LABEL for o in options or ())


BECAUSE = {
    "run_started": "开始运行 {loop_name}",
    "run_started.resumed": "从第 {resumed_from_seq} 号事件之后恢复运行 {loop_name}",
    "round_started": "第 {round} 轮开始，支线 {branch}",
    "node_started": "{node} 开始第 {attempt} 次尝试",
    "executor_selected": "{node} 第 {attempt} 次尝试选用 {executor}（额度源 {subscription}）",
    "executor_selected.skipped": "{node} 第 {attempt} 次尝试选用 {executor}（额度源 {subscription}），跳过 {count} 个候选：{items}",
    "node_progress": "{node} 仍在运行",
    "node_progress.usage": "{node} 报告用量：{usage}",
    "node_progress.note": "{node}：{note}",
    "node_progress.lines": "{node} 已输出 {lines} 行",
    "node_finished": "{node} 第 {attempt} 次尝试完成：{summary}",
    "node_failed": "{node} 第 {attempt} 次尝试失败（{error_kind}）：{error_message}",
    "node_failed.quota": "{node} 的 {executor}额度用完（第 {attempt} 次尝试）{recovery}",
    "node_skipped": "{node} 被跳过：入边条件都不满足",
    "retry_scheduled": "{trigger} 未通过，回到 {node} 重跑，第 {next_attempt} 次尝试，还剩 {remaining} 次",
    "retry_scheduled.infra": "{note}",
    "retry_scheduled.switch": "{node} 额度用完，换执行者原地重跑，第 {next_attempt} 次尝试，还可切换 {remaining} 次",
    "retry_scheduled.switch_note": "{note}",
    "boundary_violation": "{node} 越界 {count} 处：{items}",
    "boundary_resolved": "{resolver}裁决第 {violation_seq} 号越界：{resolution}",
    "paused": "暂停（{reason}）：{prompt}",
    "paused.no_executor": "暂停（没有可用的执行者）：{prompt}",
    "human_action": "{by} 选择{action}",
    "human_action.via": "{by} 在 {via} 选择{action}",
    "resumed": "第 {pause_seq} 号暂停已解除，继续",
    "round_finished.accepted": "第 {round} 轮{outcome}，由{accepted_by}接纳",
    "round_finished.rejected": "第 {round} 轮{outcome}，不接纳",
    "decision.continue": "决定继续下一轮",
    "decision.pause": "决定暂停等人（{pause_reason}）",
    "rule_evaluated": "iteration 的 {slot} 程序跑了一次，返回 {output}",
    "rule_evaluated.invalidated": "iteration 的 {slot} 程序跑了一次，改了树或越界，输出作废：{output}",
    "round_candidate": "第 {round} 轮候选树 {tree}，改了 {count} 个文件",
    "round_candidate.unknown": "第 {round} 轮候选树 {tree}",
    "decision.stop": "决定停止：{stop_reason}",
    "decision.restart": "决定重启，起点 {restart_from}",
    "branch_created": "从支线 {from_branch} 分出 {branch}",
    "branch_pruned": "剪掉支线 {branch}",
    "published": "第 {round} 轮被接纳的 {commit} 已发布到 {to}（原来是 {previous}）",
    "published.unchanged": "第 {round} 轮无改动，{to} 未变（仍是 {commit}）",
    "run_finished": "运行结束：{status}，原因：{cause}",
}


def usage_text(usage: dict) -> str:
    parts = [USAGE_LABEL[k].format(usage[k]) for k in USAGE_LABEL if k in usage]
    if "cost" in usage:
        parts.append(f"{usage['cost']} {usage.get('currency', '')}".strip())
    return "，".join(parts) or "无"


def result_summary(result: dict) -> str:
    out = result.get("output") or {}
    kind = result.get("kind")
    if kind == "check":
        return f"status={out.get('status')}，{len(out.get('findings', []))} 条 findings"
    if kind in ("judge", "gate"):
        return f"verdict={out.get('verdict')}"
    if kind == "agent":
        return f"改了 {len(out.get('changed_files', []))} 个文件"
    if kind == "notify":
        return "已送达" if out.get("delivered") else "未送达"
    return f"输出 {len(out)} 个字段"


def finished_cause(stop_reason: str, reason: str | None) -> str:
    """终态的原因：原因名，再用"；"接 reason；reason 里已有一段就是原因名或以"原因名："开头（轮次用完：…）就只写 reason，不重复。"""
    label = STOP_REASON_LABEL.get(stop_reason, stop_reason)
    if not reason:
        return label
    named = any(part == label or part.startswith(f"{label}：") for part in reason.split("；"))
    return reason if named else f"{label}；{reason}"


def finished_words(status: str, stop_reason: str, reason: str | None) -> str:
    """终态一句"成功，轮次用完：2 轮里接纳 2 轮、发布 0 次"：progress 状态行、inspect、CLI --wait 与 TUI 标题共用。"""
    return f"{RUN_STATUS_LABEL.get(status, status)}，{finished_cause(stop_reason, reason)}"


def because(type: str, round: int, branch: str, node: str | None, attempt: int | None, payload: dict) -> str:
    """确定性生成一句人话。只依赖事件自身字段。"""
    p = payload
    f: dict[str, Any] = {"round": round, "branch": branch, "node": node, "attempt": attempt}
    key = type
    if type == "run_started":
        f["loop_name"] = p["loop_name"]
        if "resumed_from_seq" in p:
            key, f["resumed_from_seq"] = "run_started.resumed", p["resumed_from_seq"]
    elif type == "executor_selected":
        f["executor"], f["subscription"] = executor_label(p["executor"]), p["subscription"]
        if p["skipped"]:
            key, f["count"] = "executor_selected.skipped", len(p["skipped"])
            f["items"] = "；".join(f"{executor_label(s['executor'])}（{SKIP_REASON_LABEL[s['reason']]}）" for s in p["skipped"])
    elif type == "node_progress":
        if "note" in p:
            key, f["note"] = "node_progress.note", p["note"]
        elif "lines" in p:
            key, f["lines"] = "node_progress.lines", p["lines"]
        elif "usage" in p:
            key, f["usage"] = "node_progress.usage", usage_text(p["usage"])
    elif type == "node_finished":
        f["summary"] = result_summary(p["result"])
    elif type == "node_failed":
        err = p["result"].get("error", {})
        f["error_kind"], f["error_message"] = err.get("kind"), err.get("message")
        if err.get("kind") == "quota_exhausted":
            key = "node_failed.quota"
            call = p["result"].get("call") or {}
            who = call.get("provider")
            f["executor"] = (f"{who}（{call['model']}）" if who and call.get("model") else f"{who} " if who else "执行者")
            if err.get("reset_at"):
                f["recovery"] = f"，预计 {err['reset_at']} 恢复"
            elif err.get("retry_after_seconds") is not None:
                f["recovery"] = f"，建议 {int(err['retry_after_seconds'])} 秒后再试"
            else:
                f["recovery"] = ""
    elif type == "retry_scheduled":
        f.update({"trigger": p["trigger"], "next_attempt": p["next_attempt"], "remaining": p["remaining"]})
        note = p.get("note") or ""
        if p.get("switch"):
            key = "retry_scheduled.switch"
            if note:
                key, f["note"] = "retry_scheduled.switch_note", note
        elif note.startswith(infra_retry_prefix(node)):
            key, f["note"] = "retry_scheduled.infra", note
    elif type == "boundary_violation":
        vs = p["violations"]
        f["count"] = len(vs)
        f["items"] = "；".join(f"{v['rule']} {v.get('path') or v.get('command') or ''}".strip() + f"（{v['action']}）" for v in vs)
    elif type == "boundary_resolved":
        f["resolver"] = RESOLVER_LABEL[p["resolver"]]
        f["resolution"] = HUMAN_ACTION_LABEL[p["resolution"]]
        f["violation_seq"] = p["violation_seq"]
    elif type == "paused":
        f["reason"], f["prompt"] = PAUSE_REASON_LABEL[p["reason"]], p["prompt"]
        if is_no_executor_pause(p["reason"], p.get("options"), p.get("no_executor")):
            key = "paused.no_executor"
    elif type == "human_action":
        f["by"], f["action"] = p["by"], HUMAN_ACTION_LABEL[p["action"]]
        if "via" in p:
            key, f["via"] = "human_action.via", p["via"]
    elif type == "resumed":
        f["pause_seq"] = p["pause_seq"]
    elif type == "round_finished":
        key = "round_finished.accepted" if p["accepted"] else "round_finished.rejected"
        f["outcome"], f["accepted_by"] = OUTCOME_LABEL[p["outcome"]], ACCEPTED_BY_LABEL[p["accepted_by"]]
    elif type == "decision":
        key = f"decision.{p['action']}"
        f["stop_reason"] = STOP_REASON_LABEL.get(p.get("stop_reason", ""), "")
        f["restart_from"] = p.get("restart_from")
        f["pause_reason"] = PAUSE_REASON_LABEL.get(p.get("pause_reason", ""), "")
    elif type == "published":
        f.update(to=p["to"], commit=p["commit"][:7], previous=p["previous"][:7])
        if p["commit"] == p["previous"]:
            key = "published.unchanged"
    elif type == "rule_evaluated":
        text = canonical_json(p["output"]).decode("utf-8")
        f["slot"], f["output"] = p["slot"], text if len(text) <= 80 else text[:79] + "…"
        if p.get("invalidated"):
            key = "rule_evaluated.invalidated"
    elif type == "round_candidate":
        f["tree"] = p["tree"][:7]
        if "changed_files" in p:
            f["count"] = len(p["changed_files"])
        else:
            key = "round_candidate.unknown"
    elif type == "branch_created":
        f["from_branch"] = p["from_branch"]
    elif type == "run_finished":
        f["status"], f["cause"] = RUN_STATUS_LABEL[p["status"]], finished_cause(p["stop_reason"], p.get("reason"))
    text = BECAUSE[key].format(**f)
    if type == "retry_scheduled" and "restored_paths" in p:   # 按路径回滚：树不等于任何 tree_before，不能说"恢复到…开始前"
        kept = "、".join(p.get("kept_writers") or ())
        text += (f"；已撤回 {node} 改的 {len(p['restored_paths'])} 个文件"
                 + (f"（保留 {kept} 的结果）" if kept else "") + f"，工作树现为 {p['restored_tree'][:7]}")
    elif type == "retry_scheduled" and "restored_tree" in p:
        text += f"；工作树已恢复到 {node} 第 {attempt} 次尝试开始前（{p['restored_tree'][:7]}）"
    if type == "human_action" and "note" in p:
        text += f"，留言：{p['note']}"
    return text


def make(type: str, *, run_id: str, ts: str, round: int, branch: str, payload: dict,
         node: str | None = None, attempt: int | None = None) -> dict:
    """通用构造。payload 顶层值为 None 的键视为没给，去掉；payload 深拷贝，调用方之后改不影响 id。"""
    payload = {k: copy.deepcopy(v) for k, v in payload.items() if v is not None}
    ev: dict[str, Any] = {"schema": SCHEMA, "id": event_id(run_id, type, round, branch, node, attempt, payload),
                          "seq": 0, "ts": ts, "run_id": run_id, "type": type, "round": round, "branch": branch}
    if node is not None:
        ev["node"] = node
    if attempt is not None:
        ev["attempt"] = attempt
    ev["because"] = because(type, round, branch, node, attempt, payload)
    ev["payload"] = payload
    return ev


# ---- 每种事件一个构造函数 ----
# 公共参数：run_id, ts, round, branch；节点事件另有 node, attempt。

def run_started(*, run_id, ts, loop_name, loop_digest, vars, workspace, baseline_commit,
                resumed_from_seq=None, round=1, branch="main"):
    return make("run_started", run_id=run_id, ts=ts, round=round, branch=branch, payload={
        "loop_name": loop_name, "loop_digest": loop_digest, "vars": vars, "workspace": workspace,
        "baseline_commit": baseline_commit, "resumed_from_seq": resumed_from_seq})


def round_started(*, run_id, ts, round, branch, base_commit, base_tree, parent_round=None):
    return make("round_started", run_id=run_id, ts=ts, round=round, branch=branch, payload={
        "base_commit": base_commit, "base_tree": base_tree, "parent_round": parent_round})


def node_started(*, run_id, ts, round, branch, node, attempt, input_digest, session_id=None, tree_before=None):
    """tree_before：尝试开始时的工作树。中断恢复按它回滚，不退到整轮起点。"""
    return make("node_started", run_id=run_id, ts=ts, round=round, branch=branch, node=node, attempt=attempt,
                payload={"input_digest": input_digest, "session_id": session_id, "tree_before": tree_before})


def executor_selected(*, run_id, ts, round, branch, node, attempt, executor, subscription, skipped, pool=None):
    """执行者调度器为 node 的第 attempt 次尝试选定了执行者；skipped 是排在它前面被跳过的候选及原因。
    只记录选择，不改节点状态。"""
    return make("executor_selected", run_id=run_id, ts=ts, round=round, branch=branch, node=node, attempt=attempt,
                payload={"executor": executor, "subscription": subscription, "pool": pool, "skipped": skipped})


def node_progress(*, run_id, ts, round, branch, node, attempt, usage=None, note=None, session_id=None,
                  lines=None, bytes=None):
    """usage、lines、bytes 都是本次尝试到目前为止的累计值，不是增量。session_id：backend 一拿到会话 id 就报。"""
    return make("node_progress", run_id=run_id, ts=ts, round=round, branch=branch, node=node, attempt=attempt,
                payload={"usage": usage, "note": note, "session_id": session_id, "lines": lines, "bytes": bytes})


def node_finished(*, run_id, ts, round, branch, result, charge_id=None):
    """charge_id：带执行者池的尝试记进额度账本的身份（resume 按它补记）；不给就没有，旧日志 id 不变。"""
    return make("node_finished", run_id=run_id, ts=ts, round=round, branch=branch, node=result["node"],
                attempt=result["attempt"], payload={"result": result, "charge_id": charge_id})


def node_failed(*, run_id, ts, round, branch, result, charge_id=None):
    return make("node_failed", run_id=run_id, ts=ts, round=round, branch=branch, node=result["node"],
                attempt=result["attempt"], payload={"result": result, "charge_id": charge_id})


def node_skipped(*, run_id, ts, round, branch, node, attempt=1):
    return make("node_skipped", run_id=run_id, ts=ts, round=round, branch=branch, node=node, attempt=attempt,
                payload={})


def infra_retry_prefix(node):
    """基础设施原地重跑留言的固定开头；生成（infra_retry_note）与 because 的识别共用。"""
    return f"{node} 后端/输出失败，原地重跑第 "


def infra_retry_note(node, count):
    return f"{infra_retry_prefix(node)}{count} 次"


CONTINUE_WORDS = "在原会话里接着改，不撤回改动"   # retry.mode=continue 的人话：because、explain、确认表共用


def retry_scheduled(*, run_id, ts, round, branch, node, attempt, trigger, remaining, note=None, switch=False,
                    restored_tree=None, restored_paths=None, kept_writers=None, mode=None):
    """node 是要重跑的节点（retry.from 或基础设施失败的节点自身），attempt 是它刚结束的尝试号。
    switch=True：额度用完后换执行者原地重跑自身（node == trigger），note 写换了谁。
    restored_tree：重跑前工作树已恢复成的实际树；整树恢复时就是恢复点的 tree_before。
    restored_paths/kept_writers：只按路径回滚时给（2026-10-29）——撤回了哪些路径、保留了哪些写者的结果；
    这时 restored_tree 是回滚后的实际树，because 不写"恢复到…开始前"。
    mode="continue"：retry.mode=continue 的业务重试（2026-11-26），不撤回工作区、不带恢复字段，because 写明接着改；
    方式由 loop 定义（trigger 的 retry.mode）决定，不进 payload，只改这句人话，事件 id 不变。"""
    ev = make("retry_scheduled", run_id=run_id, ts=ts, round=round, branch=branch, node=node, attempt=attempt,
              payload={"trigger": trigger, "next_attempt": attempt + 1, "remaining": remaining, "note": note,
                       "switch": True if switch else None, "restored_tree": restored_tree,
                       "restored_paths": sorted(restored_paths) if restored_paths is not None else None,
                       "kept_writers": sorted(kept_writers) if kept_writers else None})
    if mode == "continue":
        if restored_tree is not None or restored_paths is not None or kept_writers:
            raise ValueError("接着改的重试不撤回工作区，不能带 restored_tree/restored_paths/kept_writers")
        ev["because"] += f"；{CONTINUE_WORDS}"
    return ev


def boundary_violation(*, run_id, ts, round, branch, node, attempt, diff_digest, violations):
    return make("boundary_violation", run_id=run_id, ts=ts, round=round, branch=branch, node=node, attempt=attempt,
                payload={"diff_digest": diff_digest, "violations": violations})


def boundary_resolved(*, run_id, ts, round, branch, violation_seq, resolver, resolution, reasons,
                      reverted=None, pause_seq=None):
    return make("boundary_resolved", run_id=run_id, ts=ts, round=round, branch=branch, payload={
        "violation_seq": violation_seq, "resolver": resolver, "resolution": resolution, "reasons": reasons,
        "reverted": reverted, "pause_seq": pause_seq})


def paused(*, run_id, ts, round, branch, after_seq, reason, prompt, options, frontier=None, node=None, attempt=None,
           no_executor=None, earliest_recovery=None):
    """after_seq：构造时日志的最后一个 seq，参与 id，让内容相同的两次暂停是两个事件。
    node/attempt：挂在某个节点上的暂停（human gate、judge needs_human），人的 approve/reject 记到该节点。
    no_executor/earliest_recovery：执行者调度器选不出候选的轮级暂停（reason 复用 budget_exceeded），
    结构化的"没有可用执行者"标记与最早恢复时刻；显示层优先读它们，旧日志没有时退回选项写法判断。"""
    return make("paused", run_id=run_id, ts=ts, round=round, branch=branch, node=node, attempt=attempt, payload={
        "reason": reason, "prompt": prompt, "options": options, "frontier": frontier, "after_seq": after_seq,
        "no_executor": no_executor, "earliest_recovery": earliest_recovery})


def human_action(*, run_id, ts, round, branch, after_seq, action, by, pause_seq=None, via=None, note=None,
                 selection=None, restart_from=None):
    """after_seq 同 paused：连按两次相同动作是两个事件。"""
    return make("human_action", run_id=run_id, ts=ts, round=round, branch=branch, payload={
        "action": action, "by": by, "pause_seq": pause_seq, "via": via, "note": note,
        "selection": selection, "restart_from": restart_from, "after_seq": after_seq})


def resumed(*, run_id, ts, round, branch, pause_seq):
    return make("resumed", run_id=run_id, ts=ts, round=round, branch=branch, payload={"pause_seq": pause_seq})


def round_finished(*, run_id, ts, round, branch, outcome, tree, accepted, accepted_by, commit=None, metrics=None,
                   ended_by=None):
    """ended_by：真正让本轮结束的节点（带 ends 的那个）；run_finished.outcome 取它的输出。"""
    return make("round_finished", run_id=run_id, ts=ts, round=round, branch=branch, payload={
        "outcome": outcome, "tree": tree, "accepted": accepted, "accepted_by": accepted_by,
        "commit": commit, "metrics": metrics, "ended_by": ended_by})


def decision(*, run_id, ts, round, branch, action, by, rule=None, stop_reason=None, restart_from=None,
             pause_reason=None):
    """action=pause 必带 pause_reason，崩在 decision 与 paused 之间也能恢复。"""
    return make("decision", run_id=run_id, ts=ts, round=round, branch=branch, payload={
        "action": action, "by": by, "rule": rule, "stop_reason": stop_reason, "restart_from": restart_from,
        "pause_reason": pause_reason})


def rule_evaluated(*, run_id, ts, round, branch, after_seq, slot, key, output, usage=None, invalidated=False):
    """iteration 用户程序跑了一次。slot：accept exit pause restart decide restart_from；key：loop 里的 JSON pointer。
    after_seq：构造时日志的最后一个 seq，参与 id，同一程序两次相同返回是两条记录、两笔费用。
    invalidated：程序改了树或越界，输出作废但仍记录。默认 False 时不写进 payload（与 schema 默认一致，旧事件 id 不变）。"""
    return make("rule_evaluated", run_id=run_id, ts=ts, round=round, branch=branch, payload={
        "slot": slot, "key": key, "output": output, "output_digest": digest(output), "usage": usage,
        "after_seq": after_seq, "invalidated": True if invalidated else None})


def round_candidate(*, run_id, ts, round, branch, tree, changed_files=None, after_seq=None):
    """本轮节点工作结束、轮末判定开始前的工作区树。判定程序改树或崩溃重跑都恢复到它。
    after_seq：候选回到本轮先前出现过的树时给，让它与先前那条身份不同。"""
    return make("round_candidate", run_id=run_id, ts=ts, round=round, branch=branch,
                payload={"tree": tree, "changed_files": changed_files, "after_seq": after_seq})


def branch_created(*, run_id, ts, round, branch, from_branch, commit, from_round=None):
    return make("branch_created", run_id=run_id, ts=ts, round=round, branch=branch, payload={
        "from_branch": from_branch, "commit": commit, "from_round": from_round})


def branch_pruned(*, run_id, ts, round, branch):
    return make("branch_pruned", run_id=run_id, ts=ts, round=round, branch=branch, payload={})


def run_finished(*, run_id, ts, round, branch, status, stop_reason, totals, outcome=None, reason=None):
    """reason：人话原因，尤其 unrecoverable 时写具体异常。"""
    return make("run_finished", run_id=run_id, ts=ts, round=round, branch=branch, payload={
        "status": status, "stop_reason": stop_reason, "totals": totals, "outcome": outcome, "reason": reason})


def published(*, run_id, ts, round, branch, to, commit, previous, source=None):
    """被接纳的轮发布到目标分支。只在本支线 round_finished accepted=true 之后。
    source 是被接纳的 commit（必须等于那一轮的 round_finished.commit）；commit 是目标分支实际得到的 commit，
    快进时等于 source，非快进时是合并 commit。不给 source 时视为快进（source = commit）。"""
    return make("published", run_id=run_id, ts=ts, round=round, branch=branch,
                payload={"to": to, "source": source or commit, "commit": commit, "previous": previous})

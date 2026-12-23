"""重试反馈追加到任务后再调用 backend；变更清单统一由公共入口计算。"""
from collections import deque
import os

from pulseloop.kernel.events import digest
from .base import call_backend, keep_reported_model, node
from ..backends import cloud_git
from ..support import as_text, plugin, RuntimeFailure


REDO_TAIL = "最近一次的改动已撤回，工作区是它开始前的样子，请避开这些问题重新做"
CONTINUE_TAIL = "你之前的改动都还在工作区里，在此基础上修改，不要从头重做"
FALLBACK_TAIL = "此前的改动都还在工作区里，请在此基础上修改"


def _relay_enabled(ctx) -> bool:
    env_flag = cloud_git._truthy((ctx.env or {}).get("PULSELOOP_CLOUD_RELAY"))
    if env_flag is False:
        return False
    if ctx.cloud_relay is not None:
        return bool(ctx.cloud_relay)
    if env_flag is not None:
        return env_flag
    return cloud_git._truthy(os.environ.get("PULSELOOP_CLOUD_RELAY")) is True


def _upstream_agent_remote_ref(ctx):
    inputs = ctx.inputs or {}
    if not inputs:
        return None
    loop = ctx.loop or {}
    nodes = loop.get("nodes") or {}
    edges = loop.get("edges") or []
    if edges and ctx.node_id in nodes:
        pred = {n: [] for n in nodes}
        succ = {n: [] for n in nodes}
        for e in edges:
            a, b = e.get("from"), e.get("to")
            if a in nodes and b in nodes and a != b:
                pred[b].append(a)
                succ[a].append(b)
        ancestors = set()
        stack = list(pred.get(ctx.node_id, ()))
        while stack:
            cur = stack.pop()
            if cur not in ancestors:
                ancestors.add(cur)
                stack.extend(pred.get(cur, ()))
        indeg = {n: len(pred[n]) for n in nodes}
        q = deque(n for n in nodes if not indeg[n])
        order = []
        while q:
            cur = q.popleft()
            order.append(cur)
            for nxt in succ[cur]:
                indeg[nxt] -= 1
                if not indeg[nxt]:
                    q.append(nxt)
        ordered = [n for n in reversed(order) if n in ancestors and n in inputs]
    else:
        ordered = list(reversed(list(inputs)))
    for name in ordered:
        if (nodes.get(name) or {}).get("kind") != "agent":
            continue
        out = inputs.get(name)
        if isinstance(out, dict):
            ref = cloud_git.normalize_remote_ref(out.get("remote_ref"))
            if ref is not None:
                return ref
    return None


@node("agent")
async def run(ctx, attempt):
    p = ctx.params
    backend = plugin("backends", attempt.result["call"]["provider"])
    session = None
    if "session_from" in p and ctx.retry_mode != "continue":   # 接着改的第 2 次起按续接/回退走，不再续上游
        source = p["session_from"]
        session = (ctx.inputs.get(source) or {}).get("session_id")
        if not isinstance(session, str) or not session:
            raise RuntimeFailure("invalid_output",
                                 f"BAD_SESSION：{ctx.node_id} 的 session_from={source} 指向的上游输出缺 session_id 字段")
    task = as_text(p["task"])
    system = as_text(p["system"]) if p.get("system") is not None else None
    if ctx.retry_session:
        # 接着改：续接被否的那次会话，只发最近一次否决意见（services 拼好），不重发原任务与更早的历史
        session, task = ctx.retry_session, f"{ctx.retry_note}\n{CONTINUE_TAIL}"
    elif ctx.retry_note:
        # note 自带"谁在什么时候否的"（services 按重试目标列全部业务否决），这里只说工作区的状态
        tail = FALLBACK_TAIL if ctx.retry_mode == "continue" else REDO_TAIL
        task += f"\n{ctx.retry_note}\n{tail}"
    attempt.result["call"]["prompt_digest"] = digest(task)
    relay_active = _relay_enabled(ctx)
    if relay_active:
        relay_ref = cloud_git.normalize_remote_ref(ctx.prior_remote_ref)
        if relay_ref is None and ctx.retry_mode != "continue" and ctx.attempt == 1:
            relay_ref = _upstream_agent_remote_ref(ctx)
        cloud_branch = ctx.cloud_branch or (relay_ref["branch"] if relay_ref else None)
    else:
        relay_ref = None
        cloud_branch = None
    result = await call_backend(backend, task, ctx.workspace, ctx.environment, session_id=session,
                                system=system, model=p.get("model"), on_event=attempt.event,
                                timeout=ctx.timeout, idle_timeout=ctx.idle_timeout, effort=p.get("effort"),
                                network=(ctx.loop.get("boundary") or {}).get("network", True),
                                cloud_relay=relay_active, cloud_branch=cloud_branch, remote_ref=relay_ref)
    keep_reported_model(attempt, result)
    attempt.usage(result.usage)
    attempt.record("stdout", result.stdout)
    attempt.record("stderr", result.stderr)
    attempt.reasoning(getattr(result, "reasoning", ""))
    if result.exit_code:
        raise RuntimeFailure("killed" if result.exit_code < 0 else "backend_error", "backend 执行失败", exit_code=result.exit_code)
    attempt.record("summary", result.summary)
    out = {"summary": result.summary, "session_id": result.session_id, "changed_files": []}
    if getattr(result, "remote_ref", None) is not None:
        out["remote_ref"] = result.remote_ref
    return out

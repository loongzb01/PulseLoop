"""恢复运行：回答先校验，持锁后写事件；半完成回答从日志补齐。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from shlex import quote
from typing import Any, Callable, Mapping

from pulseloop.kernel import events as E, scheduler, types
from pulseloop.runtime import workspace, support
from pulseloop.kernel.state import thaw
from pulseloop.kernel.store import Store, StoreError

from . import executor_run
from .common import Outcome, _bad_dir, call_hook, design_warning, final_outcome, run_dir_problem
from .demo import feed
from .run import ORIGIN, Runner, RunOptions, WS_KINDS

ANSWER_KEYS = ("action", "by", "via", "note", "selection", "restart_from")
# 回答的绑定键（不进 human_action）：pause_seq 指向回答的暂停；after_seq 是 record_answer 接收回答时日志的最后一个 seq，
# 没有待答暂停时（对没在跑的运行留言/停止）原样交给运行器，运行器开锁时日志已前进就作废，不改绑到之后出现的暂停
BINDING_KEYS = ("pause_seq", "after_seq")
UNAPPLIED = "回答未应用：工作树与候选不符（暂停期间工作树被改过），运行按漂移以不可恢复收尾"
APPLIED = "回答已应用：第 {seq} 号暂停的回答（{label}）已写进日志并解除了暂停；之后发现工作树与候选不符，运行按漂移以不可恢复收尾"


class AnswerError(ValueError):
    """人工回答校验不过（_answer/_check_answer）。只有它算回答写错：派生运行器（detach.main）只把它映射成 BAD_ANSWER，
    别的 ValueError 是内部错误，照未预期异常处理。_answer 自己把它收成 BAD_ANSWER 的 Outcome，正常不会逃出 resume。"""


async def _prepare(run_dir: Path, answer: Mapping | None) -> Store | Outcome:
    """resume 与 record_answer 共用：目录与回答在写任何事件之前判定，通过后持锁打开日志。"""
    if (run_dir / "events.jsonl").is_file() and not (run_dir / "events.jsonl").stat().st_size:
        return _bad_dir("RUN_DIR_UNINITIALIZED", run_dir,
                        f"运行目录 {run_dir} 已建好但一条日志都没有（上次 run 崩在初始化中途）",
                        f"rm -rf {quote(str(run_dir))}", "删掉这个残留目录后用同一个 --run-id 重新 run")
    problem = run_dir_problem(run_dir)
    if problem is not None:
        return problem
    try:
        # 先只读日志看是否定局：定局后工作树与 pl/ 分支可能已按 cleanup 删掉，原样返回终态只读日志；
        # 没定局的才要求工作树在（错误回答连 torn tail 都不能截断，所以这里不拿锁不截断）
        preview = Store(run_dir)
        preview.state = preview.replay()
        if preview.state.status != "finished":
            problem = run_dir_problem(run_dir, workspace_required=True)
            if problem is not None:
                pause = preview.state.pause
                if pause is not None and pause["answer"] is not None:   # 回答已经在日志里：说清楚，别让人以为没答上
                    label = E.HUMAN_ACTION_LABEL.get(pause["answer"], pause["answer"])
                    problem.errors[0]["message"] += (f"；第 {pause['seq']} 号暂停的回答（{label}，第 {pause['answer_seq']} 号事件）"
                                                     "已写进日志，工作树恢复后不带回答 resume 即接着执行")
                return problem
        if answer is not None:
            checked = await _answer(preview, answer)
            if isinstance(checked, Outcome):
                return checked
        store = Store.open(run_dir)
        # 预读与拿锁之间日志可能前进；所有补账、清理和人工动作之前按锁内状态再次校验。
        try:
            if answer is not None:
                checked = await _answer(store, answer)
                if isinstance(checked, Outcome):
                    store.close()
                    return checked
            return store
        except BaseException:
            store.close()
            raise
    except (StoreError, ValueError, TypeError, AttributeError, OSError) as e:
        return run_dir_problem(run_dir, e)


async def resume(run_dir: str | Path, answer: Mapping | None = None, *, options: RunOptions | None = None,
                 history: bool = False, clock: Callable | None = None, hooks: Any = None) -> Outcome:
    """answer 可带 pause_seq；history=True 先交付历史 (event, state)，再写新事件。"""
    run_dir = Path(run_dir).resolve()
    store = await _prepare(run_dir, answer)
    if isinstance(store, Outcome):
        return store
    try:
        settlement = await _settle_ledger(store, options)
        if store.state.status != "finished":   # loop 用了执行者池：配置在写任何事件之前核对，与 run 同一口径
            _, errors = executor_run.preflight(store.loop(), options.executors_config if options else None)
            if errors:
                return Outcome("invalid", run_dir, errors=errors)
        if history and getattr(hooks, "on_event", None) is not None:
            await feed(store.read_events(), store.loop(), hooks, where=str(store.events_path))
        if store.state.status == "finished":
            out = await _settle_finished(Runner(store, options, clock=clock, hooks=hooks), settlement)
        else:
            out = await _resume(store, answer, options, clock, hooks)
            out = _noted(out, await settlement.confirm())
        if out.status != "invalid":
            # 与 run 同一条提醒：按起跑时的 loop 文件找设计记录，核对的是这次实际在跑的定义；与清理提醒并列不互吞
            design = design_warning(json.loads((store.dir / ORIGIN).read_text(encoding="utf-8"))["loop_path"], store.loop())
            out.warning = "；".join(w for w in (out.warning, design) if w) or None
        return out
    finally:
        store.close()

async def record_answer(run_dir: str | Path, answer: Mapping | None, *, options: RunOptions | None = None,
                        clock: Callable | None = None) -> tuple[Outcome | None, Mapping | None]:
    """派生运行器之前，在本进程把回答校验并写进日志（human_action 与随之的越界裁决），不接着跑。

    返回 (结果, 交给运行器的回答)：结果非 None 就直接用它（坏目录/坏回答 invalid、已定局、停在没人回答的暂停上、
    留言不解除暂停），不必起运行器；否则起运行器 resume(run_dir, 交给运行器的回答)。
    回答在持锁接收的这一刻绑定暂停身份（interfaces 审计 F1）：有待答的暂停就写进日志（pause_seq 是这个暂停），交 None——
    运行器按"答了一半"从日志补齐（与回答落盘后进程崩溃的恢复路径相同）；暂停已有回答而运行器还没接上时，同一个回答是重复
    请求，不再写、交 None，不同的回答 ANSWER_CONFLICT 拒绝（_answer），留言照写；当前没有暂停（对没在跑的运行留言/停止）
    不在这里写，带上接收时的 after_seq 交给运行器，运行器开锁时日志已前进就 STALE_ANSWER，不会改绑到之后出现的暂停。
    不带回答时只做与 resume 相同的目录与锁检查。"""
    run_dir = Path(run_dir).resolve()
    store = await _prepare(run_dir, answer)
    if isinstance(store, Outcome):
        return store, None
    try:
        settlement = await _settle_ledger(store, options)   # 定局、只看不答、留言都不起运行器：补记必须在这里做
        s = store.state
        if s.status == "finished":   # 定局：不起运行器，在这里走与 resume 相同的终态出口（MCP resume、CLI --detach）
            return await _settle_finished(Runner(store, options, clock=clock), settlement), None
        if answer is None and s.pause is not None and s.pause["answer"] is None:
            return _noted(final_outcome(s, store.dir), await settlement.confirm()), None
        if answer is None:
            return None, None
        _, errors = executor_run.preflight(store.loop(), options.executors_config if options else None)   # 与 resume 同口径：配置坏了不写 human_action
        if errors:
            return Outcome("invalid", run_dir, errors=errors), None
        a = await _answer(store, answer)   # 持锁后按最新日志再判一次
        if isinstance(a, Outcome):
            return a, None
        if s.pause is None:
            return None, {**answer, "after_seq": s.last_seq}
        if s.pause["answer"] is not None and a["action"] != "note":
            return None, None   # 重复请求：回答已在日志里，运行器照它接着跑，不再把动作交出去
        runner = Runner(store, options, clock=clock)
        # 写回答之前、持锁时与前台 resume 同一份漂移核对：回答到达前已漂移就不写 human_action，在这里以不可恢复定局（D-05）
        gate = await _drift_gate(runner, s, a, answer, s.pause["answer"] is not None)
        if gate is not None:
            return _noted(gate, await settlement.confirm()), None
        await _human(runner, a)
        if runner.state.pause is not None and runner.state.pause["answer"] is None:   # 留言：暂停还在
            return _noted(final_outcome(runner.state, store.dir), await settlement.confirm()), None
        return None, None
    finally:
        store.close()

async def _settle_finished(runner: Runner, settlement: executor_run.Settlement) -> Outcome:
    """已定局运行的公共终态出口：resume（_resume，CLI 前台、TUI、派生运行器）与 record_answer（MCP resume、
    CLI resume --detach 的接收点，定局时不起运行器）都从这里返回，两条路的终态收尾一致。调用前 _prepare 已做完目录与
    回答校验并持锁；这里不写事件、不跑节点、不发布、不写人工回答、不改终态。开了 cleanup 且还有可清的（工作树还在、
    或有能删的本 run pl/ 分支）就走 Runner.conclude（幂等；未发布成果所在分支保留并提醒，删不掉写进 warning）。
    入口已按日志补记，先确认其最终结果，再清理；每次调用只确认一次，不读执行者配置，不丢其它提醒。"""
    out = _noted(final_outcome(runner.state, runner.store.dir), await settlement.confirm())
    if runner.cleanup_after and await runner.leftovers():
        out = await runner.conclude(out)
    return out

async def _settle_ledger(store: Store, options: RunOptions | None) -> executor_run.Settlement:
    """公共恢复入口的额度账本补记：resume 与 record_answer 在目录与回答校验（_prepare）通过、持锁之后各调一次，
    CLI 前台与 --detach、MCP、TUI、派生运行器因此同一份逻辑，定局等提前返回也不漏。只按日志里已完成的消费补账本，
    不写事件、不跑节点、不碰工作树。返回结构化的补记状态；提醒在调用返回时由 Settlement.confirm() 按当时已确认的
    状态给出（同一次调用里后面补上的不再报未完成），见 executor_run.Settlement。"""
    return await executor_run.settle_ledger(store.loop(), store.read_history(), ledger=options.ledger if options else None)

def _noted(out: Outcome, note: str | None) -> Outcome:
    """把补记没完成的提醒并进结果，不改状态。"""
    if note:
        out.warning = "；".join(w for w in (out.warning, note) if w)
    return out

async def _resume(store: Store, answer, options, clock, hooks) -> Outcome:
    s = store.state
    a = await _answer(store, answer)
    if isinstance(a, Outcome):
        return a
    half = s.pause is not None and s.pause["answer"] is not None
    runner = Runner(store, options, clock=clock, hooks=hooks)
    try:
        drive = await _before_drive(runner, s, a, answer, half, hooks)
    except Exception:
        # 定局在这之前的出口里已落盘（人选 stop、恢复时漂移拒收），之后的 hooks 回调抛异常：照样走幂等收尾
        # （开了 cleanup 就清工作树与本 run 的 pl/ 分支），原异常原样抛给调用方；收尾自己出错不盖住原异常（D-08，R40）
        if runner.state.status == "finished":
            try:
                await runner.conclude(final_outcome(runner.state, store.dir))
            except Exception:
                pass
        raise
    return await runner.drive() if drive is None else drive


async def _drift_gate(runner: Runner, s, a, answer, half: bool) -> Outcome | None:
    """写回答之前、恢复调度之前的旧进程回收与漂移核对。前台 resume 与 record_answer（MCP resume、CLI --detach 的接收点）
    共用这一份、都在持锁时做（D-05）：回答到达前已漂移，两个入口都不写 human_action，以不可恢复定局并提示"回答未应用"；
    回答已落盘（答了一半）之后才漂移，先 resumed 再定局，响应提示"回答已应用"。返回 None 表示没有漂移、接着往下走。"""
    store = runner.store
    branch = s.branch or "main"
    if s.pause is None or answer or half:
        if await runner.reclaim_orphans():
            return final_outcome(runner.state, store.dir)
    pending_tree = any(
        (rec := scheduler.active_round(s, b)) is not None and runner._interrupt_target(b, rec) is not None
        for b in s.frontier
    )
    if pending_tree:
        return None
    await runner.refresh_candidate_window(branch)
    await runner.retry_window(branch)
    await runner.revert_window(branch)
    if await runner._check_candidate(branch):
        return None
    out = final_outcome(runner.state, store.dir)
    if half:   # 回答在漂移判定之前已在日志里：它解除了暂停（有 resumed），之后才按漂移收尾
        label = E.HUMAN_ACTION_LABEL.get(s.pause["answer"], s.pause["answer"])
        note = APPLIED.format(seq=s.pause["seq"], label=label)
    else:      # 漂移先于回答判定：回答没落盘（日志里没有这条 human_action），响应要明说（B9）
        note = UNAPPLIED if a else None
    out.warning = "；".join(w for w in (out.warning, note) if w) or None
    return await runner.conclude(out)


def _pending_stop(s) -> bool:
    """日志里有一条不绑暂停的 human_action(stop)（对没在跑的运行发的停止），而还没有 run_finished：上个进程崩在
    "写下停止"与"定局"之间。日志是真相，恢复要先消费它，不再调度任何节点（D-01）。绑了暂停的 stop 走"答了一半"。"""
    return s.status != "finished" and any(h["action"] == "stop" and h.get("pause_seq") is None for h in s.human)


async def _before_drive(runner: Runner, s, a, answer, half: bool, hooks) -> Outcome | None:
    """_resume 里 drive 之前的全部步骤；返回 None 表示接着 drive，否则是已经得出的结果。"""
    store = runner.store
    # 只由 resume() 在 store.state.status != "finished" 时调用（已定局走 _settle_finished），s 是进来时的不可变快照
    await runner.reconcile_ledger()   # 额度账本：上个运行器没写进去的记账先按日志补上，再做任何选择
    if _pending_stop(s):
        # 已落盘、未定局的主动 stop：旧进程照常回收（杀不掉就 blocked 暂停，与其它恢复同一口径），在途尝试以 interrupted
        # 收尾，然后直接以人工停止定局并走统一出口；不做候选核对、不调度、不发布（D-01）。重复的 stop 不再写，留言照写。
        if await runner.reclaim_orphans():
            return final_outcome(runner.state, store.dir)
        await _resumed_from(runner, s)
        await runner.interrupt_orphans()
        if a and a["action"] == "note":
            await _human(runner, a)
        if runner.state.status != "finished":
            await runner._finish_run("human")
        return await runner.conclude(final_outcome(runner.state, store.dir))
    gate = await _drift_gate(runner, s, a, answer, half)
    if gate is not None:
        return gate
    if half:
        await runner.resolve_boundary()
    if s.pause is not None and not answer and not half:
        out = final_outcome(s, store.dir)
        await call_hook(hooks, "on_pause", out.pause)
        return out
    await _resumed_from(runner, s)
    reverted = await runner.interrupt_orphans()
    for b in list(runner.state.frontier):  # 回滚到 tree_before 后候选树可能过期；候选窗口也在这里补发
        await runner.refresh_candidate_window(b)
    if reverted:
        for b in list(runner.state.frontier):
            if not await runner._check_candidate(b):
                out = final_outcome(runner.state, store.dir)
                if half:
                    label = E.HUMAN_ACTION_LABEL.get(s.pause["answer"], s.pause["answer"])
                    note = APPLIED.format(seq=s.pause["seq"], label=label)
                else:
                    note = UNAPPLIED if a else None
                out.warning = "；".join(w for w in (out.warning, note) if w) or None
                return await runner.conclude(out)
    if half or a:
        if not half or a.get("action") == "note":   # 答了一半：同一个回答已在日志里（冲突的 _answer 已拒），留言照写
            await _human(runner, a)
        if await _finish_answer(runner):   # 人选 stop 等提前定局：走同一个终态出口，开了 cleanup 照样清
            return await runner.conclude(final_outcome(runner.state, store.dir))
    return None


async def _resumed_from(runner: Runner, s) -> None:
    """恢复的起点：run_started(resumed_from_seq)，其余字段照抄第一条 run_started。"""
    run = runner.state.run
    await runner.emit(E.run_started(run_id=runner.run_id, ts=runner.clock(), loop_name=run["loop_name"],
                                    loop_digest=run["loop_digest"], vars=thaw(run["vars"]), workspace=run["workspace"],
                                    baseline_commit=run["baseline_commit"], resumed_from_seq=runner.state.last_seq,
                                    round=max(1, s.round), branch=s.branch or "main"))

async def _answer(store, answer):
    s = store.state
    if s.run is None:
        return run_dir_problem(store.dir, ValueError("日志没有 run_started"))
    if answer is not None and (not isinstance(answer, Mapping) or set(answer) - set(ANSWER_KEYS) - set(BINDING_KEYS)):
        return bad_answer(store, "answer 必须是对象")
    if answer and "pause_seq" in answer and (type(answer["pause_seq"]) is not int or not s.pause or answer["pause_seq"] != s.pause["seq"]):
        return bad_answer(store, "回答对应的暂停已过期", "STALE_ANSWER")
    if answer and s.status == "finished" and any(answer.get(k) is not None for k in ANSWER_KEYS):
        # 定局后的留言/回答没有去处：不写日志、不假装成功（原先 ok=true 原样返回终态、留言静默丢弃）
        what = "留言" if answer.get("action") in (None, "note") and answer.get("note") is not None else f"回答 {answer.get('action')}"
        return bad_answer(store, f"运行已结束（{s.result['status']}），{what}未记录：定局后的运行不再收回答或留言",
                          "RUN_FINISHED", hint="看终态用 inspect；要改结果就在新运行目录重新 run")
    if answer and "after_seq" in answer and (type(answer["after_seq"]) is not int or answer["after_seq"] != s.last_seq):
        return bad_answer(store, f"回答接收时日志停在第 {answer['after_seq']} 号，之后运行又往前走了；这个回答不再生效，"
                                 "看清当前状态后重新回答", "STALE_ANSWER")
    a = {k: answer[k] for k in ANSWER_KEYS if answer and answer.get(k) is not None}
    if answer is not None and s.status != "finished":
        try:
            _check_answer(s.pause, a)
            if "restart_from" in a and a["restart_from"] not in ("best", "seed"):
                ref = a["restart_from"]
                if not isinstance(ref, str) or not re.fullmatch(r"[0-9a-fA-F]{4,64}", ref):
                    raise AnswerError("restart_from 必须是 best、seed 或合法 commit")
                a["restart_from"] = await workspace.git(store.dir / "workspace", "rev-parse", "--verify", f"{ref}^{{commit}}")
            if "selection" in a and (not isinstance(a["selection"], list) or not a["selection"] or
                    any(b not in ((s.pause or {}).get("frontier") or s.frontier) for b in a["selection"])):
                raise AnswerError("selection 必须包含有效前沿支线")
            if a["action"] == "restart":
                a.setdefault("restart_from", "best")
            conflict = _conflict(s, a)
            if conflict:
                return bad_answer(store, conflict, "ANSWER_CONFLICT", f"resume {quote(str(store.dir))}")
            ev = E.human_action(run_id=store.dir.name, ts=store.read_history()[-1]["ts"], round=max(1, s.round),
                                branch=s.branch or "main", after_seq=s.last_seq, **a,
                                pause_seq=s.pause["seq"] if s.pause else None)
            errors = types.validate("event", {**ev, "seq": s.last_seq + 1})
            if errors:
                raise AnswerError(errors[0].message)
        except (ValueError, TypeError, KeyError, workspace.RuntimeFailure) as e:
            return bad_answer(store, str(e))
    return a

BAD_ANSWER_HINT = "看当前暂停的选项再回答"


def bad_answer(store, message, code="BAD_ANSWER", fix=None, hint=None):
    """坏回答（BAD_ANSWER / STALE_ANSWER / ANSWER_CONFLICT / RUN_FINISHED）的统一形状：fix 缺省给 inspect 运行目录，
    hint 缺省"看当前暂停的选项再回答"，与 CLI 自己捕到的 BAD_ANSWER 同口径。"""
    fix = f"inspect {quote(str(store.dir))}" if fix is None else fix
    return Outcome("invalid", store.dir, errors=[{"code": code, "message": message, "at": "", "fix": fix,
                                                  "hint": BAD_ANSWER_HINT if hint is None else hint}])

def _conflict(s, a: Mapping) -> str | None:
    """当前暂停已有回答（落盘了、运行器还没接上）时：同一个回答（action/selection/restart_from 相同）是重复请求，
    放行但不再写，运行器按已记的回答接着跑；不同的回答明确拒绝——已记的回答不可改，也不能悄悄忽略新的。留言不算回答。"""
    pause = s.pause
    if pause is None or pause["answer"] is None or a["action"] == "note":
        return None
    recorded = next(h for h in reversed(s.human) if h["seq"] == pause["answer_seq"])
    saved_target = recorded.get("restart_from")
    target = a.get("restart_from")
    same_restart = saved_target == target or (isinstance(target, str) and saved_target == E.digest(target))
    if (recorded["action"] == a["action"] and same_restart
            and thaw(recorded.get("selection")) == a.get("selection")):
        return None
    label = E.HUMAN_ACTION_LABEL.get(pause["answer"], pause["answer"])
    return (f"第 {pause['seq']} 号暂停已经回答过（{label}，第 {pause['answer_seq']} 号事件），不能再回答 {a['action']}；"
            "已记的回答会在不带回答 resume 时接着执行")

def _check_answer(pause: Mapping | None, a: Mapping) -> None:
    """写日志之前先把明显不对的回答挡掉，免得留下一条没用的 run_started。"""
    if "action" not in a or not isinstance(a.get("by"), str) or not a["by"].strip():
        raise AnswerError("answer 必须有 action 和 by")
    if pause is None:
        if a["action"] not in ("note", "stop"):
            raise AnswerError(f"当前没有暂停，不能 {a['action']}")
        return
    if a["action"] != "note" and a["action"] not in {o["action"] for o in pause["options"]}:
        raise AnswerError(f"当前暂停（{pause['reason']}）的选项里没有 {a['action']}")
    if a["action"] == "select" and not a.get("selection"):
        raise AnswerError("select 必须带 selection")

async def _safe_answer(runner: Runner, answer: Mapping) -> dict:
    """整份运行定义放行的当前环境值；与节点产物共用 runtime 的脱敏与摘要口径。"""
    names = set()
    for node in runner.loop["nodes"].values():
        params = runner._resolve_files(node.get("params") or {}, node["kind"])
        names.update(params.get("env", []))
        try:
            program_params, definition = await runner._program_def(node["kind"], params)
        except support.RuntimeFailure:
            # 未执行节点的 node_file 契约坏了，仍允许留言；实际执行时由 runtime 报错。
            program_params, definition = None, None
        names.update((program_params or {}).get("env", []))
        names.update((definition or {}).get("env", []))
    values = {name: runner.env_source[name] for name in names if name in runner.env_source}
    safe = dict(answer)
    for key in ("note", "by", "via"):
        if key in safe:
            safe[key] = support.redact(safe[key], values)
    # 执行引用如有任意一部分命中，记录整个规范目标的摘要，供恢复时做精确匹配。
    if "restart_from" in safe:
        target = safe["restart_from"]
        if support.redact(target, values) != target:
            safe["restart_from"] = E.digest(target)
    if "selection" in safe:
        if safe["action"] == "select":
            safe["selection"] = [
                E.digest(branch) if support.redact(branch, values) != branch else branch
                for branch in safe["selection"]
            ]
        else:
            safe["selection"] = support.redact(safe["selection"], values)
    return safe


async def _human(runner: Runner, a: Mapping) -> None:
    a = await _safe_answer(runner, a)
    s = runner.state
    pause = s.pause
    branch = pause["branch"] if pause else (s.branch or "main")
    rnd = pause["round"] if pause else max(1, s.round)
    restart_from = a.get("restart_from") or ("best" if a["action"] == "restart" else None)
    await runner.emit(E.human_action(**runner.c(branch, rnd), after_seq=s.last_seq, action=a["action"], by=a["by"],
                                     pause_seq=pause["seq"] if pause and a["action"] != "note" else None,
                                     via=a.get("via"), note=a.get("note"), selection=a.get("selection"),
                                     restart_from=restart_from))
    if pause is None and a["action"] == "stop":
        await runner._finish_run("human")
    await runner.resolve_boundary()

async def _finish_answer(runner: Runner) -> bool:
    """回答之后：stop → run_finished；note 不解除暂停；其余 → resumed。返回 True 表示 run 已结束。"""
    s = runner.state
    if s.status == "finished":
        return True
    pause = s.pause
    if pause is None or pause["answer"] is None:
        return False
    if pause["answer"] == "stop":
        await runner._finish_run("human")
        return True
    await runner.emit(E.resumed(**runner.c(pause["branch"], pause["round"]), pause_seq=pause["seq"]))
    return False

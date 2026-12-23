"""progress：从事件日志算给人看的进度文字。(loop, 日志) 的纯函数：不读时钟、不执行、不拿锁，
同一日志两次调用逐字节相同。

句式沿用事件的 because（kernel/events.py 句式表）：每条事件一行 `[seq] because`，只在后面补日志里已有的细节——
agent 改了哪些文件与总结、check 的 findings、judge 的理由、重试带的理由、候选树改动的文件、该次尝试的用量。
末尾几行从折叠后的状态算：还在跑的节点、总用量与花费（有预算时带预算）、当前状态、暂停的问题与选项。
node_started 与只报行数/用量的 node_progress 不单列：跑完的尝试由 node_finished/node_failed 交代，
没跑完的在"仍在运行"里；带 note 的 node_progress（账本告警、额度探测结果、越界回滚提示等一句话）单列。"""
from __future__ import annotations

import os
from bisect import bisect_right
from operator import itemgetter
from pathlib import Path
from typing import Any, Mapping, Sequence

from pulseloop.kernel.events import executor_label as label, finished_words, is_no_executor_pause, PAUSE_REASON_LABEL, USAGE_LABEL
from pulseloop.kernel.state import State, fold, thaw
from pulseloop.kernel.store import EventReader, LogReadBusy, Store, StoreError

from .common import check_definition, run_dir_problem

TORN_WARNING = "日志末行不完整，下次写入时修复"
# F-05：暂停的回答已写进日志、运行器还没接手（还没写 resumed 或定局）。机器状态是 running，人话用这一个说法，
# inspect 的 status/summary/lines、MCP wait 与 CLI inspect 都出自 status_of / tail_lines 这同一次计算。
HANDOFF = "回答已记录，等运行器接手"

STATUS_LABEL = {"running": "运行中", "paused": "暂停等人", "finished": "已结束"}
MAX_FILES = 10
MAX_FINDINGS = 5
SUMMARY_CHARS = 160
INDENT = "    "


def awaiting_runner(state: Any) -> bool:
    """F-05：回答已落盘、运行器未接手。"""
    return state.status != "finished" and state.pause is not None and state.pause["answer"] is not None


def status_of(state: Any) -> str:
    """机器状态：定局给结果状态；有没人回答的暂停是 paused；其余（含回答已落盘、运行器未接手）是 running。"""
    if state.status == "finished":
        return state.result["status"]
    return "paused" if state.pause is not None and state.pause["answer"] is None else "running"


def outcome_fields(state: Any, *, torn_tail: bool) -> dict:
    """Outcome 的状态字段（status、stop_reason、reason、pause、seq、warning），口径与 inspect.inspect 返回的 Outcome 相同：
    status 走 status_of，pause 是折叠后的暂停记录（回答已落盘时带 answer），warning 只报不完整尾段。Follower.view 用它。"""
    return {"status": status_of(state), "stop_reason": state.stop_reason, "reason": (state.run or {}).get("reason"),
            "pause": thaw(state.pause), "seq": state.last_seq, "warning": TORN_WARNING if torn_tail else None}


def _num(key: str, value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.1f}" if key == "seconds" else f"{round(value, 4):g}"
    return str(value)


def usage_words(usage: Mapping | None, *, full: bool = False) -> str:
    """用量用事件 because 的词（"共 N token"、"N 秒"），花费按币种列。full=False 只给总 token、秒数与花费。"""
    u = usage or {}
    if full:
        keys = list(USAGE_LABEL)
    elif "total_tokens" in u:
        keys = ["total_tokens", "seconds"]
    else:
        keys = ["input_tokens", "output_tokens", "seconds"]
    parts = [USAGE_LABEL[k].format(_num(k, u[k])) for k in keys if k in u]
    costs = dict(u.get("costs") or ({u["currency"]: u["cost"]} if "cost" in u else {}))
    parts += [f"{_num('cost', v)} {cur}" for cur, v in costs.items()]
    return "，".join(parts) or "无"


def _one_line(text: Any, limit: int = SUMMARY_CHARS) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def _files(paths: Sequence[str]) -> str:
    shown = "、".join(paths[:MAX_FILES])
    return shown + (f" 等 {len(paths)} 个" if len(paths) > MAX_FILES else "")


def _result_lines(ev: Mapping) -> list[str]:
    """node_finished / node_failed：because 后补文件与用量；下面缩进行给总结、findings、理由。"""
    r = ev["payload"]["result"]
    out = r.get("output") or {}
    head = f"[{ev['seq']}] {ev['because']}"
    files = out.get("changed_files") if r.get("kind") == "agent" else None
    if files:
        head += f"（{_files(files)}）"
    if r.get("usage"):
        head += f"；用量：{usage_words(r['usage'])}"
    lines = [head]
    if ev["type"] != "node_finished":
        return lines
    node, kind = ev["node"], r.get("kind")
    if kind == "agent" and out.get("summary"):
        lines.append(f"{INDENT}{node}：{_one_line(out['summary'])}")
    elif kind == "check":
        findings = out.get("findings") or []
        if out.get("summary"):
            lines.append(f"{INDENT}{node}：{_one_line(out['summary'])}")
        for f in findings[:MAX_FINDINGS]:
            where = f"{f['path']} " if f.get("path") else ""
            lines.append(f"{INDENT}{node}：{f.get('severity', '')} {where}{_one_line(f.get('message', ''), 300)}")
        if len(findings) > MAX_FINDINGS:
            lines.append(f"{INDENT}{node}：另有 {len(findings) - MAX_FINDINGS} 条 findings")
    elif kind == "judge" and out.get("reasons"):
        lines.append(f"{INDENT}{node}：" + "；".join(_one_line(x, 300) for x in out["reasons"]))
    return lines


def event_lines(ev: Mapping, *, include_started: bool = False) -> list[str]:
    t = ev["type"]
    if t == "node_progress" and not ev["payload"].get("note"):
        return []
    if t == "node_started" and not include_started:
        return []
    if t in ("node_finished", "node_failed"):
        return _result_lines(ev)
    p = ev["payload"]
    line = f"[{ev['seq']}] " + (_one_line(ev["because"], 300) if t == "node_progress" else ev["because"])   # note 来自后端/账本，截断
    if t == "round_candidate" and p.get("changed_files"):
        line += f"：{_files(p['changed_files'])}"
    lines = [line]
    if t == "executor_selected":   # 跳过了谁、为什么（因为只写原因类别，细节在这里）
        lines += [f"{INDENT}跳过 {label(s['executor'])}：{s['detail']}" for s in p["skipped"]]
    if t == "retry_scheduled" and p.get("note") and p["note"] != ev["because"]:
        lines.append(f"{INDENT}理由：{_one_line(p['note'], 600)}")
    return lines


def pause_lines(pause: Mapping) -> list[str]:
    """暂停的问题与选项：首行同 paused 的 because 句式，选项同 CLI 的 `key label`，后面写回答时用的 action。"""
    where = f"第 {pause['seq']} 号" + (f"，节点 {pause['node']}" if pause.get("node") else "")
    reason = "没有可用的执行者" if is_no_executor_pause(pause["reason"], pause["options"], pause.get("no_executor")) \
        else PAUSE_REASON_LABEL.get(pause["reason"], pause["reason"])
    lines = [f"暂停（{reason}，{where}）：{pause['prompt']}"]
    lines += [f"{INDENT}{o['key']} {o['label']}（action={o['action']}）" for o in pause["options"]]
    return lines


def tail_lines(loop: Mapping | None, state: Any) -> list[str]:
    lines: list[str] = []
    branch = state.branch or "main"
    running = [(n, ns) for n, ns in (state.nodes.get(branch) or {}).items() if ns["status"] == "running"]
    lines += [f"{n} 仍在运行（第 {ns['attempts']} 次尝试）" for n, ns in running]
    budget = ((loop or {}).get("boundary") or {}).get("budget") or {}
    line = f"用量：{usage_words(thaw(state.usage), full=True)}"
    if budget.get("cost") is not None:
        line += f"（预算 {_num('cost', budget['cost'])} {budget.get('currency', 'USD')}）"
    lines.append(line)
    status = status_of(state)
    text = f"状态：{STATUS_LABEL['running']}（{HANDOFF}）" if awaiting_runner(state) else \
        f"状态：{STATUS_LABEL.get(state.status, state.status)}"
    if state.result:
        text += f"（{finished_words(status, state.result['stop_reason'], (state.run or {}).get('reason'))}）"
    else:
        text += f"，第 {state.round} 轮，支线 {branch}"
    lines.append(text)
    if state.pause is not None and state.pause["answer"] is None:
        lines += pause_lines(thaw(state.pause))
    return lines


def _open_pause(state: Any) -> int | None:
    """还没回答的那条 paused 不在事件行里重复：末尾的暂停段完整列出问题与选项。"""
    return state.pause["seq"] if state.pause is not None and state.pause["answer"] is None else None


def render(loop: Mapping | None, events: Sequence[Mapping], since_seq: int = 0, *, torn_tail: bool = False,
           state: Any = None) -> dict:
    """纯函数：(loop, events) → {lines, tail, seq, status, pause}。lines 只列 seq > since_seq 的事件，末尾总是当前状态。
    state：调用方已经把同一批事件折叠好时传进来，不再折第二遍（必须等于 fold(events, loop=loop)）。"""
    state = fold(events, loop=loop) if state is None else state
    open_pause = _open_pause(state)
    lines = [line for ev in events if ev["seq"] > since_seq and ev["seq"] != open_pause for line in event_lines(ev)]
    return _assemble(loop, state, lines, torn_tail)


def _assemble(loop: Mapping | None, state: Any, lines: list[str], torn_tail: bool) -> dict:
    tail = tail_lines(loop, state)
    if torn_tail:
        tail.append(TORN_WARNING)
    lines += tail
    status = status_of(state)
    return {"lines": lines, "tail": tail, "seq": state.last_seq, "status": status,
            "pause": thaw(state.pause) if status == "paused" else None}


def bad_cursor(since_seq: Any, until_seq: Any = None) -> list:
    """since_seq 非负整数；until_seq 不给或正整数。坏了给 BAD_ARGS 错误列表。"""
    if type(since_seq) is not int or since_seq < 0:
        return [{"code": "BAD_ARGS", "message": f"since_seq 要非负整数，收到 {since_seq!r}", "at": "", "fix": ""}]
    if until_seq is not None and (type(until_seq) is not int or until_seq < 1):
        return [{"code": "BAD_ARGS", "message": f"until_seq 要正整数，收到 {until_seq!r}", "at": "", "fix": ""}]
    return []


def progress(run_dir: str | Path, since_seq: int = 0, *, until_seq: int | None = None) -> dict:
    """读运行目录的日志算进度；只读，不截断半行（未换行的尾段不算）。目录或日志坏了返回 status=invalid 与 errors。
    until_seq：只算到这一条（调用方知道自己那份结果停在哪一条，之后别人追加的不算进同一个响应）。"""
    if bad_cursor(since_seq, until_seq):
        return _invalid(bad_cursor(since_seq, until_seq))
    run_dir = Path(run_dir).resolve()
    problem = run_dir_problem(run_dir, origin=False)
    if problem is not None:
        return _invalid(problem.errors)
    store = Store(run_dir)
    try:
        events = store.read_events()
        if not events:
            raise ValueError("日志为空")
        loop = store.loop()
        check_definition(events, loop)
        return render(loop, [e for e in events if until_seq is None or e["seq"] <= until_seq], since_seq,
                      torn_tail=store.torn_tail is not None)
    except (StoreError, ValueError) as e:
        return _invalid(run_dir_problem(run_dir, e, origin=False).errors)


class Follower:
    """轮询用的增量进度（detach.until_stop）。同一日志前缀的输出与 progress(run_dir, since) 逐字相同。

    目录与 loop.json 只在第一次 poll（以及日志被截断、替换而整份重读时）过 run_dir_problem 与 schema；
    之后每轮只用 EventReader 严格校验新追加的完整行，状态用 fold(新事件, 已有状态) 接着折，每条事件的进度行算一次留着。
    日志被截断或替换（B-16）：目录与定义重新校验，事件复用 EventReader 这一次已经整份读出、校验过的行，不重建读者再读。
    loop.json 的身份（设备、inode、大小、修改时间）每次 poll 都核对（D-12）：变了就当首次重新校验，结论与新起的 progress 相同。
    日志忙碌时交付上次验证的前缀，首次忙碌时等待可读快照。真正的读取错误清除已读状态。
    同步调用，不开线程。"""

    def __init__(self, run_dir: str | Path):
        self.run_dir = Path(run_dir).resolve()
        self._reset()

    def _reset(self) -> None:
        self._reader: EventReader | None = None
        self._loop: dict | None = None
        self._loop_id: tuple | None = None
        self._state = State()
        self._lines: list[tuple[int, list[str]]] = []   # (seq, 这条事件的进度行)
        self._view: dict | None = None
        self.pending = False

    def _definition_id(self) -> tuple:
        st = os.stat(self.run_dir / "loop.json")
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns

    def poll(self, since_seq: int = 0) -> dict:
        self.pending = False
        if bad_cursor(since_seq):
            return _invalid(bad_cursor(since_seq))
        try:
            if self._reader is not None and self._definition_id() != self._loop_id:
                self._reset()                # D-12：定义文件被换或改过：目录、定义与日志全部重新校验
            return self._poll(since_seq, fresh=self._reader is None)
        except OSError:
            if self._reader is None:
                raise
            self._reset()                    # 日志在已读之后读不了（被删、换目录）：按首次重新校验，结果同 progress
            return self._poll(since_seq, fresh=True)

    def view(self) -> dict | None:
        """返回最近验证的状态字段。首次读取忙碌时提供 seq=0 的运行中视图。"""
        if self._view is None and self.pending:
            return outcome_fields(self._state, torn_tail=False)
        return dict(self._view) if self._view is not None else None

    def _poll(self, since_seq: int, *, fresh: bool) -> dict:
        if fresh:
            self._reset()
            problem = run_dir_problem(self.run_dir, origin=False)
            if problem is not None:
                return _invalid(problem.errors)
        try:
            if fresh:
                view = Store(self.run_dir)                    # 只读对象：不拿锁，只取定义与日志路径
                self._loop_id = self._definition_id()         # 先取身份再读：读的途中被换，下一次 poll 会看出来
                self._loop = view.loop()
                self._reader = EventReader(view.events_path)
            new, reset = self._reader.read()
            if reset and not fresh:          # 截断或整份替换：目录与定义也重新校验一遍，事件用这次已读出的（B-16）
                reader = self._reader
                self._reset()
                problem = run_dir_problem(self.run_dir, origin=False)
                if problem is not None:
                    return _invalid(problem.errors)
                self._loop_id = self._definition_id()
                self._loop = Store(self.run_dir).loop()
                self._reader = reader
            if not self._reader.count:
                raise ValueError("日志为空")
            check_definition(new, self._loop)
            state = fold(new, self._state, loop=self._loop)
            lines = [(ev["seq"], event_lines(ev)) for ev in new]
        except LogReadBusy:
            self.pending = True
            if self._view is None:
                tail = ["日志正在更新，等待可读取的事件前缀"]
                return {"status": "running", "seq": 0, "lines": tail.copy(), "tail": tail, "pause": None}
            return self._snapshot(since_seq)
        except (StoreError, ValueError) as e:
            self._reset()
            return _invalid(run_dir_problem(self.run_dir, e, origin=False).errors)
        self._state = state
        self._lines += lines
        torn = self._reader.torn_tail is not None
        self._view = outcome_fields(state, torn_tail=torn)
        return self._snapshot(since_seq)

    def _snapshot(self, since_seq: int) -> dict:
        open_pause = _open_pause(self._state)
        start = bisect_right(self._lines, since_seq, key=itemgetter(0))
        shown = [line for seq, ls in self._lines[start:] if seq != open_pause for line in ls]
        return _assemble(self._loop, self._state, shown, self._reader.torn_tail is not None)


def _invalid(errors: list) -> dict:
    return {"status": "invalid", "errors": errors, "lines": [], "tail": [], "seq": 0, "pause": None}

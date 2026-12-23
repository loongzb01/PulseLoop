"""Textual App：设计态（design）、运行态（run）、回放（demo）。

画面 = render.frame(loop, states[seq-1], events[:seq])。events/states 是 services 经 hooks.on_event(event, state)
交来的日志与折叠结果，这里只存不算；左右键只移动 seq 游标。人回答暂停 → services.resume(run_dir, answer)。
q / ctrl+q 在 services 还在跑时先取消一次、等它收尾（进程组回收、日志落盘）再退出，画面在此期间写"正在停止"。
"""
from __future__ import annotations

import getpass
from pathlib import Path
from typing import Any, Mapping

from textual.app import App, ComposeResult, ScreenStackError
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.worker import WorkerCancelled, WorkerFailed

from pulseloop.services.common import Hooks, design_warning, read_loop
from pulseloop.services.demo import demo
from pulseloop.services.explain import explain
from pulseloop.services.replay import replay
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run
from pulseloop.services.simulate import simulate

from . import render
from .widgets import Detail, EventStream, KeyBar, NodeTable, PauseCard, Timeline, TopBar

MODES = ("design", "run", "demo")
STOP_GROUP = "stop"


def exception_error(e: BaseException) -> dict:
    return {"code": "EXCEPTION", "message": f"{type(e).__name__}: {e}", "at": "", "fix": ""}


class Guarded(App):
    """未处理异常记进 fatal 再退出：回溯不打到终端，入口据 fatal 落 ok=false 的 response。"""

    def __init__(self) -> None:
        super().__init__()
        self.fatal: list = []
        self.crash: BaseException | None = None

    def _handle_exception(self, error: Exception) -> None:
        if self.crash is None:
            self.crash = error
            self.fatal.append(exception_error(error))
        super()._handle_exception(error)   # 照常退出；pilot 下仍把异常交给测试
        self._exit_renderables.clear()     # 但不在终端打回溯：错误已在 fatal 里，入口落成 response


class PulseApp(Guarded):
    TITLE = "PulseLoop"
    CSS = """
    #body { height: 1fr; }
    #left { width: 2fr; border-right: solid $primary; }
    #right { width: 3fr; }
    """
    BINDINGS = [("left", "seek(-1)", "前一个事件"), ("right", "seek(1)", "后一个事件"),
                ("home", "seek_to(1)", "开头"), ("end", "seek_to(0)", "最新"),
                ("up", "select(-1)", "上一个节点"), ("down", "select(1)", "下一个节点"),
                ("v", "expert", "专家模式"), ("q", "quit", "退出")]

    def __init__(self, mode: str, *, loop_path: str | Path | None = None, source: str | Path | None = None,
                 options: RunOptions | None = None, speed: float = 20.0, max_gap: float | None = 2.0,
                 by: str | None = None, back: bool = False) -> None:
        super().__init__()
        if mode not in MODES:
            raise ValueError(f"mode 只能是 {MODES}")
        self.mode, self.loop_path, self.source = mode, loop_path, source
        self.options, self.speed, self.max_gap = options, speed, max_gap
        self.by = by or getpass.getuser()
        self.back = back                     # 从入口进来：q 是回入口
        self.hooks = Hooks(on_event=self._record)
        self.loop: dict | None = None
        self.explained: dict | None = None
        self.sim: dict | None = None
        self.errors: list = []
        # self.fatal：启动即失败的错误（及界面自身异常），界面直接退出，入口据它给非 0 退出码
        self.warning: str | None = None      # services 的提醒（没走过设计和回读）
        self.stopping = False                # 已取消 services、在等它收尾
        self.events: list[Mapping] = []
        self.event_lines: dict[tuple[int, bool], tuple[str, ...]] = {}
        self.states: list[Any] = []
        self.cursor: int | None = None       # None = 跟随最新
        self.expert = False
        self.selected = 0
        self.frontier_key = ""              # 多位编号输入，仅属交互状态
        self.outcome = None
        self.busy = True                     # services 在跑时不接受回答
        self.done = False                    # 本次 services 调用已返回（测试等它）

    def compose(self) -> ComposeResult:
        yield TopBar(id="top")
        with Horizontal(id="body"):
            with Vertical(id="left"):
                yield NodeTable(id="nodes")
            with Vertical(id="right"):
                yield Detail(id="detail")
                yield EventStream(id="events")
                yield PauseCard(id="pause")
                yield Timeline(id="timeline")
        yield KeyBar(id="keys")

    def on_mount(self) -> None:
        self.query_one(EventStream).can_focus = False
        self.refresh_view()
        self.run_worker(self._start(), exclusive=True)

    # ---- services ----

    def _record(self, event: Mapping, state: Any) -> None:
        if event["seq"] <= len(self.events):  # replay / resume(history) 重叠的历史只收一次
            return
        old_pause = self.states[-1].pause if self.states else None
        if (old_pause or {}).get("seq") != (state.pause or {}).get("seq"):
            self.frontier_key = ""
        self.events.append(event)
        self.states.append(state)
        self.refresh_view()

    async def _start(self) -> None:
        try:
            if self.mode == "demo" or (self.mode == "run" and self.source is not None):
                path = Path(self.source)
                loop_file = (path if path.is_dir() else path.parent) / "loop.json"
                source: Any = loop_file if loop_file.exists() else None
            else:
                source = self.loop_path
            program_dir = None
            if source is not None:
                self.loop, program_dir, errors = read_loop(source)
                self.errors += errors
            if self.mode == "run" and self.source is None and self.loop is not None:
                self.warning = design_warning(self.loop_path, self.loop)
            if self.loop is not None:
                ex = await explain(self.loop, verbose=True, program_dir=program_dir)
                self.explained = ex.data if ex.status == "success" else None
            if self.mode == "design":
                if self.loop is not None:
                    out = await simulate(self.loop, rounds=None, hooks=self.hooks, program_dir=program_dir)
                    self.sim = out.data
                    self._finish(out)
            elif self.mode == "run":
                if not self.errors:
                    if self.source is not None:
                        await self._resume(self.source)
                    else:
                        self._finish(await run(self.loop_path, self.options, hooks=self.hooks))
            else:
                self._finish(await demo(self.source, speed=self.speed, max_gap=self.max_gap, hooks=self.hooks))
        except Exception as e:  # noqa: BLE001 - 启动异常落成 fatal，界面退出，不挂住也不装没事
            self.fatal.append(exception_error(e))
        if self.errors and not self.fatal:
            self.fatal.extend(self.errors)
        self.busy, self.done = False, True
        self.refresh_view()
        if self.fatal:
            self.exit()

    def _finish(self, outcome: Any) -> None:
        self.outcome = outcome
        self.errors = list(outcome.errors)
        self.warning = getattr(outcome, "warning", None) or self.warning

    @property
    def run_dir(self) -> Path | None:
        """这次运行的目录：服务返回的、resume 的来源，或中途离开时从日志的 run_started.workspace 推回。"""
        if self.outcome is not None and getattr(self.outcome, "run_dir", None) is not None:
            return Path(self.outcome.run_dir)
        if self.mode == "run" and self.source is not None:
            return Path(self.source)
        started = next((e for e in self.events if e.get("type") == "run_started"), None)
        ws = (started or {}).get("payload", {}).get("workspace")
        return Path(ws).parent if self.mode == "run" and ws else None

    async def _resume(self, run_dir, answer=None) -> None:
        history = await replay(run_dir, speed=0, hooks=self.hooks)
        if history.errors:
            self._finish(history)
            return
        # 拿锁后再补一次历史，覆盖 replay 与 resume 之间的外部写入；_record 按 seq 去重。
        out = await resume(run_dir, answer, options=self.options or RunOptions(cleanup=True), hooks=self.hooks, history=True)
        if any(e.get("code") == "STALE_ANSWER" for e in out.errors):
            refreshed = await replay(run_dir, speed=0, hooks=self.hooks)
            self._finish(refreshed)
            if not refreshed.errors:
                self.notify("暂停已变化，已刷新")
        else:
            self._finish(out)

    def live_pause(self) -> dict | None:
        """能回答的暂停：运行态、跟随最新、服务空闲，最新 State 仍在等待回答。"""
        if self.mode != "run" or self.busy or self.stopping or self.cursor is not None or not self.states:
            return None
        state = self.states[-1]
        if state.status != "paused" or state.pause is None or state.pause.get("answer") is not None:
            return None
        return render.pause_card(state)

    def _submit(self, card: Mapping, option: Mapping, selection: list[str] | None = None) -> None:
        # 在按键处理里捕获用户看到的暂停，不能等 worker 启动或历史刷新后再取。
        answer = {"action": option["action"], "by": self.by, "via": "tui", "pause_seq": card["seq"]}
        if selection:
            answer["selection"] = selection
        self.frontier_key = ""
        self.busy, self.done = True, False
        self.refresh_view()
        self.run_worker(self.answer(answer))

    async def answer(self, answer: Mapping) -> None:
        try:
            await self._resume(self.outcome.run_dir, answer)
        except ValueError as e:
            self.errors.append({"code": "ANSWER", "message": str(e)})
        except Exception as e:  # noqa: BLE001 - 回答时的意外也上屏，不让 worker 把回溯打到终端
            self.errors.append(exception_error(e))
        finally:
            self.busy, self.done = False, True
            self.refresh_view()

    # ---- 退出：先停 services ----

    def jobs(self) -> list:
        return [w for w in self.workers if w.group != STOP_GROUP and not w.is_finished]

    async def action_quit(self) -> None:
        """q / ctrl+q。services 还在跑：只取消一次（再取消会打断进程组回收），等它收尾后退出。"""
        if self.stopping:
            return
        if not self.jobs():
            self.exit()
            return
        self.stopping, self.frontier_key = True, ""
        self.refresh_view()
        self.run_worker(self._stop(), group=STOP_GROUP, exit_on_error=False)

    async def _stop(self) -> None:
        try:
            for w in self.jobs():
                w.cancel()
                try:
                    await w.wait()
                except (WorkerCancelled, WorkerFailed):
                    pass
        finally:
            self.exit()

    async def on_key(self, event) -> None:
        card = self.live_pause()
        if card is None:
            return
        ch = event.character
        if card["frontier"]:
            multi = len(card["frontier"]) >= 10
            if multi and event.key in ("backspace", "escape"):
                event.stop()
                self.frontier_key = self.frontier_key[:-1] if event.key == "backspace" else ""
                self.refresh_view()
                return
            if ch and ch in "0123456789":
                event.stop()
                self.frontier_key += ch
                if multi:
                    self.refresh_view()
                    return
            elif not (multi and event.key == "enter"):
                self.frontier_key = ""
            if self.frontier_key:
                event.stop()
                opt = next((o for o in card["options"] if o["action"] == "select" and o["key"] == self.frontier_key), None)
                if opt and 1 <= int(opt["key"]) <= len(card["frontier"]):
                    self._submit(card, opt, [card["frontier"][int(opt["key"]) - 1]])
                else:
                    self.frontier_key = ""
                    self.refresh_view()
                return
        opt = next((o for o in card["options"] if o["key"] == ch and o["action"] != "select"), None)
        if opt:
            event.stop()
            self._submit(card, opt)

    # ---- 按键动作：只动游标 ----

    def action_seek(self, step: int) -> None:
        self.frontier_key = ""
        total = len(self.events)
        if not total:
            return
        seq = (self.cursor or total) + step
        self.cursor = None if seq >= total else max(1, seq)
        self.refresh_view()

    def action_seek_to(self, seq: int) -> None:
        self.frontier_key = ""
        self.cursor = seq if seq and self.events else None
        self.refresh_view()

    def action_select(self, step: int) -> None:
        self.selected = max(0, self.selected + step)
        self.refresh_view()

    def action_expert(self) -> None:
        self.expert = not self.expert
        self.refresh_view()

    # ---- 画面 ----

    def current(self) -> render.Frame:
        total = len(self.events)
        seq = min(self.cursor or total, total)
        state = self.states[seq - 1] if seq else render.BLANK
        order = (self.explained or {}).get("nodes")
        nodes = render.node_order(self.loop, order, self.events[:seq])
        self.selected = min(self.selected, max(0, len(nodes) - 1))
        sel = nodes[self.selected][1] if nodes else None
        return render.frame(self.loop, state, self.events[:seq], order=order, total=total, follow=self.cursor is None,
                            selected=sel, expert=self.expert, explained=self.explained, sim=self.sim, event_cache=self.event_lines)

    def keys_text(self) -> str:
        if self.stopping:
            return "正在停止…等节点进程收尾，完成后" + ("回入口" if self.back else "退出")
        hints = ["←/→ 时间轴", "Home/End", "↑/↓ 选节点", f"v 专家{'（开）' if self.expert else ''}"]
        card = self.live_pause()
        if card:
            hints.insert(0, "回答：" + " ".join(f"{o['key']}={o['label']}" for o in card["options"]))
        if card and len(card["frontier"]) >= 10:
            hints.insert(0, f"编号 {self.frontier_key or '-'} · Enter 确认 / Backspace 修改 / Esc 清空")
        if self.states:
            state = self.states[(self.cursor or len(self.states)) - 1]
            hints.insert(0, f"结果 {state.result['status'] if state.result else state.status}")
        elif self.busy:
            hints.insert(0, {"design": "模拟中…", "run": "运行中…", "demo": f"回放中 ×{self.speed:g}"}[self.mode])
        elif self.outcome is not None:
            hints.insert(0, f"结果 {self.outcome.status}")
        hints.insert(0, "q 回入口" if self.back else "q 退出")   # 放最前：窄终端截断时它也在
        return "  ".join(hints)

    def refresh_view(self) -> None:
        # 界面拆除后 services 仍可能交来事件：只记不画，不去 query 已不在的部件
        if not self.is_mounted or not self.is_running:
            return
        try:
            self._draw()
        except (NoMatches, ScreenStackError):
            return

    def _draw(self) -> None:
        f = self.current()
        self.query_one(TopBar).show(f.header)
        self.query_one(NodeTable).show_rows(f.nodes)
        errors = [f"错误 {e.get('code', '')}：{e.get('message', '')}" for e in self.errors]
        warning = [f"提醒：{self.warning}"] if self.warning else []
        self.query_one(Detail).show_lines(warning + errors + f.detail)
        self.query_one(EventStream).show_rows(f.events, follow=self.cursor is None)
        self.query_one(PauseCard).show_card(f.pause, live=self.live_pause() is not None)
        self.query_one(Timeline).show(f.timeline)
        self.query_one(KeyBar).show(self.keys_text())

    def screen_text(self) -> str:
        """当前画面的全部文本（快照测试用）。"""
        parts = [w.text for w in (self.query_one(TopBar), self.query_one(NodeTable), self.query_one(Detail),
                                  self.query_one(EventStream), self.query_one(Timeline))]
        card = self.query_one(PauseCard)
        return "\n".join(parts + ([card.text] if card.display else []))

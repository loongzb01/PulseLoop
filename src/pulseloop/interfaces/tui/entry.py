"""入口画面：`pulseloop tui` 不带子命令。上方说明区，下方一行输入。

/ 列出本机 loop（registry.scan），编号或名字选中，`名字=值` 改变量，空行起跑。
起跑在同一进程里换成 PulseApp("run")：--repo 是当前目录、--run-root 用默认，暂停照运行画面的按键回答；
按 q 离开运行画面后回到入口，说明区写一行结果（从运行目录的事件日志现算，可恢复时给 resume 命令）。
入口或运行画面里任何未处理异常都记进 Entry.fatal，由 __main__ 落 ok=false 的 response、退出码 1。
"""
from __future__ import annotations

import asyncio
import json
import re
import shlex
from pathlib import Path
from typing import Any

from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Input

from pulseloop.services.inspect import inspect
from pulseloop.services.run import RunOptions

from .. import registry
from .app import Guarded, exception_error
from .widgets import Text

HELLO = "输入 / 选择 loop，--repo 默认当前目录"


class EntryApp(Guarded):
    """选 loop、填变量。exit 的返回值是 {path, vars}；没选就退出是 None。"""
    TITLE = "PulseLoop"
    CSS = """
    #log { height: 1fr; padding: 0 1; }
    #log > Text { height: auto; }
    #cmd { dock: bottom; }
    """
    BINDINGS = [("ctrl+q", "quit", "退出")]

    def __init__(self, notes: list[str] | None = None, *, cwd: str | Path | None = None) -> None:
        super().__init__()
        self.cwd = Path(cwd or Path.cwd())
        self.lines: list[str] = [HELLO, *(notes or [])]
        self.loops: list[dict] = []
        self.chosen: dict | None = None
        self.values: dict[str, Any] = {}
        self.set_by_hand: set[str] = set()
        self.listed: tuple[int, int] | None = None   # 最近一次 / 列表在 lines 里的位置

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="log"):
            yield Text("\n".join(self.lines), id="lines")
        yield Input(placeholder="/ 选 loop · 名字=值 改变量 · 空行起跑 · ctrl+q 退出", id="cmd")

    def on_mount(self) -> None:
        self._scan()
        self.query_one("#cmd", Input).focus()

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def say(self, *lines: str) -> None:
        self.lines.extend(lines)
        self.query_one("#lines", Text).show(self.text)
        self.query_one("#log", VerticalScroll).scroll_end(animate=False)

    def _scan(self) -> None:
        self.loops, skipped = registry.scan(self.cwd)
        fresh = [s for s in skipped if s not in self.lines]   # 重扫时同一个坏文件只报一次
        if fresh:
            self.say(*fresh)

    # ---- 输入 ----

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        event.input.value = ""
        if text.startswith("/"):
            self._scan()
            self._list()
            if text[1:].strip():
                self._pick(text[1:].strip())
        elif self.chosen is None and not text:
            self.say("先输入 / 选一个 loop")
        elif self.chosen is None:
            self._pick(text)
        elif not text:
            self._start()
        elif "=" in text:
            self._set(text)
        elif self._find(text) is not None:
            self._pick(text)
        else:
            self.say(f"不认识 {text!r}：名字=值 改变量，空行起跑，/ 重新选")

    def _list(self) -> None:
        if self.listed is not None:   # 只留最新一次列表
            start, end = self.listed
            del self.lines[start:end]
        if not self.loops:
            rows = ["没有找到 loop：放进 ./loops、./loop.json、~/.pulseloop/loops，或用 PULSELOOP_LOOPS 追加目录"]
        else:
            rows = ["编号  名字  目标  文件", *(f"{i}. {x['name']}  {x['goal'] or '-'}  {x['path']}"
                                          + (f"  （同名被 {x['shadowed_by']} 遮住，按名字选不到）" if x["shadowed_by"] else "")
                                          for i, x in enumerate(self.loops, 1))]
        self.listed = (len(self.lines), len(self.lines) + len(rows))
        self.say(*rows)

    def _find(self, key: str) -> dict | None:
        if re.fullmatch(r"[0-9]{1,6}", key) and 1 <= int(key) <= len(self.loops):   # ① ² 之类当普通文本
            return self.loops[int(key) - 1]
        return next((x for x in self.loops if x["name"] == key and not x["shadowed_by"]), None)

    def _pick(self, key: str) -> None:
        hit = self._find(key)
        if hit is None:
            self.say(f"没有 {key!r} 这个编号或名字")
            return
        self.chosen, self.set_by_hand = hit, set()
        self.values = {v["name"]: v["default"] for v in hit["vars"] if v["default"] is not None}
        self.say(f"选中 {hit['name']}（{hit['path']}）")
        self._show_vars()

    def _show_vars(self) -> None:
        rows = []
        for v in self.chosen["vars"]:
            name = v["name"]
            if name in self.values:
                value = self.values[name]
                shown = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            else:
                shown = "（空）"
            tag = "已改" if name in self.set_by_hand else "默认" if name in self.values else "必填" if v["required"] else "可选"
            row = f"  {name} = {shown}（{tag}）"
            if v["required"] and name not in self.set_by_hand and self.values.get(name) == "":
                row = f"  {name} = 必填（默认为空）"   # services 认默认的空串，起跑放行
            rows.append(row + (f"  {v['help']}" if v["help"] else ""))
        self.say("变量：" if rows else "这个 loop 没有变量", *rows, "名字=值 改一项，空行起跑")

    def _set(self, text: str) -> None:
        from ..cli import CliError, _vars
        name, _, value = (part.strip() for part in text.partition("="))   # 名字和值两端的空白都去掉
        if name not in {v["name"] for v in self.chosen["vars"]}:
            self.say(f"{self.chosen['name']} 没有变量 {name!r}")
            return
        try:
            parsed = _vars({"var": [name + "=" + value]})
        except CliError as e:
            self.say(f"值不对：{e.error['message']}")
            return
        self.values.update(parsed)
        self.set_by_hand.add(name)
        self._show_vars()

    def _start(self) -> None:
        # services 口径：有值（含默认的空串）就算给了；手动填成空的必填项仍拒绝
        empty = [v["name"] for v in self.chosen["vars"]
                 if v["required"] and (self.values.get(v["name"]) is None
                                       or (v["name"] in self.set_by_hand and self.values[v["name"]] == ""))]
        if empty:
            self.say(f"不能起跑：必填 {'、'.join(empty)} 还空着（输入 {empty[0]}=值）")
            return
        self.exit({"path": self.chosen["path"], "vars": dict(self.values)})


def launch(choice: dict, cwd: str | Path | None = None):
    """选好的 loop → 运行画面：--repo 当前目录，--run-root 默认。"""
    from .app import PulseApp
    opts = RunOptions(repo=str(Path(cwd or Path.cwd())), vars=choice["vars"], cleanup=True)
    return PulseApp("run", loop_path=choice["path"], options=opts, back=True)


RESUMABLE = {"running": "中途离开", "paused": "停在暂停"}


def result_line(app) -> str:
    """回入口的结果行：状态从运行目录的事件日志现算（services.inspect），不读界面里可能过期的 outcome。"""
    run_dir = getattr(app, "run_dir", None)
    errors = "；".join(f"{e.get('code', '')} {e.get('message', '')}" for e in app.fatal)
    warning = f"；提醒：{app.warning}" if getattr(app, "warning", None) else ""
    if run_dir is None:
        if errors:
            return "上一次没跑起来：" + errors + warning
        return "上一次运行中途离开，没有拿到结果" + warning
    out = asyncio.run(inspect(run_dir))
    if out.status == "invalid":
        why = "；".join(f"{e.get('code', '')} {e.get('message', '')}" for e in out.errors)
        line = f"上一次运行读不出状态：{why}，run_dir {run_dir}"
    else:
        line = f"上一次结果 {out.status}" + (f"（{RESUMABLE[out.status]}）" if out.status in RESUMABLE else "")
        line += f"，run_dir {out.run_dir}"
        if out.status in RESUMABLE:
            line += f"；接着跑：pulseloop resume {shlex.quote(str(out.run_dir))}"
    return line + (f"；错误：{errors}" if errors else "") + warning


class Entry:
    """__main__ 用的入口：EntryApp 与 PulseApp 在同一进程里轮流上屏，直到在入口画面退出。"""

    def __init__(self) -> None:
        self.fatal: list = []

    def run(self) -> None:
        try:
            self._cycle()
        except Exception as e:  # noqa: BLE001 - 入口自身的意外也落成 fatal，不报成成功
            self.fatal.append(exception_error(e))

    def _cycle(self) -> None:
        notes: list[str] = []
        while True:
            picker = EntryApp(notes)
            choice = picker.run()
            if picker.fatal:
                self.fatal.extend(picker.fatal)
                return
            if not choice:
                return
            app = launch(choice)
            app.run()
            notes = [result_line(app)]

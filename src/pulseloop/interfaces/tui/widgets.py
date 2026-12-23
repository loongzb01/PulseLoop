"""widget：只把 render.Frame 的文本放上屏幕，不算任何东西。"""
from __future__ import annotations

from typing import Mapping, Sequence

from textual.containers import VerticalScroll
from textual.widgets import Static

from .render import card_lines


class Text(Static):
    """纯文本 Static（不解析 markup，because 里的方括号原样显示）。text 是测试和快照读的那份字符串。"""

    def __init__(self, text: str = "", **kw) -> None:
        super().__init__(text, markup=False, **kw)
        self.text = text

    def show(self, text: str) -> None:
        if text != self.text:
            self.text = text
            self.update(text)


class TopBar(Text):
    DEFAULT_CSS = "TopBar { height: auto; background: $boost; padding: 0 1; }"


class NodeTable(Text):
    DEFAULT_CSS = "NodeTable { height: auto; padding: 0 1; }"

    def show_rows(self, rows: Sequence[str]) -> None:
        self.show("\n".join(rows) or "（没有节点）")


class Detail(Text):
    DEFAULT_CSS = "Detail { height: auto; max-height: 50%; padding: 0 1; color: $text-muted; }"

    def show_lines(self, lines: Sequence[str]) -> None:
        self.show("\n".join(lines))
        self.display = bool(lines)


class EventStream(VerticalScroll):
    """事件流：每行 seq 时间 类型 节点 because。跟随最新时滚到底。"""
    DEFAULT_CSS = "EventStream { height: 1fr; padding: 0 1; } EventStream > Text { height: auto; }"

    def compose(self):
        yield Text(id="event-lines")

    @property
    def text(self) -> str:
        return self.query_one("#event-lines", Text).text

    def show_rows(self, rows: Sequence[str], *, follow: bool) -> None:
        self.query_one("#event-lines", Text).show("\n".join(rows) or "（还没有事件）")
        if follow:
            self.scroll_end(animate=False)


class Timeline(Text):
    DEFAULT_CSS = "Timeline { height: 1; padding: 0 1; background: $boost; }"


class PauseCard(Text):
    DEFAULT_CSS = "PauseCard { height: auto; border: heavy $warning; padding: 0 1; display: none; }"

    def show_card(self, card: Mapping | None, *, live: bool) -> None:
        self.display = card is not None
        if card is not None:
            self.border_title = card["title"]
            self.show("\n".join(card_lines(card, live=live)))


class KeyBar(Text):
    DEFAULT_CSS = "KeyBar { height: 1; dock: bottom; background: $panel; padding: 0 1; }"

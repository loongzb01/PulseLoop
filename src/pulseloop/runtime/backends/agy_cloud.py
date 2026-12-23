"""Google Antigravity Cloud 远程智能体适配（agy 1.6.0：`agy --remote-agent -i ...`）。

协议以 2026-12-17 真机核验与实跑日志复盘为准（docs/decisions/2026-12-17-agy-cloud-backend.md）：
- 官方 `agy 1.6.0` 的 `--remote-agent` 尚不支持无头 `--print`（`-p`），故经异步 PTY 驱动官方交互式入口：
  `agy --remote-agent --mode auto --dangerously-skip-permissions [--project <id>] [--model <m>] [--effort <e>] [--conversation <id>] -i=<prompt>`。
- 剥掉宿主 `ANTIGRAVITY_*` 环境变量（防嵌套连回外层会话）；适配器零 `~/.gemini/` 凭据读写。
- 型号与强度口径与本地 `agy` 一致（`gemini-4-neon-high/xhigh/medium/low`，默认 `gemini-4-neon-high`；
  带档位后缀时只能写同档，`xhigh` 不可另写 `effort`，不支持 `no_tools`，且要求 `boundary.network=true`）。
- 终端结束判定（双信号 + 远端静默复核）：
  1) VT100 虚拟屏支持东亚宽字符双列占位与 CSI 光标保存/恢复/切屏，只检查底部状态区，避免上方陈旧 `esc to cancel` 阻断结束判定；
  2) 同时按流时间序追踪 `esc to cancel` → `? for shortcuts` 状态迁移，静止 `SETTLE_SECONDS` 即判回合结束；
  3) 写模式持续静默达到 `REMOTE_POLL_QUIET` 且底部无活跃任务时以轻量 `git ls-remote` 复核同步分支是否已推进，防止 TUI 文案漂移导致空等超时。
- 错误分类、超时收件恢复与分支清理时机：
  - 达到 15 个并发云端环境上限（`Send Message Error` / `Reached the limit of N running environments`）无论 TUI 是否回到空闲栏，
    先判 `quota_exhausted`（带默认 60s 退避），不再误判为 `invalid_output`；
  - 写模式超时但远端临时分支已有新提交时，自动拉取物化并带告警收件恢复；
  - 仅在已安全物化到本地、只读模式、明确标记的非法远端树拒收、或远端未收到新提交时才用 `--force-with-lease` 清理 `pl-agy-cloud/*`；
    若远端有未物化的新提交或查询异常则保守保留分支并告警。
"""
from __future__ import annotations

import asyncio
import codecs
from datetime import datetime, timezone
import fcntl
import inspect
import json
import os
from pathlib import Path
import re
import signal
import struct
import termios
import time
import unicodedata
import uuid

from . import cloud_git
from .agy import AUTH_TEXT, EFFORTS, HOST_PREFIX, QUOTA_429, QUOTA_429_WORDS, QUOTA_TEXT, _retry_seconds, _tier
from .base import BackendResult, find_binary, strip_ansi
from .. import workspace
from ..supervisor import _dir_identity, _reclaim_session, baseline_env, process_dir
from ..support import RuntimeFailure

SYNC_PREFIX = "pl-agy-cloud/"
RESTORE_ROUNDS = 4
PROMPT_LIMIT = 256 * 1024
PTY_ROWS = 240
PTY_COLS = 240
SETTLE_SECONDS = 1.5
UNMARKED_SETTLE_SECONDS = 15.0
REMOTE_POLL_QUIET = 45.0
REMOTE_POLL_INTERVAL = 45.0
EXIT_GRACE = 4.0
RESULT_BEGIN = "AGY_CLOUD_RESULT_BEGIN"
RESULT_END = "AGY_CLOUD_RESULT_END"

CONVERSATION_RE = re.compile(r"--conversation[=\s]+([0-9a-zA-Z_-]{8,})")
SSH_GITHUB_RE = re.compile(r"^(?:ssh://)?git@github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$")
SEND_ERROR_RE = re.compile(r"Send Message Error|Failed to send message:", re.I)
CONCURRENCY_LIMIT_RE = re.compile(
    r"Reached the limit of \d+ running environments|too many running environments|concurrent environment limit",
    re.I,
)
WORKING_HINTS = ("esc to cancel", "Generating", "Running command", "Thought for", "Ran (")
IDLE_HINT = "? for shortcuts"
# agy 1.6.0 执行耗时命令时会把任务折叠到底部任务栏并把状态栏切回 `? for shortcuts`，
# 同时显示 `· N task(s) · /tasks` 与 `● [HH:MM:SS] ... running`；此时回合仍在跑，绝不可判为空闲！
ACTIVE_TASKS_RE = re.compile(r"·\s*[1-9]\d*\s+task\(s\)", re.I)
RUNNING_TASK_LINE_RE = re.compile(r"(?m)^\s*(?:●\s*\[\d{2}:\d{2}:\d{2}\][^\n]*\brunning\b|○\s*Running\s*\()", re.I)
STANDALONE_BEGIN_RE = re.compile(rf"(?m)^[ \t]*{re.escape(RESULT_BEGIN)}[ \t]*$")
STANDALONE_END_RE = re.compile(rf"(?m)^[ \t]*{re.escape(RESULT_END)}[ \t]*$")
SPINNER_CHARS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣷⣯⣟⡿⢿⣻⣽⣾"
CLIPPED_END_SUFFIXES = frozenset(RESULT_END[i:] for i in range(len(RESULT_END) - 2))


def _has_active_tasks(text: str) -> bool:
    return bool(ACTIVE_TASKS_RE.search(text or "") or RUNNING_TASK_LINE_RE.search(text or ""))


def _last_busy_pos(text: str) -> int:
    pos = text.rfind("esc to cancel")
    for rx in (ACTIVE_TASKS_RE, RUNNING_TASK_LINE_RE):
        for m in rx.finditer(text):
            if m.end() > pos:
                pos = m.end()
    return pos


def _is_clipped_end(s: str) -> bool:
    return s.strip() in CLIPPED_END_SUFFIXES


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


class _VT100Screen:
    """支持东亚宽字符与常见 CSI/DEC 序列的轻量 VT100 屏幕渲染器，还原无撕裂 TUI 文本。"""

    CSI_RE = re.compile(r"\x1b\[([0-9;?<>=]*)([A-Za-z@`])")
    OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
    ESC_OTHER_RE = re.compile(r"\x1b[\(\)][0-9A-Za-z]|\x1b[=>78cDMEH\\]")

    def __init__(self, rows: int = PTY_ROWS, cols: int = PTY_COLS):
        self.rows, self.cols = rows, cols
        self.grid = [[" "] * cols for _ in range(rows)]
        self._saved_grid: list[list[str]] | None = None
        self._saved_pos = (0, 0)
        self.scrollback: list[str] = []
        self.r = self.c = 0
        self.top, self.bottom = 0, rows - 1
        self._pending = ""

    def _render_row(self, row: list[str]) -> str:
        return "".join(ch for ch in row if ch != "").rstrip()

    def _clear_cell(self, r: int, c: int) -> None:
        if not (0 <= r < self.rows and 0 <= c < self.cols):
            return
        row = self.grid[r]
        if row[c] == "" and c > 0:
            row[c - 1] = " "
            row[c] = " "
        elif c + 1 < self.cols and row[c + 1] == "":
            row[c] = " "
            row[c + 1] = " "
        else:
            row[c] = " "

    def _scroll_up(self, n: int = 1) -> None:
        for _ in range(n):
            line = self._render_row(self.grid.pop(self.top))
            if self.top == 0 and self._saved_grid is None:
                self.scrollback.append(line)
                if len(self.scrollback) > 4000:
                    self.scrollback = self.scrollback[-2000:]
            self.grid.insert(self.bottom, [" "] * self.cols)

    def _scroll_down(self, n: int = 1) -> None:
        for _ in range(n):
            self.grid.pop(self.bottom)
            self.grid.insert(self.top, [" "] * self.cols)

    def _newline(self) -> None:
        if self.r == self.bottom:
            self._scroll_up(1)
        elif self.r + 1 < self.rows:
            self.r += 1

    def feed(self, text: str) -> None:
        text = self._pending + text
        self._pending = ""
        # 先剔除完整 OSC（含 BEL \x07 与 ST \x1b\\ 结尾），防止 ST 中的 \x1b 被 rfind('\x1b') 误当未闭合序列起点
        text = self.OSC_RE.sub("", text)
        osc_idx = text.rfind("\x1b]")
        if osc_idx != -1 and len(text) - osc_idx < 4096:
            self._pending = text[osc_idx:]
            text = text[:osc_idx]
        esc_idx = text.rfind("\x1b")
        if esc_idx != -1 and len(text) - esc_idx < 48:
            tail = text[esc_idx:]
            if not (self.CSI_RE.match(tail) or self.ESC_OTHER_RE.match(tail)):
                self._pending = tail + self._pending
                text = text[:esc_idx]
        i, n = 0, len(text)
        while i < n:
            ch = text[i]
            if ch == "\x1b":
                m = self.CSI_RE.match(text, i)
                if m:
                    params_raw, cmd = m.group(1), m.group(2)
                    i = m.end()
                    if params_raw and params_raw[0] in "?<>=":
                        # 备选屏切换（?1049h / ?1049l）：保留主屏内容
                        if params_raw.startswith("?") and cmd in ("h", "l"):
                            modes = {p for p in params_raw[1:].split(";") if p}
                            if "1049" in modes or "47" in modes or "1047" in modes:
                                if cmd == "h" and self._saved_grid is None:
                                    self._saved_grid = [row[:] for row in self.grid]
                                    self.grid = [[" "] * self.cols for _ in range(self.rows)]
                                    self.r = self.c = 0
                                elif cmd == "l" and self._saved_grid is not None:
                                    self.grid = self._saved_grid
                                    self._saved_grid = None
                        continue
                    nums = [int(x) if x else 0 for x in params_raw.split(";")] if params_raw else []
                    p1 = nums[0] if nums else 0
                    p2 = nums[1] if len(nums) > 1 else 0
                    if cmd in ("H", "f"):
                        self.r = max(0, min(self.rows - 1, (p1 or 1) - 1))
                        self.c = max(0, min(self.cols - 1, (p2 or 1) - 1))
                    elif cmd == "A":
                        self.r = max(self.top, self.r - (p1 or 1))
                    elif cmd == "B":
                        self.r = min(self.bottom, self.r + (p1 or 1))
                    elif cmd == "C":
                        self.c = min(self.cols - 1, self.c + (p1 or 1))
                    elif cmd == "D":
                        self.c = max(0, self.c - (p1 or 1))
                    elif cmd == "E":
                        self.r = min(self.bottom, self.r + (p1 or 1))
                        self.c = 0
                    elif cmd == "F":
                        self.r = max(self.top, self.r - (p1 or 1))
                        self.c = 0
                    elif cmd in ("G", "`"):
                        self.c = max(0, min(self.cols - 1, (p1 or 1) - 1))
                    elif cmd == "d":
                        self.r = max(0, min(self.rows - 1, (p1 or 1) - 1))
                    elif cmd == "s":
                        self._saved_pos = (self.r, self.c)
                    elif cmd == "u":
                        self.r, self.c = self._saved_pos
                    elif cmd == "r":
                        self.top = max(0, (p1 or 1) - 1)
                        self.bottom = min(self.rows - 1, (p2 or self.rows) - 1)
                        self.r = self.c = 0
                    elif cmd == "L":
                        for _ in range(p1 or 1):
                            if self.r <= self.bottom:
                                self.grid.pop(self.bottom)
                                self.grid.insert(self.r, [" "] * self.cols)
                    elif cmd == "M":
                        for _ in range(p1 or 1):
                            if self.r <= self.bottom:
                                self.grid.pop(self.r)
                                self.grid.insert(self.bottom, [" "] * self.cols)
                    elif cmd == "P":
                        cnt = p1 or 1
                        row = self.grid[self.r]
                        self.grid[self.r] = row[:self.c] + row[self.c + cnt:] + [" "] * min(cnt, self.cols - self.c)
                    elif cmd == "@":
                        cnt = p1 or 1
                        row = self.grid[self.r]
                        self.grid[self.r] = (row[:self.c] + [" "] * cnt + row[self.c:])[:self.cols]
                    elif cmd == "X":
                        for col in range(self.c, min(self.cols, self.c + (p1 or 1))):
                            self._clear_cell(self.r, col)
                    elif cmd == "S":
                        self._scroll_up(p1 or 1)
                    elif cmd == "T":
                        self._scroll_down(p1 or 1)
                    elif cmd == "J":
                        if p1 == 2:
                            self.grid = [[" "] * self.cols for _ in range(self.rows)]
                        elif p1 == 0:
                            for col in range(self.c, self.cols):
                                self._clear_cell(self.r, col)
                            for row in range(self.r + 1, self.rows):
                                self.grid[row] = [" "] * self.cols
                        elif p1 == 1:
                            for row in range(0, self.r):
                                self.grid[row] = [" "] * self.cols
                            for col in range(0, self.c + 1):
                                self._clear_cell(self.r, col)
                    elif cmd == "K":
                        if p1 == 0:
                            for col in range(self.c, self.cols):
                                self._clear_cell(self.r, col)
                        elif p1 == 1:
                            for col in range(0, self.c + 1):
                                self._clear_cell(self.r, col)
                        elif p1 == 2:
                            self.grid[self.r] = [" "] * self.cols
                    continue
                m2 = self.ESC_OTHER_RE.match(text, i)
                if m2:
                    seq = m2.group(0)
                    i = m2.end()
                    if seq == "\x1b7":
                        self._saved_pos = (self.r, self.c)
                    elif seq == "\x1b8":
                        self.r, self.c = self._saved_pos
                    elif seq == "\x1bM":
                        if self.r == self.top:
                            self._scroll_down(1)
                        else:
                            self.r = max(0, self.r - 1)
                    continue
                i += 1
            elif ch == "\r":
                self.c = 0
                i += 1
            elif ch == "\n":
                self._newline()
                i += 1
            elif ch == "\b":
                self.c = max(0, self.c - 1)
                i += 1
            elif ch == "\t":
                self.c = min(self.cols - 1, ((self.c // 8) + 1) * 8)
                i += 1
            elif ord(ch) >= 32:
                w = _char_width(ch)
                if w == 0:
                    i += 1
                    continue
                if self.c + w > self.cols:
                    self.c = 0
                    self._newline()
                self._clear_cell(self.r, self.c)
                self.grid[self.r][self.c] = ch
                if w == 2 and self.c + 1 < self.cols:
                    self._clear_cell(self.r, self.c + 1)
                    self.grid[self.r][self.c + 1] = ""
                self.c += w
                i += 1
            else:
                i += 1

    def screen_text(self) -> str:
        return "\n".join(self._render_row(row) for row in self.grid)

    def bottom_bar(self, lines: int = 6) -> str:
        non_empty = [self._render_row(row) for row in self.grid]
        non_empty = [ln for ln in non_empty if ln.strip()]
        return "\n".join(non_empty[-lines:])

    def full_text(self) -> str:
        return "\n".join(self.scrollback + [self._render_row(row) for row in self.grid])


def _cloud_clone_url(origin: str) -> str:
    """云端容器通过 gh / GH_TOKEN 走 HTTPS 认证；GitHub SSH URL 转为标准 HTTPS，并剥离 HTTP(S) 内嵌凭据。"""
    cleaned = cloud_git.sanitize_origin_url(origin)
    m = SSH_GITHUB_RE.match(cleaned)
    if m:
        return f"https://github.com/{m.group(1)}.git"
    return cleaned


def _classify_failure(text: str, model: str | None) -> RuntimeFailure | None:
    clean = _clean_ansi(text)
    m_conc = CONCURRENCY_LIMIT_RE.search(clean)
    if m_conc:
        snippet = clean[max(0, m_conc.start() - 80):m_conc.end() + 200].strip()
        seconds = _retry_seconds(clean)
        return RuntimeFailure(
            "quota_exhausted",
            f"agy-cloud 达到云端并发环境上限：{snippet}",
            retry_after_seconds=seconds if seconds is not None else 60,
        )
    detail = clean.strip()[-400:]
    if QUOTA_TEXT.search(clean) or (QUOTA_429.search(clean) and QUOTA_429_WORDS.search(clean)):
        seconds = _retry_seconds(clean)
        extra = {} if seconds is None else {"retry_after_seconds": seconds}
        return RuntimeFailure("quota_exhausted", f"agy-cloud 的 {model or '默认模型'} 额度用完或被限流：{detail}", **extra)
    if AUTH_TEXT.search(clean):
        return RuntimeFailure(
            "provider_error",
            f"agy-cloud 未登录或登录失效：{detail}；在终端运行 agy login 登录（凭据由 agy 自己保管，PulseLoop 不读）",
        )
    return None


def _build_cloud_prompt(
    task: str,
    *,
    system: str | None,
    clone_url: str,
    sync_branch: str,
    seed_sha: str,
    read_only: bool,
    start_ref: str | None = None,
    base_sha: str | None = None,
    turn_id: str | None = None,
) -> str:
    body = f"系统要求：\n{system}\n\n任务：\n{task}" if system else task
    target_ref = f"refs/heads/{sync_branch}"
    fetch_ref = start_ref or target_ref
    diff_base = base_sha or seed_sha
    turn_tag = f"回合号 PULSELOOP_AGY_TURN={turn_id}，" if turn_id else ""
    # 提示词里把两个标记名拆开写在不同句子且不各自独占整行，避免回显被当成回答区块误匹配。
    marker_note = (
        f"最终回答格式：先单独起一行写起始标记 {RESULT_BEGIN} ，下一行起写最终回答，"
        f"最后再单独起一行写结束标记 {RESULT_END} （均不加尖括号或反引号）。"
        "如果任务要求输出 JSON，请把每个字段换行展开写短行，避免终端自动折行破坏 JSON。"
    )
    sync_setup = (
        "1. 在云端容器执行 shell 命令准备仓库并对齐起始快照：\n"
        "   `gh auth setup-git 2>/dev/null || true`\n"
        f"   `WORK=/tmp/pl-agy-work; mkdir -p \"$WORK\" && cd \"$WORK\" && "
        f"(git rev-parse --is-inside-work-tree >/dev/null 2>&1 || git init -q) && "
        f"(git remote get-url origin >/dev/null 2>&1 && git remote set-url origin {clone_url!r} || git remote add origin {clone_url!r}) && "
        f"git fetch --quiet origin {fetch_ref}`\n"
    )
    if read_only:
        diff_note = (
            f"   本轮待审基线提交为 `{diff_base}`（若缺少基线对象可执行 `git fetch --quiet origin {diff_base}`），"
            f"请结合 `git diff --name-only {diff_base}..{seed_sha}` 与 `git diff {diff_base}..{seed_sha}` 核对全部改动。\n"
            if diff_base != seed_sha
            else ""
        )
        header = (
            f"【Antigravity Cloud 只读审计同步协议（{turn_tag}由 PulseLoop 宿主自动注入，必须严格遵守）】：\n"
            + sync_setup
            + f"2. 检出只读快照并核对提交：`git checkout --detach --force {seed_sha} && git rev-parse HEAD` 必须等于 `{seed_sha}`。\n"
            + diff_note
            + "3. 检出后**严禁修改、新建或删除仓库内任何文件，严禁执行 `git commit` 或 `git push`，严禁发起交互式提问**。\n"
            + f"4. {marker_note}\n"
            + "---\n"
        )
        return header + body
    header = (
        f"【Antigravity Cloud 容器执行与回传协议（{turn_tag}由 PulseLoop 宿主自动注入，必须严格遵守）】：\n"
        + sync_setup
        + f"2. 检出工作分支并核对起始提交：`git checkout -B pl-agy-work {seed_sha} && git rev-parse HEAD` 必须等于 `{seed_sha}`。\n"
        + "3. 在 `/tmp/pl-agy-work` 完成任务要求的代码修改与自测；**严禁向用户发起交互式提问**。\n"
        + "4. **提交并推送回远端工作分支（关键！未推送的改动宿主与下游审计者无法收到）**：\n"
        + f"   若工作区相对 `{seed_sha}` 有任何文件增删改，结束本回合前必须执行：\n"
        + f"   `git add -A && git -c user.name=\"PulseLoop Cloud\" -c user.email=\"pulseloop@local\" "
        + f"commit -m \"pulseloop agy-cloud turn\" && git push -f origin HEAD:{target_ref}`\n"
        + f"   确认推送退出码为 0，并在最终回答中另起一行附上 `PULSELOOP_CLOUD_COMMIT_SHA: <40位新HEAD提交SHA>`。"
        + f"**严禁推送到 `main`/`master` 或除 `{target_ref}` 以外的任何分支！**\n"
        + f"5. {marker_note}\n"
        + "---\n"
    )
    return header + body


OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def _clean_ansi(text: str) -> str:
    return strip_ansi(OSC_RE.sub("", text or ""))


def _strip_margin(block: str) -> str:
    lines = _clean_ansi(block).splitlines()
    cleaned: list[str] = []
    for line in lines:
        if line.startswith("  "):
            cleaned.append(line[2:])
        else:
            cleaned.append(line)
    return "\n".join(cleaned).strip()


def _is_prompt_echo_fragment(candidate: str) -> bool:
    stripped = candidate.strip()
    if not stripped:
        return True
    if "与结束标记" in stripped:
        return True
    if (
        "最终回答格式" in stripped
        or "最终回复务必用起始标记" in stripped
        or "各自独占一行包裹" in stripped
        or "下一行起写最终回答" in stripped
    ):
        return True
    return False


def _find_valid_begins(text: str) -> list[re.Match[str]]:
    """找出独立成行且非提示词回显的 RESULT_BEGIN 位置列表（按文本顺序）。"""
    valid: list[re.Match[str]] = []
    src = text or ""
    for m in STANDALONE_BEGIN_RE.finditer(src):
        after = src[m.end():]
        first_non_empty = ""
        for ln in after.splitlines():
            s = _clean_ansi(ln).strip()
            if s:
                first_non_empty = s
                break
        if not first_non_empty or _is_prompt_echo_fragment(first_non_empty):
            continue
        valid.append(m)
    return valid


def _trim_bottom_chrome(lines: list[str]) -> list[str]:
    bottom = len(lines)
    for idx in range(len(lines) - 1, -1, -1):
        if IDLE_HINT in lines[idx] or "press ctrl+c again to exit" in lines[idx]:
            bottom = idx
            break
    while bottom > 0:
        s = _clean_ansi(lines[bottom - 1]).strip()
        if (
            not s
            or set(s) <= {"─", "-", "="}
            or s == ">"
            or s[0] in SPINNER_CHARS
            or s.startswith("└ Tip:")
            or _is_clipped_end(s)
        ):
            bottom -= 1
            continue
        break
    return lines[:bottom]


def _extract_marked_with_status(text: str) -> tuple[str, bool]:
    """提取带标记的最终回答，同时返回是否具有完整成对 BEGIN..END。

    存在多轮滚屏历史时，优先从最后一个有效独立 BEGIN（当前回合）开始提取，
    避免早期历史回合的完整 BEGIN..END 抢先命中当前回合。
    """
    src = text or ""
    valid_begins = _find_valid_begins(src)
    if valid_begins:
        for m in reversed(valid_begins):
            tail = src[m.end():]
            if tail.startswith("\r\n"):
                tail = tail[2:]
            elif tail.startswith("\n"):
                tail = tail[1:]
            # 截断到下一个用户提示行（仅对较早历史项起保护作用，跳过底部空输入行 `>`）
            turn_lines: list[str] = []
            for ln in tail.splitlines():
                if _clean_ansi(ln).startswith("> "):
                    break
                turn_lines.append(ln)
            turn_tail = "\n".join(turn_lines)

            # 1) 独立成行完整 RESULT_END
            end_m = STANDALONE_END_RE.search(turn_tail)
            if end_m is not None:
                candidate = _strip_margin(turn_tail[: end_m.start()])
                if candidate and not _is_prompt_echo_fragment(candidate):
                    return candidate, True

            # 2) 行内完整 RESULT_END（兼容短回复尾部同行关闭）
            inline_pos = turn_tail.find(RESULT_END)
            if inline_pos != -1:
                candidate = _strip_margin(turn_tail[:inline_pos])
                if candidate and not _is_prompt_echo_fragment(candidate):
                    return candidate, True

            # 3) 截断恢复（仅有 BEGIN 无完整 END，如 LT_END 或尾部消失）：标记 complete=False
            body_lines = _trim_bottom_chrome(turn_lines)
            kept: list[str] = []
            for line in body_lines:
                s = _clean_ansi(line).strip()
                if s and (s == RESULT_END or _is_clipped_end(s) or s.startswith("> ")):
                    break
                if s and _is_prompt_echo_fragment(s):
                    break
                if s and (s[0] in SPINNER_CHARS or s.startswith("└ Tip:") or "esc to cancel" in s):
                    continue
                kept.append(line)
            candidate = _strip_margin("\n".join(kept))
            if candidate and not _is_prompt_echo_fragment(candidate):
                return candidate, False

    # 无独立 BEGIN 时，次选行内成对 BEGIN..END（过滤提示词回显）
    inline = re.compile(rf"{re.escape(RESULT_BEGIN)}\s*(.*?)\s*{re.escape(RESULT_END)}", re.S)
    for m in reversed(list(inline.finditer(src))):
        candidate = _strip_margin(m.group(1))
        if candidate and not _is_prompt_echo_fragment(candidate):
            return candidate, True
    return "", False


def _extract_marked(text: str) -> str:
    return _extract_marked_with_status(text)[0]


def _has_complete_marked(text: str) -> bool:
    found, complete = _extract_marked_with_status(text)
    return bool(found and complete)


def _is_tool_or_error_chrome(stripped: str) -> bool:
    """无标记回退时过滤工具执行/探索日志、报错横幅与装饰线，避免被误当成成功摘要。"""
    if not stripped:
        return False
    if stripped[0] in SPINNER_CHARS:
        return True
    if stripped.startswith(("○ ", "● ", "└ ", "├ ", "│ ", "⎿", "⚠ ")):
        return True
    if stripped in ("● Explored", "○ Thought"):
        return True
    if SEND_ERROR_RE.search(stripped):
        return True
    if set(stripped) <= {"─", "-", "="}:
        return True
    return False


def _slice_after_turn(text: str, turn_id: str | None) -> tuple[str, bool]:
    """按本回合锚点 `PULSELOOP_AGY_TURN=<turn_id>` 切掉续接会话里上一回合的历史回显。"""
    src = text or ""
    if not turn_id:
        return src, True
    marker = f"PULSELOOP_AGY_TURN={turn_id}"
    pos = src.rfind(marker)
    if pos == -1:
        return "", False
    nl = src.find("\n", pos)
    return (src[nl + 1:] if nl != -1 else ""), True


def _extract_summary_with_status(
    text: str, *, fallback_raw: str = "", turn_id: str | None = None
) -> tuple[str, bool]:
    """从 VT100 渲染文本（以及可选的去 ANSI 原始流）中提取本回合最终回答与完整标记状态。

    续接会话中若本回合长回答把 `BEGIN` 挤出 VT100 视口而 `scrollback` 仍残留上一回合的完整块：
    - 优先按 `turn_id` 严切当前回合边界；若 VT100 丢失本回合锚点但原始流保留了锚点，则直接跳过陈旧 `scrollback` 改从本回合原始流提取；
    - 无 `turn_id` 兜底路径同时核对原始流是否包含不同 SHA 的更新完整块，避免误取上一回合的旧提交 SHA。
    """
    vt_src, raw_src = text or "", fallback_raw or ""
    if turn_id:
        vt_cur, vt_has = _slice_after_turn(vt_src, turn_id)
        raw_cur, raw_has = _slice_after_turn(raw_src, turn_id)
        if vt_has:
            vt_src = vt_cur
            raw_src = raw_cur if raw_has else ""
        elif raw_has:
            vt_src = ""
            raw_src = raw_cur

    found, complete = _extract_marked_with_status(vt_src)
    if found and complete:
        if raw_src:
            raw_found, raw_complete = _extract_marked_with_status(raw_src)
            if raw_found and raw_complete:
                vt_sha = cloud_git.extract_reported_commit_sha(found)
                raw_sha = cloud_git.extract_reported_commit_sha(raw_found)
                if raw_sha and raw_sha != vt_sha:
                    return raw_found, True
        return found, True
    if raw_src:
        raw_found, raw_complete = _extract_marked_with_status(raw_src)
        if raw_found and raw_complete:
            return raw_found, True
        if not found and raw_found:
            return raw_found, False
    if found:
        return found, False

    # 无标记回退：截去底部输入框与状态栏，取最后一个 "> " 用户提示块之后的正文，过滤工具日志与发送报错
    body_lines = _trim_bottom_chrome(vt_src.splitlines())
    prompt_idx = -1
    for idx in range(len(body_lines) - 1, -1, -1):
        if body_lines[idx].startswith("> "):
            prompt_idx = idx
            break
    if prompt_idx >= 0:
        cursor = prompt_idx + 1
        while cursor < len(body_lines) and body_lines[cursor].startswith("  "):
            cursor += 1
        answer: list[str] = []
        for line in body_lines[cursor:]:
            stripped = _clean_ansi(line).strip()
            if not stripped:
                if answer:
                    answer.append("")
                continue
            if _is_tool_or_error_chrome(stripped):
                continue
            answer.append(line[2:] if line.startswith("  ") else line)
        out = "\n".join(answer).strip()
        if out and not _is_prompt_echo_fragment(out):
            return out, False
    return "", False


def _extract_summary(text: str, *, fallback_raw: str = "") -> str:
    """从 VT100 渲染文本（以及可选的去 ANSI 原始流）中提取本回合最终回答。"""
    return _extract_summary_with_status(text, fallback_raw=fallback_raw)[0]


async def _prepare_seed(ws: Path) -> tuple[str, str, str]:
    """校验 origin 远端，为当前工作树生成精确快照提交（不改本地 HEAD 与暂存区）并推送到一次性远端分支。"""
    try:
        origin = cloud_git.sanitize_origin_url((await workspace.git(ws, "remote", "get-url", "origin")).strip())
    except workspace.RuntimeFailure as exc:
        raise RuntimeFailure("provider_error", "agy-cloud 需要目标仓库配置 GitHub origin 远端") from exc
    if not origin:
        raise RuntimeFailure("provider_error", "agy-cloud 需要目标仓库配置非空的 origin 远端")
    head_sha = await workspace.git(ws, "rev-parse", "--verify", "HEAD^{commit}")
    head_tree = await workspace.git(ws, "rev-parse", "--verify", "HEAD^{tree}")
    current_tree = await workspace.tree_hash(ws)
    if current_tree == head_tree:
        seed_sha = head_sha
    else:
        git_cfg = {
            **workspace.git_env(),
            "GIT_AUTHOR_NAME": "PulseLoop Cloud Sync",
            "GIT_AUTHOR_EMAIL": "pulseloop@local",
            "GIT_COMMITTER_NAME": "PulseLoop Cloud Sync",
            "GIT_COMMITTER_EMAIL": "pulseloop@local",
        }
        seed_sha = await workspace.git(
            ws, "commit-tree", current_tree, "-p", head_sha, "-m", "pulseloop agy-cloud seed", env=git_cfg
        )
    sync_branch = f"{SYNC_PREFIX}{uuid.uuid4().hex[:12]}"
    push_env = {**workspace.git_env(), "GIT_TERMINAL_PROMPT": "0"}
    await workspace.git(ws, "push", "--quiet", "origin", f"{seed_sha}:refs/heads/{sync_branch}", env=push_env)
    return origin, sync_branch, seed_sha


async def _query_remote_branch(
    ws: Path,
    sync_branch: str,
    *,
    stage: str | None = None,
    attempts: int = 2,
    backoffs: tuple[float, ...] = (2.0,),
    on_warning=None,
) -> cloud_git.RemoteBranchQuery:
    """三态只读查询远端同步分支。"""
    return await cloud_git.query_remote_branch(
        ws,
        sync_branch,
        stage=stage or f"agy-cloud 查询远端分支 {sync_branch}",
        attempts=attempts,
        backoffs=backoffs,
        on_warning=on_warning,
    )


async def _remote_branch_sha(ws: Path, sync_branch: str, *, on_warning=None) -> str | None:
    """兼容签名：只读查询远端同步分支当前 SHA；查不到或网络异常返回 None。"""
    res = await _query_remote_branch(ws, sync_branch, on_warning=on_warning)
    return res.sha if res.status == "exists" else None


async def _delete_remote_branch(
    ws: Path,
    sync_branch: str,
    *,
    expected_sha: str | None = None,
    on_warning=None,
) -> bool:
    return await cloud_git.delete_remote_branch(
        ws, sync_branch, expected_sha=expected_sha, on_warning=on_warning
    )


async def _materialize_remote(
    ws: Path,
    sync_branch: str,
    seed_sha: str,
    *,
    reported_sha: str | None = None,
    initial_target_tip: str | None = None,
    on_warning=None,
) -> str:
    """拉取远端同步分支：若云端推送了新提交，核对冲突并拒收 gitlink/忽略目录冲突后安全物化，返回远端 SHA。"""
    return await cloud_git.materialize_remote(
        ws,
        sync_branch,
        seed_sha,
        backend_name="agy-cloud",
        reported_sha=reported_sha,
        initial_target_tip=initial_target_tip,
        on_warning=on_warning,
    )


def _write_process_record(pid: int) -> None:
    directory = process_dir.get()
    if directory is None:
        return
    path = Path(directory) / "process.json"
    record = {
        "pid": pid,
        "pgid": pid,
        "session": pid,
        "started_at": datetime.now(timezone.utc).isoformat(),
        **_dir_identity(directory),
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


async def _write_pty(master: int, data: bytes) -> None:
    for _ in range(50):
        try:
            n = os.write(master, data)
        except BlockingIOError:
            await asyncio.sleep(0.01)
            continue
        except OSError:
            return
        data = data[n:]
        if not data:
            return


async def _run_pty_turn(
    argv: list[str],
    cwd: Path,
    child_env: dict[str, str],
    *,
    timeout: float,
    idle_timeout: float,
    settle_seconds: float | None = None,
    remote_pushed_check=None,
    turn_id: str | None = None,
) -> dict:
    """在独立会话 PTY 中运行 `agy --remote-agent`，用流状态序 + VT100 底部状态栏 + 静默远端复核监测回合结束。"""
    settle = SETTLE_SECONDS if settle_seconds is None else settle_seconds
    loop = asyncio.get_running_loop()
    master, slave = os.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", PTY_ROWS, PTY_COLS, 0, 0))
        os.set_blocking(master, False)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=child_env,
            start_new_session=True,
        )
    except BaseException:
        os.close(master)
        raise
    finally:
        os.close(slave)

    _write_process_record(proc.pid)
    vt = _VT100Screen(PTY_ROWS, PTY_COLS)
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    raw_chunks: list[bytes] = []
    eof = False
    started = time.monotonic()
    last_activity = started
    last_change = started
    stream_status: str | None = None
    saw_working = False
    saw_send_error = False
    saw_turn_anchor = False
    turn_marker = f"PULSELOOP_AGY_TURN={turn_id}" if turn_id else ""
    tail_buf = ""

    def on_readable() -> None:
        nonlocal eof, last_activity, last_change, stream_status, saw_working, saw_send_error, saw_turn_anchor, tail_buf
        while True:
            try:
                chunk = os.read(master, 16384)
            except BlockingIOError:
                return
            except OSError:
                eof = True
                return
            if not chunk:
                eof = True
                return
            raw_chunks.append(chunk)
            text = decoder.decode(chunk, final=False)
            if text:
                vt.feed(text)
                now = time.monotonic()
                last_change = now
                clean_piece = strip_ansi(text)
                if clean_piece.strip():
                    last_activity = now
                    combined = tail_buf + clean_piece
                    if turn_marker and not saw_turn_anchor and turn_marker in combined:
                        saw_turn_anchor = True
                    if not saw_send_error and SEND_ERROR_RE.search(combined):
                        saw_send_error = True
                    p_busy = _last_busy_pos(combined)
                    p_idle = combined.rfind(IDLE_HINT)
                    if p_busy > p_idle:
                        stream_status = "working"
                        saw_working = True
                    elif p_idle > p_busy and not _has_active_tasks(combined[p_idle:]):
                        stream_status = "idle"
                    if not saw_working and (any(h in clean_piece for h in WORKING_HINTS) or _has_active_tasks(clean_piece)):
                        saw_working = True
                    tail_buf = combined[-16384:]

    loop.add_reader(master, on_readable)

    turn_done = False
    salvaged_remote_sha: str | None = None
    timed_out = False
    idle_timed_out = False
    pre_exit_screen = ""
    pre_exit_full = ""
    last_remote_poll = started

    async def cleanup() -> None:
        try:
            try:
                loop.remove_reader(master)
            except Exception:
                pass
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
            try:
                await _reclaim_session(proc.pid)
            except Exception:
                if proc.returncode is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
        finally:
            try:
                os.close(master)
            except OSError:
                pass

    try:
        deadline = started + timeout
        while True:
            now = time.monotonic()
            scr = vt.screen_text()
            full_now = vt.full_text()
            # 若已检测到本回合锚点，严格按本回合切片判工作态与完整结束标记，不被续接历史里的旧块误导
            if turn_id and saw_turn_anchor:
                scr_cur, scr_has = _slice_after_turn(scr, turn_id)
                full_cur, full_has = _slice_after_turn(full_now, turn_id)
                begin_scope = scr_cur if scr_has else ""
                marked_scr = scr_cur if scr_has else ""
                marked_full = full_cur if full_has else ""
            else:
                begin_scope = scr
                marked_scr = scr
                marked_full = full_now
            # 严禁用提示词回显中的 RESULT_BEGIN in scr 置位 saw_working；
            # 仅认真实工作态提示、活跃后台任务、或独立成行且非提示词回显的 RESULT_BEGIN 输出
            if not saw_working and (
                any(h in scr for h in WORKING_HINTS)
                or _has_active_tasks(scr)
                or bool(_find_valid_begins(begin_scope))
            ):
                saw_working = True

            # 1) 底部出现 `esc to cancel` 或 `_has_active_tasks(bottom)` 时一律一票否决 is_idle，
            #    严禁被陈旧的 stream_status == "idle" 绕过！
            bottom = vt.bottom_bar(lines=12)
            has_tasks = _has_active_tasks(bottom)
            has_cancel = "esc to cancel" in bottom
            vt_idle = (IDLE_HINT in bottom) and (not has_cancel) and (not has_tasks)
            is_idle = (not has_tasks) and (not has_cancel) and (vt_idle or (stream_status == "idle"))
            has_complete = _has_complete_marked(marked_scr) or _has_complete_marked(marked_full)
            need_settle = (
                settle
                if (saw_send_error or has_complete or settle_seconds is not None)
                else max(settle, UNMARKED_SETTLE_SECONDS)
            )
            if (saw_working or saw_send_error) and is_idle and (now - last_change) >= need_settle:
                turn_done = True
                pre_exit_screen = scr
                pre_exit_full = vt.full_text()
                break

            # 2) 写模式持续静默兜底：仅在底部无活跃后台任务（not has_tasks）时允许经 ls-remote 提前判停，
            #    且辅助 git 轮询临时清空 process_dir，避免覆盖 PTY 主进程的 process.json
            if (
                remote_pushed_check is not None
                and saw_working
                and (not has_tasks)
                and (now - last_activity) >= REMOTE_POLL_QUIET
                and (now - last_remote_poll) >= REMOTE_POLL_INTERVAL
            ):
                last_remote_poll = now
                token = process_dir.set(None)
                try:
                    pushed_sha = await remote_pushed_check()
                finally:
                    process_dir.reset(token)
                if pushed_sha:
                    turn_done = True
                    salvaged_remote_sha = pushed_sha
                    pre_exit_screen = scr
                    pre_exit_full = vt.full_text()
                    break

            if proc.returncode is not None:
                await asyncio.sleep(0.05)
                pre_exit_screen = vt.screen_text()
                pre_exit_full = vt.full_text()
                break

            if now >= deadline:
                timed_out = True
                pre_exit_screen = scr
                pre_exit_full = vt.full_text()
                break
            if now - last_activity >= idle_timeout:
                idle_timed_out = True
                pre_exit_screen = scr
                pre_exit_full = vt.full_text()
                break
            await asyncio.sleep(0.05)

        if turn_done and proc.returncode is None:
            # 优雅发两次 Ctrl+C，让 agy 打印退出脚注 `--conversation=<id>`
            await _write_pty(master, b"\x03")
            await asyncio.sleep(0.3)
            if proc.returncode is None:
                await _write_pty(master, b"\x03")
            grace_until = time.monotonic() + EXIT_GRACE
            while proc.returncode is None and time.monotonic() < grace_until:
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.05)

        tail_text = decoder.decode(b"", final=True)
        if tail_text:
            vt.feed(tail_text)
        raw_text = b"".join(raw_chunks).decode("utf-8", errors="replace")
        return {
            "exit_code": proc.returncode,
            "turn_done": turn_done,
            "salvaged_remote_sha": salvaged_remote_sha,
            "saw_send_error": saw_send_error,
            "timed_out": timed_out,
            "idle_timed_out": idle_timed_out,
            "seconds": time.monotonic() - started,
            "screen": pre_exit_screen or vt.screen_text(),
            "full": pre_exit_full or vt.full_text(),
            "raw": raw_text,
        }
    except BaseException as exc:
        raw_text = b"".join(raw_chunks).decode("utf-8", errors="replace")
        exc.stdout = strip_ansi(raw_text)
        exc.stderr = ""
        raise
    finally:
        task = asyncio.ensure_future(cleanup())
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError


class AgyCloudBackend:
    # 名字即说明，help 留空；模型清单与默认值由 catalog.BACKEND_MODELS 给。
    META = {
        "help": "",
        "default_model": "配置决定",
        "models": ["配置决定"],
        "read_only_capable": True,
        "no_tools_capable": False,
    }

    @classmethod
    def efforts(cls, model=None):
        """与本地 agy 一致：带档位后缀的型号只认同名一档，xhigh 不在四档里。"""
        tier = _tier(model)
        if tier is None:
            return EFFORTS
        return (tier,) if tier in EFFORTS else ()

    async def run(
        self,
        task,
        cwd,
        env,
        session_id=None,
        system=None,
        model=None,
        on_event=None,
        timeout=1800,
        idle_timeout=300,
        read_only=False,
        network=True,
        effort=None,
        *,
        no_tools=False,
        cloud_relay=None,
        cloud_branch=None,
        remote_ref=None,
    ):
        if no_tools:
            raise RuntimeFailure("backend_error", "agy-cloud 不支持无工具模式（no_tools）")
        if not network:
            raise RuntimeFailure("backend_error", "agy-cloud 需要 boundary.network=true 以连接云端并同步 origin 分支")
        if effort:
            supported = self.efforts(model)
            if effort not in supported:
                tier = _tier(model)
                if tier is None or effort not in EFFORTS:
                    reason = f"agy-cloud 不支持 effort={effort}；可选 {'/'.join(EFFORTS)}（型号名带档位时只能写同档）"
                elif not supported:
                    reason = f"agy-cloud 的型号 {model} 已带档位 {tier}（不在四档里），不能另写 effort={effort}；去掉 effort"
                else:
                    reason = (
                        f"agy-cloud 的型号 {model} 已带档位 {tier}，effort={effort} 与之冲突；"
                        f"去掉 effort，或改用 {model.rsplit('-', 1)[0]}-{effort}"
                    )
                raise RuntimeFailure("backend_error", reason)

        if os.environ.get("PULSELOOP_AGY_CLOUD"):
            binary = find_binary("PULSELOOP_AGY_CLOUD", "agy", "找不到 agy；安装 Antigravity CLI 或设置 PULSELOOP_AGY_CLOUD")
        else:
            binary = find_binary("PULSELOOP_AGY", "agy", "找不到 agy；安装 Antigravity CLI 或设置 PULSELOOP_AGY_CLOUD")

        ws = Path(cwd)
        project = (env or {}).get("PULSELOOP_AGY_CLOUD_PROJECT") or os.environ.get("PULSELOOP_AGY_CLOUD_PROJECT")
        relay = cloud_git.cloud_relay_enabled(env, cloud_relay) or (cloud_git.normalize_remote_ref(remote_ref) is not None)

        async def emit(event):
            if on_event:
                value = on_event(event)
                if inspect.isawaitable(value):
                    await value

        start = await cloud_git.prepare_cloud_start(
            ws,
            backend_name="agy-cloud",
            relay=relay,
            read_only=read_only,
            cloud_branch=cloud_branch,
            remote_ref=remote_ref,
            env=env,
            legacy_prefix=SYNC_PREFIX,
            on_warning=emit,
        )
        origin = start["origin"]
        sync_branch = start["target_branch"]
        seed_sha = start["start_sha"]
        base_sha = start["base_sha"]
        start_ref = start["start_ref"]
        ephemeral_branch = start["ephemeral_branch"]
        initial_target_tip = start["initial_target_tip"]
        clone_url = _cloud_clone_url(origin)
        raw_stdout = ""
        materialized = False
        preserve_remote = ephemeral_branch is None
        verified_delete_sha: str | None = seed_sha
        confirmed_remote_sha: str | None = None

        async def check_remote_pushed() -> str | None:
            q = await _query_remote_branch(ws, sync_branch, attempts=1, backoffs=())
            if q.status == "exists" and cloud_git.is_new_commit(
                q.sha, seed_sha=seed_sha, initial_target_tip=initial_target_tip
            ):
                return q.sha
            return None

        async def finish_write(
            summary_text: str,
            *,
            has_complete_marked: bool = False,
            pre_checked_sha: str | None = None,
        ) -> tuple[dict | None, str | None]:
            nonlocal materialized, preserve_remote, verified_delete_sha, confirmed_remote_sha
            if read_only:
                return None, None
            # 仅扫描最终回答文本，不拼整段原始历史流
            reported_sha = cloud_git.extract_reported_commit_sha(summary_text)
            if relay:
                commit_sha = await cloud_git.resolve_relay_commit(
                    ws,
                    sync_branch,
                    seed_sha=seed_sha,
                    initial_target_tip=initial_target_tip,
                    reported_sha=reported_sha,
                    backend_name="agy-cloud",
                    pre_checked_sha=pre_checked_sha,
                    require_new_or_marked=not has_complete_marked,
                    query_fn=_query_remote_branch,
                    on_warning=emit,
                )
                confirmed_remote_sha = commit_sha
                return (
                    {
                        "origin": clone_url,
                        "branch": sync_branch,
                        "base_sha": base_sha,
                        "commit_sha": commit_sha,
                    },
                    commit_sha,
                )
            try:
                mat_sha = await _materialize_remote(
                    ws,
                    sync_branch,
                    seed_sha,
                    reported_sha=reported_sha,
                    initial_target_tip=initial_target_tip,
                    on_warning=emit,
                )
                materialized = True
                verified_delete_sha = mat_sha
                confirmed_remote_sha = mat_sha
                return None, mat_sha
            except BaseException as exc:
                if not cloud_git.is_rejected_remote_tree(exc):
                    preserve_remote = True
                raise

        try:
            turn_id = uuid.uuid4().hex[:10]
            prompt = _build_cloud_prompt(
                task,
                system=system,
                clone_url=clone_url,
                sync_branch=sync_branch,
                seed_sha=seed_sha,
                read_only=read_only,
                start_ref=start_ref,
                base_sha=base_sha,
                turn_id=turn_id,
            )
            if len(prompt.encode("utf-8")) > PROMPT_LIMIT:
                raise RuntimeFailure("backend_error", f"agy-cloud 提示词超过 {PROMPT_LIMIT} 字节上限，无法经 -i 传入")

            argv = [binary, "--remote-agent", "--mode", "auto", "--dangerously-skip-permissions"]
            if project:
                argv += ["--project", project]
            if model:
                argv += ["--model", model]
            if effort:
                argv += ["--effort", effort]
            if session_id:
                argv += ["--conversation", session_id]
            argv.append(f"-i={prompt}")

            clean_env = {k: v for k, v in (env or {}).items() if not k.startswith(HOST_PREFIX)}
            child_env = {
                **baseline_env(clean_env),
                **clean_env,
                "TERM": "xterm-256color",
                "COLUMNS": str(PTY_COLS),
                "LINES": str(PTY_ROWS),
            }
            for k in list(child_env):
                if k.startswith(HOST_PREFIX):
                    child_env.pop(k, None)

            run_res = await _run_pty_turn(
                argv,
                ws,
                child_env,
                timeout=max(1.0, float(timeout)),
                idle_timeout=min(float(idle_timeout), max(1.0, float(timeout))),
                remote_pushed_check=None if read_only else check_remote_pushed,
                turn_id=turn_id,
            )
            raw_stdout = _clean_ansi(run_res["raw"])
            screen = run_res["screen"]
            full = run_res["full"]

            conv_match = CONVERSATION_RE.findall(raw_stdout)
            returned_session = conv_match[-1] if conv_match else (session_id or "")
            if returned_session:
                await emit({"type": "session", "session_id": returned_session})

            summary, has_complete_marked = _extract_summary_with_status(
                full, fallback_raw=raw_stdout, turn_id=turn_id
            )
            if not summary:
                summary, has_complete_marked = _extract_summary_with_status(screen, turn_id=turn_id)

            # 1) 超时收件恢复：写模式触发总时限/空闲时限时，先查远端分支是否已有云端新提交；
            #    集中采用 finish_write 核验后的最新 SHA，严禁用旧 pre_remote_sha 覆盖 finish_write 结果
            if run_res["timed_out"] or run_res["idle_timed_out"]:
                pre_remote_sha = None if read_only else await check_remote_pushed()
                if pre_remote_sha:
                    out_ref, confirmed_sha = await finish_write(
                        summary,
                        has_complete_marked=True,
                        pre_checked_sha=pre_remote_sha,
                    )
                    final_sha = confirmed_sha or pre_remote_sha
                    kind_label = "空闲时限" if run_res["idle_timed_out"] else "总时限"
                    action_label = "已记录远端引用交由下游云端接力" if relay else "已自动收件并物化到本地工作树"
                    await emit({
                        "type": "warning",
                        "message": f"agy-cloud 触发{kind_label}，但远端同步分支 {sync_branch} 已收到新提交 {final_sha}，{action_label}",
                    })
                    if not summary:
                        summary = f"agy-cloud 触发{kind_label}前已推送提交 {final_sha}，宿主已自动收件恢复。"
                    actual_model = model or ""
                    if actual_model:
                        await emit({"type": "model", "model": actual_model})
                    return BackendResult(
                        returned_session,
                        summary,
                        {"seconds": run_res["seconds"]},
                        0,
                        stdout=raw_stdout,
                        stderr="",
                        model=actual_model,
                        remote_ref=out_ref,
                    )
                if run_res["timed_out"]:
                    raise RuntimeFailure("timeout", f"agy-cloud 超过总时限 {timeout}s")
                raise RuntimeFailure("timeout", f"agy-cloud 超过空闲时限 {idle_timeout}s（无新输出）")

            # 2) 发送失败/并发上限（如 15 个运行中环境）：优先按额度/认证分类；普通 Send Message Error 也绝不伪装成功
            saw_send_err = run_res["saw_send_error"] or bool(SEND_ERROR_RE.search(screen))
            if saw_send_err:
                classified = _classify_failure(screen + "\n" + raw_stdout, model)
                if classified is not None:
                    raise classified
                if not summary:
                    remote_sha = None if read_only else await check_remote_pushed()
                    if not remote_sha:
                        raise RuntimeFailure(
                            "provider_error",
                            f"agy-cloud 发送消息失败：{screen.strip()[-300:]}",
                        )

            succeeded = run_res["turn_done"] or (run_res["exit_code"] == 0 and bool(summary))
            if not succeeded:
                classified = _classify_failure(screen + "\n" + raw_stdout, model)
                if classified is not None:
                    raise classified
                code = run_res["exit_code"]
                tail = raw_stdout.strip()[-300:]
                raise RuntimeFailure("backend_error", f"agy-cloud 未正常完成回合（exit={code}）：{tail}")

            pre_salvaged = run_res["salvaged_remote_sha"]
            if not summary:
                classified = _classify_failure(screen + "\n" + raw_stdout, model)
                if classified is not None:
                    raise classified
                # 若写模式远端已推新提交但终端输出丢标记，也允许按远端提交收件并告警
                remote_sha = pre_salvaged or (None if read_only else await check_remote_pushed())
                if remote_sha:
                    pre_salvaged = remote_sha
                    await emit({
                        "type": "warning",
                        "message": f"agy-cloud 终端未提取到文本回答，但远端分支 {sync_branch} 已推送提交 {remote_sha}，已按远端提交收件",
                    })
                    summary = f"agy-cloud 已推送提交 {remote_sha}（终端文本缺失，宿主按远端提交收件）。"
                else:
                    raise RuntimeFailure("invalid_output", "agy-cloud 回合已结束但未提取到有效回答")

            out_ref, confirmed_sha = await finish_write(
                summary,
                has_complete_marked=has_complete_marked,
                pre_checked_sha=pre_salvaged,
            )
            if not read_only and run_res["salvaged_remote_sha"]:
                final_sha = confirmed_sha or run_res["salvaged_remote_sha"]
                action_label = "已记录远端引用交由下游云端接力" if relay else "已提前结束等待并物化到本地"
                await emit({
                    "type": "warning",
                    "message": (
                        f"agy-cloud 终端长时间静默，但检测到远端分支 {sync_branch} 已推送提交 "
                        f"{final_sha}，{action_label}"
                    ),
                })

            actual_model = model or ""
            if actual_model:
                await emit({"type": "model", "model": actual_model})
            return BackendResult(
                returned_session,
                summary,
                {"seconds": run_res["seconds"]},
                0,
                stdout=raw_stdout,
                stderr="",
                model=actual_model,
                remote_ref=out_ref,
            )
        except BaseException as exc:
            # 仅对明确标记的非法远端树拒收（如 gitlink）直接删临时分支；
            # 协议/文本解析类 invalid_output 仍须核对远端，且查询异常时保守保留分支
            if cloud_git.is_rejected_remote_tree(exc):
                rej_sha = cloud_git.verified_rejected_sha(exc)
                if rej_sha:
                    verified_delete_sha = rej_sha
            elif ephemeral_branch and not read_only and not materialized and not preserve_remote:
                q = await _query_remote_branch(ws, ephemeral_branch, attempts=1, backoffs=())
                if q.status == "error":
                    preserve_remote = True
                    await emit({
                        "type": "warning",
                        "message": (
                            f"agy-cloud 异常中断且查询远端临时分支 refs/heads/{ephemeral_branch} 失败，"
                            "已保守保留该远端分支以防丢失未物化提交"
                        ),
                    })
                elif q.status == "exists" and cloud_git.is_new_commit(
                    q.sha, seed_sha=seed_sha, initial_target_tip=initial_target_tip
                ):
                    preserve_remote = True
                    await emit({
                        "type": "warning",
                        "message": (
                            f"agy-cloud 异常中断，但远端同步分支 refs/heads/{ephemeral_branch} 已有未物化的新提交 "
                            f"{q.sha}，已保留该远端分支以防丢失"
                        ),
                    })
                elif q.status == "exists":
                    verified_delete_sha = q.sha
                elif q.status == "missing":
                    preserve_remote = True
            if not getattr(exc, "stdout", ""):
                exc.stdout = raw_stdout
            if not hasattr(exc, "stderr"):
                exc.stderr = ""
            raise
        finally:
            if ephemeral_branch and not preserve_remote:
                await _delete_remote_branch(
                    ws, ephemeral_branch, expected_sha=verified_delete_sha, on_warning=emit
                )

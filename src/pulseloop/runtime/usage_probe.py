"""用 pty 驱动交互式 CLI 的通用件（2026-10-19 usage-probe；目前只用于 commandcode 的 /usage 额度探测）。

为什么需要它：command-code 的 /usage 是交互模式里的本地浮层（CLI 用自己的登录从它的 API 取数，不调模型），
在 -p 无头模式里发 "/usage" 会被当成任务交给模型（2026-10-19 实测一次烧了约 57 万 token），
所以只能起交互进程、像人一样按键。这里用 os.openpty 加 asyncio 子进程：子进程的 stdin/stdout/stderr 接从端，
主端用 loop.add_reader 收集输出；不用线程，不用 pexpect 之类的阻塞库。

调用方（backends/commandcode.py 的 quota_status）负责：已核验版本、隔离环境、空临时目录 cwd、
只发 /usage·回车·Esc·Ctrl+C 这几个字节、总时限与解析。这里只提供会话机制，不认识任何具体 CLI。
"""
from __future__ import annotations

import asyncio
import codecs
import os
import re
import signal
import time

from .supervisor import _reclaim_session, baseline_env

# 终端转义序列：CSI、OSC（BEL 或 ST 结尾）、字符集选择、DEC 私有模式，加回车
_ANSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Z]|\x1b[=>]|\r")


def screen_text(raw: bytes) -> str:
    """pty 原始字节 → 去 ANSI 的文本。注意这是字节流的拼接，不是终端屏幕的最终状态：
    原地重画的内容会重复出现，调用方要自己取最后一段（如最后一个 USAGE 段）。"""
    return _ANSI.sub(b"", raw).decode("utf-8", "replace")


# 流尾的候选可能随下一段完成；完整匹配与 screen_text 使用同一模式。
_ANSI_STREAM = re.compile(_ANSI.pattern + rb"|(?P<partial>\x1b(?:\[[0-9;?]*[ -/]*|\][^\x07\x1b]*\x1b?|[()])?)\Z")


_OSC_PAYLOAD = re.compile(rb"[^\x07\x1b]*")
_CSI_PARAMETERS = re.compile(rb"[0-9;?]*")
_CSI_INTERMEDIATES = re.compile(rb"[ -/]*")


class _Screen:
    """稳定前缀与未定 ANSI 尾段各自增量解码，完整转义可丢弃尾段。"""

    def __init__(self, mark):
        self.end = mark
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.prefix = ""
        self.preview = ""
        self._short = b""
        self._pending = None
        self._tail_decoder = None
        self._tail = ""

    def _begin(self, candidate):
        if candidate.startswith(b"\x1b]"):
            self._pending = "osc_st" if candidate.endswith(b"\x1b") else "osc"
            if self._pending == "osc_st":
                candidate = candidate[:-1]  # 这个 ESC 也可能是下一条转义的起点
        elif candidate.startswith(b"\x1b["):
            self._pending = "csi_intermediates" if len(candidate) > 2 and 32 <= candidate[-1] <= 47 else "csi_parameters"
        else:
            self._short = candidate  # 单独 ESC 或字符集选择前缀，至多两字节
            return
        self._tail_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._tail_decoder.setstate(self.decoder.getstate())
        self._append_tail(candidate)

    def _append_tail(self, raw):
        if self._pending in ("osc", "osc_st"):
            raw = _ANSI.sub(b"", raw)  # OSC 尚未闭合时，只有回车需要从暂显内容去掉
        self._tail += self._tail_decoder.decode(raw, final=False)

    def _finish(self, keep):
        if keep:
            self.prefix += self._tail
            self.decoder = self._tail_decoder
        self._pending = self._tail_decoder = None
        self._tail = ""

    def _continue_osc(self, raw):
        if self._pending == "osc_st":
            complete = raw.startswith(b"\\")
            self._finish(keep=not complete)
            return raw[1:] if complete else b"\x1b" + raw
        stop = _OSC_PAYLOAD.match(raw).end()
        if stop < len(raw):
            if raw[stop] == 7:
                self._finish(keep=False)
                return raw[stop + 1:]
            if raw[stop + 1:stop + 2] == b"\\":
                self._finish(keep=False)
                return raw[stop + 2:]
        self._append_tail(raw[:stop])
        if stop == len(raw):
            return b""
        if stop + 1 == len(raw):
            self._pending = "osc_st"
            return b""
        # 非 ST 的 ESC 终止旧候选，从这一个 ESC 开始识别新序列。
        self._finish(keep=True)
        return raw[stop:]

    def _continue_csi(self, raw):
        parameters = _CSI_PARAMETERS.match(raw).end() if self._pending == "csi_parameters" else 0
        stop = _CSI_INTERMEDIATES.match(raw, parameters).end()
        if stop < len(raw) and 64 <= raw[stop] <= 126:
            self._finish(keep=False)
            return raw[stop + 1:]
        self._append_tail(raw[:stop])
        if stop == len(raw):
            if stop > parameters:
                self._pending = "csi_intermediates"
            return b""
        self._finish(keep=True)
        return raw[stop:]

    def read(self, buf):
        if len(buf) == self.end:
            return self.preview
        raw = bytes(buf[self.end:])
        self.end = len(buf)
        if self._pending in ("osc", "osc_st"):
            raw = self._continue_osc(raw)
        elif self._pending is not None:
            raw = self._continue_csi(raw)
        elif self._short:
            raw = self._short + raw
            self._short = b""

        if raw:
            pieces = []
            start = 0
            candidate = None
            for match in _ANSI_STREAM.finditer(raw):
                pieces.append(raw[start:match.start()])
                start = match.end()
                if match.lastgroup == "partial":
                    candidate = match.group()
            pieces.append(raw[start:])
            self.prefix += self.decoder.decode(b"".join(pieces), final=False)
            if candidate is not None:
                self._begin(candidate)

        decoder = self._tail_decoder if self._tail_decoder is not None else self.decoder
        utf8_tail, _ = decoder.getstate()
        pending_escape = b"\x1b" if self._pending == "osc_st" else self._short
        self.preview = self.prefix + self._tail + (utf8_tail + pending_escape).decode("utf-8", "replace")
        return self.preview


class ProbeError(Exception):
    """探测失败（超时、进程异常、输出不全）。调用方一律转成 ok:false，不向上抛。"""


SCAN_EVERY = 0.25      # 后台扫描进程表的间隔：记下探测进程的全部后代，退出时连逃出会话的一并回收
SEND_RETRIES = 200     # send() 遇到 pty 写满时最多让出事件循环重试这么多次（每次 10ms），之后判探测失败


async def _ps_table() -> dict[int, tuple[int, str, str]]:
    """pid → (ppid, stat, lstart)。lstart 固定 C locale，用来确认"还是当初那个进程"（防 pid 复用误杀）。"""
    proc = await asyncio.create_subprocess_exec(
        "ps", "-axo", "pid=,ppid=,stat=,lstart=", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={**baseline_env(), "LC_ALL": "C"})
    out, _ = await proc.communicate()
    rows: dict[int, tuple[int, str, str]] = {}
    for line in out.decode("utf-8", "replace").splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            rows[int(parts[0])] = (int(parts[1]), parts[2], parts[3].strip())
        except ValueError:
            continue
    return rows


class PtySession:
    """一个交互式子进程：os.openpty + asyncio，主端 add_reader 收集全部输出到 buf。

    send() 只写字节串，写什么由调用方负责（本项目的约定：探测只发 /usage、回车、Esc、Ctrl+C）。
    退出时回收整个进程树：子进程 start_new_session（pid 即 pgid 即 session id），不论组长是否已经退出——
    组长先走时同会话的后代按会话回收（复用 supervisor._reclaim_session），setsid 逃出会话的后代靠运行期间
    每 SCAN_EVERY 秒扫描进程表记下的后代名单（pid + 启动时刻，核对一致才杀）回收。"""

    def __init__(self, argv: list[str], *, cwd: str, env: dict):
        self._argv, self._cwd, self._env = argv, cwd, env
        self.buf = bytearray()
        self._screens = {}
        self.eof = False
        self._master: int | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._seen: dict[int, str] = {}          # 记下的后代 pid → lstart
        self._scanner: asyncio.Task | None = None

    async def __aenter__(self) -> "PtySession":
        master, slave = os.openpty()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self._argv, cwd=self._cwd, env=self._env,
                stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        except BaseException:
            os.close(master)
            os.close(slave)
            raise
        os.close(slave)          # 父进程只留主端
        os.set_blocking(master, False)
        self._master = master
        asyncio.get_running_loop().add_reader(master, self._pump)
        self._scanner = asyncio.ensure_future(self._scan_loop())
        return self

    def _pump(self) -> None:
        try:
            chunk = os.read(self._master, 65536)
        except BlockingIOError:   # pump_now 已经把这一批读走了
            return
        except OSError:           # 子进程退出后从端关闭，主端读到 EIO
            chunk = b""
        if chunk:
            self.buf += chunk
        else:
            self.eof = True
            asyncio.get_running_loop().remove_reader(self._master)

    def pump_now(self) -> None:
        """把主端里已经到达、还没轮到 add_reader 回调的输出同步读完（不等新输出）。
        发送确认键前先调它再看屏幕：复核的是发送前一刻的画面，中间没有 await，读完就发。"""
        while self._master is not None and not self.eof:
            before = len(self.buf)
            self._pump()
            if len(self.buf) == before:
                return

    async def _scan(self) -> dict[int, tuple[int, str, str]]:
        """进程表里把探测进程（含已记下的）的后代并入名单。返回这次的进程表。"""
        table = await _ps_table()
        lead = self._proc.pid
        known = {pid for pid, lstart in self._seen.items() if pid in table and table[pid][2] == lstart}
        if lead in table and "Z" not in table[lead][1]:
            known.add(lead)
            self._seen.setdefault(lead, table[lead][2])
        grew = True
        while grew:
            grew = False
            for pid, (ppid, stat, lstart) in table.items():
                if pid not in known and ppid in known and "Z" not in stat:
                    known.add(pid)
                    self._seen[pid] = lstart
                    grew = True
        return table

    async def _scan_loop(self) -> None:
        try:
            while True:
                await self._scan()
                await asyncio.sleep(SCAN_EVERY)
        except asyncio.CancelledError:
            raise
        except Exception:   # 扫描只是兜底；出错不影响探测本身
            return

    async def send(self, data: bytes) -> None:
        for _ in range(SEND_RETRIES):
            try:
                n = os.write(self._master, data)
            except BlockingIOError:
                await asyncio.sleep(0.01)   # pty 写满：让出事件循环再试，不阻塞
                continue
            data = data[n:]
            if not data:
                return
        raise ProbeError("向探测进程写入超时（pty 写满）")

    def kill(self) -> None:
        """立刻对整个进程组发 SIGKILL（不走优雅退出）。进程已不在就什么都不做。"""
        try:
            os.killpg(self._proc.pid, signal.SIGKILL)   # start_new_session：pid 即 pgid
        except (ProcessLookupError, PermissionError):
            pass

    def text_since(self, mark: int) -> str:
        if mark < 0:
            return screen_text(bytes(self.buf[mark:]))  # 负偏移会随着 buf 增长移动
        if mark >= len(self.buf):
            return ""
        screen = self._screens.get(mark)
        if screen is None or screen.end > len(self.buf):
            if screen is None and len(self._screens) == 3:
                self._screens.pop(next(iter(self._screens)))  # 启动画面、输入回显、回车后三个标记
            screen = self._screens[mark] = _Screen(mark)
        return screen.read(self.buf)

    async def wait_idle(self, idle: float, cap: float, *, min_elapsed: float = 0.0) -> None:
        """等到"有输出之后沉默了 idle 秒"或 cap 秒上限。用于判断启动画面已画完（输入框出现）。"""
        start = time.monotonic()
        last_len, last_change = -1, start
        while True:
            await asyncio.sleep(0.05)
            now = time.monotonic()
            if len(self.buf) != last_len:
                last_len, last_change = len(self.buf), now
            if last_len > 0 and now - last_change >= idle and now - start >= min_elapsed:
                return
            if now - start >= cap:
                return

    async def wait_until(self, pred, timeout: float) -> bool:
        """等到 pred() 为真（每 50ms 查一次）或超时。超时就返回 False，由调用方决定怎么办。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            await asyncio.sleep(0.05)
        return pred()

    async def wait_stable(self, pred, quiet: float, timeout: float) -> bool:
        """pred() 为真，并且输出已经静止（buf 没再增长）至少 quiet 秒，才算数；超时返回 False。
        用于"帧画完了"的判断：只看到帧的一部分就不放行。"""
        deadline = time.monotonic() + timeout
        last_len, last_change = len(self.buf), time.monotonic()
        while True:
            now = time.monotonic()
            if len(self.buf) != last_len:
                last_len, last_change = len(self.buf), now
            if pred() and now - last_change >= quiet:
                return True
            if now >= deadline:
                return False
            await asyncio.sleep(0.05)

    async def wait_exit(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while not self.eof and self._proc.returncode is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

    async def _sweep(self) -> None:
        """杀名单里还活着、且仍是当初那个进程（pid 与启动时刻都对得上）的后代。"""
        try:
            table = await _ps_table()
        except Exception:
            return
        for pid, lstart in list(self._seen.items()):
            row = table.get(pid)
            if row is None or row[2] != lstart or "Z" in row[1]:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    async def __aexit__(self, *exc) -> None:
        # 回收放进独立任务并 shield 到跑完：清理中途再来的取消只记下，不打断 kill/sweep/wait（R4）；
        # 跑完再把取消抛出去，不吞取消，也不留下没人等的清理任务。与 supervisor.run_process 的回收同一做法。
        cleanup = asyncio.ensure_future(self._cleanup())
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                if cleanup.cancelled():   # 清理任务自己被取消（事件循环关闭）：照常传播
                    raise
                cancelled = True
        cleanup.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _cleanup(self) -> None:
        if self._scanner is not None:
            self._scanner.cancel()
            try:
                await self._scanner
            except BaseException:   # CancelledError 或扫描器自己的异常，都不该打断收尾
                pass
            self._scanner = None
        if self._master is not None:
            asyncio.get_running_loop().remove_reader(self._master)
            os.close(self._master)
            self._master = None
        proc = self._proc
        if proc is None:
            return
        try:
            await self._scan()            # 最后一次并入名单：杀之前还在的后代都记下
        except Exception:
            pass
        if proc.returncode is None:
            self.kill()                   # 组还在：整组 SIGKILL（组长先退出的情形由下面的会话回收兜底）
        await self._sweep()               # setsid 逃出会话的后代：按名单杀
        try:
            await _reclaim_session(proc.pid)   # 同会话的其余成员（含组长已退出后仍活着的后代）
        except Exception:
            pass
        await self._sweep()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except Exception:
            pass

"""额度账本的文件读写：flock、fsync、mkdir 都在这里（副作用归 runtime）；条目校验、规范行、解析是 kernel/ledger.py 的纯函数。

账本是跨运行、跨仓库共享的文件，多个运行器进程会同时追加，所以锁是"单次追加的短时锁"，不是 store 那种运行期独占锁，
两把锁互不相干，也不共用 .lock 文件。

写：append() 在 flock(LOCK_EX) 内把一整行写完并 fsync，再放锁。持锁时若发现文件不以换行结尾（上次崩溃留下的半行），
  先补一个换行再写，免得新行粘在半行后面；半行本身留在原处，不截断、不改写——别的进程可能正在读它。
  条目先过 check_entry，不合法抛 LedgerError，什么都不写。目录以 0o700 创建，新建文件（0o600）后 fsync 目录。
读：read_entries() 在 flock(LOCK_SH) 内读完整个文件（写者持有 EX 时读者等待，所以读到的尾部半行一定是崩溃遗留，
  不是别人正在写的）。**坏行不抛**：逐行解析，坏行、不合 schema 的行、末尾半行跳过并在 problems 里报告
  （账本是 fail-soft 的，一行坏账不应让所有运行停摆；要不要因此拒跑由调用方看 problems 决定）。
  **IO 失败会抛**：任何 OSError（权限、磁盘、路径是目录……）统一包成 LedgerError；等锁超时抛 LedgerBusy（LedgerError 的子类）。
等锁：轮询 LOCK_NB，间隔用 asyncio.sleep，不阻塞事件循环，不用线程。小文件 IO（read/write/fsync）按 runtime 的规矩直接同步调用。
路径由调用方给；DEFAULT_PATH 只是约定的缺省位置，函数不会自己去碰它。
"""
from __future__ import annotations

import asyncio
import fcntl
import os
import time
from pathlib import Path

from pulseloop.kernel.ledger import LedgerError, LedgerRead, check_entry, line_of, parse

DEFAULT_PATH = Path.home() / ".pulseloop" / "quota" / "ledger.jsonl"
LOCK_TIMEOUT = 10.0
_POLL = 0.005


class LedgerBusy(LedgerError):
    """等锁超时。"""


async def _lock(fd: int, mode: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise LedgerBusy(f"账本被占用超过 {timeout:g} 秒") from None
            await asyncio.sleep(_POLL)


def _write_all(fd: int, data: bytes) -> None:
    """写完整个 data（处理短写）。单独成函数，测试用它在写一半时停住来证明锁真的在保护。"""
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


async def append(path: str | os.PathLike, entry, *, timeout: float = LOCK_TIMEOUT) -> None:
    """追加一条。先过 schema（不合法抛 LedgerError，什么都不写）；持 EX 锁写一整行并 fsync。"""
    errs = check_entry(entry)
    if errs:
        raise LedgerError("账本条目不合 schema：" + "；".join(errs))
    data = line_of(entry)
    p = Path(path)
    try:
        os.makedirs(p.parent, mode=0o700, exist_ok=True)
        created = not p.exists()
        fd = os.open(p, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            await _lock(fd, fcntl.LOCK_EX, timeout)
            try:
                size = os.fstat(fd).st_size
                if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
                    data = b"\n" + data   # 上次崩溃留下半行：另起一行，半行原样留着
                _write_all(fd, data)
                os.fsync(fd)
                if created:
                    _fsync_dir(p.parent)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    except LedgerError:
        raise
    except OSError as e:
        raise LedgerError(f"账本 {p} 写入失败：{e}") from e


async def read_entries(path: str | os.PathLike, *, timeout: float = LOCK_TIMEOUT) -> LedgerRead:
    """读全部合法条目；坏行跳过并报告（不抛）；文件不存在是空账本；IO 失败抛 LedgerError，等锁超时抛 LedgerBusy。"""
    p = Path(path)
    try:
        fd = os.open(p, os.O_RDONLY)
    except FileNotFoundError:
        return LedgerRead([], [])
    except OSError as e:
        raise LedgerError(f"账本 {p} 打不开：{e}") from e
    try:
        await _lock(fd, fcntl.LOCK_SH, timeout)
        try:
            chunks = []
            while True:
                b = os.read(fd, 1 << 20)
                if not b:
                    break
                chunks.append(b)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except LedgerError:
        raise
    except OSError as e:
        raise LedgerError(f"账本 {p} 读取失败：{e}") from e
    finally:
        os.close(fd)
    return parse(b"".join(chunks))

"""运行目录：只追加的事件日志、回放。真相只有 events.jsonl，状态总是从它折叠出来，不另存快照。

阻塞 IO：kernel 允许的阻塞 IO 只有 store 的打开、追加、读日志，全是运行目录里的本地小文件。
这是契约（contracts/AGENTS.md），不是例外扩大；内核其余部分不做 IO。

读写边界都过校验：append 和 replay 都核对 id 与内容一致、过 event schema，再交给 reducer。
append 写盘或 fsync 出错后 store 进入 broken 状态，拒绝后续 append，必须重新 open 走恢复逻辑。

每条事件只严格校验一次：持锁方在 open_log 时严格读一次，之后每次 append 成功就把写下的那一行接到内存列表，
read_history() 共享深只读事件，read_events() 返回隔离的 JSON 容器。broken 后改回读盘，直到重新 open。
没持锁的只读方照旧读盘；要轮询的只读方用 EventReader，只解析新追加的完整行。缓存只在内存，不写任何文件。

运行目录独占：create/open 用 fcntl.flock 独占锁住 run_dir/.lock，持有到 close()（也可用 with）。
第二个打开者（别的进程，或同进程里另开的 Store）抛 StoreError("运行目录被占用")。关闭后不能再 append。

布局 runs/<loop_name>/<run_id>/：
  .lock                目录锁
  loop.json            run 开始时的定义拷贝，保留作者的声明顺序（不按键名排序：同一波节点的派发顺序看声明顺序）；
                       digest 与键序无关，等于 run_started.loop_digest。旧版写的按键排序副本照旧能打开与恢复
  events.jsonl         一行一个事件（规范 JSON），只追加
  events.jsonl.torn    崩溃时写了一半的尾行，打开时从日志里摘出来存这里
  nodes/r<round>/<node>.<attempt>/  节点产物（stdout、stderr、prompt…），由 runtime 写
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from . import types
from .events import canonical_json, digest, event_id
from .state import State, fold, freeze, reduce


class StoreError(RuntimeError):
    pass


class LogReadBusy(StoreError):
    """读取期间文件持续变化，这次没有取得可校验的日志视图。"""


def _check_component(value: str, what: str) -> None:
    """run_id、loop 名必须是单个路径分量，不许逃出 runs/。"""
    if (not isinstance(value, str) or value in ("", ".", "..") or "/" in value or "\\" in value
            or "\0" in value or Path(value).is_absolute()):
        raise StoreError(f"{what} 必须是单个路径分量：{value!r}")


def _check_event(ev: Mapping, where: str) -> None:
    """读写边界的校验：id 与内容一致，过 event schema。"""
    if not isinstance(ev, Mapping):
        raise StoreError(f"{where}：事件不合 schema：必须是对象")
    try:
        expect = event_id(ev.get("run_id"), ev.get("type"), ev.get("round"), ev.get("branch"),
                          ev.get("node"), ev.get("attempt"), ev.get("payload"))
    except (TypeError, ValueError) as e:
        raise StoreError(f"{where}：事件不能规范化：{e}") from None
    if ev.get("id") != expect:
        raise StoreError(f"{where}：事件 id 与内容不符：{ev.get('id')} ≠ {expect}")
    errors = types.validate("event", ev)
    if errors:
        raise StoreError(f"{where}：事件不合 schema：" + "；".join(
            f"/{'/'.join(map(str, e.absolute_path))} {e.message}" for e in errors))


def _parse_lines(lines: list[bytes], first: int = 1) -> list[dict]:
    """逐行解析并过 _check_event；first 是第一行的行号（报错用）。全量读与增量读共用这一个口径。"""
    events = []
    for i, line in enumerate(lines, first):
        try:
            ev = json.loads(line)
        except (ValueError, UnicodeError) as e:
            raise StoreError(f"events.jsonl 第 {i} 行损坏：{e}") from None
        _check_event(ev, f"events.jsonl 第 {i} 行")
        events.append(ev)
    return events


def _read_events(path: Path) -> tuple[list[dict], bytes | None]:
    lines = Path(path).read_bytes().split(b"\n")
    tail = lines.pop()  # 没有换行的尾段一律按半行丢弃，包括合法 JSON
    return _parse_lines(lines), tail or None


def read_events_strict(path: Path) -> list[dict]:
    """只读解析事件文件：逐行过 schema、重算 id；丢弃未换行尾段，不改文件、不折叠状态。"""
    return _read_events(path)[0]


def _version(file) -> tuple[int, int, int, int, int]:
    st = os.fstat(file.fileno())
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


class EventReader:
    """分块核对完整旧前缀，只解码和校验新增完整行。前缀变化、截断或替换时整份重验。

    无换行尾段记在 torn_tail。读取期间日志持续变化时报 LogReadBusy。
    忙碌或读取失败均保留已校验的进度。
    """

    _CHUNK_BYTES = 64 * 1024

    def __init__(self, path: Path):
        self.path = Path(path)
        self.torn_tail: bytes | None = None
        self._events: list[Mapping] = []
        self._identity: tuple[int, int] | None = None
        self._size = self._offset = 0
        self._prefix_digest = hashlib.sha256().digest()

    def _read_prefix(self, file):
        prefix = hashlib.sha256()
        remaining = self._offset
        while remaining:
            chunk = file.read(min(remaining, self._CHUNK_BYTES))
            if not chunk:
                break
            prefix.update(chunk)
            remaining -= len(chunk)
        return prefix

    def read(self) -> tuple[list[dict], bool]:
        """返回 (这次新校验的事件, 是否整份重读)；整份重读时第一项就是全部事件。"""
        for _ in range(3):
            with open(self.path, "rb", buffering=0) as file:
                version = _version(file)
                identity, size = version[:2], version[2]
                reset = identity != self._identity or size < self._size
                prefix = self._read_prefix(file) if not reset else hashlib.sha256()
                if prefix.digest() != self._prefix_digest or file.tell() != self._offset:
                    file.seek(0)
                    prefix = hashlib.sha256()
                    reset = True
                start = file.tell()
                data = file.read(size - start)
                if len(data) == size - start and _version(file) == version:
                    break
        else:
            raise LogReadBusy("读取 events.jsonl 时文件持续变化")

        lines = data.split(b"\n")
        tail = lines.pop()
        new = _parse_lines(lines, 1 if reset else len(self._events) + 1)
        complete = memoryview(data)[:len(data) - len(tail)]
        prefix.update(complete)
        frozen = [freeze(ev) for ev in new]
        if reset:
            self._events = frozen
        else:
            self._events.extend(frozen)
        self._identity, self._size = identity, size
        self._offset = start + len(complete)
        self._prefix_digest, self.torn_tail = prefix.digest(), tail or None
        return new, reset

    def events(self) -> list[dict]:
        """到目前为止读到的全部事件（独立副本）。"""
        return [_json_copy(ev) for ev in self._events]

    @property
    def count(self) -> int:
        return len(self._events)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _json_copy(value):
    """已冻结的 JSON 仅含 mappingproxy、tuple 和标量。"""
    kind = type(value)
    if kind is MappingProxyType:
        return {k: _json_copy(v) for k, v in value.items()}
    if kind is tuple:
        return [_json_copy(v) for v in value]
    return value


class Store:
    def __init__(self, run_dir: Path):
        self.dir = Path(run_dir)
        self.events_path = self.dir / "events.jsonl"
        self.torn_tail: bytes | None = None   # 最近一次 replay 丢弃的不完整尾行
        self.state = State()
        self.broken = False                   # 写盘失败后为 True，必须重新 open
        self._loop: dict | None = None
        self._lock_fd: int | None = None
        self._events: list[Mapping] | None = None  # 持锁方的内存日志：open_log 严格读一次，append 成功逐条接上

    # ---- 锁 ----

    def _lock(self) -> None:
        fd = os.open(self.dir / ".lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise StoreError(f"运行目录被占用：{self.dir}") from None
        self._lock_fd = fd

    def _require_lock(self, what: str) -> None:
        """所有写入与恢复入口都要先持锁：没经 create/open 打开、或已 close 的对象一律拒绝。"""
        if self._lock_fd is None:
            raise StoreError(f"store 没持有运行目录锁（已关闭或没经 create/open 打开），不能{what}")

    def close(self) -> None:
        """释放目录锁。重复调用无害。"""
        self._events = None
        if self._lock_fd is not None:
            fd, self._lock_fd = self._lock_fd, None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    @classmethod
    def _locked(cls, run_dir: Path, setup) -> "Store":
        store = cls(run_dir)
        store._lock()
        try:
            setup(store)
            store.open_log()
        except BaseException:
            store.close()
            raise
        return store

    # ---- 打开与创建 ----

    @classmethod
    def create(cls, root: Path, loop: Mapping, run_id: str) -> "Store":
        """新建运行目录并拷贝 loop 定义（保留传入定义的键序，B-01）。目录已存在且定义不同则拒绝。"""
        _check_component(loop["name"], "loop 名")
        _check_component(run_id, "run_id")
        run_dir = Path(root) / "runs" / loop["name"] / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        def setup(store: "Store") -> None:
            loop_file = run_dir / "loop.json"
            if loop_file.exists():
                if store.loop_digest() != digest(loop):
                    raise StoreError(f"{run_dir} 已存在且 loop 定义不同")
            else:
                tmp = run_dir / "loop.json.tmp"
                with open(tmp, "wb") as f:
                    f.write(json.dumps(loop, ensure_ascii=False, indent=2).encode("utf-8") + b"\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, loop_file)
            if not store.events_path.exists():
                store.events_path.touch()
            _fsync_dir(run_dir)

        return cls._locked(run_dir, setup)

    @classmethod
    def open(cls, run_dir: Path) -> "Store":
        if not (Path(run_dir) / "events.jsonl").exists():
            raise StoreError(f"{run_dir} 没有 events.jsonl")
        return cls._locked(Path(run_dir), lambda store: None)

    def open_log(self) -> State:
        """恢复：回放日志；崩溃留下的半行摘到 events.jsonl.torn 并截断；无论有没有半行都 fsync 日志，
        因为上次失败的可能正是 fsync。任何一步出错都保持 broken=True，全部成功才清除。"""
        self._require_lock("恢复")
        self.broken, self._events = True, None   # 恢复总是读盘，不信旧缓存
        events, state = self._replay()
        cached = [freeze(ev) for ev in events]
        if self.torn_tail:
            with open(self.dir / "events.jsonl.torn", "ab") as f:
                f.write(self.torn_tail + b"\n")
                f.flush()
                os.fsync(f.fileno())
        size = self.events_path.stat().st_size - len(self.torn_tail or b"")
        with open(self.events_path, "r+b") as f:
            f.truncate(size)
            f.flush()
            os.fsync(f.fileno())
        _fsync_dir(self.dir)
        self.state, self.broken, self._events = state, False, cached
        return self.state

    def _loaded(self) -> dict:
        if self._loop is None:
            self._loop = json.loads((self.dir / "loop.json").read_text(encoding="utf-8"))
        return self._loop

    def loop(self) -> dict:
        """loop 定义的深拷贝。内部缓存不外泄：调用方改返回值不影响 store 核对事件用的图。"""
        return copy.deepcopy(self._loaded())

    def loop_digest(self) -> str:
        return digest(self._loaded())

    def node_dir(self, node: str, attempt: int, round: int | None = None) -> Path:
        """产物目录带轮号：nodes/r<round>/<node>.<attempt>/。过渡期兼容：round 省略时用 state 当前轮。"""
        self._require_lock("建节点目录")
        rnd = self.state.round if round is None else round
        path = self.dir / "nodes" / f"r{rnd}" / f"{node}.{attempt}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    # ---- 日志 ----

    def append(self, event: Mapping) -> int:
        """追加一个事件，返回它的 seq。id 已存在则不写，返回已有 seq。

        顺序：broken 检查 → id 必须是字符串 → 定 seq（已见过的 id 取它原来的 seq）→ 按内容核对 id
        （同 id 不同内容报错）并过 schema → 查重（已见过的 id 返回旧 seq，不写；这次传入的事件仍已被校验一次）
        → run_started.loop_digest 与 loop.json 一致 → reduce（不相容即抛，什么都不写）→ 写一行并 fsync。
        写盘失败进入 broken。
        """
        self._require_lock("追加")
        if self.broken:
            raise StoreError("上次写盘失败，store 已停用；重新 Store.open() 走恢复逻辑")
        ev = dict(event)
        if not isinstance(ev.get("id"), str):   # B-11：查已见 id 之前核对类型，不让 TypeError 漏出
            raise StoreError(f"append：事件 id 必须是字符串，收到 {type(ev.get('id')).__name__}")
        ev["seq"] = self.state.seen.get(ev["id"], self.state.last_seq + 1)
        _check_event(ev, "append")
        if ev["id"] in self.state.seen:
            return ev["seq"]
        if ev["type"] == "run_started" and ev["payload"]["loop_digest"] != self.loop_digest():
            raise StoreError("run_started.loop_digest 与运行目录里的 loop.json 不一致")
        new_state = reduce(self.state, ev, loop=self._loaded())
        line = canonical_json(ev)
        try:
            fd = os.open(self.events_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                _write_all(fd, line + b"\n")
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            self.broken, self._events = True, None   # 写没写进去说不清：缓存作废，之后读盘
            raise
        self.state = new_state
        if self._events is not None:
            self._events.append(freeze(json.loads(line)))  # 保留落盘键序，冻结后可供内部读取共享
        return ev["seq"]

    def read_history(self) -> list[Mapping]:
        """返回独立列表，持锁时共享深只读事件；失锁或写盘失败后严格重读。"""
        if self._events is not None:
            self.torn_tail = None
            return self._events.copy()
        events, self.torn_tail = _read_events(self.events_path)
        return [freeze(ev) for ev in events]

    def read_events(self) -> list[dict]:
        """返回可修改且相互隔离的 JSON 容器，供需要交付普通 JSON 的调用方使用。"""
        if self._events is not None:
            self.torn_tail = None
            return [_json_copy(ev) for ev in self._events]
        events, self.torn_tail = _read_events(self.events_path)
        return events

    def replay(self) -> State:
        return self._replay()[1]

    def _replay(self) -> tuple[list[dict], State]:
        events = self.read_events()
        loop = json.loads((self.dir / "loop.json").read_text(encoding="utf-8"))
        loop_digest = digest(loop)
        if any(ev["type"] == "run_started" and ev["payload"]["loop_digest"] != loop_digest for ev in events):
            raise StoreError("定义与日志不一致")
        state = fold(events, loop=loop)
        self._loop = loop
        return events, state

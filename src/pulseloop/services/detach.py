"""派生运行器：run/resume 起成独立子进程，跑多久都不依赖起它的那个进程。

子进程 setsid（自己的会话与进程组），stdin 收一份 JSON 请求后关闭，stdout/stderr 追加到 <run_dir>/runner.log，
结束时往 stdout 写一行 OUTCOME 加结果 JSON。起它的进程（MCP 服务、CLI run --detach）退出、断开、被杀都不影响它；
之后任何进程只读事件日志就能知道它跑到哪了（services.progress），回答由起它的一方先写进日志再起一次运行器
（resume.record_answer）。

活着与否看 <run_dir>/runner.lock：运行器整个生命周期持有独占 flock，探测方只取共享锁试一下就放（不碰 Store 的
.lock，免得探测撞上运行器正在打开日志）。运行器拿 runner.lock 时短暂重试，探测窗口只有几微秒。
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Mapping

import pulseloop

from .common import Outcome

RUNNER_LOG = "runner.log"
RUNNER_LOCK = "runner.lock"
CLAIM = "pulseloop-runner-claim "
OUTCOME = "pulseloop-runner-outcome "
# 运行器拿到 runner.lock 后写的一行：起它的一方据此分辨"日志里的新事件是我这个运行器写的"还是别的运行器写的
LOCKED = "pulseloop-runner-locked "
# 运行器拿 runner.lock 的重试时长：探测方只持有几微秒；还拿不到说明另一个运行器正活着
LOCK_RETRY = 3.0
POLL = 0.2
# 起运行器的一方没对子进程 wait 前它会成僵尸；每次进本模块都顺手收掉已退出的
_children: list[subprocess.Popen] = []


@dataclass
class Spawned:
    """起好的运行器：proc 只在起它的进程里有；log_offset 是起跑前 runner.log 的长度，用来找这一次的结果行。"""
    run_dir: Path
    proc: subprocess.Popen
    log_offset: int = 0
    created: list[Path] = field(default_factory=list)   # 为放 runner.log 新建的目录与 .gitignore（起跑即失败时删回去）

    claim: str | None = None

    @property
    def pid(self) -> int:
        return self.proc.pid

    def exited(self) -> bool:
        return self.proc.poll() is not None


def _reap() -> None:
    _children[:] = [p for p in _children if p.poll() is None]


@contextmanager
def claim_run_root(root: Path, *, create: bool = True, created: list[Path] | None = None):
    """锁定当前运行根 inode。等待期间若旧根被回收，重新打开路径再认领。"""
    while True:
        if create:
            if created is None:
                root.mkdir(parents=True, exist_ok=True)
            else:
                for path in (*reversed(root.parents), root):
                    try:
                        path.mkdir()
                    except FileExistsError:
                        continue
                    created.append(path)
        try:
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            if create:
                continue
            raise
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                current = root.stat(follow_symlinks=False)
            except FileNotFoundError:
                if create:
                    continue
                raise
            locked = os.fstat(fd)
            if (locked.st_dev, locked.st_ino) != (current.st_dev, current.st_ino):
                continue
            yield
            return
        finally:
            os.close(fd)


class SpawnError(OSError):
    """运行器没起来。stage：dirs（建运行目录 / .gitignore）、log（打开或写 runner.log）、process（起子进程）；
    path 是出错的那个路径（process 时是解释器）；hint 是按这一步给的改法。抛之前 spawn 已把这一次新建的目录与文件删回
    （原来就在的不动），message 带真实原因（异常类型与原文），__cause__ 是原异常。是 OSError 的子类：接 OSError 的调用方照旧接得住。"""

    def __init__(self, message: str, stage: str, path: Path):
        super().__init__(message)
        self.stage, self.path = stage, path
        self.hint = {"dirs": f"修好运行目录 {path} 所在位置（权限、同名文件）",
                     "log": f"修好 {path} 所在目录（权限、同名目录）",
                     "process": f"检查运行器用的 Python 解释器 {path} 能否执行"}[stage]

    def __str__(self) -> str:
        return self.args[0]


STAGE_WORDS = {"dirs": "建运行目录", "log": "写 runner.log", "process": "起运行器子进程"}


def spawn(run_dir: str | Path, request: Mapping) -> Spawned:
    """起一个独立运行器。request：{"op": "run", loop, repo, run_root, run_id, vars, max_parallel, cleanup}
    或 {"op": "resume", run_dir, answer, cleanup}。run_dir 是这次运行的目录（run 时由调用方按 Store 布局算好）。
    起不来（建目录、写 runner.log、Popen 任一步出错）时先删回这一次新建的东西（_undo_spawn），再抛 SpawnError。"""
    _reap()
    run_dir = Path(run_dir).resolve()
    root = Path(request["run_root"]).resolve() if request["op"] == "run" else None
    created = []
    claim = uuid.uuid4().hex
    log_path = run_dir / RUNNER_LOG
    log_new, written, stage = False, b"", "dirs"
    try:
        with claim_run_root(root, created=created) if root is not None else nullcontext():
            try:
                parents = run_dir.parents[:2] if root is not None else run_dir.parents
                for d in reversed([run_dir, *parents]):
                    if not d.exists():
                        created.append(d)
                run_dir.mkdir(parents=True, exist_ok=True)
                if root is not None:
                    # 运行目录在仓库里（默认 <repo>/.pulseloop）时先写 .gitignore，与 services.run 同一做法：
                    # 否则 runner.log 先于它出现，发布前的"目标工作树干净"检查会把 .pulseloop/ 当成未提交改动
                    ignore = root / ".gitignore"
                    if not ignore.exists():
                        ignore.write_text("*\n", encoding="utf-8")
                        created.append(ignore)
                stage = "log"
                log_new = not os.path.lexists(log_path)
                offset = log_path.stat().st_size if log_path.exists() else 0
                env = dict(os.environ)
                # 子进程用同一份 pulseloop：起它的进程可能是靠 sys.path 找到的包（测试、未安装的检出）
                package_root = str(Path(pulseloop.__file__).resolve().parents[1])
                env["PYTHONPATH"] = os.pathsep.join([package_root, *[p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]])
                env.pop("CLAUDECODE", None)
                head = (f"== {time.strftime('%Y-%m-%dT%H:%M:%S%z')} {request['op']} ==\n{CLAIM}{claim}\n").encode()
                with open(log_path, "ab") as log:
                    log.write(head)
                    log.flush()
                    written = head
                    stage = "process"
                    proc = subprocess.Popen([sys.executable, "-m", "pulseloop.services.detach"], stdin=subprocess.PIPE,
                                            stdout=log, stderr=log, cwd=str(run_dir), env=env, start_new_session=True,
                                            close_fds=True)
            except Exception as exc:
                left = _undo_spawn(created, log_path if log_new else None, written)   # 仍持运行根锁：别的 spawn/run 插不进来
                raise _spawn_error(stage, run_dir, log_path, exc, left) from exc
    except SpawnError:
        raise
    except Exception as exc:   # claim_run_root 自己建目录或认领失败（运行根是文件、无权限）：没拿到锁，只删空目录
        left = _undo_spawn(created, None, b"")
        raise _spawn_error("dirs", run_dir, log_path, exc, left) from exc
    try:
        proc.stdin.write(json.dumps(request, ensure_ascii=False).encode("utf-8"))
        proc.stdin.close()
    except BrokenPipeError:
        pass   # 子进程已经死了：结果行里没有，由 settle 按"起跑即退出"报
    _children.append(proc)
    return Spawned(run_dir, proc, offset, created, claim)


def _spawn_error(stage: str, run_dir: Path, log_path: Path, exc: BaseException, left: list[Path]) -> SpawnError:
    path = Path(sys.executable) if stage == "process" else log_path if stage == "log" else run_dir
    kept = f"；未能删回：{'、'.join(str(p) for p in left)}" if left else ""
    message = f"{STAGE_WORDS[stage]}失败（{path}）：{type(exc).__name__}: {exc}{kept}"
    return SpawnError(message, stage, path)


def _undo_spawn(created: list[Path], new_log: Path | None, written: bytes) -> list[Path]:
    """spawn 起不来时删回这一次调用新建的东西（R53：失败启动只清独占资源），判定与 discard_if_unused 同一思路：
    只动 created 里记下的（本次 mkdir 成功的目录、本次写下的 .gitignore）和本次新建的 runner.log；
    runner.log 内容必须正好是本次写的那几行（或空），目录必须已空，.gitignore 必须仍是本次写的 "*\n" 且是所在目录里唯一的东西，
    否则就地停下、保留（有别人的东西在里面）。原来就在的文件与目录一律不动：已存在的 runner.log 里本次追加的认领行也不截，
    它是共用的追加式日志，截断可能截掉别的运行器的行；没有对应结果行的认领行不会被后来的 discard_if_unused 误认。
    返回没能删回的新建路径（给报错带上）。"""
    left: list[Path] = []
    if new_log is not None:
        try:
            if new_log.is_file() and not new_log.is_symlink() and new_log.read_bytes() in (b"", written):
                new_log.unlink()
            elif os.path.lexists(new_log):
                left.append(new_log)
        except OSError:
            left.append(new_log)
    dirs = [p for p in created if p.name != ".gitignore"]
    ignores = [p for p in created if p.name == ".gitignore"]
    while dirs:   # 自下而上：先删最深的
        path = dirs[-1]
        ignore = path / ".gitignore"
        try:
            if ignore in ignores:   # 本次建的运行根连同本次写的 .gitignore：整个移出再删，不留"目录在、忽略规则没了"的窗口
                if list(path.iterdir()) != [ignore] or ignore.read_bytes() != b"*\n":
                    break
                _retire_ignored_root(path, ignore)
                ignores.remove(ignore)
            else:
                path.rmdir()
        except FileNotFoundError:
            pass   # 记进 created 但 mkdir 没走到它（中途失败）：本来就没有
        except OSError:
            break
        dirs.pop()
    for ignore in list(ignores):
        # 运行根原来就在、.gitignore 是本次写的：其下本次建的目录都删回了才删它（仍持运行根锁，期间没有别的运行写进来）
        if any(d == ignore.parent or ignore.parent in d.parents for d in dirs):
            continue
        try:
            if not ignore.is_symlink() and ignore.read_bytes() == b"*\n":
                ignore.unlink()
                ignores.remove(ignore)
        except OSError:
            pass
    return left + dirs[::-1] + ignores


def alive(run_dir: str | Path) -> bool:
    """有没有运行器正持有这个运行目录（任何进程起的都算）。"""
    _reap()
    path = Path(run_dir) / RUNNER_LOCK
    if not path.exists():
        return False
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)   # 关掉即释放
    return False


def _flock_seen(path: Path) -> bool | None:
    """不取锁地看 path 上有没有别的打开者持有 flock：macOS 的 F_GETLK 看得见 flock 锁（pid 报 -1）。
    探测方不加锁，所以不会让正要 Store.open 的前台运行撞上"运行目录被占用"。别的平台看不了返回 None。"""
    if sys.platform != "darwin":
        return None
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        # darwin 的 struct flock：off_t l_start, off_t l_len, pid_t l_pid, short l_type, short l_whence
        got = fcntl.fcntl(fd, fcntl.F_GETLK, struct.pack("qqihh", 0, 0, 0, fcntl.F_WRLCK, 0))
        return struct.unpack("qqihh", got)[3] != fcntl.F_UNLCK
    except OSError:
        return None
    finally:
        os.close(fd)


def dir_locked(run_dir: str | Path) -> bool:
    """D-13：有没有活进程持有这个运行目录——独立运行器的 runner.lock，或前台 run/resume（以及正在打开日志的运行器）
    持有的 Store 目录锁 .lock。没有进程句柄的等待方据此区分"有人在跑"与"没人持锁"。
    看不了 .lock 的平台只看 runner.lock（同原来的 alive）。"""
    return alive(run_dir) or bool(_flock_seen(Path(run_dir) / ".lock"))


def _tail(sp: Spawned) -> list[str]:
    try:
        with open(sp.run_dir / RUNNER_LOG, "rb") as f:
            f.seek(sp.log_offset)
            return f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def _locked_pid(line: str) -> int | None:
    try:
        return int(line[len(LOCKED):].strip())
    except ValueError:
        return None


def _outcomes(lines: list[str]) -> list[dict]:
    out = []
    for line in lines:
        if line.startswith(OUTCOME):
            try:
                data = json.loads(line[len(OUTCOME):])
            except ValueError:
                continue
            if isinstance(data, dict):
                out.append(data)
    return out


def outcome_of(sp: Spawned) -> dict | None:
    """这一次起的子进程写下的结果行；没有就是还没结束或崩了。

    runner.log 是同一运行目录所有运行器共用的：两个几乎同时起的运行器，各自的 log_offset 之后都可能有对方的行（审计 C4 复核）。
    结果行带写它的 pid，只认 pid 等于这次子进程的；不带 pid 的旧格式只在这段日志里没有任何带 pid 的行时才认（旧运行器写的日志）。"""
    lines = _tail(sp)
    found = _outcomes(lines)
    own = [d for d in found if d.get("pid") == sp.pid]
    if own:
        return own[-1]
    tagged = any("pid" in d for d in found) or any(line.startswith(LOCKED) for line in lines)
    legacy = [d for d in found if "pid" not in d]
    return legacy[-1] if legacy and not tagged else None


def exception_warning(out: Mapping | None, progress: Mapping | None, after: int | None,
                      run_dir: str | Path) -> str | None:
    """T2：仅本次运行器写过新事件且结果全是 EXCEPTION 时，按日志答复，内部错误降为提醒。
    after 是启动前 seq（resume 必须在 record_answer 之后取），不是展示进度用的 since。
    """
    errors = (out or {}).get("errors") or []
    if (not out or out.get("status") != "invalid" or not errors
            or any(e.get("code") != "EXCEPTION" for e in errors)
            or not progress or progress.get("status") == "invalid" or progress["seq"] <= (after or 0)):
        return None
    message = "；".join(e["message"] for e in errors)
    return f"运行器内部异常：{message}；完整 traceback 在 {Path(run_dir) / RUNNER_LOG}"


def log_tail(sp: Spawned, limit: int = 600) -> str:
    try:
        with open(sp.run_dir / RUNNER_LOG, "rb") as f:
            f.seek(sp.log_offset)
            return f.read().decode("utf-8", "replace")[-limit:].strip()
    except OSError:
        return ""


def last_line(sp: Spawned, limit: int = 300) -> str:
    """这次起跑之后 runner.log 的最后一个非空行（给人看的出错摘要，不是整段 traceback）。"""
    lines = [x.strip() for x in log_tail(sp, 20000).splitlines() if x.strip()]
    return lines[-1][-limit:] if lines else ""


def claimed_lock(sp: Spawned) -> bool:
    """这一次起的运行器有没有拿到 runner.lock：它拿到后往 runner.log 写一行 LOCKED <自己的 pid>。
    别的运行器（同时起的赢家）写的 LOCKED 行可能落在本次 offset 之后，pid 不等于这次子进程的一律不算。"""
    return any(line.startswith(LOCKED) and _locked_pid(line) == sp.pid for line in _tail(sp))


@dataclass(frozen=True)
class Claim:
    """D-14：握手的结果。state 是 claimed（这次的运行器拿到了 runner.lock）、locked（没拿到锁就退出，结果行是
    RUN_DIR_LOCKED：别的运行器占着）、exited（没拿到锁就退出、结果行不是 RUN_DIR_LOCKED 或没有结果行）、
    unclaimed（等到超时它还活着、也没认领：运行器还在启动，不当成功也不当失败）。outcome 是它已经写下的结果行。"""
    state: str
    outcome: dict | None = None


async def claimed(sp: Spawned, timeout: float = LOCK_RETRY + 5) -> Claim:
    """等这次起的运行器要么拿到 runner.lock、要么退出，要么等满 timeout。两个运行器几乎同时起：输的那个 3 秒后才写
    RUN_DIR_LOCKED，期间赢的那个已经在写事件，起输家的一方不能把那些事件当成自己的成果（审计 C4）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if claimed_lock(sp):
            return Claim("claimed", outcome_of(sp) if sp.exited() else None)
        if sp.exited():
            out = outcome_of(sp)
            codes = [e.get("code") for e in (out or {}).get("errors") or []]
            return Claim("locked" if codes[:1] == ["RUN_DIR_LOCKED"] else "exited", out)
        if loop.time() >= deadline:
            return Claim("unclaimed")
        await asyncio.sleep(POLL)


def _retire_ignored_root(path: Path, ignore: Path) -> None:
    # 先把含忽略规则的整个目录移出运行路径。父目录不可写或 rename 失败时，原路径完整保留。
    staging = Path(tempfile.mkdtemp(prefix=".pulseloop-discard-", dir=path.parent))
    retired = staging / "root"
    try:
        path.rename(retired)
        (retired / ignore.name).unlink()
        retired.rmdir()
    finally:
        try:
            staging.rmdir()
        except OSError:
            pass


def discard_if_unused(sp: Spawned) -> None:
    """起跑即失败时，回收本次创建且尚未被别的运行认领的资源。"""
    d = sp.run_dir
    if d not in sp.created or len(d.parents) < 3:
        return
    root = d.parents[2]
    try:
        with claim_run_root(root, create=False):
            if not d.is_dir() or alive(d) or (sp.proc is not None and not sp.exited()):
                return
            if sp.claim is not None and [line for line in _tail(sp) if line.startswith(CLAIM)] != [CLAIM + sp.claim]:
                return
            if any(p.name not in (RUNNER_LOG, RUNNER_LOCK) for p in d.iterdir()):
                return
            for name in (RUNNER_LOG, RUNNER_LOCK):
                (d / name).unlink(missing_ok=True)
            for path in reversed([p for p in sp.created if p.name != ".gitignore"]):
                ignore = path / ".gitignore"
                if ignore in sp.created and ignore.exists():
                    if list(path.iterdir()) != [ignore] or ignore.read_bytes() != b"*\n":
                        break
                    _retire_ignored_root(path, ignore)
                else:
                    path.rmdir()
    except OSError:
        pass



def has_events(run_dir: str | Path) -> bool:
    log = Path(run_dir) / "events.jsonl"
    return log.is_file() and log.stat().st_size > 0


def settled(p: Mapping) -> bool:
    """日志里的停点：定局，或有一个还没人回答的暂停（回答了但运行器还没接上的不算）。"""
    if p["status"] == "running":
        return False
    if p["status"] == "paused":
        return (p.get("pause") or {}).get("answer") is None
    return True


# 停点已落盘、旧运行器仍持锁时，起运行器的路径（run/resume）再等它放锁的上限
HANDOVER = 5.0


async def until_stop(run_dir: str | Path, since: int, wait: float, sp: Spawned | None = None, *,
                     after: int | None = None, first_event: float = 0.0, handover: float = HANDOVER) -> dict:
    """读日志等停点：返回 {"progress": progress(run_dir, since), "exited": 子进程是否已退出, "outcome": 子进程结果或 None,
    "view": 进度对应的 Outcome 状态字段（尚未建立视图或 invalid 时为 None）}。

    after：日志 seq 必须超过它才算这次的停点（刚写完回答、运行器还没接上时日志仍停在旧暂停上；对已有日志的目录再 run 时
    旧日志的停点也不算）。子进程退出就不再等；没有子进程句柄时（换了进程来等）按 dir_locked 判断还有没有人在跑：
    runner.lock 或 Store 的 .lock 被活进程持有（D-13：前台 run/resume 持的是 .lock）都算有人在跑。
    first_event>0：到点了还没有这次的新事件，再多等这么久（起跑的初始化，materialize 大仓库要几秒）。
    handover：停点已落盘而旧运行器仍持锁时再等它放锁的上限；起运行器的 run/resume 路径用默认值，
    只观察的 wait 传 0（F-08，裁定 10：wait=0 立即返回当前快照）。

    轮询用 progress.Follower：目录与 loop.json 只在第一次读到日志时校验，之后每轮只严格校验新追加的行、接着折状态，
    同一前缀的输出与 progress(run_dir, since) 一致。日志忙碌时继续轮询，仍为同步调用（R75）。"""
    from .progress import Follower
    run_dir = Path(run_dir)
    follow = Follower(run_dir)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    first_deadline = deadline + max(0.0, first_event)

    def runner_exited():
        return sp.exited() if sp is not None else not dir_locked(run_dir)

    while True:
        exited = runner_exited()
        p = follow.poll(since) if has_events(run_dir) else None
        if (p is not None and not follow.pending and p["status"] != "invalid"
                and settled(p) and (after is None or p["seq"] > after or exited)):
            break
        if exited:
            break
        fresh = (p is not None and (not follow.pending or p["seq"] > 0)
                 and (after is None or p["seq"] > after))
        remaining = (deadline if fresh else first_deadline) - loop.time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(POLL, remaining))
    if (not exited and p is not None and not follow.pending and p["status"] != "invalid"
            and settled(p) and (after is None or p["seq"] > after)):
        # 停点已落盘，旧运行器仍可能持锁。留出有界的收尾窗口，再交接给下一次 resume。
        deadline = loop.time() + handover
        while not runner_exited():
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(POLL, remaining))
    exited = runner_exited()
    p = follow.poll(since) if has_events(run_dir) else None
    return {"progress": p, "exited": exited, "outcome": outcome_of(sp) if sp is not None and exited else None,
            "view": follow.view() if p is not None and p["status"] != "invalid" else None}


# ---- 子进程 ----

def _lock(run_dir: Path) -> int | None:
    """拿 runner.lock 并一直持有到进程退出（fd 不关，进程死了内核自动放）。"""
    fd = os.open(run_dir / RUNNER_LOCK, os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + LOCK_RETRY
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.05)


async def _execute(request: Mapping) -> Outcome:
    from .resume import resume
    from .run import RunOptions, run
    if request["op"] == "run":
        opts = RunOptions(repo=request["repo"], run_root=request["run_root"], run_id=request["run_id"],
                          vars=request.get("vars") or {}, max_parallel=request.get("max_parallel") or 4,
                          cleanup=bool(request.get("cleanup")))
        return await run(request["loop"], opts)
    return await resume(request["run_dir"], request.get("answer"), options=RunOptions(cleanup=bool(request.get("cleanup"))))


def main() -> int:
    request = json.loads(sys.stdin.read())
    sys.stdin.close()
    run_dir = Path.cwd()
    if _lock(run_dir) is None:
        out = Outcome("invalid", run_dir, errors=[{"code": "RUN_DIR_LOCKED", "message": f"运行目录 {run_dir} 已有运行器在跑",
                                                   "at": "", "fix": f"wait {run_dir}"}])
    else:
        sys.stdout.write(LOCKED + str(os.getpid()) + "\n")
        sys.stdout.flush()
        from .resume import AnswerError
        try:
            out = asyncio.run(_execute(request))
        except AnswerError as e:   # 只有人工回答的校验失败算回答写错（与 CLI 同口径）
            out = Outcome("invalid", run_dir, errors=[{"code": "BAD_ANSWER", "message": str(e), "at": "", "fix": ""}])
        except Exception as e:
            # 未预期的内部异常：完整 traceback 照旧进 stderr（即 runner.log），再写一条 EXCEPTION 结果行，message 带异常类型名。
            # 起它的一方（CLI/MCP）有本次新事件时按日志回答并告警；一条事件没写就退出时 runner.log 会被
            # discard_if_unused 回收，类型名只能靠这一行带到用户面前。
            traceback.print_exc()
            sys.stderr.flush()
            # fix 留空：一条事件都没写时运行目录随后会被回收，指 inspect 反而指到不存在的目录
            out = Outcome("invalid", run_dir, errors=[{"code": "EXCEPTION", "message": f"{type(e).__name__}: {e}" if str(e) else type(e).__name__,
                                                       "at": "", "fix": ""}])
    data = asdict(out)
    data["pid"] = os.getpid()   # 共用的 runner.log 里分得清这行是谁写的（outcome_of 只认自己子进程的）
    data["run_dir"] = str(out.run_dir) if out.run_dir else None
    data.pop("data", None)   # 只读入口的大块数据不进结果行；起它的一方从日志自己算
    sys.stdout.write(OUTCOME + json.dumps(data, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

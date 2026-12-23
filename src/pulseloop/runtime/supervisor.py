"""异步进程监管；独立会话回收与主进程、管道 EOF 分别等待。"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import signal
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from dataclasses import dataclass
from time import monotonic


process_dir = ContextVar("pulseloop_process_dir", default=None)


@dataclass
class ProcResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    idle_timed_out: bool
    seconds: float
    killed: bool = False


BASELINE = (("PATH", os.defpath), ("LANG", "C.UTF-8"), ("TMPDIR", "/tmp"))
# 身份变量宿主有才传、无默认：claude 的钥匙串凭据按 HOME/USER 查找，codex 的 auth.json 在 ~/.codex 下；
# 自定义配置目录同理（CODEX_HOME/CLAUDE_CONFIG_DIR 不传就"未登录"）。这些是路径，redact 免脱敏。
IDENTITY = ("HOME", "USER", "LOGNAME", "CODEX_HOME", "CLAUDE_CONFIG_DIR")
# 代理宿主有才传：不传则需要代理的用户连不上 API。代理 URL 可能带口令，不进免脱敏名单。
PROXY = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy", "all_proxy")
BASELINE_NAMES = frozenset(name for name, _ in BASELINE) | frozenset(IDENTITY)
# run_process 等子进程时最长多久醒一次（秒）：重算总时限与空闲期限，并在后代拿着管道、proc.wait() 不完成时看主进程
# 退没退。正常退出不靠它（等 proc.wait() 即刻醒来），所以它只决定超时的触发精度与长跑时的醒来次数（每秒至多 50 次）。
WAIT_TICK = 0.02
# 整会话回收时 SIGTERM 之后最多等多久（秒）才改发 SIGKILL（X3，2026-11-18 proc-wait 提成常量）。生产值 5 秒；
# _reclaim_session 每次调用时现读，测试可临时调短。进程回收宽限不计入执行时限。
RECLAIM_GRACE = 5


def baseline_env(source=None):
    source = os.environ if source is None else source
    # 空值与未设同等对待（MCP 桌面宿主给 LANG=""，子进程会落到 POSIX locale）。
    env = {name: source.get(name) or os.environ.get(name) or default for name, default in BASELINE}
    for name in (*IDENTITY, *PROXY):
        value = source.get(name, os.environ.get(name))
        if value is not None:
            env[name] = value
    return env


def _dir_identity(directory):
    """按 kernel 布局 nodes/r<round>/<node>.<attempt> 提取身份；解析不出的字段省略。"""
    path = Path(directory)
    identity = {}
    node, dot, attempt = path.name.rpartition(".")
    if dot and node and attempt.isdigit():
        identity["node"], identity["attempt"] = node, int(attempt)
    parent = path.parent.name
    if len(parent) > 1 and parent.startswith("r") and parent[1:].isdigit():
        identity["round"] = int(parent[1:])
    return identity


async def _group_start_time(pgid):
    """pgid 首进程的实际启动时间（本地 1 秒分辨率，转回带时区）；进程不存在返回 None。

    lstart 输出随 locale 本地化，固定 LC_ALL=C；解析失败（非预期格式）抛 ValueError，由调用方降级。
    """
    proc = await asyncio.create_subprocess_exec(
        "ps", "-o", "lstart=", "-p", str(pgid),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={**baseline_env(), "LC_ALL": "C"})
    out, _ = await proc.communicate()
    text = out.decode("utf-8", errors="replace").strip()
    if proc.returncode or not text:
        return None
    return datetime.strptime(text, "%a %b %d %H:%M:%S %Y").astimezone()


async def _session_members(session):
    # getsid 比 ps 的 sess 列可移植（macOS 的 sess 不是 POSIX session id）。
    proc = await asyncio.create_subprocess_exec("ps", "-axo", "pid=,stat=",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=baseline_env())
    out, err = await proc.communicate()
    if proc.returncode:
        raise OSError(f"无法枚举进程会话：{err.decode(errors='replace').strip()}")
    members = []
    for line in out.decode().splitlines():
        pid, status = line.split()
        if "Z" in status:
            continue
        try:
            if os.getsid(int(pid)) == session:
                members.append(int(pid))
        except ProcessLookupError:
            pass
    return members


async def _reclaim_session(session):
    members = await _session_members(session)
    alive = bool(members)
    until = monotonic() + RECLAIM_GRACE
    while members:
        sig = signal.SIGTERM if monotonic() < until else signal.SIGKILL
        for pid in members:
            try:
                if os.getsid(pid) == session:
                    os.kill(pid, sig)
            except ProcessLookupError:
                pass
        await asyncio.sleep(0.05)
        members = await _session_members(session)
        if sig == signal.SIGKILL:
            return {"alive": alive, "killed": not members}
    return {"alive": alive, "killed": alive}


async def reclaim(node_dir):
    """核对独立会话与首进程启动时间后回收所有会话成员；首进程可已退出。

    旧记录的 session 按既有 setsid 语义取 pgid；首进程实际启动更晚说明 PID 重用，拒绝发送信号。
    """
    path = Path(node_dir) / "process.json"
    if not path.exists():
        return {"alive": False, "killed": False}
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"process.json 损坏：{exc}") from exc
    if not isinstance(record, dict):
        raise ValueError("process.json 必须是 JSON 对象")
    for field in ("pid", "pgid", "started_at"):
        if field not in record:
            raise ValueError(f"process.json 缺少字段 {field}")
    pid, pgid = record["pid"], record["pgid"]
    if type(pid) is not int or type(pgid) is not int or pid != pgid or pgid <= 1 or pgid == os.getpgrp():
        raise ValueError("process.json 不是独立 supervisor 进程组")
    started_raw = record["started_at"]
    if not isinstance(started_raw, str):
        raise ValueError("process.json 的 started_at 必须是带时区的 ISO 时间字符串")
    try:
        started = datetime.fromisoformat(started_raw)
    except ValueError as exc:
        raise ValueError(f"process.json 的 started_at 非法：{exc}") from exc
    if started.tzinfo is None:
        raise ValueError("process.json 的 started_at 缺少时区信息")
    # 历史 supervisor 也一直 start_new_session=True，缺字段时 session 同样等于初始 pgid。
    session = record.get("session", pgid)
    if type(session) is not int or session != pid or session == os.getsid(0):
        raise ValueError("process.json 不是独立 supervisor 会话")
    try:
        actual = await _group_start_time(pgid)
    except ValueError:
        # lstart 无法解析（非预期格式）：放弃启动时间核对，降级为按 pid 存在性判断，交给会话回收。
        actual = None
    if actual is not None and actual > started:
        return {"alive": False, "killed": False}
    # 组首退出后 session id 仍由后代持有，不能把首进程消失当成整个会话消失。
    return await _reclaim_session(session)


def _signal_process_group(proc, sig, signal_child):
    try:
        os.killpg(proc.pid, sig)  # start_new_session：pid 即初始进程组
    except OSError:
        try:
            signal_child()
        except ProcessLookupError:
            pass


async def _reclaim_process_group(proc):
    """无法枚举会话时，只对本次调用持有的子进程组兜底。"""
    _signal_process_group(proc, signal.SIGTERM, proc.terminate)
    until = monotonic() + RECLAIM_GRACE
    while (remaining := until - monotonic()) > 0:
        try:
            os.killpg(proc.pid, 0)
        except OSError:
            if proc.returncode is not None:
                break
        await asyncio.sleep(min(0.05, remaining))
    else:
        _signal_process_group(proc, signal.SIGKILL, proc.kill)


async def _terminate(proc):
    try:
        result = await _reclaim_session(proc.pid)
        if result["alive"] and not result["killed"]:
            raise OSError(f"会话 {proc.pid} 仍有未回收的后代")
        # proc.wait() 还会等管道关闭；这里只等主进程被回收。
        async with asyncio.timeout(2):
            while proc.returncode is None:
                await asyncio.sleep(0.01)
    except Exception:
        await _reclaim_process_group(proc)
        raise


def _close_reader(reader):
    # 锁定 CPython 3.12/3.13 的 StreamReader._transport；这两版没有公开 close。
    # 升级 Python 必须重新核验，缺失时明确失败，不静默遗留管道。
    transport = getattr(reader, "_transport", None)
    if transport is None:
        raise RuntimeError("Python 3.12/3.13 StreamReader._transport 缺失，无法关闭子进程读端")
    transport.close()


def _drain(store):
    """片段边界都落在换行处或整行上，逐段解码并边解码边释放，峰值约两倍输出。"""
    store.reverse()
    texts = []
    while store:
        texts.append(store.pop().decode("utf-8", errors="replace"))
    return "".join(texts)


async def run_process(argv, cwd=None, stdin_json=None, env=None, timeout=120,
                      idle_timeout=None, on_line=None, *, node_dir=None,
                      node=None, attempt=None, round=None, stdin_text=None, stdout_errors="replace",
                      reap_on_exit=True) -> ProcResult:
    """reap_on_exit=False 是给 workspace 自己发起的 git 用的轻路径（P4，2026-11-12）：主进程正常退出（非负退出码、
    没超时、没取消、回调没失败）时先等管道 EOF，到了就不做会话枚举（省一次 ps -ax）；2 秒内等不到 EOF 说明有后代
    持管道，退回整会话回收。超时、idle、取消、回调失败、被信号终止照旧回收整个会话。节点子进程一律用默认 True。"""
    if stdin_json is not None and stdin_text is not None:
        raise ValueError("stdin_json 与 stdin_text 只能给一个")
    if timeout is not None and timeout <= 0:
        raise ValueError("timeout 必须大于零")
    if idle_timeout is not None and idle_timeout <= 0:
        raise ValueError("idle_timeout 必须大于零")
    started = last_activity = monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env={**baseline_env(), **(env or {})},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True)
    chunks = {"stdout": [], "stderr": []}

    async def read(stream, name):
        # 线性收集：未完成行的片段留在 store[start:]，只查新 chunk 的换行；行完成时把片段换成整行，
        # 不另存副本（单行 40MB 峰值约两倍，不再每块复制整行）。
        nonlocal last_activity
        store, start = chunks[name], 0
        while chunk := await stream.read(65536):
            if chunk.strip():  # idle 按有效输出重置：空行/空白刷屏不算活跃
                last_activity = monotonic()
            if b"\n" not in chunk:
                store.append(chunk)
                continue
            last = chunk.rindex(b"\n") + 1
            done, tail = chunk[:last], chunk[last:]
            lines = done.split(b"\n")[:-1]
            if start < len(store):
                cut = done.index(b"\n")
                lines[0] = b"".join([*store[start:], done[:cut]])
                store[start:] = [lines[0], done[cut:]]
            else:
                store.append(done)
            if tail:
                store.append(tail)
            start = len(store) - (1 if tail else 0)
            for line in lines:
                await emit(name, line)
            lines = None
        if start < len(store):
            line = b"".join(store[start:])
            store[start:] = [line]
            await emit(name, line)

    async def emit(name, line):
        # 仅 JSON 程序通道选择 strict；通用转录与 stderr 保留 replace。
        text = line.decode("utf-8", errors=stdout_errors if name == "stdout" else "replace")
        if on_line:
            result = on_line(name, text)
            if inspect.isawaitable(result):
                await result

    async def feed():
        try:
            if stdin_json is not None:
                proc.stdin.write(json.dumps(stdin_json, ensure_ascii=False, allow_nan=False).encode() + b"\n")
                await proc.stdin.drain()
            elif stdin_text is not None:
                proc.stdin.write(stdin_text.encode("utf-8"))
                await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.stdin.close()

    tasks = [asyncio.create_task(read(proc.stdout, "stdout")),
             asyncio.create_task(read(proc.stderr, "stderr")), asyncio.create_task(feed())]
    joined = asyncio.gather(*tasks)
    timed_out = idle_timed_out = killed = exited = False
    exit_wait = None

    async def _wait_joined(limit: float) -> bool:
        """等待 joined 在 limit 秒内结束；joined 自身异常（含回调抛出的 TimeoutError）原样传播。"""
        done, _ = await asyncio.wait((joined,), timeout=limit)
        if not done:
            return False
        joined.result()
        return True

    async def cleanup(light):
        nonlocal killed
        try:
            if light:
                try:
                    if await _wait_joined(2):
                        return
                except BaseException:
                    await _terminate(proc)
                    raise
            # 正常退出也回收后台进程；宽限期继续读取，不计执行超时。
            await _terminate(proc)
            if not await _wait_joined(2):
                killed = True  # setsid 后代仍持有管道，读端必须有界关闭。
        finally:
            joined.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(joined, *tasks, return_exceptions=True)
            # StreamReader 没有公开 close；关闭底层读端才能释放 subprocess transport。
            _close_reader(proc.stdout)
            _close_reader(proc.stderr)
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except TimeoutError as exc:
                raise OSError(f"无法确认直接子进程 {proc.pid} 已退出") from exc

    try:
        try:
            directory = node_dir if node_dir is not None else process_dir.get()
            if directory is not None:
                root = Path(directory)
                root.mkdir(parents=True, exist_ok=True)
                metadata = {"pid": proc.pid, "pgid": proc.pid, "session": proc.pid,
                            "started_at": datetime.now(timezone.utc).isoformat()}
                metadata.update(_dir_identity(root))
                for key, value in (("node", node), ("attempt", attempt), ("round", round)):
                    if value is not None:
                        metadata[key] = value
                temporary = root / "process.json.tmp"
                temporary.write_text(json.dumps(metadata), encoding="utf-8")
                temporary.replace(root / "process.json")
            while proc.returncode is None:
                if joined.done():
                    joined.result()  # 回调失败立即进入回收；EOF 本身不代表进程退出。
                now = monotonic()
                if timeout is not None and now - started >= timeout:
                    timed_out = True
                    break
                if idle_timeout is not None and now - last_activity >= idle_timeout:
                    idle_timed_out = True
                    break
                # X1（2026-11-18 proc-wait）：proc.wait() 在主进程退出且管道全断时完成（常见情形，即刻醒来）；
                # 后代还拿着管道时它不完成，靠 WAIT_TICK 醒来看 returncode，不被管道拖住。joined 带异常结束也即刻醒来；
                # 正常结束（EOF）之后不再等它，否则每轮立即返回成忙等。期限、空闲与退出码每拍重算，同修前。
                if exit_wait is None:
                    exit_wait = asyncio.ensure_future(proc.wait())
                await asyncio.wait((exit_wait,) if joined.done() else (exit_wait, joined),
                                   timeout=WAIT_TICK, return_when=asyncio.FIRST_COMPLETED)
            exited = not (timed_out or idle_timed_out) and proc.returncode is not None and proc.returncode >= 0
        finally:
            if exit_wait is not None:
                exit_wait.cancel()
            # 回收必须跑完：每次取消都只打断这里的等待，不穿透到回收任务；回收完再把取消抛出去（R4）。
            cleanup_task = asyncio.create_task(cleanup(exited and not reap_on_exit))
            cancelled = False
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    if cleanup_task.done() and cleanup_task.cancelled():
                        raise
                    cancelled = True
            cleanup_task.result()
            if cancelled:
                raise asyncio.CancelledError
    except BaseException as exc:
        # 回调/适配器异常也带走已收集的原始输出，节点照样落产物（BK4）；取消同样带走（R5：回收宽限里读到的也在内），
        # 节点的取消分支据此落盘后再把取消抛出去。
        exc.stdout, exc.stderr = _drain(chunks["stdout"]), _drain(chunks["stderr"])
        raise
    return ProcResult(proc.returncode, _drain(chunks["stdout"]), _drain(chunks["stderr"]),
                      timed_out, idle_timed_out, monotonic() - started, killed)

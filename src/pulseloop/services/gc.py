"""人工 GC。默认只读；日志/定义/来源永久保留，绝不由运行引擎调用。"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import stat
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from shlex import join

from pulseloop.kernel.store import Store, StoreError
from pulseloop.runtime import workspace
from pulseloop.runtime.backends import base as backend_paths
from pulseloop.runtime.support import RuntimeFailure
from .common import Outcome, parse_ts
from .rounds import BRANCH_OCCUPIED, drift_kept

LOCK_UNCERTAIN = "无法确认锁状态，保留："
DRIFT_KEEP = "因磁盘漂移保留的工作树，内含未取走的外来改动（取走并使工作树干净后再运行 gc 清理）"

PROTECTED = {"events.jsonl", "loop.json", "origin.json"}
CREDENTIALS = {"auth.json", "credentials.json", "credentials", "oauth.json", "config.toml", "config.json",
               "token", "token.json", "tokens.json", ".env"}


@contextmanager
def _locks(path: Path):
    """不创建锁文件；持有已有两种锁到清理结束，避免前台/派生运行器并发。"""
    with ExitStack() as stack:
        reason = None
        for name in ("runner.lock", ".lock"):
            try:
                fd = os.open(path / name, os.O_RDONLY | os.O_NOFOLLOW)
            except FileNotFoundError:
                continue
            except OSError as e:
                reason = f"{LOCK_UNCERTAIN}{name}：{e}"
                break
            stack.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                reason = f"{name} 持有中，运行器/运行仍活着"
                break
            except OSError as e:
                reason = f"{LOCK_UNCERTAIN}{name}：{e}"
                break
        yield reason


def _mode(path, on_error=None):
    """读路径自身的类型；父目录不可搜索时按该路径报告。"""
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return 0
    except OSError as exc:
        if on_error is None:
            raise
        on_error(path, exc)
        return 0


def _children(path, on_error=None):
    try:
        mode = _mode(path)
        if stat.S_ISLNK(mode):
            raise ValueError(f"不跟随符号链接：{path}")
        return sorted(path.iterdir()) if mode else []
    except (OSError, ValueError) as exc:
        if on_error is None:
            raise
        on_error(path, exc)
        return []


def _tree(path):
    """含目录自身的 lstat 清单，不跟随链接；mtime 看全部后代，size 按文件字节。"""
    info = path.lstat()
    out = [(path, info)]
    if stat.S_ISDIR(info.st_mode):
        for child in _children(path):
            out.extend(_tree(child))
    return out


def _size(path):
    return sum(s.st_size for _, s in _tree(path) if not stat.S_ISDIR(s.st_mode)) if _mode(path) else 0


def _guard(path, *, session=False):
    for p, info in _tree(path):
        if stat.S_ISLNK(info.st_mode):
            return "含符号链接，保留并需手动处理"
        if p.name in PROTECTED or (session and (p.name.lower() in CREDENTIALS
                or any(word in p.name.lower() for word in ("credential", "oauth", "token"))
                or p.suffix.lower() in {".pem", ".key"})):
            return f"含永久保护文件 {p.name}，保留"
    return None



def _strings(value, keys):
    if isinstance(value, dict):
        for key, child in value.items():
            if key in keys and isinstance(child, str):
                yield child
            yield from _strings(child, keys)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child, keys)


def _canonical_root(path: Path) -> Path:
    """规范化扫描根路径，避免符号链接别名导致同一运行目录被重复扫描、重复持锁或误耗 keep 名额。"""
    expanded = path.expanduser()
    try:
        return expanded.resolve()
    except OSError:
        return expanded.absolute()


def _owner(cwd):
    p = Path(cwd)
    # Store root/runs/<loop>/<run>/workspace；不接受任意目录作为清理归属。
    if p.is_absolute() and p.name == "workspace" and p.parent.parent.parent.name == "runs" and ".." not in p.parts:
        return p.parent
    return None


@dataclass
class Run:
    path: Path
    reason: str | None = None
    start: float = 0
    end: float | None = None
    loop: dict = field(default_factory=dict)
    origin: dict = field(default_factory=dict)
    events: list = field(default_factory=list)
    sessions: set = field(default_factory=set)
    drift: bool = False
    occupied_branch: str | None = None


def _read_run(path):
    r = Run(path)
    try:
        if path.is_symlink() or any((path / n).is_symlink() for n in PROTECTED):
            raise ValueError("运行目录/元数据是符号链接")
        if not (path / "events.jsonl").exists():   # v1 遗留目录等：不是 v2 运行目录，不是"状态无法确认"
            r.reason = "不是 v2 运行目录（缺 events.jsonl），保留"
            return r
        store = Store(path)
        r.events, state = store._replay()
        r.sessions = set(_strings(r.events, {"session_id"}))
        if not r.events or store.torn_tail:
            raise ValueError("日志为空或尾行不完整")
        r.loop = store.loop()
        origin = json.loads((path / "origin.json").read_text())
        if not isinstance(origin, dict) or not isinstance(origin.get("repo"), str) or not origin["repo"]:
            raise ValueError("origin.json 缺 repo")
        r.origin = origin
        r.start = parse_ts(r.events[0]["ts"]).timestamp()
        if state.status == "finished":
            r.end = parse_ts(next(e["ts"] for e in reversed(r.events) if e["type"] == "run_finished")).timestamp()
            r.drift = drift_kept(r.loop, state)
            reason = state.run.get("reason") or ""
            if reason.startswith(BRANCH_OCCUPIED):
                r.occupied_branch = reason.removeprefix(BRANCH_OCCUPIED)
        else:
            r.reason = "日志仍为暂停状态，保留" if state.pause is not None else "日志未结束（运行中或可恢复中断），保留"
    except (OSError, ValueError, StoreError, KeyError, TypeError, StopIteration) as e:
        r.reason = f"运行状态无法确认，保留：{e}"
    return r


def _log_refs(r: Run) -> set[str]:
    """这次运行在日志里留下的 pl/ 完整引用名（与 Runner.git_branch 同一规则）：loop 名取定义，run_id 与支线取事件。
    日志读不全（r.events 为空）就推不出任何名字。"""
    name = r.loop.get("name") if isinstance(r.loop, dict) else None
    if not r.events or not isinstance(name, str):
        return set()
    run_id = r.events[0].get("run_id")
    base = f"pl/{name}/{run_id}"
    refs = {base if e.get("branch") == "main" else f"{base}-{e['branch']}" for e in r.events if isinstance(e.get("branch"), str)}
    refs.discard(r.occupied_branch)
    return refs


@dataclass
class Session:
    path: Path
    sid: str
    owner: Path | None
    problem: str | None = None


def _session(path):
    owners = set()
    problem = _guard(path, session=True)
    if not problem:
        # 只读会话记录，不读隔离 HOME 的 config/auth。wire 与 export 内 cwd 都可定位原运行。
        for p, _ in _tree(path):
            if p.name not in {"wire.jsonl", "export.json", "session.json", "metadata.json", "state.json"} or not p.is_file():
                continue
            try:
                records = ([json.loads(line) for line in p.read_text().splitlines() if line.strip()]
                           if p.suffix == ".jsonl" else [json.loads(p.read_text())])
                for value in records:
                    for cwd in _strings(value, {"cwd", "work_dir", "workDir", "directory"}):
                        owner = _owner(cwd)
                        if owner is not None:
                            owners.add(owner)
            except (OSError, ValueError):
                problem = "会话元数据读不了或损坏，需手动处理"
    return Session(path, path.name, next(iter(owners)) if len(owners) == 1 else None, problem)


def _commandcode_session(path):
    """commandcode 一份会话是 projects/<目录名>/<id>.jsonl 单个文件，首行带 cwd（适配器续接时也只认这一行）。
    只读首行；隔离 HOME 的 auth.json/config.json 在 .commandcode/ 顶层，不在扫描范围内。"""
    problem = _guard(path, session=True)
    owner = None
    if not problem:
        try:
            with path.open(encoding="utf-8") as stream:
                head = json.loads(stream.readline())
            owner = _owner(head["cwd"]) if isinstance(head, dict) and isinstance(head.get("cwd"), str) else None
        except (OSError, ValueError):
            problem = "会话元数据读不了或损坏，需手动处理"
    return Session(path, path.stem, owner, problem)


def _scan_session(path, *, commandcode=False):
    try:
        return _commandcode_session(path) if commandcode else _session(path)
    except (OSError, ValueError) as exc:
        return Session(path, path.stem if commandcode else path.name, None, f"无法扫描 {path}，保留：{exc}")


def _commandcode_sessions(home, on_error=None):
    """会话库在 <commandcode 的隔离家目录>/.commandcode/projects/。"""
    base = Path(backend_paths.backend_home("commandcode", {"HOME": str(home)}, os.environ, os.getcwd()))
    result = []
    for project in _children(base / ".commandcode" / "projects", on_error):
        mode = _mode(project, on_error)
        if stat.S_ISLNK(mode):
            result.append(Session(project, project.name, None, "含符号链接，保留并需手动处理"))
        elif stat.S_ISDIR(mode):
            for path in _children(project, on_error):
                if path.suffix == ".jsonl" and stat.S_IFMT(_mode(path, on_error)) in (stat.S_IFREG, stat.S_IFLNK):
                    result.append(_scan_session(path, commandcode=True))
    return result


def _sessions(home, on_error=None):
    result, databases = _commandcode_sessions(home, on_error), []
    for backend in ("kimi", "opencode"):
        base = Path(backend_paths.backend_home(backend, {"HOME": str(home)}, os.environ, os.getcwd()))
        # 明确的会话容器：只选择会话目录，不递归把整个隔离 HOME 当垃圾。
        containers = [base / "sessions"]
        if backend == "kimi":
            containers += [p for p in _children(base / ".kimi-code" / "sessions", on_error) if stat.S_ISDIR(_mode(p, on_error))]
        else:
            data = base / ".local" / "share" / "opencode"
            containers += [data / "sessions"]
            storage = data / "storage" / "session"
            containers += [p for p in _children(storage, on_error) if stat.S_ISDIR(_mode(p, on_error))]
            databases += [p for p in _children(data, on_error) if p.name.endswith((".db", ".sqlite"))]
        for container in containers:
            for path in _children(container, on_error):
                if stat.S_IFMT(_mode(path, on_error)) in (stat.S_IFDIR, stat.S_IFLNK):
                    result.append(_scan_session(path))
    return result, databases


def _worktrees(raw):
    result = []
    for block in raw.split("\0\0"):
        fields = dict(part.partition(" ")[::2] for part in block.split("\0") if part)
        if "worktree" in fields:
            result.append(fields)
    return result


async def _drift_worktree_state(path: Path) -> tuple[str | None, list[str]]:
    try:
        status = await workspace.git(path, "status", "--porcelain", "-z", "--untracked-files=all",
                                     "--ignore-submodules=none", env={**workspace.git_env(), "GIT_OPTIONAL_LOCKS": "0"})
        caches = []
        for entry in filter(None, status.split("\0")):
            name = entry[3:]
            if not (entry.startswith("?? ") and workspace._cache_path(name)
                    and stat.S_ISREG((path / name).lstat().st_mode)):
                return DRIFT_KEEP, []
            caches.append(name)
        if await workspace.tree_hash(path) != await workspace.git(path, "rev-parse", "HEAD^{tree}"):
            return DRIFT_KEEP, []
    except (OSError, RuntimeFailure) as e:
        return f"因磁盘漂移保留的工作树，无法确认是否干净，保留：{e}", []
    return None, caches


async def _clean_drift_caches(path: Path, caches: list[str]) -> None:
    # git clean 会重新核对 index，仅处理明确列出的未跟踪文件。
    # 每个同名目录单独排除，以防扫描后某个缓存文件已被换成含草稿的目录。
    async def clean(excludes: list[str], files: list[str]) -> None:
        await workspace.git(path, "clean", "-q", "-f", *excludes, "--", *files)

    # 参数按编码后的字节计量，为环境、固定参数和 argv 指针留余量。
    budget = 48 * 1024
    used = 0
    excludes, files = [], []
    for name in caches:
        escaped = "".join("\\" + c if c in "\\*?[]" else c for c in name)
        exclude, literal = f"--exclude=/{escaped}/", f":(literal){name}"
        cost = len(os.fsencode(exclude)) + len(os.fsencode(literal)) + 18
        if files and used + cost > budget:
            await clean(excludes, files)
            excludes, files, used = [], [], 0
        excludes.append(exclude)
        files.append(literal)
        used += cost
    if files:
        await clean(excludes, files)


def repo_problem(repo: Path) -> Outcome | None:
    """--repo 的三种坏路径分别点明（与 run 的 --repo 检查同口径），fix 给改法；都不是就交给 git 命令判。"""
    if repo.is_file():
        return Outcome("invalid", errors=[{"code": "BAD_REPO", "message": f"--repo {repo} 是文件不是目录", "at": "",
                                           "fix": f"gc --repo {join([str(repo.parent)])}", "hint": "--repo 要给 git 仓库所在的目录"}])
    if not repo.exists():
        return Outcome("invalid", errors=[{"code": "BAD_REPO", "message": f"--repo 目录 {repo} 不存在", "at": "", "fix": "",
                                           "hint": "核对路径；--repo 要给一个存在的 git 仓库目录"}])
    if not (repo / ".git").exists() and not any((p / ".git").exists() for p in repo.parents):
        return Outcome("invalid", errors=[{"code": "BAD_REPO", "message": f"--repo {repo} 不是 git 仓库（它和上级目录里都没有 .git）",
                                           "at": "", "fix": "", "hint": "--repo 要给 git 仓库的工作树目录（或它里面的子目录）"}])
    return None


async def gc(repo: str | Path, *, run_root: str | Path | None = None, days: int = 30, keep: int = 5,
             apply: bool = False, clock=None) -> Outcome:
    """返回 data={apply, items:[path/kind/reason/size/action]}；delete 是计划，deleted 是已执行。

    只扫描指定根、Git 工作树关联根、会话 cwd 指向根。无法完整读引用时不删除会话。
    """
    if any(type(v) is not int or v < 0 for v in (days, keep)):
        return Outcome("invalid", errors=[{"code": "BAD_ARGS", "message": "days/keep 必须是非负整数", "at": "", "fix": ""}])
    repo = Path(repo).expanduser().resolve()
    problem = repo_problem(repo)
    if problem is not None:
        return problem
    items, errors = [], []
    try:
        repo = Path(await workspace.git(repo, "rev-parse", "--show-toplevel"))
        trees = _worktrees(await workspace.git(repo, "worktree", "list", "--porcelain", "-z"))
        heads = dict(line.split(" ", 1) for line in (await workspace.git(
            repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")).splitlines())
    except (OSError, RuntimeFailure) as e:
        return Outcome("invalid", errors=[{"code": "BAD_REPO", "message": f"仓库 {repo} 不可用（git 命令失败）：{e}", "at": "",
                                           "fix": "", "hint": "--repo 指向一个 git 仓库的工作树"}])
    now = parse_ts(clock()).timestamp() if clock else datetime.now(timezone.utc).timestamp()
    cutoff = now - days * 86400

    def add(path, kind, reason, action="keep", size=None):
        if size is None:
            try:
                size = _size(path)
            except (OSError, ValueError) as exc:
                reason, action, size = f"无法计量 {path}，保留：{exc}", "keep", 0
        item = dict(path=str(path), kind=kind, reason=reason, size=size, action=action)
        items.append(item)
        return item

    def failed(item, exc):
        item.update(action="error", reason=f"清理失败，未确认删除：{exc}")
        errors.append({"code": "GC_FAILED", "message": item["reason"], "at": item["path"], "fix": ""})

    def remove(item, path):
        if apply and item["action"] == "delete":
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                item["action"] = "deleted"
            except OSError as e:
                failed(item, e)

    scan_incomplete = False

    def scan_failed(path, exc):
        nonlocal scan_incomplete
        scan_incomplete = True
        add(path, "scan", f"无法扫描 {path}，保留：{exc}", size=0)

    def children(path):
        return _children(path, scan_failed)

    def guard(path):
        try:
            return _guard(path)
        except (OSError, ValueError) as exc:
            return f"无法扫描 {path}，保留：{exc}"

    sessions, databases = _sessions(Path.home(), scan_failed)
    default_root = _canonical_root(repo / ".pulseloop")
    explicit_root = _canonical_root(Path(run_root)) if run_root is not None else default_root
    roots = {default_root, explicit_root}
    for t in trees:
        p = Path(t["worktree"])
        owner = _owner(str(p))
        roots.add(_canonical_root(owner.parent.parent.parent if owner else p / ".pulseloop"))
    roots.update(_canonical_root(s.owner.parent.parent.parent) for s in sessions if s.owner is not None)
    paths: list[Path] = []
    seen_inodes: dict[tuple[int, int], Path] = {}
    for root in sorted(roots):
        for loop_dir in children(root / "runs"):
            if stat.S_ISDIR(_mode(loop_dir, scan_failed)):
                for path in children(loop_dir):
                    try:
                        info = path.lstat()
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        scan_failed(path, exc)
                        continue
                    if stat.S_IFMT(info.st_mode) not in (stat.S_IFDIR, stat.S_IFLNK):
                        continue
                    inode = (info.st_dev, info.st_ino)
                    if inode in seen_inodes:
                        continue
                    seen_inodes[inode] = path
                    paths.append(path)
    with ExitStack() as stack:
        # 持锁整个扫描/执行窗口；不建文件，所以 dry-run 不产生运行痕迹。
        busy = {p: stack.enter_context(_locks(p)) for p in sorted(paths)}
        runs = {p: _read_run(p) for p in sorted(paths)}

        def resolve_owner(owner: Path | None) -> Path | None:
            if owner is None or owner in runs:
                return owner
            for cand in (owner, _canonical_root(owner)):
                if cand in runs:
                    return cand
                try:
                    st = cand.lstat()
                    hit = seen_inodes.get((st.st_dev, st.st_ino))
                    if hit is not None:
                        return hit
                except OSError:
                    continue
            return owner

        refs = set().union(*(r.sessions for r in runs.values())) if runs else set()
        retained, groups, own_runs = set(), {}, {}
        for r in runs.values():
            origin_repo = r.origin.get("repo")
            try:
                owner_repo = Path(origin_repo).resolve() if origin_repo else r.path.parent
            except (OSError, ValueError, RuntimeError) as exc:
                r.reason = f"无法确认 {r.path} 的仓库归属，保留：{exc}"
                scan_failed(r.path, exc)
                continue
            if origin_repo and owner_repo == repo:
                own_runs[r.path] = r
            groups.setdefault((owner_repo, r.path.parent.name), []).append(r)
        for group in groups.values():
            retained.update(r.path for r in sorted(group, key=lambda r: (r.start, r.path.name), reverse=True)[:keep])
        # 不完整日志不能证明无引用；活运行的已有引用正常纳入 refs，其自身会话仍由 busy 保护。
        unsafe_sessions = (scan_incomplete or any(r.reason and "无法确认" in r.reason for r in runs.values())
                           or any(why and why.startswith(LOCK_UNCERTAIN) for why in busy.values()))
        cleanup_roots = {default_root, explicit_root}
        for p, r in runs.items():
            if p.parent.parent.parent not in cleanup_roots:
                continue  # 其他根仅用于会话引用检查
            reason = busy[p] or r.reason
            if p not in own_runs:
                reason = reason or "origin.repo 不属于目标仓库，保留"
            nodes = p / "nodes"
            reason = reason or (f"同 loop 最近 {keep} 次运行，保留全部产物" if p in retained else None)
            reason = reason or (f"结束未超过 {days} 天，保留" if r.end is None or r.end >= cutoff else None)
            mode = _mode(nodes, scan_failed)
            if reason and not mode:
                add(p, "run", reason)
            if mode:
                if stat.S_ISLNK(mode):
                    reason = "nodes 是符号链接，保留并需手动处理"
                if reason:
                    add(nodes, "artifacts", reason)
                else:
                    # 仅删 nodes 下产物；保护文件即使被放进 nodes 也保留。
                    def artifacts(path):
                        protection = guard(path)
                        if protection and not protection.startswith("无法扫描") and stat.S_ISDIR(_mode(path, scan_failed)):
                            for child in children(path):
                                artifacts(child)
                        else:
                            item = add(path, "artifacts", protection or f"结束超过 {days} 天且不在最近 {keep} 次", "keep" if protection else "delete")
                            remove(item, path)
                    for child in children(nodes):
                        artifacts(child)
        tree_items = {}
        trees_by_ref = defaultdict(list)
        for t in trees:
            if "branch" in t:
                trees_by_ref[t["branch"]].append(t)
            path = Path(t["worktree"])
            owner = resolve_owner(_owner(str(path)))
            if owner is None:
                continue
            r = runs.get(owner)
            reason = busy.get(owner) or (r.reason if r else "运行目录/日志缺失，状态无法确认")
            if r and owner not in own_runs:
                reason = reason or "origin.repo 不属于目标仓库，保留"
            reason = reason or ("Git worktree 已锁定，需手动处理" if "locked" in t else None)
            drift = r is not None and r.drift
            if reason is None:
                try:
                    mode = _mode(path)
                    if drift and stat.S_ISDIR(mode):
                        reason, _ = await _drift_worktree_state(path)
                    if reason is None and mode:
                        reason = guard(path)
                except OSError as exc:
                    reason = f"无法读取 {path}，保留：{exc}"
            item = tree_items[t["worktree"]] = add(
                path, "worktree", reason or "运行已结束且无活运行器", "keep" if reason else "delete")
            if apply and item["action"] == "delete":
                try:
                    if drift:
                        reason, caches = await _drift_worktree_state(path)
                        if reason:
                            item.update(action="keep", reason=reason)
                            continue
                        if caches:
                            await _clean_drift_caches(path, caches)
                    # 移除漂移树时仍由 Git 检查是否干净，保护扫描与清除缓存后才出现的草稿。
                    flags = () if drift else ("--force",)
                    await workspace.git(repo, "-c", "core.hooksPath=" + os.devnull, "worktree", "remove", *flags, str(path))
                    item["action"] = "deleted"
                except (RuntimeFailure, OSError) as e:
                    protected, _ = await _drift_worktree_state(path) if drift else (None, [])
                    if protected:
                        item.update(action="keep", reason=protected)
                    else:
                        failed(item, e)
        # D-06（裁定 17）：只有能从某次运行的日志推出完整引用名的 pl/ 分支才可能清理；对不上任何运行的一律保留。
        owners_by_branch = defaultdict(list)
        unknown_run_reasons = {}
        for r in runs.values():
            if r.reason:
                unknown_run_reasons.setdefault(f"pl/{r.path.parent.name}/{r.path.name}", r.reason)
            if r.path in own_runs or r.path.parent.parent.parent in cleanup_roots:
                for branch in _log_refs(r):
                    owners_by_branch[branch].append(r)
        for branch, tip in sorted(heads.items()):
            if not branch.startswith("pl/"):
                continue
            candidates = owners_by_branch.get(branch, ())
            if len(candidates) != 1:
                named = unknown_run_reasons.get(branch)
                why = ("运行目录扫描不完整，" if scan_incomplete else "") + (
                    f"有 {len(candidates)} 次运行的日志都推出这个分支名" if candidates else "没有运行日志能推出这个完整分支名")
                add(branch, "branch", f"无法确认归属：{why}，保留" + (f"（{named}）" if named else ""), "keep", 0)
                continue
            r = candidates[0]
            target = (r.loop.get("publish") or {}).get("to")
            # 老运行缺定义时，只采用明确存在的 main，不能拿当前 pl/ HEAD 当发布目标。
            target = target or ("main" if "main" in heads else None)
            reason = busy.get(r.path) or r.reason
            if r.path not in own_runs:
                reason = reason or "运行归属无法确认，保留分支"
            if reason and reason.startswith(LOCK_UNCERTAIN):
                add(branch, "branch", reason, "keep", 0)
                continue
            attached = trees_by_ref.get("refs/heads/" + branch, ())
            remaining = any(tree_items.get(t["worktree"], {}).get("action") not in ("delete", "deleted")
                            for t in attached)
            reason = reason or ("分支仍被保留的 worktree 使用" if remaining else None)
            ancestor = False
            if target in heads:
                try:
                    ancestor = await workspace.git(repo, "merge-base", tip, heads[target]) == tip
                except RuntimeFailure:
                    pass  # 无共同祖先，也不能删除
            if ancestor:
                item = add(branch, "branch", reason or f"提交 {tip} 已是 {target} 的祖先", "keep" if reason else "delete", 0)
                if apply and item["action"] == "delete":
                    try:
                        # 再核目标 tip；update-ref 的 old-value 避免误删扫描后变动的候选。
                        if await workspace.git(repo, "rev-parse", "refs/heads/" + target) != heads[target]:
                            raise ValueError("目标分支已变化，请重新运行 gc")
                        await workspace.git(repo, "-c", "core.hooksPath=" + os.devnull, "update-ref", "-d", "refs/heads/" + branch, tip)
                        item["action"] = "deleted"
                    except (RuntimeFailure, OSError, ValueError) as e:
                        failed(item, e)
            else:
                message = f"需手动处理：{branch} 的提交 {tip} 未进入目标分支 {target or '未知'}，不删除"
                if reason:
                    message += "；" + reason
                if target:
                    target_trees = trees_by_ref.get("refs/heads/" + target)
                    dest = target_trees[0]["worktree"] if target_trees else str(repo)
                    prefix = ["git", "-C", dest]
                    rerun = ["pulseloop", "run", "--repo", str(repo), "--loop", str(r.origin.get("loop_path") or r.path / "loop.json")]
                    if r.events:
                        for key, value in r.events[0]["payload"].get("vars", {}).items():
                            rerun += ["--var", key + "=" + json.dumps(value, ensure_ascii=False)]
                    message += ("；两条出路：1) " + join(prefix + ["rebase", target, branch]) + " && "
                                + join(prefix + ["switch", target]) + " && " + join(prefix + ["merge", "--ff-only", branch])
                                + "；2) 基于新的目标重跑：" + join(rerun))
                add(branch, "branch", message, "manual", 0)
        for s in sessions:
            reason = s.problem
            if s.sid in refs:
                reason = "events.jsonl 引用了 session_id，保留（含活运行器引用）"
            reason = reason or ("归属无法确认：会话记录没有唯一的运行 cwd，需手动处理" if s.owner is None else None)
            reason = reason or ("发现无法完整读取的日志，不能排除会话引用，保留" if unsafe_sessions else None)
            if reason is None:
                try:
                    if max(st.st_mtime for _, st in _tree(s.path)) >= cutoff:
                        reason = f"会话或其产物修改未超过 {days} 天，保留"
                except (OSError, ValueError) as exc:
                    reason = f"无法计量 {s.path}，保留：{exc}"
            owner_path = resolve_owner(s.owner)
            owner = runs.get(owner_path)
            owner_exists = False
            if owner_path is not None and reason is None:
                try:
                    owner_exists = bool(_mode(owner_path))
                except OSError as exc:
                    reason = f"无法读取 {s.owner}，保留：{exc}"
            if owner_exists and owner is None:
                reason = reason or f"原运行 {s.owner} 存在但无法读取，保留"
            reason = reason or ((busy.get(owner_path) or owner.reason) if owner else None)
            if reason is None:
                reason = (f"运行已不存在：{s.owner}；未被可发现运行的 events.jsonl 引用，修改超过 {days} 天"
                          if not owner_exists else f"原运行 {s.owner} 已结束；无 session_id 引用，修改超过 {days} 天")
                action = "delete"
            else:
                action = "keep"
            remove(add(s.path, "session", reason, action), s.path)
        for path in databases:
            add(path, "session_database", "共享会话数据库，不是可独立删除的会话目录，需手动处理；不删除整库", "manual")
    return Outcome("invalid" if errors else "success", errors=errors, data={"apply": apply, "items": items})

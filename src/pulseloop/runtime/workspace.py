"""工作树操作全部经过 git 子进程；快照使用独立 index，不污染暂存区。"""
import asyncio
import fcntl
import os
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from .supervisor import run_process
from .support import check_process, remove_file, RuntimeFailure


# 每次 git 调用都带的配置（GIT_CONFIG_COUNT 写法，优先于仓库与用户配置）：禁钩子；关自动 gc、自动维护与 fsmonitor（T1），
# 这样 git 正常退出后不会留下 gc --auto --detach 之类的后台后代，轻路径（不做会话枚举）才成立。
GIT_CONFIG = (("core.hooksPath", os.devnull), ("gc.auto", "0"), ("maintenance.auto", "false"), ("core.fsmonitor", "false"))


def git_env():
    # 所有 git 命令（含独立 index 快照）都禁钩子；身份仍来自 HOME 或仓库配置。
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "SYSTEMROOT") if k in os.environ}
    env["GIT_CONFIG_COUNT"] = str(len(GIT_CONFIG))
    for i, (key, value) in enumerate(GIT_CONFIG):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return env


async def _run_git(argv, env, **kwargs):
    """workspace 发起的 git 子进程一律走轻路径：正常退出不做会话枚举，超时/被杀照旧回收整个会话（P4）。"""
    return await run_process(argv, env=env, reap_on_exit=False, **kwargs)


# runtime 自己发起的 git（快照、提交、发布）非零退出是基础设施故障，不是业务否决（P3，2026-11-12 planner 裁定）：
# 报 provider_error（kernel.state.INFRA_ERROR_KINDS），节点原地重跑耗 infra_retries，不回 retry.from、不耗 retry.max。
# program 节点自己的命令非零退出仍是 exit_code（nodes/program.py 用 check_process 的默认 kind）。
GIT_FAILURE = "provider_error"


async def git(path, *args, env=None, stdin=None, timeout=120):
    proc = await _run_git(["git", "-C", str(path), *args], env or git_env(), timeout=timeout, stdin_text=stdin)
    check_process(proc, GIT_FAILURE)
    return proc.stdout.removesuffix("\n")


# Python 运行缓存不算改动（2026-10-19，方向文档 §17）：agent/check 跑测试必然留下 __pycache__/、*.pyc、
# .pytest_cache/；目标仓库没把它们写进 .gitignore 时它们会进树、被判越界并暂停等人，打断无人值守运行。
# 只许这两类：Python 在 __pycache__ 里只写 .pyc，所以认 *.pyc 就够；若按 __pycache__ 目录整体放行，
# pkg/__pycache__/evil.sh、secrets/__pycache__/key.txt 这类非缓存文件会逃过越界检查与 forbid_paths。
# .pytest_cache 里本来就有非 .pyc 文件，保留整个目录。
# 排除只影响新增（未跟踪）文件：已提交进仓库的 .pyc 被修改仍算改动。
# 不许改用 .git/info/exclude 实现：worktree 的 info/exclude 与用户主仓库共享，写了会改到用户仓库。
CACHE_GLOBS = (":(glob)**/*.pyc", ":(glob)**/.pytest_cache/**")


async def _drop_untracked_caches(path, base, env):
    """把匹配缓存模式、但 base 树里没有的条目从 index 摘掉；base 里已有的（已跟踪）保留，它的修改仍算改动。
    不能用 pathspec exclude 做这件事：add 的 :(exclude) 对已跟踪文件的修改同样生效，会把已提交 .pyc 的修改藏起来。
    先查匹配，没有匹配就不列 base 树（X2，2026-11-18 proc-wait：没有缓存的仓库每次 tree_hash 少一条 git）；
    调用方在此之前都已用同一个 base 跑过 read-tree，base 解析不了早已报错。"""
    matched = [p for p in (await git(path, "ls-files", "-z", "--", *CACHE_GLOBS, env=env)).split("\0") if p]
    if not matched:
        return
    tracked = set((await git(path, "ls-tree", "-r", "--name-only", "-z", base, env=env)).split("\0"))
    drop = [p for p in matched if p not in tracked]
    if drop:
        # 文件名可以是 ":(exclude)x.pyc" 这类 pathspec 魔法；rm 必须按字面解析（ls-files 要用 :(glob)，不能加）。
        await git(path, "--literal-pathspecs", "rm", "--cached", "-q", "-r", "--ignore-unmatch",
                  "--pathspec-from-file=-", "--pathspec-file-nul", env=env, stdin="\0".join(drop) + "\0")


def _cache_path(path: str) -> bool:
    """与 CACHE_GLOBS 同义的纯判断（** 跨目录）：任意 *.pyc，或 .pytest_cache 目录下的任意后代。
    调用方用 --untracked-files=all，条目都是文件路径；名叫 .pytest_cache 的普通文件、名叫 __pycache__ 的
    普通文件、__pycache__ 里的非 .pyc 文件都不是缓存。"""
    return path.endswith(".pyc") or ".pytest_cache" in Path(path).parts[:-1]


async def _dirty_entries(run, path):
    """status 条目，未跟踪的缓存不算脏；已跟踪文件的修改（含已提交的 .pyc）照旧算。发布预检与 commit 共用。"""
    entries = (await run(path, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")).split("\0")
    return [e for e in entries if e and not (e.startswith("?? ") and _cache_path(e[3:]))]


async def dirty_paths(path):
    """检出处未提交改动的路径（口径同发布预检）；services 起跑前预检目标工作树用，与 publish 同一判定。"""
    return [e[3:] for e in await _dirty_entries(git, path)]


async def materialize(repo, base_commit, path):
    await git(repo, "worktree", "add", "--detach", str(path), base_commit)
    return Path(path)


def _inside(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _temp_index_path(worktree) -> str:
    """临时 GIT_INDEX_FILE 始终落在工作树外的绝对目录，防止空/相对/树内 TMPDIR 污染 tree_hash。"""
    wt = Path(worktree).resolve()
    candidates: list[Path] = []
    raw_tmp = os.environ.get("TMPDIR")
    if raw_tmp:
        p = Path(raw_tmp)
        if p.is_absolute():
            candidates.append(p)
    candidates.append(Path("/tmp"))
    try:
        sys_tmp = Path(tempfile.gettempdir())
        if sys_tmp.is_absolute():
            candidates.append(sys_tmp)
    except OSError:
        pass
    candidates.append(Path("/var/tmp"))
    for cand in candidates:
        try:
            resolved = cand.resolve()
            if resolved.is_dir() and not _inside(resolved, wt):
                return str(resolved / f"pulseloop-index-{uuid.uuid4().hex}")
        except OSError:
            continue
    raise RuntimeFailure(GIT_FAILURE, f"无法为 {worktree} 找到工作树之外的绝对临时目录")


async def tree_hash(path):
    index = _temp_index_path(path)
    env = {**git_env(), "GIT_INDEX_FILE": index}
    try:
        await git(path, "read-tree", "HEAD", env=env)
        await git(path, "add", "-A", "--", ".", env=env)
        await _drop_untracked_caches(path, "HEAD", env)
        return await git(path, "write-tree", env=env)
    finally:
        await remove_file(index)


async def gitlinks(path, tree):
    """树里的 gitlink 路径；-z 保留文件名中的换行等字符。"""
    entries = (await git(path, "ls-tree", "--full-tree", "-r", "-z", tree)).split("\0")
    return [entry.split("\t", 1)[1] for entry in entries if entry.startswith("160000 ")]


async def discard_gitlinks(path, tree_before, names):
    """撤销新 gitlink 的路径形态，再报告 invalid_output，不能把它交给路径越界裁决。
    只动指定路径；双 -f 清掉嵌套 Git 目录，checkout 取回被覆盖的基线文件/子树。
    Git 的 literal pathspec 与 clean 不追随工作树里的符号链接。"""
    for name in names:
        literal = f":(literal){name}"
        original = await git(path, "ls-tree", "-r", "-z", tree_before, "--", literal)
        await git(path, "rm", "-q", "-r", "-f", "--cached", "--ignore-unmatch", "--", literal)
        await git(path, "clean", "-q", "-ffdx", "--", literal)
        if original:
            await git(path, "checkout", tree_before, "--", literal)


async def has_submodules(path, tree):
    if await gitlinks(path, tree) or ".gitmodules" in (
            await git(path, "ls-tree", "--full-tree", "--name-only", "-z", tree)).split("\0"):
        return True
    # bare 仓库仍可作为 worktree 的来源；它没有磁盘上的基线检出。
    if await git(path, "rev-parse", "--is-bare-repository") == "true":
        return False
    root = Path(await git(path, "rev-parse", "--show-toplevel"))
    manifest = root / ".gitmodules"
    return manifest.exists() or manifest.is_symlink()


async def worktree_for_branch(repo, branch):
    """porcelain 的 NUL 字段/记录边界，路径不经 splitlines/strip。"""
    records = (await git(repo, "worktree", "list", "--porcelain", "-z")).split("\0\0")
    return next((record.split("\0")[0].removeprefix("worktree ") for record in records
                 if f"branch refs/heads/{branch}" in record.split("\0")), None)


async def changed_files(path, tree_before, tree_after=None):
    """显式比较两个 Git 引用，或将一个引用与当前工作树快照比较。"""
    if tree_after is None:
        return await _changed_files_from_snapshot(path, tree_before, await tree_hash(path))
    return await _diff_names(path, tree_before, tree_after)


async def _changed_files_from_snapshot(path, tree_before, tree_after):
    """tree_after 来自同仓 tree_hash。值完全相等时也确认了 tree_before 的存在。"""
    if tree_before == tree_after:
        return []
    return await _diff_names(path, tree_before, tree_after)


async def _diff_names(path, tree_before, after):
    names = await git(path, "diff", "--name-only", "--no-renames", "-z", tree_before, after, "--")
    return [name for name in names.split("\0") if name]


async def name_status(path, tree_before):
    """相对 tree_before 每个改动路径的状态字母（A 新增、D 删除、M 修改、T 类型变化）。"""
    after = await tree_hash(path)
    parts = (await git(path, "diff", "--name-status", "--no-renames", "-z", tree_before, after, "--")).split("\0")
    return {name: status[:1] for status, name in zip(parts[0::2], parts[1::2]) if name}


async def diff(path, tree_before="HEAD"):
    return await git(path, "diff", "--no-ext-diff", "--no-textconv", tree_before, await tree_hash(path), "--")


async def commit(path, branch, message, *, parent=None):
    """把当前工作树提交到 branch。给了 parent 时，提交的唯一父节点就是它，不取 HEAD：节点可以自己 commit 把 HEAD
    挪到没经过检查的提交上（越界内容回滚了文件，却还在那条历史里），接纳的提交不能以它为祖先。
    commit-tree 造提交、branch 指向它、工作树的 HEAD 换成 branch 并把 index 对齐到这棵树；工作树文件不动。
    树与 parent 相同（没有改动）时不造新提交，branch 回到 parent 并返回它。"""
    if parent is not None:
        return await _commit_onto(path, branch, message, parent)
    expected_tree = await tree_hash(path)
    await git(path, "check-ref-format", "--branch", branch)
    current = await git(path, "branch", "--show-current")
    if current and current != branch and await _dirty_entries(git, path):
        raise ValueError("只允许在当前分支提交，或从 detached HEAD 创建支线")
    await git(path, "add", "-A")
    await _drop_untracked_caches(path, "HEAD", None)   # 缓存不进候选提交，与 tree_hash 同一口径
    staged = await _run_git(["git", "-C", str(path), "diff", "--cached", "--quiet"], git_env())
    if staged.timed_out or staged.idle_timed_out or staged.killed or staged.exit_code < 0:
        check_process(staged, GIT_FAILURE)
    if staged.exit_code not in (0, 1):
        check_process(staged, GIT_FAILURE)
    if staged.exit_code == 1:
        if not current:
            await git(path, "switch", "-c", branch)
        await git(path, "commit", "--no-verify", "-m", message)
    committed = await git(path, "rev-parse", "HEAD")
    if await git(path, "rev-parse", f"{committed}^{{tree}}") != expected_tree:
        raise RuntimeFailure("provider_error", "提交的 tree 与提交前 tree_hash 不同；钩子可能改了树")
    return committed


async def _commit_onto(path, branch, message, parent):
    expected_tree = await tree_hash(path)
    await git(path, "check-ref-format", "--branch", branch)
    env = git_env()   # 整条路径不跑钩子（reference-transaction、post-index-change 也不跑），同发布
    parent = await git(path, "rev-parse", "--verify", "--end-of-options", f"{parent}^{{commit}}", env=env)
    if await git(path, "rev-parse", f"{parent}^{{tree}}", env=env) == expected_tree:
        new = parent
    else:   # 作者与提交者沿用仓库配置，同 git commit
        new = await git(path, "commit-tree", expected_tree, "-p", parent, "-m", message, env=env)
    ref = f"refs/heads/{branch}"
    # C-01：目标分支正被另一个工作树检出时拒绝，不移动别人的 HEAD（plumbing 的 update-ref 不查占用）
    holder = await worktree_for_branch(path, branch)
    if holder is not None and os.path.realpath(holder) != os.path.realpath(
            await git(path, "rev-parse", "--show-toplevel", env=env)):
        raise RuntimeFailure(GIT_FAILURE, f"接纳分支 {branch} 正被另一个工作树检出，不移动它")
    old = await _git_optional(path, "rev-parse", "-q", "--verify", ref, env=env)
    head_ref = await _git_optional(path, "symbolic-ref", "-q", "HEAD", env=env)
    head = await git(path, "rev-parse", "HEAD", env=env)
    # 带预期旧值（CAS）：分支不存在时空串表示"必须仍不存在"；核对与更新之间被别人移动就失败，不覆盖
    await git(path, "update-ref", "-m", f"pulseloop commit {new}", ref, new, old or "", env=env)
    try:
        await git(path, "symbolic-ref", "HEAD", ref, env=env)
        await git(path, "reset", "-q", "--mixed", env=env)    # index 对齐到 HEAD 的树；工作树文件不动
        committed = await git(path, "rev-parse", "HEAD")
        if committed != new or await tree_hash(path) != expected_tree:
            raise RuntimeFailure(GIT_FAILURE, "提交后 HEAD 或工作树与提交前 tree_hash 不同")
    except Exception as exc:
        # C-02：失败不留半截——分支引用与 HEAD 回到调用前（R27 仍归基础设施失败）
        try:
            await _undo_commit_onto(path, ref, new, old, head_ref, head, env)
        except Exception as undo:
            raise RuntimeFailure(GIT_FAILURE, f"接纳提交失败且没能回滚分支 {branch} 与 HEAD："
                                              f"{getattr(undo, 'error', {}).get('message', type(undo).__name__)}") from exc
        raise
    return committed


async def _git_optional(path, *args, env):
    """退出码 1 表示"没有"（symbolic-ref -q 遇到 detached HEAD、rev-parse -q --verify 遇到不存在的引用）返回 None；
    超时、被杀与其它非零退出照旧报 provider_error。"""
    proc = await _run_git(["git", "-C", str(path), *args], env, timeout=120)
    if proc.exit_code == 1 and not (proc.timed_out or proc.idle_timed_out or proc.killed):
        return None
    check_process(proc, GIT_FAILURE)
    return proc.stdout.removesuffix("\n")


async def _undo_commit_onto(path, ref, new, old, head_ref, head, env):
    """把 HEAD 与分支引用放回调用前：HEAD 原是符号引用就指回去，原是 detached 就按提交 id 放回；
    分支原来不存在就删掉（要求仍指向 new），原来存在就以 new 为旧值 CAS 放回。index 与工作树文件不碰。"""
    if head_ref is not None:
        await git(path, "symbolic-ref", "HEAD", head_ref, env=env)
    else:
        await git(path, "update-ref", "--no-deref", "-m", "pulseloop commit rollback", "HEAD", head, env=env)
    if old is None:
        await git(path, "update-ref", "-d", ref, new, env=env)
    elif old != new:
        await git(path, "update-ref", "-m", "pulseloop commit rollback", ref, old, new, env=env)


class PublishError(RuntimeFailure):
    def __init__(self, message):
        super().__init__("provider_error", message)


@asynccontextmanager
async def _publish_lock(repo):
    common = await git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    # 所有 linked worktree 共用仓库锁；等待锁不能阻塞 asyncio。
    with (Path(common) / "pulseloop-publish.lock").open("a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _ancestors(name):
    """name 的全部上级目录（不含自身）：a/b/c → a、a/b。"""
    parts = name.split("/")
    return ("/".join(parts[:i]) for i in range(1, len(parts)))


def _overwrites(untracked, incoming):
    """未跟踪路径与待发布路径的文件/目录交叉占用：同名，或一方是另一方的上级目录。
    线性（P5）：待发布路径集合与其全部上级目录集合各建一次，每个未跟踪路径查自身与自身的上级目录。"""
    files = {name for name in incoming if name}
    dirs = {parent for name in files for parent in _ancestors(name)}
    return any(local in files or local in dirs or any(parent in files for parent in _ancestors(local))
               for local in untracked if local)


async def _check_publish_target(path, source, *, clean=True):
    # git 默认会覆盖 ignored 文件。检查文件与目录的交叉占用，且保留所有无关文件。
    # ls-files --others 不加 --exclude-standard，含被忽略文件是有意的：被忽略的本地文件同样会被发布覆盖。
    untracked = (await git(path, "ls-files", "--others", "-z")).split("\0")
    incoming = (await git(path, "ls-tree", "-r", "--name-only", "-z", source)).split("\0")
    if _overwrites(untracked, incoming):
        raise PublishError("发布会覆盖目标工作树的 ignored/untracked 文件")
    if clean:
        # 干净的口径与 tree_hash 一致：未跟踪的 Python 缓存不算脏；已跟踪文件的修改（含已提交的 .pyc）照旧算脏。
        if await _dirty_entries(git, path):
            raise PublishError("发布目标工作树不干净")


async def _merge_tree(repo, target, source):
    """merge-tree 求合并树、commit-tree 造两个父提交的合并提交；不经工作树，钩子不触发。"""
    proc = await _run_git(["git", "-C", str(repo), "merge-tree", "--write-tree", target, source], git_env(), timeout=120)
    if proc.exit_code == 1:
        raise PublishError("目标分支与待发布提交存在合并冲突")
    check_process(proc, GIT_FAILURE)
    tree = proc.stdout.split("\n", 1)[0].strip()
    merged = await git(repo, "commit-tree", tree, "-p", target, "-p", source,
                       "-m", f"Merge commit '{source}'")
    return merged, tree


async def _is_ancestor(repo, older, newer):
    proc = await _run_git(["git", "-C", str(repo), "merge-base", "--is-ancestor", older, newer], git_env(), timeout=120)
    if proc.exit_code == 1 and not (proc.timed_out or proc.idle_timed_out or proc.killed):
        return False
    check_process(proc, GIT_FAILURE)
    return True


async def _previous_publish(repo, ref, commit):
    log = (await git(repo, "reflog", "show", "--format=%H", ref)).split()
    if commit in log and log.index(commit) + 1 < len(log):
        return log[log.index(commit) + 1]
    parents = (await git(repo, "show", "-s", "--format=%P", commit)).split()
    return parents[0] if parents else commit


async def _working_tree(path, index_tree):
    """从实际 index 的路径集取文件内容；独立 index 不保留 assume-unchanged 等标志。"""
    index = _temp_index_path(path)
    env = {**git_env(), "GIT_INDEX_FILE": index}
    try:
        await git(path, "read-tree", index_tree, env=env)
        await git(path, "add", "-A", "--", ".", env=env)
        await _drop_untracked_caches(path, index_tree, env)
        return await git(path, "write-tree", env=env)
    finally:
        await remove_file(index)


async def _sync_publish_target(path, ref, commit, previous, *, repair=True):
    # CAS 已成功就是已发布；其他写者若又移动分支，不能用旧结果覆盖它。
    if await git(path, "rev-parse", ref) != commit:
        return
    head_ref = await git(path, "symbolic-ref", "HEAD")
    head = await git(path, "rev-parse", "HEAD")
    if await git(path, "rev-parse", ref) != commit:
        return
    if head_ref != ref or head != commit:
        raise PublishError("发布目标 HEAD 已切换，不能安全同步工作树")
    expected = await git(path, "rev-parse", f"{commit}^{{tree}}")
    index = await git(path, "write-tree")
    working = await _working_tree(path, index)
    if await git(path, "rev-parse", ref) != commit:
        return
    if index == working == expected:
        return
    old_tree = await git(path, "rev-parse", f"{previous}^{{tree}}")
    if not repair:
        raise PublishError("发布目标 HEAD、index、工作树不一致，缺少本次发布 reflog，不能安全补同步")
    if index != old_tree or working != index:
        raise PublishError("发布目标 HEAD、index、工作树不一致，不能安全补同步（目标有本地改动或同步中断）")
    await _check_publish_target(path, expected, clean=False)
    # 检查期间也可能有不遵守 flock 的外部写者；同步命令本身绝不能移动 ref。
    if await git(path, "rev-parse", ref) != commit:
        return
    await git(path, "read-tree", "-m", "-u", index, expected)
    actual_index = await git(path, "write-tree")
    actual_tree = await _working_tree(path, actual_index)
    if await git(path, "rev-parse", ref) != commit:
        return
    if actual_index != expected or actual_tree != expected:
        raise PublishError("发布同步后目标工作树或 index 与预期树不一致")


async def publish(repo, commit, to_branch, ff_only=True):
    """仓库级锁内发布/恢复；只用 plumbing，返回本次发布的 commit/previous/tree。

    source 已在目标历史中也须检查 HEAD/index/工作树；旧 index 和文件均完整时补同步，
    否则明确失败。CAS 后目标被别人移动则不再同步，仍返回已发布的提交。
    """
    async with _publish_lock(repo):
        await git(repo, "check-ref-format", "--branch", to_branch)
        ref = f"refs/heads/{to_branch}"
        source = await git(repo, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
        target = await git(repo, "rev-parse", "--verify", ref)
        checked_out = await worktree_for_branch(repo, to_branch)
        if await _is_ancestor(repo, source, target):
            parents = (await git(repo, "show", "-s", "--format=%P", target)).split()
            published = target if not ff_only and len(parents) == 2 and parents[1] == source else source
            previous = await _previous_publish(repo, ref, published)
            if checked_out is not None:
                transition = await git(repo, "reflog", "show", "-1", "--format=%H%x00%gs", ref)
                await _sync_publish_target(checked_out, ref, target,
                    previous if published == target else await _previous_publish(repo, ref, target),
                    repair=transition == f"{target}\0pulseloop publish {source}")
            return {"commit": published, "previous": previous,
                    "tree": await git(repo, "rev-parse", f"{published}^{{tree}}")}
        if ff_only:
            if not await _is_ancestor(repo, target, source):
                raise PublishError("目标分支不能快进到待发布提交")
            new, tree = source, await git(repo, "rev-parse", f"{source}^{{tree}}")
        else:
            new, tree = await _merge_tree(repo, target, source)
        if checked_out is not None:
            # 必须检查真正要落地的合并树，包括目录重命名产生的新落点。
            await _check_publish_target(checked_out, tree)
        await git(repo, "update-ref", ref, new, target, "-m", f"pulseloop publish {source}")
        if checked_out is not None:
            await _sync_publish_target(checked_out, ref, new, target)
        return {"commit": new, "previous": target, "tree": tree}

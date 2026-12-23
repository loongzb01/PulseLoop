"""云端后端（agy-cloud / codex-cloud / claude-cloud）共用的 Git 网络重试、远端分支判定、安全物化与纯云端接力辅助。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import inspect
import os
from pathlib import Path
import re
import shutil
import stat
from urllib.parse import urlsplit, urlunsplit
import uuid

from pulseloop.kernel.events import digest
from .. import workspace
from ..supervisor import process_dir, run_process
from ..support import RuntimeFailure

CLOUD_BACKENDS = frozenset({"agy-cloud", "codex-cloud", "claude-cloud"})
RELAY_PREFIX = "pl-cloud/"
PROTECTED_BRANCHES = frozenset({"main", "master"})
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
# 仅匹配独立协议行，精确 40 位 hex 边界，拒绝 64 位截断和带前缀/后缀杂音
REPORTED_SHA_LINE_RE = re.compile(
    r"^[ \t]*(?:"
    r"(?:PULSELOOP_CLOUD_COMMIT_SHA|AGY_CLOUD_COMMIT_SHA|CODEX_CLOUD_COMMIT_SHA)[ \t]*[:=][ \t]*([0-9a-f]{40})"
    r"|(?:PULSELOOP_CLOUD_COMMIT_SHA|AGY_CLOUD_COMMIT_SHA|CODEX_CLOUD_COMMIT_SHA)[ \t]*[:=][ \t]*`([0-9a-f]{40})`"
    r"|`(?:PULSELOOP_CLOUD_COMMIT_SHA|AGY_CLOUD_COMMIT_SHA|CODEX_CLOUD_COMMIT_SHA)[ \t]*[:=][ \t]*([0-9a-f]{40})`"
    r")[ \t]*$",
    re.I,
)
# 兼容外部直接引用旧常量名
REPORTED_SHA_RE = REPORTED_SHA_LINE_RE
# 明确属于凭据/权限/仓库配置/非快进或 lease 冲突的错误，重试无意义，立即暴露真实原因
NON_RETRYABLE_GIT_ERR = re.compile(
    r"Authentication failed|Permission denied|Repository not found|not a git repository"
    r"|could not read Username|could not read Password|terminal prompts disabled"
    r"|non-fast-forward|remote rejected|stale info|invalid refspec|does not appear to be a git repository"
    r"|src refspec .* does not match|fatal: bad object|unknown revision",
    re.I,
)

GIT_RETRY_ATTEMPTS = 3
GIT_RETRY_BACKOFFS = (3.0, 8.0)
RESTORE_ROUNDS = 4
RELAY_RECHECK_ATTEMPTS = 2
RELAY_RECHECK_DELAY = 0.5


@dataclass(frozen=True)
class RemoteBranchQuery:
    """远端分支只读三态查询结果：exists（含 sha）/ missing（分支不存在）/ error（查询异常或输出非法）。"""

    status: str  # "exists" | "missing" | "error"
    sha: str | None = None
    error: str = ""


def _truthy(value: str | None) -> bool | None:
    if value is None:
        return None
    low = value.strip().lower()
    if low in ("1", "true", "yes", "on", "relay", "remote"):
        return True
    if low in ("0", "false", "no", "off", "bridge", "local"):
        return False
    return None


def cloud_relay_enabled(env: dict | None = None, cloud_relay: bool | None = None) -> bool:
    """判定是否启用纯云端接力（本机不拉回工作树、不删持久化任务分支）。"""
    if cloud_relay is not None:
        return bool(cloud_relay)
    for source in (env or {}, os.environ):
        flag = _truthy(source.get("PULSELOOP_CLOUD_RELAY"))
        if flag is not None:
            return flag
    return False


def sanitize_origin_url(url: str) -> str:
    """剥离 HTTP(S) origin URL 中可能内嵌的 user[:pass]@ 认证信息，保留 SSH 与本地路径原样。"""
    raw = (url or "").strip()
    if not raw:
        return raw
    parts = urlsplit(raw)
    if parts.scheme.lower() not in ("http", "https"):
        return raw
    if parts.username is None and parts.password is None and "@" not in parts.netloc:
        return raw
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def normalize_remote_ref(raw) -> dict | None:
    """校验并规范化 remote_ref 字典；不合法返回 None。"""
    if not isinstance(raw, dict):
        return None
    branch = raw.get("branch")
    base_sha = raw.get("base_sha")
    commit_sha = raw.get("commit_sha")
    if not (isinstance(branch, str) and branch.strip()):
        return None
    if not (isinstance(base_sha, str) and SHA40_RE.match(base_sha)):
        return None
    if not (isinstance(commit_sha, str) and SHA40_RE.match(commit_sha)):
        return None
    out = {
        "branch": branch.strip().removeprefix("refs/heads/"),
        "base_sha": base_sha,
        "commit_sha": commit_sha,
    }
    origin = raw.get("origin")
    if isinstance(origin, str) and origin.strip():
        out["origin"] = sanitize_origin_url(origin)
    return out


def resolve_target_branch(
    *,
    cloud_branch: str | None = None,
    remote_ref: dict | None = None,
    env: dict | None = None,
    prefix: str = RELAY_PREFIX,
) -> str:
    """确定纯云端接力使用的持久化远端分支名；严禁指向 main/master。"""
    raw = (
        cloud_branch
        or (remote_ref or {}).get("branch")
        or (env or {}).get("PULSELOOP_CLOUD_BRANCH")
        or os.environ.get("PULSELOOP_CLOUD_BRANCH")
        or f"{prefix}{uuid.uuid4().hex[:12]}"
    )
    branch = str(raw).strip().removeprefix("refs/heads/")
    if not branch or branch in PROTECTED_BRANCHES or ".." in branch or branch.startswith("/") or branch.endswith("/"):
        raise RuntimeFailure("backend_error", f"非法或受保护的云端目标分支：{branch!r}（严禁推向 main/master）")
    return branch


def extract_reported_commit_sha(text: str) -> str | None:
    """从最终回答文本中提取独立协议行的 40 位提交 SHA；拒绝带杂音、64 位截断或多值冲突。"""
    found: set[str] = set()
    for line in (text or "").splitlines():
        m = REPORTED_SHA_LINE_RE.match(line)
        if m:
            sha = (m.group(1) or m.group(2) or m.group(3)).lower()
            found.add(sha)
    if len(found) == 1:
        return next(iter(found))
    return None


def is_new_commit(
    sha: str | None,
    *,
    seed_sha: str,
    initial_target_tip: str | None = None,
) -> bool:
    """判定 sha 是否代表本轮新推进的提交：须满足 sha != seed_sha 且（若起跑前目标分支已存在）sha != initial_target_tip。"""
    if not sha or not SHA40_RE.match(sha):
        return False
    if sha == seed_sha:
        return False
    if initial_target_tip and sha == initial_target_tip:
        return False
    return True


def mark_rejected_remote_tree(exc: RuntimeFailure, *, verified_sha: str | None = None) -> RuntimeFailure:
    """显式标记该异常属于非法远端树拒收（如 gitlink/路径穿越），允许清理该已核验提交的临时分支。"""
    setattr(exc, "_reject_remote_tree", True)
    if verified_sha:
        setattr(exc, "_verified_remote_sha", verified_sha)
    return exc


def is_rejected_remote_tree(exc: BaseException) -> bool:
    """判断异常是否属于明确标记的非法远端树拒收（不含协议/文本解析类 invalid_output 或忽略目录冲突）。"""
    return bool(getattr(exc, "_reject_remote_tree", False))


def verified_rejected_sha(exc: BaseException) -> str | None:
    val = getattr(exc, "_verified_remote_sha", None)
    return val if isinstance(val, str) and SHA40_RE.match(val) else None


def _short_stderr(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    joined = " | ".join(lines[-4:])
    return joined[-320:]


async def _notify(cb, message: str) -> None:
    if cb is None:
        return
    val = cb({"type": "warning", "message": message})
    if inspect.isawaitable(val):
        await val


async def git_with_retry(
    ws: Path,
    *args: str,
    env: dict[str, str] | None = None,
    timeout: float = 120,
    stage: str = "git 远端同步",
    attempts: int | None = None,
    backoffs: tuple[float, ...] | None = None,
    on_warning=None,
) -> str:
    """带瞬时网络错误重试与真实 stderr 摘要的 git 子进程调用。"""
    total = max(1, GIT_RETRY_ATTEMPTS if attempts is None else attempts)
    delays = GIT_RETRY_BACKOFFS if backoffs is None else backoffs
    run_env = env if env is not None else {**workspace.git_env(), "GIT_TERMINAL_PROMPT": "0"}
    last_exc: RuntimeFailure | None = None

    for idx in range(1, total + 1):
        # 辅助 git 命令不覆盖节点主进程（如 PTY）的 process.json
        token = process_dir.set(None)
        try:
            proc = await run_process(["git", "-C", str(ws), *args], env=run_env, reap_on_exit=False, timeout=timeout)
        finally:
            process_dir.reset(token)
        if not proc.timed_out and not proc.idle_timed_out and not proc.killed and proc.exit_code == 0:
            return proc.stdout.removesuffix("\n")

        detail = _short_stderr(proc.stderr)
        err_digest = digest(proc.stderr)
        if proc.timed_out or proc.idle_timed_out:
            msg = f"{stage}超时（{timeout:g}s）" + (f"：{detail}" if detail else "")
            last_exc = RuntimeFailure("provider_error", msg, stderr_digest=err_digest)
            retryable = True
        elif proc.killed or proc.exit_code < 0:
            msg = f"{stage}被终止（exit={proc.exit_code}）" + (f"：{detail}" if detail else "")
            last_exc = RuntimeFailure("killed", msg, exit_code=proc.exit_code, stderr_digest=err_digest)
            retryable = False
        else:
            msg = f"{stage}失败（exit={proc.exit_code}）" + (f"：{detail}" if detail else "")
            last_exc = RuntimeFailure("provider_error", msg, exit_code=proc.exit_code, stderr_digest=err_digest)
            retryable = proc.exit_code == 128 and not NON_RETRYABLE_GIT_ERR.search(proc.stderr or "")

        if not retryable or idx >= total:
            raise last_exc
        wait = delays[min(idx - 1, len(delays) - 1)] if delays else 0.0
        await _notify(on_warning, f"{msg}；{wait:g}s 后进行第 {idx + 1}/{total} 次重试")
        if wait > 0:
            await asyncio.sleep(wait)

    assert last_exc is not None
    raise last_exc


async def query_remote_branch(
    ws: Path,
    branch: str,
    *,
    stage: str = "查询远端分支",
    attempts: int = 2,
    backoffs: tuple[float, ...] = (2.0,),
    timeout: float = 120,
    on_warning=None,
) -> RemoteBranchQuery:
    """结构化三态查询 origin 上精确引用 refs/heads/<branch>：
    - exists: 分支存在且精确匹配 refs/heads/<branch>，返回 40 位 sha
    - missing: ls-remote 正常返回但不存在精确匹配的 refs/heads/<branch>
    - error: ls-remote 调用异常或返回格式非法/冲突
    """
    expected_ref = f"refs/heads/{branch}"
    try:
        out = await git_with_retry(
            ws,
            "ls-remote",
            "origin",
            expected_ref,
            timeout=timeout,
            stage=stage,
            attempts=attempts,
            backoffs=backoffs,
            on_warning=on_warning,
        )
    except Exception as exc:
        err_msg = exc.error.get("message", str(exc)) if isinstance(exc, RuntimeFailure) else str(exc)
        return RemoteBranchQuery(status="error", sha=None, error=err_msg)

    stripped = out.strip()
    if not stripped:
        return RemoteBranchQuery(status="missing", sha=None)

    matched_shas: set[str] = set()
    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2 or not SHA40_RE.match(parts[0]):
            return RemoteBranchQuery(status="error", sha=None, error=f"ls-remote 输出非法：{line[:120]!r}")
        if parts[1] == expected_ref:
            matched_shas.add(parts[0])

    if len(matched_shas) > 1:
        return RemoteBranchQuery(status="error", sha=None, error=f"ls-remote 返回多个冲突 SHA：{sorted(matched_shas)}")
    if len(matched_shas) == 1:
        return RemoteBranchQuery(status="exists", sha=next(iter(matched_shas)))
    return RemoteBranchQuery(status="missing", sha=None)


async def remote_branch_sha(
    ws: Path,
    branch: str,
    *,
    stage: str = "查询远端分支",
    attempts: int = 2,
    backoffs: tuple[float, ...] = (2.0,),
    timeout: float = 120,
    on_warning=None,
) -> str | None:
    """兼容签名：只读查询 origin 上 refs/heads/<branch> 当前 40 位 SHA；不存在或异常返回 None。"""
    res = await query_remote_branch(
        ws, branch, stage=stage, attempts=attempts, backoffs=backoffs, timeout=timeout, on_warning=on_warning
    )
    return res.sha if res.status == "exists" else None


async def delete_remote_branch(
    ws: Path,
    branch: str,
    *,
    expected_sha: str | None = None,
    on_warning=None,
) -> bool:
    """安全删除远端一次性临时分支：提供 expected_sha 时强制使用 --force-with-lease 防止误删已推进提交。"""
    ref = f"refs/heads/{branch}"
    try:
        if expected_sha and SHA40_RE.match(expected_sha):
            await git_with_retry(
                ws,
                "push",
                "--quiet",
                f"--force-with-lease={ref}:{expected_sha}",
                "origin",
                f":{ref}",
                stage=f"安全清理远端临时分支 {branch}",
                attempts=2,
                backoffs=(2.0,),
                on_warning=on_warning,
            )
        else:
            await git_with_retry(
                ws,
                "push",
                "--quiet",
                "origin",
                "--delete",
                ref,
                stage=f"清理远端临时分支 {branch}",
                attempts=2,
                backoffs=(2.0,),
                on_warning=on_warning,
            )
        return True
    except Exception as exc:
        err_msg = exc.error.get("message", str(exc)) if isinstance(exc, RuntimeFailure) else str(exc)
        if expected_sha and ("stale info" in err_msg.lower() or "rejected" in err_msg.lower()):
            await _notify(
                on_warning,
                f"远端临时分支 {ref} 在清理前已推进（预期 {expected_sha}），已保留该分支不删",
            )
        return False


async def _origin_heads(ws: Path, *, on_warning=None) -> dict[str, str] | None:
    """列出 origin 所有 refs/heads/* 映射；查询异常或输出非法返回 None。"""
    try:
        out = (
            await git_with_retry(
                ws,
                "ls-remote",
                "--heads",
                "origin",
                stage="核对基线提交是否已在 origin",
                attempts=2,
                backoffs=(2.0,),
                on_warning=on_warning,
            )
        ).strip()
    except Exception:
        return None
    if not out:
        return {}
    remote_heads: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and SHA40_RE.match(parts[0]):
            remote_heads[parts[1]] = parts[0]
    return remote_heads


async def _ref_containing_sha(ws: Path, sha: str, remote_heads: dict[str, str]) -> str | None:
    for ref, tip in remote_heads.items():
        if tip == sha:
            return ref
    for ref, tip in remote_heads.items():
        try:
            await workspace.git(ws, "merge-base", "--is-ancestor", sha, tip)
            return ref
        except Exception:
            continue
    return None


async def find_origin_ref_containing(ws: Path, sha: str, *, on_warning=None) -> str | None:
    """检查提交 sha 是否已存在于 origin 的某个分支上（无需本机重新 git push）。
    命中返回完整的远端引用名（如 refs/heads/main），否则返回 None。"""
    remote_heads = await _origin_heads(ws, on_warning=on_warning)
    if not remote_heads:
        return None
    return await _ref_containing_sha(ws, sha, remote_heads)


async def prepare_cloud_start(
    ws: Path,
    *,
    backend_name: str,
    relay: bool,
    read_only: bool,
    cloud_branch: str | None = None,
    remote_ref: dict | None = None,
    env: dict | None = None,
    legacy_prefix: str = "pl-cloud/",
    on_warning=None,
) -> dict:
    """统一准备云端起始快照，区分纯云端接力（零多余 push）与传统本地物化桥接。

    返回字典：
      origin: 清洗掉内嵌凭据后的 origin 远端 URL
      base_sha: 本轮基线提交 SHA（供审计对比 base_sha..commit_sha）
      start_sha: 云端容器本次应检出的起始提交 SHA
      start_ref: 云端容器 fetch 的远端引用（refs/heads/...）
      target_branch: 写模式云端推送的目标分支名（不含 refs/heads/）
      ephemeral_branch: 若本机临时推送了需在 finally 清理的分支名，否则为 None
      initial_target_tip: 起跑前目标分支已有的远端 SHA（不存在为 None）
    """
    try:
        raw_origin = (await workspace.git(ws, "remote", "get-url", "origin")).strip()
    except workspace.RuntimeFailure as exc:
        raise RuntimeFailure("provider_error", f"{backend_name} 需要目标仓库配置 GitHub origin 远端") from exc
    if not raw_origin:
        raise RuntimeFailure("provider_error", f"{backend_name} 需要目标仓库配置非空的 origin 远端")
    origin = sanitize_origin_url(raw_origin)

    upstream = normalize_remote_ref(remote_ref)
    if upstream is not None:
        # 1) 纯云端接力：上游已把代码推上 GitHub（写模式 continue 续修 或 只读 judge 独立审计）——本机零 push！
        ref_origin = sanitize_origin_url(upstream.get("origin") or origin)
        target_branch = (
            resolve_target_branch(cloud_branch=cloud_branch, remote_ref=upstream, env=env)
            if not read_only
            else upstream["branch"]
        )
        if read_only:
            initial_tip = upstream["commit_sha"]
        else:
            q = await query_remote_branch(
                ws, target_branch, stage=f"{backend_name} 记录起跑前目标分支状态", attempts=1, backoffs=(), on_warning=on_warning
            )
            if q.status == "exists":
                initial_tip = q.sha
            elif q.status == "error" and target_branch == upstream["branch"]:
                initial_tip = upstream["commit_sha"]
            else:
                initial_tip = None
        return {
            "origin": ref_origin,
            "base_sha": upstream["base_sha"],
            "start_sha": upstream["commit_sha"],
            "start_ref": f"refs/heads/{upstream['branch']}",
            "target_branch": target_branch,
            "ephemeral_branch": None,
            "initial_target_tip": initial_tip,
        }

    head_sha = await workspace.git(ws, "rev-parse", "--verify", "HEAD^{commit}")
    head_tree = await workspace.git(ws, "rev-parse", "--verify", "HEAD^{tree}")
    current_tree = await workspace.tree_hash(ws)
    clean_worktree = current_tree == head_tree

    if relay:
        target_branch = resolve_target_branch(cloud_branch=cloud_branch, env=env) if not read_only else ""
        if clean_worktree:
            remote_heads = await _origin_heads(ws, on_warning=on_warning)
            existing_ref = await _ref_containing_sha(ws, head_sha, remote_heads) if remote_heads else None
            if existing_ref is not None:
                resolved_target = target_branch or existing_ref.removeprefix("refs/heads/")
                initial_tip = None if read_only else (remote_heads or {}).get(f"refs/heads/{resolved_target}")
                # 基线提交已经在 origin 上且工作树干净：零本地 git push！
                return {
                    "origin": origin,
                    "base_sha": head_sha,
                    "start_sha": head_sha,
                    "start_ref": existing_ref,
                    "target_branch": resolved_target,
                    "ephemeral_branch": None,
                    "initial_target_tip": initial_tip,
                }
        # 工作树有本地未推改动或本地独有提交：推一次种子到目标持久分支（只读则推一次性分支并在 finally 清理）
        seed_sha = head_sha if clean_worktree else await _make_seed_commit(ws, current_tree, head_sha, backend_name)
        push_branch = target_branch if not read_only else f"{legacy_prefix}{uuid.uuid4().hex[:12]}"
        await git_with_retry(
            ws,
            "push",
            "--quiet",
            "origin",
            f"{seed_sha}:refs/heads/{push_branch}",
            stage=f"{backend_name} 推送种子快照到 origin/{push_branch}",
            on_warning=on_warning,
        )
        return {
            "origin": origin,
            "base_sha": seed_sha,
            "start_sha": seed_sha,
            "start_ref": f"refs/heads/{push_branch}",
            "target_branch": push_branch,
            "ephemeral_branch": push_branch if read_only else None,
            "initial_target_tip": seed_sha,
        }

    # 传统本地物化桥接模式（兼容带本机 verify / 本地工作树 diff 的 loop）
    seed_sha = head_sha if clean_worktree else await _make_seed_commit(ws, current_tree, head_sha, backend_name)
    sync_branch = f"{legacy_prefix}{uuid.uuid4().hex[:12]}"
    await git_with_retry(
        ws,
        "push",
        "--quiet",
        "origin",
        f"{seed_sha}:refs/heads/{sync_branch}",
        stage=f"{backend_name} 推送种子快照到 origin/{sync_branch}",
        on_warning=on_warning,
    )
    return {
        "origin": origin,
        "base_sha": seed_sha,
        "start_sha": seed_sha,
        "start_ref": f"refs/heads/{sync_branch}",
        "target_branch": sync_branch,
        "ephemeral_branch": sync_branch,
        "initial_target_tip": seed_sha,
    }


async def resolve_relay_commit(
    ws: Path,
    branch: str,
    *,
    seed_sha: str,
    initial_target_tip: str | None = None,
    reported_sha: str | None = None,
    backend_name: str,
    pre_checked_sha: str | None = None,
    require_new_or_marked: bool = False,
    query_fn=None,
    recheck_attempts: int = RELAY_RECHECK_ATTEMPTS,
    recheck_delay: float = RELAY_RECHECK_DELAY,
    on_warning=None,
) -> str:
    """统一校验纯云端接力写回合的最终提交 SHA：
    - 区分 exists / missing / error：严禁把 missing 当断网兜底，仅 error 允许采纳 reported_sha
    - 强制校验 is_new_commit（sha != seed_sha 且 sha != initial_target_tip）
    - 若 reported_sha 与远端提交不一致（无论远端停在旧提交还是指向另一个非 seed 提交 C），短复核后仍冲突则明确拒收
    """
    qfn = query_fn or query_remote_branch
    valid_reported = reported_sha.lower() if (reported_sha and SHA40_RE.match(reported_sha.lower())) else None

    def _is_new(sha: str | None) -> bool:
        return is_new_commit(sha, seed_sha=seed_sha, initial_target_tip=initial_target_tip)

    q = await qfn(ws, branch, stage=f"{backend_name} 查询远端分支 {branch}", on_warning=on_warning)

    # 若报告了 SHA 但远端状态与之不符（分支缺失或指向不同提交），短复核排除远端引用同步延迟
    if valid_reported and (
        (q.status == "exists" and q.sha != valid_reported) or q.status == "missing"
    ):
        for _ in range(recheck_attempts):
            await asyncio.sleep(recheck_delay)
            q2 = await qfn(ws, branch, stage=f"{backend_name} 复核远端分支 {branch}", on_warning=on_warning)
            if q2.status != "error":
                q = q2
                if q.status == "exists" and q.sha == valid_reported:
                    break

    if q.status == "exists":
        remote_sha = q.sha
        assert remote_sha is not None
        if valid_reported and remote_sha != valid_reported:
            if not _is_new(remote_sha):
                raise RuntimeFailure(
                    "provider_error",
                    f"{backend_name} 宣称推送了新提交 {valid_reported}，但远端分支 {branch} 仍停留在旧提交 {remote_sha}，拒绝交付旧代码",
                )
            raise RuntimeFailure(
                "provider_error",
                f"{backend_name} 回传提交 {valid_reported} 与远端分支 {branch} 当前提交 {remote_sha} 冲突，短复核后仍不一致，拒绝交付",
            )
        if _is_new(remote_sha):
            return remote_sha
        if initial_target_tip and initial_target_tip != seed_sha and remote_sha == initial_target_tip:
            raise RuntimeFailure(
                "backend_error",
                f"{backend_name} 写回合未推进新提交，远端分支 {branch} 仍停留在起跑前旧提交 {initial_target_tip}，拒绝误收上轮旧提交",
            )
        if require_new_or_marked:
            raise RuntimeFailure(
                "backend_error",
                f"{backend_name} 写回合缺少完整结束标记且远端分支 {branch} 未收到新提交（仍为 {seed_sha}），疑似终端提前断开，拒绝交付旧提交",
            )
        await _notify(
            on_warning,
            f"{backend_name} 纯云端接力：本回合未向远端分支 {branch} 推送新提交，仍停留在起始提交 {seed_sha}",
        )
        return seed_sha

    if q.status == "missing":
        if valid_reported:
            raise RuntimeFailure(
                "provider_error",
                f"{backend_name} 宣称推送了提交 {valid_reported}，但远端分支 {branch} 不存在，拒绝把分支缺失当作断网兜底",
            )
        if require_new_or_marked:
            raise RuntimeFailure(
                "backend_error",
                f"{backend_name} 写回合缺少完整结束标记且远端分支 {branch} 不存在（未收到新提交），疑似终端提前断开，拒绝交付旧提交",
            )
        await _notify(
            on_warning,
            f"{backend_name} 纯云端接力：本回合未创建远端分支 {branch}，仍停留在起始提交 {seed_sha}",
        )
        return seed_sha

    # q.status == "error"：确实为本地 ls-remote 不可达或输出异常，才允许兜底
    if pre_checked_sha and _is_new(pre_checked_sha):
        if valid_reported and valid_reported != pre_checked_sha:
            raise RuntimeFailure(
                "provider_error",
                f"{backend_name} 回传提交 {valid_reported} 与已核验远端提交 {pre_checked_sha} 冲突，拒绝交付",
            )
        return pre_checked_sha
    if valid_reported and _is_new(valid_reported):
        await _notify(
            on_warning,
            f"{backend_name} 纯云端接力：本地 ls-remote 暂不可达，已采用云端回传提交 {valid_reported}",
        )
        return valid_reported
    if require_new_or_marked:
        raise RuntimeFailure(
            "backend_error",
            f"{backend_name} 写回合缺少完整结束标记且无法核验远端分支 {branch} 是否收到新提交，拒绝交付旧提交",
        )
    return seed_sha


def _ancestors_of(rel: str) -> list[str]:
    parts = Path(rel).parts
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


async def _collect_ignored_files(ws: Path) -> set[str]:
    token = process_dir.set(None)
    try:
        out = await workspace.git(ws, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    finally:
        process_dir.reset(token)
    return {p for p in out.split("\0") if p}


async def _run_check_ignore(
    ws: Path,
    *args: str,
    stdin_text: str | None = None,
    stage: str = "检查本地忽略路径",
) -> tuple[bool, str]:
    """调用 git check-ignore：保护 process_dir 不覆盖主进程记录，对非 0/1 退出码显式保守报错。"""
    token = process_dir.set(None)
    try:
        proc = await run_process(
            ["git", "-C", str(ws), "check-ignore", *args],
            env=workspace.git_env(),
            reap_on_exit=False,
            timeout=30,
            stdin_text=stdin_text,
        )
    finally:
        process_dir.reset(token)
    if proc.timed_out or proc.idle_timed_out or proc.killed or proc.exit_code not in (0, 1):
        detail = _short_stderr(proc.stderr)
        raise RuntimeFailure(
            "provider_error",
            f"{stage}失败（exit={proc.exit_code}）"
            + (f"：{detail}" if detail else "")
            + "，保守拒绝物化并保留远端分支",
        )
    return proc.exit_code == 0, proc.stdout


def _collect_nested_real_dirs(root: Path, rel: str) -> list[str]:
    """枚举 root/rel 下所有真实嵌套子目录（不追随符号链接，跳过 .git），返回 POSIX 相对路径。"""
    target = root / rel
    nested: list[str] = []
    stack: list[tuple[Path, str]] = [(target, rel.rstrip("/"))]
    while stack:
        cur_path, cur_rel = stack.pop()
        try:
            with os.scandir(cur_path) as it:
                for entry in it:
                    if entry.name == ".git":
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            child_rel = f"{cur_rel}/{entry.name}" if cur_rel else entry.name
                            nested.append(child_rel)
                            stack.append((Path(entry.path), child_rel))
                    except OSError:
                        continue
        except OSError:
            continue
    return nested


async def _dir_itself_is_ignored(ws: Path, rel: str) -> bool:
    """检查已存在的本地真实目录自身是否被 git 忽略（不含仅子目录被忽略的情况）。"""
    target = ws / rel
    try:
        mode = target.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
        return False
    ignored, _ = await _run_check_ignore(ws, "-q", "--", rel, stage=f"检查本地忽略目录 {rel!r}")
    return ignored


async def _path_is_ignored_dir(ws: Path, rel: str) -> bool:
    """检查已存在的本地目录是否自身被 git 忽略、包含当前被忽略文件，或包含嵌套空忽略子目录。"""
    target = ws / rel
    try:
        mode = target.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
        return False
    # 1) 目录本身被 .gitignore 忽略（含空忽略目录，如空 .venv/）
    if await _dir_itself_is_ignored(ws, rel):
        return True
    # 2) 目录内包含任何当前被忽略的本地文件
    token = process_dir.set(None)
    try:
        out = await workspace.git(
            ws, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", f":(literal){rel}"
        )
    finally:
        process_dir.reset(token)
    if any(p for p in out.split("\0") if p):
        return True
    # 3) 目录内包含嵌套的空忽略子目录（ls-files 不列空目录，经 check-ignore --stdin -z 批量核验）
    nested_dirs = _collect_nested_real_dirs(ws, rel)
    if nested_dirs:
        batch = "\0".join(f"{d}/" for d in nested_dirs) + "\0"
        has_ignored_sub, stdout = await _run_check_ignore(
            ws, "--stdin", "-z", stdin_text=batch, stage=f"检查嵌套忽略子目录 {rel!r}"
        )
        if has_ignored_sub and any(p for p in stdout.split("\0") if p):
            return True
    return False


def _find_ignored_conflict(rel: str, ignored_files: set[str], ignored_ancestors: set[str]) -> str | None:
    if rel in ignored_files:
        return rel
    if rel in ignored_ancestors:
        prefix = rel + "/"
        for item in sorted(ignored_files):
            if item.startswith(prefix):
                return item
        return rel
    for anc in _ancestors_of(rel):
        if anc in ignored_files:
            return anc
    return None


def _safe_within(root: Path, rel: str, *, backend_name: str, verified_sha: str | None = None) -> Path:
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        raise mark_rejected_remote_tree(
            RuntimeFailure("invalid_output", f"{backend_name} 返回非法相对路径：{rel!r}"),
            verified_sha=verified_sha,
        )
    target = root / p
    for parent in reversed(target.relative_to(root).parents):
        if str(parent) == ".":
            continue
        cur = root / parent
        try:
            mode = cur.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            raise mark_rejected_remote_tree(
                RuntimeFailure("invalid_output", f"{backend_name} 改动穿过符号链接目录：{rel!r}"),
                verified_sha=verified_sha,
            )
    return target


async def _remove_rel_safe(
    root: Path,
    rel: str,
    *,
    backend_name: str,
    ignored_files: set[str],
    ignored_ancestors: set[str],
    verified_sha: str | None = None,
) -> None:
    target = _safe_within(root, rel, backend_name=backend_name, verified_sha=verified_sha)
    conflict = _find_ignored_conflict(rel, ignored_files, ignored_ancestors)
    if conflict is not None:
        raise RuntimeFailure(
            "provider_error",
            f"{backend_name} 拒绝物化：操作路径 {rel!r} 会覆盖或递归删除本地忽略目录/文件 {conflict!r}，已保留远端分支",
        )
    try:
        mode = target.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode) and not stat.S_ISLNK(mode):
        if await _path_is_ignored_dir(root, rel):
            raise RuntimeFailure(
                "provider_error",
                f"{backend_name} 拒绝物化：目标路径 {rel!r} 会递归删除本地未纳入快照的忽略目录，已保留远端分支",
            )
        shutil.rmtree(target)
    else:
        target.unlink(missing_ok=True)


def _prune_empty_parents(root: Path, paths: set[str]) -> None:
    dirs = sorted(
        {str(Path(p).parent) for p in paths if str(Path(p).parent) not in ("", ".")},
        key=lambda d: d.count("/"),
        reverse=True,
    )
    for rel in dirs:
        cur = root / rel
        while cur != root and cur.is_relative_to(root):
            try:
                if stat.S_ISLNK(cur.lstat().st_mode):
                    break
                cur.rmdir()
            except OSError:
                break
            cur = cur.parent


async def materialize_remote(
    ws: Path,
    sync_branch: str,
    seed_sha: str,
    *,
    backend_name: str,
    reported_sha: str | None = None,
    initial_target_tip: str | None = None,
    recheck_attempts: int = RELAY_RECHECK_ATTEMPTS,
    recheck_delay: float = RELAY_RECHECK_DELAY,
    on_warning=None,
) -> str:
    """传统桥接模式下安全拉取并物化远端分支到本地工作树：
    - 核对 reported_sha 与远端提交冲突（N10）
    - 拒收 gitlink（显式标记非法远端树，允许安全清理）
    - 删除目标路径前检查是否会覆盖/递归删除本地未纳入快照的忽略目录（P0-8），冲突时拒绝物化并保留远端分支
    - 返回已核验物化的远端提交 SHA（供 --force-with-lease 清理）
    """
    token = process_dir.set(None)
    try:
        return await _materialize_remote_impl(
            ws,
            sync_branch,
            seed_sha,
            backend_name=backend_name,
            reported_sha=reported_sha,
            initial_target_tip=initial_target_tip,
            recheck_attempts=recheck_attempts,
            recheck_delay=recheck_delay,
            on_warning=on_warning,
        )
    finally:
        process_dir.reset(token)


async def _materialize_remote_impl(
    ws: Path,
    sync_branch: str,
    seed_sha: str,
    *,
    backend_name: str,
    reported_sha: str | None = None,
    initial_target_tip: str | None = None,
    recheck_attempts: int = RELAY_RECHECK_ATTEMPTS,
    recheck_delay: float = RELAY_RECHECK_DELAY,
    on_warning=None,
) -> str:
    valid_reported = reported_sha.lower() if (reported_sha and SHA40_RE.match(reported_sha.lower())) else None

    async def _fetch_commit() -> str:
        await git_with_retry(
            ws,
            "fetch",
            "--quiet",
            "origin",
            f"refs/heads/{sync_branch}",
            stage=f"{backend_name} 拉取远端分支 {sync_branch}",
            on_warning=on_warning,
        )
        return await workspace.git(ws, "rev-parse", "--verify", "FETCH_HEAD^{commit}")

    remote_sha = await _fetch_commit()
    if valid_reported and remote_sha != valid_reported:
        for _ in range(recheck_attempts):
            await asyncio.sleep(recheck_delay)
            remote_sha = await _fetch_commit()
            if remote_sha == valid_reported:
                break
        if remote_sha != valid_reported:
            if not is_new_commit(remote_sha, seed_sha=seed_sha, initial_target_tip=initial_target_tip):
                raise RuntimeFailure(
                    "provider_error",
                    f"{backend_name} 宣称推送了新提交 {valid_reported}，但远端分支 {sync_branch} 仍停留在旧提交 {remote_sha}，拒绝物化旧代码",
                )
            raise RuntimeFailure(
                "provider_error",
                f"{backend_name} 回传提交 {valid_reported} 与远端分支 {sync_branch} 当前提交 {remote_sha} 冲突，短复核后仍不一致，拒绝物化",
            )

    if not is_new_commit(remote_sha, seed_sha=seed_sha, initial_target_tip=initial_target_tip):
        return remote_sha

    remote_tree = await workspace.git(ws, "rev-parse", "--verify", f"{remote_sha}^{{tree}}")
    if await workspace.gitlinks(ws, remote_tree):
        raise mark_rejected_remote_tree(
            RuntimeFailure("invalid_output", f"{backend_name} 远端提交包含子模块/gitlink（160000），已拒绝同步"),
            verified_sha=remote_sha,
        )

    # P0-8：起跑前先采集本地忽略路径并做原子预检，防止删目标路径时递归删掉本地 .venv 等忽略目录
    ignored_files = await _collect_ignored_files(ws)
    ignored_ancestors: set[str] = set()
    for item in ignored_files:
        ignored_ancestors.update(_ancestors_of(item))

    checked_parent_dirs: set[str] = set()
    initial_changed = await workspace.changed_files(ws, remote_tree)
    for p in initial_changed:
        _safe_within(ws, p, backend_name=backend_name, verified_sha=remote_sha)
        conflict = _find_ignored_conflict(p, ignored_files, ignored_ancestors)
        if conflict is not None:
            raise RuntimeFailure(
                "provider_error",
                f"{backend_name} 拒绝物化：操作路径 {p!r} 会覆盖或递归删除本地忽略目录/文件 {conflict!r}，已保留远端分支",
            )
        for anc in _ancestors_of(p):
            if anc not in checked_parent_dirs:
                checked_parent_dirs.add(anc)
                if await _dir_itself_is_ignored(ws, anc):
                    raise RuntimeFailure(
                        "provider_error",
                        f"{backend_name} 拒绝物化：操作路径 {p!r} 的父目录 {anc!r} 为本地忽略目录，已保留远端分支",
                    )
        if await _path_is_ignored_dir(ws, p):
            raise RuntimeFailure(
                "provider_error",
                f"{backend_name} 拒绝物化：目标路径 {p!r} 会递归删除本地未纳入快照的忽略目录，已保留远端分支",
            )

    known: set[str] | None = None
    touched: set[str] = set()
    for _ in range(RESTORE_ROUNDS):
        changed = await workspace.changed_files(ws, remote_tree)
        if not changed:
            break
        batch = [p for p in changed if p.rsplit("/", 1)[-1] == ".gitignore"] or changed
        if known is None:
            entries = (await workspace.git(ws, "ls-tree", "-r", "--name-only", "-z", remote_tree)).split("\0")
            known = {e for e in entries if e}
        for p in sorted((p for p in batch if p not in known), key=lambda x: x.count("/"), reverse=True):
            await _remove_rel_safe(
                ws,
                p,
                backend_name=backend_name,
                ignored_files=ignored_files,
                ignored_ancestors=ignored_ancestors,
                verified_sha=remote_sha,
            )
            await workspace.git(ws, "rm", "-q", "-r", "-f", "--cached", "--ignore-unmatch", "--", f":(literal){p}")
            touched.add(p)
        for p in (p for p in batch if p in known):
            target = _safe_within(ws, p, backend_name=backend_name, verified_sha=remote_sha)
            parts = target.relative_to(ws).parts
            for i in range(1, len(parts)):
                parent = ws.joinpath(*parts[:i])
                try:
                    mode = parent.lstat().st_mode
                except FileNotFoundError:
                    break
                if not stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
                    await _remove_rel_safe(
                        ws,
                        str(parent.relative_to(ws)),
                        backend_name=backend_name,
                        ignored_files=ignored_files,
                        ignored_ancestors=ignored_ancestors,
                        verified_sha=remote_sha,
                    )
                    break
            await _remove_rel_safe(
                ws,
                p,
                backend_name=backend_name,
                ignored_files=ignored_files,
                ignored_ancestors=ignored_ancestors,
                verified_sha=remote_sha,
            )
            await workspace.git(ws, "checkout", remote_tree, "--", f":(literal){p}")
            touched.add(p)
    if await workspace.changed_files(ws, remote_tree):
        raise RuntimeFailure("provider_error", f"{backend_name} 物化远端树后本地工作树仍与远端快照不一致")
    _prune_empty_parents(ws, touched)
    return remote_sha


async def _make_seed_commit(ws: Path, current_tree: str, head_sha: str, backend_name: str) -> str:
    git_cfg = {
        **workspace.git_env(),
        "GIT_AUTHOR_NAME": "PulseLoop Cloud Sync",
        "GIT_AUTHOR_EMAIL": "pulseloop@local",
        "GIT_COMMITTER_NAME": "PulseLoop Cloud Sync",
        "GIT_COMMITTER_EMAIL": "pulseloop@local",
    }
    return await workspace.git(
        ws, "commit-tree", current_tree, "-p", head_sha, "-m", f"pulseloop {backend_name} seed", env=git_cfg
    )

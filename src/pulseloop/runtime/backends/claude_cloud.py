"""Claude Code Cloud 远程容器适配（claude --cloud / --teleport；2.1.337+ 核验）。

协议遵循官方文档与真机核验（docs/decisions/2026-12-17-cloud-relay.md）：
- 仅使用官方公开 CLI（`claude --cloud`、`claude --cloud <id> -p`、`claude --teleport <id>`）与标准 `git`；
  零 `~/.claude/` 凭据读写、零私有 API、零浏览器自动化，不传 `--dangerously-skip-permissions`。
- 剥掉宿主 `CLAUDECODE`、`CLAUDE_PID`、`CLAUDE_EFFORT` 与 `CLAUDE_CODE_*` 防嵌套冲突。
- 新建云端会话需真实 TTY：异步 PTY 引导（~4.5s）捕获 `session_...` 后立即回收引导进程组；
  文件夹信任提示默认拒绝（报 `workspace_untrusted`），仅在显式配置 `PULSELOOP_CLAUDE_CLOUD_TRUST_WORKSPACE=1` 时放行。
- 续接会话（`continue`）全程无头：`claude --disallowedTools AskUserQuestion --cloud <session_id> -p <prompt>`。
- 完工监测内置防封号速率护栏：
  1) 写模式优先低频 `git ls-remote`（默认 15s ±15% 抖动）检测远端分支推进；
  2) 按需只读 `--teleport <id> --no-session-persistence --tools "" --output-format json` 探查状态与汇总，
     `still_working` 指数退避（×1.5，上限 ×4）。
- 支持纯云端接力模式（`cloud_relay=True`：起跑基线已在 origin 或续修/只读审计时零本地 push/fetch、不删持久化分支，
  输出 `remote_ref` 供 `agy-cloud` / `codex-cloud` / `claude-cloud` 无缝接力）与传统本地物化桥接模式。
"""
from __future__ import annotations

import asyncio
import codecs
import fcntl
import inspect
import json
import os
from pathlib import Path
import random
import re
import signal
import struct
import termios
import time
import uuid

from . import cloud_git
from .base import BackendResult, add_usage, find_binary, strip_ansi, text_of
from .claude import EFFORTS, USAGE_KEYS
from ..supervisor import _dir_identity, _reclaim_session, baseline_env, process_dir, run_process
from ..support import RuntimeFailure, check_process, usable_number

SYNC_PREFIX = "pl-claude-cloud/"
RESTORE_ROUNDS = 4
PTY_ROWS = 50
PTY_COLS = 160
BOOTSTRAP_TIMEOUT = 90.0
TELEPORT_TIMEOUT = 120.0
GIT_POLL_INTERVAL = 15.0
INSPECT_AFTER = 300.0
INSPECT_INTERVAL = 180.0
READONLY_INSPECT_AFTER = 20.0
READONLY_INSPECT_INTERVAL = 30.0
JITTER_RATIO = 0.15
PROBE_MODEL = "claude-haiku-5-5"

# 完整匹配（用于排空 PTY 后的最终屏幕）
SESSION_URL_RE = re.compile(r"(https://claude\.ai/code/((?:session|cse)_[A-Za-z0-9_-]{6,})[^\s\"')>\]]*)")
SESSION_ID_RE = re.compile(r"\b((?:session|cse)_[A-Za-z0-9_-]{6,})\b")
RESUME_FOOTER_ID_RE = re.compile(r"resume\s+with:[^\n]*?\b((?:session|cse)_[A-Za-z0-9_-]{6,})\b", re.I)
# 流式匹配强制要求终止边界（空白/换行/标点），防止分片截断锁死过短 ID
SESSION_URL_DELIM_RE = re.compile(
    r"(https://claude\.ai/code/((?:session|cse)_[A-Za-z0-9_-]{6,})(?=[/?#\s\"')>\]\r\n]))"
)
SESSION_ID_DELIM_RE = re.compile(
    r"\b((?:session|cse)_[A-Za-z0-9_-]{6,})(?=[\s\"')>\]\r\n,;])"
)
CSI_MOVE_RE = re.compile(r"\x1b\[[0-9;]*[CG]")
OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
ANSI_ALL_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[78=>]"
    r"|\x1b[@-Z\\-_]"
)
TERM_REPLIES = (
    (b"\x1b]11;?\x07", b"\x1b]11;rgb:0000/0000/0000\x07"),
    (b"\x1b]11;?\x1b\\", b"\x1b]11;rgb:0000/0000/0000\x1b\\"),
    (b"\x1b[6n", b"\x1b[1;1R"),
)
QUOTA_TEXT = re.compile(
    r"rate[ -]limit|usage limit|quota exceeded|too many requests|credit balance|overloaded|hit your limit",
    re.I,
)
AUTH_TEXT = re.compile(
    r"not logged in|authentication required|invalid api key|unauthorized|please log in|claude login|oauth.*expired",
    re.I,
)
WEB_QUESTION_TOOL = "AskUserQuestion"


def _write_probe_prompt(turn_tag: str) -> str:
    return (
        f"Inspect ONLY the turn responding to the user message containing `[PulseLoop Turn ID: {turn_tag}]` "
        "in this cloud session, without running any tools. "
        "If there is NO assistant reply AFTER that specific user message yet, or the turn is still in progress, "
        'you MUST return {"state":"still_working","turn_id":"","summary":"","commit_sha":"","question":""} — '
        "NEVER report an earlier turn's reply as completed. "
        "Otherwise return ONE JSON object only (no markdown fences) with keys: "
        f'{{"state":"still_working|completed|needs_decision","turn_id":"{turn_tag}",'
        '"summary":"<concise summary of that turn\'s assistant reply>",'
        '"commit_sha":"<40-char pushed sha if reported in that turn else empty string>",'
        '"question":"<question text if needs_decision else empty string>"}'
    )


def _readonly_probe_prompt(turn_tag: str) -> str:
    return (
        f"Inspect ONLY the turn responding to the user message containing `[PulseLoop Turn ID: {turn_tag}]` "
        "in this read-only audit cloud session, without running any tools. "
        "If there is NO assistant reply AFTER that specific user message yet, or the assistant is still working, return exactly: "
        '{"state":"still_working","turn_id":"","summary":""}. '
        "If the assistant has finished its final reply for that turn, return ONE JSON object only: "
        f'{{"state":"completed","turn_id":"{turn_tag}","summary":"<exact final assistant verdict text verbatim>"}}'
    )


def _probe_model(env: dict | None) -> str:
    for src in (env or {}, os.environ):
        raw = src.get("PULSELOOP_CLAUDE_CLOUD_PROBE_MODEL")
        if raw is not None:
            return raw.strip()
    return PROBE_MODEL


def _clean_tty(raw: str) -> str:
    text = CSI_MOVE_RE.sub(" ", raw or "")
    text = ANSI_ALL_RE.sub("", text).replace("\r", "")
    return re.sub(r"[ \t]+", " ", text)


def _extract_final_session_id(screen: str) -> str | None:
    """排空 PTY 后从完整终端屏幕提取最终 session_id（优先最终 Resume with 脚注，再取完整 URL，最后独立 ID）。"""
    resume_matches = RESUME_FOOTER_ID_RE.findall(screen or "")
    if resume_matches:
        return resume_matches[-1]
    url_matches = SESSION_URL_RE.findall(screen or "")
    if url_matches:
        return url_matches[-1][1]
    id_matches = SESSION_ID_RE.findall(screen or "")
    if id_matches:
        return id_matches[-1]
    return None


def _scrub_env(env: dict | None) -> dict[str, str]:
    merged = {**baseline_env(env or {}), **(env or {})}
    out = {
        k: v
        for k, v in merged.items()
        if k not in ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT") and not k.startswith("CLAUDE_CODE_")
    }
    out["TERM"] = "xterm-256color"
    return out


def _trust_workspace_enabled(env: dict | None) -> bool:
    for src in (env or {}, os.environ):
        raw = src.get("PULSELOOP_CLAUDE_CLOUD_TRUST_WORKSPACE")
        if raw is not None:
            return raw.strip().lower() in ("1", "true", "yes", "on")
    return False


def _classify_failure(text: str) -> RuntimeFailure | None:
    clean = strip_ansi(OSC_RE.sub("", text or ""))
    if QUOTA_TEXT.search(clean):
        return RuntimeFailure("quota_exhausted", f"claude-cloud 额度或速率受限：{clean.strip()[-350:]}")
    if AUTH_TEXT.search(clean):
        return RuntimeFailure("provider_error", f"claude-cloud 未登录或认证失效（请先登录 claude）：{clean.strip()[-350:]}")
    return None


def _build_cloud_prompt(
    task: str,
    *,
    system: str | None,
    sync_branch: str,
    seed_sha: str,
    read_only: bool,
    start_ref: str | None = None,
    base_sha: str | None = None,
    turn_tag: str | None = None,
) -> str:
    body = f"系统要求：\n{system}\n\n任务：\n{task}" if system else task
    target_ref = f"refs/heads/{sync_branch}"
    fetch_ref = start_ref or target_ref
    diff_base = base_sha or seed_sha
    turn_line = f"[PulseLoop Turn ID: {turn_tag}]\n" if turn_tag else ""
    if read_only:
        diff_note = (
            f"   本轮改动基线提交为 `{diff_base}`（若缺少基线对象可执行 `git fetch --quiet origin {diff_base}`），"
            f"请结合 `git diff --name-only {diff_base}..{seed_sha}` 与 `git diff {diff_base}..{seed_sha}` 核对全部改动。\n"
            if diff_base != seed_sha
            else ""
        )
        header = (
            turn_line
            + "【Claude Code Cloud 只读审计同步协议（由 PulseLoop 宿主自动注入，必须严格遵守）】：\n"
            + "1. 本会话无人值守运行：严禁调用 `AskUserQuestion`，不要等待网页点击。\n"
            + f"2. 开始审查前，先执行：`git fetch --quiet origin {fetch_ref} && git checkout --detach --force {seed_sha}`，"
            + f"确认 `git rev-parse HEAD` 为 `{seed_sha}`。\n"
            + diff_note
            + "3. 检出完成后，**严禁修改、新建或删除任何文件，严禁执行 `git commit` 或 `git push`**；"
            + "仅作只读审查并按下方任务要求输出最终 JSON 结论。\n"
            + "---\n"
        )
        return header + body
    header = (
        turn_line
        + "【Claude Code Cloud 无人值守执行与回传协议（由 PulseLoop 宿主自动注入，必须严格遵守）】：\n"
        "1. 本会话无人值守运行：严禁调用 `AskUserQuestion`，不要等待网页点击。\n"
        "2. **对齐起始快照**：开始操作前，必须先执行：\n"
        f"   `git fetch --quiet origin {fetch_ref} && git checkout -B pl-claude-work {seed_sha}`\n"
        f"   确认 `git rev-parse HEAD` 等于 `{seed_sha}`。\n"
        "3. **执行任务**：按下方要求完成代码修改与自测。\n"
        "4. **提交并推送回远端工作分支（关键！未推送的改动宿主与下游审计者无法收到）**：\n"
        f"   若工作区相对 `{seed_sha}` 有任何文件增删改，结束本回合前必须执行：\n"
        f"   `git add -A && git -c user.name=\"PulseLoop Cloud\" -c user.email=\"pulseloop@local\" "
        f"commit -m \"pulseloop claude-cloud turn\" && git push -f origin HEAD:{target_ref}`\n"
        f"   确认推送退出码为 0，并在最终总结中另起一行附上 `PULSELOOP_CLOUD_COMMIT_SHA: <40位新HEAD提交SHA>`。"
        f"**严禁推送到 `main`/`master` 或除 `{target_ref}` 以外的任何分支！**\n"
        "5. 若遇到规则未覆盖且必须由上层裁定的阻塞分歧，不要强行推送，在本地提交进度后以 "
        '`{"cloud_status": "needs_decision", "question": "...", "options": [...]}` 结束本回合。\n'
        "---\n"
    )
    return header + body


async def _materialize_remote(
    ws: Path,
    sync_branch: str,
    seed_sha: str,
    *,
    reported_sha: str | None = None,
    initial_target_tip: str | None = None,
    on_warning=None,
) -> str:
    """传统桥接模式下把远端提交安全物化到本地工作树，不移动本地 HEAD，拒收 gitlink 并保护本地忽略目录。"""
    return await cloud_git.materialize_remote(
        ws,
        sync_branch,
        seed_sha,
        backend_name="claude-cloud",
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
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
        **_dir_identity(directory),
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


async def _bootstrap_session(
    binary: str,
    ws: Path,
    child_env: dict[str, str],
    prompt: str,
    *,
    model: str | None,
    effort: str | None,
    trust_workspace: bool,
    timeout: float,
    idle_timeout: float | None = None,
) -> tuple[str, str]:
    """在异步 PTY 中引导创建新的 Claude Cloud 会话，返回 (session_id, cleaned_output)。"""
    argv = [binary]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    argv += ["--disallowedTools", WEB_QUESTION_TOOL, "--cloud", prompt]

    loop = asyncio.get_running_loop()
    master, slave = os.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", PTY_ROWS, PTY_COLS, 0, 0))
        os.set_blocking(master, False)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(ws),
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
    raw_chunks: list[bytes] = []
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    buf_text = ""
    eof = False
    trust_handled = False
    untrusted_blocked = False
    timed_out = False
    idle_timed_out = False
    session_id: str | None = None
    started = time.monotonic()
    last_activity = started

    def on_readable() -> None:
        nonlocal eof, buf_text, last_activity
        while True:
            try:
                chunk = os.read(master, 65536)
            except BlockingIOError:
                return
            except OSError:
                eof = True
                return
            if not chunk:
                eof = True
                return
            raw_chunks.append(chunk)
            last_activity = time.monotonic()
            for query, reply in TERM_REPLIES:
                if query in chunk:
                    try:
                        os.write(master, reply)
                    except OSError:
                        pass
            buf_text += decoder.decode(chunk, final=False)

    loop.add_reader(master, on_readable)

    async def cleanup() -> None:
        try:
            # 清理前先排空 PTY 缓冲，防止尾段脚注丢失
            on_readable()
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
            on_readable()
        finally:
            try:
                os.close(master)
            except OSError:
                pass

    try:
        deadline = started + max(0.05, float(timeout))
        while True:
            now = time.monotonic()
            screen = _clean_tty(buf_text)
            if not trust_handled and "yes, i trust this folder" in screen.lower():
                if trust_workspace:
                    await asyncio.sleep(0.25)
                    try:
                        os.write(master, b"\x1b[B\r")
                    except OSError:
                        pass
                    trust_handled = True
                else:
                    untrusted_blocked = True
                    break

            # 流式阶段强制要求终止边界，防止分片截断过早锁定截断 ID
            m_url = SESSION_URL_DELIM_RE.search(screen)
            if m_url:
                session_id = m_url.group(2)
            else:
                m_id = SESSION_ID_DELIM_RE.search(screen)
                if m_id:
                    session_id = m_id.group(1)

            if session_id and ("resume with:" in screen.lower() or "claude.ai/code/" in screen.lower()):
                await asyncio.sleep(0.2)
                on_readable()
                break
            if proc.returncode is not None or eof:
                await asyncio.sleep(0.05)
                on_readable()
                break
            if now >= deadline:
                timed_out = True
                break
            if idle_timeout is not None and (now - last_activity) >= idle_timeout:
                idle_timed_out = True
                break
            await asyncio.sleep(0.05)
    finally:
        # 回收循环防二次取消跳过进程组回收与 PTY FD 关闭
        cleanup_task = asyncio.ensure_future(cleanup())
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

    decoder.decode(b"", final=True)
    raw_text = b"".join(raw_chunks).decode("utf-8", errors="replace")
    final_screen = _clean_tty(raw_text)
    # 排空 PTY 后以最终完整脚注覆盖 session_id，彻底避免分片截断锁死过短 ID
    final_sid = _extract_final_session_id(final_screen)
    if final_sid:
        session_id = final_sid

    if untrusted_blocked:
        raise RuntimeFailure(
            "provider_error",
            "claude-cloud 遇到工作目录信任提示（workspace_untrusted）；"
            "仅在用户授权仓库上设置 PULSELOOP_CLAUDE_CLOUD_TRUST_WORKSPACE=1 后重试",
        )
    if not session_id:
        classified = _classify_failure(final_screen)
        if classified is not None:
            raise classified
        if timed_out:
            raise RuntimeFailure("timeout", f"claude-cloud 创建云端会话超时（{timeout:g}s）")
        if idle_timed_out:
            raise RuntimeFailure("timeout", f"claude-cloud 创建云端会话超过空闲时限（{idle_timeout:g}s）")
        raise RuntimeFailure(
            "provider_error",
            f"claude-cloud 创建云端会话失败（exit={proc.returncode}）：{final_screen.strip()[-400:]}",
        )
    return session_id, final_screen


def _probe_error_result(raw: str, *, usage: dict | None = None, model: str = "") -> dict:
    return {
        "state": "probe_error",
        "turn_id": "",
        "summary": "",
        "commit_sha": "",
        "question": "",
        "usage": usage or {},
        "model": model,
        "raw": raw,
    }


def _parse_probe_payload(raw_stdout: str, *, read_only: bool = False) -> dict:
    """解析 `claude --teleport ... --output-format json` 的外层信封与内层状态 JSON。

    - 先校验外层信封状态：`is_error=True` 或错误子类型绝不得落入 `completed`；
    - 损坏 JSON 或未知 `state`（如 `pending`）归类为 `probe_error`，不误判为 `completed`。
    """
    text = (raw_stdout or "").strip()
    if not text:
        return _probe_error_result("")

    usage: dict = {}
    model = ""
    inner_text = text

    try:
        env_obj = json.loads(text)
    except ValueError:
        classified = _classify_failure(text)
        if classified is not None:
            raise classified
        return _probe_error_result(text)

    if not isinstance(env_obj, dict):
        return _probe_error_result(text)

    if (
        env_obj.get("is_error") is True
        or env_obj.get("type") == "error"
        or env_obj.get("subtype") in ("error", "error_during_execution", "error_max_turns")
    ):
        err_text = text_of(env_obj.get("result")) or text_of(env_obj.get("error")) or text
        classified = _classify_failure(err_text + "\n" + text)
        if classified is not None:
            raise classified
        return _probe_error_result(err_text)

    if "result" in env_obj or env_obj.get("type") == "result":
        inner_text = text_of(env_obj.get("result"))
        add_usage(usage, env_obj.get("usage"), USAGE_KEYS)
        cost = env_obj.get("total_cost_usd")
        if usable_number(cost):
            usage["cost"] = cost
            usage["currency"] = "USD"
        if isinstance(env_obj.get("model"), str):
            model = env_obj["model"]
    else:
        # 若调用方直接返回内层 JSON 对象（无外层信封）
        inner_text = text

    parsed = None
    cleaned = inner_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", cleaned).strip()
    if cleaned:
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start != -1 and end > start:
                try:
                    obj = json.loads(cleaned[start : end + 1])
                    if isinstance(obj, dict):
                        parsed = obj
                except ValueError:
                    pass

    if not isinstance(parsed, dict):
        classified = _classify_failure(inner_text)
        if classified is not None:
            raise classified
        return _probe_error_result(inner_text, usage=usage, model=model)

    state = parsed.get("state")
    if state in ("still_working", "completed", "needs_decision"):
        return {
            "state": state,
            "turn_id": text_of(parsed.get("turn_id")).strip(),
            "summary": text_of(parsed.get("summary")),
            "commit_sha": text_of(parsed.get("commit_sha")).strip(),
            "question": text_of(parsed.get("question")),
            "usage": usage,
            "model": model,
            "raw": inner_text,
        }
    if parsed.get("cloud_status") == "needs_decision":
        return {
            "state": "needs_decision",
            "turn_id": text_of(parsed.get("turn_id")).strip(),
            "summary": inner_text,
            "commit_sha": "",
            "question": text_of(parsed.get("question")),
            "usage": usage,
            "model": model,
            "raw": inner_text,
        }
    if read_only and "state" not in parsed and "verdict" in parsed:
        return {
            "state": "completed",
            "turn_id": text_of(parsed.get("turn_id")).strip(),
            "summary": json.dumps(parsed, ensure_ascii=False),
            "commit_sha": "",
            "question": "",
            "usage": usage,
            "model": model,
            "raw": inner_text,
        }
    # 未知 state（如 pending/running）或非协议结构：一律归为 probe_error，绝不误判为 completed
    return _probe_error_result(inner_text, usage=usage, model=model)


async def _probe_teleport(
    binary: str,
    session_id: str,
    ws: Path,
    child_env: dict[str, str],
    *,
    read_only: bool,
    turn_tag: str,
    probe_model: str,
    timeout: float,
) -> dict:
    probe_prompt = _readonly_probe_prompt(turn_tag) if read_only else _write_probe_prompt(turn_tag)
    argv = [binary]
    if probe_model:
        argv += ["--model", probe_model]
    argv += [
        "--teleport",
        session_id,
        "--no-session-persistence",
        "--tools",
        "",
        "--output-format",
        "json",
        "-p",
        probe_prompt,
    ]
    bounded = min(TELEPORT_TIMEOUT, max(0.1, float(timeout)))
    proc = await run_process(argv, ws, env=child_env, timeout=bounded)
    if proc.timed_out or proc.idle_timed_out or proc.killed or proc.exit_code != 0:
        combined = "\n".join(x for x in (proc.stdout, proc.stderr) if x)
        classified = _classify_failure(combined)
        if classified is not None:
            raise classified
        return _probe_error_result(combined)
    return _parse_probe_payload(proc.stdout, read_only=read_only)


def _jitter(seconds: float) -> float:
    if seconds < 5.0:
        return seconds
    return seconds * random.uniform(1.0 - JITTER_RATIO, 1.0 + JITTER_RATIO)


def _extract_probe_reported_sha(probe: dict) -> str | None:
    """仅从当前回合已核验的探查结果（commit_sha 字段与最终 summary）提取提交 SHA，不扫 raw 历史流。"""
    raw_sha = (probe.get("commit_sha") or "").strip().lower()
    field_sha = raw_sha if cloud_git.SHA40_RE.match(raw_sha) else None
    summary_sha = cloud_git.extract_reported_commit_sha(probe.get("summary") or "")
    if field_sha and summary_sha and field_sha != summary_sha:
        raise RuntimeFailure(
            "provider_error",
            f"claude-cloud 探查返回 commit_sha ({field_sha}) 与摘要提交 SHA ({summary_sha}) 冲突，拒绝交付",
        )
    return field_sha or summary_sha


class ClaudeCloudBackend:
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
        """claude --cloud 支持四档统一强度（low/medium/high/max）。"""
        return EFFORTS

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
            raise RuntimeFailure("backend_error", "claude-cloud 不支持无工具模式（no_tools）")
        if not network:
            raise RuntimeFailure("backend_error", "claude-cloud 需要 boundary.network=true 以连接云端并同步 origin 分支")
        if effort is not None and effort not in EFFORTS:
            raise RuntimeFailure("backend_error", f"claude-cloud 不支持 effort={effort}；可选 {'/'.join(EFFORTS)}")

        if os.environ.get("PULSELOOP_CLAUDE_CLOUD"):
            binary = find_binary(
                "PULSELOOP_CLAUDE_CLOUD", "claude", "找不到 claude；安装 Claude Code 或设置 PULSELOOP_CLAUDE_CLOUD"
            )
        else:
            binary = find_binary(
                "PULSELOOP_CLAUDE", "claude", "找不到 claude；安装 Claude Code 或设置 PULSELOOP_CLAUDE_CLOUD"
            )

        ws = Path(cwd)
        relay = cloud_git.cloud_relay_enabled(env, cloud_relay) or (cloud_git.normalize_remote_ref(remote_ref) is not None)
        trust_ws = _trust_workspace_enabled(env)
        child_env = _scrub_env(env)
        started = time.monotonic()
        total_limit = max(0.05, float(timeout))
        deadline = started + total_limit
        idle_limit = float(idle_timeout) if (idle_timeout is not None and float(idle_timeout) > 0) else None

        async def emit(event):
            if on_event:
                value = on_event(event)
                if inspect.isawaitable(value):
                    await value

        start = await cloud_git.prepare_cloud_start(
            ws,
            backend_name="claude-cloud",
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
        materialized = False
        preserve_remote = ephemeral_branch is None
        verified_delete_sha: str | None = seed_sha
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        usage: dict = {}
        returned_session = session_id or ""
        actual_model = model or ""

        async def check_remote_pushed() -> str | None:
            rem = deadline - time.monotonic()
            q = await cloud_git.query_remote_branch(
                ws,
                sync_branch,
                stage=f"claude-cloud 查询远端分支 {sync_branch}",
                attempts=1,
                backoffs=(),
                timeout=max(1.0, min(60.0, rem)) if rem > 0 else 10.0,
            )
            if q.status == "exists" and cloud_git.is_new_commit(
                q.sha, seed_sha=seed_sha, initial_target_tip=initial_target_tip
            ):
                return q.sha
            return None

        try:
            turn_tag = f"pl-turn-{uuid.uuid4().hex[:8]}"
            is_resume = bool(returned_session)
            probe_model = _probe_model(env)
            prompt = _build_cloud_prompt(
                task,
                system=system,
                sync_branch=sync_branch,
                seed_sha=seed_sha,
                read_only=read_only,
                start_ref=start_ref,
                base_sha=base_sha,
                turn_tag=turn_tag,
            )

            # 1) 创建或续接云端会话（与后续探查/轮询共享单调 deadline）
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise RuntimeFailure("timeout", f"claude-cloud 超过总时限 {timeout}s")

            if returned_session:
                argv = [binary, "--disallowedTools", WEB_QUESTION_TOOL, "--cloud", returned_session, "-p", prompt]
                stage_timeout = min(BOOTSTRAP_TIMEOUT, rem)
                stage_idle = min(idle_limit, stage_timeout) if idle_limit is not None else None
                proc = await run_process(
                    argv,
                    ws,
                    env=child_env,
                    timeout=max(0.05, stage_timeout),
                    idle_timeout=stage_idle,
                )
                stdout_parts.append(proc.stdout)
                stderr_parts.append(proc.stderr)
                if proc.timed_out or proc.idle_timed_out:
                    label = "空闲时限" if proc.idle_timed_out else "总时限"
                    raise RuntimeFailure("timeout", f"claude-cloud 续接会话超过{label}")
                if proc.exit_code != 0 or proc.killed:
                    classified = _classify_failure(proc.stdout + "\n" + proc.stderr)
                    if classified is not None:
                        raise classified
                    check_process(proc, "backend_error")
            else:
                stage_timeout = min(BOOTSTRAP_TIMEOUT, rem)
                stage_idle = min(idle_limit, stage_timeout) if idle_limit is not None else None
                returned_session, boot_screen = await _bootstrap_session(
                    binary,
                    ws,
                    child_env,
                    prompt,
                    model=model,
                    effort=effort,
                    trust_workspace=trust_ws,
                    timeout=stage_timeout,
                    idle_timeout=stage_idle,
                )
                stdout_parts.append(boot_screen)

            await emit({"type": "session", "session_id": returned_session})

            # 2) 按只读 / 写模式等待云端回合完成（共享单调 deadline 并落实 idle_timeout）
            summary = ""
            pushed_sha: str | None = None
            reported_sha: str | None = None
            still_streak = 0
            probe_failures = 0
            last_progress = time.monotonic()

            def _turn_id_mismatched(probe: dict) -> bool:
                tid = probe.get("turn_id") or ""
                if tid and tid != turn_tag:
                    return True
                if is_resume and tid != turn_tag:
                    return True
                return False

            if read_only:
                next_probe = time.monotonic() + READONLY_INSPECT_AFTER
                while True:
                    now = time.monotonic()
                    idle_deadline = (last_progress + idle_limit) if idle_limit is not None else float("inf")
                    effective_deadline = min(deadline, idle_deadline)
                    if now >= deadline:
                        raise RuntimeFailure("timeout", f"claude-cloud 只读审计超过总时限 {timeout}s")
                    if now >= idle_deadline:
                        raise RuntimeFailure("timeout", f"claude-cloud 只读审计超过空闲时限 {idle_timeout}s")

                    wait_s = max(0.0, min(next_probe, effective_deadline) - now)
                    if wait_s > 0:
                        await asyncio.sleep(wait_s)
                    now = time.monotonic()
                    if now >= deadline:
                        raise RuntimeFailure("timeout", f"claude-cloud 只读审计超过总时限 {timeout}s")
                    if now >= idle_deadline:
                        raise RuntimeFailure("timeout", f"claude-cloud 只读审计超过空闲时限 {idle_timeout}s")

                    probe = await _probe_teleport(
                        binary,
                        returned_session,
                        ws,
                        child_env,
                        read_only=True,
                        turn_tag=turn_tag,
                        probe_model=probe_model,
                        timeout=effective_deadline - now,
                    )
                    if probe["raw"]:
                        stdout_parts.append(probe["raw"])
                    if probe["usage"]:
                        usage.update(probe["usage"])

                    if probe["state"] == "probe_error":
                        probe_failures += 1
                        if probe_failures >= 3:
                            raise RuntimeFailure(
                                "provider_error",
                                f"claude-cloud 连续 3 次 --teleport 只读探查失败：{probe['raw'][-300:]}",
                            )
                    else:
                        # 收到有效结构化探查响应即清零连续失败计数
                        probe_failures = 0
                        if probe["state"] == "completed" and probe["summary"]:
                            if not _turn_id_mismatched(probe):
                                summary = probe["summary"]
                                break
                            # 旧 Turn ID 回复整份丢弃，继续等待当前回合
                            still_streak += 1
                        else:
                            still_streak += 1
                    backoff = READONLY_INSPECT_INTERVAL * min(4.0, 1.5 ** still_streak)
                    next_probe = time.monotonic() + _jitter(backoff)
            else:
                next_git = time.monotonic() + _jitter(GIT_POLL_INTERVAL)
                next_inspect = time.monotonic() + INSPECT_AFTER
                while True:
                    now = time.monotonic()
                    idle_deadline = (last_progress + idle_limit) if idle_limit is not None else float("inf")
                    effective_deadline = min(deadline, idle_deadline)
                    if now >= deadline or now >= idle_deadline:
                        # 超时/空闲超时前最后复核一次远端是否已推送，避免丢失云端成果
                        pushed_sha = await check_remote_pushed()
                        kind_label = "总时限" if now >= deadline else "空闲时限"
                        limit_val = timeout if now >= deadline else idle_timeout
                        if pushed_sha:
                            await emit({
                                "type": "warning",
                                "message": f"claude-cloud 触发{kind_label}，但远端分支 {sync_branch} 已收到新提交 {pushed_sha}，已自动收件恢复",
                            })
                            summary = f"claude-cloud 触发{kind_label}前已推送提交 {pushed_sha}，宿主已自动收件恢复。"
                            break
                        raise RuntimeFailure("timeout", f"claude-cloud 超过{kind_label} {limit_val}s")

                    target_t = min(next_git, next_inspect, effective_deadline)
                    if target_t > now:
                        await asyncio.sleep(target_t - now)
                    now = time.monotonic()

                    if now >= deadline or now >= idle_deadline:
                        continue

                    if now >= next_git:
                        next_git = now + _jitter(GIT_POLL_INTERVAL)
                        pushed_sha = await check_remote_pushed()
                        if pushed_sha:
                            # ls-remote 已确认远端推送成功：零 --teleport 探查直接收件，避免白烧上下文缓存写入额度
                            summary = f"claude-cloud 已完成并推送提交 {pushed_sha}（分支 refs/heads/{sync_branch}）。"
                            break

                    if now >= next_inspect:
                        probe = await _probe_teleport(
                            binary,
                            returned_session,
                            ws,
                            child_env,
                            read_only=False,
                            turn_tag=turn_tag,
                            probe_model=probe_model,
                            timeout=effective_deadline - now,
                        )
                        if probe["raw"]:
                            stdout_parts.append(probe["raw"])
                        if probe["usage"]:
                            usage.update(probe["usage"])

                        if probe["state"] == "probe_error":
                            probe_failures += 1
                            if probe_failures >= 3:
                                await emit({
                                    "type": "warning",
                                    "message": "claude-cloud --teleport 连续失败 3 次，继续通过 ls-remote 监测远端分支",
                                })
                        else:
                            # 收到有效结构化响应（含 still_working）即清零连续探查失败计数
                            probe_failures = 0
                            if probe["state"] in ("completed", "needs_decision") and _turn_id_mismatched(probe):
                                # 强制先核验 Turn ID：旧 Turn ID 整份回复（含 summary 与 commit_sha）全部丢弃！
                                still_streak += 1
                                pushed_sha = await check_remote_pushed()
                                if pushed_sha:
                                    summary = f"claude-cloud 已完成并推送提交 {pushed_sha}（分支 refs/heads/{sync_branch}）。"
                                    break
                            elif probe["state"] == "needs_decision":
                                pushed_sha = await check_remote_pushed()
                                if pushed_sha:
                                    summary = probe["summary"] or f"claude-cloud 已推送提交 {pushed_sha}。"
                                    break
                                q = probe["question"] or probe["summary"][:300]
                                raise RuntimeFailure(
                                    "backend_error",
                                    f"claude-cloud 请求上层裁定（session={returned_session}）：{q}",
                                )
                            elif probe["state"] == "completed":
                                reported_sha = _extract_probe_reported_sha(probe)
                                pushed_sha = await check_remote_pushed()
                                summary = probe["summary"] or (
                                    f"claude-cloud 已推送提交 {pushed_sha}。"
                                    if pushed_sha
                                    else "claude-cloud 已结束回合（未检测到远端新提交）。"
                                )
                                break
                            else:
                                # still_working
                                still_streak += 1
                        backoff = INSPECT_INTERVAL * min(4.0, 1.5 ** still_streak)
                        next_inspect = time.monotonic() + _jitter(backoff)

            # 3) 写模式收尾：纯云端接力走统一三态校验，传统桥接模式安全物化到本地
            out_ref = None
            if not read_only:
                if relay:
                    if pushed_sha and not reported_sha:
                        commit_sha = pushed_sha
                    else:
                        commit_sha = await cloud_git.resolve_relay_commit(
                            ws,
                            sync_branch,
                            seed_sha=seed_sha,
                            initial_target_tip=initial_target_tip,
                            reported_sha=reported_sha,
                            backend_name="claude-cloud",
                            pre_checked_sha=pushed_sha,
                            on_warning=emit,
                        )
                    out_ref = {
                        "origin": origin,
                        "branch": sync_branch,
                        "base_sha": base_sha,
                        "commit_sha": commit_sha,
                    }
                else:
                    try:
                        verified_delete_sha = await _materialize_remote(
                            ws,
                            sync_branch,
                            seed_sha,
                            reported_sha=reported_sha,
                            initial_target_tip=initial_target_tip,
                            on_warning=emit,
                        )
                        materialized = True
                    except BaseException as exc:
                        if not cloud_git.is_rejected_remote_tree(exc):
                            preserve_remote = True
                        raise

            if actual_model:
                await emit({"type": "model", "model": actual_model})
            elapsed = time.monotonic() - started
            return BackendResult(
                returned_session,
                summary,
                {**usage, "seconds": elapsed},
                0,
                stdout="\n".join(stdout_parts),
                stderr="\n".join(stderr_parts),
                model=actual_model,
                remote_ref=out_ref,
            )
        except BaseException as exc:
            if cloud_git.is_rejected_remote_tree(exc):
                rej_sha = cloud_git.verified_rejected_sha(exc)
                if rej_sha:
                    verified_delete_sha = rej_sha
            elif ephemeral_branch and not read_only and not materialized and not preserve_remote:
                q = await cloud_git.query_remote_branch(ws, ephemeral_branch)
                if q.status == "error":
                    preserve_remote = True
                    await emit({
                        "type": "warning",
                        "message": (
                            f"claude-cloud 异常中断且查询远端临时分支 refs/heads/{ephemeral_branch} 失败，"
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
                            f"claude-cloud 异常中断，但远端同步分支 refs/heads/{ephemeral_branch} 已有未物化的新提交 "
                            f"{q.sha}，已保留该远端分支以防丢失"
                        ),
                    })
                elif q.status == "exists":
                    verified_delete_sha = q.sha
                elif q.status == "missing":
                    preserve_remote = True
            if not getattr(exc, "stdout", ""):
                exc.stdout = "\n".join(stdout_parts)
            if not hasattr(exc, "stderr"):
                exc.stderr = "\n".join(stderr_parts)
            raise
        finally:
            if ephemeral_branch and not preserve_remote:
                await cloud_git.delete_remote_branch(
                    ws, ephemeral_branch, expected_sha=verified_delete_sha, on_warning=emit
                )

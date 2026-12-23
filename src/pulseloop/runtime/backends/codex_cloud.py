"""OpenAI Codex Cloud 远程容器适配（codex-cli 0.177.3：codex exec --cloud --json / codex exec resume --cloud --json）。

协议以 2026-12-11 真机核验为准（docs/decisions/2026-12-11-codex-cloud-backend.md）：
- 官方无头命令：新会话 `codex exec --cloud --json --ignore-user-config -C <cwd> [-m <model>] [--env <id>] <task>`，
  续接 `codex exec resume --cloud --json --ignore-user-config <thread_id> <task>`（云端不支持 `fork`，续接沿用原线程环境与型号，
  不能再传 `-m` 或 `-C`）。走用户本机 ChatGPT 订阅登录态（适配器零 `~/.codex/` 凭据读写）。
- 云端拒绝本地 `-s`/`-a`/`--profile`/`--worktree`/`--ignore-rules`/`--disable` 与 `-c model_reasoning_effort` 覆盖，故不支持
  `effort`（收到即 `backend_error`）与 `no_tools`（`no_tools_capable: false`），且要求 `boundary.network=true`。
- 双向 Git 快照桥接（零本地 HEAD/index 污染）：
  1) 起跑前核对 `cwd` 配有 `origin` 远端，用 `workspace.tree_hash(cwd)` 取当前工作树精确快照（不碰本地暂存区与 HEAD），
     若与 `HEAD^{tree}` 不同则以 `commit-tree` 造悬空快照提交 `seed_sha`，推送到一次性远端分支
     `refs/heads/pl-codex-cloud/<nonce>`；
  2) 云端容器默认壳层为只读沙盒，写操作走内置 `sandbox_permissions="require_escalated"` 由服务端 `auto_review` 零点击放行；
     写模式提示词要求云端先检出 `<sync_branch>`（核对 `seed_sha`），完成后提交并推送回同一根一次性分支；只读模式（`judge`）
     只检出该快照做只读审查，严禁修改文件或推送，宿主收尾也不拉回任何改动；
  3) 写模式收尾 `git fetch origin refs/heads/pl-codex-cloud/<nonce>`，拒收子模块/gitlink（`160000`）并保护本地忽略目录，
     把远端树物化到本地 `cwd` 而不移动本地 `HEAD`，交由内核边界守卫照常核对 `write_paths`/`forbid_paths`；
  4) `finally` 使用 `--force-with-lease` 安全删除远端 `refs/heads/pl-codex-cloud/<nonce>`，远端有新推进或查询异常时保守保留。
- 断流自愈：区分线程已存在与本轮请求已被受理；`ACTIVE_TURN` 明确拒绝后重连必须重发原任务与 `retry_note`，
  已受理后断流再使用续接提示词重连。
"""
import asyncio
import inspect
import json
import os
from pathlib import Path
import re
import time
import uuid

from pulseloop.kernel.events import digest
from . import cloud_git
from .base import BackendResult, add_usage, find_binary, strip_ansi, task_argv, text_of, usage_warning
from .codex import USAGE_KEYS
from .. import workspace
from ..supervisor import run_process
from ..support import RuntimeFailure, check_process

SYNC_PREFIX = "pl-codex-cloud/"
RESTORE_ROUNDS = 4
RECONNECT_BACKOFFS = (3.0, 6.0, 10.0, 15.0)
ACTIVE_TURN_BACKOFFS = (5.0, 10.0, 15.0, 20.0, 30.0)
MAX_RECONNECTS = 12
STREAM_DISCONNECTED = re.compile(
    r"Cloud stream ended|app-server stream disconnected|stream disconnected before completion"
    r"|responseStreamDisconnected",
    re.I,
)
ACTIVE_TURN = re.compile(r"already has an active turn|The thread already has an active turn", re.I)
QUOTA_TEXT = re.compile(
    r"usageLimitExceeded|sessionBudgetExceeded|apiKeySpendLimitExceeded|projectSpendLimitExceeded"
    r"|organizationSpendLimitExceeded|rateLimitExceeded|RESOURCE_EXHAUSTED|insufficient[_ ]quota"
    r"|quota (?:exceeded|exhausted)|exhausted your.*quota|usage limit|rate[ -]limit(?:ed| exceeded)",
    re.I,
)
QUOTA_429 = re.compile(r"(?<!\d)429(?!\d)")
QUOTA_429_WORDS = re.compile(r"quota|rate limit|too many requests|exhausted|usage limit", re.I)
AUTH_TEXT = re.compile(
    r"ChatGPT authentication required|Authentication is unavailable|not logged in|authentication required"
    r"|not authenticated|\bunauthorized\b|UNAUTHENTICATED|run `?codex login`?",
    re.I,
)


def _classify_failure(combined: str) -> tuple[str, str] | None:
    clean = strip_ansi(combined)
    if QUOTA_TEXT.search(clean) or (QUOTA_429.search(clean) and QUOTA_429_WORDS.search(clean)):
        return "quota_exhausted", f"codex-cloud 额度或速率受限：{clean.strip()[-400:]}"
    if AUTH_TEXT.search(clean):
        return "provider_error", f"codex-cloud 未登录或认证失效（请运行 `codex login`）：{clean.strip()[-400:]}"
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
) -> str:
    body = f"系统要求：\n{system}\n\n任务：\n{task}" if system else task
    target_ref = f"refs/heads/{sync_branch}"
    fetch_ref = start_ref or target_ref
    diff_base = base_sha or seed_sha
    if read_only:
        diff_note = (
            f"   本轮改动基线提交为 `{diff_base}`（若缺少基线对象可执行 `git fetch --quiet origin {diff_base}`），"
            f"请结合 `git diff --name-only {diff_base}..{seed_sha}` 与 `git diff {diff_base}..{seed_sha}` 核对全部改动。\n"
            if diff_base != seed_sha
            else ""
        )
        header = (
            "【Codex Cloud 只读审计同步协议（由 PulseLoop 宿主自动注入，必须严格遵守）】：\n"
            f"1. 开始审查前，先用一次带提权（`sandbox_permissions=\"require_escalated\"`，justification 为检出待审快照）"
            f"的 shell 命令执行：\n"
            f"   `git fetch --quiet origin {fetch_ref} && git checkout --detach --force {seed_sha}`\n"
            f"   并确认 `git rev-parse HEAD` 为 `{seed_sha}`。\n"
            + diff_note
            + "2. 检出完成后，**严禁修改、新建或删除任何文件，严禁执行 `git commit` 或 `git push`，"
            "严禁调用 `request_user_input_async`**；仅作只读审查并按任务要求输出最终回答。\n"
            "---\n"
        )
        return header + body
    header = (
        "【Codex Cloud 容器执行与回传协议（由 PulseLoop 宿主自动注入，必须严格遵守）】：\n"
        "1. 你运行在 OpenAI Codex Cloud 远程 Linux 容器中。默认 shell 为只读沙盒；凡涉及 `git fetch/checkout/add/commit/push`、"
        "写文件、构建或运行测试需要写磁盘时，必须在 shell 工具调用中开启提权（`sandbox_permissions=\"require_escalated\"` 并附简要 "
        "`justification`），由服务端 `auto_review` 自动放行；**严禁调用 `request_user_input_async` 向用户发起交互提问**。\n"
        "2. **对齐起始工作树快照**：开始操作前，必须先执行：\n"
        f"   `git fetch --quiet origin {fetch_ref} && git checkout -B pl-codex-work {seed_sha}`\n"
        f"   确认 `git rev-parse HEAD` 等于 `{seed_sha}`。\n"
        "3. **执行任务**：按下方要求完成代码修改与自测。\n"
        "4. **提交并推送回远端工作分支（关键！未推送的改动宿主与下游审计者无法收到）**：\n"
        f"   结束本回合前，若工作区相对 `{seed_sha}` 有任何文件增删改，必须同步执行：\n"
        f"   `git add -A && git -c user.name=\"PulseLoop Cloud\" -c user.email=\"pulseloop@local\" "
        f"commit -m \"pulseloop codex-cloud turn\" && git push -f origin HEAD:{target_ref}`\n"
        f"   确认推送成功（退出码 0），并在最终总结中另起一行附上 `PULSELOOP_CLOUD_COMMIT_SHA: <40位新HEAD提交SHA>`。"
        f"**严禁推送到 `main`/`master` 或除 `{target_ref}` 以外的任何分支！**\n"
        "---\n"
    )
    return header + body


def _reconnect_prompt(sync_branch: str, seed_sha: str, *, read_only: bool) -> str:
    if read_only:
        return "刚才流连接中断。请不要修改任何文件或执行 git push，直接完成刚才的只读审查并输出最终结论。"
    ref = f"refs/heads/{sync_branch}"
    return (
        f"刚才流连接中断。请继续完成当前任务；若已完成修改与自测，请确保所有相对于 `{seed_sha}` 的改动均已通过提权 shell "
        f"提交并推送到 `origin HEAD:{ref}`（严禁推向其它分支），然后输出最终总结。"
    )


def _retry_unaccepted_prompt(initial_prompt: str, *, reason: str) -> str:
    """本轮请求尚未被远端线程受理（如 ACTIVE_TURN 明确拒绝）时，重连必须带 retry_note 重发完整原任务。"""
    retry_note = (
        f"【重连重试说明（retry_note）】：上一次提交本回合请求因“{reason}”未能被远端线程受理，"
        "请勿跳过本轮目标，务必严格按下方原始任务与同步协议完整执行：\n\n"
    )
    return retry_note + initial_prompt


async def _prepare_seed(ws: Path) -> tuple[str, str]:
    """校验 origin 远端，为当前工作树生成精确快照提交（不改本地 HEAD 与暂存区）并推送到一次性远端分支。"""
    try:
        origin = cloud_git.sanitize_origin_url((await workspace.git(ws, "remote", "get-url", "origin")).strip())
    except workspace.RuntimeFailure as exc:
        raise RuntimeFailure("provider_error", "codex-cloud 需要目标仓库配置 GitHub origin 远端") from exc
    if not origin:
        raise RuntimeFailure("provider_error", "codex-cloud 需要目标仓库配置非空的 origin 远端")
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
            ws, "commit-tree", current_tree, "-p", head_sha, "-m", "pulseloop codex-cloud seed", env=git_cfg
        )
    sync_branch = f"{SYNC_PREFIX}{uuid.uuid4().hex[:12]}"
    push_env = {**workspace.git_env(), "GIT_TERMINAL_PROMPT": "0"}
    await workspace.git(ws, "push", "--quiet", "origin", f"{seed_sha}:refs/heads/{sync_branch}", env=push_env)
    return sync_branch, seed_sha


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
    """拉取远端同步分支：核对冲突并拒收 gitlink/忽略目录冲突后安全物化到本地工作树，不移动本地 HEAD。"""
    return await cloud_git.materialize_remote(
        ws,
        sync_branch,
        seed_sha,
        backend_name="codex-cloud",
        reported_sha=reported_sha,
        initial_target_tip=initial_target_tip,
        on_warning=on_warning,
    )


class CodexCloudBackend:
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
        """codex exec --cloud 拒绝本地 model_reasoning_effort 覆盖，推理强度由云端环境托管。"""
        return ()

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
            raise RuntimeFailure("backend_error", "codex-cloud 不支持无工具模式（no_tools）")
        if effort is not None:
            raise RuntimeFailure("backend_error", f"codex-cloud 由云端环境托管推理强度，不支持本地 effort={effort!r}")
        if not network:
            raise RuntimeFailure("backend_error", "codex-cloud 需要 boundary.network=true 以连接云端并同步 origin 分支")

        if os.environ.get("PULSELOOP_CODEX_CLOUD"):
            binary = find_binary(
                "PULSELOOP_CODEX_CLOUD", "codex", "找不到 codex；npm install -g @openai/codex 或设置 PULSELOOP_CODEX_CLOUD"
            )
        else:
            binary = find_binary(
                "PULSELOOP_CODEX", "codex", "找不到 codex；npm install -g @openai/codex 或设置 PULSELOOP_CODEX_CLOUD"
            )

        ws = Path(cwd)
        cloud_env = (env or {}).get("PULSELOOP_CODEX_CLOUD_ENV") or os.environ.get("PULSELOOP_CODEX_CLOUD_ENV")
        relay = cloud_git.cloud_relay_enabled(env, cloud_relay) or (cloud_git.normalize_remote_ref(remote_ref) is not None)
        deadline = time.monotonic() + timeout
        started = time.monotonic()

        async def emit(event):
            if on_event:
                value = on_event(event)
                if inspect.isawaitable(value):
                    await value

        start = await cloud_git.prepare_cloud_start(
            ws,
            backend_name="codex-cloud",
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
        all_stdout: list[str] = []
        all_stderr: list[str] = []
        usage: dict = {}
        summary: list[str] = []
        returned_session: str | None = session_id
        errors: list[str] = []
        noise: list[str] = []

        try:
            initial_prompt = _build_cloud_prompt(
                task,
                system=system,
                sync_branch=sync_branch,
                seed_sha=seed_sha,
                read_only=read_only,
                start_ref=start_ref,
                base_sha=base_sha,
            )
            prompt = initial_prompt
            current_session = session_id
            # 区分“线程已存在（returned_session）”与“本轮请求已被受理（turn_accepted）”
            turn_accepted = False
            reconnects = 0
            active_turn_polls = 0

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeFailure("timeout", f"codex-cloud 超过总时限 {timeout}s")

                tail, stdin_text = task_argv(prompt)
                if current_session:
                    # Cloud resume 沿用线程已保存的云端环境与型号，不能再传 -m / -C / --env。
                    argv = [binary, "exec", "resume", "--cloud", "--json", "--ignore-user-config", current_session, *tail]
                else:
                    argv = [binary, "exec", "--cloud", "--json", "--ignore-user-config", "-C", str(ws)]
                    if cloud_env:
                        argv += ["--env", cloud_env]
                    if model:
                        argv += ["-m", model]
                    argv += tail

                saw_turn_started = False
                saw_phase_field = False
                final_answers: list[str] = []
                unphased_messages: list[str] = []
                saw_completed = False
                turn_failed = False
                attempt_errors: list[str] = []

                async def line(stream, text):
                    nonlocal returned_session, saw_turn_started, saw_phase_field, saw_completed, turn_failed
                    if stream != "stdout" or not text.strip():
                        return
                    try:
                        event = json.loads(text)
                        if not isinstance(event, dict) or "type" not in event:
                            raise ValueError("缺 type")
                    except (ValueError, TypeError):
                        noise.append(text)
                        return
                    kind = event["type"]
                    if kind == "thread.started":
                        tid = event.get("thread_id")
                        if isinstance(tid, str) and tid:
                            returned_session = tid
                            await emit({"type": "session", "session_id": returned_session})
                    elif kind in ("turn.started", "item.started"):
                        saw_turn_started = True
                    elif kind == "turn.completed":
                        saw_turn_started = True
                        saw_completed = True
                        fresh: dict = {}
                        dropped = add_usage(fresh, event.get("usage"), USAGE_KEYS)
                        if dropped:
                            await emit(usage_warning("codex-cloud", dropped))
                        for key, value in fresh.items():
                            usage[key] = usage.get(key, 0) + value
                        if fresh:
                            usage["total_tokens"] = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
                            await emit({"type": "usage", "usage": dict(usage)})
                    elif kind == "item.completed":
                        saw_turn_started = True
                        item = event.get("item")
                        if isinstance(item, dict) and item.get("type") == "agent_message":
                            msg_text = text_of(item.get("text"))
                            phase_raw = item.get("phase")
                            phase = phase_raw.strip() if isinstance(phase_raw, str) else ""
                            if phase:
                                saw_phase_field = True
                                if phase == "final_answer" and msg_text.strip():
                                    final_answers.append(msg_text)
                            else:
                                if msg_text.strip():
                                    unphased_messages.append(msg_text)
                    elif kind == "turn.failed":
                        turn_failed = True
                        err = event.get("error")
                        if isinstance(err, dict) and err.get("message"):
                            attempt_errors.append(text_of(err.get("message")))
                    elif kind == "error":
                        attempt_errors.append(text_of(event.get("message")))
                    await emit({k: v for k, v in event.items() if k != "usage"})

                proc = await run_process(
                    argv,
                    ws,
                    env=env,
                    timeout=max(1.0, remaining),
                    idle_timeout=min(idle_timeout, max(1.0, remaining)),
                    on_line=line,
                    stdin_text=stdin_text,
                )
                all_stdout.append(proc.stdout)
                all_stderr.append(proc.stderr)
                errors.extend(attempt_errors)

                # N17：流中存在 phase 字段时要求非空 final_answer，绝不把 commentary 或空正文当最终回答
                if saw_phase_field:
                    saw_message = bool(final_answers)
                    summary[:] = [final_answers[-1]] if final_answers else []
                else:
                    saw_message = bool(unphased_messages)
                    summary[:] = [unphased_messages[-1]] if unphased_messages else []

                error_text = "\n".join([*attempt_errors, proc.stderr, *noise])
                turn_succeeded = (
                    proc.exit_code == 0
                    and not (proc.timed_out or proc.idle_timed_out or proc.killed)
                    and not turn_failed
                    and saw_completed
                    and saw_message
                    and isinstance(returned_session, str)
                    and bool(returned_session)
                )
                if not turn_succeeded:
                    classified = _classify_failure(error_text)
                    if classified is not None:
                        raise RuntimeFailure(classified[0], classified[1])

                is_active_turn = bool(ACTIVE_TURN.search(error_text))
                is_disconnected = bool(STREAM_DISCONNECTED.search(error_text))
                # 仅当本轮未被 ACTIVE_TURN 明确拒绝，且观测到 turn.started 或新建线程成功提交初始提示词时，才视本轮已被受理
                if not is_active_turn and (saw_turn_started or (not current_session and bool(returned_session))):
                    turn_accepted = True

                not_killed = not (proc.timed_out or proc.idle_timed_out or proc.killed)
                # ACTIVE_TURN 表示云端回合仍在正常运行，不是故障：不消耗断流重连次数 MAX_RECONNECTS，
                # 仅受节点总时限 deadline 约束，避免长耗时云端任务在 12 次（约 2.5 分钟）后提前放弃。
                if bool(returned_session) and not saw_completed and is_active_turn and not_killed:
                    remaining_after = deadline - time.monotonic()
                    if remaining_after <= 1.0:
                        raise RuntimeFailure(
                            "timeout",
                            f"codex-cloud 远端回合持续运行中（active turn，已等待 {active_turn_polls} 次）超过总时限 {timeout}s",
                        )
                    delay = ACTIVE_TURN_BACKOFFS[min(active_turn_polls, len(ACTIVE_TURN_BACKOFFS) - 1)]
                    active_turn_polls += 1
                    current_session = returned_session
                    if not turn_accepted:
                        prompt = _retry_unaccepted_prompt(initial_prompt, reason="远端线程已有进行中回合（ACTIVE_TURN）被拒")
                    else:
                        prompt = _reconnect_prompt(sync_branch, seed_sha, read_only=read_only)
                    if active_turn_polls <= 3 or active_turn_polls % 4 == 0:
                        await emit({
                            "type": "warning",
                            "message": f"codex-cloud 远端回合仍在运行（active turn，第 {active_turn_polls} 次等待），{delay:.0f}s 后继续核查",
                        })
                    await asyncio.sleep(min(delay, max(0.1, remaining_after - 0.5)))
                    continue

                if bool(returned_session) and not saw_completed and is_disconnected and not_killed and reconnects < MAX_RECONNECTS:
                    delay = RECONNECT_BACKOFFS[min(reconnects, len(RECONNECT_BACKOFFS) - 1)]
                    reconnects += 1
                    current_session = returned_session
                    if not turn_accepted:
                        prompt = _retry_unaccepted_prompt(initial_prompt, reason="提交尚未确认受理即断流")
                    else:
                        prompt = _reconnect_prompt(sync_branch, seed_sha, read_only=read_only)
                    await emit({
                        "type": "warning",
                        "message": f"codex-cloud 流中断，{delay:.0f}s 后重连（#{reconnects}）",
                    })
                    await asyncio.sleep(min(delay, max(0.1, deadline - time.monotonic())))
                    continue

                check_process(proc, "backend_error")
                if turn_failed:
                    detail = f"：{attempt_errors[-1][:300]}" if attempt_errors else ""
                    raise RuntimeFailure("backend_error", f"codex-cloud 报告失败{detail}")
                if attempt_errors and not (saw_completed and saw_message):
                    raise RuntimeFailure(
                        "backend_error",
                        f"codex-cloud 报告 {len(attempt_errors)} 次 error，且没有 turn.completed + agent_message",
                    )
                msg_label = "agent_message(final_answer)" if saw_phase_field else "agent_message"
                missing = [
                    name
                    for name, seen in (
                        ("thread_id", isinstance(returned_session, str) and bool(returned_session)),
                        (msg_label, saw_message),
                        ("turn.completed", saw_completed),
                    )
                    if not seen
                ]
                if missing:
                    detail = f"（另有 {len(noise)} 行非 JSON 输出）" if noise else ""
                    raise RuntimeFailure("invalid_output", f"codex-cloud 缺 {'、'.join(missing)}，回合没有完整结束{detail}")
                break

            out_ref = None
            summary_text = "".join(summary)
            if not read_only:
                reported_sha = cloud_git.extract_reported_commit_sha(summary_text)
                if relay:
                    commit_sha = await cloud_git.resolve_relay_commit(
                        ws,
                        sync_branch,
                        seed_sha=seed_sha,
                        initial_target_tip=initial_target_tip,
                        reported_sha=reported_sha,
                        backend_name="codex-cloud",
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

            if errors:
                await emit({"type": "warning", "message": f"codex-cloud 途中报告 {len(errors)} 次 error，已恢复：{digest(errors[-1])}"})
            if noise:
                await emit({"type": "warning", "message": f"codex-cloud 输出含 {len(noise)} 行非 JSON 杂音，已忽略：{digest(noise)}"})

            actual_model = model or ""
            if actual_model:
                await emit({"type": "model", "model": actual_model})
            elapsed = time.monotonic() - started
            return BackendResult(
                returned_session or "",
                summary_text,
                {**usage, "seconds": elapsed},
                0,
                stdout="".join(all_stdout),
                stderr="".join(all_stderr),
                model=actual_model,
                remote_ref=out_ref,
            )
        except BaseException as exc:
            # 仅对明确标记的非法远端树拒收（如 gitlink）直接删临时分支；
            # 协议/文本解析类 invalid_output（如缺 turn.completed / final_answer）仍须核对远端并保留已推送成果
            if cloud_git.is_rejected_remote_tree(exc):
                rej_sha = cloud_git.verified_rejected_sha(exc)
                if rej_sha:
                    verified_delete_sha = rej_sha
            elif ephemeral_branch and not read_only and not materialized and not preserve_remote:
                q = await cloud_git.query_remote_branch(ws, ephemeral_branch, attempts=1, backoffs=())
                if q.status == "error":
                    preserve_remote = True
                    await emit({
                        "type": "warning",
                        "message": (
                            f"codex-cloud 异常中断且查询远端临时分支 refs/heads/{ephemeral_branch} 失败，"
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
                            f"codex-cloud 异常中断，但远端同步分支 refs/heads/{ephemeral_branch} 已有未物化的新提交 "
                            f"{q.sha}，已保留该远端分支以防丢失"
                        ),
                    })
                elif q.status == "exists":
                    verified_delete_sha = q.sha
                elif q.status == "missing":
                    preserve_remote = True
            exc.stdout = "".join(all_stdout)
            exc.stderr = "".join(all_stderr)
            raise
        finally:
            if ephemeral_branch and not preserve_remote:
                await _delete_remote_branch(
                    ws, ephemeral_branch, expected_sha=verified_delete_sha, on_warning=emit
                )

"""DeepSeek Harness (dsh 0.3.0-rc.4+) JSONL 适配；不解析 agent 自报的文件列表。"""
import inspect
import json
import os
from pathlib import Path
import shutil

import yaml

from pulseloop.kernel.events import digest
from .base import BackendResult, add_usage, find_binary, task_argv, text_of, usage_warning
from ..supervisor import run_process
from ..support import check_process, RuntimeFailure

TOKEN_KEYS = {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
              "cacheReadTokens": "cache_read_tokens", "cacheWriteTokens": "cache_write_tokens",
              "totalTokens": "total_tokens"}

# macOS 安装 DeepSeek Harness.app 时的默认内置 CLI 路径（仅在未显式设 PULSELOOP_DSH 且 PATH 找不到 dsh 时兜底）
MACOS_APP_DSH = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
FAILED_TURN_REASONS = frozenset({"error", "failed", "cancelled", "aborted"})


def find_dsh_binary() -> str:
    """定位 dsh：显式 PULSELOOP_DSH 严格校验，其次 PATH，最后在常规系统 PATH 下兜底 macOS App 内置路径。"""
    if os.environ.get("PULSELOOP_DSH"):
        return find_binary("PULSELOOP_DSH", "dsh", "找不到 dsh；设置 PULSELOOP_DSH 或 PATH")
    path_env = os.environ.get("PATH", os.defpath)
    found = shutil.which("dsh", path=path_env)
    if found:
        return found
    path_parts = set(path_env.split(os.pathsep))
    if (path_parts & {"/usr/bin", "/bin", "/opt/homebrew/bin", "/usr/local/bin"}) and (
        os.path.isfile(MACOS_APP_DSH) and os.access(MACOS_APP_DSH, os.X_OK)
    ):
        return MACOS_APP_DSH
    raise RuntimeFailure("provider_error", "找不到 dsh；设置 PULSELOOP_DSH、将 dsh 加入 PATH 或安装 DeepSeek Harness.app")


def _worktree_common_git_dir(cwd: Path) -> str | None:
    """若 cwd 是 git worktree（.git 为指向外部 gitdir 的文件），解析共享 .git 目录供 --add-dir 放行。"""
    dot_git = cwd / ".git"
    if not dot_git.is_file():
        return None
    try:
        first = dot_git.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError, UnicodeDecodeError):
        return None
    if not first.startswith("gitdir:"):
        return None
    raw_dir = first[len("gitdir:"):].strip()
    if not raw_dir:
        return None
    gitdir = Path(raw_dir)
    if not gitdir.is_absolute():
        gitdir = cwd / gitdir
    gitdir = gitdir.resolve()
    common_file = gitdir / "commondir"
    target = gitdir
    if common_file.is_file():
        try:
            rel = common_file.read_text(encoding="utf-8").strip()
            if rel:
                target = (gitdir / rel).resolve()
        except (OSError, UnicodeDecodeError):
            pass
    if not target.is_dir():
        return None
    try:
        target.relative_to(cwd.resolve())
        return None  # 已在 cwd 内，无需额外 --add-dir
    except ValueError:
        return str(target)


class _Loader(yaml.SafeLoader):
    """dump-config 里有 !!js 表达式标签：当字符串读，只取 agent-default-model 的静态配置。"""


_Loader.add_multi_constructor("tag:yaml.org,2002:js", lambda loader, suffix, node: loader.construct_scalar(node))


def _configured_model(tree):
    """在组合后的 profile 树里找 id=agent-default-model 的 config.model；找不到返回 None。"""
    if isinstance(tree, dict):
        config = tree.get("config")
        if tree.get("id") == "agent-default-model" and isinstance(config, dict) and isinstance(config.get("model"), str):
            return config["model"]
        tree = list(tree.values())
    for item in tree if isinstance(tree, list) else []:
        found = _configured_model(item)
        if found:
            return found
    return None


# dsh headless 没有 --model/--effort 开关，模型由 profile 的 agent-default-model 插件配置决定；
# 这条命令打印组合后的配置树。创建层（interfaces）组目录时也跑它。
DUMP_CONFIG = ["--profile", "headless", "--dump-config"]


def parse_configured_model(text):
    """从 dump-config 的输出里取配置的模型；读不出返回 None。纯函数，供运行层与组目录的一方共用。"""
    try:
        return _configured_model(yaml.load(text, Loader=_Loader))
    except yaml.YAMLError:
        return None


async def configured_model(binary, cwd, env, timeout):
    proc = await run_process([binary, *DUMP_CONFIG], cwd, env=env,
                             timeout=min(timeout, 60), idle_timeout=min(timeout, 60))
    check_process(proc, "backend_error")
    return parse_configured_model(proc.stdout)


class DshBackend:
    # 静态描述：cli 的 catalog 不跑插件也能读到。dsh 0.3.0-rc.4 支持 --permission-mode read-only/workspace-write
    # 与 --approval-policy never（可只读审计）；没有模型与强度开关，模型由 dsh 自己的配置决定。
    META = {"help": "", "default_model": "配置决定", "models": ["配置决定"], "read_only_capable": True,
            "no_tools_capable": False}

    @classmethod
    def efforts(cls, model=None):
        """该模型支持的强度档位（调度器据此跳过不支持 effort 的候选）；dsh 没有强度开关。"""
        return ()

    async def run(self, task, cwd, env, session_id=None, system=None, model=None, on_event=None, timeout=1800, idle_timeout=300,
                  read_only=False, network=True, effort=None):
        if effort:  # dsh headless 没有强度开关
            raise RuntimeFailure("backend_error", "dsh 不支持 effort")
        binary = find_dsh_binary()
        # 已知 CLI 只承诺 task/session-id/permission-mode/approval-policy/add-dir；指定 model 时核对 dsh 本机配置的模型。
        configured = ""
        if model:
            configured = await configured_model(binary, cwd, env, timeout) or ""
            if model != configured:
                found = f"本机 dsh 配置是 {configured}" if configured else "读不出本机 dsh 配置的模型"
                raise RuntimeFailure("backend_error", f"loop 要求 {model}，{found}；dsh 没有模型开关，只能跑它自己配置的模型："
                                     "把节点 model 改成本机配置的模型（在本机重新编译即可），或改 dsh 的 agent-default-model 配置")
        if system:
            task = f"系统要求：\n{system}\n\n任务：\n{task}"
        permission_mode = "read-only" if read_only else "workspace-write"
        argv = [binary, "headless", "--json", "--permission-mode", permission_mode, "--approval-policy", "never"]
        if not read_only:
            common_git = _worktree_common_git_dir(Path(cwd))
            if common_git:
                argv += ["--add-dir", common_git]
        if session_id:
            argv += ["--session-id", session_id]  # 选项必须在 -- 之前，否则被 commander 拼进任务正文
        tail, stdin_text = task_argv(task)
        argv += tail
        usage, summary, reasoning_parts = {}, [], []
        returned_session = session_id
        final_seen = False
        failed_reason = False
        actual_model = configured  # 核对过的配置模型；事件里报了模型名就以事件为准
        noise = []

        async def emit(event):
            if on_event:
                value = on_event(event)
                if inspect.isawaitable(value):
                    await value

        async def line(stream, text):
            nonlocal returned_session, final_seen, failed_reason, actual_model
            if stream != "stdout" or not text.strip():
                return
            try:
                event = json.loads(text)
                if not isinstance(event, dict) or "type" not in event:
                    raise ValueError("缺 type")
            except (ValueError, TypeError):
                noise.append(text)  # 杂音先记下；有完整结果就只警告，没有才否决
                return
            kind = event["type"]
            # 现版 dsh 的事件不带模型名；将来带了就记，取不到为 ""。
            if isinstance(event.get("model"), str) and event["model"] and event["model"] != actual_model:
                actual_model = event["model"]
                await emit({"type": "model", "model": actual_model})
            if kind == "session":
                returned_session = event.get("session_id", event.get("sessionId", event.get("id")))
            if kind == "thinking":
                thought = text_of(event.get("text"))
                if thought:
                    reasoning_parts.append(thought)
                return  # 思考正文只落 reasoning.txt，不进事件流与 summary
            if kind == "status":
                stage = event.get("phase")
                if stage == "step_end" and "usage" in event:
                    dropped = add_usage(usage, event["usage"], TOKEN_KEYS)
                    if dropped:
                        await emit(usage_warning("dsh", dropped))
                    await emit({"type": "usage", "usage": dict(usage)})
                if stage == "turn_end":
                    reason = event.get("reason")
                    reason = reason.get("kind") if isinstance(reason, dict) else reason
                    failed_reason = reason in FAILED_TURN_REASONS
            if kind == "text":
                summary.append(text_of(event.get("text")))
            if kind == "final":
                final_seen = True
                f_reason = event.get("reason")
                f_reason = f_reason.get("kind") if isinstance(f_reason, dict) else f_reason
                if f_reason in FAILED_TURN_REASONS:
                    failed_reason = True
                final = event.get("summary", event.get("text"))
                if final is not None:
                    summary[:] = [text_of(final)]
            await emit({k: v for k, v in event.items() if k != "usage"})

        proc = await run_process(argv, cwd, env=env, timeout=timeout, idle_timeout=idle_timeout, on_line=line,
                                 stdin_text=stdin_text)
        try:
            check_process(proc, "backend_error")
            if failed_reason:  # 协议内自报失败先于完整性检查：同一语义统一 backend_error
                raise RuntimeFailure("backend_error", "dsh turn_end 报告失败")
            if not final_seen or not isinstance(returned_session, str) or not returned_session:
                detail = f"（另有 {len(noise)} 行非 JSON 输出）" if noise else ""
                raise RuntimeFailure("invalid_output", f"dsh 缺 final 或 session_id{detail}")
            if noise:
                await emit({"type": "warning",
                            "message": f"dsh 输出含 {len(noise)} 行非 JSON 杂音，已忽略：{digest(noise)}"})
            return BackendResult(returned_session, "".join(summary), {**usage, "seconds": proc.seconds},
                                 proc.exit_code, stdout=proc.stdout, stderr=proc.stderr, model=actual_model,
                                 reasoning="\n\n".join(reasoning_parts))
        except BaseException as exc:  # 取消也带走主进程的原始流，节点取消分支落盘（R5）
            exc.stdout, exc.stderr = proc.stdout, proc.stderr
            raise

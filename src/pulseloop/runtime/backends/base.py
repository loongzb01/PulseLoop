"""CLI 后端契约；on_event 接收字典，可为同步或异步回调。"""
import os
import re
import shutil
from dataclasses import dataclass
from typing import Protocol

from ..support import RuntimeFailure, as_text, usable_number

# 超过这个字节数的任务不进 argv（ARG_MAX 约 1MB，且 argv 进 ps 可见），改走 stdin。
ARGV_TASK_LIMIT = 64 * 1024


@dataclass
class BackendResult:
    session_id: str
    summary: str
    usage: dict
    exit_code: int
    stdout: str = ""   # 原始子进程输出，节点落产物用；事件日志仍只记 digest
    stderr: str = ""
    model: str = ""    # 后端实际用的模型；取不到为 ""
    reasoning: str = ""  # 后端正常输出里已有的思考字段原文；只落产物 reasoning.txt，不进 summary 与事件
    remote_ref: dict | None = None  # 纯云端接力模式下远端提交引用：{origin?, branch, base_sha, commit_sha}


class Backend(Protocol):
    async def run(self, task, cwd, env, session_id=None, system=None, model=None,
                  on_event=None, timeout=1800, idle_timeout=300, *, no_tools=False) -> BackendResult: ...
    # 只读能力由 META.read_only_capable 声明；支持的 backend 另收 read_only=False、network=True 关键字（codex/claude）。
    # 无工具能力由 META.no_tools_capable 声明。支持者关闭工具并在首条工具调用事件处抛错，由 supervisor 回收进程。
    # effort（low/medium/high/max）只在 loop 写了时传；收到但不支持的 backend 报 backend_error，不静默忽略。
    # 可选：async auth_status(env, models=None) -> {"ok": bool, "account": str|None, "message": str}。只跑一条不调模型的
    # 子命令看登录状态（在自己的隔离家目录里跑，遵守 PULSELOOP_*_HOME），不读凭据文件，account 只给用户名一级、不给 key。
    # models 是要核对的额度源所覆盖的模型模式（如 ["opencode/*-free"]），后端据此判断这些模型需不需要登录；不给就只回答"有没有凭据"。
    # 没有这个方法的后端（claude/codex/dsh/kimi）不被 `executors check` 检查。
    # 可选：async quota_status(env) -> {"ok": bool, "plan": str|None, "active": bool|None,
    #   "credits_used_pct": float|None, "requests_this_period": int|None, "days_to_renew": int|None,
    #   "windows": [{"window": "5h"|"7d"|"1d", "used_pct": float, "resets_at": ISO|None}],
    #   "version": str, "message": str}。不调模型地探测订阅用量（如 commandcode 起交互进程开 /usage 本地浮层），
    #   任何异常都返回 ok:false 不抛出，认不出的输出一律 ok:false 绝不猜数；结果由 services 记成账本 snapshot 条目。
    #   没有这个方法的后端不会被探测，额度源配了 probe 也不生效。


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
AUTH_TIMEOUT = 60  # 登录检查只是读本地凭据的子命令，不调模型；够慢的网络/首次启动也该在这个时间内回


def strip_ansi(text):
    return ANSI.sub("", text or "")


def reject_tool_call(backend, name):
    raise RuntimeFailure("backend_error", f"{backend} 无工具模式检测到工具调用：{name}")


def auth_failure(message):
    """auth_status 的统一失败形状：account 只给用户名一级的信息，没有就 None；message 给人看，不含 key。"""
    return {"ok": False, "account": None, "message": message}


def backend_home(backend, env, host_env, cwd):
    """只算隔离家目录；环境与当前目录均由调用方提供，不查询环境、不读写文件。"""
    variable = f"PULSELOOP_{backend.upper()}_HOME"
    path = host_env.get(variable)
    if not path:
        user_home = env.get("HOME") or host_env.get("HOME")
        if not user_home:
            raise RuntimeFailure("provider_error", f"没有 HOME；设置 {variable} 指定 {backend} 的隔离目录")
        path = os.path.join(user_home, ".pulseloop", backend)
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(cwd, path))


def find_binary(variable, name, hint):
    """覆盖变量优先且必须指向可执行文件，坏路径点名变量与路径；否则查 PATH。"""
    path = os.environ.get(variable)
    if path:
        if not os.path.exists(path):
            reason = "不存在"
        elif os.path.isdir(path):
            reason = "是目录"
        elif not os.access(path, os.X_OK):
            reason = "不可执行"
        else:
            return path
        raise RuntimeFailure("provider_error", f"{variable}={path} {reason}；改正该变量或取消设置以按 PATH 查找 {name}")
    found = shutil.which(name, path=os.environ.get("PATH", os.defpath))
    if not found:
        raise RuntimeFailure("provider_error", hint)
    return found


def add_usage(total, raw, keys):
    """把一次上报按 keys 映射累加进 total。support.usable_number 判不可用的（bool、非数值、负数、
    非有限数、超出 float 范围的超大整数）丢弃（累计不倒退）；单值可用、但与已有累计相加后不可用的
    （溢出成无穷或超大整数，C-05）也丢弃这一次，先校验候选累计值再提交，已有累计保留。
    返回被丢弃的原字段名；raw 不是对象时整份丢弃。"""
    if raw is None:
        return []
    if not isinstance(raw, dict):
        return ["usage"]
    dropped = []
    for old, new in keys.items():
        if old not in raw:
            continue
        value = raw[old]
        if not usable_number(value):
            dropped.append(old)
            continue
        try:
            candidate = total.get(new, 0) + value
        except OverflowError:   # 超大整数与浮点相加
            candidate = None
        if not usable_number(candidate):
            dropped.append(old)
            continue
        total[new] = candidate
    return dropped


def replace_usage(total, raw, keys):
    """把一次累计快照按 keys 映射写入 total（覆盖而非逐帧相加）；不可用字段丢弃并保留原有效值。"""
    fresh = {}
    dropped = add_usage(fresh, raw, keys)
    total.update(fresh)
    return dropped


def safe_sum(*values):
    """安全求和若干非负有限数；任一操作数不可用或相加溢出/超出 float 范围时返回 None。"""
    total = 0
    for value in values:
        if not usable_number(value):
            return None
        try:
            candidate = total + value
        except OverflowError:
            return None
        if not usable_number(candidate):
            return None
        total = candidate
    return total


def usage_warning(backend, dropped):
    return {"type": "warning", "message": f"{backend} 上报的 usage 字段 {'、'.join(dropped)} 不是非负数值或累计后超出范围，已丢弃"}


def text_of(value):
    """协议里该是文本的字段：None 当空，非字符串转紧凑 JSON，不让类型漂移变成插件异常。"""
    return "" if value is None else value if isinstance(value, str) else as_text(value)


def task_argv(task):
    """返回 (argv 尾部, stdin 文本)：短任务走 -- <task>，长任务走 -- -（从 stdin 读）。"""
    if len(task.encode("utf-8")) > ARGV_TASK_LIMIT:
        return ["--", "-"], task
    return ["--", task], None
